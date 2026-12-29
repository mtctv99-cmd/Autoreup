use serde::{Deserialize, Serialize};
use serde_json::Value;
use uuid::Uuid;

use domain::{JobStatus, PipelineStage, SlotKind, StageState};

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct CreateJobRequest {
    pub job_id: String,
    pub source_url: String,
    #[serde(default)]
    pub title: String,
    #[serde(default = "default_target_languages")]
    pub target_languages: Vec<String>,
    #[serde(default)]
    pub num_chunks: u32,
    #[serde(default)]
    pub priority_boost: i32,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub workflow_mode: Option<WorkflowMode>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub source_id: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub voice_id: Option<String>,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub target_channels: Vec<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub series_key: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub episode_number: Option<i32>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub subtitle_policy: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub render_profile_id: Option<String>,
    #[serde(default, skip_serializing_if = "is_false")]
    pub series_title_reuse: bool,
    #[serde(default, skip_serializing_if = "is_zero")]
    pub intro_trim_seconds: f64,
}

fn is_false(value: &bool) -> bool {
    !*value
}

fn is_zero(value: &f64) -> bool {
    *value == 0.0
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum WorkflowMode {
    SubtitleOnly,
    SubtitleTranslated,
    TtsDubbed,
    OriginalVocals,
}

impl WorkflowMode {
    pub(crate) fn as_str(self) -> &'static str {
        match self {
            Self::SubtitleOnly => "subtitle_only",
            Self::SubtitleTranslated => "subtitle_translated",
            Self::TtsDubbed => "tts_dubbed",
            Self::OriginalVocals => "original_vocals",
        }
    }
}

