//! Rust Worker SDK for the PgRust v3 Control Plane.
//!
//! A stateless worker claims a task, executes local work (FFmpeg/HTTP/etc.)
//! under a local deadline watchdog, heartbeats, optionally acquires a GPU slot
//! for the GPU phase, then commits or fails with fencing tokens. Expired
//! leases or stale fencing tokens surface as `LeaseConflict` (HTTP 409).

use std::future::Future;
use std::path::Path;
use std::process::Stdio;
use std::sync::atomic::{AtomicBool, AtomicI64, Ordering};
use std::sync::Arc;
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use reqwest::Client;
use serde::{Deserialize, Serialize};
use serde_json::Value;
use thiserror::Error;
#[cfg(not(unix))]
use tokio::io::AsyncReadExt;
use tokio::process::Command;
use uuid::Uuid;

#[derive(Debug, Error)]
pub enum SdkError {
    #[error("http transport error: {0}")]
    Transport(String),
    #[error("lease conflict (409): {0}")]
    LeaseConflict(String),
    #[error("gpu busy (503): {0}")]
    GpuBusy(String),
    #[error("api error {status}: {message}")]
    Api { status: u16, message: String },
    #[error("local deadline exceeded")]
    DeadlineExceeded,
    #[error("subprocess failed ({code:?}): {stderr}")]
    SubprocessFailed { code: Option<i32>, stderr: String },
    #[error("invalid response: {0}")]
    InvalidResponse(String),
}

fn now_ms() -> i64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default()
        .as_millis() as i64
}

#[derive(Debug, Clone, Deserialize)]
pub struct ClaimedTask {
    pub task_id: u64,
    pub job_id: String,
    pub stage: String,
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

#[derive(Debug, Clone, Serialize)]
pub struct NextItem {
    pub stage: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub language: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub chunk_index: Option<i32>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub segment_index: Option<i32>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub payload: Option<Value>,
}

#[derive(Debug, Clone, Deserialize)]
pub struct GpuSlotAllocation {
    pub gpu_index: u32,
    pub slot_kind: String,
    pub slot_no: u32,
    pub expires_at_ms: i64,
}

#[derive(Debug, Clone)]
pub struct WorkerConfig {
    pub worker_id: String,
    pub node_id: String,
    pub stages: Vec<String>,
    pub stt_profile: String,
    pub max_tasks: usize,
    pub lease_ttl_secs: u64,
    pub safety_margin_ms: i64,
}

impl WorkerConfig {
    pub fn new(worker_id: impl Into<String>, stages: &[&str]) -> Self {
        Self {
            worker_id: worker_id.into(),
            node_id: String::new(),
            stages: stages.iter().map(|s| (*s).to_string()).collect(),
            stt_profile: "funasr_local".to_string(),
            max_tasks: 1,
            lease_ttl_secs: 60,
            safety_margin_ms: 5_000,
        }
    }
}

#[derive(Clone)]
pub struct ControlPlaneClient {
    base_url: String,
    http: Client,
    auth_token: Option<String>,
}

impl ControlPlaneClient {
    pub fn new(base_url: impl Into<String>, auth_token: Option<String>) -> Result<Self, SdkError> {
        let http = Client::builder()
            .timeout(Duration::from_secs(15))
            .build()
            .map_err(|e| SdkError::Transport(e.to_string()))?;
        Ok(Self {
            base_url: base_url.into().trim_end_matches('/').to_string(),
            http,
            auth_token,
        })
    }

    async fn post(&self, path: &str, payload: &impl Serialize) -> Result<Value, SdkError> {
        let url = format!("{}{}", self.base_url, path);
        let mut req = self.http.post(&url).json(payload);
        if let Some(token) = &self.auth_token {
            req = req.bearer_auth(token);
        }
        let resp = req
            .send()
            .await
            .map_err(|e| SdkError::Transport(e.to_string()))?;
        self.decode(resp).await
    }

