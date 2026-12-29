use std::collections::{HashMap, HashSet};

use async_trait::async_trait;
use std::sync::Mutex;
use std::time::{SystemTime, UNIX_EPOCH};

use serde_json::Value;
use uuid::Uuid;

use domain::{
    compute_priority_with_aging, validate_job_transition, BackpressureConfig,
    BackpressureSnapshot, JobStatus, LaneKey, LeaseGuard, NvencGovernor, PipelineStage,
    PriorityInput, RevisionTable, SlotAllocation, SlotKind,
};

use crate::models::{
    ActivateConfigRequest, AgentActionResult, ClaimRequest, ClaimedTask, CommitRequest,
    CommitResponse, ConfigSnapshot, CreateJobRequest, DrainRequest, EnqueueTaskRequest,
    FailRequest, FailResponse, GpuAcquireRequest, GpuReleaseRequest, HealthResponse,
    HeartbeatRequest, HeartbeatResponse, JobProgressView, NvencBudgetRequest, PipelineSettings,
    ReprioritizeRequest, RollbackRequest, SttProfile, TaskQueueStatus, WorkerErrorKind,
};
use crate::store::{ControlPlaneStore, StoreError};

use super::local_graph::{self, Graph, Task};
use crate::{CompletionReceipt, WorkflowMode};

fn now_ms() -> i64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default()
        .as_millis() as i64
}

#[derive(Debug, Clone)]
struct JobRecord {
    enqueue_seq: u64,
    admission_parked: bool,
    profile: Option<&'static str>,
    job_id: String,
    source_url: String,
    title: String,
    status: JobStatus,
    is_paused: bool,
    draining: bool,
    graph_v1: bool,
    intake_request: Option<Value>,
    mode: Option<WorkflowMode>,
    revision: u64,
    target_languages: Vec<String>,
    voice_id: Option<String>,
    num_chunks: u32,
    remaining_chunks: u32,
    priority_boost: i32,
}

#[derive(Debug, Clone)]
struct TaskRecord {
    created_at_ms: i64,
    id: u64,
    job_id: String,
    stage: PipelineStage,
    language: String,
    chunk_index: Option<i32>,
    segment_index: Option<i32>,
    item_key: String,
    task_revision: u64,
    job_revision: u64,
    receipt: Option<(Value, CommitResponse)>,
    status: TaskQueueStatus,
    run_after_ms: i64,
    retry_count: u32,
    lease_id: Option<Uuid>,
    fencing_token: u64,
    leased_by: Option<String>,
    lease_expires_at_ms: Option<i64>,
    payload: Value,
    artifacts: Value,
}

#[derive(Debug, Default, Clone)]
struct InnerState {
    next_task_id: u64,
    draining_all: bool,
    next_enqueue_seq: u64,
    was_tts_throttled: HashSet<&'static str>,
    backpressure_cfg: BackpressureConfig,
    jobs: HashMap<String, JobRecord>,
    tasks: HashMap<u64, TaskRecord>,
    revisions: RevisionTable,
    nvenc: NvencGovernor,
    agent_actions: HashMap<String, AgentActionResult>,
    pause_requests: HashMap<String, Value>,
    config_versions: Vec<(i64, PipelineSettings)>,
    active_config_version_id: i64,
    next_config_version_id: i64,
}

impl InnerState {
    fn new_with_defaults() -> Self {
        let mut nvenc = NvencGovernor::new();
        // Default dev GPU topology (1 GPU, 2 NVENC + 1 Demucs + 1 ImageGen)
        nvenc.configure_gpu(0, "dev-gpu-0", 8192, SlotKind::Nvenc, 2);
        nvenc.configure_gpu(0, "dev-gpu-0", 8192, SlotKind::Demucs, 1);
        nvenc.configure_gpu(0, "dev-gpu-0", 8192, SlotKind::ImageGen, 1);
        Self {
            next_task_id: 1,
            draining_all: false,
            next_enqueue_seq: 0,
            was_tts_throttled: HashSet::new(),
            backpressure_cfg: BackpressureConfig::default(),
            jobs: HashMap::new(),
            tasks: HashMap::new(),
            revisions: RevisionTable::new(),
            nvenc,
            agent_actions: HashMap::new(),
            pause_requests: HashMap::new(),
            config_versions: vec![(
                1,
                PipelineSettings {
                    stt_profile: SttProfile::FunasrLocal,
                    render_threads: 1,
                    extra: Default::default(),
                },
            )],
            active_config_version_id: 1,
            next_config_version_id: 2,
        }
    }

    fn reap_expired(&mut self, ts_ms: i64) -> usize {
        self.nvenc.reap_expired(ts_ms);
        let expired_ids: Vec<u64> = self
            .tasks
            .values()
            .filter(|t| {
                t.status == TaskQueueStatus::Leased
                    && t.lease_expires_at_ms.is_some_and(|exp| exp <= ts_ms)
            })
            .map(|t| t.id)
            .collect();

        let expired_ids_len = expired_ids.len();
        let mut jobs = HashSet::new();
        for id in expired_ids {
            if let Some(task) = self.tasks.get_mut(&id) {
                if let Some(lease_id) = task.lease_id {
                    self.nvenc.release_for_lease(lease_id, task.fencing_token);
                }
                task.transient_retry(ts_ms);
                if task.status == TaskQueueStatus::DeadLetter {
                    jobs.insert(task.job_id.clone());
                }
                task.lease_id = None;
                task.leased_by = None;
                task.lease_expires_at_ms = None;
            }
        }
        for job in jobs {
            self.refresh_graph(&job);
        }
        expired_ids_len
    }

    fn graph_tasks(&self, job: &str) -> Vec<Task> {
        self.tasks
            .values()
            .filter(|t| t.job_id == job && self.is_current(t))
            .map(|t| Task {
                stage: t.stage,
                lane: t.language.clone(),
                chunk: t.chunk_index,
                output: (t.status == TaskQueueStatus::Done).then(|| t.artifacts.clone()),
                failed: matches!(
                    t.status,
                    TaskQueueStatus::DeadLetter | TaskQueueStatus::Failed
                ),
            })
            .collect()
    }

    fn is_current(&self, task: &TaskRecord) -> bool {
        task.task_revision
            == self
                .revisions
                .current(&task.job_id, task.stage, &task.language)
    }

