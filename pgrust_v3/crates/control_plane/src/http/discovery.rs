use axum::{extract::State, http::StatusCode, response::IntoResponse, Json};
use discovery::{classify_source, SourceError};
use serde::Deserialize;

use super::{ApiError, AppState};
use crate::store::StoreError;

#[derive(Deserialize)]
pub(super) struct ClassifySourceRequest {
    pub input: String,
}

pub(super) async fn classify(
    State(_state): State<AppState>,
    Json(req): Json<ClassifySourceRequest>,
) -> Result<impl IntoResponse, ApiError> {
    let desc = classify_source(&req.input).map_err(|e| match e {
        SourceError::Invalid(msg) | SourceError::PolicyDenied(msg) => {
            ApiError(StoreError::InvalidInput(msg))
        }
    })?;
    Ok((StatusCode::OK, Json(desc)))
}
