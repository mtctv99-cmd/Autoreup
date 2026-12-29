use domain::{BackpressureSnapshot, PipelineStage};
use serde_json::{json, Value};
use sqlx::{Postgres, Row, Transaction};
use uuid::Uuid;

use super::{local_graph, map_err, parse_stage, sql, GraphJob, PgStore};
use crate::store::ControlPlaneStore;
use crate::{ClaimRequest, ClaimedTask, HeartbeatRequest, HeartbeatResponse, StoreError};

#[derive(Debug, Clone)]
pub(super) struct LeaseInfo {
    pub(super) task_id: i64,
    pub(super) job_id: String,
    pub(super) stage: PipelineStage,
    pub(super) language: String,
    pub(super) item_key: String,
    pub(super) chunk: Option<i32>,
    pub(super) payload: Value,
    pub(super) retry_count: u32,
    pub(super) task_revision: i64,
    pub(super) job_revision: Option<i64>,
}

fn legacy_default_render_config() -> Value {
    json!({
        "zoom": 1.0,
        "platform_zoom": {
            "youtube": 1.0,
            "tiktok": 1.0,
            "facebook": 1.0
        },
        "flip": false,
        "remove_sub": true,
        "remove_watermark": true,
        "final_speed": 1.0,
        "logo": {
            "enabled": true,
            "path": "data/assets/logo.png",
            "scale": 0.28,
            "opacity": 0.85,
            "margin_h": 22,
            "margin_v": 20
        },
        "sticker": {
            "enabled": true,
            "mode": "sprite_trucks",
            "path": "data/assets/truck_sprite.png",
            "sprite_count": 4,
            "sprite_spacing_seconds": 4.0,
            "sprite_travel_seconds": 6.0,
            "sprite_height_font_ratio": 1.88,
            "margin": 0
        },
        "ai_badge": {
            "enabled": true,
            "text": "16+ | NÃƒÆ’Ã‚Â¡Ãƒâ€šÃ‚Â»ÃƒÂ¢Ã¢â‚¬Å¾Ã‚Â¢i dung ÃƒÆ’Ã¢â‚¬Å¾ÃƒÂ¢Ã¢â€šÂ¬Ã‹Å“ÃƒÆ’Ã¢â‚¬Â Ãƒâ€šÃ‚Â°ÃƒÆ’Ã‚Â¡Ãƒâ€šÃ‚Â»Ãƒâ€šÃ‚Â£c tÃƒÆ’Ã‚Â¡Ãƒâ€šÃ‚ÂºÃƒâ€šÃ‚Â¡o bÃƒÆ’Ã‚Â¡Ãƒâ€šÃ‚Â»Ãƒâ€¦Ã‚Â¸i AI",
            "badge_text": "AI",
            "badge_color": "#0066FF",
            "bar_height": 34,
            "margin_x": 18,
            "margin_y": 18
        },
        "subtitle": {
            "font_family": "Arial",
            "font_size": 32,
            "plain": true,
            "primary_color": "#FFFFFF",
            "outline_color": "#000000",
            "outline_width": 2,
            "shadow": 2,
            "margin_v": 50,
            "bold": true
        }
    })
}

fn deep_merge_json(base: &mut Value, overlay: &Value) {
    if let (Some(b), Some(o)) = (base.as_object_mut(), overlay.as_object()) {
        for (k, v) in o {
            if v.is_object() {
                if let Some(existing) = b.get_mut(k).filter(|e| e.is_object()) {
                    deep_merge_json(existing, v);
                    continue;
                }
            }
            b.insert(k.clone(), v.clone());
        }
    }
}

fn parse_opt_f64(v: Option<&Value>) -> Option<f64> {
    match v? {
        Value::Number(n) => n.as_f64().filter(|f| f.is_finite()),
        Value::String(s) => s.trim().parse::<f64>().ok().filter(|f| f.is_finite()),
        _ => None,
    }
}

fn parse_opt_bool(v: Option<&Value>) -> Option<bool> {
    match v? {
        Value::Bool(b) => Some(*b),
        Value::String(s) => match s.trim().to_ascii_lowercase().as_str() {
            "true" | "1" | "yes" => Some(true),
            "false" | "0" | "no" => Some(false),
            _ => None,
        },
        _ => None,
    }
}