    fn refresh_graph(&mut self, job_id: &str) {
        let job = &self.jobs[job_id];
        if job.graph_v1 {
            let (status, remaining) = job.graph().progress(&self.graph_tasks(job_id));
            let job = self.jobs.get_mut(job_id).expect("job exists");
            // Only claim admits pending jobs; rollback can refresh an unclaimed root.
            if (job.status, status) != (JobStatus::Pending, JobStatus::Running) {
                job.status = status;
            }
            job.remaining_chunks = remaining;
        }
    }

    fn runnable(&self, task: &TaskRecord, profile: &str, ts_ms: i64) -> bool {
        task.status == TaskQueueStatus::Pending && task.run_after_ms <= ts_ms
            && self.is_current(task) && task.stage != PipelineStage::Publish
            && self.jobs.get(&task.job_id).is_some_and(|job| {
                !job.is_paused && !job.draining && job.profile.is_none_or(|p| p == profile)
                && (!job.status.is_terminal() || (job.status == JobStatus::ReadyLocal
                    && matches!(task.stage, PipelineStage::Thumbnail | PipelineStage::Metadata | PipelineStage::Watermark)))
            })
    }

    fn snapshot_backpressure(&self, profile: &str, ts_ms: i64, leases: &HashMap<String, u32>) -> BackpressureSnapshot {
        let active_jobs = self.jobs.values().filter(|j| j.status != JobStatus::Pending && !j.status.is_terminal()
            && ((!j.is_paused && !j.draining && !j.admission_parked) || leases.contains_key(&j.job_id))).count();
        let mut snap = BackpressureSnapshot { active_jobs, ..Default::default() };
        for t in self.tasks.values().filter(|t| self.runnable(t, profile, ts_ms)) {
            let j = &self.jobs[&t.job_id];
            if active_jobs >= self.backpressure_cfg.max_active_jobs && (j.status == JobStatus::Pending || j.admission_parked) && !leases.contains_key(&t.job_id) { continue; }
            match t.stage {
                PipelineStage::Tts => snap.pending_tts_segments += 1,
                PipelineStage::CleanChunk | PipelineStage::OverlayChunk => {
                    snap.pending_overlay_chunks += 1
                }
                _ => {}
            }
        }
        snap
    }

    fn insert_task(&mut self, req: EnqueueTaskRequest, ts_ms: i64) -> Result<u64, StoreError> {
        let job = self
            .jobs
            .get(&req.job_id)
            .ok_or_else(|| StoreError::NotFound(format!("job {}", req.job_id)))?;
        if req.stage == PipelineStage::Publish {
            return Err(StoreError::InvalidInput("publish disabled in lab".into()));
        }
        let graph_v1 = job.graph_v1;
        let job_revision = job.revision;

        let lane = LaneKey::new(
            &req.job_id,
            req.stage,
            &req.language,
            req.chunk_index,
            req.segment_index,
        );
        let item_key = lane.item_key();
        let task_revision = self
            .revisions
            .current(&req.job_id, req.stage, &lane.language);

        let dup = self.tasks.values().any(|t| {
            t.stage == req.stage
                && t.item_key == item_key
                && t.task_revision == task_revision
                && (graph_v1
                    || matches!(t.status, TaskQueueStatus::Pending | TaskQueueStatus::Leased))
        });
        if dup {
            return Err(StoreError::AlreadyExists(format!(
                "active task already exists for ({:?}, {}, rev {})",
                req.stage, item_key, task_revision
            )));
        }

        let id = self.next_task_id;
        self.next_task_id += 1;
        self.tasks.insert(
            id,
            TaskRecord {
                created_at_ms: ts_ms,
                id,
                job_id: req.job_id,
                stage: req.stage,
                language: lane.language,
                chunk_index: req.chunk_index,
                segment_index: req.segment_index,
                item_key,
                task_revision,
                job_revision,
                receipt: None,
                status: TaskQueueStatus::Pending,
                run_after_ms: ts_ms,
                retry_count: 0,
                lease_id: None,
                fencing_token: 0,
                leased_by: None,
                lease_expires_at_ms: None,
                payload: req.payload,
                artifacts: Value::Null,
            },
        );
        Ok(id)
    }

    fn verify_leased_task(
        &self,
        task_id: u64,
        lease_id: Uuid,
        fencing_token: u64,
    ) -> Result<&TaskRecord, StoreError> {
        let task = self
            .tasks
            .get(&task_id)
            .ok_or_else(|| StoreError::NotFound(format!("task {task_id}")))?;
        if task.status != TaskQueueStatus::Leased {
            return Err(StoreError::Conflict(format!(
                "task {task_id} is {:?}, not leased",
                task.status
            )));
        }
        if task
            .lease_expires_at_ms
            .is_some_and(|expires| expires <= now_ms())
        {
            return Err(StoreError::Conflict(format!(
                "lease expired for task {task_id}"
            )));
        }
        let guard = LeaseGuard {
            lease_id: task
                .lease_id
                .ok_or_else(|| StoreError::Conflict("missing lease_id".into()))?,
            fencing_token: task.fencing_token,
            task_revision: task.task_revision,
        };
        let current_rev = self
            .revisions
            .current(&task.job_id, task.stage, &task.language);
        guard.verify(
            lease_id,
            fencing_token,
            current_rev,
            task.stage,
            &task.language,
        )?;
        Ok(task)
    }
}

impl JobRecord {
    fn graph(&self) -> Graph<'_> {
        Graph {
            job: &self.job_id,
            source: &self.source_url,
            title: &self.title,
            source_language: "zh",
            chunks: self.num_chunks,
            auto_chunks: self.intake_request.as_ref().is_some_and(|r| r["num_chunks"] == 0),
            lanes: &self.target_languages,
            outputs: &[],
            mode: self.mode,
            voice_id: self.voice_id.as_deref(),
            intro_trim_seconds: 0.0,
        }
    }
}

impl TaskRecord {
    fn transient_retry(&mut self, ts_ms: i64) -> &'static str {
        let (count, delay) = local_graph::transient_retry(self.retry_count);
        self.retry_count = count;
        if let Some(delay) = delay {
            self.status = TaskQueueStatus::Pending;
            self.run_after_ms = ts_ms + delay;
            "pending"
        } else {
            self.status = TaskQueueStatus::DeadLetter;
            "dead_letter"
        }
    }
}

pub struct InMemoryStore {
    inner: Mutex<InnerState>,
}

impl Default for InMemoryStore {
    fn default() -> Self {
        Self::new()
    }
}

impl InMemoryStore {
    pub fn new() -> Self {
        Self {
            inner: Mutex::new(InnerState::new_with_defaults()),
        }
    }