    async fn get(&self, path: &str) -> Result<Value, SdkError> {
        let url = format!("{}{}", self.base_url, path);
        let mut req = self.http.get(&url);
        if let Some(token) = &self.auth_token {
            req = req.bearer_auth(token);
        }
        let resp = req
            .send()
            .await
            .map_err(|e| SdkError::Transport(e.to_string()))?;
        self.decode(resp).await
    }

    async fn decode(&self, resp: reqwest::Response) -> Result<Value, SdkError> {
        let status = resp.status().as_u16();
        let text = resp
            .text()
            .await
            .map_err(|e| SdkError::Transport(e.to_string()))?;
        let json: Value = if text.is_empty() {
            Value::Null
        } else {
            serde_json::from_str(&text).unwrap_or(Value::Null)
        };
        match status {
            200..=299 => Ok(json),
            409 => Err(SdkError::LeaseConflict(error_message(&json, &text))),
            503 => Err(SdkError::GpuBusy(error_message(&json, &text))),
            other => Err(SdkError::Api {
                status: other,
                message: error_message(&json, &text),
            }),
        }
    }

    pub async fn health(&self) -> Result<Value, SdkError> {
        self.get("/health").await
    }

    pub async fn runtime_config(&self) -> Result<Value, SdkError> {
        self.get("/internal/workers/runtime-config").await
    }

    /// Advertise capabilities without requesting work or extending a lease.
    pub async fn register_idle(
        &self,
        cfg: &WorkerConfig,
        identity: Option<&Value>,
    ) -> Result<(), SdkError> {
        self.register_admission(cfg, identity, &Value::Null).await
    }

    /// Allocate sequence numbers at dispatch, including attempts that time out.
    pub async fn register_sequenced(
        &self,
        cfg: &WorkerConfig,
        identity: Option<&Value>,
        mut report: Value,
        sequence: i64,
        session: uuid::Uuid,
    ) -> Result<(), SdkError> {
        report["report_seq"] = serde_json::json!(sequence);
        if identity.is_none() {
            report["reporter_id"] = serde_json::json!(session);
        }
        self.register_admission(cfg, identity, &report).await
    }

    /// Pass the full configured worker even when claims use a subset.
    pub async fn register_admission(
        &self,
        cfg: &WorkerConfig,
        identity: Option<&Value>,
        admission: &Value,
    ) -> Result<(), SdkError> {
        let payload = serde_json::json!({
            "admission": admission,
            "identity": identity,
            "worker_id": cfg.worker_id,
            "node_id": cfg.node_id,
            "stages": cfg.stages,
        });
        self.post("/internal/workers/register", &payload)
            .await
            .map(|_| ())
    }

    pub async fn claim(&self, cfg: &WorkerConfig) -> Result<Vec<ClaimedTask>, SdkError> {
        self.claim_with_identity(cfg, None).await
    }

    pub async fn claim_with_identity(
        &self,
        cfg: &WorkerConfig,
        identity: Option<&serde_json::Value>,
    ) -> Result<Vec<ClaimedTask>, SdkError> {
        let payload = serde_json::json!({
            "identity":identity,
            "worker_id": cfg.worker_id,
            "node_id": cfg.node_id,
            "stages": cfg.stages,
            "stt_profile": cfg.stt_profile,
            "max_tasks": cfg.max_tasks,
            "lease_ttl_secs": cfg.lease_ttl_secs,
        });
        let value = self.post("/internal/workers/claim", &payload).await?;
        if value.is_null() {
            return Ok(Vec::new());
        }
        let tasks = value.get("tasks").cloned().unwrap_or(Value::Array(vec![]));
        serde_json::from_value(tasks).map_err(|e| SdkError::InvalidResponse(e.to_string()))
    }

