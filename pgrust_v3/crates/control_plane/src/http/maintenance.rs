use super::{ApiError, AppState, StoreError};
use axum::{extract::State, Json};
use serde::Deserialize;
use serde_json::Value;

pub(super) async fn review(State(state): State<AppState>) -> Result<Json<Value>, ApiError> {
    Ok(Json(state.store.maintenance_review().await?))
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Retry {
    task_id: i64,
    revision: String,
    delay_seconds: i64,
}

pub(super) async fn retry(
    State(state): State<AppState>,
    Json(req): Json<Retry>,
) -> Result<Json<Value>, ApiError> {
    if req.task_id <= 0
        || req.revision.is_empty()
        || req.revision.len() > 80
        || !(0..=604800).contains(&req.delay_seconds)
    {
        return Err(StoreError::InvalidInput(
            "expected task, revision and delay of 0 to 604800 seconds".into(),
        )
        .into());
    }
    Ok(Json(
        state
            .store
            .maintenance_retry(req.task_id, &req.revision, req.delay_seconds)
            .await?,
    ))
}
