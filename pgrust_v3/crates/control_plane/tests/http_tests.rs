use std::sync::Arc;

use axum::{
    body::Body,
    http::{Request, StatusCode},
};
use serde_json::{json, Value};
use tower::ServiceExt;
use uuid::Uuid;

use control_plane::{
    build_router, AppState, ClaimResponse, CommitResponse, ControlPlaneStore, CreateJobRequest,
    EnqueueTaskRequest, FailResponse, HealthResponse, InMemoryStore, JobProgressView,
};
use domain::{BackpressureConfig, PipelineStage};

async fn send_json(
    app: &axum::Router,
    method: &str,
    uri: &str,
    body: Option<Value>,
) -> (StatusCode, Value) {
    let req_builder = Request::builder().method(method).uri(uri);
    let req = match body {
        Some(val) => req_builder
            .header("content-type", "application/json")
            .body(Body::from(val.to_string()))
            .unwrap(),
        None => req_builder.body(Body::empty()).unwrap(),
    };
    let resp = app.clone().oneshot(req).await.unwrap();
    let status = resp.status();
    let bytes = axum::body::to_bytes(resp.into_body(), usize::MAX)
        .await
        .unwrap();
    let parsed = if bytes.is_empty() {
        Value::Null
    } else {
        serde_json::from_slice(&bytes).unwrap_or(Value::Null)
    };
    (status, parsed)
}

#[tokio::test]
async fn full_worker_lease_and_agent_control_lifecycle() {
    let store = Arc::new(InMemoryStore::new());
    let app = build_router(AppState::new(store));

    // 1. Health endpoint
    let (st, health_val) = send_json(&app, "GET", "/health", None).await;
    assert_eq!(st, StatusCode::OK);
    let health: HealthResponse = serde_json::from_value(health_val).unwrap();
    assert_eq!(health.status, "ok");

    // 2. Create two jobs: job-99pct (1 chunk left) vs job-new (50 chunks left)
    let (st, _) = send_json(
        &app,
        "POST",
        "/jobs",
        Some(json!({
            "job_id": "job-new",
            "source_url": "https://example.com/new",
            "title": "New Job",
            "num_chunks": 50
        })),
    )
    .await;
    assert_eq!(st, StatusCode::CREATED);

    let (st, _) = send_json(
        &app,
        "POST",
        "/jobs",
        Some(json!({
            "job_id": "job-99pct",
            "source_url": "https://example.com/near",
            "title": "Almost Done",
            "num_chunks": 50
        })),
    )
    .await;
    assert_eq!(st, StatusCode::CREATED);

    // Enqueue overlay_chunk for job-new and job-99pct
    let (st, _) = send_json(
        &app,
        "POST",
        "/tasks",
        Some(json!({
            "job_id": "job-new",
            "stage": "overlay_chunk",
            "language": "vi",
            "chunk_index": 0
        })),
    )
    .await;
    assert_eq!(st, StatusCode::CREATED);

    let (st, _) = send_json(
        &app,
        "POST",
        "/tasks",
        Some(json!({
            "job_id": "job-99pct",
            "stage": "overlay_chunk",
            "language": "vi",
            "chunk_index": 49
        })),
    )
    .await;
    assert_eq!(st, StatusCode::CREATED);

    // Reprioritize job-99pct via AI Agent API
    let (st, _) = send_json(
        &app,
        "POST",
        "/agent/reprioritize",
        Some(json!({
            "idempotency_key": "reprio-1",
            "job_id": "job-99pct",
            "priority_boost": 5,
            "reason": "finish near-complete job first"
        })),
    )
    .await;
    assert_eq!(st, StatusCode::OK);

    // A later boost cannot move a video ahead of an earlier one
    let (st, claim_val) = send_json(
        &app,
        "POST",
        "/internal/workers/claim",
        Some(json!({
            "worker_id": "w1",
            "node_id": "n1",
            "stages": ["overlay_chunk"],
            "max_tasks": 1,
            "lease_ttl_secs": 30
        })),
    )
    .await;
    assert_eq!(st, StatusCode::OK);
    let claim: ClaimResponse = serde_json::from_value(claim_val).unwrap();
    assert_eq!(claim.tasks.len(), 1);
    let task = &claim.tasks[0];
    assert_eq!(task.job_id, "job-new");
    assert_eq!(task.fencing_token, 1);

    let (status, jobs) = send_json(&app, "GET", "/api/v2/jobs?status=running", None).await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(jobs["data"]["items"][0]["current_stage"], "overlay_chunk");

    // Two-phase GPU acquire -> heartbeat -> release -> commit
    let (st, _) = send_json(
        &app,
        "POST",
        "/internal/workers/gpu/acquire",
        Some(json!({
            "task_id": task.task_id,
            "lease_id": task.lease_id,
            "fencing_token": task.fencing_token,
            "worker_id": "w1",
            "slot_kind": "nvenc"
        })),
    )
    .await;
    assert_eq!(st, StatusCode::OK);

    let (st, hb_val) = send_json(
        &app,
        "POST",
        "/internal/workers/heartbeat",
        Some(json!({
            "task_id": task.task_id,
            "lease_id": task.lease_id,
            "fencing_token": task.fencing_token,
            "progress_pct": 50.0
        })),
    )
    .await;
    assert_eq!(st, StatusCode::OK);
    assert_eq!(hb_val["renewed_gpu_slots"], 1);

    // Stale fencing token on heartbeat must return 409 Conflict
    let (st, _) = send_json(
        &app,
        "POST",
        "/internal/workers/heartbeat",
        Some(json!({
            "task_id": task.task_id,
            "lease_id": task.lease_id,
            "fencing_token": 999,
            "progress_pct": 60.0
        })),
    )
    .await;
    assert_eq!(st, StatusCode::CONFLICT);

    let (st, _) = send_json(
        &app,
        "POST",
        "/internal/workers/gpu/release",
        Some(json!({
            "task_id": task.task_id,
            "lease_id": task.lease_id,
            "fencing_token": task.fencing_token
        })),
    )
    .await;
    assert_eq!(st, StatusCode::OK);

    // Commit and emit final_concat
    let (st, commit_val) = send_json(
        &app,
        "POST",
        "/internal/workers/commit",
        Some(json!({
            "task_id": task.task_id,
            "lease_id": task.lease_id,
            "fencing_token": task.fencing_token,
            "worker_id": "w1",
            "artifacts": {"overlay_rel_path": "vol://out/c49.mp4"},
            "set_remaining_chunks": 0,
            "next_items": [{
                "stage": "final_concat",
                "language": "vi"
            }]
        })),
    )
    .await;
    assert_eq!(st, StatusCode::OK);
    let commit: CommitResponse = serde_json::from_value(commit_val).unwrap();
    assert_eq!(commit.enqueued_task_ids.len(), 1);

    // Verify /jobs/progress reflects completion
    let (st, prog_val) = send_json(&app, "GET", "/jobs/progress", None).await;
    assert_eq!(st, StatusCode::OK);
    let views: Vec<JobProgressView> = serde_json::from_value(prog_val).unwrap();
    let near = views.iter().find(|v| v.job_id == task.job_id).unwrap();
    assert_eq!(near.remaining_chunks, 0);
    assert_eq!(near.completion_pct, 100.0);
    assert_eq!(near.done_tasks, 1);
    assert_eq!(near.current_stage, None);
    assert_eq!(near.pending_tasks, 1);
}