pub(super) fn resolve_render_config_for_channel(
    defaults: Option<&Value>,
    platform: Option<&str>,
    channel_cfg: Option<&Value>,
) -> Value {
    let mut out = legacy_default_render_config();
    if let Some(user_rc) = defaults {
        deep_merge_json(&mut out, user_rc);
    }
    if let Some(plat) = platform.map(|s| s.trim().to_ascii_lowercase()) {
        if let Some(pz) = out
            .get("platform_zoom")
            .and_then(|m| m.get(&plat))
            .and_then(Value::as_f64)
            .filter(|z| z.is_finite() && (1.0..=3.0).contains(z))
        {
            out["zoom"] = json!(pz);
        }
    }
    if let Some(cfg) = channel_cfg {
        if let Some(style) = local_graph::subtitle_overrides(cfg) {
            if !out["subtitle"].is_object() {
                out["subtitle"] = json!({});
            }
            deep_merge_json(&mut out["subtitle"], &style);
        }
        if let Some(z) = parse_opt_f64(cfg.get("zoom")).filter(|z| (1.0..=3.0).contains(z)) {
            out["zoom"] = json!(z);
        }
        if let Some(f) = parse_opt_bool(cfg.get("flip")) {
            out["flip"] = json!(f);
        }
        if let Some(rs) = parse_opt_bool(cfg.get("remove_sub")) {
            out["remove_sub"] = json!(rs);
        }
        if let Some(rw) = parse_opt_bool(cfg.get("remove_watermark")) {
            out["remove_watermark"] = json!(rw);
        }
        for key in ["inpaint_engine", "inpaint_regions"] {
            if let Some(value) = cfg.get(key).filter(|value| !value.is_null()) {
                out[key] = value.clone();
            }
        }
        if let Some(sp) = parse_opt_f64(cfg.get("final_speed")).filter(|s| (0.5..=2.0).contains(s))
        {
            out["final_speed"] = json!(sp);
        }
    }
    out
}

fn final_overlay_lane<'a>(
    language: &'a str,
    payload: &'a Value,
    outputs: &[local_graph::ChannelOutput],
) -> Result<&'a str, StoreError> {
    let lane = match payload.get("overlay_lane") {
        None => language,
        Some(value) => value.as_str().unwrap_or_default(),
    };
    let valid = if outputs.is_empty() {
        lane == language
    } else {
        outputs
            .iter()
            .any(|o| o.lane == language && o.overlay_owner() == lane)
            && outputs
                .iter()
                .any(|o| o.lane == lane && o.overlay_lane.is_none())
    };
    if lane.trim().is_empty() || !valid {
        return Err(StoreError::Conflict("invalid final overlay owner".into()));
    }
    Ok(lane)
}

