mod compat_managers;
mod compat_sources;
mod completion;
mod doctor;
mod gpu_slots;
mod graph;
mod identity;
mod integrity;
mod leases;
pub mod migrations;
mod queries;
mod reaper;
mod rollback;
mod runtime_config;
mod series;
mod scheduler;
pub mod sql;

use async_trait::async_trait;
use sqlx::{PgPool, Postgres, Row, Transaction};

use domain::{BackpressureConfig, JobStatus, PipelineStage, SlotAllocation, StageScope};

use super::{artifacts, local_graph};
use crate::models::{
    ActivateConfigRequest, AgentActionResult, ArtifactGcRequest, ArtifactGcResult, ClaimRequest,
    ClaimedTask, CommitRequest, CommitResponse, ConfigSnapshot, CreateJobRequest, DrainRequest,
    EnqueueTaskRequest, FailRequest, FailResponse, GpuAcquireRequest, GpuReleaseRequest,
    HealthResponse, HeartbeatRequest, HeartbeatResponse, JobDetailView, JobEvent, JobProgressView,
    NvencBudgetRequest, PauseRequest, ReprioritizeRequest, RollbackRequest, WorkerView,
};
use crate::store::{ControlPlaneStore, StoreError};
use graph::GraphJob;
use serde_json::Value;

pub(super) fn map_err(err: sqlx::Error) -> StoreError {
    match err {
        sqlx::Error::RowNotFound => StoreError::NotFound("row not found".into()),
        sqlx::Error::Database(db) => {
            let code = db.code();
            if code.as_deref() == Some("23505") {
                StoreError::AlreadyExists(db.message().to_string())
            } else if code.as_deref() == Some("23503") {
                StoreError::NotFound(db.message().to_string())
            } else {
                StoreError::Unavailable(db.message().to_string())
            }
        }
        sqlx::Error::PoolTimedOut | sqlx::Error::PoolClosed => {
            StoreError::Unavailable(err.to_string())
        }
        other => StoreError::Unavailable(other.to_string()),
    }
}

pub(super) fn parse_stage(raw: &str) -> Result<PipelineStage, StoreError> {
    PipelineStage::parse(raw).map_err(|e| StoreError::Unavailable(e.to_string()))
}

pub(super) fn parse_job_status(raw: &str) -> Result<JobStatus, StoreError> {
    serde_json::from_value(Value::String(raw.to_string()))
        .map_err(|e| StoreError::Unavailable(format!("invalid job status {raw}: {e}")))
}

pub(super) fn scope_str(scope: StageScope) -> &'static str {
    match scope {
        StageScope::Job => "job",
        StageScope::Chunk => "chunk",
        StageScope::Segment => "segment",
    }
}

#[derive(Debug, Clone)]
pub struct PgStore {
    pub(super) pool: PgPool,
    pub(super) backpressure: BackpressureConfig,
    pub(super) artifact_root: Option<std::path::PathBuf>,
    disk_cache: std::sync::Arc<tokio::sync::Mutex<Option<(std::time::Instant, Option<u64>)>>>,
    volume_id: Option<uuid::Uuid>,
    source_root: Option<std::path::PathBuf>,
}

impl PgStore {
    pub async fn connect(database_url: &str) -> Result<Self, StoreError> {
        let pool = sqlx::postgres::PgPoolOptions::new()
            .max_connections(10)
            .connect(database_url)
            .await
            .map_err(map_err)?;
        Ok(Self::from_pool(pool))
    }

    pub fn from_pool(pool: PgPool) -> Self {
        Self {
            pool,
            backpressure: BackpressureConfig::default(),
            artifact_root: None,
            volume_id: None,
            disk_cache: Default::default(),
            source_root: None,
        }
    }

    pub fn with_artifact_root(mut self, root: &std::path::Path) -> Result<Self, StoreError> {
        let root = root
            .canonicalize()
            .map_err(|_| StoreError::InvalidInput("artifact root must exist".into()))?;
        if !root.is_dir() || root.parent().is_none() {
            return Err(StoreError::InvalidInput(
                "artifact root must be a private directory".into(),
            ));
        }
        self.artifact_root = Some(root);
        Ok(self)
    }

