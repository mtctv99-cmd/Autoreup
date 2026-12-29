use serde_json::{json, Value};
use sqlx::Row;
use uuid::Uuid;

use super::{map_err, PgStore};
use crate::StoreError;

fn ui_state(raw: &str) -> String {
    match raw {
        "done" | "completed" | "ready_local" => "completed",
        "failed" | "dead_letter" | "error" => "failed",
        "running" | "leased" => "running",
        _ => raw,
    }
    .to_string()
}

fn ui_opt_state(raw: Option<String>) -> String {
    raw.map(|s| ui_state(&s))
        .unwrap_or_else(|| "pending".into())
}

fn ui_job_status(raw: &str) -> String {
    match raw {
        "ready_local" => "completed",
        "upload_failed" | "error" => "failed",
        other => other,
    }
    .to_string()
}

impl PgStore {
    pub(super) async fn compat_source_list_pg(&self, kind: &str) -> Result<Vec<Value>, StoreError> {
        match kind {
            "short_film" => self.compat_short_films_pg().await,
            "playlist" => self.compat_playlists_pg().await,
            other => Err(StoreError::InvalidInput(format!(
                "unknown source kind {other}"
            ))),
        }
    }

    async fn compat_short_films_pg(&self) -> Result<Vec<Value>, StoreError> {
        let rows = sqlx::query(
            "SELECT s.series_key, s.title, s.config, s.full_series_artifact_key, \
                    s.created_at::text AS created_at, s.updated_at::text AS updated_at, \
                    c.canonical_url, c.last_scanned_at::text AS last_scanned_at, c.enabled, \
                    (SELECT count(*)::bigint FROM discovery_items di WHERE di.source_id = s.series_key) AS item_count \
             FROM series s JOIN discovery_cursors c ON c.source_id = s.series_key \
             WHERE s.content_type = 'short_film' \
             ORDER BY s.created_at DESC",
        )
        .fetch_all(&self.pool)
        .await
        .map_err(map_err)?;

        let mut out = Vec::with_capacity(rows.len());
        for row in rows {
            let id: String = row.try_get("series_key").map_err(map_err)?;
            let title: String = row.try_get("title").map_err(map_err)?;
            let config: Value = row.try_get("config").map_err(map_err)?;
            let canonical_url: String = row.try_get("canonical_url").map_err(map_err)?;
            let created_at: String = row.try_get("created_at").map_err(map_err)?;
            let updated_at: String = row.try_get("updated_at").map_err(map_err)?;
            let last_scanned_at: Option<String> =
                row.try_get("last_scanned_at").map_err(map_err)?;
            let item_count: i64 = row.try_get("item_count").map_err(map_err)?;
            let full_series: Option<String> =
                row.try_get("full_series_artifact_key").map_err(map_err)?;

            let jobs = self.compat_short_film_jobs_pg(&id).await?;
            let total = jobs.len();
            let mut failed = 0usize;
            let mut final_count = 0usize;
            let mut uploaded = 0usize;
            for job in &jobs {
                let status = job["status"].as_str().unwrap_or("");
                if status == "failed" {
                    failed += 1;
                }
                if status == "completed" || status == "uploaded" {
                    final_count += 1;
                }
                if status == "uploaded" {
                    uploaded += 1;
                }
            }
            final_count = final_count.max(uploaded);
            let running = total.saturating_sub(failed + final_count);
            let status = config
                .get("status")
                .and_then(Value::as_str)
                .filter(|s| !s.is_empty())
                .map(str::to_string)
                .unwrap_or_else(|| {
                    if item_count == 0 {
                        "empty".to_string()
                    } else {
                        "queued".to_string()
                    }
                });
            let url = config
                .get("url")
                .and_then(Value::as_str)
                .filter(|s| !s.is_empty())
                .unwrap_or(&canonical_url)
                .to_string();
            let name = if title.is_empty() {
                config
                    .get("name")
                    .and_then(Value::as_str)
                    .unwrap_or(&id)
                    .to_string()
            } else {
                title
            };
            let mut full_paths = serde_json::Map::new();
            let language_paths = sqlx::query(
                "SELECT DISTINCT l.language, l.full_series_rel_path FROM job_language_states l 
                 JOIN jobs j USING (job_id) WHERE j.series_key = $1 
                   AND l.full_series_rel_path IS NOT NULL AND l.full_series_rel_path <> ''",
            )
            .bind(&id)
            .fetch_all(&self.pool)
            .await
            .map_err(map_err)?;
            for row in language_paths {
                let language: String = row.try_get("language").map_err(map_err)?;
                let path: String = row.try_get("full_series_rel_path").map_err(map_err)?;
                full_paths.insert(language, Value::String(path));
            }
            let full_paths = if full_paths.is_empty() {
                full_series
                    .map(|p| json!({ "vi": p }))
                    .unwrap_or_else(|| json!({}))
            } else {
                Value::Object(full_paths)
            };
            out.push(json!({
                "id": id,
                "url": url,
                "name": name,
                "voice_id": config.get("voice_id").cloned().unwrap_or(Value::Null),
                "target_channels": config.get("target_channels").cloned().unwrap_or_else(|| json!([])),
                "intro_trim_seconds": config.get("intro_trim_seconds").and_then(Value::as_f64).unwrap_or(0.0),
                "excluded_episodes": config.get("excluded_episodes").cloned().unwrap_or_else(|| json!([])),
                "status": status,
                "last_scan": last_scanned_at,
                "full_series_video_paths": full_paths,
                "created_at": created_at,
                "updated_at": updated_at,
                "jobs": jobs,
                "progress": {
                    "total": total,
                    "running": running,
                    "failed": failed,
                    "final": final_count,
                    "uploaded": uploaded,
                },
            }));
        }
        Ok(out)
    }