    pub async fn heartbeat(
        &self,
        task_id: u64,
        lease_id: Uuid,
        fencing_token: u64,
        progress_pct: f32,
        lease_ttl_secs: Option<u64>,
    ) -> Result<Value, SdkError> {
        let payload = serde_json::json!({
            "task_id": task_id,
            "lease_id": lease_id,
            "fencing_token": fencing_token,
            "progress_pct": progress_pct,
            "lease_ttl_secs": lease_ttl_secs,
        });
        self.post("/internal/workers/heartbeat", &payload).await
    }

    #[allow(clippy::too_many_arguments)]
    pub async fn acquire_gpu(
        &self,
        task_id: u64,
        lease_id: Uuid,
        fencing_token: u64,
        worker_id: &str,
        slot_kind: &str,
        preferred_gpu: Option<u32>,
        lease_ttl_secs: Option<u64>,
    ) -> Result<GpuSlotAllocation, SdkError> {
        let payload = serde_json::json!({
            "task_id": task_id,
            "lease_id": lease_id,
            "fencing_token": fencing_token,
            "worker_id": worker_id,
            "slot_kind": slot_kind,
            "preferred_gpu": preferred_gpu,
            "lease_ttl_secs": lease_ttl_secs,
        });
        let value = self.post("/internal/workers/gpu/acquire", &payload).await?;
        serde_json::from_value(value).map_err(|e| SdkError::InvalidResponse(e.to_string()))
    }

    pub async fn release_gpu(
        &self,
        task_id: u64,
        lease_id: Uuid,
        fencing_token: u64,
    ) -> Result<usize, SdkError> {
        let payload = serde_json::json!({
            "task_id": task_id,
            "lease_id": lease_id,
            "fencing_token": fencing_token,
        });
        let value = self.post("/internal/workers/gpu/release", &payload).await?;
        Ok(value.get("released").and_then(Value::as_u64).unwrap_or(0) as usize)
    }

    pub async fn commit(
        &self,
        task: &ClaimedTask,
        worker_id: &str,
        artifacts: Value,
        next_items: Vec<NextItem>,
        set_remaining_chunks: Option<u32>,
        set_job_status: Option<&str>,
    ) -> Result<Value, SdkError> {
        let payload = serde_json::json!({
            "task_id": task.task_id,
            "lease_id": task.lease_id,
            "fencing_token": task.fencing_token,
            "worker_id": worker_id,
            "artifacts": artifacts,
            "next_items": next_items,
            "set_remaining_chunks": set_remaining_chunks,
            "set_job_status": set_job_status,
        });
        self.post("/internal/workers/commit", &payload).await
    }

    pub async fn fail(
        &self,
        task: &ClaimedTask,
        error_kind: &str,
        error_code: &str,
        error_message: &str,
        gpu_index: Option<u32>,
    ) -> Result<Value, SdkError> {
        self.fail_with_retry_after(task, error_kind, error_code, error_message, gpu_index, None)
            .await
    }