    pub async fn verify_schema(&self) -> Result<(), StoreError> {
        let version: i32 = sqlx::query_scalar("SELECT version FROM v_pgrust_schema_version")
            .fetch_one(&self.pool)
            .await
            .map_err(map_err)?;
        if version != migrations::CURRENT_SCHEMA_VERSION {
            return Err(StoreError::Unavailable(format!(
                "unsupported schema version {version}, expected {}",
                migrations::CURRENT_SCHEMA_VERSION
            )));
        }
        sqlx::query(
            "SELECT a.task_id, a.storage_key, a.size_bytes, a.sha256, j.intake_request, j.config_version_id \
             FROM v_current_artifacts a JOIN jobs j USING (job_id) LIMIT 0",
        )
        .execute(&self.pool)
        .await
        .map_err(map_err)?;
        self.active_config().await?;
        sqlx::query("SELECT worker_id, stages, last_seen_at FROM worker_registry LIMIT 0")
            .execute(&self.pool)
            .await
            .map_err(map_err)?;
        sqlx::query("SELECT delivery_id, intent_key, state FROM delivery_items LIMIT 0")
            .execute(&self.pool)
            .await
            .map_err(map_err)?;
        Ok(())
    }

    pub fn with_backpressure(mut self, cfg: BackpressureConfig) -> Self {
        self.backpressure = cfg;
        self
    }

    pub fn pool(&self) -> &PgPool {
        &self.pool
    }

    pub(super) async fn artifact_refs(
        tx: &mut Transaction<'_, Postgres>,
        keys: &[String],
        job: &str,
        stage: &str,
        lane: &str,
    ) -> Result<Vec<Value>, StoreError> {
        let refs: Vec<Value> = sqlx::query_scalar(
            "SELECT jsonb_build_object('path', a.storage_key, 'size_bytes', a.size_bytes, 'sha256', encode(a.sha256, 'hex')) \
             FROM unnest($1::text[]) WITH ORDINALITY k(path, seq) \
             JOIN v_current_artifacts a ON a.storage_key = k.path \
             WHERE a.job_id = $2 AND a.stage = $3 AND a.language = $4 ORDER BY k.seq",
        )
        .bind(keys)
        .bind(job)
        .bind(stage)
        .bind(lane)
        .fetch_all(&mut **tx)
        .await
        .map_err(map_err)?;
        if refs.len() != keys.len() {
            return Err(StoreError::Unavailable(
                "input artifact is not registered for this revision".into(),
            ));
        }
        Ok(refs)
    }

    pub(super) async fn fetch_flag_tx(
        tx: &mut Transaction<'_, Postgres>,
        key: &str,
    ) -> Result<Option<Value>, StoreError> {
        let row = sqlx::query("SELECT value FROM control_plane_flags WHERE key = $1")
            .bind(key)
            .fetch_optional(&mut **tx)
            .await
            .map_err(map_err)?;
        match row {
            Some(r) => Ok(Some(r.try_get::<Value, _>("value").map_err(map_err)?)),
            None => Ok(None),
        }
    }

    pub(super) async fn set_flag_tx(
        tx: &mut Transaction<'_, Postgres>,
        key: &str,
        value: &Value,
    ) -> Result<(), StoreError> {
        sqlx::query(
            "INSERT INTO control_plane_flags (key, value) VALUES ($1, $2) \
             ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = now()",
        )
        .bind(key)
        .bind(sqlx::types::Json(value))
        .execute(&mut **tx)
        .await
        .map_err(map_err)?;
        Ok(())
    }

    #[allow(clippy::too_many_arguments)]
    pub(super) async fn insert_event_tx(
        tx: &mut Transaction<'_, Postgres>,
        job_id: &str,
        task_id: Option<i64>,
        stage: PipelineStage,
        language: &str,
        item_key: &str,
        from_state: &str,
        to_state: &str,
        actor: &str,
        fencing_token: Option<i64>,
        error_code: Option<&str>,
        error_message: Option<&str>,
        metadata: &Value,
    ) -> Result<(), StoreError> {
        sqlx::query(
            "INSERT INTO stage_events \
             (job_id, task_id, stage, language, item_key, from_state, to_state, actor, \
              fencing_token, error_code, error_message, metadata) \
             VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12)",
        )
        .bind(job_id)
        .bind(task_id)
        .bind(stage.as_str())
        .bind(language)
        .bind(item_key)
        .bind(from_state)
        .bind(to_state)
        .bind(actor)
        .bind(fencing_token)
        .bind(error_code)
        .bind(error_message)
        .bind(sqlx::types::Json(metadata))
        .execute(&mut **tx)
        .await
        .map_err(map_err)?;
        Ok(())
    }

