use super::{ApiError, AppState};
use axum::{extract::State, Json};
use delivery::approval::ApproveDelivery;
use serde_json::Value;

pub async fn review(State(state): State<AppState>) -> Result<Json<Value>, ApiError> {
    Ok(Json(state.store.delivery_review_action(None).await?))
}
pub async fn approve(
    State(state): State<AppState>,
    Json(req): Json<ApproveDelivery>,
) -> Result<Json<Value>, ApiError> {
    let result = state.store.delivery_review_action(Some(req)).await?;
    state.notify_work();
    Ok(Json(result))
}