    /// Forward a rate-limit delay in milliseconds within the scheduler bounds.
    #[allow(clippy::too_many_arguments)]
    pub async fn fail_with_retry_after(
        &self,
        task: &ClaimedTask,
        error_kind: &str,
        error_code: &str,
        error_message: &str,
        gpu_index: Option<u32>,
        retry_after_ms: Option<u64>,
    ) -> Result<Value, SdkError> {
        let payload = FailurePayload {
            task_id: task.task_id,
            lease_id: task.lease_id,
            fencing_token: task.fencing_token,
            error_kind,
            error_code,
            error_message,
            gpu_index,
            retry_after_ms: rate_limit_delay(error_kind, retry_after_ms),
        };
        self.post("/internal/workers/fail", &payload).await
    }
}

fn error_message(json: &Value, fallback: &str) -> String {
    json.get("error")
        .and_then(Value::as_str)
        .map(str::to_string)
        .unwrap_or_else(|| fallback.to_string())
}

fn lease_budget(task: &ClaimedTask, expiry: i64) -> i64 {
    expiry
        .saturating_sub(now_ms())
        .clamp(0, task.lease_ttl_secs.min(3600) as i64 * 1000)
}

struct RenewalGuard(Arc<AtomicBool>, tokio::task::JoinHandle<()>);
impl Drop for RenewalGuard {
    fn drop(&mut self) {
        self.1.abort();
        self.0.store(false, Ordering::Release);
    }
}

#[cfg(unix)]
struct ProcessGroup {
    id: Option<i32>,
    out: tokio::process::ChildStdout,
    err: tokio::process::ChildStderr,
}

#[cfg(unix)]
impl Drop for ProcessGroup {
    fn drop(&mut self) {
        use std::os::fd::AsRawFd;
        let Some(id) = self.id else { return };
        // SAFETY: the unreaped child reserves its private PGID until wait().
        if unsafe { libc::killpg(id, libc::SIGKILL) } != 0 {
            let error = std::io::Error::last_os_error();
            if error.raw_os_error() != Some(libc::ESRCH) {
                eprintln!("process group cleanup failed: {error}");
            }
            return;
        }
        // Signal delivery is asynchronous. Wait for inherited writers to close
        // before permit reuse, bounding shutdown even for escaped writers.
        let start = Instant::now();
        for fd in [self.out.as_raw_fd(), self.err.as_raw_fd()] {
            let mut pipe = libc::pollfd {
                fd,
                events: 0,
                revents: 0,
            };
            loop {
                let left = Duration::from_secs(1).saturating_sub(start.elapsed());
                // SAFETY: self owns fd and pipe is one initialized record.
                let n = unsafe { libc::poll(&mut pipe, 1, left.as_millis() as i32) };
                if n > 0 && pipe.revents & libc::POLLHUP != 0 {
                    break;
                }
                if n < 0
                    && std::io::Error::last_os_error().kind() == std::io::ErrorKind::Interrupted
                    && !left.is_zero()
                {
                    continue;
                }
                eprintln!("process group pipe closure unconfirmed");
                return;
            }
        }
    }
}

#[cfg(not(unix))]
struct ProcessTree(Option<u32>);
#[cfg(not(unix))]
impl Drop for ProcessTree {
    fn drop(&mut self) {
        if let Some(pid) = self.0 {
            #[cfg(windows)]
            let _ = std::process::Command::new("taskkill.exe")
                .args(["/PID", &pid.to_string(), "/T", "/F"])
                .output();
        }
    }
}

/// Context for one claimed task; carries a monotonic local deadline updated
/// on heartbeat plus an abort flag set when a heartbeat loses fencing (409).
#[derive(Clone)]
pub struct TaskContext {
    pub client: ControlPlaneClient,
    pub task: ClaimedTask,
    pub worker_id: String,
    pub safety_margin_ms: i64,
    origin: Instant,
    deadline_ms: Arc<AtomicI64>,
    renewing: Arc<AtomicBool>,
    aborted: Arc<AtomicBool>,
    last_gpu: Arc<AtomicI64>,
}

impl TaskContext {
    pub fn new(client: ControlPlaneClient, task: ClaimedTask, cfg: &WorkerConfig) -> Self {
        let origin = Instant::now();
        let initial_deadline = lease_budget(&task, task.lease_expires_at_ms);
        let margin = cfg
            .safety_margin_ms
            .clamp(0, task.lease_ttl_secs.min(3600) as i64 * 250);
        Self {
            client,
            task,
            worker_id: cfg.worker_id.clone(),
            safety_margin_ms: margin,
            origin,
            deadline_ms: Arc::new(AtomicI64::new(initial_deadline)),
            renewing: Arc::new(AtomicBool::new(false)),
            aborted: Arc::new(AtomicBool::new(false)),
            last_gpu: Arc::new(AtomicI64::new(-1)),
        }
    }