    pub fn with_backpressure(cfg: BackpressureConfig) -> Self {
        let mut state = InnerState::new_with_defaults();
        state.backpressure_cfg = cfg;
        Self {
            inner: Mutex::new(state),
        }
    }
}

#[async_trait]
impl ControlPlaneStore for InMemoryStore {
    async fn health(&self) -> Result<HealthResponse, StoreError> {
        let state = self.inner.lock().expect("store lock");
        let ts_ms = now_ms();

        let active_jobs = state
            .jobs
            .values()
            .filter(|j| !j.status.is_terminal())
            .count();
        let mut stage_queues = crate::empty_stage_queues();
        for task in state.tasks.values() {
            let queue = stage_queues
                .get_mut(task.stage.as_str())
                .expect("known pipeline stage");
            match task.status {
                TaskQueueStatus::Pending => queue.pending += 1,
                TaskQueueStatus::Leased => queue.leased += 1,
                _ => {}
            }
        }
        let gpu_slots_total = state.nvenc.slots().len();
        let gpu_slots_busy = state
            .nvenc
            .slots()
            .iter()
            .filter(|s| {
                s.lease_id.is_some() && s.expires_at_ms.is_none_or(|expires| expires > ts_ms)
            })
            .count();

        Ok(HealthResponse {
            status: "ok".to_string(),
            draining_all: state.draining_all,
            active_jobs,
            pending_tasks: stage_queues.values().map(|q| q.pending).sum(),
            leased_tasks: stage_queues.values().map(|q| q.leased).sum(),
            stage_queues,
            gpu_slots_total,
            gpu_slots_busy,
        })
    }

    async fn create_job(&self, req: CreateJobRequest) -> Result<JobProgressView, StoreError> {
        self.create(req, false)
    }

    async fn intake_local_job(&self, req: CreateJobRequest) -> Result<JobProgressView, StoreError> {
        local_graph::validate_intake(&req)?;
        self.create(req, true)
    }

    async fn active_config(&self) -> Result<ConfigSnapshot, StoreError> {
        let state = self.inner.lock().expect("store lock");
        let version_id = state.active_config_version_id;
        let settings = state
            .config_versions
            .iter()
            .find(|(id, _)| *id == version_id)
            .map(|(_, settings)| settings.clone())
            .ok_or_else(|| StoreError::NotFound(format!("config version {version_id}")))?;
        Ok(ConfigSnapshot {
            version_id,
            settings,
        })
    }

    async fn activate_config(
        &self,
        req: ActivateConfigRequest,
    ) -> Result<ConfigSnapshot, StoreError> {
        if req.expected_version_id <= 0 || !(1..=16).contains(&req.settings.render_threads) {
            return Err(StoreError::InvalidInput(
                "invalid configuration version or render thread count".into(),
            ));
        }
        let mut state = self.inner.lock().expect("store lock");
        if state.active_config_version_id != req.expected_version_id {
            return Err(StoreError::Conflict(
                "configuration changed since it was read".into(),
            ));
        }
        let version_id = state.next_config_version_id;
        state.next_config_version_id += 1;
        state
            .config_versions
            .push((version_id, req.settings.clone()));
        state.active_config_version_id = version_id;
        Ok(ConfigSnapshot {
            version_id,
            settings: req.settings,
        })
    }

    async fn rollback_config(
        &self,
        target_version_id: Option<i64>,
    ) -> Result<ConfigSnapshot, StoreError> {
        let mut state = self.inner.lock().expect("store lock");
        let target_id = match target_version_id {
            Some(id) if id > 0 => {
                if !state.config_versions.iter().any(|(vid, _)| *vid == id) {
                    return Err(StoreError::NotFound(format!("config version {id}")));
                }
                id
            }
            Some(_) => {
                return Err(StoreError::InvalidInput(
                    "target version id must be positive".into(),
                ))
            }
            None => {
                let active = state.active_config_version_id;
                let mut ids: Vec<i64> = state.config_versions.iter().map(|(id, _)| *id).collect();
                ids.sort_unstable_by(|a, b| b.cmp(a));
                let idx = ids
                    .iter()
                    .position(|&id| id == active)
                    .ok_or_else(|| StoreError::NotFound(format!("config version {active}")))?;
                ids.get(idx + 1).copied().ok_or_else(|| {
                    StoreError::NotFound("no previous settings version available".into())
                })?
            }
        };
        let settings = state
            .config_versions
            .iter()
            .find(|(id, _)| *id == target_id)
            .map(|(_, settings)| settings.clone())
            .ok_or_else(|| StoreError::NotFound(format!("config version {target_id}")))?;
        state.active_config_version_id = target_id;
        Ok(ConfigSnapshot {
            version_id: target_id,
            settings,
        })
    }

    async fn list_config_history(&self, limit: usize) -> Result<Vec<Value>, StoreError> {
        let state = self.inner.lock().expect("store lock");
        let mut versions: Vec<(i64, PipelineSettings)> = state.config_versions.clone();
        versions.sort_by(|a, b| b.0.cmp(&a.0));
        let ts_ms = now_ms();
        Ok(versions
            .into_iter()
            .take(limit.clamp(1, 200))
            .map(|(id, settings)| {
                serde_json::json!({
                    "version_id": id.to_string(),
                    "timestamp": ts_ms,
                    "actor": "control_plane",
                    "reason": "config_version",
                    "snapshot": settings,
                })
            })
            .collect())
    }

    async fn enqueue_task(&self, req: EnqueueTaskRequest) -> Result<u64, StoreError> {
        let mut state = self.inner.lock().expect("store lock");
        if state.jobs.get(&req.job_id).is_some_and(|job| job.graph_v1) {
            return Err(StoreError::InvalidInput(
                "v1 graph owns task scheduling".into(),
            ));
        }
        state.insert_task(req, now_ms())
    }

    async fn list_jobs_progress(&self) -> Result<Vec<JobProgressView>, StoreError> {
        let state = self.inner.lock().expect("store lock");
        Ok(build_progress_views(&state))
    }