fn default_target_languages() -> Vec<String> {
    vec!["vi".to_string()]
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct EnqueueTaskRequest {
    pub job_id: String,
    pub stage: PipelineStage,
    #[serde(default)]
    pub language: String,
    pub chunk_index: Option<i32>,
    pub segment_index: Option<i32>,
    #[serde(default)]
    pub payload: Value,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ClaimRequest {
    pub worker_id: String,
    #[serde(default)]
    pub node_id: String,
    pub stages: Vec<PipelineStage>,
    #[serde(default)]
    pub stt_profile: SttProfile,
    #[serde(default = "default_max_tasks")]
    pub max_tasks: usize,
    #[serde(default = "default_lease_ttl_secs")]
    pub lease_ttl_secs: u64,
}

fn default_max_tasks() -> usize {
    1
}

fn default_lease_ttl_secs() -> u64 {
    60
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ClaimedTask {
    pub task_id: u64,
    pub job_id: String,
    pub stage: PipelineStage,
    pub language: String,
    pub chunk_index: Option<i32>,
    pub segment_index: Option<i32>,
    pub item_key: String,
    pub task_revision: u64,
    pub lease_id: Uuid,
    pub fencing_token: u64,
    pub lease_ttl_secs: u64,
    pub lease_expires_at_ms: i64,
    pub priority_score: f64,
    pub payload: Value,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct JobEvent {
    pub event_id: i64,
    pub job_id: String,
    pub task_id: Option<i64>,
    pub stage: String,
    pub language: String,
    pub to_state: String,
    pub fencing_token: Option<i64>,
    pub at_ms: i64,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct WorkerAdmission {
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub stt_profile: Option<SttProfile>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub report_seq: Option<i64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub reporter_id: Option<Uuid>,
    pub configured_stages: Vec<PipelineStage>,
    pub admitted_stages: Vec<PipelineStage>,
    #[serde(default)]
    pub reasons: std::collections::BTreeMap<PipelineStage, AdmissionReason>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum AdmissionReason {
    GpuBusy,
    GpuUnavailable,
    GpuMemory,
    GpuUtilization,
    GpuTemperature,
    GpuLock,
    GpuInventory,
    GpuProbe,
    GpuConfig,
    RetryBackoff,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct WorkerView {
    #[serde(default)]
    pub admission: Value,
    pub worker_id: String,
    pub node_id: String,
    pub stages: Vec<String>,
    pub last_seen_ms: i64,
    pub active_leases: i64,
    #[serde(default)]
    pub assignments: Vec<Value>,
    #[serde(default)]
    pub current_job_id: Option<String>,
    #[serde(default)]
    pub stage: Option<String>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ClaimResponse {
    pub tasks: Vec<ClaimedTask>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct HeartbeatRequest {
    pub task_id: u64,
    pub lease_id: Uuid,
    pub fencing_token: u64,
    #[serde(default)]
    pub progress_pct: f32,
    pub lease_ttl_secs: Option<u64>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct HeartbeatResponse {
    pub lease_expires_at_ms: i64,
    pub renewed_gpu_slots: usize,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct NextStageItem {
    pub stage: PipelineStage,
    #[serde(default)]
    pub language: String,
    pub chunk_index: Option<i32>,
    pub segment_index: Option<i32>,
    #[serde(default)]
    pub payload: Value,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct CommitRequest {
    pub task_id: u64,
    pub lease_id: Uuid,
    pub fencing_token: u64,
    #[serde(default)]
    pub worker_id: String,
    #[serde(default)]
    pub artifacts: Value,
    #[serde(default)]
    pub next_items: Vec<NextStageItem>,
    pub set_remaining_chunks: Option<u32>,
    pub set_job_status: Option<JobStatus>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct CommitResponse {
    pub committed_task_id: u64,
    pub enqueued_task_ids: Vec<u64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub receipt: Option<CompletionReceipt>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct CompletionReceipt {
    pub lease_id: Uuid,
    pub fencing_token: u64,
    pub task_revision: u64,
    pub job_revision: u64,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum WorkerErrorKind {
    Transient,
    RateLimit,
    NvencCapacity,
    GpuOom,
    InvalidInput,
    InvalidOutput,
    Permanent,
    Cancelled,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct FailRequest {
    pub task_id: u64,
    pub lease_id: Uuid,
    pub fencing_token: u64,
    pub error_kind: WorkerErrorKind,
    #[serde(default)]
    pub error_code: String,
    #[serde(default)]
    pub error_message: String,
    pub gpu_index: Option<u32>,
    #[serde(default = "default_oom_cooldown_ms")]
    pub oom_cooldown_ms: i64,
    #[serde(default)]
    pub retry_after_ms: Option<u64>,
}

fn default_oom_cooldown_ms() -> i64 {
    60_000
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct FailResponse {
    pub task_id: u64,
    pub status: String,
    pub retry_count: u32,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct GpuAcquireRequest {
    pub task_id: u64,
    pub lease_id: Uuid,
    pub fencing_token: u64,
    pub worker_id: String,
    #[serde(default = "default_slot_kind")]
    pub slot_kind: SlotKind,
    pub preferred_gpu: Option<u32>,
    pub lease_ttl_secs: Option<u64>,
}

fn default_slot_kind() -> SlotKind {
    SlotKind::Nvenc
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct GpuReleaseRequest {
    pub task_id: u64,
    pub lease_id: Uuid,
    pub fencing_token: u64,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct JobProgressView {
    #[serde(default)]
    pub current_stage: Option<String>,
    pub job_id: String,
    pub title: String,
    pub status: JobStatus,
    pub is_paused: bool,
    pub draining: bool,
    pub priority_boost: i32,
    pub num_chunks: u32,
    pub remaining_chunks: u32,
    pub completion_pct: f64,
    pub pending_tasks: usize,
    pub leased_tasks: usize,
    pub done_tasks: usize,
    pub failed_tasks: usize,
    pub thumbnail_state: String,
    #[serde(default)]
    pub outputs: Vec<serde_json::Value>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct JobLaneView {
    pub language: String,
    pub state: String,
    pub has_final: bool,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct JobDetailView {
    pub job: JobProgressView,
    pub workflow_mode: Option<WorkflowMode>,
    pub config_version_id: Option<i64>,
    pub lanes: Vec<JobLaneView>,
    #[serde(default)]
    pub stage_progress: Vec<serde_json::Value>,
    #[serde(default)]
    pub cleanup_reports: Vec<serde_json::Value>,
    #[serde(default)]
    pub stage_attempts: Vec<serde_json::Value>,
    #[serde(default)]
    pub cost_estimate: serde_json::Value,
}

#[derive(Debug, Clone, Copy, Default, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum SttProfile {
    Mock,
    #[default]
    FunasrLocal,
}

impl SttProfile {
    pub(crate) fn as_str(self) -> &'static str {
        match self {
            Self::Mock => "mock",
            Self::FunasrLocal => "funasr_local",
        }
    }
}

fn default_render_threads() -> u8 {
    1
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct PipelineSettings {
    #[serde(default)]
    pub stt_profile: SttProfile,
    #[serde(default = "default_render_threads")]
    pub render_threads: u8,
    /// Unknown settings keys (e.g. `shared_tier_configs`, `defaults`, `render_config`)
    /// are preserved verbatim so the V2 settings API can store and roll back them.
    #[serde(flatten)]
    pub extra: serde_json::Map<String, Value>,
}

impl Default for PipelineSettings {
    fn default() -> Self {
        Self {
            stt_profile: SttProfile::default(),
            render_threads: default_render_threads(),
            extra: serde_json::Map::new(),
        }
    }
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ConfigSnapshot {
    pub version_id: i64,
    pub settings: PipelineSettings,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ActivateConfigRequest {
    pub expected_version_id: i64,
    pub settings: PipelineSettings,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ReprioritizeRequest {
    pub idempotency_key: String,
    pub job_id: String,
    pub priority_boost: i32,
    pub reason: String,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct PauseRequest {
    pub idempotency_key: String,
    pub job_id: String,
    pub paused: bool,
    pub reason: String,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct CancelJobRequest {
    pub idempotency_key: String,
    pub job_id: String,
    pub reason: String,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ArtifactGcRequest {
    #[serde(default = "default_gc_grace_secs")]
    pub grace_period_secs: u64,
    #[serde(default)]
    pub dry_run: bool,
}

fn default_gc_grace_secs() -> u64 {
    300
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ArtifactGcResult {
    pub scanned_files: usize,
    pub referenced_files: usize,
    pub deleted_files: usize,
    pub reclaimed_bytes: u64,
    pub dry_run: bool,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct DrainRequest {
    pub idempotency_key: String,
    pub job_id: Option<String>,
    pub drain: bool,
    pub reason: String,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct RollbackRequest {
    pub idempotency_key: String,
    pub job_id: String,
    pub stage: PipelineStage,
    #[serde(default)]
    pub language: String,
    #[serde(default)]
    pub known_languages: Vec<String>,
    pub chunk_index: Option<i32>,
    pub segment_index: Option<i32>,
    pub reason: String,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct NvencBudgetRequest {
    #[serde(default)]
    pub node_id: String,
    #[serde(default)]
    pub confirmed_exit_lease_id: Option<Uuid>,
    pub idempotency_key: String,
    pub gpu_index: u32,
    #[serde(default = "default_device_name")]
    pub device_name: String,
    #[serde(default = "default_vram_mb")]
    pub vram_mb: u32,
    #[serde(default = "default_slot_kind")]
    pub slot_kind: SlotKind,
    pub slot_count: u32,
    #[serde(default)]
    pub clear_oom_cooldown: bool,
    pub reason: String,
}

fn default_device_name() -> String {
    "gpu".to_string()
}

fn default_vram_mb() -> u32 {
    8192
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct AgentActionResult {
    pub idempotency_key: String,
    pub action_type: String,
    pub applied: bool,
    pub detail: String,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct StageQueue {
    pub pending: usize,
    pub leased: usize,
}

pub(crate) fn empty_stage_queues() -> std::collections::BTreeMap<String, StageQueue> {
    domain::PIPELINE_STAGES
        .iter()
        .map(|stage| {
            (
                stage.as_str().to_owned(),
                StageQueue {
                    pending: 0,
                    leased: 0,
                },
            )
        })
        .collect()
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct HealthResponse {
    #[serde(default)]
    pub stage_queues: std::collections::BTreeMap<String, StageQueue>,
    pub status: String,
    pub draining_all: bool,
    pub active_jobs: usize,
    pub pending_tasks: usize,
    pub leased_tasks: usize,
    pub gpu_slots_total: usize,
    pub gpu_slots_busy: usize,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum TaskQueueStatus {
    Pending,
    Leased,
    Done,
    Failed,
    DeadLetter,
    Cancelled,
}

impl From<StageState> for TaskQueueStatus {
    fn from(value: StageState) -> Self {
        match value {
            StageState::Pending | StageState::RetryScheduled => Self::Pending,
            StageState::Running => Self::Leased,
            StageState::Done | StageState::Skipped => Self::Done,
            StageState::Failed => Self::Failed,
        }
    }
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct WorkerIdentity {
    pub boot_id: Uuid,
    pub worker_boot_id: Uuid,
    #[serde(default)]
    pub gpus: Vec<WorkerGpu>,
    pub total_cpu_millis: Option<i32>,
    pub total_ram_mb: Option<i32>,
    pub free_disk_mb: Option<i64>,
    pub min_disk_headroom_mb: Option<i64>,
}
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct WorkerGpu {
    pub index: u32,
    pub device_id: String,
    pub name: String,
    pub vram_mb: i32,
}