    pub fn is_aborted(&self) -> bool {
        self.aborted.load(Ordering::Acquire) || self.remaining().is_zero()
    }

    /// Remaining monotonic time before the local deadline watchdog aborts work.
    pub fn remaining(&self) -> Duration {
        let deadline = self.deadline_ms.load(Ordering::Acquire);
        let budget = deadline - self.safety_margin_ms - self.origin.elapsed().as_millis() as i64;
        if budget <= 0 {
            Duration::ZERO
        } else {
            Duration::from_millis(budget as u64)
        }
    }

    /// Run `fut` bounded by the dynamic local lease deadline; aborts work on expiry or lease loss.
    pub async fn run_guarded<F, T>(&self, fut: F) -> Result<T, SdkError>
    where
        F: Future<Output = T>,
    {
        if self.aborted.load(Ordering::Acquire) {
            return Err(SdkError::LeaseConflict("lease aborted".into()));
        }
        let remaining = self.remaining();
        if remaining.is_zero() {
            return Err(SdkError::DeadlineExceeded);
        }
        tokio::pin!(fut);
        let mut tick = tokio::time::interval(Duration::from_millis(50));
        tick.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Skip);
        loop {
            tokio::select! {
                res = &mut fut => return Ok(res),
                _ = tick.tick() => {
                    if self.aborted.load(Ordering::Acquire) {
                        return Err(SdkError::LeaseConflict("lease lost during execution".into()));
                    }
                    if self.remaining().is_zero() {
                        return Err(SdkError::DeadlineExceeded);
                    }
                }
            }
        }
    }

    /// Runs an external subprocess via argv (no shell) with `kill_on_drop(true)`,
    /// process-group termination on Unix, bounded stderr, and lease/deadline cancellation.
    pub async fn run_command_guarded(
        &self,
        program: &str,
        args: &[&str],
        work_dir: &Path,
        max_stderr_bytes: usize,
    ) -> Result<(Vec<u8>, String), SdkError> {
        if self.is_aborted() {
            return Err(SdkError::DeadlineExceeded);
        }
        #[cfg(unix)]
        return self
            .run_unix_command_guarded(
                program,
                args,
                work_dir,
                usize::MAX,
                max_stderr_bytes.max(1024),
            )
            .await;
        #[cfg(not(unix))]
        self.run_platform_command(program, args, work_dir, max_stderr_bytes)
            .await
    }

