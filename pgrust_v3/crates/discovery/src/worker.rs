use std::time::Duration;

use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use sqlx::PgPool;

use crate::{
    classify_source, parse_episode_range, DiscoveredEpisode, PgDiscoveryRepo, SourceProvider,
};

#[derive(Debug, Clone, Deserialize, Serialize)]
pub struct ScannerOutput {
    #[serde(default)]
    pub next_cursor_token: String,
    #[serde(default)]
    pub episodes: Vec<DiscoveredEpisode>,
}

/// Pure parser for the external scanner contract (stdout JSON).
pub fn parse_scanner_output(stdout: &[u8]) -> Result<ScannerOutput, String> {
    let mut out: ScannerOutput =
        serde_json::from_slice(stdout).map_err(|e| format!("invalid scanner JSON: {e}"))?;
    for ep in &mut out.episodes {
        if ep.subtitle_policy.trim().is_empty() {
            ep.subtitle_policy = "keep".into();
        }
        ep.subtitle_policy = ep.subtitle_policy.trim().to_ascii_lowercase();
    }
    Ok(out)
}

/// Keeps only policy-safe downloadable providers for automated intake.
pub fn filter_allowed_episodes(
    episodes: &[DiscoveredEpisode],
    episode_range: Option<&str>,
    excluded_episodes: &[i32],
) -> Vec<DiscoveredEpisode> {
    let allowed = episode_range.and_then(parse_episode_range);
    episodes
        .iter()
        .filter(|ep| {
            let Ok(desc) = classify_source(&ep.episode_url) else {
                return false;
            };
            if matches!(desc.provider, SourceProvider::Iqiyi) {
                return false;
            }
            if ep
                .episode_number
                .is_some_and(|n| excluded_episodes.contains(&n))
            {
                return false;
            }
            if let Some(limit) = &allowed {
                if !ep.episode_number.is_some_and(|n| limit.contains(&n)) {
                    return false;
                }
            }
            true
        })
        .cloned()
        .collect()
}

fn configured_excluded_episodes(config: &Value) -> Vec<i32> {
    config
        .get("excluded_episodes")
        .and_then(Value::as_array)
        .map(|vals| {
            vals.iter()
                .filter_map(|v| {
                    v.as_i64()
                        .or_else(|| v.as_str().and_then(|s| s.parse().ok()))
                        .and_then(|n| i32::try_from(n).ok())
                })
                .filter(|n| *n > 0)
                .collect()
        })
        .unwrap_or_default()
}

/// Deterministic safe job id (`disc_<hash16>`) so scanner retries never duplicate jobs.
pub fn make_job_id(source_id: &str, ep: &DiscoveredEpisode) -> String {
    make_job_id_fields(source_id, &ep.external_episode_id, &ep.subtitle_policy)
}

pub fn make_job_id_fields(
    source_id: &str,
    external_episode_id: &str,
    subtitle_policy: &str,
) -> String {
    let mut h = Sha256::new();
    h.update(source_id.as_bytes());
    h.update(b":");
    h.update(external_episode_id.as_bytes());
    h.update(b":");
    h.update(subtitle_policy.as_bytes());
    let hex = hex::encode(h.finalize());
    format!("disc_{}", &hex[..16])
}

#[derive(Debug, Clone)]
pub struct DiscoveryWorkerConfig {
    pub database_url: String,
    pub control_plane_url: String,
    pub operator_token: Option<String>,
    pub scanner_bin: String,
    pub target_languages: Vec<String>,
    pub default_workflow_mode: String,
    pub default_num_chunks: u32,
    pub poll_ms: u64,
    pub once: bool,
}

fn cursor_language(config: &Value, fallback: &[String]) -> Vec<String> {
    config
        .get("target_languages")
        .and_then(|v| serde_json::from_value::<Vec<String>>(v.clone()).ok())
        .filter(|v| !v.is_empty())
        .unwrap_or_else(|| fallback.to_vec())
}

