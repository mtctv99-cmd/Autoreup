pub mod backpressure;
pub mod chunking;
pub mod delivery;
pub mod fencing;
pub mod fingerprint;
pub mod nvenc;
pub mod policy;
pub mod priority;
pub mod resources;
pub mod security;
pub mod state_machine;

pub use backpressure::{
    evaluate_backpressure, evaluate_backpressure_with_disk, BackpressureConfig,
    BackpressureDecision, BackpressureSnapshot,
};
pub use delivery::{validate_delivery_transition, DeliveryState, PublishIntentKey};
pub use fencing::{
    downstream_stages_for_rollback, FencingError, LeaseGuard, RevisionKey, RevisionTable,
};
pub use fingerprint::{content_fingerprint, fingerprint_matches, FINGERPRINT_VERSION};
pub use nvenc::{GpuHealth, GpuSlot, NvencError, NvencGovernor, SlotAllocation, SlotKind};
pub use policy::{evaluate_retry, ErrorClass, FailurePolicy, RetryBudget, RetryDecision};
pub use priority::{
    compute_priority_score, compute_priority_with_aging, stage_base_weight, PriorityInput,
};
pub use resources::{
    DeviceCapacity, NodeCapacity, NodeDeviceKey, NodeResourcePool, ResourceError, ResourceLease,
    ResourceRequest,
};
pub use security::{
    redact_secrets, validate_outbound_url, validate_relative_storage_key,
    validate_safe_metadata_text, SecurityError,
};
pub use state_machine::{
    validate_job_transition, validate_stage_transition, validate_task_state_transition, AudioMode,
    BarrierSpec, JobStatus, LaneKey, PipelineStage, StageScope, StageState, SubtitlePolicy,
    TaskState, TransitionError, PIPELINE_STAGES,
};
