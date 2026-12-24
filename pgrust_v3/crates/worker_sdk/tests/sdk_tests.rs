use std::sync::Arc;
use std::time::Duration;

use control_plane::{
    build_router, AppState, ControlPlaneStore, CreateJobRequest, EnqueueTaskRequest, InMemoryStore,
};
use serde_json::json;
use tokio::net::TcpListener;

use worker_sdk::{ControlPlaneClient, NextItem, SdkError, TaskContext, WorkerConfig};

async fn spawn_server() -> (String, Arc<InMemoryStore>) {
    let store = Arc::new(InMemoryStore::new());
    let app = build_router(AppState::new(store.clone()));
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let addr = listener.local_addr().unwrap();
    tokio::spawn(async move {
        axum::serve(listener, app).await.unwrap();
    });
    (format!("http://{addr}"), store)
}

#[tokio::test]
async fn rust_worker_full_lifecycle_over_http() {
    let (base_url, store) = spawn_server().await;
    store
        .create_job(CreateJobRequest {
            workflow_mode: None,
            source_id: None,
            voice_id: None,
            target_channels: vec![],
            series_key: None,
            episode_number: None,
            subtitle_policy: None,
            render_profile_id: None,
            series_title_reuse: false,
            intro_trim_seconds: 0.0,
            job_id: "rust-job".into(),
            source_url: "https://example.com/r".into(),
            title: "Rust Worker".into(),
            target_languages: vec!["vi".into()],
            num_chunks: 1,
            priority_boost: 0,
        })
        .await
        .unwrap();
    store
        .enqueue_task(EnqueueTaskRequest {
            job_id: "rust-job".into(),
            stage: domain::PipelineStage::OverlayChunk,
            language: "vi".into(),
            chunk_index: Some(0),
            segment_index: None,
            payload: json!({"chunk": 0}),
        })
        .await
        .unwrap();

    let client = ControlPlaneClient::new(base_url, None).unwrap();
    let cfg = WorkerConfig::new("rust-w1", &["overlay_chunk"]);
    let tasks = client.claim(&cfg).await.unwrap();
    assert_eq!(tasks.len(), 1);
    let task = tasks[0].clone();
    assert_eq!(task.job_id, "rust-job");

    let ctx = TaskContext::new(client, task, &cfg);
    let slot = ctx.acquire_gpu("nvenc", None, Some(30)).await.unwrap();
    assert_eq!(slot.slot_kind, "nvenc");

    let renewed = ctx.heartbeat(50.0).await.unwrap();
    assert_eq!(renewed["renewed_gpu_slots"], 1);

    // Guarded work runs normally and commits with next stage item.
    let result = ctx.run_guarded(async { 21 * 2 }).await.unwrap();
    assert_eq!(result, 42);

    assert_eq!(ctx.release_gpu().await.unwrap(), 1);
    let committed = ctx
        .commit(
            json!({"overlay_rel_path": "vol://out/c0.mp4"}),
            vec![NextItem {
                stage: "final_concat".into(),
                language: Some("vi".into()),
                chunk_index: None,
                segment_index: None,
                payload: None,
            }],
            Some(0),
            None,
        )
        .await
        .unwrap();
    assert_eq!(committed["enqueued_task_ids"].as_array().unwrap().len(), 1);

    // Reusing the same task context must yield 409 -> LeaseConflict.
    let err = ctx.heartbeat(90.0).await.unwrap_err();
    assert!(matches!(err, SdkError::LeaseConflict(_)), "got {err:?}");
}

#[tokio::test]
async fn rust_worker_runtime_config_uses_bearer_auth() {
    async fn handler(headers: axum::http::HeaderMap) -> axum::Json<serde_json::Value> {
        let auth = headers
            .get("authorization")
            .and_then(|v| v.to_str().ok())
            .unwrap_or("");
        axum::Json(json!({
            "auth": auth,
            "config_version_id": 7,
            "translate": {"tiers": [{"model_id": "m"}]},
        }))
    }
    let app = axum::Router::new().route("/internal/workers/runtime-config", axum::routing::get(handler));
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let addr = listener.local_addr().unwrap();
    tokio::spawn(async move {
        axum::serve(listener, app).await.unwrap();
    });
    let client =
        ControlPlaneClient::new(format!("http://{addr}"), Some("test-token".into())).unwrap();
    let cfg = client.runtime_config().await.unwrap();
    assert_eq!(cfg["auth"], "Bearer test-token");
    assert_eq!(cfg["config_version_id"], 7);
    assert_eq!(cfg["translate"]["tiers"][0]["model_id"], "m");
}

