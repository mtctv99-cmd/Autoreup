use domain::PipelineStage;
use serde_json::{json, Value};
use sqlx::Row;
use uuid::Uuid;

use super::{map_err, GraphJob, PgStore};
use crate::{AgentActionResult, EnqueueTaskRequest, RollbackRequest, StoreError};

const REPAIR: &str = "repair_or_rollback_upstream_artifacts";

impl PgStore {
    async fn rollback_inputs(
        &self,
        tx: &mut sqlx::Transaction<'_, sqlx::Postgres>,
        task: &EnqueueTaskRequest,
        has_mode: bool,
        inputs: &mut Vec<Value>,
    ) -> Result<(), StoreError> {
        // Only resolve inputs of the fresh restart payload, excluding claim-time series.
        let mut payload = task.payload.clone();
        self.resolve_claim_inputs(
            tx, &task.job_id, task.stage, &task.language, has_mode, &mut payload,
        )
        .await
        .map_err(|err| match err {
            StoreError::Unavailable(ref msg)
                if matches!(
                    msg.as_str(),
                    "input artifact is not registered for this revision"
                        | "STT input reference missing"
                        | "final input references missing"
                        | "source artifact missing; roll back from job_init"
                ) => StoreError::Conflict(REPAIR.into()),
            other => other,
        })?;
        if task.stage == PipelineStage::FinalConcat
            && payload["dubbed_audio"].as_array().map(Vec::len)
                != payload["dubbed_artifacts"].as_array().map(Vec::len)
        {
            return Err(StoreError::Conflict(REPAIR.into()));
        }
        for field in [
            "source_artifacts",
            "input_artifacts",
            "dubbed_artifacts",
            "clean_artifacts",
            "accompaniment_artifacts",
        ] {
            if let Some(refs) = payload[field].as_array() {
                inputs.extend_from_slice(refs);
            }
        }
        Ok(())
    }

    fn verify_rollback_inputs(&self, inputs: Vec<Value>) -> Result<Vec<Value>, StoreError> {
        let root = self
            .artifact_root
            .as_ref()
            .expect("configured artifact root");
        self.require_configured_volume()?;
        let mut seen = std::collections::HashSet::new();
        for input in &inputs {
            if !seen.insert(input) {
                continue;
            }
            let key = input["path"]
                .as_str()
                .ok_or_else(|| StoreError::Conflict(REPAIR.into()))?;
            domain::validate_relative_storage_key(key)
                .map_err(|_| StoreError::Conflict(REPAIR.into()))?;
            let (size, hash) =
                super::artifacts::read_artifact(root, key).map_err(|err| match err.kind() {
                    std::io::ErrorKind::NotFound | std::io::ErrorKind::InvalidData => {
                        StoreError::Conflict(REPAIR.into())
                    }
                    _ => StoreError::Unavailable("cannot verify upstream artifact volume".into()),
                })?;
            if input["size_bytes"] != size || input["sha256"] != hex::encode(hash) {
                return Err(StoreError::Conflict(REPAIR.into()));
            }
        }
        self.require_configured_volume()?;
        Ok(inputs)
    }


    pub(super) async fn rollback_job_pg(
        &self,
        req: RollbackRequest,
    ) -> Result<AgentActionResult, StoreError> {
        self.rollback_checked(req, None).await
    }