/// Runs one due-cursor scan + optional job intake cycle. Returns number of jobs created.
pub async fn run_discovery_cycle(
    repo: &PgDiscoveryRepo,
    client: &reqwest::Client,
    cfg: &DiscoveryWorkerConfig,
) -> Result<(usize, usize), String> {
    let due = repo
        .due_cursors(8)
        .await
        .map_err(|e| format!("load due cursors: {e}"))?;
    let mut scanned = 0usize;
    let mut created = 0usize;

    for cursor in due {
        let output = match tokio::process::Command::new(&cfg.scanner_bin)
            .args([
                "--source-id",
                &cursor.source_id,
                "--source-type",
                &cursor.source_type,
                "--url",
                &cursor.canonical_url,
                "--anchor",
                &cursor.anchor_url,
                "--cursor",
                &cursor.cursor_token,
            ])
            .output()
            .await
        {
            Ok(output) => output,
            Err(e) => {
                let msg = format!("scanner spawn failed: {e}");
                eprintln!("[discovery] source={} {msg}", cursor.source_id);
                let _ = repo.defer_cursor(&cursor.source_id, 300, &msg).await;
                continue;
            }
        };
        if !output.status.success() {
            let stderr = String::from_utf8_lossy(&output.stderr).trim().to_string();
            eprintln!(
                "[discovery] scanner failed source={} exit={:?} stderr={}",
                cursor.source_id,
                output.status.code(),
                stderr
            );
            let _ = repo.defer_cursor(&cursor.source_id, 300, &stderr).await;
            continue;
        }
        let parsed = match parse_scanner_output(&output.stdout) {
            Ok(parsed) => parsed,
            Err(err) => {
                eprintln!(
                    "[discovery] source={} invalid scanner output: {err}",
                    cursor.source_id
                );
                let _ = repo.defer_cursor(&cursor.source_id, 300, &err).await;
                continue;
            }
        };
        let episode_range = cursor.config.get("episode_range").and_then(Value::as_str);
        let excluded = configured_excluded_episodes(&cursor.config);
        let episodes = filter_allowed_episodes(&parsed.episodes, episode_range, &excluded);
        let next_cursor = if parsed.next_cursor_token.trim().is_empty() {
            cursor.cursor_token.clone()
        } else {
            parsed.next_cursor_token.clone()
        };
        let inserted = match repo
            .record_scan_results(&cursor.source_id, &next_cursor, &episodes)
            .await
        {
            Ok(inserted) => inserted,
            Err(e) => {
                let msg = format!("record scan results: {e}");
                eprintln!("[discovery] source={} {msg}", cursor.source_id);
                let _ = repo.defer_cursor(&cursor.source_id, 300, &msg).await;
                continue;
            }
        };
        scanned += episodes.len();

        let languages = cursor_language(&cursor.config, &cfg.target_languages);
        let workflow_mode = cursor
            .config
            .get("workflow_mode")
            .and_then(Value::as_str)
            .unwrap_or(&cfg.default_workflow_mode)
            .to_string();
        let configured_chunks = cursor
            .config
            .get("num_chunks")
            .and_then(Value::as_u64)
            .unwrap_or(0);

        // Claim newly discovered items (query by DB state, so this also catches earlier insertions).
        while let Some(item) = repo
            .claim_next_discovered(&cursor.source_id, |item| {
                make_job_id_fields(
                    &cursor.source_id,
                    &item.external_episode_id,
                    &item.subtitle_policy,
                )
            })
            .await
            .map_err(|e| format!("claim discovered item: {e}"))?
        {
            let job_id = item.job_id.clone().unwrap_or_default();
            let mut req = client.post(format!(
                "{}/api/v2/jobs",
                cfg.control_plane_url.trim_end_matches('/')
            ));
            if let Some(token) = &cfg.operator_token {
                req = req.bearer_auth(token);
            }
            let num_chunks = if configured_chunks > 0 {
                configured_chunks.clamp(1, 128) as u32
            } else if let Some(duration_ms) = item.duration_ms.filter(|d| *d > 0) {
                duration_ms.div_ceil(300_000).clamp(1, 128) as u32
            } else {
                cfg.default_num_chunks.clamp(1, 128)
            };
            let body = json!({
                "job_id": job_id,
                "source_url": item.episode_url,
                "title": if item.title.is_empty() { cursor.source_id.clone() } else { item.title.clone() },
                "target_languages": languages,
                "num_chunks": num_chunks,
                "workflow_mode": workflow_mode,
            });
            match req.json(&body).send().await {
                Ok(resp) if resp.status().is_success() || resp.status().as_u16() == 409 => {
                    let _ = repo
                        .mark_item_job(
                            &item.source_id,
                            &item.external_episode_id,
                            &item.subtitle_policy,
                            &job_id,
                        )
                        .await;
                    created += 1;
                }
                Ok(resp) => {
                    let status = resp.status().as_u16();
                    let text = resp.text().await.unwrap_or_default();
                    eprintln!(
                        "[discovery] create job failed job_id={} HTTP {}: {}",
                        job_id, status, text
                    );
                    let _ = repo
                        .revert_queued_item(
                            &item.source_id,
                            &item.external_episode_id,
                            &item.subtitle_policy,
                        )
                        .await;
                    break;
                }
                Err(err) => {
                    eprintln!("[discovery] control plane error job_id={}: {err}", job_id);
                    let _ = repo
                        .revert_queued_item(
                            &item.source_id,
                            &item.external_episode_id,
                            &item.subtitle_policy,
                        )
                        .await;
                    break;
                }
            }
        }
        if inserted == 0 && cursor.config.is_null() {
            // keep explicit log for observability
            eprintln!("[discovery] source={} scanned=0", cursor.source_id);
        }
    }
    Ok((scanned, created))
}