    /// Run a private Unix process group under the lease through both pipe EOFs.
    #[cfg(unix)]
    pub async fn run_unix_command_guarded(
        &self,
        program: &str,
        args: &[&str],
        work_dir: &Path,
        stdout_cap: usize,
        stderr_cap: usize,
    ) -> Result<(Vec<u8>, String), SdkError> {
        async fn capture(
            mut pipe: impl tokio::io::AsyncRead + Unpin,
            limit: usize,
        ) -> std::io::Result<Vec<u8>> {
            use tokio::io::AsyncReadExt;
            let mut bytes = Vec::new();
            let mut buf = [0; 8192];
            loop {
                let n = pipe.read(&mut buf).await?;
                if n == 0 {
                    return Ok(bytes);
                }
                bytes.extend_from_slice(&buf[..n.min(limit - bytes.len())]);
            }
        }

        self.run_guarded(async {
            let io = |e: std::io::Error| SdkError::Transport(format!("process {program}: {e}"));
            let mut command = Command::new(program);
            command
                .args(args)
                .current_dir(work_dir)
                .stdin(Stdio::null())
                .stdout(Stdio::piped())
                .stderr(Stdio::piped())
                .kill_on_drop(true)
                .process_group(0);
            #[cfg(target_os = "linux")]
            {
                let parent = std::process::id() as libc::pid_t;
                // Linux ties this to the spawning thread. Forked descendants
                // do not inherit it. Check for reparenting during setup too.
                // SAFETY: only scalar captures and direct syscall wrappers in
                // the post-fork child. No allocation, locks or unwinding.
                unsafe {
                    command.pre_exec(move || {
                        if libc::prctl(libc::PR_SET_PDEATHSIG, libc::SIGKILL, 0, 0, 0) != 0 {
                            return Err(std::io::Error::last_os_error());
                        }
                        if libc::getppid() != parent {
                            return Err(std::io::Error::from_raw_os_error(libc::ESRCH));
                        }
                        Ok(())
                    });
                }
            }
            let mut child = command.spawn().map_err(io)?;
            let id = child
                .id()
                .and_then(|id| i32::try_from(id).ok())
                .filter(|id| *id > 1)
                .ok_or_else(|| SdkError::Transport("invalid process group".into()))?;
            // Declare after child so cancellation signals before Tokio can reap.
            let mut group = ProcessGroup {
                id: Some(id),
                out: child.stdout.take().unwrap(),
                err: child.stderr.take().unwrap(),
            };
            let (stdout, err) = tokio::try_join!(
                capture(&mut group.out, stdout_cap),
                capture(&mut group.err, stderr_cap)
            )
            .map_err(io)?;
            // Keep the leader unreaped until group cleanup, even on success.
            #[cfg(target_os = "linux")]
            loop {
                // SAFETY: waitid writes one siginfo, zero PID means pending.
                let mut info: libc::siginfo_t = unsafe { std::mem::zeroed() };
                let rc = unsafe {
                    libc::waitid(
                        libc::P_PID,
                        id as libc::id_t,
                        &mut info,
                        libc::WEXITED | libc::WNOHANG | libc::WNOWAIT,
                    )
                };
                if rc != 0 {
                    let e = std::io::Error::last_os_error();
                    if e.raw_os_error() == Some(libc::ECHILD) {
                        group.id = None;
                    }
                    if e.kind() == std::io::ErrorKind::Interrupted {
                        continue;
                    }
                    return Err(io(e));
                }
                if unsafe { info.si_pid() } == id {
                    drop(group);
                    break;
                }
                tokio::time::sleep(Duration::from_millis(10)).await;
            }
            let status = child.wait().await;
            #[cfg(not(target_os = "linux"))]
            if status.is_ok()
                || status.as_ref().err().and_then(|e| e.raw_os_error()) == Some(libc::ECHILD)
            {
                group.id = None;
            }
            let status = status.map_err(io)?;
            let stderr = String::from_utf8_lossy(&err).into_owned();
            if !status.success() {
                return Err(SdkError::SubprocessFailed {
                    code: status.code(),
                    stderr,
                });
            }
            Ok((stdout, stderr))
        })
        .await?
    }

    #[cfg(not(unix))]
    async fn run_platform_command(
        &self,
        program: &str,
        args: &[&str],
        work_dir: &Path,
        max_stderr_bytes: usize,
    ) -> Result<(Vec<u8>, String), SdkError> {
        let mut cmd = Command::new(program);
        cmd.args(args)
            .current_dir(work_dir)
            .stdin(Stdio::null())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .kill_on_drop(true);
        let mut child = cmd
            .spawn()
            .map_err(|e| SdkError::Transport(format!("spawn {program}: {e}")))?;

        let mut tree = ProcessTree(child.id());
        let mut stdout_pipe = child.stdout.take();
        let mut stderr_pipe = child.stderr.take();
        let stdout_task = tokio::spawn(async move {
            let mut buf = Vec::new();
            if let Some(ref mut out) = stdout_pipe {
                let _ = out.read_to_end(&mut buf).await;
            }
            buf
        });
        let cap = max_stderr_bytes.max(1024);
        let stderr_task = tokio::spawn(async move {
            let mut buf = Vec::new();
            if let Some(ref mut err) = stderr_pipe {
                let mut limited = err.take(cap as u64);
                let _ = limited.read_to_end(&mut buf).await;
            }
            String::from_utf8_lossy(&buf).into_owned()
        });

        let mut tick = tokio::time::interval(Duration::from_millis(50));
        tick.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Skip);
        let status = loop {
            tokio::select! {
                res = child.wait() => {
                    tree.0 = None;
                    break res.map_err(|e| SdkError::Transport(format!("wait {program}: {e}")))?;
                }
                _ = tick.tick() => {
                    if self.is_aborted() {
                        drop(tree);
                        let _ = child.kill().await;
                        let _ = child.wait().await;
                        return Err(if self.aborted.load(Ordering::Acquire) {
                            SdkError::LeaseConflict("lease aborted; process tree terminated".into())
                        } else {
                            SdkError::DeadlineExceeded
                        });
                    }
                }
            }
        };