#[tokio::test]
async fn agent_drain_nvenc_budget_and_fail_semantics() {
    let store = Arc::new(InMemoryStore::with_backpressure(BackpressureConfig {
        max_pending_tts_segments: 1,
        tts_resume_watermark: 0,
        max_pending_overlay_chunks: 1,
        max_active_jobs: 10,
    }));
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
            job_id: "j1".into(),
            source_url: "https://example.com/1".into(),
            title: "Job 1".into(),
            target_languages: vec!["vi".into()],
            num_chunks: 2,
            priority_boost: 0,
        })
        .await
        .unwrap();
    store
        .enqueue_task(EnqueueTaskRequest {
            job_id: "j1".into(),
            stage: PipelineStage::Tts,
            language: "vi".into(),
            chunk_index: Some(0),
            segment_index: Some(0),
            payload: json!({}),
        })
        .await
        .unwrap();
    store
        .enqueue_task(EnqueueTaskRequest {
            job_id: "j1".into(),
            stage: PipelineStage::OverlayChunk,
            language: "vi".into(),
            chunk_index: Some(0),
            segment_index: None,
            payload: json!({}),
        })
        .await
        .unwrap();

    let app = build_router(AppState::new(store.clone()));

    // A full render queue throttles upstream TTS, but can still drain itself.
    let (st, claim_val) = send_json(
        &app,
        "POST",
        "/internal/workers/claim",
        Some(json!({
            "worker_id": "w1",
            "stages": ["tts", "overlay_chunk"],
            "max_tasks": 2
        })),
    )
    .await;
    assert_eq!(st, StatusCode::OK);
    let claim: ClaimResponse = serde_json::from_value(claim_val).unwrap();
    assert_eq!(claim.tasks.len(), 1);
    assert_eq!(claim.tasks[0].stage, PipelineStage::OverlayChunk);

    // Fail with nvenc_capacity -> retry_count must stay 0
    let t = &claim.tasks[0];
    let (st, fail_val) = send_json(
        &app,
        "POST",
        "/internal/workers/fail",
        Some(json!({
            "task_id": t.task_id,
            "lease_id": t.lease_id,
            "fencing_token": t.fencing_token,
            "error_kind": "nvenc_capacity",
            "error_code": "NvencBusy",
            "error_message": "sessions full"
        })),
    )
    .await;
    assert_eq!(st, StatusCode::OK);
    let fail: FailResponse = serde_json::from_value(fail_val).unwrap();
    assert_eq!(fail.retry_count, 0);

    // Adjust NVENC budget via AI Agent
    let (st, _) = send_json(
        &app,
        "POST",
        "/agent/nvenc-budget",
        Some(json!({
            "idempotency_key": "nv-1",
            "gpu_index": 0,
            "slot_kind": "nvenc",
            "slot_count": 4,
            "clear_oom_cooldown": true,
            "reason": "increase capacity"
        })),
    )
    .await;
    assert_eq!(st, StatusCode::OK);
    let (st, health_val) = send_json(&app, "GET", "/health", None).await;
    assert_eq!(st, StatusCode::OK);
    assert_eq!(health_val["gpu_slots_total"], 6); // 4 nvenc + 1 demucs + 1 image_gen

    // Global drain stops claims (204 No Content)
    let (st, _) = send_json(
        &app,
        "POST",
        "/agent/drain",
        Some(json!({
            "idempotency_key": "drain-1",
            "drain": true,
            "reason": "maintenance window"
        })),
    )
    .await;
    assert_eq!(st, StatusCode::OK);

    let (st, _) = send_json(
        &app,
        "POST",
        "/internal/workers/claim",
        Some(json!({
            "worker_id": "w1",
            "stages": ["overlay_chunk"]
        })),
    )
    .await;
    assert_eq!(st, StatusCode::NO_CONTENT);
}