    async fn claim_tasks(&self, req: ClaimRequest) -> Result<Vec<ClaimedTask>, StoreError> {
        if req.stages.is_empty() {
            return Err(StoreError::InvalidInput("stages cannot be empty".into()));
        }
        let mut state = self.inner.lock().expect("store lock");
        let ts_ms = now_ms();
        state.reap_expired(ts_ms);

        if state.draining_all {
            return Ok(Vec::new());
        }

        let mut active_per_job: HashMap<String, u32> = HashMap::new();
        for t in state.tasks.values() {
            if t.status == TaskQueueStatus::Leased {
                *active_per_job.entry(t.job_id.clone()).or_insert(0) += 1;
            }
        }

        let profile = req.stt_profile.as_str();
        let snap = state.snapshot_backpressure(profile, ts_ms, &active_per_job);
        let cfg = state.backpressure_cfg;
        let throttled = cfg.tts_throttled(snap, state.was_tts_throttled.contains(profile));
        if throttled { state.was_tts_throttled.insert(profile); } else { state.was_tts_throttled.remove(profile); }
        let mut remaining_starts = cfg.max_active_jobs.saturating_sub(snap.active_jobs);
        let mut candidates: Vec<_> = state.tasks.values()
            .filter(|t| req.stages.contains(&t.stage) && state.runnable(t, profile, ts_ms)
                && cfg.allows_workflow(t.stage, state.jobs[&t.job_id].mode.map(|m| m.as_str()), snap, throttled))
            .map(|t| {
                let job = &state.jobs[&t.job_id];
                let score = compute_priority_with_aging(PriorityInput {
                    stage: t.stage,
                    total_chunks: job.num_chunks,
                    remaining_chunks: job.remaining_chunks,
                    priority_boost: job.priority_boost,
                    active_tasks_for_job: active_per_job.get(&t.job_id).copied().unwrap_or(0),
                }, (ts_ms - t.created_at_ms).max(0) as u64 / 1000);
                (job.enqueue_seq, score, t.run_after_ms, t.id)
            }).collect();
        candidates.sort_by(|a, b| a.0.cmp(&b.0).then_with(|| b.1.total_cmp(&a.1))
            .then_with(|| a.2.cmp(&b.2)).then_with(|| a.3.cmp(&b.3)));

        let max_tasks = req.max_tasks.clamp(1, 256);
        let ttl_secs = req.lease_ttl_secs.clamp(5, 3_600);
        let expires_at_ms = ts_ms + (ttl_secs as i64) * 1_000;
        let mut claimed = Vec::new();

        for (_, score, _, task_id) in candidates {
            let task = &state.tasks[&task_id];
            let job = &state.jobs[&task.job_id];
            if (job.status == JobStatus::Pending || job.admission_parked) && !job.status.is_terminal() && !active_per_job.contains_key(&task.job_id) {
                if remaining_starts == 0 { continue; }
                remaining_starts -= 1;
            }
            let graph_v1 = job.graph_v1;
            let mode = job.mode;
            let lease_id = Uuid::new_v4();
            let job_id_to_run = {
                let task = state.tasks.get_mut(&task_id).expect("candidate exists");
                task.status = TaskQueueStatus::Leased;
                task.fencing_token += 1;
                task.lease_id = Some(lease_id);
                task.leased_by = Some(req.worker_id.clone());
                task.lease_expires_at_ms = Some(expires_at_ms);

                let mut payload = task.payload.clone();
                if graph_v1 {
                    if let Some(path) = local_graph::output_path(
                        task.stage,
                        task.id,
                        task.task_revision,
                        lease_id,
                        mode,
                    ) {
                        payload["output_path"] = Value::String(path);
                    }
                }
                claimed.push(ClaimedTask {
                    task_id: task.id,
                    job_id: task.job_id.clone(),
                    stage: task.stage,
                    language: task.language.clone(),
                    chunk_index: task.chunk_index,
                    segment_index: task.segment_index,
                    item_key: task.item_key.clone(),
                    task_revision: task.task_revision,
                    lease_id,
                    fencing_token: task.fencing_token,
                    lease_ttl_secs: ttl_secs,
                    lease_expires_at_ms: expires_at_ms,
                    priority_score: score,
                    payload,
                });
                task.job_id.clone()
            };

            if let Some(job) = state.jobs.get_mut(&job_id_to_run) {
                job.admission_parked = false;
                if job.status == JobStatus::Pending {
                    let _ = validate_job_transition(job.status, JobStatus::Running);
                    job.status = JobStatus::Running;
                }
            }
            if claimed.len() == max_tasks {
                break;
            }
        }

        Ok(claimed)
    }

    async fn heartbeat(&self, req: HeartbeatRequest) -> Result<HeartbeatResponse, StoreError> {
        let mut state = self.inner.lock().expect("store lock");
        let ts_ms = now_ms();
        state.reap_expired(ts_ms);
        state.verify_leased_task(req.task_id, req.lease_id, req.fencing_token)?;

        let ttl_ms = req.lease_ttl_secs.unwrap_or(60).clamp(5, 3_600) as i64 * 1_000;
        let new_exp = ts_ms + ttl_ms;
        if let Some(task) = state.tasks.get_mut(&req.task_id) {
            task.lease_expires_at_ms = Some(new_exp);
        }
        let renewed_gpu_slots =
            state
                .nvenc
                .renew_for_lease(req.lease_id, req.fencing_token, new_exp);

        Ok(HeartbeatResponse {
            lease_expires_at_ms: new_exp,
            renewed_gpu_slots,
        })
    }