    async fn compat_short_film_jobs_pg(&self, source_id: &str) -> Result<Vec<Value>, StoreError> {
        let rows = sqlx::query(
            "SELECT di.external_episode_id, di.episode_number, di.title AS episode_title, \
                    j.job_id, j.title, j.status AS job_status, j.source_url, \
                    j.download_state, j.watermark_state, j.audio_chunk_state, \
                    j.updated_at::text AS updated_at, \
                    (SELECT CASE WHEN count(*) = 0 THEN 'pending' \
                                 WHEN bool_and(c.stt_state IN ('done','completed','ready_local')) THEN 'done' \
                                 WHEN bool_or(c.stt_state IN ('failed','dead_letter','error')) THEN 'failed' \
                                 ELSE 'running' END FROM chunks c WHERE c.job_id = j.job_id) AS stt_state, \
                    (SELECT CASE WHEN count(*) = 0 THEN 'pending' \
                                 WHEN bool_and(l.translate_state IN ('done','completed')) THEN 'done' \
                                 WHEN bool_or(l.translate_state IN ('failed','dead_letter','error')) THEN 'failed' \
                                 ELSE 'running' END FROM job_language_states l WHERE l.job_id = j.job_id) AS translate_state, \
                    CASE WHEN jsonb_path_exists(j.intake_request, '$.outputs[*].overlay_lane') THEN \
                      (SELECT CASE WHEN count(*) = 0 THEN 'pending' \
                                   WHEN bool_or(t.status IN ('failed','dead_letter')) THEN 'failed' \
                                   WHEN bool_and(t.status = 'done') AND count(*) = j.num_chunks * \
                                     (SELECT count(DISTINCT COALESCE(o->>'overlay_lane', o->>'lane')) \
                                      FROM jsonb_array_elements(j.intake_request->'outputs') o) THEN 'done' \
                                   WHEN j.status = 'cancelled' THEN 'cancelled' \
                                   ELSE 'running' END FROM stage_tasks t \
                       LEFT JOIN stage_revisions r USING (job_id, stage, language) \
                       WHERE t.job_id = j.job_id AND t.stage = 'overlay_chunk' \
                         AND t.task_revision = COALESCE(r.revision, 0)) \
                    ELSE (SELECT CASE WHEN count(*) = 0 THEN 'pending' \
                                 WHEN bool_and(cl.overlay_chunk_state IN ('done','completed')) THEN 'done' \
                                 WHEN bool_or(cl.overlay_chunk_state IN ('failed','dead_letter','error')) THEN 'failed' \
                                 ELSE 'running' END FROM chunk_language_states cl WHERE cl.job_id = j.job_id) END AS overlay_chunk_state, \
                    (SELECT CASE WHEN count(*) = 0 THEN 'pending' \
                                 WHEN bool_and(sl.tts_state IN ('done','completed')) THEN 'done' \
                                 WHEN bool_or(sl.tts_state IN ('failed','dead_letter','error')) THEN 'failed' \
                                 ELSE 'running' END FROM segment_language_states sl WHERE sl.job_id = j.job_id) AS tts_state, \
                    (SELECT CASE WHEN count(*) = 0 THEN 'pending' \
                                 WHEN bool_and(l.final_concat_state IN ('done','completed','ready_local')) THEN 'done' \
                                 WHEN bool_or(l.final_concat_state IN ('failed','dead_letter','error')) THEN 'failed' \
                                 ELSE 'running' END FROM job_language_states l WHERE l.job_id = j.job_id) AS final_concat_state, \
                    (SELECT CASE WHEN count(*) = 0 THEN 'pending' \
                                 WHEN bool_and(l.publish_state IN ('done','completed','uploaded','ready_local')) THEN 'done' \
                                 WHEN bool_or(l.publish_state IN ('failed','dead_letter','error')) THEN 'failed' \
                                 ELSE 'running' END FROM job_language_states l WHERE l.job_id = j.job_id) AS publish_state, \
                    (SELECT l.final_video_rel_path FROM job_language_states l \
                     WHERE l.job_id = j.job_id AND l.final_video_rel_path IS NOT NULL \
                     ORDER BY l.language LIMIT 1) AS final_video_path, \
                    (SELECT l.full_series_rel_path FROM job_language_states l \
                     WHERE l.job_id = j.job_id AND l.full_series_rel_path IS NOT NULL \
                     ORDER BY l.language LIMIT 1) AS full_series_video_path, \
                    (SELECT bool_or(l.queued_for_upload) FROM job_language_states l WHERE l.job_id = j.job_id) AS queued_for_upload \
             FROM discovery_items di JOIN jobs j ON j.job_id = di.job_id \
             WHERE di.source_id = $1 \
             ORDER BY COALESCE(di.episode_number, 2147483647), di.discovered_at, di.external_episode_id",
        )
        .bind(source_id)
        .fetch_all(&self.pool)
        .await
        .map_err(map_err)?;

        let mut out = Vec::with_capacity(rows.len());
        for row in rows {
            let episode_title: String = row.try_get("episode_title").map_err(map_err)?;
            let job_title: String = row.try_get("title").map_err(map_err)?;
            let job_status: String = row.try_get("job_status").map_err(map_err)?;
            let download_state: Option<String> = row.try_get("download_state").map_err(map_err)?;
            let watermark_state: Option<String> =
                row.try_get("watermark_state").map_err(map_err)?;
            let audio_chunk_state: Option<String> =
                row.try_get("audio_chunk_state").map_err(map_err)?;
            let stt_state: String = row.try_get("stt_state").map_err(map_err)?;
            let translate_state: String = row.try_get("translate_state").map_err(map_err)?;
            let overlay_state: String = row.try_get("overlay_chunk_state").map_err(map_err)?;
            let tts_state: String = row.try_get("tts_state").map_err(map_err)?;
            let final_state: String = row.try_get("final_concat_state").map_err(map_err)?;
            let publish_state: String = row.try_get("publish_state").map_err(map_err)?;
            let updated_at: String = row.try_get("updated_at").map_err(map_err)?;
            let final_video_path: Option<String> =
                row.try_get("final_video_path").map_err(map_err)?;
            let full_series_path: Option<String> =
                row.try_get("full_series_video_path").map_err(map_err)?;
            let queued_for_upload: Option<bool> =
                row.try_get("queued_for_upload").map_err(map_err)?;
            let episode_number: Option<i32> = row.try_get("episode_number").map_err(map_err)?;
            let job_id: String = row.try_get("job_id").map_err(map_err)?;
            let source_url: String = row.try_get("source_url").map_err(map_err)?;
            out.push(json!({
                "job_id": job_id,
                "episode_number": episode_number,
                "title": if job_title.is_empty() { episode_title } else { job_title },
                "source_url": source_url,
                "status": ui_job_status(&job_status),
                "download_state": ui_opt_state(download_state),
                "watermark_state": ui_opt_state(watermark_state),
                "audio_chunk_state": ui_opt_state(audio_chunk_state),
                "stt_state": ui_state(&stt_state),
                "translate_state": ui_state(&translate_state),
                "tts_state": ui_state(&tts_state),
                "overlay_chunk_state": ui_state(&overlay_state),
                "final_concat_state": ui_state(&final_state),
                "publish_state": ui_state(&publish_state),
                "final_video_path": final_video_path.unwrap_or_default(),
                "full_series_video_path": full_series_path.unwrap_or_default(),
                "queued_for_upload": queued_for_upload.unwrap_or(false),
                "updated_at": updated_at,
            }));
        }
        Ok(out)
    }