pub async fn run_daemon(cfg: DiscoveryWorkerConfig) -> Result<(), String> {
    let pool = PgPool::connect(&cfg.database_url)
        .await
        .map_err(|e| format!("connect database: {e}"))?;
    let repo = PgDiscoveryRepo::new(pool.clone());
    let client = reqwest::Client::builder()
        .timeout(Duration::from_secs(30))
        .build()
        .map_err(|e| format!("http client: {e}"))?;

    loop {
        match run_discovery_cycle(&repo, &client, &cfg).await {
            Ok((scanned, created)) => {
                println!(
                    "{}",
                    json!({"worker": "discovery", "scanned": scanned, "jobs_created": created})
                );
            }
            Err(err) => eprintln!("[discovery] cycle error: {err}"),
        }
        if cfg.once {
            break;
        }
        tokio::time::sleep(Duration::from_millis(cfg.poll_ms.max(250))).await;
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn scanner_output_filters_policy_and_range() {
        let raw = r#"{
            "next_cursor_token": "tok2",
            "episodes": [
                {"external_episode_id":"b1","episode_number":1,"title":"One","episode_url":"https://www.bilibili.com/video/BV1xx411c7mD","subtitle_policy":""},
                {"external_episode_id":"iq","episode_number":2,"title":"IQ","episode_url":"https://www.iqiyi.com/v_2.html","subtitle_policy":"keep"},
                {"external_episode_id":"b2","episode_number":3,"title":"Three","episode_url":"https://www.bilibili.com/video/BV1xx411c7mD?p=3","subtitle_policy":"replace"}
            ]
        }"#;
        let parsed = parse_scanner_output(raw.as_bytes()).unwrap();
        assert_eq!(parsed.next_cursor_token, "tok2");
        assert_eq!(parsed.episodes[0].subtitle_policy, "keep");
        let filtered = filter_allowed_episodes(&parsed.episodes, Some("1-1"), &[]);
        assert_eq!(filtered.len(), 1);
        assert_eq!(filtered[0].external_episode_id, "b1");
        let all = filter_allowed_episodes(&parsed.episodes, None, &[]);
        assert_eq!(all.len(), 2);
        assert!(all.iter().all(|e| !e.episode_url.contains("iqiyi")));
        let excluded = filter_allowed_episodes(&parsed.episodes, None, &[3]);
        assert_eq!(excluded.len(), 1);
        assert_eq!(excluded[0].external_episode_id, "b1");
        assert_eq!(
            make_job_id("src_x", &filtered[0]),
            make_job_id_fields("src_x", "b1", "keep")
        );
    }
}