impl PgStore {
    pub(super) async fn final_overlay_lane_tx<'a>(
        tx: &mut Transaction<'_, Postgres>,
        job_id: &str,
        language: &'a str,
        payload: &'a Value,
    ) -> Result<&'a str, StoreError> {
        let sqlx::types::Json(mut outputs):sqlx::types::Json<Vec<local_graph::ChannelOutput>>=sqlx::query_scalar("SELECT COALESCE(intake_request->'outputs', '[]'::jsonb) FROM jobs WHERE job_id = $1").bind(job_id).fetch_one(&mut **tx).await.map_err(map_err)?;
        local_graph::retain_producers(&mut outputs);
        final_overlay_lane(language, payload, &outputs)
    }

    pub(super) async fn resolve_claim_inputs(
        &self,
        tx: &mut Transaction<'_, Postgres>,
        job_id: &str,
        stage: PipelineStage,
        language: &str,
        has_mode: bool,
        payload: &mut Value,
    ) -> Result<(), StoreError> {
        if self.artifact_root.is_some()
            && matches!(stage, PipelineStage::Stt | PipelineStage::FinalConcat)
        {
            let keys: Vec<String> = if stage == PipelineStage::Stt {
                vec![serde_json::from_value(payload["audio"]["path"].clone())
                    .map_err(|_| StoreError::Unavailable("STT input reference missing".into()))?]
            } else {
                serde_json::from_value(payload["inputs"].clone())
                    .map_err(|_| StoreError::Unavailable("final input references missing".into()))?
            };
            let input_stage = if stage == PipelineStage::Stt {
                "audio_chunk"
            } else {
                "overlay_chunk"
            };
            let input_lane = if stage == PipelineStage::FinalConcat {
                Self::final_overlay_lane_tx(tx, job_id, language, payload).await?
            } else {
                language
            };
            payload["input_artifacts"] =
                json!(Self::artifact_refs(tx, &keys, job_id, input_stage, input_lane).await?);
            if let Some(audio) = payload["dubbed_audio"].as_array() {
                let keys = audio
                    .iter()
                    .filter_map(|item| item["path"].as_str().map(str::to_owned))
                    .collect::<Vec<_>>();
                payload["dubbed_artifacts"] = json!(
                    Self::artifact_refs(
                        tx,
                        &keys,
                        job_id,
                        "tts",
                        payload["tts_lane"].as_str().unwrap_or(language)
                    )
                    .await?
                );
            }
        }
        if self.artifact_root.is_some()
            && has_mode
            && matches!(
                stage,
                PipelineStage::SeparateAudio
                    | PipelineStage::AudioChunk
                    | PipelineStage::Metadata
                    | PipelineStage::Watermark
                    | PipelineStage::Thumbnail
                    | PipelineStage::CleanChunk
                    | PipelineStage::OverlayChunk
                    | PipelineStage::FinalConcat
            )
        {
            let key = payload["source_artifact_path"]
                .as_str()
                .ok_or_else(|| {
                    StoreError::Unavailable(
                        "source artifact missing; roll back from job_init".into(),
                    )
                })?
                .to_owned();
            payload["source_artifacts"] =
                json!(Self::artifact_refs(tx, &[key], job_id, "job_init", "").await?);
        }
        if self.artifact_root.is_some() && stage == PipelineStage::OverlayChunk {
            if let Some(key) = payload["clean_artifact_path"].as_str().map(str::to_owned) {
                payload["clean_artifacts"] = json!(
                    Self::artifact_refs(
                        tx,
                        &[key],
                        job_id,
                        "clean_chunk",
                        payload["clean_lane"].as_str().unwrap_or_default()
                    )
                    .await?
                );
            }
        }
        if self.artifact_root.is_some() && stage == PipelineStage::FinalConcat {
            if let Some(key) = payload["accompaniment_artifact_path"]
                .as_str()
                .map(str::to_owned)
            {
                payload["accompaniment_artifacts"] =
                    json!(Self::artifact_refs(tx, &[key], job_id, "separate_audio", "").await?);
            }
        }
        if self.artifact_root.is_some() && stage == PipelineStage::JobInit {
            if let Some(key) = payload["source_artifact_path"].as_str().map(str::to_owned) {
                payload["source_artifacts"] =
                    json!(Self::artifact_refs(tx, &[key], job_id, "download", "").await?);
            }
        }
        Ok(())
    }

    async fn resolve_render_config_tx(
        tx: &mut Transaction<'_, Postgres>,
        job: &sqlx::postgres::PgRow,
        config: &Value,
        language: &str,
        channel: Option<&Value>,
    ) -> Result<Value, StoreError> {
        let user_rc = config
            .get("settings")
            .and_then(|s| s.get("defaults"))
            .and_then(|d| d.get("render_config"));
        let channels: Vec<String> = if let Some(channel) = channel {
            channel.as_str().map(String::from).into_iter().collect()
        } else {
            job.try_get::<Option<Value>, _>("target_channels")
                .ok()
                .flatten()
                .and_then(|v| serde_json::from_value(v).ok())
                .unwrap_or_default()
        };
        if channels.is_empty() {
            return Ok(resolve_render_config_for_channel(user_rc, None, None));
        }
        let rows = sqlx::query(
            "SELECT profile_id, platform, config FROM browser_profiles WHERE profile_id = ANY($1) ORDER BY profile_id",
        )
        .bind(&channels)
        .fetch_all(&mut **tx)
        .await
        .map_err(map_err)?;
        let lang_lower = language.trim().to_ascii_lowercase();
        let chosen = rows
            .iter()
            .find(|r| {
                r.try_get::<Value, _>("config")
                    .ok()
                    .and_then(|c| {
                        c.get("language")
                            .and_then(Value::as_str)
                            .map(str::to_ascii_lowercase)
                    })
                    .as_deref()
                    == Some(lang_lower.as_str())
            })
            .or_else(|| rows.first());
        match chosen {
            Some(row) => {
                let plat: String = row.try_get("platform").map_err(map_err)?;
                let cfg: Value = row.try_get("config").map_err(map_err)?;
                Ok(resolve_render_config_for_channel(
                    user_rc,
                    Some(&plat),
                    Some(&cfg),
                ))
            }
            None => Ok(resolve_render_config_for_channel(user_rc, None, None)),
        }
    }

    pub(super) async fn verify_lease_tx(
        tx: &mut Transaction<'_, Postgres>,
        task_id: u64,
        lease_id: Uuid,
        fencing_token: u64,
    ) -> Result<LeaseInfo, StoreError> {
        let task_id_i = task_id as i64;
        Self::lock_task_job(tx, task_id).await?;
        let row = sqlx::query(
            "SELECT t.id, t.job_id, t.stage, t.language, t.item_key, t.task_revision, \
                    t.fencing_token AS task_fencing_token, t.status, t.retry_count, \
                    t.job_revision, t.chunk_index, t.payload, \
                    COALESCE(r.revision, 0) AS current_revision, \
                    l.lease_id AS lease_uuid, l.fencing_token AS lease_fencing_token, \
                    l.expires_at, (l.expires_at <= clock_timestamp()) AS expired \
             FROM stage_tasks t \
             JOIN stage_leases l ON l.task_id = t.id \
             LEFT JOIN stage_revisions r \
               ON r.job_id = t.job_id AND r.stage = t.stage AND r.language = t.language \
             WHERE t.id = $1 \
             FOR UPDATE OF t, l",
        )
        .bind(task_id_i)
        .fetch_optional(&mut **tx)
        .await
        .map_err(map_err)?;

        let Some(row) = row else {
            let exists: Option<String> =
                sqlx::query_scalar("SELECT status FROM stage_tasks WHERE id = $1")
                    .bind(task_id_i)
                    .fetch_optional(&mut **tx)
                    .await
                    .map_err(map_err)?;
            return match exists {
                None => Err(StoreError::NotFound(format!("task {task_id}"))),
                Some(status) => Err(StoreError::Conflict(format!(
                    "task {task_id} is {status}, not leased"
                ))),
            };
        };

        let status_raw: String = row.try_get("status").map_err(map_err)?;
        if status_raw != "leased" {
            return Err(StoreError::Conflict(format!(
                "task {task_id} is {status_raw}, not leased"
            )));
        }
        let lease_uuid: Uuid = row.try_get("lease_uuid").map_err(map_err)?;
        if lease_uuid != lease_id {
            return Err(StoreError::Conflict(format!(
                "stale lease: expected {lease_uuid}, got {lease_id}"
            )));
        }
        let lease_fencing: i64 = row.try_get("lease_fencing_token").map_err(map_err)?;
        let task_fencing: i64 = row.try_get("task_fencing_token").map_err(map_err)?;
        if lease_fencing as u64 != fencing_token || task_fencing as u64 != fencing_token {
            return Err(StoreError::Conflict(format!(
                "stale fencing token: expected {lease_fencing}, got {fencing_token}"
            )));
        }
        let expired: bool = row.try_get("expired").map_err(map_err)?;
        if expired {
            return Err(StoreError::Conflict(format!(
                "lease expired for task {task_id}"
            )));
        }
        let stage_raw: String = row.try_get("stage").map_err(map_err)?;
        let stage = parse_stage(&stage_raw)?;
        let language: String = row.try_get("language").map_err(map_err)?;
        let task_revision: i64 = row.try_get("task_revision").map_err(map_err)?;
        let current_revision: i64 = row.try_get("current_revision").map_err(map_err)?;
        if task_revision != current_revision {
            return Err(StoreError::Conflict(format!(
                "obsolete stage revision for {stage:?} ({language}): current {current_revision}, task {task_revision}"
            )));
        }

        Ok(LeaseInfo {
            task_id: task_id_i,
            job_id: row.try_get("job_id").map_err(map_err)?,
            stage,
            language,
            item_key: row.try_get("item_key").map_err(map_err)?,
            chunk: row.try_get("chunk_index").map_err(map_err)?,
            payload: row.try_get("payload").map_err(map_err)?,
            task_revision,
            job_revision: row.try_get("job_revision").map_err(map_err)?,
            retry_count: row
                .try_get::<i32, _>("retry_count")
                .map_err(map_err)?
                .max(0) as u32,
        })
    }

    pub(super) fn validate_registration(req: &ClaimRequest) -> Result<(), StoreError> {
        if req.stages.is_empty() {
            return Err(StoreError::InvalidInput("stages cannot be empty".into()));
        }
        let valid_id = |s: &str| {
            s.len() <= 100
                && s.bytes()
                    .all(|b| b.is_ascii_alphanumeric() || b"-_.".contains(&b))
        };
        if req.worker_id.is_empty()
            || !valid_id(&req.worker_id)
            || !valid_id(&req.node_id)
            || req.stages.len() > 32
        {
            return Err(StoreError::InvalidInput(
                "invalid worker identity or stage list".into(),
            ));
        }
        Ok(())
    }

    pub(super) async fn claim_tasks_pg(
        &self,
        req: ClaimRequest,
        identity: Option<&crate::models::WorkerIdentity>,
    ) -> Result<Vec<ClaimedTask>, StoreError> {
        self.require_configured_volume()?;
        Self::validate_registration(&req)?;
        let max_tasks = req.max_tasks.clamp(1, 256) as i64;
        let ttl_secs = req.lease_ttl_secs.clamp(5, 3_600) as i64;

        let mut stage_names: Vec<_> = req.stages.iter().map(|stage| stage.as_str()).collect();
        if stage_names.iter().any(|s| {
            matches!(
                *s,
                "download" | "job_init" | "clean_chunk" | "separate_audio"
            )
        }) {
            let space = self.disk_space().await;
            let low = if let Some(free) = identity.and_then(|id| id.free_disk_mb) {
                let minimum = identity
                    .and_then(|id| id.min_disk_headroom_mb)
                    .unwrap_or(2048);
                free < minimum || space.0.is_some_and(|f| f < space.1)
            } else {
                self.low_disk(&req.node_id, space).await?
            };
            if low {
                stage_names.retain(|s| {
                    !matches!(
                        *s,
                        "download" | "job_init" | "clean_chunk" | "separate_audio"
                    )
                });
            }
        }
        self.reap_expired_leases().await?;
        let mut tx = self.pool.begin().await.map_err(map_err)?;
        Self::register_identity(&mut tx, &req, identity).await?;

        // Serialize admission with global drain so a claim cannot cross its acknowledgement.
        Self::lock_admission(&mut tx).await?;
        let draining_all = Self::fetch_flag_tx(&mut tx, "draining_all")
            .await?
            .and_then(|v| v.as_bool())
            .unwrap_or(false);
        if draining_all {
            tx.commit().await.map_err(map_err)?;
            return Ok(Vec::new());
        }

        let profile = req.stt_profile.as_str();
        let key = format!("was_tts_throttled:{profile}");
        let was = Self::fetch_flag_tx(&mut tx, &key)
            .await?
            .and_then(|v| v.as_bool())
            .unwrap_or(false);
        let active_jobs: i64 = sqlx::query_scalar(sql::ACTIVE_JOBS_SQL)
            .fetch_one(&mut *tx)
            .await
            .map_err(map_err)?;
        let mut remaining_starts = self
            .backpressure
            .max_active_jobs
            .saturating_sub(active_jobs as usize);
        let (tts, overlay): (i64, i64) = sqlx::query_as(sql::BACKLOG_SQL)
            .bind(profile)
            .bind(remaining_starts > 0)
            .fetch_one(&mut *tx)
            .await
            .map_err(map_err)?;
        let snap = BackpressureSnapshot {
            pending_tts_segments: tts as usize,
            pending_overlay_chunks: overlay as usize,
            active_jobs: active_jobs as usize,
        };
        let throttled = self.backpressure.tts_throttled(snap, was);
        if throttled != was {
            Self::set_flag_tx(&mut tx, &key, &Value::Bool(throttled)).await?;
        }
        let overlay_full =
            snap.pending_overlay_chunks >= self.backpressure.max_pending_overlay_chunks;
        let mut claimed = Vec::new();
        let mut seen = Vec::<i64>::new();
        // A locked job, stale candidate or newly closed series gate must not waste a slot.
        while claimed.len() < max_tasks as usize {
            let candidates: Vec<(i64, String, f64)> = sqlx::query_as(sql::CLAIM_CANDIDATES_SQL)
                .bind(profile)
                .bind(remaining_starts > 0)
                .bind(&stage_names)
                .bind(&seen)
                .bind(overlay_full)
                .bind(throttled)
                .bind((max_tasks - claimed.len() as i64).max(16))
                .fetch_all(&mut *tx)
                .await
                .map_err(map_err)?;
            if candidates.is_empty() {
                break;
            }
            seen.extend(candidates.iter().map(|(id, _, _)| *id));

            // Gravity cannot execute a lock-producing CTE. Lock jobs then tasks explicitly.
            let job_ids: Vec<_> = candidates.iter().map(|(_, job, _)| job.clone()).collect();
            let jobs = sqlx::query(sql::LOCK_CLAIM_JOBS_SQL)
                .bind(&job_ids)
                .fetch_all(&mut *tx)
                .await
                .map_err(map_err)?
                .into_iter()
                .map(|row| Ok((row.try_get::<String, _>("job_id").map_err(map_err)?, row)))
                .collect::<Result<std::collections::HashMap<_, _>, StoreError>>()?;
            let ids: Vec<_> = candidates
                .iter()
                .filter(|(_, job, _)| jobs.contains_key(job))
                .map(|(id, _, _)| *id)
                .collect();
            if ids.is_empty() {
                continue;
            }
            let mut rows = sqlx::query(sql::LOCK_CLAIM_TASKS_SQL)
                .bind(&ids)
                .fetch_all(&mut *tx)
                .await
                .map_err(map_err)?
                .into_iter()
                .map(|row| Ok((row.try_get::<i64, _>("id").map_err(map_err)?, row)))
                .collect::<Result<std::collections::HashMap<_, _>, StoreError>>()?;
            let blocked: Vec<i64> = sqlx::query_scalar(
                "SELECT d.task_id FROM task_dependencies d JOIN stage_tasks t ON t.id = d.task_id \
                 WHERE d.task_id = ANY($1::bigint[]) AND d.barrier_generation = t.barrier_generation AND NOT d.satisfied",
            )
            .bind(&ids)
            .fetch_all(&mut *tx)
            .await
            .map_err(map_err)?;

            let mut started = std::collections::HashSet::new();
            for (id, job_id, priority_score) in candidates {
                if claimed.len() == max_tasks as usize {
                    break;
                }
                let Some(row) = rows.remove(&id) else {
                    continue;
                };
                let job = &jobs[&job_id];
                let status: &str = job.try_get("status").map_err(map_err)?;
                let stage_raw: String = row.try_get("stage").map_err(map_err)?;
                let stage = parse_stage(&stage_raw)?;
                let language: String = row.try_get("language").map_err(map_err)?;
                let item_key: String = row.try_get("item_key").map_err(map_err)?;
                let task_revision: i64 = row.try_get("task_revision").map_err(map_err)?;
                if !req.stages.contains(&stage)
                    || blocked.contains(&id)
                    || (status == "ready_local"
                        && !matches!(
                            stage,
                            PipelineStage::Thumbnail
                                | PipelineStage::Metadata
                                | PipelineStage::Watermark
                        ))
                {
                    continue;
                }
                if !Self::series_final_concat_gate_tx(&mut tx, id, &job_id, stage, &language)
                    .await?
                {
                    continue;
                }
                let mode = GraphJob::mode_from_row(job)?;
                let config_id: Option<i64> = job.try_get("config_version_id").map_err(map_err)?;
                let config = match config_id {
                    Some(version_id) => sqlx::query_scalar::<_, Value>(
                        "SELECT jsonb_build_object('version_id', id, 'settings', settings) \
                         FROM config_versions WHERE id = $1",
                    )
                    .bind(version_id)
                    .fetch_one(&mut *tx)
                    .await
                    .map_err(map_err)?,
                    None => Value::Null,
                };
                if mode.is_some()
                    && config["settings"]["stt_profile"].as_str() != Some(req.stt_profile.as_str())
                {
                    continue;
                }
                if !self.backpressure.allows_workflow(
                    stage,
                    mode.map(|m| m.as_str()),
                    snap,
                    throttled,
                ) {
                    continue;
                }
                let parked: bool = job.try_get("admission_parked").map_err(map_err)?;
                if (status == "pending" || parked)
                    && status != "ready_local"
                    && started.insert(job_id.clone())
                {
                    let already_live = parked && sqlx::query_scalar::<_, bool>(
                        "SELECT EXISTS (SELECT 1 FROM stage_tasks WHERE job_id=$1 AND status='leased')",
                    ).bind(&job_id).fetch_one(&mut *tx).await.map_err(map_err)?;
                    if !already_live {
                        if remaining_starts == 0 {
                            started.remove(&job_id);
                            continue;
                        }
                        remaining_starts -= 1;
                    }
                }
                let mut payload: Value = row.try_get("payload").map_err(map_err)?;
                let job_revision: Option<i64> = row.try_get("job_revision").map_err(map_err)?;

                let fencing: i64 = sqlx::query_scalar(
                    "UPDATE stage_tasks SET status = 'leased', fencing_token = fencing_token + 1, \
                     updated_at = now() WHERE id = $1 AND status = 'pending' RETURNING fencing_token",
                )
                .bind(id)
                .fetch_one(&mut *tx)
                .await
                .map_err(map_err)?;

                let lease_row = sqlx::query(
                    "INSERT INTO stage_leases (lease_id, task_id, fencing_token, worker_id, node_id, boot_id, worker_boot_id, expires_at) \
                     VALUES (gen_random_uuid(), $1, $2, $3, $4, $6, $7, clock_timestamp() + ($5::bigint * interval '1 second')) \
                     RETURNING lease_id, (EXTRACT(EPOCH FROM expires_at) * 1000)::bigint AS expires_at_ms",
                )
                .bind(id)
                .bind(fencing)
                .bind(&req.worker_id)
                .bind(&req.node_id)
                .bind(ttl_secs)
                .bind(identity.map(|id|id.boot_id))
                .bind(identity.map(|id|id.worker_boot_id))
                .fetch_one(&mut *tx)
                .await
                .map_err(map_err)?;
                let lease_id: Uuid = lease_row.try_get("lease_id").map_err(map_err)?;
                sqlx::query(
                    "INSERT INTO task_attempts (task_id, lease_id, fencing_token, worker_id, node_id, status) \
                     VALUES ($1, $2, $3, $4, $5, 'leased')",
                )
                .bind(id)
                .bind(lease_id)
                .bind(fencing)
                .bind(&req.worker_id)
                .bind(&req.node_id)
                .execute(&mut *tx)
                .await
                .map_err(map_err)?;
                if job_revision.is_some() {
                    payload["config"] = config;
                    self.resolve_claim_inputs(
                        &mut tx,
                        &job_id,
                        stage,
                        &language,
                        mode.is_some(),
                        &mut payload,
                    )
                    .await?;
                    if let Some(path) = local_graph::output_path(
                        stage,
                        id as u64,
                        task_revision as u64,
                        lease_id,
                        mode,
                    ) {
                        payload["output_path"] = Value::String(path);
                    }
                    if stage == PipelineStage::FinalConcat && self.artifact_root.is_some() {
                        let series = self
                            .series_concat_payload_tx(&mut tx, &job_id, &language, lease_id)
                            .await?;
                        // Replace the snapshot on every retry, including no-plan claims.
                        let previous = payload
                            .as_object_mut()
                            .and_then(|obj| obj.remove("series_concat"));
                        if series.is_some() || previous.is_some() {
                            sqlx::query("UPDATE stage_tasks SET payload=jsonb_set(payload, '{series_concat}', $2) WHERE id=$1")
                            .bind(id).bind(json!(&series)).execute(&mut *tx).await.map_err(map_err)?;
                        }
                        if let Some(series) = series {
                            payload["series_concat"] = series;
                        }
                    }
                    if matches!(
                        stage,
                        PipelineStage::CleanChunk
                            | PipelineStage::OverlayChunk
                            | PipelineStage::FinalConcat
                            | PipelineStage::Watermark
                    ) && payload.get("channel_config").is_some()
                    {
                        payload["render_config"] = resolve_render_config_for_channel(
                            payload["config"].pointer("/settings/defaults/render_config"),
                            payload["channel_config"]["platform"].as_str(),
                            payload.get("channel_config"),
                        );
                    } else if matches!(
                        stage,
                        PipelineStage::Watermark
                            | PipelineStage::OverlayChunk
                            | PipelineStage::FinalConcat
                    ) {
                        payload["render_config"] = Self::resolve_render_config_tx(
                            &mut tx,
                            job,
                            &payload["config"],
                            &language,
                            payload.get("channel_id"),
                        )
                        .await?;
                    }
                }
                let expires_at_ms: i64 = lease_row.try_get("expires_at_ms").map_err(map_err)?;

                sqlx::query(
                    "UPDATE jobs SET status = CASE WHEN status = 'pending' THEN 'running' ELSE status END, \
                     admission_parked = false, updated_at = now() WHERE job_id = $1 AND (status = 'pending' OR admission_parked)",
                )
                .bind(&job_id)
                .execute(&mut *tx)
                .await
                .map_err(map_err)?;

                Self::insert_event_tx(
                    &mut tx,
                    &job_id,
                    Some(id),
                    stage,
                    &language,
                    &item_key,
                    "pending",
                    "leased",
                    &format!("worker:{}", req.worker_id),
                    Some(fencing),
                    None,
                    None,
                    &serde_json::json!({ "lease_id": lease_id }),
                )
                .await?;

                claimed.push(ClaimedTask {
                    task_id: id as u64,
                    job_id,
                    stage,
                    language,
                    chunk_index: row.try_get("chunk_index").map_err(map_err)?,
                    segment_index: row.try_get("segment_index").map_err(map_err)?,
                    item_key,
                    task_revision: task_revision.max(0) as u64,
                    lease_id,
                    fencing_token: fencing.max(0) as u64,
                    lease_ttl_secs: ttl_secs as u64,
                    lease_expires_at_ms: expires_at_ms,
                    priority_score,
                    payload,
                });
            }
        }

        tx.commit().await.map_err(map_err)?;
        Ok(claimed)
    }

    pub(super) async fn heartbeat_pg(
        &self,
        req: HeartbeatRequest,
    ) -> Result<HeartbeatResponse, StoreError> {
        let mut tx = self.pool.begin().await.map_err(map_err)?;
        let info =
            Self::verify_lease_tx(&mut tx, req.task_id, req.lease_id, req.fencing_token).await?;
        self.require_configured_volume()?;
        let ttl_secs = req.lease_ttl_secs.unwrap_or(60).clamp(5, 3_600) as i64;

        let row = sqlx::query(
            "UPDATE stage_leases SET heartbeat_at = now(), progress_pct = $1, \
             expires_at = clock_timestamp() + ($2::bigint * interval '1 second') \
             WHERE task_id = $3 AND lease_id = $4 AND fencing_token = $5 \
             RETURNING (EXTRACT(EPOCH FROM expires_at) * 1000)::bigint AS expires_at_ms",
        )
        .bind(req.progress_pct)
        .bind(ttl_secs)
        .bind(info.task_id)
        .bind(req.lease_id)
        .bind(req.fencing_token as i64)
        .fetch_one(&mut *tx)
        .await
        .map_err(map_err)?;
        let expires_at_ms: i64 = row.try_get("expires_at_ms").map_err(map_err)?;

        let renewed: i64 = sqlx::query_scalar(
            "WITH updated AS ( \
                UPDATE nvenc_slots SET expires_at = now() + ($1::bigint * interval '1 second') \
                WHERE lease_id = $2 AND fencing_token = $3 RETURNING 1 \
             ) SELECT count(*) FROM updated",
        )
        .bind(ttl_secs)
        .bind(req.lease_id)
        .bind(req.fencing_token as i64)
        .fetch_one(&mut *tx)
        .await
        .map_err(map_err)?;

        tx.commit().await.map_err(map_err)?;
        sqlx::query(
            "UPDATE worker_registry w SET last_seen_at = clock_timestamp() \
             FROM stage_leases l WHERE l.worker_id = w.worker_id AND l.node_id = w.node_id \
               AND l.task_id = $1 AND l.lease_id = $2 AND l.fencing_token = $3 AND l.expires_at > clock_timestamp()",
        )
        .bind(info.task_id)
        .bind(req.lease_id)
        .bind(req.fencing_token as i64)
        .execute(&self.pool)
        .await
        .map_err(map_err)?;
        Ok(HeartbeatResponse {
            lease_expires_at_ms: expires_at_ms,
            renewed_gpu_slots: renewed.max(0) as usize,
        })
    }
}