    pub(super) async fn lock_agent_action_tx(
        tx: &mut Transaction<'_, Postgres>,
        key: &str,
    ) -> Result<Option<AgentActionResult>, StoreError> {
        sqlx::query("SELECT pg_advisory_xact_lock(176435, hashtext($1))")
            .bind(key)
            .execute(&mut **tx)
            .await
            .map_err(map_err)?;
        let stored: Option<sqlx::types::Json<AgentActionResult>> =
            sqlx::query_scalar("SELECT result FROM agent_actions WHERE idempotency_key = $1")
                .bind(key)
                .fetch_optional(&mut **tx)
                .await
                .map_err(map_err)?;
        Ok(stored.map(|result| result.0))
    }

    pub(super) async fn record_agent_action_tx(
        tx: &mut Transaction<'_, Postgres>,
        result: &AgentActionResult,
        target_job_id: Option<&str>,
        reason: &str,
        payload: &Value,
    ) -> Result<(), StoreError> {
        sqlx::query(
            "INSERT INTO agent_actions \
             (idempotency_key, actor_role, action_type, target_job_id, reason, payload, status, result) \
             VALUES ($1, 'agent', $2, $3, $4, $5, 'executed', $6)",
        )
        .bind(&result.idempotency_key)
        .bind(&result.action_type)
        .bind(target_job_id)
        .bind(reason)
        .bind(sqlx::types::Json(payload))
        .bind(sqlx::types::Json(result))
        .execute(&mut **tx)
        .await
        .map_err(map_err)?;
        Ok(())
    }
}