        let stdout = stdout_task.await.unwrap_or_default();
        let stderr = stderr_task.await.unwrap_or_default();
        if !status.success() {
            return Err(SdkError::SubprocessFailed {
                code: status.code(),
                stderr,
            });
        }
        Ok((stdout, stderr))
    }

    pub async fn heartbeat(&self, progress_pct: f32) -> Result<Value, SdkError> {
        if self.aborted.load(Ordering::Acquire) {
            return Err(SdkError::LeaseConflict("lease aborted".into()));
        }
        let sent_ms = self.origin.elapsed().as_millis() as i64;
        let res = self
            .client
            .heartbeat(
                self.task.task_id,
                self.task.lease_id,
                self.task.fencing_token,
                progress_pct,
                Some(self.task.lease_ttl_secs),
            )
            .await;
        match &res {
            Ok(val) => {
                if let Some(new_exp) = val.get("lease_expires_at_ms").and_then(Value::as_i64) {
                    let deadline = (self.origin.elapsed().as_millis() as i64
                        + lease_budget(&self.task, new_exp))
                    .min(sent_ms + self.task.lease_ttl_secs.min(3600) as i64 * 1000);
                    self.deadline_ms.store(deadline, Ordering::Release);
                } else {
                    return Err(SdkError::InvalidResponse(
                        "heartbeat missing lease expiry".into(),
                    ));
                }
            }
            Err(SdkError::LeaseConflict(_)) => {
                self.aborted.store(true, Ordering::Release);
            }
            Err(_) => {}
        }
        res
    }

    /// Runs `fut` with periodic background heartbeats until completion or lease loss.
    pub async fn run_with_heartbeat<F, T>(&self, interval: Duration, fut: F) -> Result<T, SdkError>
    where
        F: Future<Output = T>,
    {
        // Nested phase guards share one renewal loop for the whole task.
        if self.renewing.swap(true, Ordering::AcqRel) {
            return self.run_guarded(fut).await;
        }
        let ctx = self.clone();
        let period = interval
            .max(Duration::from_millis(10))
            .min((ctx.remaining() / 3).max(Duration::from_millis(10)));
        let _guard = RenewalGuard(
            self.renewing.clone(),
            tokio::spawn(async move {
                let mut delay = period;
                loop {
                    tokio::time::sleep(delay).await;
                    let remaining = ctx.remaining();
                    if ctx.is_aborted() {
                        break;
                    }
                    match tokio::time::timeout(remaining, ctx.heartbeat(0.0)).await {
                        Ok(Ok(_)) => delay = period,
                        Ok(Err(SdkError::LeaseConflict(_))) => break,
                        Ok(Err(err)) => {
                            eprintln!("heartbeat task={} failed: {err}", ctx.task.task_id);
                            delay = period.min(Duration::from_secs(1));
                        }
                        Err(_) => break,
                    }
                }
            }),
        );
        self.run_guarded(fut).await
    }

    pub async fn acquire_gpu(
        &self,
        slot_kind: &str,
        preferred_gpu: Option<u32>,
        lease_ttl_secs: Option<u64>,
    ) -> Result<GpuSlotAllocation, SdkError> {
        if self.is_aborted() {
            return Err(SdkError::DeadlineExceeded);
        }
        let slot = self
            .client
            .acquire_gpu(
                self.task.task_id,
                self.task.lease_id,
                self.task.fencing_token,
                &self.worker_id,
                slot_kind,
                preferred_gpu,
                lease_ttl_secs,
            )
            .await?;
        self.last_gpu
            .store(slot.gpu_index as i64, Ordering::Release);
        Ok(slot)
    }

    pub async fn release_gpu(&self) -> Result<usize, SdkError> {
        self.client
            .release_gpu(
                self.task.task_id,
                self.task.lease_id,
                self.task.fencing_token,
            )
            .await
    }

    pub async fn commit(
        &self,
        artifacts: Value,
        next_items: Vec<NextItem>,
        set_remaining_chunks: Option<u32>,
        set_job_status: Option<&str>,
    ) -> Result<Value, SdkError> {
        if self.is_aborted() {
            return Err(SdkError::DeadlineExceeded);
        }
        self.client
            .commit(
                &self.task,
                &self.worker_id,
                artifacts,
                next_items,
                set_remaining_chunks,
                set_job_status,
            )
            .await
    }

    pub async fn fail(
        &self,
        error_kind: &str,
        error_code: &str,
        error_message: &str,
        gpu_index: Option<u32>,
    ) -> Result<Value, SdkError> {
        self.fail_with_retry_after(error_kind, error_code, error_message, gpu_index, None)
            .await
    }

    /// Forward a rate-limit delay in milliseconds within the scheduler bounds.
    pub async fn fail_with_retry_after(
        &self,
        error_kind: &str,
        error_code: &str,
        error_message: &str,
        gpu_index: Option<u32>,
        retry_after_ms: Option<u64>,
    ) -> Result<Value, SdkError> {
        if self.is_aborted() {
            return Err(SdkError::DeadlineExceeded);
        }
        let gpu_index = gpu_index.or_else(|| {
            if error_code == "gpu_oom" {
                u32::try_from(self.last_gpu.load(Ordering::Acquire)).ok()
            } else {
                None
            }
        });
        self.client
            .fail_with_retry_after(
                &self.task,
                error_kind,
                error_code,
                error_message,
                gpu_index,
                retry_after_ms,
            )
            .await
    }
}