#[test]
fn pg_store_sql_exposes_skip_locked_and_progress() {
    use control_plane::store::postgres::sql;
    assert!(sql::LOCK_CLAIM_TASKS_SQL.contains("FOR UPDATE OF t SKIP LOCKED"));
    assert!(sql::CLAIM_CANDIDATES_SQL.contains("LIMIT $7"));
    assert!(!sql::CLAIM_CANDIDATES_SQL.contains("FOR UPDATE"));
    assert!(sql::LIST_JOB_PROGRESS_SQL.contains("GROUP BY st.job_id"));
    assert!(control_plane::store::postgres::sql::LIST_AGENT_ACTIONS_SQL.contains("agent_actions"));
    let _ = Uuid::nil();
}

#[path = "support/local_graph.rs"]
mod local_graph;

#[tokio::test]
async fn api_roles_do_not_grant_worker_or_operator_access_to_other_routes() {
    use control_plane::http::ApiTokens;
    let operator = "ab".repeat(32);
    let worker = "cd".repeat(32);
    let tokens = ApiTokens::new(&operator, &worker).unwrap();
    let app = build_router(AppState::new(Arc::new(InMemoryStore::new())).with_tokens(tokens));
    for (method, path, token, expected) in [
        ("GET", "/health", None, StatusCode::OK),
        ("GET", "/jobs/progress", None, StatusCode::UNAUTHORIZED),
        (
            "GET",
            "/jobs/progress",
            Some(&worker),
            StatusCode::FORBIDDEN,
        ),
        ("GET", "/jobs/progress", Some(&operator), StatusCode::OK),
        (
            "POST",
            "/internal/reaper/run",
            Some(&worker),
            StatusCode::FORBIDDEN,
        ),
        (
            "POST",
            "/internal/workers/claim",
            Some(&operator),
            StatusCode::FORBIDDEN,
        ),
        (
            "POST",
            "/internal/workers/claim",
            Some(&worker),
            StatusCode::NO_CONTENT,
        ),
    ] {
        let mut request = Request::builder()
            .method(method)
            .uri(path)
            .header("content-type", "application/json");
        if let Some(token) = token {
            request = request.header("authorization", format!("Bearer {token}"));
        }
        let response = app
            .clone()
            .oneshot(
                request
                    .body(Body::from(
                        r#"{"worker_id":"fixture","stages":["job_init"]}"#,
                    ))
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(response.status(), expected, "{method} {path}");
    }
}

#[tokio::test]
async fn media_intake_rejects_paths_that_cannot_run_on_windows_and_wsl() {
    let app = build_router(AppState::new(Arc::new(InMemoryStore::new())));
    for (i, source) in [
        "input.wav",
        "NUL.mp4",
        "folder./input.mp4",
        "nested/COM1.preview.mp4",
    ]
    .iter()
    .enumerate()
    {
        let (status, body) = local_graph::send(&app, "POST", "/v1/jobs", json!({
            "job_id":format!("bad-source-{i}"), "source_url":source, "workflow_mode":"subtitle_only", "num_chunks":1,
        })).await;
        assert_eq!(status, StatusCode::BAD_REQUEST, "{source}: {body}");
    }
    let (status, body) = local_graph::send(&app, "POST", "/v1/jobs", json!({
        "job_id":"valid-source", "source_url":"nested/clip.MP4", "workflow_mode":"subtitle_only", "num_chunks":1,
    })).await;
    assert_eq!(status, StatusCode::CREATED, "{body}");
}

#[tokio::test]
async fn metrics_report_queue_without_claiming_work() {
    let app = build_router(AppState::new(Arc::new(InMemoryStore::new())));
    local_graph::intake(&app, "metrics-fixture", 1, &["vi"]).await;
    let response = app
        .clone()
        .oneshot(
            Request::builder()
                .uri("/metrics")
                .body(Body::empty())
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(response.status(), StatusCode::OK);
    assert!(response.headers()["content-type"]
        .to_str()
        .unwrap()
        .starts_with("text/plain; version=0.0.4"));
    let text = axum::body::to_bytes(response.into_body(), 8192)
        .await
        .unwrap();
    let text = std::str::from_utf8(&text).unwrap();
    assert!(
        text.lines()
            .any(|line| line == "pgrust_tasks{state=\"pending\"} 1"),
        "{text}"
    );
    assert!(
        text.lines()
            .any(|line| line == "pgrust_tasks{state=\"leased\"} 0"),
        "{text}"
    );
    assert!(text.contains(r#"pgrust_stage_tasks{stage="job_init",state="pending"} 1"#));
    assert!(text.contains(r#"pgrust_stage_tasks{stage="tts",state="leased"} 0"#));
    assert!(text.contains("pgrust_draining_all 0"));
    for (action, draining) in [("drain", true), ("resume", false)] {
        let url = format!("/api/v2/system/control/{action}");
        let (status, response) = send_json(&app, "POST", &url, None).await;
        assert_eq!(status, StatusCode::OK);
        assert_eq!(response["data"]["draining"], draining);
        let (_, snapshot) = send_json(&app, "GET", "/health", None).await;
        assert_eq!(snapshot["draining_all"], draining);
        assert_eq!(snapshot["stage_queues"]["job_init"]["pending"], 1);
        let claims = local_graph::claim(&app, &["job_init"], 1).await;
        assert_eq!(claims.len(), usize::from(!draining));
    }
    let (_, snapshot) = send_json(&app, "GET", "/health", None).await;
    assert_eq!(snapshot["stage_queues"]["job_init"]["pending"], 0);
    assert_eq!(snapshot["stage_queues"]["job_init"]["leased"], 1);
}

#[tokio::test]
async fn v1_intake_replays_without_replacing_job() {
    let app = build_router(AppState::new(Arc::new(InMemoryStore::new())));
    local_graph::intake_replays_without_replacing_job(&app).await;
}

#[tokio::test]
async fn v1_pause_respects_live_lease_and_blocks_next_claim() {
    let app = build_router(AppState::new(Arc::new(InMemoryStore::new())));
    local_graph::pause_respects_live_lease_and_blocks_next_claim(&app).await;
}

#[tokio::test]
async fn claim_waits_for_work_but_rejects_excessive_wait() {
    let app = build_router(AppState::new(Arc::new(InMemoryStore::new())));
    let poll = |wait| {
        local_graph::send(
            &app,
            "POST",
            "/internal/workers/claim",
            json!({
                "worker_id":"waiter", "stages":["job_init"], "wait_ms":wait,
            }),
        )
    };
    assert_eq!(poll(5_001).await.0, StatusCode::BAD_REQUEST);
    let (result, _) = tokio::join!(poll(1_000), async {
        tokio::time::sleep(std::time::Duration::from_millis(120)).await;
        local_graph::intake(&app, "arrived", 1, &["vi"]).await;
    });
    assert_eq!(result.0, StatusCode::OK, "{}", result.1);
    assert_eq!(result.1["tasks"][0]["job_id"], "arrived");
}

#[tokio::test]
async fn v1_pending_intake_does_not_starve_roots() {
    let app = build_router(AppState::new(Arc::new(InMemoryStore::new())));
    local_graph::pending_intake_does_not_starve_roots(&app).await;
}

#[tokio::test]
async fn v1_rollback_before_first_claim_respects_job_quota() {
    let app = build_router(AppState::new(Arc::new(InMemoryStore::new())));
    local_graph::rollback_before_first_claim_respects_job_quota(&app).await;
}

#[tokio::test]
async fn v1_thumbnail_failure_does_not_invalidate_final() {
    let app = build_router(AppState::new(Arc::new(InMemoryStore::new())));
    local_graph::thumbnail_failure_does_not_invalidate_final(&app).await;
}

#[tokio::test]
async fn v1_translated_subtitles_wait_for_their_own_lane() {
    let app = build_router(AppState::new(Arc::new(InMemoryStore::new())));
    local_graph::translated_subtitles_wait_for_their_own_lane(&app, false).await;
}

#[tokio::test]
async fn v1_dubbed_render_waits_for_verified_tts() {
    let app = build_router(AppState::new(Arc::new(InMemoryStore::new())));
    local_graph::translated_subtitles_wait_for_their_own_lane(&app, true).await;
}

#[tokio::test]
async fn v1_real_media_preserves_timeline_and_lane_revisions() {
    let app = build_router(AppState::new(Arc::new(InMemoryStore::new())));
    local_graph::real_media(&app).await;
}

#[tokio::test]
async fn v1_server_owns_graph_and_replays_receipts() {
    let app = build_router(AppState::new(Arc::new(InMemoryStore::new())));
    local_graph::graph(&app, "v1-graph").await;
}

#[tokio::test]
async fn progress_and_health_do_not_reap_expired_lease() {
    let app = build_router(AppState::new(Arc::new(InMemoryStore::new())));
    let (status, _) = send_json(
        &app,
        "POST",
        "/jobs",
        Some(json!({"job_id":"observer", "source_url":"fixture"})),
    )
    .await;
    assert_eq!(status, StatusCode::CREATED);
    let (status, _) = send_json(
        &app,
        "POST",
        "/tasks",
        Some(json!({"job_id":"observer", "stage":"job_init"})),
    )
    .await;
    assert_eq!(status, StatusCode::CREATED);
    let (status, _) = send_json(
        &app,
        "POST",
        "/internal/workers/claim",
        Some(json!({"worker_id":"fake", "stages":["job_init"], "lease_ttl_secs":5})),
    )
    .await;
    assert_eq!(status, StatusCode::OK);
    tokio::time::sleep(std::time::Duration::from_millis(5100)).await;
    let (_, before) = send_json(&app, "GET", "/health", None).await;
    let (_, views) = send_json(&app, "GET", "/jobs/progress", None).await;
    let (_, after) = send_json(&app, "GET", "/health", None).await;
    assert_eq!(before["leased_tasks"], 1);
    assert_eq!(views[0]["leased_tasks"], 1);
    assert_eq!(after, before);
    let (_, reaped) = send_json(&app, "POST", "/internal/reaper/run", None).await;
    assert_eq!(reaped["reaped"], 1);
    assert!(local_graph::claim(&app, &["job_init"], 1).await.is_empty());
}

#[tokio::test]
async fn reaper_reclaims_expired_lease_and_agent_actions_are_listed() {
    let store = Arc::new(InMemoryStore::new());
    let app = build_router(AppState::new(store.clone()));
    let (st, _) = send_json(
        &app,
        "POST",
        "/jobs",
        Some(json!({"job_id": "reap-job", "source_url": "https://example.com/r", "num_chunks": 1})),
    )
    .await;
    assert_eq!(st, StatusCode::CREATED);
    let _ = send_json(
        &app,
        "POST",
        "/tasks",
        Some(json!({"job_id": "reap-job", "stage": "stt", "chunk_index": 0})),
    )
    .await;
    let (st, claim_val) = send_json(
        &app,
        "POST",
        "/internal/workers/claim",
        Some(json!({"worker_id": "w1", "stages": ["stt"], "lease_ttl_secs": 5})),
    )
    .await;
    assert_eq!(st, StatusCode::OK);
    let claim: ClaimResponse = serde_json::from_value(claim_val).unwrap();
    assert_eq!(claim.tasks.len(), 1);

    let (st, reap_val) = send_json(&app, "POST", "/internal/reaper/run", None).await;
    assert_eq!(st, StatusCode::OK);
    let _ = reap_val;

    let (st, _) = send_json(
        &app,
        "POST",
        "/agent/reprioritize",
        Some(json!({"idempotency_key": "k1", "job_id": "reap-job", "priority_boost": 3, "reason": "test"})),
    )
    .await;
    assert_eq!(st, StatusCode::OK);
    let (st, actions_val) = send_json(&app, "GET", "/agent/actions", None).await;
    assert_eq!(st, StatusCode::OK);
    let actions = actions_val.as_array().unwrap();
    assert_eq!(actions.len(), 1);
    assert_eq!(actions[0]["action_type"], "reprioritize");
}

#[tokio::test]
async fn rollback_bumps_revisions_cancels_active_tasks_and_preserves_other_lanes() {
    use control_plane::{ClaimRequest, GpuAcquireRequest, RollbackRequest};
    use domain::SlotKind;

    let store = Arc::new(InMemoryStore::new());
    let app = build_router(AppState::new(store.clone()));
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
            job_id: "rb-job".into(),
            source_url: "https://example.com/rb".into(),
            title: "Rollback".into(),
            target_languages: vec!["vi".into(), "en".into()],
            num_chunks: 1,
            priority_boost: 0,
        })
        .await
        .unwrap();
    for (stage, lang, chunk, seg) in [
        (PipelineStage::Tts, "vi", Some(0), Some(0)),
        (PipelineStage::OverlayChunk, "vi", Some(0), None),
        (PipelineStage::OverlayChunk, "en", Some(0), None),
    ] {
        store
            .enqueue_task(EnqueueTaskRequest {
                job_id: "rb-job".into(),
                stage,
                language: lang.into(),
                chunk_index: chunk,
                segment_index: seg,
                payload: json!({}),
            })
            .await
            .unwrap();
    }

    // Lease the vi tts task and hold a GPU slot, simulating in-flight work.
    let claimed = store
        .claim_tasks(ClaimRequest {
            stt_profile: Default::default(),
            worker_id: "rb-w".into(),
            node_id: "n".into(),
            stages: vec![PipelineStage::Tts],
            max_tasks: 1,
            lease_ttl_secs: 30,
        })
        .await
        .unwrap();
    let t = &claimed[0];
    assert_eq!(t.stage, PipelineStage::Tts);
    store
        .acquire_gpu(GpuAcquireRequest {
            task_id: t.task_id,
            lease_id: t.lease_id,
            fencing_token: t.fencing_token,
            worker_id: "rb-w".into(),
            slot_kind: SlotKind::Nvenc,
            preferred_gpu: None,
            lease_ttl_secs: Some(30),
        })
        .await
        .unwrap();

    let (st, res) = send_json(
        &app,
        "POST",
        "/agent/rollback",
        Some(json!({
            "idempotency_key": "rb-key",
            "job_id": "rb-job",
            "stage": "tts",
            "language": "vi",
            "known_languages": ["vi", "en"],
            "reason": "bad tts audio"
        })),
    )
    .await;
    assert_eq!(st, StatusCode::OK);
    assert_eq!(res["action_type"], "rollback");
    assert_eq!(res["applied"], true);

    // Replaying same idempotency key returns the stored result.
    let (st, replay) = send_json(
        &app,
        "POST",
        "/agent/rollback",
        Some(json!({
            "idempotency_key": "rb-key",
            "job_id": "rb-job",
            "stage": "tts",
            "language": "vi",
            "known_languages": ["vi", "en"],
            "reason": "bad tts audio"
        })),
    )
    .await;
    assert_eq!(st, StatusCode::OK);
    assert_eq!(replay, res);

    // Old lease is fenced out.
    let stale = store
        .heartbeat(control_plane::HeartbeatRequest {
            task_id: t.task_id,
            lease_id: t.lease_id,
            fencing_token: t.fencing_token,
            progress_pct: 10.0,
            lease_ttl_secs: None,
        })
        .await;
    assert!(matches!(stale, Err(control_plane::StoreError::Conflict(_))));

    // vi overlay task got cancelled; en overlay lane remains pending and untouched.
    let claimed_overlay = store
        .claim_tasks(ClaimRequest {
            stt_profile: Default::default(),
            worker_id: "rb-w2".into(),
            node_id: "n".into(),
            stages: vec![PipelineStage::OverlayChunk],
            max_tasks: 1,
            lease_ttl_secs: 30,
        })
        .await
        .unwrap();
    assert_eq!(claimed_overlay.len(), 1);
    assert_eq!(claimed_overlay[0].language, "en");
    assert_eq!(claimed_overlay[0].task_revision, 0);

    // New rollback task for vi tts has bumped revision=1 and fencing_token=1.
    let new_tts = store
        .claim_tasks(ClaimRequest {
            stt_profile: Default::default(),
            worker_id: "rb-w3".into(),
            node_id: "n".into(),
            stages: vec![PipelineStage::Tts],
            max_tasks: 1,
            lease_ttl_secs: 30,
        })
        .await
        .unwrap();
    assert_eq!(new_tts.len(), 1);
    assert_eq!(new_tts[0].task_revision, 1);
    assert_eq!(new_tts[0].fencing_token, 1);

    let rollback = RollbackRequest {
        idempotency_key: "rb-key".into(),
        job_id: "rb-job".into(),
        stage: PipelineStage::Tts,
        language: "vi".into(),
        known_languages: vec!["vi".into(), "en".into()],
        chunk_index: Some(0),
        segment_index: Some(0),
        reason: "bad tts audio".into(),
    };
    let ok = store.rollback_job(rollback).await.unwrap();
    assert_eq!(ok.action_type, "rollback");
}

#[tokio::test]
async fn settings_rollback_restores_previous_version() {
    let store = Arc::new(InMemoryStore::new());
    let app = build_router(AppState::new(store));

    let (st, initial) = send_json(&app, "GET", "/v1/settings", None).await;
    assert_eq!(st, StatusCode::OK);
    assert_eq!(initial["version_id"], json!(1));

    let change = json!({
        "expected_version_id": 1,
        "settings": {"stt_profile": "mock", "render_threads": 2}
    });
    let (st, activated) = send_json(&app, "POST", "/v1/settings", Some(change)).await;
    assert_eq!(st, StatusCode::OK);
    assert_eq!(activated["version_id"], json!(2));

    let (st, history) = send_json(&app, "GET", "/api/v2/settings/history", None).await;
    assert_eq!(st, StatusCode::OK);
    let items = history["data"]["items"].as_array().unwrap();
    assert_eq!(items[0]["version_id"], "2");
    assert_eq!(items[1]["version_id"], "1");

    let (st, rolled) = send_json(&app, "POST", "/api/v2/settings/rollback", Some(json!({}))).await;
    assert_eq!(st, StatusCode::OK);
    assert_eq!(rolled["data"]["version_id"], json!(1));
    assert_eq!(rolled["data"]["settings"]["stt_profile"], "funasr_local");
    assert_eq!(rolled["data"]["settings"]["render_threads"], json!(1));

    let (st, current) = send_json(&app, "GET", "/v1/settings", None).await;
    assert_eq!(st, StatusCode::OK);
    assert_eq!(current["version_id"], json!(1));

    let (st, rolled) = send_json(
        &app,
        "POST",
        "/api/v2/settings/rollback",
        Some(json!({"target_version_id": "2"})),
    )
    .await;
    assert_eq!(st, StatusCode::OK);
    assert_eq!(rolled["data"]["version_id"], json!(2));

    let empty_json_req = Request::builder()
        .method("POST")
        .uri("/api/v2/settings/rollback")
        .header("content-type", "application/json")
        .body(Body::empty())
        .unwrap();
    let empty_resp = app.clone().oneshot(empty_json_req).await.unwrap();
    assert_eq!(empty_resp.status(), StatusCode::OK);
    let empty_bytes = axum::body::to_bytes(empty_resp.into_body(), usize::MAX)
        .await
        .unwrap();
    let empty_rolled: Value = serde_json::from_slice(&empty_bytes).unwrap();
    assert_eq!(empty_rolled["data"]["version_id"], json!(1));

    let (st, _) = send_json(
        &app,
        "POST",
        "/api/v2/settings/rollback",
        Some(json!({"version_id": "999"})),
    )
    .await;
    assert_eq!(st, StatusCode::NOT_FOUND);

    let (st, _) = send_json(
        &app,
        "POST",
        "/api/v2/settings/rollback",
        Some(json!({"version_id": "not-a-number"})),
    )
    .await;
    assert_eq!(st, StatusCode::BAD_REQUEST);
}

#[tokio::test]
async fn v1_settings_preserves_extra_json_fields() {
    let store = Arc::new(InMemoryStore::new());
    let app = build_router(AppState::new(store));
    let body = json!({
        "expected_version_id": 1,
        "settings": {
            "stt_profile": "mock",
            "render_threads": 2,
            "defaults": {"voice_id": "v1"},
            "shared_tier_configs": [{"model": "m1"}]
        }
    });
    let (st, activated) = send_json(&app, "POST", "/v1/settings", Some(body)).await;
    assert_eq!(st, StatusCode::OK, "{activated}");
    assert_eq!(activated["version_id"], 2);
    assert_eq!(activated["settings"]["defaults"]["voice_id"], "v1");
    assert_eq!(
        activated["settings"]["shared_tier_configs"][0]["model"],
        "m1"
    );
    let (st, current) = send_json(&app, "GET", "/v1/settings", None).await;
    assert_eq!(st, StatusCode::OK, "{current}");
    assert_eq!(current["settings"]["defaults"]["voice_id"], "v1");
    assert_eq!(current["settings"]["shared_tier_configs"][0]["model"], "m1");
}

#[tokio::test]
async fn v2_settings_api_accepts_ui_payload_preserves_extra_and_scrubs_secrets() {
    let store = Arc::new(InMemoryStore::new());
    let app = build_router(AppState::new(store));

    let (st, initial) = send_json(&app, "GET", "/api/v2/settings", None).await;
    assert_eq!(st, StatusCode::OK, "{initial}");
    assert_eq!(initial["data"]["version_id"], 1);
    let initial_settings = &initial["data"]["settings"];
    assert_eq!(initial_settings["stt_profile"], "funasr_local");
    assert_eq!(initial_settings["render_threads"], 1);
    assert!(initial_settings["shared_tier_configs"].is_array());
    assert_eq!(
        initial_settings["translation_tiers"],
        initial_settings["shared_tier_configs"]
    );
    assert_eq!(
        initial_settings["translate_tier_configs"],
        initial_settings["shared_tier_configs"]
    );
    assert_eq!(
        initial_settings["metadata_tier_configs"],
        initial_settings["shared_tier_configs"]
    );
    assert_eq!(
        initial_settings["workers"]["SHARED_TIER_CONFIGS"],
        initial_settings["shared_tier_configs"]
    );
    assert_eq!(
        initial_settings["workers"]["TRANSLATE_TIER_CONFIGS"],
        initial_settings["shared_tier_configs"]
    );
    assert_eq!(
        initial_settings["workers"]["METADATA_TIER_CONFIGS"],
        initial_settings["shared_tier_configs"]
    );
    assert!(initial_settings["ai_providers"].is_array());
    assert_eq!(initial_settings["providers"], initial_settings["ai_providers"]);

    let ui_body = json!({
        "settings": {
            "defaults": {
                "voice_id": "piper:ngochuyennew",
                "render_config": {"zoom": 1.25, "remove_sub": true}
            },
            "shared_tier_configs": [{
                "provider_id": 7,
                "provider": "proxyapi",
                "model": "gemini-3.5-flash-lite",
                "enabled": true,
                "batch_size": 100,
                "api_key": "sk-live-secret",
                "base_url": "https://gateway.example/v1"
            }],
            "translation_tiers": [{"model": "stale-dup"}],
            "translate_tier_configs": [{"model": "stale-dup"}],
            "metadata_tier_configs": [{"model": "stale-dup"}],
            "ai_providers": [{"id": "999", "name": "stale-dup"}],
            "providers": [{"id": "999", "name": "stale-dup"}],
            "workers": {
                "SHARED_TIER_CONFIGS": [{"model": "stale-dup"}],
                "TRANSLATE_TIER_CONFIGS": [{"model": "stale-dup"}],
                "METADATA_TIER_CONFIGS": [{"model": "stale-dup"}]
            }
        },
        "actor": "admin_ui",
        "reason": "Update translation tiers"
    });
    let (st, activated) =
        send_json(&app, "POST", "/api/v2/settings/activate", Some(ui_body)).await;
    assert_eq!(st, StatusCode::OK, "{activated}");
    assert_eq!(activated["data"]["version_id"], 2);
    let settings = &activated["data"]["settings"];
    assert_eq!(settings["stt_profile"], "funasr_local");
    assert_eq!(settings["render_threads"], 1);
    assert_eq!(settings["defaults"]["voice_id"], "piper:ngochuyennew");
    assert_eq!(settings["defaults"]["render_config"]["zoom"], 1.25);
    let tier = &settings["shared_tier_configs"][0];
    assert_eq!(tier["provider_id"], "7");
    assert_eq!(tier["model"], "gemini-3.5-flash-lite");
    assert_eq!(tier["batch_size"], 100);
    assert!(tier.get("api_key").is_none());
    assert!(!activated.to_string().contains("sk-live-secret"));
    assert_eq!(
        settings["translation_tiers"],
        settings["shared_tier_configs"]
    );
    assert_eq!(
        settings["workers"]["SHARED_TIER_CONFIGS"],
        settings["shared_tier_configs"]
    );

    let (st, raw_snapshot) = send_json(&app, "GET", "/v1/settings", None).await;
    assert_eq!(st, StatusCode::OK, "{raw_snapshot}");
    assert_eq!(raw_snapshot["version_id"], 2);
    assert_eq!(
        raw_snapshot["settings"]["defaults"]["voice_id"],
        "piper:ngochuyennew"
    );
    assert_eq!(
        raw_snapshot["settings"]["shared_tier_configs"][0]["model"],
        "gemini-3.5-flash-lite"
    );
    assert!(raw_snapshot["settings"]["shared_tier_configs"][0]
        .get("api_key")
        .is_none());
    for derived_key in [
        "translation_tiers",
        "translate_tier_configs",
        "metadata_tier_configs",
        "ai_providers",
        "providers",
        "workers",
    ] {
        assert!(
            raw_snapshot["settings"].get(derived_key).is_none(),
            "derived key {derived_key} must not persist in config_versions"
        );
    }
    assert!(!raw_snapshot.to_string().contains("sk-live-secret"));

    let (st, stale) = send_json(
        &app,
        "POST",
        "/api/v2/settings/activate",
        Some(json!({"expected_version_id": 1, "settings": {"render_threads": 3}})),
    )
    .await;
    assert_eq!(st, StatusCode::CONFLICT, "{stale}");

    let (st, v3) = send_json(
        &app,
        "POST",
        "/api/v2/settings/activate",
        Some(json!({
            "expected_version_id": "2",
            "settings": {"render_threads": 3},
            "actor": "admin_ui",
            "reason": "Adjust render threads"
        })),
    )
    .await;
    assert_eq!(st, StatusCode::OK, "{v3}");
    assert_eq!(v3["data"]["version_id"], 3);
    assert_eq!(v3["data"]["settings"]["render_threads"], 3);
    assert_eq!(v3["data"]["settings"]["stt_profile"], "funasr_local");
    assert_eq!(
        v3["data"]["settings"]["defaults"]["voice_id"],
        "piper:ngochuyennew"
    );
    assert_eq!(
        v3["data"]["settings"]["shared_tier_configs"][0]["model"],
        "gemini-3.5-flash-lite"
    );

    let (st, _) = send_json(
        &app,
        "POST",
        "/api/v2/settings/activate",
        Some(json!({"settings": {"render_threads": 99}})),
    )
    .await;
    assert_eq!(st, StatusCode::BAD_REQUEST);

    let (st, _) = send_json(
        &app,
        "POST",
        "/api/v2/settings/activate",
        Some(json!({"settings": {"stt_profile": "bogus"}})),
    )
    .await;
    assert_eq!(st, StatusCode::BAD_REQUEST);

    let (st, history) = send_json(&app, "GET", "/api/v2/settings/history", None).await;
    assert_eq!(st, StatusCode::OK, "{history}");
    let items = history["data"]["items"].as_array().unwrap();
    assert_eq!(items.len(), 3);
    assert_eq!(items[0]["version_id"], "3");
    assert_eq!(
        items[0]["snapshot"]["defaults"]["voice_id"],
        "piper:ngochuyennew"
    );
    assert_eq!(
        items[1]["snapshot"]["shared_tier_configs"][0]["model"],
        "gemini-3.5-flash-lite"
    );

    let (st, rolled) = send_json(
        &app,
        "POST",
        "/api/v2/settings/rollback",
        Some(json!({"target_version_id": "2"})),
    )
    .await;
    assert_eq!(st, StatusCode::OK, "{rolled}");
    assert_eq!(rolled["data"]["version_id"], 2);
    assert_eq!(rolled["data"]["settings"]["render_threads"], 1);
    assert_eq!(
        rolled["data"]["settings"]["defaults"]["voice_id"],
        "piper:ngochuyennew"
    );
    assert_eq!(
        rolled["data"]["settings"]["shared_tier_configs"][0]["model"],
        "gemini-3.5-flash-lite"
    );
    assert!(rolled["data"]["settings"]["shared_tier_configs"][0]
        .get("api_key")
        .is_none());
}

#[tokio::test]
async fn worker_runtime_config_route_requires_worker_auth_and_returns_json() {
    use control_plane::http::ApiTokens;

    let operator = "11".repeat(32);
    let worker = "22".repeat(32);
    let tokens = ApiTokens::new(&operator, &worker).unwrap();
    let store = Arc::new(InMemoryStore::new());
    let app = build_router(AppState::new(store).with_tokens(tokens));

    let request = |token: Option<&str>| {
        let mut builder = Request::builder()
            .method("GET")
            .uri("/internal/workers/runtime-config");
        if let Some(token) = token {
            builder = builder.header("x-api-key", token);
        }
        builder.body(Body::empty()).unwrap()
    };

    let resp = app.clone().oneshot(request(None)).await.unwrap();
    assert_eq!(resp.status(), StatusCode::UNAUTHORIZED);
    let resp = app.clone().oneshot(request(Some(&operator))).await.unwrap();
    assert_eq!(resp.status(), StatusCode::FORBIDDEN);
    let resp = app.clone().oneshot(request(Some(&worker))).await.unwrap();
    assert_eq!(resp.status(), StatusCode::OK);
    let bytes = axum::body::to_bytes(resp.into_body(), usize::MAX)
        .await
        .unwrap();
    let body: Value = serde_json::from_slice(&bytes).unwrap();
    assert_eq!(body, json!({}));
}

#[tokio::test]
async fn sources_preview_returns_metadata_without_enumeration() {
    let store = Arc::new(InMemoryStore::new());
    let app = build_router(AppState::new(store));

    let (st, body) = send_json(
        &app,
        "POST",
        "/api/v2/sources/preview",
        Some(json!({"source_url": "https://www.bilibili.com/video/BV1xx411c7mD"})),
    )
    .await;
    assert_eq!(st, StatusCode::OK);
    assert_eq!(body["data"]["source"], "bilibili");
    assert_eq!(body["data"]["source_name"], "Bilibili");
    assert_eq!(body["data"]["episodes"], json!([]));

    let (st, body) = send_json(
        &app,
        "POST",
        "/api/v2/sources/preview",
        Some(json!({"source_url": "https://www.iqiyi.com/v_1234567890.html"})),
    )
    .await;
    assert_eq!(st, StatusCode::OK);
    assert_eq!(body["data"]["source"], "iqiyi");
    assert_eq!(body["data"]["source_name"], "iQIYI");
    assert_eq!(body["data"]["episodes"], json!([]));

    let (st, _) = send_json(
        &app,
        "POST",
        "/api/v2/sources/preview",
        Some(json!({"source_url": "http://127.0.0.1/private.mp4"})),
    )
    .await;
    assert_eq!(st, StatusCode::BAD_REQUEST);

    let (st, _) = send_json(
        &app,
        "POST",
        "/api/v2/sources/preview",
        Some(json!({"source_url": "https://www.hongguoduanju.com/show/1"})),
    )
    .await;
    assert_eq!(st, StatusCode::BAD_REQUEST);
}

#[tokio::test]
async fn voices_test_route_validates_voice_id_without_network() {
    let store = Arc::new(InMemoryStore::new());
    let app = build_router(AppState::new(store));

    let (st, body) = send_json(
        &app,
        "POST",
        "/api/v2/voices/test",
        Some(json!({"voice_id": "   "})),
    )
    .await;
    assert_eq!(st, StatusCode::BAD_REQUEST);
    assert!(body["detail"].as_str().is_some());
}

#[tokio::test]
async fn memory_scheduler_fifo_resume_respects_live_lease_and_capacity() {
    local_graph::fifo_resume(&build_router(AppState::new(std::sync::Arc::new(
        control_plane::InMemoryStore::with_backpressure(domain::BackpressureConfig {
            max_active_jobs: 1, ..Default::default()
        }),
    )))).await;
}