#[tokio::test]
async fn rust_worker_deadline_watchdog_and_gpu_busy() {
    let (base_url, store) = spawn_server().await;
    for (job_id, chunk) in [("deadline-job", 0), ("gpu-job-1", 0), ("gpu-job-2", 0)] {
        store
            .create_job(CreateJobRequest {
                workflow_mode: None,
                source_id: None,
                voice_id: None,
                target_channels: vec![],
                series_key: None,
                episode_number: None,
                subtitle_policy: None,
                render_profile_id: None,
                series_title_reuse: false,
                intro_trim_seconds: 0.0,
                job_id: job_id.into(),
                source_url: "https://example.com/d".into(),
                title: job_id.into(),
                target_languages: vec!["vi".into()],
                num_chunks: 1,
                priority_boost: 0,
            })
            .await
            .unwrap();
        store
            .enqueue_task(EnqueueTaskRequest {
                job_id: job_id.into(),
                stage: domain::PipelineStage::Stt,
                language: String::new(),
                chunk_index: Some(chunk),
                segment_index: None,
                payload: json!({}),
            })
            .await
            .unwrap();
    }
    let client = ControlPlaneClient::new(base_url, None).unwrap();
    let cfg = WorkerConfig::new("rust-w2", &["stt"]);

    let mut tasks = client.claim(&cfg).await.unwrap();
    assert_eq!(tasks.len(), 1);
    let mut short_task = tasks.remove(0);
    short_task.lease_expires_at_ms = 1;
    let short_ctx = TaskContext::new(client.clone(), short_task, &cfg);
    let err = short_ctx
        .run_guarded(async {
            tokio::time::sleep(Duration::from_secs(5)).await;
            1
        })
        .await;
    assert!(matches!(err, Err(SdkError::DeadlineExceeded)));

    // Two more tasks to demonstrate GPU busy mapping (in-memory dev topology has 1 demucs slot).
    let t1 = client.claim(&cfg).await.unwrap().remove(0);
    let t2 = client.claim(&cfg).await.unwrap().remove(0);
    let ctx1 = TaskContext::new(client.clone(), t1, &cfg);
    let ctx2 = TaskContext::new(client.clone(), t2, &cfg);
    ctx1.acquire_gpu("demucs", None, Some(30)).await.unwrap();
    let busy = ctx2.acquire_gpu("demucs", None, Some(30)).await;
    assert!(matches!(busy, Err(SdkError::GpuBusy(_))), "got {busy:?}");
    assert_eq!(ctx1.release_gpu().await.unwrap(), 1);
    ctx2.acquire_gpu("demucs", None, Some(30)).await.unwrap();
    ctx2.release_gpu().await.unwrap();
}

#[tokio::test]
async fn rust_worker_heartbeat_extends_deadline_and_subprocess_aborts_on_expiry() {
    let (base_url, store) = spawn_server().await;
    store
        .create_job(CreateJobRequest {
            workflow_mode: None,
            source_id: None,
            voice_id: None,
            target_channels: vec![],
            series_key: None,
            episode_number: None,
            subtitle_policy: None,
            render_profile_id: None,
            series_title_reuse: false,
            intro_trim_seconds: 0.0,
            job_id: "hb-job".into(),
            source_url: "https://example.com/hb".into(),
            title: "Heartbeat Extend".into(),
            target_languages: vec!["vi".into()],
            num_chunks: 1,
            priority_boost: 0,
        })
        .await
        .unwrap();
    store
        .enqueue_task(EnqueueTaskRequest {
            job_id: "hb-job".into(),
            stage: domain::PipelineStage::OverlayChunk,
            language: "vi".into(),
            chunk_index: Some(0),
            segment_index: None,
            payload: json!({}),
        })
        .await
        .unwrap();

    let client = ControlPlaneClient::new(base_url, None).unwrap();
    let cfg = WorkerConfig {
        lease_ttl_secs: 20,
        safety_margin_ms: 500,
        ..WorkerConfig::new("rust-hb", &["overlay_chunk"])
    };
    let mut task = client.claim(&cfg).await.unwrap().remove(0);
    // Simulate a task initially close to expiry, then extended by heartbeat.
    task.lease_expires_at_ms = 1;
    let ctx = TaskContext::new(client.clone(), task, &cfg);
    assert!(ctx.remaining().is_zero());

    ctx.heartbeat(25.0).await.unwrap();
    assert!(
        ctx.remaining() > Duration::from_secs(10),
        "heartbeat must extend monotonic deadline in TaskContext"
    );

    // Cancel job mid-lease -> next heartbeat sees 409 LeaseConflict & sets aborted flag.
    store
        .cancel_job(control_plane::CancelJobRequest {
            idempotency_key: "cancel-hb".into(),
            job_id: "hb-job".into(),
            reason: "operator cancel".into(),
        })
        .await
        .unwrap();
    let hb_err = ctx.heartbeat(50.0).await.unwrap_err();
    assert!(matches!(hb_err, SdkError::LeaseConflict(_)));
    assert!(ctx.is_aborted());

    let temp_dir = std::env::temp_dir();
    let (prog, args): (&str, &[&str]) = if cfg!(windows) {
        ("cmd", &["/C", "ping -n 5 127.0.0.1 >nul"])
    } else {
        ("sleep", &["5"])
    };
    let cmd_err = ctx
        .run_command_guarded(prog, args, &temp_dir, 4096)
        .await
        .unwrap_err();
    assert!(matches!(cmd_err, SdkError::DeadlineExceeded));
}