    async fn commit_task(&self, req: CommitRequest) -> Result<CommitResponse, StoreError> {
        let mut guard = self.inner.lock().expect("store lock");
        let payload = serde_json::to_value(&req).expect("serializable completion");
        if let Some((previous, receipt)) = guard
            .tasks
            .get(&req.task_id)
            .and_then(|t| t.receipt.as_ref())
        {
            if previous == &payload {
                return Ok(receipt.clone());
            }
            return Err(StoreError::Conflict(
                "completion does not match receipt".into(),
            ));
        }
        let task = guard.verify_leased_task(req.task_id, req.lease_id, req.fencing_token)?;
        let (job_id, stage, lane, chunk) = (
            task.job_id.clone(),
            task.stage,
            task.language.clone(),
            task.chunk_index,
        );
        let job = &guard.jobs[&job_id];
        let graph_v1 = job.graph_v1;
        let receipt = if graph_v1 {
            local_graph::validate_output(
                &req,
                stage,
                task.task_revision,
                job.mode,
                job.num_chunks,
                &task.payload,
            )?;
            Some(CompletionReceipt {
                lease_id: req.lease_id,
                fencing_token: req.fencing_token,
                task_revision: task.task_revision,
                job_revision: task.job_revision,
            })
        } else {
            None
        };
        // ponytail: dev-only store stages a snapshot for atomic commit; durable jobs use PostgreSQL.
        let mut state = guard.clone();
        state
            .nvenc
            .release_for_lease(req.lease_id, req.fencing_token);
        let task = state.tasks.get_mut(&req.task_id).expect("verified");
        task.status = TaskQueueStatus::Done;
        task.artifacts = req.artifacts;
        task.lease_expires_at_ms = None;

        let next = if graph_v1 {
            if stage == PipelineStage::JobInit {
                if let Some(bounds) = task.artifacts["boundaries_ms"].as_array() {
                    let job = state.jobs.get_mut(&job_id).expect("verified");
                    job.num_chunks = (bounds.len() - 1) as u32;
                    job.remaining_chunks = job.num_chunks;
                }
            }
            state.refresh_graph(&job_id);
            state.jobs[&job_id]
                .graph()
                .successors(stage, &lane, chunk, &state.graph_tasks(&job_id))
        } else {
            let job = state.jobs.get_mut(&job_id).expect("verified");
            if let Some(rem) = req.set_remaining_chunks {
                job.remaining_chunks = rem;
            }
            if let Some(status) = req.set_job_status {
                validate_job_transition(job.status, status)?;
                job.status = status;
            }
            req.next_items
                .into_iter()
                .map(|next| EnqueueTaskRequest {
                    job_id: job_id.clone(),
                    stage: next.stage,
                    language: next.language,
                    chunk_index: next.chunk_index,
                    segment_index: next.segment_index,
                    payload: next.payload,
                })
                .collect()
        };
        let now = now_ms();
        let enqueued_task_ids = next
            .into_iter()
            .map(|next| state.insert_task(next, now))
            .collect::<Result<_, _>>()?;
        let response = CommitResponse {
            committed_task_id: req.task_id,
            enqueued_task_ids,
            receipt,
        };
        state.tasks.get_mut(&req.task_id).expect("verified").receipt =
            Some((payload, response.clone()));
        *guard = state;
        Ok(response)
    }

    async fn fail_task(&self, req: FailRequest) -> Result<FailResponse, StoreError> {
        let mut state = self.inner.lock().expect("store lock");
        let ts_ms = now_ms();
        state.reap_expired(ts_ms);
        state.verify_leased_task(req.task_id, req.lease_id, req.fencing_token)?;

        state
            .nvenc
            .release_for_lease(req.lease_id, req.fencing_token);

        if req.error_kind == WorkerErrorKind::GpuOom {
            if let Some(gpu_idx) = req.gpu_index {
                state.nvenc.mark_oom(
                    gpu_idx,
                    req.oom_cooldown_ms.max(1_000),
                    ts_ms,
                    &req.error_message,
                );
            }
        }

        let task = state.tasks.get_mut(&req.task_id).expect("verified");
        task.lease_id = None;
        task.leased_by = None;
        task.lease_expires_at_ms = None;

        let status_str = match req.error_kind {
            WorkerErrorKind::NvencCapacity => {
                task.status = TaskQueueStatus::Pending;
                let delay = super::capacity_delay_secs(task.stage, &req.error_code);
                task.run_after_ms = ts_ms + i64::from(delay) * 1_000;
                "pending"
            }
            WorkerErrorKind::GpuOom => {
                task.status = TaskQueueStatus::Pending;
                task.run_after_ms = ts_ms + 500;
                "pending"
            }
            WorkerErrorKind::Transient | WorkerErrorKind::InvalidOutput => {
                task.transient_retry(ts_ms)
            }
            WorkerErrorKind::RateLimit => {
                let delay = req.retry_after_ms.unwrap_or(5_000).clamp(1_000, 300_000) as i64;
                task.retry_count += 1;
                if task.retry_count < 5 {
                    task.status = TaskQueueStatus::Pending;
                    task.run_after_ms = ts_ms + delay;
                    "pending"
                } else {
                    task.status = TaskQueueStatus::DeadLetter;
                    "dead_letter"
                }
            }
            WorkerErrorKind::Permanent | WorkerErrorKind::InvalidInput => {
                task.retry_count += 1;
                task.status = TaskQueueStatus::Failed;
                "failed"
            }
            WorkerErrorKind::Cancelled => {
                task.status = TaskQueueStatus::Cancelled;
                "cancelled"
            }
        };

        let retry_count = task.retry_count;
        let job = task.job_id.clone();
        if matches!(status_str, "failed" | "dead_letter") {
            state.refresh_graph(&job);
        }
        Ok(FailResponse {
            task_id: req.task_id,
            status: status_str.to_string(),
            retry_count,
        })
    }

    async fn acquire_gpu(&self, req: GpuAcquireRequest) -> Result<SlotAllocation, StoreError> {
        let mut state = self.inner.lock().expect("store lock");
        let ts_ms = now_ms();
        state.reap_expired(ts_ms);
        state.verify_leased_task(req.task_id, req.lease_id, req.fencing_token)?;

        let ttl_ms = req.lease_ttl_secs.unwrap_or(60).clamp(5, 3_600) as i64 * 1_000;
        let alloc = state
            .nvenc
            .acquire(
                req.task_id,
                req.lease_id,
                req.fencing_token,
                req.worker_id,
                req.slot_kind,
                req.preferred_gpu,
                ts_ms,
                ttl_ms,
            )
            .map_err(|e| StoreError::GpuBusy(e.to_string()))?;
        Ok(alloc)
    }

    async fn release_gpu(&self, req: GpuReleaseRequest) -> Result<usize, StoreError> {
        let mut state = self.inner.lock().expect("store lock");
        let ts_ms = now_ms();
        state.reap_expired(ts_ms);
        state.verify_leased_task(req.task_id, req.lease_id, req.fencing_token)?;
        Ok(state
            .nvenc
            .release_for_lease(req.lease_id, req.fencing_token))
    }

    async fn reprioritize(
        &self,
        req: ReprioritizeRequest,
    ) -> Result<AgentActionResult, StoreError> {
        let mut state = self.inner.lock().expect("store lock");
        if let Some(prev) = state.agent_actions.get(&req.idempotency_key) {
            return Ok(prev.clone());
        }
        let job = state
            .jobs
            .get_mut(&req.job_id)
            .ok_or_else(|| StoreError::NotFound(format!("job {}", req.job_id)))?;
        job.priority_boost = req.priority_boost;

        let result = AgentActionResult {
            idempotency_key: req.idempotency_key.clone(),
            action_type: "reprioritize".to_string(),
            applied: true,
            detail: format!(
                "job {} priority_boost={} ({})",
                req.job_id, req.priority_boost, req.reason
            ),
        };
        state
            .agent_actions
            .insert(req.idempotency_key, result.clone());
        Ok(result)
    }