    async fn compat_playlists_pg(&self) -> Result<Vec<Value>, StoreError> {
        let rows = sqlx::query(
            "SELECT s.series_key, s.title, s.config, s.created_at::text AS created_at, \
                    s.updated_at::text AS updated_at, c.canonical_url, c.enabled, \
                    c.last_scanned_at::text AS last_scanned_at, \
                    (SELECT count(*)::bigint FROM discovery_items di WHERE di.source_id = s.series_key) AS video_count, \
                    (SELECT count(*)::bigint FROM discovery_items di WHERE di.source_id = s.series_key AND di.status = 'discovered') AS pending_count \
             FROM series s JOIN discovery_cursors c ON c.source_id = s.series_key \
             WHERE s.content_type = 'playlist' \
             ORDER BY s.created_at DESC",
        )
        .fetch_all(&self.pool)
        .await
        .map_err(map_err)?;

        let mut out = Vec::with_capacity(rows.len());
        for row in rows {
            let id: String = row.try_get("series_key").map_err(map_err)?;
            let title: String = row.try_get("title").map_err(map_err)?;
            let config: Value = row.try_get("config").map_err(map_err)?;
            let canonical_url: String = row.try_get("canonical_url").map_err(map_err)?;
            let enabled: bool = row.try_get("enabled").map_err(map_err)?;
            let created_at: String = row.try_get("created_at").map_err(map_err)?;
            let last_scan: Option<String> = row.try_get("last_scanned_at").map_err(map_err)?;
            let video_count: i64 = row.try_get("video_count").map_err(map_err)?;
            let pending_count: i64 = row.try_get("pending_count").map_err(map_err)?;
            out.push(json!({
                "id": id,
                "name": title,
                "title": title,
                "url": config.get("url").and_then(Value::as_str).filter(|s| !s.is_empty()).unwrap_or(&canonical_url),
                "platform": "bilibili",
                "profile_id": config.get("profile_id").and_then(Value::as_str).unwrap_or(""),
                "channel_id": config.get("channel_id").and_then(Value::as_str).unwrap_or(""),
                "voice_id": config.get("voice_id").and_then(Value::as_str).unwrap_or(""),
                "active": enabled,
                "auto_process": config.get("auto_process").and_then(Value::as_bool).unwrap_or(true),
                "series_title_reuse": config.get("series_title_reuse").and_then(Value::as_bool).unwrap_or(false),
                "video_count": video_count,
                "pending_count": pending_count,
                "created_at": created_at,
                "last_scan": last_scan,
            }));
        }
        Ok(out)
    }

