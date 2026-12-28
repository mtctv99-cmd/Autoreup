use super::{ApiError, AppState, StoreError};
use crate::models::SttProfile;
use axum::{
    extract::{Query, State},
    Json,
};
use serde::Deserialize;
use serde_json::Value;

#[derive(Deserialize)]
pub(super) struct StatusQuery {
    #[serde(default)]
    node_id: String,
    #[serde(default)]
    stt_profile: SttProfile,
}
pub(super) async fn status(
    State(state): State<AppState>,
    Query(q): Query<StatusQuery>,
) -> Result<Json<Value>, ApiError> {
    Ok(Json(
        state
            .store
            .scheduler_status(&q.node_id, q.stt_profile.as_str())
            .await?,
    ))
}
pub(super) async fn scale(State(state): State<AppState>) -> Result<Json<Vec<Value>>, ApiError> {
    Ok(Json(state.store.scheduler_scale().await?))
}
#[derive(Deserialize)]
pub(super) struct Scale {
    node_id: Option<String>,
    stage: String,
    #[serde(alias = "desired_scale")]
    desired: i32,
}
pub(super) async fn set_scale(
    State(state): State<AppState>,
    Json(q): Json<Scale>,
) -> Result<Json<Value>, ApiError> {
    let node = q.node_id.as_deref().unwrap_or("*");
    let stage = q.stage.as_str();
    if !(node == "*"
        || (!node.is_empty()
            && node.len() <= 100
            && node
                .bytes()
                .all(|b| b.is_ascii_alphanumeric() || b"._-".contains(&b))))
        || !(-1..=64).contains(&q.desired)
        || !(matches!(stage, "mixed" | "cpu" | "gpu" | "render" | "upload")
            || (stage != "publish" && domain::PIPELINE_STAGES.iter().any(|s| s.as_str() == stage)))
    {
        return Err(StoreError::InvalidInput(
            "invalid node, stage or desired worker count (-1..64)".into(),
        )
        .into());
    }
    Ok(Json(
        state
            .store
            .set_scheduler_scale(node, stage, q.desired)
            .await?,
    ))
}