    pub(super) async fn rollback_checked(
        &self,
        req: RollbackRequest,
        repair: Option<&super::integrity::Proof>,
    ) -> Result<AgentActionResult, StoreError> {
        if req.stage == PipelineStage::Publish {
            return Err(StoreError::InvalidInput("publish disabled in lab".into()));
        }
        let targeted_cleanup = req.stage == PipelineStage::CleanChunk && !req.language.is_empty();
        let mut verified = None;
        let (mut tx, graph_v1, job, restart) = loop {
            let mut tx = self.pool.begin().await.map_err(map_err)?;
            if let Some(previous) = Self::lock_agent_action_tx(&mut tx, &req.idempotency_key).await? {
                tx.commit().await.map_err(map_err)?;
                return Ok(previous);
            }
            let job_row = Self::lock_job(&mut tx, &req.job_id).await?;
            let is_cancelled: bool =
                sqlx::query_scalar("SELECT status = 'cancelled' FROM jobs WHERE job_id = $1")
                    .bind(&req.job_id)
                    .fetch_one(&mut *tx)
                    .await
                    .map_err(map_err)?;
            if is_cancelled {
                return Err(StoreError::Conflict("cannot roll back a cancelled job".into()));
            }

            let side_retry = matches!(req.stage, PipelineStage::Metadata | PipelineStage::Thumbnail);
            let deliveries: Vec<(String, String, bool)> = sqlx::query_as(
                "SELECT state, publication_intent, external_id IS NOT NULL FROM delivery_items WHERE job_id=$1 ORDER BY delivery_id FOR UPDATE",
            ).bind(&req.job_id).fetch_all(&mut *tx).await.map_err(map_err)?;
            if deliveries.iter().any(|(state, intent, external)| {
                if side_retry {
                    return *external
                        || !matches!(state.as_str(), "planned" | "blocked" | "cancelled");
                }
                matches!(state.as_str(), "unknown" | "submitting" | "confirmed")
                    || (!matches!(state.as_str(), "failed" | "cancelled")
                        && !intent.starts_with("review:"))
            }) {
                return Err(StoreError::Conflict(
                    "resolve active or delivered publication before rollback".into(),
                ));
            }
            let graph_v1: bool = job_row.try_get("graph_v1").map_err(map_err)?;
            if side_retry && !graph_v1 {
                return Err(StoreError::InvalidInput(
                    "side task rollback requires a saved graph".into(),
                ));
            }
            if targeted_cleanup && !graph_v1 {
                return Err(StoreError::InvalidInput(
                    "targeted cleanup requires saved graph outputs".into(),
                ));
            }
            let job = GraphJob::from_row(&job_row)?;
            let restart = if graph_v1 {
                let tasks = Self::graph_tasks(&mut tx, &req.job_id).await?;
                let graph = job.graph();
                let restart = match req.stage {
                    PipelineStage::JobInit if graph.root().stage == PipelineStage::Download => {
                        graph.successors(PipelineStage::Download, "", None, &tasks)
                    }
                    PipelineStage::AudioChunk if repair.is_some() => graph
                        .successors(PipelineStage::JobInit, "", None, &tasks)
                        .into_iter()
                        .filter(|t| t.stage == PipelineStage::AudioChunk)
                        .collect(),
                    _ => graph.rollback(&req, &tasks)?,
                };
                if restart.is_empty()
                    || (req.stage == PipelineStage::AudioChunk && restart.len() != job.chunks as usize)
                {
                    return Err(StoreError::Conflict(
                        "missing rollback prerequisites".into(),
                    ));
                }
                restart
            } else {
                vec![EnqueueTaskRequest {
                    job_id: req.job_id.clone(),
                    stage: req.stage,
                    language: req.language.clone(),
                    chunk_index: req.chunk_index,
                    segment_index: req.segment_index,
                    payload: json!({"rollback": true, "reason": req.reason}),
                }]
            };

            let mut inputs = Vec::new();
            if graph_v1 && self.artifact_root.is_some() {
                for task in &restart {
                    self.rollback_inputs(&mut tx, task, job.mode.is_some(), &mut inputs).await?;
                }
            }
            if let Some(snapshot) = &verified {
                if snapshot != &inputs {
                    return Err(StoreError::Conflict("rollback inputs changed".into()));
                }
            } else if !inputs.is_empty() {
                // Release locks and the connection before hashing immutable attempt files.
                // Repeat all guards and resolve the current graph again before resetting.
                tx.commit().await.map_err(map_err)?;
                let store = self.clone();
                let checked = tokio::task::spawn_blocking(move || store.verify_rollback_inputs(inputs))
                    .await
                    .map_err(|_| StoreError::Unavailable("artifact verification interrupted".into()))??;
                verified = Some(checked);
                continue;
            }
            break (tx, graph_v1, job, restart);
        };
        if let Some(proof) = repair {
            self.verify_repair(&mut tx, &req, proof).await?;
        }
        if graph_v1 {
            sqlx::query("UPDATE jobs SET edit_revision = edit_revision + 1 WHERE job_id = $1")
                .bind(&req.job_id)
                .execute(&mut *tx)
                .await
                .map_err(map_err)?;
        }
        let known_languages = if graph_v1 || req.known_languages.is_empty() {
            &job.lanes
        } else {
            &req.known_languages
        };

        let mut lanes: Vec<(PipelineStage, String)> = Vec::new();
        for stage in domain::downstream_stages_for_rollback(req.stage) {
            if stage == PipelineStage::Download && graph_v1 {
                // Download is the upstream input to JobInit for remote sources.
                continue;
            }
            if !job.outputs.is_empty()
                && req.stage == PipelineStage::Watermark
                && !matches!(
                    stage,
                    PipelineStage::Watermark
                        | PipelineStage::CleanChunk
                        | PipelineStage::OverlayChunk
                        | PipelineStage::FinalConcat
                        | PipelineStage::Publish
                )
            {
                continue;
            }
            if stage == PipelineStage::Watermark
                && !job.outputs.is_empty()
                && job.outputs.iter().all(|o| o.skip_cleanup)
            {
                continue;
            }
            if !job.outputs.is_empty() && stage.is_language_scoped() {
                use PipelineStage::*;
                // TTS and cleanup are independent. Only their actual consumers are invalidated.
                if req.stage == Tts && stage == OverlayChunk {
                    continue;
                }
                for o in &job.outputs {
                    let affected = match req.stage {
                        SeparateAudio => o.shared_separation,
                        // The validated restart tasks all use the selected physical group.
                        CleanChunk if targeted_cleanup => {
                            !o.skip_cleanup && o.clean_lane == restart[0].language
                        }
                        Watermark | CleanChunk => !o.skip_cleanup,
                        Translate => o.target_language == req.language,
                        Tts => o.tts_lane == req.language,
                        // Graph rollback resolves an alias to its physical producer.
                        OverlayChunk => o.overlay_owner() == restart[0].language.as_str(),
                        FinalConcat => o.lane == req.language,
                        _ => true,
                    };
                    if !affected {
                        continue;
                    }
                    let key = match stage {
                        CleanChunk => o.clean_lane.as_str(),
                        Translate => o.target_language.as_str(),
                        Tts => o.tts_lane.as_str(),
                        OverlayChunk => o.overlay_owner(),
                        _ => o.lane.as_str(),
                    };
                    let pair = (stage, key.to_owned());
                    if !lanes.contains(&pair) {
                        lanes.push(pair);
                    }
                }
            } else if stage == PipelineStage::CleanChunk {
                continue;
            } else if stage.is_language_scoped() {
                if req.stage.is_language_scoped() && !req.language.is_empty() {
                    lanes.push((stage, req.language.clone()));
                } else {
                    for lang in known_languages {
                        lanes.push((stage, lang.clone()));
                    }
                }
            } else {
                lanes.push((stage, String::new()));
            }
        }

        // Intake and exclusion changes lock the series before clearing archived lanes.
        // Translate can update the same row, so invalidate before any stage writes.
        for (stage, lang) in &lanes {
            if *stage == PipelineStage::FinalConcat {
                Self::invalidate_series_tx(&mut tx, &req.job_id, lang).await?;
            }
        }

        let mut cancelled = 0usize;
        for (stage, lang) in &lanes {
            if *stage == PipelineStage::FinalConcat {
                sqlx::query("UPDATE delivery_items SET state='cancelled', updated_at=now(), last_error='superseded by rollback'
                    WHERE job_id=$1 AND publication_intent=$2 AND state IN ('planned','blocked','ready','retry_wait')")
                    .bind(&req.job_id).bind(format!("review:{lang}")).execute(&mut *tx).await.map_err(map_err)?;
            }
            sqlx::query(
                "INSERT INTO stage_revisions (job_id, stage, language, revision) \
                 VALUES ($1, $2, $3, 1) \
                 ON CONFLICT (job_id, stage, language) \
                 DO UPDATE SET revision = stage_revisions.revision + 1",
            )
            .bind(&req.job_id)
            .bind(stage.as_str())
            .bind(lang)
            .execute(&mut *tx)
            .await
            .map_err(map_err)?;

            let task_rows = sqlx::query(
                "SELECT id FROM stage_tasks WHERE job_id = $1 AND stage = $2 AND language = $3 \
                 AND status IN ('pending', 'leased') FOR UPDATE",
            )
            .bind(&req.job_id)
            .bind(stage.as_str())
            .bind(lang)
            .fetch_all(&mut *tx)
            .await
            .map_err(map_err)?;
            for row in task_rows {
                let id: i64 = row.try_get("id").map_err(map_err)?;
                let lease = sqlx::query_as::<_, (Uuid, i64)>("SELECT lease_id, fencing_token FROM stage_leases WHERE task_id = $1 FOR UPDATE")
                    .bind(id).fetch_optional(&mut *tx).await.map_err(map_err)?;
                if let Some((lease_id, fencing)) = lease {
                    Self::quarantine_slots(&mut tx, lease_id, fencing).await?;
                    sqlx::query(
                        "UPDATE task_attempts SET status = 'cancelled', error_code = 'rollback', \
                         finished_at = clock_timestamp() \
                         WHERE task_id = $1 AND lease_id = $2 AND fencing_token = $3 AND finished_at IS NULL",
                    )
                    .bind(id)
                    .bind(lease_id)
                    .bind(fencing)
                    .execute(&mut *tx)
                    .await
                    .map_err(map_err)?;
                    sqlx::query("DELETE FROM stage_leases WHERE task_id = $1")
                        .bind(id)
                        .execute(&mut *tx)
                        .await
                        .map_err(map_err)?;
                }
                sqlx::query(
                    "UPDATE stage_tasks SET status = 'cancelled', updated_at = now() WHERE id = $1",
                )
                .bind(id)
                .execute(&mut *tx)
                .await
                .map_err(map_err)?;
                cancelled += 1;
            }

            match stage {
                PipelineStage::JobInit => {
                    sqlx::query("UPDATE jobs SET job_init_state = 'pending', updated_at = now() WHERE job_id = $1")
                        .bind(&req.job_id).execute(&mut *tx).await.map_err(map_err)?;
                }
                PipelineStage::Metadata => {
                    sqlx::query("UPDATE jobs SET metadata_state = 'pending', updated_at = now() WHERE job_id = $1")
                        .bind(&req.job_id).execute(&mut *tx).await.map_err(map_err)?;
                }
                PipelineStage::Download => {
                    sqlx::query("UPDATE jobs SET download_state = 'pending', updated_at = now() WHERE job_id = $1")
                        .bind(&req.job_id).execute(&mut *tx).await.map_err(map_err)?;
                }
                PipelineStage::Watermark => {
                    sqlx::query("UPDATE jobs SET watermark_state = 'pending', updated_at = now() WHERE job_id = $1")
                        .bind(&req.job_id).execute(&mut *tx).await.map_err(map_err)?;
                }
                PipelineStage::AudioChunk => {
                    sqlx::query("UPDATE jobs SET audio_chunk_state = 'pending', updated_at = now() WHERE job_id = $1")
                        .bind(&req.job_id).execute(&mut *tx).await.map_err(map_err)?;
                }
                PipelineStage::Stt => {
                    sqlx::query("UPDATE chunks SET stt_state = 'pending', updated_at = now() WHERE job_id = $1")
                        .bind(&req.job_id).execute(&mut *tx).await.map_err(map_err)?;
                }
                PipelineStage::SeparateAudio | PipelineStage::CleanChunk => {}
                PipelineStage::Translate => {
                    sqlx::query("UPDATE job_language_states SET translate_state = 'pending', updated_at = now() WHERE job_id = $1 AND language = $2")
                        .bind(&req.job_id).bind(lang).execute(&mut *tx).await.map_err(map_err)?;
                    sqlx::query("UPDATE chunk_language_states SET translate_state = 'pending', updated_at = now() WHERE job_id = $1 AND language = $2")
                        .bind(&req.job_id).bind(lang).execute(&mut *tx).await.map_err(map_err)?;
                }
                PipelineStage::Tts => {
                    sqlx::query("UPDATE segment_language_states SET tts_state = 'pending', updated_at = now() WHERE job_id = $1 AND language = $2")
                        .bind(&req.job_id).bind(lang).execute(&mut *tx).await.map_err(map_err)?;
                }
                PipelineStage::OverlayChunk => {
                    sqlx::query("UPDATE chunk_language_states SET overlay_chunk_state = 'pending', updated_at = now() WHERE job_id = $1 AND language = $2")
                        .bind(&req.job_id).bind(lang).execute(&mut *tx).await.map_err(map_err)?;
                }
                PipelineStage::FinalConcat => {
                    sqlx::query("UPDATE job_language_states SET final_concat_state = 'pending', final_video_rel_path = NULL, updated_at = now() WHERE job_id = $1 AND language = $2")
                        .bind(&req.job_id).bind(lang).execute(&mut *tx).await.map_err(map_err)?;
                }
                PipelineStage::Thumbnail => {
                    sqlx::query("UPDATE jobs SET thumbnail_state = 'pending' WHERE job_id = $1")
                        .bind(&req.job_id)
                        .execute(&mut *tx)
                        .await
                        .map_err(map_err)?;
                }
                PipelineStage::Publish => {
                    sqlx::query("UPDATE job_language_states SET publish_state = 'pending', updated_at = now() WHERE job_id = $1 AND language = $2")
                        .bind(&req.job_id).bind(lang).execute(&mut *tx).await.map_err(map_err)?;
                }
            }
        }

        let mut ids = Vec::with_capacity(restart.len());
        for task in restart {
            ids.push(Self::insert_task_with_dependencies_tx(&mut tx, &task).await?);
        }
        let new_task_id = ids[0];
        if graph_v1 {
            let tasks = Self::graph_tasks(&mut tx, &req.job_id).await?;
            Self::refresh_graph(&mut tx, &job.graph(), &tasks).await?;
        }

        Self::insert_event_tx(
            &mut tx,
            &req.job_id,
            Some(new_task_id as i64),
            req.stage,
            &req.language,
            "",
            "active",
            "rolled_back",
            "agent",
            None,
            None,
            None,
            &serde_json::json!({
                "reason": req.reason,
                "cancelled_tasks": cancelled,
                "bumped_lanes": lanes.len(),
            }),
        )
        .await?;

        let result = AgentActionResult {
            idempotency_key: req.idempotency_key.clone(),
            action_type: "rollback".to_string(),
            applied: true,
            detail: format!(
                "job {} rollback {:?} lang='{}' cancelled={} new_task={} bumped_lanes={} ({})",
                req.job_id,
                req.stage,
                req.language,
                cancelled,
                new_task_id,
                lanes.len(),
                req.reason
            ),
        };
        Self::record_agent_action_tx(
            &mut tx,
            &result,
            Some(&req.job_id),
            &req.reason,
            &serde_json::json!({
                "stage": req.stage.as_str(),
                "language": req.language,
                "cancelled_tasks": cancelled,
                "new_task_id": new_task_id,
                "bumped_lanes": lanes.len(),
            }),
        )
        .await?;
        tx.commit().await.map_err(map_err)?;
        Ok(result)
    }

    pub(super) async fn cancel_job_pg(
        &self,
        req: crate::CancelJobRequest,
    ) -> Result<AgentActionResult, StoreError> {
        let mut tx = self.pool.begin().await.map_err(map_err)?;
        if let Some(previous) = Self::lock_agent_action_tx(&mut tx, &req.idempotency_key).await? {
            tx.commit().await.map_err(map_err)?;
            return Ok(previous);
        }
        Self::lock_job(&mut tx, &req.job_id).await?;
        let (current_status, series_key, episode): (String, Option<String>, Option<i32>) =
            sqlx::query_as("SELECT status, series_key, episode_number FROM jobs WHERE job_id = $1")
                .bind(&req.job_id)
                .fetch_one(&mut *tx)
                .await
                .map_err(map_err)?;

        let active_rows = sqlx::query(
            "SELECT id, stage, language, item_key FROM stage_tasks \
             WHERE job_id = $1 AND status IN ('pending', 'leased') ORDER BY id FOR UPDATE",
        )
        .bind(&req.job_id)
        .fetch_all(&mut *tx)
        .await
        .map_err(map_err)?;

        let mut cancelled = 0usize;
        for row in active_rows {
            let id: i64 = row.try_get("id").map_err(map_err)?;
            let lease = sqlx::query_as::<_, (Uuid, i64)>(
                "SELECT lease_id, fencing_token FROM stage_leases WHERE task_id = $1 FOR UPDATE",
            )
            .bind(id)
            .fetch_optional(&mut *tx)
            .await
            .map_err(map_err)?;
            if let Some((lease_id, fencing)) = lease {
                Self::quarantine_slots(&mut tx, lease_id, fencing).await?;
                sqlx::query(
                    "UPDATE task_attempts SET status = 'cancelled', error_code = 'job_cancelled', \
                     finished_at = clock_timestamp() \
                     WHERE task_id = $1 AND lease_id = $2 AND fencing_token = $3 AND finished_at IS NULL",
                )
                .bind(id)
                .bind(lease_id)
                .bind(fencing)
                .execute(&mut *tx)
                .await
                .map_err(map_err)?;
                sqlx::query("DELETE FROM stage_leases WHERE task_id = $1")
                    .bind(id)
                    .execute(&mut *tx)
                    .await
                    .map_err(map_err)?;
            }
            sqlx::query(
                "UPDATE stage_tasks SET status = 'cancelled', updated_at = now() WHERE id = $1",
            )
            .bind(id)
            .execute(&mut *tx)
            .await
            .map_err(map_err)?;
            cancelled += 1;
        }

        // Match claim/completion order (job, tasks, series). A sibling may publish
        // while we wait, so take the series lock even when no archive is visible yet.
        if let (Some(key), Some(number)) = (series_key, episode) {
            if let Some(config) = Self::series_config_tx(&mut tx, &key).await? {
                if !super::series::parse_excluded_episodes(&config).contains(&number) {
                    Self::clear_series_tx(&mut tx, &key).await?;
                }
            }
        }

        sqlx::query(
            "UPDATE jobs SET status = 'cancelled', cancellation_reason = $2, updated_at = now() \
             WHERE job_id = $1",
        )
        .bind(&req.job_id)
        .bind(&req.reason)
        .execute(&mut *tx)
        .await
        .map_err(map_err)?;

        Self::insert_event_tx(
            &mut tx,
            &req.job_id,
            None,
            PipelineStage::JobInit,
            "",
            "",
            &current_status,
            "cancelled",
            "operator",
            None,
            None,
            Some(&req.reason),
            &json!({"cancelled_tasks": cancelled}),
        )
        .await?;

        let result = AgentActionResult {
            idempotency_key: req.idempotency_key.clone(),
            action_type: "cancel".to_string(),
            applied: true,
            detail: format!(
                "job {} cancelled (was={current_status}, tasks={cancelled}): {}",
                req.job_id, req.reason
            ),
        };
        Self::record_agent_action_tx(
            &mut tx,
            &result,
            Some(&req.job_id),
            &req.reason,
            &json!({"cancelled_tasks": cancelled}),
        )
        .await?;
        tx.commit().await.map_err(map_err)?;
        Ok(result)
    }
}