    pub(super) async fn compat_source_create_pg(
        &self,
        kind: &str,
        req: &Value,
    ) -> Result<Value, StoreError> {
        if kind != "short_film" && kind != "playlist" {
            return Err(StoreError::InvalidInput(format!(
                "unknown source kind {kind}"
            )));
        }
        let raw_urls: Vec<String> = req
            .get("urls")
            .and_then(Value::as_array)
            .map(|vals| {
                vals.iter()
                    .filter_map(|v| v.as_str().map(str::trim))
                    .filter(|s| !s.is_empty())
                    .map(str::to_string)
                    .collect()
            })
            .unwrap_or_default();
        let is_manual_urls = !raw_urls.is_empty();
        let mut manual_urls = Vec::new();
        if is_manual_urls {
            if raw_urls.len() > 200 {
                return Err(StoreError::InvalidInput("too many episode urls (max 200)".into()));
            }
            let mut seen = std::collections::HashSet::new();
            for candidate in raw_urls {
                if candidate.len() > 1024 {
                    return Err(StoreError::InvalidInput("episode url too long".into()));
                }
                let desc = discovery::classify_source(&candidate)
                    .map_err(|e| StoreError::InvalidInput(e.to_string()))?;
                if !matches!(desc.provider, discovery::SourceProvider::Bilibili) {
                    return Err(StoreError::InvalidInput(
                        "only Bilibili source URLs are supported".into(),
                    ));
                }
                if seen.insert(candidate.clone()) {
                    manual_urls.push(candidate);
                }
            }
        }
        let url = if is_manual_urls {
            manual_urls[0].clone()
        } else {
            let single = req
                .get("url")
                .and_then(Value::as_str)
                .map(str::trim)
                .filter(|s| !s.is_empty() && s.len() <= 1024)
                .ok_or_else(|| StoreError::InvalidInput("source url is required".into()))?;
            let desc = discovery::classify_source(single)
                .map_err(|e| StoreError::InvalidInput(e.to_string()))?;
            if !matches!(desc.provider, discovery::SourceProvider::Bilibili) {
                return Err(StoreError::InvalidInput(
                    "only Bilibili source URLs are supported".into(),
                ));
            }
            single.to_string()
        };
        let url = url.as_str();
        let prefix = if kind == "short_film" { "sf" } else { "pl" };
        let id = format!("{prefix}-{}", &Uuid::new_v4().simple().to_string()[..12]);
        let name = req
            .get("name")
            .and_then(Value::as_str)
            .map(str::trim)
            .filter(|s| !s.is_empty())
            .map(|s| s.chars().take(200).collect::<String>())
            .unwrap_or_else(|| {
                if kind == "short_film" {
                    format!("Short Film {id}")
                } else {
                    format!("Playlist {id}")
                }
            });
        let target_channels: Vec<String> = req
            .get("target_channels")
            .and_then(Value::as_array)
            .map(|vals| {
                vals.iter()
                    .filter_map(|v| v.as_str().map(str::trim))
                    .filter(|s| !s.is_empty() && s.len() <= 128)
                    .map(str::to_string)
                    .collect()
            })
            .unwrap_or_default();
        let excluded_episodes: Vec<i32> = req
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
            .unwrap_or_default();
        let intro_trim_seconds = match req.get("intro_trim_seconds") {
            None | Some(Value::Null) => 0.0,
            Some(v) => {
                let trim = v.as_f64().ok_or_else(|| {
                    StoreError::InvalidInput("invalid intro_trim_seconds".into())
                })?;
                if !trim.is_finite() || !(0.0..=86_400.0).contains(&trim) {
                    return Err(StoreError::InvalidInput(
                        "invalid intro_trim_seconds (must be 0..=86400)".into(),
                    ));
                }
                trim
            }
        };
        let voice_id = req
            .get("voice_id")
            .and_then(Value::as_str)
            .map(str::trim)
            .filter(|s| !s.is_empty())
            .map(str::to_string);
        let mut seen_langs = std::collections::HashSet::new();
        let mut target_languages: Vec<String> = req
            .get("target_languages")
            .and_then(Value::as_array)
            .map(|vals| {
                vals.iter()
                    .filter_map(|v| v.as_str())
                    .map(|s| s.trim().to_ascii_lowercase())
                    .filter(|s| {
                        !s.is_empty()
                            && s.len() <= 24
                            && s.bytes()
                                .all(|b| b.is_ascii_alphanumeric() || b == b'-' || b == b'_')
                            && seen_langs.insert(s.clone())
                    })
                    .collect()
            })
            .unwrap_or_default();
        if target_languages.is_empty() && !target_channels.is_empty() {
            target_languages = sqlx::query_scalar(
                "SELECT DISTINCT lower(config->>'language') FROM browser_profiles \
                 WHERE profile_id = ANY($1) AND COALESCE(config->>'language','') <> '' \
                 ORDER BY 1",
            )
            .bind(&target_channels)
            .fetch_all(&self.pool)
            .await
            .map_err(map_err)?;
        }
        if target_languages.is_empty() {
            target_languages.push("vi".into());
        }
        let workflow_mode = req
            .get("workflow_mode")
            .and_then(Value::as_str)
            .filter(|s| {
                matches!(
                    *s,
                    "subtitle_only" | "subtitle_translated" | "tts_dubbed" | "original_vocals"
                )
            })
            .unwrap_or("tts_dubbed")
            .to_string();
        let num_chunks = req
            .get("num_chunks")
            .and_then(Value::as_i64)
            .unwrap_or(0)
            .clamp(0, 128);
        let active = req.get("active").and_then(Value::as_bool).unwrap_or(true);
        let scan_interval = req
            .get("scan_interval")
            .and_then(Value::as_i64)
            .unwrap_or(1800)
            .clamp(60, 86_400);
        let profile_id = req
            .get("profile_id")
            .and_then(Value::as_str)
            .unwrap_or("")
            .to_string();
        let render_profile_id = req
            .get("render_profile_id")
            .or_else(|| req.get("profile_id"))
            .and_then(Value::as_str)
            .unwrap_or("0")
            .to_string();
        let series_config = json!({
            "url": url,
            "name": name,
            "voice_id": voice_id,
            "target_channels": target_channels,
            "excluded_episodes": excluded_episodes,
            "intro_trim_seconds": intro_trim_seconds,
            "status": if kind == "short_film" { "queued" } else { "ready" },
            "profile_id": profile_id,
            "render_profile_id": render_profile_id,
            "scan_interval": scan_interval,
            "workflow_mode": workflow_mode,
            "legacy": false,
        });
        let cursor_config = json!({
            "workflow_mode": workflow_mode,
            "num_chunks": num_chunks,
            "target_languages": target_languages,
            "target_channels": target_channels,
            "voice_id": voice_id,
            "excluded_episodes": excluded_episodes,
            "intro_trim_seconds": intro_trim_seconds,
            "name": name,
        });
        let enabled = if is_manual_urls {
            false
        } else if kind == "short_film" {
            true
        } else {
            active
        };
        let series_config = if is_manual_urls {
            let mut cfg = series_config;
            cfg["manual"] = json!(true);
            cfg
        } else {
            series_config
        };
        let mut tx = self.pool.begin().await.map_err(map_err)?;
        sqlx::query(
            "INSERT INTO series (series_key, title, content_type, subtitle_policy, config) \
             VALUES ($1, $2, $3, 'keep', $4)",
        )
        .bind(&id)
        .bind(&name)
        .bind(kind)
        .bind(sqlx::types::Json(&series_config))
        .execute(&mut *tx)
        .await
        .map_err(map_err)?;
        sqlx::query(
            "INSERT INTO discovery_cursors \
             (source_id, source_type, canonical_url, anchor_url, cursor_token, enabled, drip_interval_secs, next_scan_at, config) \
             VALUES ($1, $2, $3, $3, '', $4, $5, clock_timestamp() + interval '2 seconds', $6)",
        )
        .bind(&id)
        .bind(kind)
        .bind(url)
        .bind(enabled)
        .bind(scan_interval)
        .bind(sqlx::types::Json(&cursor_config))
        .execute(&mut *tx)
        .await
        .map_err(map_err)?;
        // Children are created in separate transactions, preserving the input positions.
        let batch_start: i64 = if is_manual_urls {
            sqlx::query_scalar("SELECT nextval('job_intake_seq') * 256")
                .fetch_one(&mut *tx)
                .await
                .map_err(map_err)?
        } else {
            0
        };
        tx.commit().await.map_err(map_err)?;

        let mut created_jobs = Vec::new();
        if is_manual_urls {
            let parsed_wf = match workflow_mode.as_str() {
                "subtitle_only" => crate::WorkflowMode::SubtitleOnly,
                "subtitle_translated" => crate::WorkflowMode::SubtitleTranslated,
                "original_vocals" => crate::WorkflowMode::OriginalVocals,
                _ => crate::WorkflowMode::TtsDubbed,
            };
            let series_title_reuse = req
                .get("series_title_reuse")
                .and_then(Value::as_bool)
                .unwrap_or(false);
            for (idx, ep_url) in manual_urls.iter().enumerate() {
                let ep_num = (idx + 1) as i32;
                let job_id = format!("sf_{}_{ep_num}", &Uuid::new_v4().simple().to_string()[..10]);
                let job_req = crate::CreateJobRequest {
                    job_id: job_id.clone(),
                    source_url: ep_url.clone(),
                    title: format!("{name} - Tập {ep_num}"),
                    target_languages: target_languages.clone(),
                    num_chunks: num_chunks as u32,
                    priority_boost: 0,
                    workflow_mode: Some(parsed_wf),
                    source_id: Some(id.clone()),
                    voice_id: voice_id.clone(),
                    target_channels: target_channels.clone(),
                    series_key: Some(id.clone()),
                    episode_number: Some(ep_num),
                    subtitle_policy: Some("keep".into()),
                    render_profile_id: Some(render_profile_id.clone()),
                    series_title_reuse,
                    intro_trim_seconds,
                };
                self.create_with_seq(job_req, true, Some(batch_start + idx as i64), true)
                    .await?;
                sqlx::query(
                    "INSERT INTO discovery_items \
                     (source_id, external_episode_id, episode_number, title, episode_url, subtitle_policy, status, job_id, payload) \
                     VALUES ($1, $2, $3, $4, $5, 'keep', 'queued', $6, $7)",
                )
                .bind(&id)
                .bind(format!("manual-{ep_num}"))
                .bind(ep_num)
                .bind(format!("Tập {ep_num}"))
                .bind(ep_url)
                .bind(&job_id)
                .bind(sqlx::types::Json(json!({ "manual": true })))
                .execute(&self.pool)
                .await
                .map_err(map_err)?;
                created_jobs.push(job_id);
            }
        }

        Ok(json!({
            "id": id,
            "playlist_id": id,
            "name": name,
            "url": url,
            "jobs_created": created_jobs,
            "message": if kind == "short_film" { "Short film created" } else { "Playlist created" },
        }))
    }