    async fn set_pause(&self, req: crate::PauseRequest) -> Result<AgentActionResult, StoreError> {
        let mut state = self.inner.lock().expect("store lock");
        let payload = serde_json::json!(&req);
        if let Some(previous) = state.agent_actions.get(&req.idempotency_key) {
            return if state.pause_requests.get(&req.idempotency_key) == Some(&payload) {
                Ok(previous.clone())
            } else {
                Err(StoreError::Conflict(
                    "pause request does not match prior action".into(),
                ))
            };
        }
        let job = state
            .jobs
            .get_mut(&req.job_id)
            .filter(|job| job.graph_v1)
            .ok_or_else(|| StoreError::NotFound(format!("v1 job {}", req.job_id)))?;
        job.is_paused = req.paused;
        job.admission_parked |= req.paused;
        let result = AgentActionResult {
            idempotency_key: req.idempotency_key,
            action_type: "pause".into(),
            applied: true,
            detail: format!("job {} paused={}", req.job_id, req.paused),
        };
        state
            .pause_requests
            .insert(result.idempotency_key.clone(), payload);
        state
            .agent_actions
            .insert(result.idempotency_key.clone(), result.clone());
        Ok(result)
    }

    async fn set_drain(&self, req: DrainRequest) -> Result<AgentActionResult, StoreError> {
        let mut state = self.inner.lock().expect("store lock");
        if let Some(prev) = state.agent_actions.get(&req.idempotency_key) {
            return Ok(prev.clone());
        }
        let detail = if let Some(ref job_id) = req.job_id {
            let job = state
                .jobs
                .get_mut(job_id)
                .ok_or_else(|| StoreError::NotFound(format!("job {job_id}")))?;
            job.draining = req.drain;
            job.admission_parked |= req.drain;
            format!("job {} draining={} ({})", job_id, req.drain, req.reason)
        } else {
            state.draining_all = req.drain;
            format!("global draining_all={} ({})", req.drain, req.reason)
        };

        let result = AgentActionResult {
            idempotency_key: req.idempotency_key.clone(),
            action_type: "drain".to_string(),
            applied: true,
            detail,
        };
        state
            .agent_actions
            .insert(req.idempotency_key, result.clone());
        Ok(result)
    }

    async fn cancel_job(
        &self,
        req: crate::CancelJobRequest,
    ) -> Result<AgentActionResult, StoreError> {
        let mut state = self.inner.lock().expect("store lock");
        if let Some(prev) = state.agent_actions.get(&req.idempotency_key) {
            return Ok(prev.clone());
        }
        let job = state
            .jobs
            .get_mut(&req.job_id)
            .ok_or_else(|| StoreError::NotFound(format!("job {}", req.job_id)))?;
        job.status = JobStatus::Cancelled;
        let ids: Vec<u64> = state
            .tasks
            .values()
            .filter(|t| {
                t.job_id == req.job_id
                    && matches!(t.status, TaskQueueStatus::Pending | TaskQueueStatus::Leased)
            })
            .map(|t| t.id)
            .collect();
        let mut cancelled = 0usize;
        for id in ids {
            if let Some((lease_id, fencing_token)) = state
                .tasks
                .get(&id)
                .and_then(|t| t.lease_id.map(|l| (l, t.fencing_token)))
            {
                state.nvenc.release_for_lease(lease_id, fencing_token);
            }
            if let Some(task) = state.tasks.get_mut(&id) {
                task.status = TaskQueueStatus::Cancelled;
                task.lease_id = None;
                task.leased_by = None;
                task.lease_expires_at_ms = None;
                cancelled += 1;
            }
        }
        let result = AgentActionResult {
            idempotency_key: req.idempotency_key.clone(),
            action_type: "cancel".to_string(),
            applied: true,
            detail: format!(
                "job {} cancelled (tasks={cancelled}): {}",
                req.job_id, req.reason
            ),
        };
        state
            .agent_actions
            .insert(req.idempotency_key, result.clone());
        Ok(result)
    }

    async fn update_nvenc_budget(
        &self,
        req: NvencBudgetRequest,
    ) -> Result<AgentActionResult, StoreError> {
        let mut state = self.inner.lock().expect("store lock");
        if let Some(prev) = state.agent_actions.get(&req.idempotency_key) {
            return Ok(prev.clone());
        }
        state.nvenc.configure_gpu(
            req.gpu_index,
            req.device_name,
            req.vram_mb,
            req.slot_kind,
            req.slot_count,
        );
        if req.clear_oom_cooldown {
            state.nvenc.release_cooldown(req.gpu_index);
        }

        let result = AgentActionResult {
            idempotency_key: req.idempotency_key.clone(),
            action_type: "nvenc_budget".to_string(),
            applied: true,
            detail: format!(
                "gpu={} kind={:?} slot_count={} clear_oom={} ({})",
                req.gpu_index, req.slot_kind, req.slot_count, req.clear_oom_cooldown, req.reason
            ),
        };
        state
            .agent_actions
            .insert(req.idempotency_key, result.clone());
        Ok(result)
    }