#[async_trait]
impl ControlPlaneStore for PgStore {
    async fn scheduler_status(&self, node: &str, profile: &str) -> Result<serde_json::Value, StoreError> {
        self.scheduler_status_pg(node,profile).await
    }
    async fn scheduler_scale(&self) -> Result<Vec<serde_json::Value>, StoreError> {
        self.scheduler_scale_pg().await
    }
    async fn set_scheduler_scale(&self, node: &str, stage: &str, desired: i32) -> Result<serde_json::Value, StoreError> {
        self.set_scheduler_scale_pg(node,stage,desired).await
    }
    async fn health(&self) -> Result<HealthResponse, StoreError> {
        self.health_pg().await
    }
    async fn create_job(&self, req: CreateJobRequest) -> Result<JobProgressView, StoreError> {
        self.create(req, false).await
    }
    async fn intake_v2_job(&self, req: CreateJobRequest) -> Result<JobProgressView, StoreError> {
        local_graph::validate_intake(&req)?;
        self.create_with_seq(req, true, None, true).await
    }
    async fn intake_local_job(&self, req: CreateJobRequest) -> Result<JobProgressView, StoreError> {
        local_graph::validate_intake(&req)?;
        self.create(req, true).await
    }
    async fn enqueue_task(&self, req: EnqueueTaskRequest) -> Result<u64, StoreError> {
        let mut tx = self.pool.begin().await.map_err(map_err)?;
        let row = Self::lock_job(&mut tx, &req.job_id).await?;
        if row.try_get::<bool, _>("graph_v1").map_err(map_err)? {
            return Err(StoreError::InvalidInput(
                "v1 graph owns task scheduling".into(),
            ));
        }
        let id = Self::insert_task_tx(&mut tx, &req).await?;
        tx.commit().await.map_err(map_err)?;
        Ok(id)
    }
    async fn active_config(&self) -> Result<ConfigSnapshot, StoreError> {
        self.active_config_pg().await
    }
    async fn activate_config(
        &self,
        req: ActivateConfigRequest,
    ) -> Result<ConfigSnapshot, StoreError> {
        self.activate_config_pg(req).await
    }
    async fn rollback_config(
        &self,
        target_version_id: Option<i64>,
    ) -> Result<ConfigSnapshot, StoreError> {
        self.rollback_config_pg(target_version_id).await
    }
    async fn runtime_config(&self) -> Result<serde_json::Value, StoreError> {
        self.runtime_config_pg().await
    }
    async fn job_detail(&self, id: &str) -> Result<JobDetailView, StoreError> {
        self.job_detail_pg(id).await
    }
    async fn list_job_events(
        &self,
        job: &str,
        before: Option<i64>,
        limit: u32,
    ) -> Result<Vec<JobEvent>, StoreError> {
        self.list_job_events_pg(job, before, limit).await
    }
    async fn list_workers(&self) -> Result<Vec<WorkerView>, StoreError> {
        self.list_workers_pg().await
    }
    async fn list_config_history(
        &self,
        limit: usize,
    ) -> Result<Vec<serde_json::Value>, StoreError> {
        self.list_config_history_pg(limit).await
    }
    async fn upload_queue_stats(&self) -> Result<serde_json::Value, StoreError> {
        self.upload_queue_stats_pg().await
    }
    async fn list_upload_queue_entries(
        &self,
        limit: usize,
    ) -> Result<Vec<serde_json::Value>, StoreError> {
        self.list_upload_queue_entries_pg(limit).await
    }
    async fn list_browser_profiles(&self) -> Result<Vec<serde_json::Value>, StoreError> {
        self.list_browser_profiles_pg().await
    }
    async fn compat_source_list(&self, kind: &str) -> Result<Vec<serde_json::Value>, StoreError> {
        self.compat_source_list_pg(kind).await
    }
    async fn compat_source_create(
        &self,
        kind: &str,
        req: &serde_json::Value,
    ) -> Result<serde_json::Value, StoreError> {
        self.compat_source_create_pg(kind, req).await
    }
    async fn compat_source_delete(&self, id: &str) -> Result<bool, StoreError> {
        self.compat_source_delete_pg(id).await
    }
    async fn compat_source_update(
        &self,
        id: &str,
        patch: &serde_json::Value,
    ) -> Result<Option<serde_json::Value>, StoreError> {
        self.compat_source_update_pg(id, patch).await
    }
    async fn compat_source_rescan(&self, id: &str) -> Result<bool, StoreError> {
        self.compat_source_rescan_pg(id).await
    }
    async fn compat_source_videos(
        &self,
        id: &str,
        limit: usize,
    ) -> Result<Vec<serde_json::Value>, StoreError> {
        self.compat_source_videos_pg(id, limit).await
    }
    async fn compat_source_remove_video(
        &self,
        source_id: &str,
        video_id: &str,
    ) -> Result<bool, StoreError> {
        self.compat_source_remove_video_pg(source_id, video_id)
            .await
    }
    async fn compat_source_reorder(
        &self,
        source_id: &str,
        video_ids: &[String],
    ) -> Result<bool, StoreError> {
        self.compat_source_reorder_pg(source_id, video_ids).await
    }
    async fn compat_profile_contact(
        &self,
        profile_id: &str,
    ) -> Result<Option<serde_json::Value>, StoreError> {
        self.compat_profile_contact_pg(profile_id).await
    }
    async fn compat_providers_list(&self) -> Result<Vec<serde_json::Value>, StoreError> {
        self.compat_providers_list_pg().await
    }
    async fn compat_provider_upsert(
        &self,
        id: Option<&str>,
        req: &serde_json::Value,
    ) -> Result<serde_json::Value, StoreError> {
        self.compat_provider_upsert_pg(id, req).await
    }
    async fn compat_provider_delete(&self, id: &str) -> Result<bool, StoreError> {
        self.compat_provider_delete_pg(id).await
    }
    async fn compat_provider_connect(&self, id: &str) -> Result<serde_json::Value, StoreError> {
        self.compat_provider_connect_pg(id).await
    }
    async fn compat_voices_list(
        &self,
        engine: Option<&str>,
        language: Option<&str>,
    ) -> Result<Vec<serde_json::Value>, StoreError> {
        self.compat_voices_list_pg(engine, language).await
    }
    async fn compat_voice_upsert(
        &self,
        req: &serde_json::Value,
    ) -> Result<serde_json::Value, StoreError> {
        self.compat_voice_upsert_pg(req).await
    }
    async fn compat_voice_delete(&self, id: &str) -> Result<bool, StoreError> {
        self.compat_voice_delete_pg(id).await
    }
    async fn compat_browser_profile_upsert(
        &self,
        id: Option<&str>,
        req: &serde_json::Value,
    ) -> Result<serde_json::Value, StoreError> {
        self.compat_browser_profile_upsert_pg(id, req).await
    }
    async fn compat_browser_profile_delete(&self, id: &str) -> Result<bool, StoreError> {
        self.compat_browser_profile_delete_pg(id).await
    }
    async fn compat_tool_summary(&self) -> Result<serde_json::Value, StoreError> {
        self.compat_tool_summary_pg().await
    }
    async fn list_jobs_progress(&self) -> Result<Vec<JobProgressView>, StoreError> {
        self.list_jobs_progress_pg().await
    }
    async fn claim_tasks(&self, req: ClaimRequest) -> Result<Vec<ClaimedTask>, StoreError> {
        self.claim_tasks_pg(req, None).await
    }
    async fn claim_with_identity(&self, req: ClaimRequest, identity: Option<&crate::models::WorkerIdentity>) -> Result<Vec<ClaimedTask>, StoreError> {
        self.claim_tasks_pg(req, identity).await
    }
    async fn heartbeat(&self, req: HeartbeatRequest) -> Result<HeartbeatResponse, StoreError> {
        self.heartbeat_pg(req).await
    }
    async fn commit_task(&self, req: CommitRequest) -> Result<CommitResponse, StoreError> {
        self.commit_task_pg(req).await
    }
    async fn fail_task(&self, req: FailRequest) -> Result<FailResponse, StoreError> {
        self.fail_task_pg(req).await
    }
    async fn acquire_gpu(&self, req: GpuAcquireRequest) -> Result<SlotAllocation, StoreError> {
        self.acquire_gpu_pg(req).await
    }
    async fn release_gpu(&self, req: GpuReleaseRequest) -> Result<usize, StoreError> {
        self.release_gpu_pg(req).await
    }
    async fn reprioritize(
        &self,
        req: ReprioritizeRequest,
    ) -> Result<AgentActionResult, StoreError> {
        self.reprioritize_pg(req).await
    }
    async fn set_pause(&self, req: PauseRequest) -> Result<AgentActionResult, StoreError> {
        self.set_pause_pg(req).await
    }
    async fn set_drain(&self, req: DrainRequest) -> Result<AgentActionResult, StoreError> {
        self.set_drain_pg(req).await
    }
    async fn update_nvenc_budget(
        &self,
        req: NvencBudgetRequest,
    ) -> Result<AgentActionResult, StoreError> {
        self.update_nvenc_budget_pg(req).await
    }
    async fn rollback_job(&self, req: RollbackRequest) -> Result<AgentActionResult, StoreError> {
        self.rollback_job_pg(req).await
    }
    async fn cancel_job(
        &self,
        req: crate::CancelJobRequest,
    ) -> Result<AgentActionResult, StoreError> {
        self.cancel_job_pg(req).await
    }
    async fn gc_artifacts(&self, req: ArtifactGcRequest) -> Result<ArtifactGcResult, StoreError> {
        self.gc_artifacts_pg(req).await
    }
    async fn reap_expired_leases(&self) -> Result<usize, StoreError> {
        let mut tx = self.pool.begin().await.map_err(map_err)?;
        let reaped = Self::reap_expired_tx(&mut tx).await?;
        tx.commit().await.map_err(map_err)?;
        Ok(reaped)
    }
    async fn doctor_report(&self) -> Result<serde_json::Value, StoreError> {
        self.doctor_report_pg().await
    }
    async fn doctor_heal(
        &self,
        gc_delete: bool,
        gc_grace_secs: u64,
        record_audit: bool,
    ) -> Result<serde_json::Value, StoreError> {
        self.doctor_heal_pg(gc_delete, gc_grace_secs, record_audit)
            .await
    }
    async fn list_agent_actions(&self, limit: usize) -> Result<Vec<AgentActionResult>, StoreError> {
        self.list_agent_actions_pg(limit).await
    }
}
