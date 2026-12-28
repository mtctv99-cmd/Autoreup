use super::{ApiError, AppState};
use crate::models::{DrainRequest, NvencBudgetRequest, ReprioritizeRequest, RollbackRequest};
use axum::{
    extract::State,
    http::{header, StatusCode},
    response::IntoResponse,
    Json,
};
use serde_json::json;

pub(super) async fn health(State(state): State<AppState>) -> Result<impl IntoResponse, ApiError> {
    let res = state.store.health().await?;
    Ok((StatusCode::OK, Json(res)))
}

fn metric_label(value: &str) -> String {
    value
        .replace('\\', "\\\\")
        .replace('"', "\\\"")
        .replace('\n', "\\n")
}

pub(super) async fn metrics(State(state): State<AppState>) -> Result<impl IntoResponse, ApiError> {
    let health = state.store.health().await?;
    let progress = state.store.list_jobs_progress().await?;
    let mut by_status: std::collections::BTreeMap<String, usize> =
        std::collections::BTreeMap::new();
    for job in &progress {
        let key = serde_json::to_value(job.status)
            .ok()
            .and_then(|v| v.as_str().map(str::to_string))
            .unwrap_or_else(|| "unknown".into());
        *by_status.entry(key).or_insert(0) += 1;
    }
    let mut body = format!(concat!(
        "# TYPE pgrust_active_jobs gauge\npgrust_active_jobs {}\n",
        "# TYPE pgrust_tasks gauge\npgrust_tasks{{state=\"pending\"}} {}\npgrust_tasks{{state=\"leased\"}} {}\n",
        "# TYPE pgrust_gpu_slots gauge\npgrust_gpu_slots{{state=\"total\"}} {}\npgrust_gpu_slots{{state=\"busy\"}} {}\n"
    ), health.active_jobs, health.pending_tasks, health.leased_tasks, health.gpu_slots_total, health.gpu_slots_busy);
    body.push_str("# TYPE pgrust_jobs_by_status gauge\n");
    for (status, cnt) in by_status {
        body.push_str(&format!(
            "pgrust_jobs_by_status{{status=\"{status}\"}} {cnt}\n"
        ));
    }
    body.push_str(&format!(
        "# TYPE pgrust_draining_all gauge\npgrust_draining_all {}\n",
        usize::from(health.draining_all)
    ));
    body.push_str("# TYPE pgrust_stage_tasks gauge\n");
    for (stage, queue) in &health.stage_queues {
        for (state, count) in [("pending", queue.pending), ("leased", queue.leased)] {
            body.push_str(&format!(
                "pgrust_stage_tasks{{stage=\"{}\",state=\"{state}\"}} {count}\n",
                metric_label(stage)
            ));
        }
    }
    let workers = match state.store.list_workers().await {
        Ok(workers) => workers,
        Err(crate::StoreError::Unavailable(_)) => Vec::new(), // In-memory store has no registry.
        Err(error) => return Err(error.into()),
    };
    let now_ms = super::compat::chrono_fallback_iso() as i64;
    body.push_str("# TYPE pgrust_worker_heartbeat_age_seconds gauge\n");
    for worker in workers {
        let age = (now_ms - worker.last_seen_ms).max(0) / 1000;
        body.push_str(&format!(
            "pgrust_worker_heartbeat_age_seconds{{worker_id=\"{}\",node_id=\"{}\"}} {age}\n",
            metric_label(&worker.worker_id),
            metric_label(&worker.node_id)
        ));
    }
    Ok((
        [(
            header::CONTENT_TYPE,
            "text/plain; version=0.0.4; charset=utf-8",
        )],
        body,
    ))
}

pub(super) async fn active_config(
    State(state): State<AppState>,
) -> Result<impl IntoResponse, ApiError> {
    Ok(Json(state.store.active_config().await?))
}

pub(super) async fn activate_config(
    State(state): State<AppState>,
    Json(req): Json<crate::ActivateConfigRequest>,
) -> Result<impl IntoResponse, ApiError> {
    Ok(Json(state.store.activate_config(req).await?))
}

pub(super) async fn agent_reprioritize(
    State(state): State<AppState>,
    Json(req): Json<ReprioritizeRequest>,
) -> Result<impl IntoResponse, ApiError> {
    let res = state.store.reprioritize(req).await?;
    Ok((StatusCode::OK, Json(res)))
}

pub(super) async fn agent_drain(
    State(state): State<AppState>,
    Json(req): Json<DrainRequest>,
) -> Result<impl IntoResponse, ApiError> {
    let res = state.store.set_drain(req).await?;
    Ok((StatusCode::OK, Json(res)))
}

pub(super) async fn agent_nvenc_budget(
    State(state): State<AppState>,
    Json(req): Json<NvencBudgetRequest>,
) -> Result<impl IntoResponse, ApiError> {
    let res = state.store.update_nvenc_budget(req).await?;
    Ok((StatusCode::OK, Json(res)))
}

pub(super) async fn agent_actions(
    State(state): State<AppState>,
) -> Result<impl IntoResponse, ApiError> {
    let actions = state.store.list_agent_actions(50).await?;
    Ok((StatusCode::OK, Json(actions)))
}

pub(super) async fn worker_reap(
    State(state): State<AppState>,
) -> Result<impl IntoResponse, ApiError> {
    let summary = state.store.doctor_heal(false, 3600, false).await?;
    let reaped = summary["reaped_leases"].as_u64().unwrap_or(0);
    if reaped > 0 || !summary["rescued_jobs"].as_array().is_none_or(Vec::is_empty) {
        state.notify_work();
    }
    Ok((
        StatusCode::OK,
        Json(json!({ "reaped": reaped, "doctor": summary })),
    ))
}

#[derive(serde::Deserialize, Default)]
pub(super) struct DoctorHealBody {
    #[serde(default)]
    gc_delete: bool,
    #[serde(default = "default_gc_grace_secs")]
    gc_grace_secs: u64,
}

fn default_gc_grace_secs() -> u64 {
    3600
}

pub(super) async fn doctor_report(
    State(state): State<AppState>,
) -> Result<impl IntoResponse, ApiError> {
    let report = state.store.doctor_report().await?;
    Ok((StatusCode::OK, Json(report)))
}

pub(super) async fn doctor_heal(
    State(state): State<AppState>,
    body: Option<Json<DoctorHealBody>>,
) -> Result<impl IntoResponse, ApiError> {
    let b = body.map(|Json(v)| v).unwrap_or_default();
    let res = state
        .store
        .doctor_heal(b.gc_delete, b.gc_grace_secs, true)
        .await?;
    let reaped = res["reaped_leases"].as_u64().unwrap_or(0);
    if reaped > 0 || !res["rescued_jobs"].as_array().is_none_or(Vec::is_empty) {
        state.notify_work();
    }
    Ok((StatusCode::OK, Json(res)))
}

pub(super) async fn gc_artifacts(
    State(state): State<AppState>,
    Json(req): Json<crate::ArtifactGcRequest>,
) -> Result<impl IntoResponse, ApiError> {
    let res = state.store.gc_artifacts(req).await?;
    Ok((StatusCode::OK, Json(res)))
}

pub(super) async fn agent_rollback(
    State(state): State<AppState>,
    Json(req): Json<RollbackRequest>,
) -> Result<impl IntoResponse, ApiError> {
    let res = state.store.rollback_job(req).await?;
    state.notify_work();
    Ok((StatusCode::OK, Json(res)))
}