    pub(super) async fn compat_source_delete_pg(&self, id: &str) -> Result<bool, StoreError> {
        let mut tx = self.pool.begin().await.map_err(map_err)?;
        let deleted_cursor = sqlx::query("DELETE FROM discovery_cursors WHERE source_id = $1")
            .bind(id)
            .execute(&mut *tx)
            .await
            .map_err(map_err)?
            .rows_affected();
        let deleted_series = sqlx::query("DELETE FROM series WHERE series_key = $1")
            .bind(id)
            .execute(&mut *tx)
            .await
            .map_err(map_err)?
            .rows_affected();
        tx.commit().await.map_err(map_err)?;
        Ok(deleted_cursor > 0 || deleted_series > 0)
    }

    pub(super) async fn compat_source_update_pg(
        &self,
        id: &str,
        patch: &Value,
    ) -> Result<Option<Value>, StoreError> {
        let mut tx = self.pool.begin().await.map_err(map_err)?;
        let old_config = Self::series_config_tx(&mut tx, id).await?;
        let row = sqlx::query(
            "SELECT s.title, s.config, c.enabled, c.drip_interval_secs, c.config AS cursor_config \
             FROM series s JOIN discovery_cursors c ON c.source_id = s.series_key \
             WHERE s.series_key = $1",
        )
        .bind(id)
        .fetch_optional(&mut *tx)
        .await
        .map_err(map_err)?;
        let Some(row) = row else {
            return Ok(None);
        };
        let mut title: String = row.try_get("title").map_err(map_err)?;
        let mut config: Value = row.try_get("config").map_err(map_err)?;
        let mut enabled: bool = row.try_get("enabled").map_err(map_err)?;
        let mut scan_interval: i32 = row.try_get("drip_interval_secs").map_err(map_err)?;
        let mut cursor_config: Value = row.try_get("cursor_config").map_err(map_err)?;
        let Some(patch_obj) = patch.as_object() else {
            return Err(StoreError::InvalidInput("patch must be an object".into()));
        };
        if let Some(name) = patch_obj.get("name").and_then(Value::as_str) {
            title = name.chars().take(200).collect();
            if let Some(obj) = config.as_object_mut() {
                obj.insert("name".into(), json!(title));
            }
            if let Some(obj) = cursor_config.as_object_mut() {
                obj.insert("name".into(), json!(title));
            }
        }
        if let Some(active) = patch_obj
            .get("active")
            .or_else(|| patch_obj.get("enabled"))
            .and_then(Value::as_bool)
        {
            enabled = active;
        }
        if let Some(interval) = patch_obj.get("scan_interval").and_then(Value::as_i64) {
            scan_interval = interval.clamp(60, 86_400) as i32;
        }
        for key in [
            "target_channels",
            "voice_id",
            "excluded_episodes",
            "episode_range",
            "workflow_mode",
            "num_chunks",
            "target_languages",
            "intro_trim_seconds",
            "series_title_reuse",
            "auto_process",
            "profile_id",
            "render_profile_id",
        ] {
            if let Some(value) = patch_obj.get(key) {
                if let Some(obj) = cursor_config.as_object_mut() {
                    obj.insert(key.into(), value.clone());
                }
                if let Some(obj) = config.as_object_mut() {
                    obj.insert(key.into(), value.clone());
                }
            }
        }
        if let Some(status) = patch_obj.get("status") {
            if let Some(obj) = config.as_object_mut() {
                obj.insert("status".into(), status.clone());
            }
        }
        sqlx::query(
            "UPDATE series SET title = $2, config = $3, updated_at = now() WHERE series_key = $1",
        )
        .bind(id)
        .bind(&title)
        .bind(sqlx::types::Json(&config))
        .execute(&mut *tx)
        .await
        .map_err(map_err)?;
        if old_config.is_some_and(|old| {
            super::series::parse_excluded_episodes(&old)
                != super::series::parse_excluded_episodes(&config)
        }) {
            Self::clear_series_tx(&mut tx, id).await?;
        }
        sqlx::query(
            "UPDATE discovery_cursors SET enabled = $2, drip_interval_secs = $3, config = $4, \
             next_scan_at = clock_timestamp(), updated_at = now() WHERE source_id = $1",
        )
        .bind(id)
        .bind(enabled)
        .bind(scan_interval)
        .bind(sqlx::types::Json(&cursor_config))
        .execute(&mut *tx)
        .await
        .map_err(map_err)?;
        tx.commit().await.map_err(map_err)?;
        Ok(Some(json!({
            "id": id,
            "name": title,
            "active": enabled,
            "message": "updated",
        })))
    }

