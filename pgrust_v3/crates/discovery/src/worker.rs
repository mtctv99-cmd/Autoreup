use std::time::{Duration, Instant};

use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use sqlx::PgPool;

use crate::{
    classify_source, parse_episode_range, DiscoveredEpisode, DiscoveryItemRecord,
    DueDiscoveryCursor, PgDiscoveryRepo, SourceProvider,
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

const MAX_TARGET_CHANNELS: usize = 32;
const MAX_TARGET_CHANNEL_LEN: usize = 128;
const IDLE_LOG_INTERVAL: Duration = Duration::from_secs(300);

fn configured_target_channels(config: &Value) -> Vec<String> {
    config
        .get("target_channels")
        .and_then(Value::as_array)
        .map(|vals| {
            vals.iter()
                .filter_map(Value::as_str)
                .map(str::trim)
                .filter(|s| !s.is_empty())
                .map(|s| s.chars().take(MAX_TARGET_CHANNEL_LEN).collect())
                .take(MAX_TARGET_CHANNELS)
                .collect()
        })
        .unwrap_or_default()
}

fn configured_string(config: &Value, key: &str) -> Option<String> {
    config
        .get(key)
        .and_then(Value::as_str)
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .map(str::to_owned)
}

fn configured_intro_trim_seconds(config: &Value) -> f64 {
    let raw = config.get("intro_trim_seconds").and_then(|v| {
        v.as_f64()
            .or_else(|| v.as_str().and_then(|s| s.trim().parse::<f64>().ok()))
    });
    raw.filter(|v| v.is_finite() && *v >= 0.0)
        .map(|v| v.min(86_400.0))
        .unwrap_or(0.0)
}

fn configured_series_title_reuse(config: &Value) -> bool {
    config
        .get("series_title_reuse")
        .and_then(Value::as_bool)
        .unwrap_or(false)
}

/// Builds the POST `/api/v2/jobs` body for a claimed discovered item, preserving source config
/// and per-item metadata needed by the control plane.
pub fn build_create_job_body(
    cfg: &DiscoveryWorkerConfig,
    cursor: &DueDiscoveryCursor,
    item: &DiscoveryItemRecord,
    job_id: &str,
    num_chunks: u32,
) -> Value {
    let workflow_mode = cursor
        .config
        .get("workflow_mode")
        .and_then(Value::as_str)
        .unwrap_or(&cfg.default_workflow_mode)
        .to_string();
    let subtitle_policy = {
        let trimmed = item.subtitle_policy.trim();
        if trimmed.is_empty() {
            "keep"
        } else {
            trimmed
        }
    };
    json!({
        "job_id": job_id,
        "source_url": item.episode_url,
        "title": if item.title.is_empty() { cursor.source_id.clone() } else { item.title.clone() },
        "target_languages": cursor_language(&cursor.config, &cfg.target_languages),
        "num_chunks": num_chunks,
        "workflow_mode": workflow_mode,
        "target_channels": configured_target_channels(&cursor.config),
        "voice_id": configured_string(&cursor.config, "voice_id"),
        "render_profile_id": configured_string(&cursor.config, "render_profile_id"),
        "series_title_reuse": configured_series_title_reuse(&cursor.config),
        "series_key": cursor.source_id,
        "source_id": cursor.source_id,
        "episode_number": item.episode_number,
        "subtitle_policy": subtitle_policy,
        "intro_trim_seconds": configured_intro_trim_seconds(&cursor.config),
    })
}

/// Runs one due-cursor scan + optional job intake cycle. Returns number of jobs created.
pub async fn run_discovery_cycle(
    repo: &PgDiscoveryRepo,
    client: &reqwest::Client,
    cfg: &DiscoveryWorkerConfig,
) -> Result<(usize, usize), String> {
    let mut failed = false;
    cycle(repo, client, cfg, &mut failed, || {}).await
}

async fn cycle(
    repo: &PgDiscoveryRepo,
    client: &reqwest::Client,
    cfg: &DiscoveryWorkerConfig,
    failed: &mut bool,
    mut progress: impl FnMut(),
) -> Result<(usize, usize), String> {
    let due = repo
        .due_cursors(8)
        .await
        .map_err(|e| format!("load due cursors: {e}"))?;
    let mut scanned = 0usize;
    let mut created = 0usize;

    for cursor in due {
        // A failed cursor also reaches the next scan or cycle finish.
        progress();
        let output = tokio::time::timeout(
            Duration::from_secs(crate::health::SCAN_SECONDS),
            tokio::process::Command::new(&cfg.scanner_bin)
                .kill_on_drop(true)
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
                .output(),
        )
        .await
        .unwrap_or_else(|_| {
            Err(std::io::Error::new(
                std::io::ErrorKind::TimedOut,
                "scanner timeout",
            ))
        });
        progress();
        let output = match output {
            Ok(output) => output,
            Err(e) => {
                let msg = format!("scanner spawn failed: {e}");
                eprintln!("[discovery] source={} {msg}", cursor.source_id);
                *failed = true;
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
            *failed = true;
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
                *failed = true;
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
        let _inserted = match repo
            .record_scan_results(&cursor.source_id, &next_cursor, &episodes)
            .await
        {
            Ok(inserted) => inserted,
            Err(e) => {
                let msg = format!("record scan results: {e}");
                eprintln!("[discovery] source={} {msg}", cursor.source_id);
                *failed = true;
                let _ = repo.defer_cursor(&cursor.source_id, 300, &msg).await;
                continue;
            }
        };
        scanned += episodes.len();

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
            progress();
            let job_id = item.job_id.clone().unwrap_or_default();
            let mut req = client.post(format!(
                "{}/api/v2/jobs",
                cfg.control_plane_url.trim_end_matches('/')
            ));
            if let Some(token) = &cfg.operator_token {
                req = req.bearer_auth(token);
            }
            // Scanner duration can be unknown or pre-trim. Defer to JobInit unless pinned.
            let num_chunks = if configured_chunks > 0 {
                configured_chunks.min(128) as u32
            } else {
                cfg.default_num_chunks.min(128)
            };
            let body = build_create_job_body(cfg, &cursor, &item, &job_id, num_chunks);
            match req.json(&body).send().await {
                Ok(resp) if resp.status().is_success() || resp.status().as_u16() == 409 => {
                    *failed |= repo
                        .mark_item_job(
                            &item.source_id,
                            &item.external_episode_id,
                            &item.subtitle_policy,
                            &job_id,
                        )
                        .await
                        .is_err();
                    created += 1;
                }
                Ok(resp) => {
                    let status = resp.status().as_u16();
                    let text = resp.text().await.unwrap_or_default();
                    eprintln!(
                        "[discovery] create job failed job_id={} HTTP {}: {}",
                        job_id, status, text
                    );
                    *failed = true;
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
                    *failed = true;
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
    }
    Ok((scanned, created))
}

pub async fn run_daemon(cfg: DiscoveryWorkerConfig) -> Result<(), String> {
    let mut health = crate::health::Heartbeat::new(cfg.poll_ms.max(250));
    if !cfg.once {
        health.publish();
    }
    let result = daemon_loop(&cfg, &mut health).await;
    if result.is_err() && !cfg.once {
        health.finish(false, None);
        health.publish();
    }
    result
}
async fn daemon_loop(
    cfg: &DiscoveryWorkerConfig,
    health: &mut crate::health::Heartbeat,
) -> Result<(), String> {
    let pool = PgPool::connect(&cfg.database_url)
        .await
        .map_err(|e| format!("connect database: {e}"))?;
    let repo = PgDiscoveryRepo::new(pool.clone());
    let client = reqwest::Client::builder()
        .timeout(Duration::from_secs(30))
        .build()
        .map_err(|e| format!("http client: {e}"))?;

    let mut last_summary = Instant::now();
    loop {
        let mut failed = false;
        let result = cycle(&repo, &client, cfg, &mut failed, || {
            if !cfg.once {
                health.progress();
            }
        })
        .await;
        if !cfg.once {
            health.finish(result.is_ok() && !failed, result.as_ref().ok().copied());
            health.publish();
        }
        match result {
            Ok((scanned, created)) => {
                let now = Instant::now();
                if created > 0 || now.duration_since(last_summary) >= IDLE_LOG_INTERVAL {
                    println!(
                        "{}",
                        json!({"worker": "discovery", "scanned": scanned, "jobs_created": created})
                    );
                    last_summary = now;
                }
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

    fn test_cfg() -> DiscoveryWorkerConfig {
        DiscoveryWorkerConfig {
            database_url: String::new(),
            control_plane_url: "http://127.0.0.1:8080".into(),
            operator_token: None,
            scanner_bin: "scanner".into(),
            target_languages: vec!["vi".into()],
            default_workflow_mode: "standard".into(),
            default_num_chunks: 4,
            poll_ms: 5000,
            once: false,
        }
    }

    fn test_cursor(config: Value) -> DueDiscoveryCursor {
        DueDiscoveryCursor {
            source_id: "src_abc".into(),
            source_type: "bilibili".into(),
            canonical_url: "https://example.com/series".into(),
            anchor_url: "https://example.com/series".into(),
            cursor_token: "tok".into(),
            drip_interval_secs: 900,
            config,
        }
    }

    fn test_item(subtitle_policy: &str, episode_number: Option<i32>) -> DiscoveryItemRecord {
        DiscoveryItemRecord {
            source_id: "src_abc".into(),
            external_episode_id: "ep1".into(),
            episode_number,
            title: "Episode 1".into(),
            episode_url: "https://www.bilibili.com/video/BV1xx411c7mD".into(),
            subtitle_policy: subtitle_policy.into(),
            status: "discovered".into(),
            job_id: None,
            duration_ms: Some(600_000),
        }
    }

    #[test]
    fn build_create_job_body_includes_source_config_and_item_metadata() {
        let cursor = test_cursor(json!({
            "voice_id": "  vn_female_1  ",
            "render_profile_id": " profile_9 ",
            "series_title_reuse": true,
            "target_channels": ["  ch_a ", "", 42, "ch_b"],
            "target_languages": ["vi", "en"],
            "workflow_mode": "high_quality",
            "num_chunks": 8,
        }));
        let item = test_item(" Replace ", Some(5));
        let body = build_create_job_body(&test_cfg(), &cursor, &item, "disc_123", 8);

        assert_eq!(body["job_id"], "disc_123");
        assert_eq!(body["source_url"], item.episode_url);
        assert_eq!(body["title"], "Episode 1");
        assert_eq!(body["target_languages"], json!(["vi", "en"]));
        assert_eq!(body["num_chunks"], 8);
        assert_eq!(body["workflow_mode"], "high_quality");
        assert_eq!(body["target_channels"], json!(["ch_a", "ch_b"]));
        assert_eq!(body["voice_id"], "vn_female_1");
        assert_eq!(body["render_profile_id"], "profile_9");
        assert_eq!(body["series_title_reuse"], true);
        assert_eq!(body["series_key"], "src_abc");
        assert_eq!(body["source_id"], "src_abc");
        assert_eq!(body["episode_number"], 5);
        assert_eq!(body["subtitle_policy"], "Replace");
    }

    #[test]
    fn build_create_job_body_handles_missing_and_invalid_config() {
        let cursor = test_cursor(json!({
            "voice_id": "   ",
            "render_profile_id": 99,
            "series_title_reuse": "yes",
            "target_channels": ["", "  ", 7],
            "target_languages": ["bad", 4],
        }));
        let mut item = test_item("", None);
        item.title = String::new();
        let body = build_create_job_body(&test_cfg(), &cursor, &item, "disc_456", 4);

        assert_eq!(body["title"], "src_abc");
        assert_eq!(body["target_languages"], json!(["vi"]));
        assert_eq!(body["workflow_mode"], "standard");
        assert_eq!(body["target_channels"], json!([]));
        assert!(body["voice_id"].is_null());
        assert!(body["render_profile_id"].is_null());
        assert_eq!(body["series_title_reuse"], false);
        assert_eq!(body["series_key"], "src_abc");
        assert_eq!(body["source_id"], "src_abc");
        assert!(body["episode_number"].is_null());
        assert_eq!(body["subtitle_policy"], "keep");
        assert_eq!(body["intro_trim_seconds"], 0.0);
    }

    #[test]
    fn build_create_job_body_sends_intro_trim_seconds() {
        let cursor = test_cursor(json!({ "intro_trim_seconds": 12.5 }));
        let item = test_item("keep", Some(1));
        let body = build_create_job_body(&test_cfg(), &cursor, &item, "disc_trim", 1);
        assert_eq!(body["intro_trim_seconds"], 12.5);

        let string_cursor = test_cursor(json!({ "intro_trim_seconds": " 7.25 " }));
        let body = build_create_job_body(&test_cfg(), &string_cursor, &item, "disc_trim2", 1);
        assert_eq!(body["intro_trim_seconds"], 7.25);

        for bad in [json!(-1.0), json!("nope"), json!(null), json!(true)] {
            let bad_cursor = test_cursor(json!({ "intro_trim_seconds": bad }));
            let body = build_create_job_body(&test_cfg(), &bad_cursor, &item, "disc_trim3", 1);
            assert_eq!(body["intro_trim_seconds"], 0.0);
        }

        let default_cursor = test_cursor(json!({}));
        let body = build_create_job_body(&test_cfg(), &default_cursor, &item, "disc_trim4", 1);
        assert_eq!(body["intro_trim_seconds"], 0.0);
    }

    #[test]
    fn build_create_job_body_caps_target_channels() {
        let mut channels: Vec<String> = (0..40).map(|i| format!("ch_{i:02}")).collect();
        channels[0] = "x".repeat(200);
        let cursor = test_cursor(json!({ "target_channels": channels }));
        let item = test_item("keep", Some(1));
        let body = build_create_job_body(&test_cfg(), &cursor, &item, "disc_789", 1);
        let out = body["target_channels"].as_array().unwrap();
        assert_eq!(out.len(), MAX_TARGET_CHANNELS);
        assert_eq!(out[0].as_str().unwrap().len(), MAX_TARGET_CHANNEL_LEN);
        assert_eq!(out[1], "ch_01");
    }
}