    async fn rollback_job(&self, req: RollbackRequest) -> Result<AgentActionResult, StoreError> {
        let mut state = self.inner.lock().expect("store lock");
        if let Some(prev) = state.agent_actions.get(&req.idempotency_key) {
            return Ok(prev.clone());
        }
        if req.stage == PipelineStage::Publish {
            return Err(StoreError::InvalidInput("publish disabled in lab".into()));
        }
        let job = state
            .jobs
            .get(&req.job_id)
            .ok_or_else(|| StoreError::NotFound(format!("job {}", req.job_id)))?;
        if job.status == JobStatus::Cancelled {
            return Err(StoreError::Conflict("cannot roll back a cancelled job".into()));
        }
        let graph_v1 = job.graph_v1;
        if !graph_v1 && matches!(req.stage, PipelineStage::Metadata | PipelineStage::Thumbnail) {
            return Err(StoreError::InvalidInput(
                "side task rollback requires a saved graph".into(),
            ));
        }
        let known_languages = if graph_v1 || req.known_languages.is_empty() {
            job.target_languages.clone()
        } else {
            req.known_languages.clone()
        };
        let restart = if graph_v1 {
            job.graph()
                .rollback(&req, &state.graph_tasks(&req.job_id))?
        } else {
            vec![EnqueueTaskRequest {
                job_id: req.job_id.clone(),
                stage: req.stage,
                language: req.language.clone(),
                chunk_index: req.chunk_index,
                segment_index: req.segment_index,
                payload: serde_json::json!({"rollback": true, "reason": req.reason}),
            }]
        };
        let mut updated = state.clone();
        if graph_v1 {
            updated
                .jobs
                .get_mut(&req.job_id)
                .expect("job exists")
                .revision += 1;
        }
        let bumped = updated.revisions.bump_rollback(
            &req.job_id,
            req.stage,
            &req.language,
            &known_languages,
        );
        let affected: HashSet<(PipelineStage, String)> = bumped
            .iter()
            .map(|(key, _)| (key.stage, key.language.clone()))
            .collect();

        let mut cancelled = 0usize;
        let task_ids: Vec<u64> = updated
            .tasks
            .values()
            .filter(|t| {
                t.job_id == req.job_id
                    && matches!(t.status, TaskQueueStatus::Pending | TaskQueueStatus::Leased)
                    && affected.contains(&(t.stage, t.language.clone()))
            })
            .map(|t| t.id)
            .collect();
        for id in task_ids {
            let lease_info = updated
                .tasks
                .get(&id)
                .and_then(|t| t.lease_id.map(|l| (l, t.fencing_token)));
            if let Some((lease_id, fencing_token)) = lease_info {
                updated.nvenc.release_for_lease(lease_id, fencing_token);
            }
            if let Some(task) = updated.tasks.get_mut(&id) {
                task.status = TaskQueueStatus::Cancelled;
                task.lease_id = None;
                task.leased_by = None;
                task.lease_expires_at_ms = None;
                cancelled += 1;
            }
        }

        let ids = restart
            .into_iter()
            .map(|task| updated.insert_task(task, now_ms()))
            .collect::<Result<Vec<_>, _>>()?;
        let new_task_id = ids[0];
        if graph_v1 {
            updated.refresh_graph(&req.job_id);
        }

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
                bumped.len(),
                req.reason
            ),
        };
        updated
            .agent_actions
            .insert(req.idempotency_key, result.clone());
        *state = updated;
        Ok(result)
    }

    async fn reap_expired_leases(&self) -> Result<usize, StoreError> {
        let mut state = self.inner.lock().expect("store lock");
        let ts_ms = now_ms();
        Ok(state.reap_expired(ts_ms))
    }

    async fn list_agent_actions(&self, limit: usize) -> Result<Vec<AgentActionResult>, StoreError> {
        let state = self.inner.lock().expect("store lock");
        let mut actions: Vec<AgentActionResult> = state.agent_actions.values().cloned().collect();
        actions.sort_by(|a, b| a.idempotency_key.cmp(&b.idempotency_key));
        actions.truncate(limit);
        Ok(actions)
    }
}

impl InMemoryStore {
    fn create(&self, req: CreateJobRequest, graph_v1: bool) -> Result<JobProgressView, StoreError> {
        if !graph_v1 && req.workflow_mode.is_some() {
            return Err(StoreError::InvalidInput(
                "workflow_mode requires /v1/jobs".into(),
            ));
        }
        let mut state = self.inner.lock().expect("store lock");
        let intake_request = graph_v1.then(|| serde_json::json!(&req));
        if let Some(existing) = state.jobs.get(&req.job_id) {
            if local_graph::matches_intake(existing.intake_request.as_ref(), intake_request.as_ref()) {
                return build_progress_views(&state)
                    .into_iter()
                    .find(|j| j.job_id == req.job_id)
                    .ok_or(StoreError::NotFound(req.job_id));
            }
            return Err(StoreError::AlreadyExists(format!("job {}", req.job_id)));
        }
        let langs = if req.target_languages.is_empty() {
            vec!["vi".to_string()]
        } else {
            req.target_languages
        };
        state.next_enqueue_seq += 1;
        let job = JobRecord {
            enqueue_seq: state.next_enqueue_seq,
            admission_parked: false,
            profile: req.workflow_mode.and_then(|_| state.config_versions.iter()
                .find(|(id, _)| *id == state.active_config_version_id).map(|(_, cfg)| cfg.stt_profile.as_str())),
            job_id: req.job_id.clone(),
            source_url: req.source_url,
            title: req.title,
            status: JobStatus::Pending,
            is_paused: false,
            draining: false,
            graph_v1,
            intake_request,
            mode: req.workflow_mode,
            revision: 0,
            target_languages: langs,
            voice_id: req
                .voice_id
                .as_deref()
                .map(str::trim)
                .filter(|voice| !voice.is_empty())
                .map(str::to_string),
            num_chunks: req.num_chunks.max(u32::from(graph_v1)),
            remaining_chunks: req.num_chunks.max(u32::from(graph_v1)),
            priority_boost: req.priority_boost,
        };
        let root = graph_v1.then(|| job.graph().root());
        state.jobs.insert(req.job_id.clone(), job);
        if let Some(root) = root {
            if let Err(error) = state.insert_task(root, now_ms()) {
                state.jobs.remove(&req.job_id);
                return Err(error);
            }
        }
        let jobs = build_progress_views(&state);
        jobs.into_iter()
            .find(|j| j.job_id == req.job_id)
            .ok_or(StoreError::NotFound(req.job_id))
    }
}

fn build_progress_views(state: &InnerState) -> Vec<JobProgressView> {
    let now = now_ms();
    let mut views: Vec<JobProgressView> = state
        .jobs
        .values()
        .map(|job| {
            let mut pending = 0;
            let mut leased = 0;
            let mut done = 0;
            let mut failed = 0;
            let thumbnail_state = local_graph::thumbnail_state(&state.graph_tasks(&job.job_id));
            let mut live_stages = HashSet::new();
            for t in state
                .tasks
                .values()
                .filter(|t| t.job_id == job.job_id && (!job.graph_v1 || state.is_current(t)))
            {
                match t.status {
                    TaskQueueStatus::Pending => pending += 1,
                    TaskQueueStatus::Leased => {
                        leased += 1;
                        if !job.status.is_terminal()
                            && !job.is_paused
                            && state.is_current(t)
                            && t.lease_expires_at_ms.is_some_and(|expiry| expiry > now)
                        {
                            live_stages.insert(t.stage);
                        }
                    }
                    TaskQueueStatus::Done => done += 1,
                    TaskQueueStatus::Failed | TaskQueueStatus::DeadLetter => failed += 1,
                    TaskQueueStatus::Cancelled => {}
                }
            }
            let completion_pct = if job.num_chunks == 0 {
                0.0
            } else {
                let done_chunks = job.num_chunks.saturating_sub(job.remaining_chunks);
                ((f64::from(done_chunks) / f64::from(job.num_chunks)) * 10000.0).round() / 100.0
            };
            JobProgressView {
                job_id: job.job_id.clone(),
                title: job.title.clone(),
                status: job.status,
                is_paused: job.is_paused,
                draining: job.draining,
                priority_boost: job.priority_boost,
                num_chunks: job.num_chunks,
                remaining_chunks: job.remaining_chunks,
                completion_pct,
                pending_tasks: pending,
                leased_tasks: leased,
                current_stage: (live_stages.len() == 1)
                    .then(|| live_stages.iter().next().unwrap().as_str().to_owned()),
                done_tasks: done,
                failed_tasks: failed,
                thumbnail_state: thumbnail_state.into(),
                outputs: vec![],
            }
        })
        .collect();
    views.sort_by_key(|v| state.jobs[&v.job_id].enqueue_seq);
    views
}