    pub(super) async fn compat_source_rescan_pg(&self, id: &str) -> Result<bool, StoreError> {
        let res = sqlx::query(
            "UPDATE discovery_cursors SET next_scan_at = clock_timestamp(), updated_at = now() \
             WHERE source_id = $1",
        )
        .bind(id)
        .execute(&self.pool)
        .await
        .map_err(map_err)?;
        Ok(res.rows_affected() > 0)
    }

    pub(super) async fn compat_source_videos_pg(
        &self,
        id: &str,
        limit: usize,
    ) -> Result<Vec<Value>, StoreError> {
        let rows = sqlx::query(
            "SELECT di.external_episode_id, di.episode_number, di.title, di.episode_url, \
                    di.status AS item_status, di.payload, \
                    j.job_id, j.status AS job_status, j.download_state, j.watermark_state, \
                    j.audio_chunk_state, j.updated_at::text AS updated_at, \
                    (SELECT CASE WHEN count(*) = 0 THEN 'pending' \
                                 WHEN bool_and(l.final_concat_state IN ('done','completed','ready_local')) THEN 'done' \
                                 WHEN bool_or(l.final_concat_state IN ('failed','dead_letter','error')) THEN 'failed' \
                                 ELSE 'running' END FROM job_language_states l WHERE l.job_id = j.job_id) AS final_concat_state, \
                    (SELECT CASE WHEN count(*) = 0 THEN 'pending' \
                                 WHEN bool_and(l.publish_state IN ('done','completed','uploaded','ready_local')) THEN 'done' \
                                 WHEN bool_or(l.publish_state IN ('failed','dead_letter','error')) THEN 'failed' \
                                 ELSE 'running' END FROM job_language_states l WHERE l.job_id = j.job_id) AS publish_state \
             FROM discovery_items di LEFT JOIN jobs j ON j.job_id = di.job_id \
             WHERE di.source_id = $1 \
             ORDER BY COALESCE((di.payload->>'order_index')::int, di.episode_number, 2147483647), \
                      di.discovered_at, di.external_episode_id \
             LIMIT $2",
        )
        .bind(id)
        .bind(limit.clamp(1, 1000) as i64)
        .fetch_all(&self.pool)
        .await
        .map_err(map_err)?;

        let mut out = Vec::with_capacity(rows.len());
        for row in rows {
            let external: String = row.try_get("external_episode_id").map_err(map_err)?;
            let payload: Value = row.try_get("payload").map_err(map_err)?;
            let item_status: String = row.try_get("item_status").map_err(map_err)?;
            let job_id: Option<String> = row.try_get("job_id").map_err(map_err)?;
            let job_status: Option<String> = row.try_get("job_status").map_err(map_err)?;
            let video_id = job_id.clone().unwrap_or_else(|| external.clone());
            let bvid = payload
                .get("bvid")
                .and_then(Value::as_str)
                .filter(|s| !s.is_empty())
                .or_else(|| external.split('?').next())
                .unwrap_or(&external)
                .to_string();
            let status = match job_status {
                Some(s) => ui_job_status(&s),
                None => match item_status.as_str() {
                    "skipped" => "skipped".into(),
                    _ => "queued".into(),
                },
            };
            let final_state: String = row.try_get("final_concat_state").map_err(map_err)?;
            let publish_state: String = row.try_get("publish_state").map_err(map_err)?;
            let duration = payload.get("duration").and_then(|v| {
                v.as_i64()
                    .or_else(|| v.as_str().and_then(|s| s.parse().ok()))
            });
            out.push(json!({
                "id": video_id,
                "video_id": video_id,
                "job_id": job_id,
                "bvid": bvid,
                "title": row.try_get::<String, _>("title").map_err(map_err)?,
                "video_title": row.try_get::<String, _>("title").map_err(map_err)?,
                "url": row.try_get::<String, _>("episode_url").map_err(map_err)?,
                "video_url": row.try_get::<String, _>("episode_url").map_err(map_err)?,
                "duration": duration,
                "duration_seconds": duration,
                "status": status,
                "download_state": ui_opt_state(row.try_get("download_state").map_err(map_err)?),
                "watermark_state": ui_opt_state(row.try_get("watermark_state").map_err(map_err)?),
                "audio_chunk_state": ui_opt_state(row.try_get("audio_chunk_state").map_err(map_err)?),
                "final_concat_state": ui_state(&final_state),
                "publish_state": ui_state(&publish_state),
                "updated_at": row.try_get::<Option<String>, _>("updated_at").map_err(map_err)?.unwrap_or_default(),
            }));
        }
        Ok(out)
    }

