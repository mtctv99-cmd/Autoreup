mod artifacts;
mod local_graph;
pub mod memory;
pub mod postgres;

use async_trait::async_trait;
use thiserror::Error;

use domain::{FencingError, NvencError, SlotAllocation, TransitionError};

use crate::models::{
    AgentActionResult, ClaimRequest, ClaimedTask, CommitRequest, CommitResponse, CreateJobRequest,
    DrainRequest, EnqueueTaskRequest, FailRequest, FailResponse, GpuAcquireRequest,
    GpuReleaseRequest, HealthResponse, HeartbeatRequest, HeartbeatResponse, JobProgressView,
    NvencBudgetRequest, ReprioritizeRequest, RollbackRequest,
};

pub use memory::InMemoryStore;
pub use postgres::PgStore;

// The worker SDK may omit retry hints on capacity failures.
fn capacity_delay_secs(stage: domain::PipelineStage, error_code: &str) -> i32 {
    match error_code {
        "tiger_cpu_busy" | "gpu_busy" => 30,
        "tts_capacity_busy"
            if matches!(stage, domain::PipelineStage::Tts | domain::PipelineStage::FinalConcat) => 30,
        _ => 1,
    }
}

#[derive(Debug, Error)]
pub enum StoreError {
    #[error("not found: {0}")]
    NotFound(String),
    #[error("already exists: {0}")]
    AlreadyExists(String),
    #[error("conflict / fencing failure: {0}")]
    Conflict(String),
    #[error("backpressure throttled: {0}")]
    Throttled(String),
    #[error("no gpu slot available: {0}")]
    GpuBusy(String),
    #[error("invalid transition: {0}")]
    Transition(#[from] TransitionError),
    #[error("fencing error: {0}")]
    Fencing(#[from] FencingError),
    #[error("nvenc governor error: {0}")]
    Nvenc(#[from] NvencError),
    #[error("invalid input: {0}")]
    InvalidInput(String),
    #[error("backend unavailable: {0}")]
    Unavailable(String),
}

/// Abstract async repository trait implemented by `InMemoryStore` (offline tests/dev)
/// and `PgStore` (PostgreSQL via `sqlx::PgPool`).
#[async_trait]
pub trait ControlPlaneStore: Send + Sync {
    async fn manual_drafts(
        &self,
        _profile_id: &str,
        _enabled: Option<bool>,
    ) -> Result<serde_json::Value, StoreError> {
        Err(StoreError::Unavailable("draft policy requires PostgreSQL".into()))
    }
    async fn delivery_review_action(
        &self,
        _approval: Option<delivery::approval::ApproveDelivery>,
    ) -> Result<serde_json::Value, StoreError> {
        Err(StoreError::Unavailable(
            "delivery approval requires PostgreSQL".into(),
        ))
    }
    async fn maintenance_review(&self) -> Result<serde_json::Value, StoreError> {
        Err(StoreError::Unavailable("maintenance requires PostgreSQL".into()))
    }
    async fn maintenance_retry(&self, _id: i64, _revision: &str, _delay: i64) -> Result<serde_json::Value, StoreError> {
        Err(StoreError::Unavailable("maintenance requires PostgreSQL".into()))
    }
    async fn scheduler_status(&self, _node: &str, _profile: &str) -> Result<serde_json::Value, StoreError> {
        Err(StoreError::Unavailable("scheduler telemetry requires PostgreSQL".into()))
    }
    async fn scheduler_scale(&self) -> Result<Vec<serde_json::Value>, StoreError> {
        Err(StoreError::Unavailable("worker scaling requires PostgreSQL".into()))
    }
    async fn set_scheduler_scale(&self, _node: &str, _stage: &str, _desired: i32) -> Result<serde_json::Value, StoreError> {
        Err(StoreError::Unavailable("worker scaling requires PostgreSQL".into()))
    }
    async fn health(&self) -> Result<HealthResponse, StoreError>;
    async fn create_job(&self, req: CreateJobRequest) -> Result<JobProgressView, StoreError>;
    async fn intake_local_job(&self, req: CreateJobRequest) -> Result<JobProgressView, StoreError>;
    async fn intake_v2_job(&self, req: CreateJobRequest) -> Result<JobProgressView, StoreError> {
        self.intake_local_job(req).await
    }
    async fn enqueue_task(&self, req: EnqueueTaskRequest) -> Result<u64, StoreError>;
    async fn list_jobs_progress(&self) -> Result<Vec<JobProgressView>, StoreError>;

    async fn job_detail(&self, _job: &str) -> Result<crate::JobDetailView, StoreError> {
        Err(StoreError::Unavailable(
            "job detail requires PostgreSQL".into(),
        ))
    }

    async fn active_config(&self) -> Result<crate::ConfigSnapshot, StoreError> {
        Err(StoreError::Unavailable(
            "configuration requires PostgreSQL".into(),
        ))
    }

    async fn activate_config(
        &self,
        _req: crate::ActivateConfigRequest,
    ) -> Result<crate::ConfigSnapshot, StoreError> {
        Err(StoreError::Unavailable(
            "configuration requires PostgreSQL".into(),
        ))
    }

    async fn rollback_config(
        &self,
        _target_version_id: Option<i64>,
    ) -> Result<crate::ConfigSnapshot, StoreError> {
        Err(StoreError::Unavailable(
            "configuration requires PostgreSQL".into(),
        ))
    }

    /// Dynamic worker runtime configuration derived from active settings and
    /// provider/voice tables. Empty object means the worker uses its CLI/env fallback.
    async fn runtime_config(&self) -> Result<serde_json::Value, StoreError> {
        Ok(serde_json::json!({}))
    }

    async fn list_job_events(
        &self,
        _job: &str,
        _before: Option<i64>,
        _limit: u32,
    ) -> Result<Vec<crate::JobEvent>, StoreError> {
        Err(StoreError::Unavailable(
            "event history requires PostgreSQL".into(),
        ))
    }

    async fn list_workers(&self) -> Result<Vec<crate::WorkerView>, StoreError> {
        Err(StoreError::Unavailable(
            "worker registry requires PostgreSQL".into(),
        ))
    }

    async fn list_config_history(
        &self,
        _limit: usize,
    ) -> Result<Vec<serde_json::Value>, StoreError> {
        Ok(vec![])
    }

    async fn upload_queue_stats(&self) -> Result<serde_json::Value, StoreError> {
        Ok(serde_json::json!({ "queued": 0, "uploading": 0, "uploaded": 0, "error": 0 }))
    }

    async fn list_upload_queue_entries(
        &self,
        _limit: usize,
    ) -> Result<Vec<serde_json::Value>, StoreError> {
        Ok(vec![])
    }

    async fn list_browser_profiles(&self) -> Result<Vec<serde_json::Value>, StoreError> {
        Ok(vec![])
    }

    async fn compat_source_list(&self, _kind: &str) -> Result<Vec<serde_json::Value>, StoreError> {
        Ok(vec![])
    }

    async fn compat_source_create(
        &self,
        _kind: &str,
        _req: &serde_json::Value,
    ) -> Result<serde_json::Value, StoreError> {
        Err(StoreError::Unavailable(
            "source management requires PostgreSQL".into(),
        ))
    }

    async fn compat_source_delete(&self, _id: &str) -> Result<bool, StoreError> {
        Err(StoreError::Unavailable(
            "source management requires PostgreSQL".into(),
        ))
    }

    async fn compat_source_update(
        &self,
        _id: &str,
        _patch: &serde_json::Value,
    ) -> Result<Option<serde_json::Value>, StoreError> {
        Err(StoreError::Unavailable(
            "source management requires PostgreSQL".into(),
        ))
    }

    async fn compat_source_rescan(&self, _id: &str) -> Result<bool, StoreError> {
        Err(StoreError::Unavailable(
            "source management requires PostgreSQL".into(),
        ))
    }

    async fn compat_source_videos(
        &self,
        _id: &str,
        _limit: usize,
    ) -> Result<Vec<serde_json::Value>, StoreError> {
        Ok(vec![])
    }

    async fn compat_source_remove_video(
        &self,
        _source_id: &str,
        _video_id: &str,
    ) -> Result<bool, StoreError> {
        Err(StoreError::Unavailable(
            "source management requires PostgreSQL".into(),
        ))
    }

    async fn compat_source_reorder(
        &self,
        _source_id: &str,
        _video_ids: &[String],
    ) -> Result<bool, StoreError> {
        Err(StoreError::Unavailable(
            "source management requires PostgreSQL".into(),
        ))
    }

    async fn compat_profile_contact(
        &self,
        _profile_id: &str,
    ) -> Result<Option<serde_json::Value>, StoreError> {
        Ok(None)
    }

    async fn compat_providers_list(&self) -> Result<Vec<serde_json::Value>, StoreError> {
        Ok(vec![])
    }

    async fn compat_provider_upsert(
        &self,
        _id: Option<&str>,
        _req: &serde_json::Value,
    ) -> Result<serde_json::Value, StoreError> {
        Err(StoreError::Unavailable(
            "provider management requires PostgreSQL".into(),
        ))
    }

    async fn compat_provider_delete(&self, _id: &str) -> Result<bool, StoreError> {
        Err(StoreError::Unavailable(
            "provider management requires PostgreSQL".into(),
        ))
    }

    async fn compat_provider_connect(&self, _id: &str) -> Result<serde_json::Value, StoreError> {
        Err(StoreError::Unavailable(
            "provider management requires PostgreSQL".into(),
        ))
    }

    async fn compat_voices_list(
        &self,
        _engine: Option<&str>,
        _language: Option<&str>,
    ) -> Result<Vec<serde_json::Value>, StoreError> {
        Ok(vec![])
    }

    async fn compat_voice_upsert(
        &self,
        _req: &serde_json::Value,
    ) -> Result<serde_json::Value, StoreError> {
        Err(StoreError::Unavailable(
            "voice management requires PostgreSQL".into(),
        ))
    }

    async fn compat_voice_delete(&self, _id: &str) -> Result<bool, StoreError> {
        Err(StoreError::Unavailable(
            "voice management requires PostgreSQL".into(),
        ))
    }

    async fn compat_browser_profile_upsert(
        &self,
        _id: Option<&str>,
        _req: &serde_json::Value,
    ) -> Result<serde_json::Value, StoreError> {
        Err(StoreError::Unavailable(
            "browser profile management requires PostgreSQL".into(),
        ))
    }

    async fn compat_browser_profile_delete(&self, _id: &str) -> Result<bool, StoreError> {
        Err(StoreError::Unavailable(
            "browser profile management requires PostgreSQL".into(),
        ))
    }

    async fn compat_tool_summary(&self) -> Result<serde_json::Value, StoreError> {
        Ok(serde_json::json!({}))
    }

    async fn register_worker(
        &self,
        _req: &ClaimRequest,
        _identity: Option<&crate::models::WorkerIdentity>,
        _admission: Option<&crate::models::WorkerAdmission>,
    ) -> Result<(), StoreError> {
        Err(StoreError::Unavailable("worker registry requires PostgreSQL".into()))
    }

    async fn claim_tasks(&self, req: ClaimRequest) -> Result<Vec<ClaimedTask>, StoreError>;
    async fn claim_with_identity(&self, req: ClaimRequest, _identity: Option<&crate::models::WorkerIdentity>) -> Result<Vec<ClaimedTask>, StoreError> {
        self.claim_tasks(req).await
    }
    async fn heartbeat(&self, req: HeartbeatRequest) -> Result<HeartbeatResponse, StoreError>;
    async fn commit_task(&self, req: CommitRequest) -> Result<CommitResponse, StoreError>;
    async fn fail_task(&self, req: FailRequest) -> Result<FailResponse, StoreError>;

    async fn acquire_gpu(&self, req: GpuAcquireRequest) -> Result<SlotAllocation, StoreError>;
    async fn release_gpu(&self, req: GpuReleaseRequest) -> Result<usize, StoreError>;

    async fn reprioritize(&self, req: ReprioritizeRequest)
        -> Result<AgentActionResult, StoreError>;
    async fn set_drain(&self, req: DrainRequest) -> Result<AgentActionResult, StoreError>;
    async fn set_pause(&self, req: crate::PauseRequest) -> Result<AgentActionResult, StoreError>;
    async fn cancel_job(
        &self,
        _req: crate::CancelJobRequest,
    ) -> Result<AgentActionResult, StoreError> {
        Err(StoreError::Unavailable(
            "cancel_job requires store support".into(),
        ))
    }
    async fn gc_artifacts(
        &self,
        _req: crate::ArtifactGcRequest,
    ) -> Result<crate::ArtifactGcResult, StoreError> {
        Err(StoreError::Unavailable(
            "artifact gc requires artifact_root".into(),
        ))
    }
    async fn update_nvenc_budget(
        &self,
        req: NvencBudgetRequest,
    ) -> Result<AgentActionResult, StoreError>;

    /// Atomic rollback: bump stage_revisions for target + downstream lanes,
    /// cancel active tasks, reset states, and enqueue a fresh rollback task.
    async fn rollback_job(&self, req: RollbackRequest) -> Result<AgentActionResult, StoreError>;

    /// Lease reaper: reclaim expired leases and return the number reclaimed.
    async fn reap_expired_leases(&self) -> Result<usize, StoreError>;

    /// Unified read-only Doctor diagnostic report.
    async fn doctor_report(&self) -> Result<serde_json::Value, StoreError> {
        Ok(serde_json::json!({
            "healthy": true,
            "expired_leases": 0,
            "orphan_gpu_slots": 0,
            "expired_profile_leases": 0,
            "orphan_attempts": 0,
            "stuck_jobs": [],
            "dead_letters": [],
            "unknown_deliveries": 0,
            "gpu_cooldowns": 0,
        }))
    }

    /// Unified idempotent Doctor self-healing cycle.
    async fn doctor_heal(
        &self,
        _gc_delete: bool,
        _gc_grace_secs: u64,
        _record_audit: bool,
    ) -> Result<serde_json::Value, StoreError> {
        let reaped = self.reap_expired_leases().await?;
        Ok(serde_json::json!({
            "reaped_leases": reaped,
            "released_orphan_gpu_slots": 0,
            "swept_profile_leases": 0,
            "closed_orphan_attempts": 0,
            "rescued_jobs": [],
        }))
    }

    /// Latest agent actions for audit / AI-agent observability.
    async fn list_agent_actions(&self, limit: usize) -> Result<Vec<AgentActionResult>, StoreError>;
}