#[derive(Serialize)]
struct FailurePayload<'a> {
    task_id: u64,
    lease_id: Uuid,
    fencing_token: u64,
    error_kind: &'a str,
    error_code: &'a str,
    error_message: &'a str,
    gpu_index: Option<u32>,
    #[serde(skip_serializing_if = "Option::is_none")]
    retry_after_ms: Option<u64>,
}
fn rate_limit_delay(kind: &str, delay: Option<u64>) -> Option<u64> {
    delay
        .filter(|_| kind == "rate_limit")
        .map(|ms| ms.clamp(1_000, 300_000))
}
#[test]
fn failure_json_only_includes_bounded_rate_limit_delays() {
    for (kind, delay, expected) in [
        ("rate_limit", None, None),
        ("transient", Some(8000), None),
        ("rate_limit", Some(8000), Some(8000)),
        ("rate_limit", Some(0), Some(1000)),
        ("rate_limit", Some(u64::MAX), Some(300_000)),
    ] {
        let body = serde_json::to_value(FailurePayload {
            task_id: 1,
            lease_id: Uuid::nil(),
            fencing_token: 2,
            error_kind: kind,
            error_code: "test",
            error_message: "",
            gpu_index: None,
            retry_after_ms: rate_limit_delay(kind, delay),
        })
        .unwrap();
        assert_eq!(
            body.get("retry_after_ms").cloned(),
            expected.map(Value::from)
        );
    }
}

pub mod pool_planner;
pub mod supervisor;

pub mod native_policy;
pub mod preflight;
