mod admin;
mod auth;
mod compat;
mod discovery;
mod jobs;
mod maintenance;
mod publish;
mod workers;
mod scheduler;

use crate::store::{ControlPlaneStore, StoreError};
pub use auth::ApiTokens;
use axum::{
    http::StatusCode,
    middleware,
    response::{IntoResponse, Response},
    routing::{delete, get, patch, post},
    Json, Router,
};
use serde_json::json;
use std::sync::Arc;

#[derive(Clone)]
pub struct AppState {
    pub store: Arc<dyn ControlPlaneStore>,
    tokens: Option<ApiTokens>,
    pub work_notify: Arc<tokio::sync::Notify>,
}

impl AppState {
    pub fn new(store: Arc<dyn ControlPlaneStore>) -> Self {
        Self {
            store,
            tokens: None,
            work_notify: Arc::new(tokio::sync::Notify::new()),
        }
    }

    pub fn with_tokens(mut self, tokens: ApiTokens) -> Self {
        self.tokens = Some(tokens);
        self
    }

    pub fn notify_work(&self) {
        self.work_notify.notify_waiters();
    }
}

pub struct ApiError(pub StoreError);

impl From<StoreError> for ApiError {
    fn from(value: StoreError) -> Self {
        Self(value)
    }
}

impl IntoResponse for ApiError {
    fn into_response(self) -> Response {
        let status = match &self.0 {
            StoreError::NotFound(_) => StatusCode::NOT_FOUND,
            StoreError::AlreadyExists(_) | StoreError::Conflict(_) | StoreError::Fencing(_) => {
                StatusCode::CONFLICT
            }
            StoreError::Throttled(_) | StoreError::GpuBusy(_) | StoreError::Nvenc(_) => {
                StatusCode::SERVICE_UNAVAILABLE
            }
            StoreError::InvalidInput(_) | StoreError::Transition(_) => StatusCode::BAD_REQUEST,
            StoreError::Unavailable(_) => StatusCode::NOT_IMPLEMENTED,
        };
        let body = json!({ "error": self.0.to_string() });
        (status, Json(body)).into_response()
    }
}

