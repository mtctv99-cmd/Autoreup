use super::{ApiError, AppState};
use crate::{
    models::{
        ClaimRequest, ClaimResponse, CommitRequest, FailRequest, GpuAcquireRequest,
        GpuReleaseRequest, HeartbeatRequest,
    },
    store::StoreError,
};
use axum::{
    extract::State,
    http::StatusCode,
    response::{IntoResponse, Response},
    Json,
};
use serde_json::json;

pub(super) async fn list_workers(
    State(state): State<AppState>,
) -> Result<impl IntoResponse, ApiError> {
    Ok(Json(state.store.list_workers().await?))
}

pub(super) async fn worker_runtime_config(
    State(state): State<AppState>,
) -> Result<impl IntoResponse, ApiError> {
    Ok(Json(state.store.runtime_config().await?))
}

#[derive(serde::Deserialize)]
pub(super) struct ClaimBody {
    #[serde(flatten)]
    claim: ClaimRequest,
    #[serde(default)]
    wait_ms: u64,
    #[serde(default)]
    identity: Option<crate::models::WorkerIdentity>,
    #[serde(default)]
    admission: Option<crate::models::WorkerAdmission>,
}

pub(super) async fn worker_register(
    State(state): State<AppState>,
    Json(req): Json<ClaimBody>,
) -> Result<StatusCode, ApiError> {
    state.store.register_worker(&req.claim, req.identity.as_ref(), req.admission.as_ref()).await?;
    Ok(StatusCode::NO_CONTENT)
}

pub(super) async fn worker_claim(
    State(state): State<AppState>,
    Json(req): Json<ClaimBody>,
) -> Result<Response, ApiError> {
    use tokio::time::{sleep_until, Duration, Instant};

    if req.wait_ms > 5_000 {
        return Err(StoreError::InvalidInput("wait_ms must be at most 5000".into()).into());
    }
    let deadline = Instant::now() + Duration::from_millis(req.wait_ms);
    loop {
        let notified = state.work_notify.notified();
        let tasks = state.store.claim_with_identity(req.claim.clone(),req.identity.as_ref()).await?;
        if !tasks.is_empty() {
            return Ok((StatusCode::OK, Json(ClaimResponse { tasks })).into_response());
        }
        let now = Instant::now();
        if now >= deadline || req.claim.stages.is_empty() {
            return Ok(StatusCode::NO_CONTENT.into_response());
        }
        let wait_until = deadline.min(now + Duration::from_millis(250));
        tokio::select! {
            _ = notified => {}
            _ = sleep_until(wait_until) => {}
        }
    }
}

pub(super) async fn worker_heartbeat(
    State(state): State<AppState>,
    Json(req): Json<HeartbeatRequest>,
) -> Result<impl IntoResponse, ApiError> {
    let res = state.store.heartbeat(req).await?;
    Ok((StatusCode::OK, Json(res)))
}

pub(super) async fn worker_commit(
    State(state): State<AppState>,
    Json(req): Json<CommitRequest>,
) -> Result<impl IntoResponse, ApiError> {
    let res = state.store.commit_task(req).await?;
    if !res.enqueued_task_ids.is_empty() {
        state.notify_work();
    }
    Ok((StatusCode::OK, Json(res)))
}

pub(super) async fn worker_fail(
    State(state): State<AppState>,
    Json(req): Json<FailRequest>,
) -> Result<impl IntoResponse, ApiError> {
    let res = state.store.fail_task(req).await?;
    Ok((StatusCode::OK, Json(res)))
}

pub(super) async fn worker_gpu_acquire(
    State(state): State<AppState>,
    Json(req): Json<GpuAcquireRequest>,
) -> Result<impl IntoResponse, ApiError> {
    let alloc = state.store.acquire_gpu(req).await?;
    Ok((StatusCode::OK, Json(alloc)))
}

pub(super) async fn worker_gpu_release(
    State(state): State<AppState>,
    Json(req): Json<GpuReleaseRequest>,
) -> Result<impl IntoResponse, ApiError> {
    let released = state.store.release_gpu(req).await?;
    Ok((StatusCode::OK, Json(json!({ "released": released }))))
}