#[test]
fn intake_isolates_subtitle_styles_and_leases_inherit_missing_fields() {
    let defaults = json!({"subtitle":{"plain":false,"font_size":41,"bold":true}});
    let profiles = [
        (
            "a".into(),
            json!({"subtitle":{"font_color":"#112233","bold":false,"extra":1}}),
        ),
        (
            "b".into(),
            json!({"subtitle":{"font_color":"#445566","bold":false}}),
        ),
        (
            "c".into(),
            json!({"subtitle":{"primary_color":"#112233","bold":false}}),
        ),
    ];
    let resolve = |cfg: &Value| {
        resolve_render_config_for_channel(Some(&defaults), cfg["platform"].as_str(), Some(cfg))
    };
    let mut outputs = local_graph::plan_outputs(&["vi".into()], &profiles, resolve, None).unwrap();
    local_graph::share_render_lanes(&mut outputs, crate::WorkflowMode::TtsDubbed);
    local_graph::share_overlay_lanes(&mut outputs);
    let [a, b, c] = outputs.as_slice() else {
        panic!("expected three destinations")
    };
    assert_eq!(a.tts_lane, b.tts_lane);
    assert_eq!(a.clean_lane, b.clean_lane);
    assert_ne!(a.lane, b.lane);
    assert_ne!(a.overlay_owner(), b.overlay_owner());
    assert_eq!(a.lane, c.lane);
    assert_eq!(a.overlay_owner(), c.overlay_owner());
    for (output, color) in [(a, "#112233"), (b, "#445566")] {
        let rc = resolve(&output.channel_config);
        assert_eq!(rc["subtitle"]["primary_color"], color);
        assert_eq!(rc["subtitle"]["plain"], false);
        assert_eq!(rc["subtitle"]["bold"], false);
        assert_eq!(rc["subtitle"]["font_size"], 41);
        assert_eq!(rc["subtitle"]["font_family"], "Arial");
    }
}

