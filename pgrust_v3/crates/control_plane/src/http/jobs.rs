use super::{ApiError, AppState};
use crate::{
    models::{CreateJobRequest, EnqueueTaskRequest},
    store::StoreError,
};
use axum::{
    extract::{Path, Query, State},
    http::StatusCode,
    response::IntoResponse,
    Json,
};
use serde_json::json;

pub(super) async fn create_job(
    State(state): State<AppState>,
    Json(req): Json<CreateJobRequest>,
) -> Result<impl IntoResponse, ApiError> {
    let view = state.store.create_job(req).await?;
    state.notify_work();
    Ok((StatusCode::CREATED, Json(view)))
}

pub(super) async fn intake_local_job(
    State(state): State<AppState>,
    Json(req): Json<CreateJobRequest>,
) -> Result<impl IntoResponse, ApiError> {
    let view = state.store.intake_local_job(req).await?;
    state.notify_work();
    Ok((StatusCode::CREATED, Json(view)))
}

pub(super) async fn job_detail(
    State(state): State<AppState>,
    Path(job): Path<String>,
) -> Result<impl IntoResponse, ApiError> {
    if job.is_empty() || job.len() > 100 || job.contains('\0') {
        return Err(StoreError::InvalidInput("invalid job id".into()).into());
    }
    Ok(Json(state.store.job_detail(&job).await?))
}

#[derive(serde::Deserialize)]
pub(super) struct EventPage {
    before: Option<i64>,
    limit: Option<u32>,
}

pub(super) async fn job_events(
    State(state): State<AppState>,
    Path(job): Path<String>,
    Query(page): Query<EventPage>,
) -> Result<impl IntoResponse, ApiError> {
    let limit = page.limit.unwrap_or(50);
    if !(1..=200).contains(&limit)
        || page.before.is_some_and(|id| id <= 0)
        || job.is_empty()
        || job.len() > 100
        || job.contains('\0')
    {
        return Err(StoreError::InvalidInput("invalid event page".into()).into());
    }
    Ok(Json(
        state
            .store
            .list_job_events(&job, page.before, limit)
            .await?,
    ))
}

pub(super) async fn pause_job(
    State(state): State<AppState>,
    Json(req): Json<crate::PauseRequest>,
) -> Result<impl IntoResponse, ApiError> {
    if req.idempotency_key.trim().is_empty()
        || req.idempotency_key.len() > 128
        || req.job_id.trim().is_empty()
        || req.job_id.len() > 100
        || req.reason.trim().is_empty()
        || req.reason.len() > 512
        || [&req.idempotency_key, &req.job_id, &req.reason]
            .iter()
            .any(|s| s.contains('\0'))
    {
        return Err(StoreError::InvalidInput("invalid pause request".into()).into());
    }
    let res = state.store.set_pause(req).await?;
    state.notify_work();
    Ok(Json(res))
}

pub(super) async fn cancel_job(
    State(state): State<AppState>,
    Json(req): Json<crate::CancelJobRequest>,
) -> Result<impl IntoResponse, ApiError> {
    if req.idempotency_key.trim().is_empty()
        || req.idempotency_key.len() > 128
        || req.job_id.trim().is_empty()
        || req.job_id.len() > 100
        || req.reason.trim().is_empty()
        || req.reason.len() > 512
        || [&req.idempotency_key, &req.job_id, &req.reason]
            .iter()
            .any(|s| s.contains('\0'))
    {
        return Err(StoreError::InvalidInput("invalid cancel request".into()).into());
    }
    Ok(Json(state.store.cancel_job(req).await?))
}

pub(super) async fn enqueue_task(
    State(state): State<AppState>,
    Json(req): Json<EnqueueTaskRequest>,
) -> Result<impl IntoResponse, ApiError> {
    let task_id = state.store.enqueue_task(req).await?;
    state.notify_work();
    Ok((StatusCode::CREATED, Json(json!({ "task_id": task_id }))))
}

pub(super) async fn jobs_progress(
    State(state): State<AppState>,
) -> Result<impl IntoResponse, ApiError> {
    let views = state.store.list_jobs_progress().await?;
    Ok((StatusCode::OK, Json(views)))
}