#[cfg(test)]
mod capacity_tests {
    use super::*;
    use serde_json::{from_value, json};

    #[tokio::test]
    async fn repeated_tts_capacity_waits_preserve_retry_history() {
        assert_eq!(
            super::super::capacity_delay_secs(PipelineStage::JobInit, "tts_capacity_busy"),
            1
        );
        for stage in ["tts", "final_concat"] {
            let store = InMemoryStore::new();
            let job = json!({"job_id":"tts-waits", "source_url":"fixtures/input.mp4",
                         "num_chunks":1, "target_languages":["vi"]});
            store
                .create_job(serde_json::from_value(job).unwrap())
                .await
                .unwrap();
            let index = (stage == "tts").then_some(0);
            let request = json!({"job_id":"tts-waits", "stage":stage, "language":"vi",
                             "chunk_index":index, "segment_index":index, "payload":{}});
            let id = store
                .enqueue_task(serde_json::from_value(request).unwrap())
                .await
                .unwrap();
            for attempt in 1..=8 {
                let kind = match attempt {
                    4 => "transient",
                    8 => "permanent",
                    _ => "nvenc_capacity",
                };
                let claim = json!({"worker_id":"cpu", "stages":[stage]});
                let task = store
                    .claim_tasks(from_value(claim).unwrap())
                    .await
                    .unwrap()
                    .remove(0);
                assert_eq!(task.task_id, id);
                let body = json!({"task_id":id, "lease_id":task.lease_id,
                "fencing_token":task.fencing_token, "error_kind":kind,
                "error_code":"tts_capacity_busy", "error_message":"fixture"});
                let failures = u32::from(attempt >= 4) + u32::from(attempt == 8);
                let before = now_ms();
                let result = store.fail_task(from_value(body).unwrap()).await.unwrap();
                assert_eq!(result.retry_count, failures);
                let mut state = store.inner.lock().unwrap();
                let record = state.tasks.get_mut(&id).unwrap();
                if kind == "nvenc_capacity" {
                    assert!((before..=now_ms()).contains(&(record.run_after_ms - 30_000)));
                }
                record.run_after_ms = 0;
            }
        }
    }

    #[tokio::test]
    async fn capacity_defers_only_the_leased_task_without_charging_a_retry() {
        for (code, delay_ms) in [
            ("tiger_cpu_busy", 30_000),
            ("gpu_busy", 30_000),
            ("tts_capacity_busy", 30_000),
            ("NvencBusy", 1_000),
        ] {
            let store = InMemoryStore::new();
            store.create_job(from_value(json!({"job_id":"busy", "source_url":"https://example.com/busy", "num_chunks":2})).unwrap()).await.unwrap();
            for chunk in 0..2 {
                store.enqueue_task(from_value(json!({"job_id":"busy", "stage":"tts", "language":"vi", "chunk_index":chunk, "segment_index":0})).unwrap()).await.unwrap();
            }
            let claim: ClaimRequest =
                from_value(json!({"worker_id":"cpu", "stages":["tts"]})).unwrap();
            let first = store.claim_tasks(claim.clone()).await.unwrap().remove(0);
            let failure: FailRequest = from_value(json!({
                "task_id": first.task_id,
                "lease_id": first.lease_id,
                "fencing_token": first.fencing_token,
                "error_kind": "nvenc_capacity",
                "error_code": code
            }))
            .unwrap();
            let before = now_ms();
            let result = store.fail_task(failure.clone()).await.unwrap();
            let after = now_ms();
            assert_eq!(result.status, "pending");
            assert_eq!(result.retry_count, 0);
            assert!(store.fail_task(failure).await.is_err());
            {
                let state = store.inner.lock().unwrap();
                let task = &state.tasks[&first.task_id];
                assert!(
                    task.lease_id.is_none()
                        && task.leased_by.is_none()
                        && task.lease_expires_at_ms.is_none()
                );
                assert!((before..=after).contains(&(task.run_after_ms - delay_ms)));
                let profile = claim.stt_profile.as_str();
                assert!(!state.runnable(task, profile, task.run_after_ms - 1));
                assert!(state.runnable(task, profile, task.run_after_ms));
            }
            let next = store.claim_tasks(claim).await.unwrap();
            assert_eq!(next.len(), 1);
            assert_ne!(next[0].task_id, first.task_id);
        }
    }
}

#[tokio::test]
async fn cancelled_job_rejects_rollback_before_enqueue() {
    let store = InMemoryStore::new();
    let request = serde_json::from_value(serde_json::json!({
        "job_id": "stopped", "source_url": "source.mp4", "num_chunks": 1
    }))
    .unwrap();
    store.create_job(request).await.unwrap();
    store
        .cancel_job(crate::CancelJobRequest {
            job_id: "stopped".into(),
            idempotency_key: "stop".into(),
            reason: "stop".into(),
        })
        .await
        .unwrap();
    let retry = RollbackRequest {
        job_id: "stopped".into(),
        idempotency_key: "retry".into(),
        stage: PipelineStage::CleanChunk,
        language: "vi".into(),
        known_languages: vec![],
        chunk_index: None,
        segment_index: None,
        reason: "retry".into(),
    };
    assert!(matches!(
        store.rollback_job(retry).await,
        Err(StoreError::Conflict(message)) if message.contains("cancelled")
    ));
    let state = store.inner.lock().unwrap();
    assert_eq!(state.jobs["stopped"].status, JobStatus::Cancelled);
    assert!(state.tasks.is_empty());
    assert!(!state.agent_actions.contains_key("retry"));
}