#[test]
fn cleanup_defaults_respect_channel_and_user_overrides() {
    assert_eq!(legacy_default_render_config()["remove_sub"], true);
    let user = json!({"remove_sub":false, "inpaint_engine":"auto"});
    let channel = json!({"remove_watermark":"false", "inpaint_engine":"lama"});
    let rc = resolve_render_config_for_channel(Some(&user), None, Some(&channel));
    assert_eq!(rc["remove_sub"], false);
    assert_eq!(rc["remove_watermark"], false);
    assert_eq!(rc["inpaint_engine"], "lama");
}

#[test]
fn final_overlay_requires_a_direct_snapshot_owner() {
    let mut outputs: Vec<local_graph::ChannelOutput> = serde_json::from_value(json!([
        {"lane":"a","target_language":"vi","tts_lane":"a","separate_vocals":false,"clean_lane":"a","channel_config":{}},
        {"lane":"b","target_language":"vi","tts_lane":"b","separate_vocals":true,"clean_lane":"a","channel_config":{},"overlay_lane":"a"}
    ])).unwrap();
    let shared = json!({"overlay_lane":"a"});
    assert_eq!(final_overlay_lane("a", &json!({}), &outputs).unwrap(), "a");
    assert_eq!(final_overlay_lane("b", &shared, &outputs).unwrap(), "a");
    assert!(final_overlay_lane("b", &json!({}), &outputs).is_err());
    assert!(final_overlay_lane("a", &json!({"overlay_lane":"b"}), &outputs).is_err());
    assert!(final_overlay_lane("b", &shared, &[]).is_err());
    outputs[0].overlay_lane = Some("c".into());
    assert!(final_overlay_lane("b", &shared, &outputs).is_err());
}