pub fn build_router(state: AppState) -> Router {
    Router::new()
        .route(
            "/api/v2/deliveries/profiles/{profile_id}/manual-drafts",
            get(publish::draft_policy).patch(publish::update_draft_policy),
        )
        .route("/api/v2/deliveries/review", get(publish::review))
        .route("/api/v2/deliveries/approve", post(publish::approve))
        .route("/jobs", post(jobs::create_job))
        .route("/v1/jobs", post(jobs::intake_local_job))
        .route("/v1/sources/classify", post(discovery::classify))
        .route("/v1/jobs/pause", post(jobs::pause_job))
        .route("/v1/jobs/cancel", post(jobs::cancel_job))
        .route("/v1/jobs/{job_id}", get(jobs::job_detail))
        .route("/v1/jobs/{job_id}/events", get(jobs::job_events))
        .route(
            "/v1/settings",
            get(admin::active_config).post(admin::activate_config),
        )
        .route("/v1/workers", get(workers::list_workers))
        .route(
            "/api/v2/jobs",
            get(compat::v2_list_jobs).post(compat::v2_create_job),
        )
        .route(
            "/api/v2/short-films",
            get(compat::v2_short_films).post(compat::v2_create_short_film),
        )
        .route(
            "/api/v2/short-films/{source_id}",
            delete(compat::v2_delete_short_film),
        )
        .route(
            "/api/v2/playlists",
            get(compat::v2_playlists).post(compat::v2_create_playlist),
        )
        .route(
            "/api/v2/playlists/{source_id}",
            patch(compat::v2_update_playlist).delete(compat::v2_delete_playlist),
        )
        .route(
            "/api/v2/playlists/{source_id}/rescan",
            post(compat::v2_rescan_playlist),
        )
        .route(
            "/api/v2/playlists/{source_id}/videos",
            get(compat::v2_playlist_videos),
        )
        .route(
            "/api/v2/playlists/{source_id}/reorder",
            post(compat::v2_reorder_playlist),
        )
        .route(
            "/api/v2/playlists/{source_id}/videos/{video_id}",
            delete(compat::v2_delete_playlist_video),
        )
        .route("/api/v2/jobs/counts", get(compat::v2_job_counts))
        .route(
            "/api/v2/jobs/{job_id}",
            get(compat::v2_job_detail).delete(compat::v2_delete_job),
        )
        .route("/api/v2/jobs/{job_id}/cancel", post(compat::v2_cancel_job))
        .route("/api/v2/jobs/{job_id}/retry", post(compat::v2_retry_job))
        .route("/api/v2/jobs/{job_id}/audit", get(compat::v2_job_audit))
        .route(
            "/api/v2/jobs/{job_id}/events/stream",
            get(compat::v2_job_events_stream),
        )
        .route("/api/v2/workers", get(compat::v2_workers))
        .route("/api/v2/tools", get(compat::v2_tools))
        .route(
            "/api/v2/workers/{worker_id}",
            get(compat::v2_worker_detail),
        )
        .route(
            "/api/v2/workers/{worker_id}/{action}",
            post(compat::v2_worker_control),
        )
        .route(
            "/api/v2/system/control/{action}",
            post(compat::v2_system_control),
        )
        .route("/api/v2/system/status", get(compat::v2_system_status))
        .route("/api/v2/system/logs", get(compat::v2_system_logs))
        .route("/api/hardware/metrics", get(compat::v2_hardware_metrics))
        .route("/api/v2/settings", get(compat::v2_get_settings))
        .route("/api/v2/settings/history", get(compat::v2_settings_history))
        .route(
            "/api/v2/settings/activate",
            post(compat::v2_activate_settings),
        )
        .route(
            "/api/v2/settings/rollback",
            post(compat::v2_rollback_settings),
        )
        .route(
            "/api/v2/sources/preview",
            post(compat::v2_sources_preview),
        )
        .route(
            "/api/upload-queue/stats",
            get(compat::v2_upload_queue_stats),
        )
        .route(
            "/api/upload-queue/entries",
            get(compat::v2_upload_queue_entries),
        )
        .route(
            "/api/profiles/browser",
            get(compat::v2_profiles_browser).post(compat::v2_browser_profile_create),
        )
        .route(
            "/api/profiles/browser/{profile_id}",
            axum::routing::put(compat::v2_browser_profile_update)
                .patch(compat::v2_browser_profile_update)
                .delete(compat::v2_browser_profile_delete),
        )
        .route(
            "/api/profiles/browser/{profile_id}/contact",
            get(compat::v2_profile_contact),
        )
        .route(
            "/api/profiles/browser/{profile_id}/open",
            post(compat::v2_browser_profile_open),
        )
        .route(
            "/api/profiles/browser/{profile_id}/close",
            post(compat::v2_browser_profile_close),
        )
        .route(
            "/api/profiles/browser/{profile_id}/status",
            get(compat::v2_browser_profile_status),
        )
        .route(
            "/api/profiles/browser/{profile_id}/reserve",
            post(compat::v2_browser_profile_reserve),
        )
        .route(
            "/api/profiles/browser/{profile_id}/release",
            post(compat::v2_browser_profile_release),
        )
        .route(
            "/api/profiles/browser/{profile_id}/facebook-login",
            post(compat::v2_browser_profile_facebook_login),
        )
        .route(
            "/api/profiles/browser/{profile_id}/facebook-readiness",
            post(compat::v2_browser_profile_facebook_readiness),
        )
        .route(
            "/api/profiles/browser/{profile_id}/facebook-pages/scan",
            post(compat::v2_browser_profile_facebook_pages_scan),
        )
        .route(
            "/api/profiles/browser/{profile_id}/facebook-pages/save",
            post(compat::v2_browser_profile_facebook_pages_save),
        )
        .route(
            "/api/providers",
            get(compat::v2_providers_list).post(compat::v2_provider_create),
        )
        .route(
            "/api/providers/",
            get(compat::v2_providers_list).post(compat::v2_provider_create),
        )
        .route(
            "/api/providers/{provider_id}",
            axum::routing::put(compat::v2_provider_update)
                .patch(compat::v2_provider_update)
                .delete(compat::v2_provider_delete),
        )
        .route(
            "/api/providers/{provider_id}/connect",
            post(compat::v2_provider_connect),
        )
        .route("/api/settings/test-tier", post(compat::v2_test_tier))
        .route(
            "/api/youtube-oauth/status/{profile_id}",
            get(compat::v2_youtube_oauth_status),
        )
        .route("/api/profiles/voices", get(compat::v2_profiles_voices))
        .route("/api/v2/voices", post(compat::v2_upsert_voice))
        .route("/api/v2/voices/test", post(compat::v2_test_voice))
        .route("/api/v2/voices/{voice_id}", delete(compat::v2_delete_voice))
        .route(
            "/api/profiles/languages",
            get(compat::v2_profiles_languages),
        )
        .route("/ws/status", get(compat::ws_status))
        .route("/jobs/progress", get(jobs::jobs_progress))
        .route("/api/v2/worker-pool/status", get(scheduler::status))
        .route("/api/scheduler/status", get(scheduler::status))
        .route("/api/scheduler/scale", get(scheduler::scale).put(scheduler::set_scale))
        .route("/metrics", get(admin::metrics))
        .route("/tasks", post(jobs::enqueue_task))
        .route("/agent/reprioritize", post(admin::agent_reprioritize))
        .route("/agent/drain", post(admin::agent_drain))
        .route("/agent/nvenc-budget", post(admin::agent_nvenc_budget))
        .route("/agent/rollback", post(admin::agent_rollback))
        .route("/agent/actions", get(admin::agent_actions))
        .route("/agent/doctor", get(admin::doctor_report))
        .route("/agent/doctor/heal", post(admin::doctor_heal))
        .route("/api/v2/maintenance", get(maintenance::review))
        .route("/api/v2/maintenance/retry", post(maintenance::retry))
        .route("/api/v2/doctor", get(admin::doctor_report))
        .route("/api/v2/doctor/heal", post(admin::doctor_heal))
        .route("/internal/reaper/run", post(admin::worker_reap))
        .route("/internal/gc/artifacts", post(admin::gc_artifacts))
        .route("/internal/workers/register", post(workers::worker_register))
        .route("/internal/workers/claim", post(workers::worker_claim))
        .route(
            "/internal/workers/runtime-config",
            get(workers::worker_runtime_config),
        )
        .route(
            "/internal/workers/heartbeat",
            post(workers::worker_heartbeat),
        )
        .route("/internal/workers/commit", post(workers::worker_commit))
        .route("/internal/workers/complete", post(workers::worker_commit))
        .route("/internal/workers/fail", post(workers::worker_fail))
        .route(
            "/internal/workers/gpu/acquire",
            post(workers::worker_gpu_acquire),
        )
        .route(
            "/internal/workers/gpu/release",
            post(workers::worker_gpu_release),
        )
        .route_layer(middleware::from_fn_with_state(
            state.clone(),
            auth::authorize,
        ))
        .route("/health", get(admin::health))
        .with_state(state)
}
