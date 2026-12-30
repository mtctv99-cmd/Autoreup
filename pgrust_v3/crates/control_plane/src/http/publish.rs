use super::{ApiError, AppState};
use axum::{
    extract::{Path, State},
    Json,
};
use delivery::approval::ApproveDelivery;
use serde_json::Value;

#[derive(serde::Deserialize)]
#[serde(deny_unknown_fields)]
pub struct DraftPolicy {
    delivery_plan_enabled: bool,
}

pub async fn draft_policy(
    State(state): State<AppState>,
    Path(profile): Path<String>,
) -> Result<Json<Value>, ApiError> {
    Ok(Json(state.store.manual_drafts(&profile, None).await?))
}

pub async fn update_draft_policy(
    State(state): State<AppState>,
    Path(profile): Path<String>,
    Json(req): Json<DraftPolicy>,
) -> Result<Json<Value>, ApiError> {
    Ok(Json(
        state
            .store
            .manual_drafts(&profile, Some(req.delivery_plan_enabled))
            .await?,
    ))
}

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