    pub(super) async fn compat_source_remove_video_pg(
        &self,
        source_id: &str,
        video_id: &str,
    ) -> Result<bool, StoreError> {
        let res = sqlx::query(
            "DELETE FROM discovery_items WHERE source_id = $1 \
             AND (external_episode_id = $2 OR job_id = $2 OR payload->>'bvid' = $2)",
        )
        .bind(source_id)
        .bind(video_id)
        .execute(&self.pool)
        .await
        .map_err(map_err)?;
        Ok(res.rows_affected() > 0)
    }

    pub(super) async fn compat_source_reorder_pg(
        &self,
        source_id: &str,
        video_ids: &[String],
    ) -> Result<bool, StoreError> {
        let mut tx = self.pool.begin().await.map_err(map_err)?;
        for (index, video_id) in video_ids.iter().enumerate() {
            sqlx::query(
                "UPDATE discovery_items SET payload = jsonb_set(COALESCE(payload, '{}'::jsonb), \
                 '{order_index}', to_jsonb($3::int), true) \
                 WHERE source_id = $1 AND (external_episode_id = $2 OR job_id = $2)",
            )
            .bind(source_id)
            .bind(video_id)
            .bind(index as i32)
            .execute(&mut *tx)
            .await
            .map_err(map_err)?;
        }
        tx.commit().await.map_err(map_err)?;
        Ok(true)
    }

    pub(super) async fn compat_profile_contact_pg(
        &self,
        profile_id: &str,
    ) -> Result<Option<Value>, StoreError> {
        let row =
            sqlx::query("SELECT platform, config FROM browser_profiles WHERE profile_id = $1")
                .bind(profile_id)
                .fetch_optional(&self.pool)
                .await
                .map_err(map_err)?;
        let Some(row) = row else {
            return Ok(None);
        };
        let platform: String = row.try_get("platform").map_err(map_err)?;
        if !platform.eq_ignore_ascii_case("tiktok") {
            return Ok(None);
        }
        let config: Value = row.try_get("config").map_err(map_err)?;
        let get = |key: &str| {
            config
                .get(key)
                .and_then(Value::as_str)
                .unwrap_or("")
                .to_string()
        };
        Ok(Some(json!({
            "account_email": get("account_email"),
            "account_mobile": get("account_mobile"),
            "account_handle": get("account_handle"),
        })))
    }
}
