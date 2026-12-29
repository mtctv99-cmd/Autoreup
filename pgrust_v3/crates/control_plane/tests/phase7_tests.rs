use std::sync::Arc;
use std::time::Instant;

use axum::{
    body::Body,
    http::{Request, StatusCode},
};
use control_plane::{
    http::{build_router, ApiTokens, AppState},
    store::{memory::InMemoryStore, postgres::PgStore, ControlPlaneStore},
    ClaimRequest, CommitRequest, CreateJobRequest,
};
use domain::PipelineStage;
use serde_json::{json, Value};
use tower::ServiceExt;

async fn call(
    app: &axum::Router,
    method: &str,
    path: &str,
    token: Option<&str>,
    body: Option<Value>,
) -> (StatusCode, String) {
    let mut builder = Request::builder().method(method).uri(path);
    if let Some(t) = token {
        builder = builder.header("x-api-key", t);
    }
    let req = if let Some(b) = body {
        builder
            .header("content-type", "application/json")
            .body(Body::from(b.to_string()))
            .unwrap()
    } else {
        builder.body(Body::empty()).unwrap()
    };
    let resp = app.clone().oneshot(req).await.unwrap();
    let status = resp.status();
    let bytes = axum::body::to_bytes(resp.into_body(), 4 * 1024 * 1024)
        .await
        .unwrap();
    (status, String::from_utf8_lossy(&bytes).to_string())
}

#[tokio::test]
async fn t19_v2_api_compat_and_security_guards() {
    let operator = "11".repeat(32);
    let worker = "22".repeat(32);
    let tokens = ApiTokens::new(&operator, &worker).unwrap();
    let store = Arc::new(InMemoryStore::new());
    let app = build_router(AppState::new(store.clone()).with_tokens(tokens));

    // T19: unauthenticated / wrong-role rejection via X-API-Key
    let (st, _) = call(&app, "GET", "/api/v2/jobs", None, None).await;
    assert_eq!(st, StatusCode::UNAUTHORIZED);
    let (st, _) = call(&app, "GET", "/api/v2/jobs", Some(&worker), None).await;
    assert_eq!(st, StatusCode::FORBIDDEN);
    let (st, _) = call(
        &app,
        "POST",
        "/internal/workers/claim",
        Some(&operator),
        Some(json!({"worker_id": "w1", "stages": ["job_init"]})),
    )
    .await;
    assert_eq!(st, StatusCode::FORBIDDEN);

    // T19: path traversal & SSRF blocked on intake and classify
    let (st, _) = call(
        &app,
        "POST",
        "/api/v2/jobs",
        Some(&operator),
        Some(json!({
            "job_id": "bad_path",
            "source_url": "../../etc/passwd.mp4",
            "num_chunks": 1,
            "target_languages": ["vi"],
            "workflow_mode": "subtitle_only"
        })),
    )
    .await;
    assert_eq!(st, StatusCode::BAD_REQUEST);

    let (st, _) = call(
        &app,
        "POST",
        "/v1/sources/classify",
        Some(&operator),
        Some(json!({ "input": "http://169.254.169.254/latest/meta-data" })),
    )
    .await;
    assert_eq!(st, StatusCode::BAD_REQUEST);

    // Create valid job via /api/v2/jobs and verify envelope + metrics
    let (st, raw) = call(
        &app,
        "POST",
        "/api/v2/jobs",
        Some(&operator),
        Some(json!({
            "job_id": "v2_compat_job",
            "source_url": "clip.mp4",
            "title": "V2 Compat",
            "num_chunks": 1,
            "target_languages": ["vi"],
            "workflow_mode": "subtitle_only"
        })),
    )
    .await;
    assert_eq!(st, StatusCode::CREATED);
    let v: Value = serde_json::from_str(&raw).unwrap();
    assert_eq!(v["data"]["job_id"], "v2_compat_job");

    // Explicit languages must not bypass channel validation on the empty memory store.
    let mut remote = remote_job();
    let (st, raw) = call(
        &app,
        "POST",
        "/api/v2/jobs",
        Some(&operator),
        Some(remote.clone()),
    )
    .await;
    assert_eq!(st, StatusCode::BAD_REQUEST, "{raw}");
    assert!(raw.contains("unknown channel: a554fc34"), "{raw}");
    remote["target_channels"] = json!([]);
    let (st, raw) = call(&app, "POST", "/api/v2/jobs", Some(&operator), Some(remote)).await;
    assert_eq!(st, StatusCode::CREATED, "{raw}");
    let v: Value = serde_json::from_str(&raw).unwrap();
    assert_eq!(v["data"]["job_id"], "v2_ui_remote_job");

    // Reject unknown download_type and iQIYI policy violation
    let (st, _) = call(
        &app,
        "POST",
        "/api/v2/jobs",
        Some(&operator),
        Some(json!({
            "source_url": "https://www.bilibili.com/video/BV1xx411c7mD",
            "download_type": "bogus_type"
        })),
    )
    .await;
    assert_eq!(st, StatusCode::BAD_REQUEST);
    let (st, _) = call(
        &app,
        "POST",
        "/api/v2/jobs",
        Some(&operator),
        Some(json!({
            "source_url": "https://www.iqiyi.com/v_12345.html",
            "download_type": "video"
        })),
    )
    .await;
    assert_eq!(st, StatusCode::BAD_REQUEST);

    let (st, list_raw) = call(
        &app,
        "GET",
        "/api/v2/jobs?status=pending",
        Some(&operator),
        None,
    )
    .await;
    assert_eq!(st, StatusCode::OK);
    let list_json: Value = serde_json::from_str(&list_raw).unwrap();
    assert_eq!(list_json["data"]["total"], 2);

    let (st, sys_raw) = call(&app, "GET", "/api/v2/system/status", Some(&operator), None).await;
    assert_eq!(st, StatusCode::OK);
    assert!(serde_json::from_str::<Value>(&sys_raw).unwrap()["data"]["draining_all"] == false);

    for ep in [
        "/api/upload-queue/stats",
        "/api/upload-queue/entries",
        "/api/profiles/browser",
        "/api/profiles/voices",
        "/api/profiles/languages",
    ] {
        let (st, _) = call(&app, "GET", ep, Some(&operator), None).await;
        assert_eq!(st, StatusCode::OK, "expected 200 for {ep}");
    }

    let (st, del_raw) = call(
        &app,
        "DELETE",
        "/api/v2/jobs/v2_compat_job",
        Some(&operator),
        None,
    )
    .await;
    assert_eq!(st, StatusCode::OK);
    assert_eq!(
        serde_json::from_str::<Value>(&del_raw).unwrap()["data"]["applied"],
        true
    );

    let (st, metrics) = call(&app, "GET", "/metrics", Some(&operator), None).await;
    assert_eq!(st, StatusCode::OK);
    assert!(metrics.contains("pgrust_jobs_by_status"));
}

async fn test_store(test_name: &str) -> Option<Arc<PgStore>> {
    use sqlx::postgres::{PgConnectOptions, PgPoolOptions};
    use std::str::FromStr;

    let url = match std::env::var("PGRUST_TEST_DATABASE_URL") {
        Ok(url) => url,
        Err(std::env::VarError::NotPresent) => {
            eprintln!("SKIP {test_name}: PGRUST_TEST_DATABASE_URL is unset");
            return None;
        }
        Err(_) => panic!("PGRUST_TEST_DATABASE_URL must be valid Unicode"),
    };
    let options = PgConnectOptions::from_str(&url).expect("valid test DSN");
    assert!(
        options.get_host() == "127.0.0.1" && options.get_socket().is_none(),
        "PG tests require a loopback DSN"
    );
    let admin = PgPoolOptions::new()
        .connect_with(options.clone())
        .await
        .expect("connect test postgres");
    let schema = format!("test_{}", uuid::Uuid::new_v4().simple());
    sqlx::query(&format!("CREATE SCHEMA {schema}"))
        .execute(&admin)
        .await
        .expect("create test schema");
    admin.close().await;
    let pool = PgPoolOptions::new()
        .connect_with(options.options([("search_path", schema)]))
        .await
        .expect("connect test schema");
    control_plane::store::postgres::migrations::run_migrations(&pool)
        .await
        .expect("migrate test schema");
    Some(Arc::new(PgStore::from_pool(pool)))
}

fn remote_job() -> Value {
    json!({
        "job_id": "v2_ui_remote_job",
        "source_url": "https://www.bilibili.com/video/BV1xx411c7mD",
        "download_type": "video",
        "languages": ["vi", "VI", "en"],
        "target_channels": ["a554fc34"]
    })
}

#[tokio::test]
async fn t19_pg_remote_job_accepts_registered_channel() {
    let Some(store) = test_store("t19_pg_remote_job_accepts_registered_channel").await else {
        return;
    };
    sqlx::query("INSERT INTO browser_profiles(profile_id, name, platform, config) VALUES ($1, $1, 'youtube', $2)")
        .bind("a554fc34")
        .bind(json!({"language":"vi"}))
        .execute(store.pool()).await.expect("seed UI channel");
    let operator = "11".repeat(32);
    let worker = "22".repeat(32);
    let app =
        build_router(AppState::new(store).with_tokens(ApiTokens::new(&operator, &worker).unwrap()));
    // UI AddJobPage remote video payload omits workflow_mode and sends download_type
    let (st, raw) = call(
        &app,
        "POST",
        "/api/v2/jobs",
        Some(&operator),
        Some(remote_job()),
    )
    .await;
    assert_eq!(st, StatusCode::CREATED, "{raw}");
    let v: Value = serde_json::from_str(&raw).unwrap();
    assert_eq!(v["data"]["job_id"], "v2_ui_remote_job");
}

#[tokio::test]
async fn t14_pg_sse_cursor_reconnect_streams_only_new_events() {
    let Some(store) = test_store("t14_pg_sse_cursor_reconnect_streams_only_new_events").await
    else {
        return;
    };
    let operator = "33".repeat(32);
    let worker = "44".repeat(32);
    let app = build_router(
        AppState::new(store.clone()).with_tokens(ApiTokens::new(&operator, &worker).unwrap()),
    );
    let job_id = format!("sse_{}", std::process::id());
    let (st, raw) = call(
        &app,
        "POST",
        "/api/v2/jobs",
        Some(&operator),
        Some(json!({
            "job_id": job_id,
            "source_url": "clip.mp4",
            "title": "SSE Resume",
            "num_chunks": 1,
            "target_languages": ["vi"],
            "workflow_mode": "subtitle_only"
        })),
    )
    .await;
    assert_eq!(st, StatusCode::CREATED, "SSE job creation failed: {raw}");

    let claimed = store
        .claim_tasks(ClaimRequest {
            worker_id: format!("w-sse-{}", std::process::id()),
            node_id: "n1".into(),
            stages: vec![PipelineStage::JobInit],
            stt_profile: Default::default(),
            max_tasks: 1,
            lease_ttl_secs: 60,
        })
        .await
        .unwrap();
    assert!(!claimed.is_empty());

    let (st, sse_all) = call(
        &app,
        "GET",
        &format!("/api/v2/jobs/{job_id}/events/stream"),
        Some(&operator),
        None,
    )
    .await;
    assert_eq!(st, StatusCode::OK);
    assert!(sse_all.contains("event: stage_event"));

    let events = store.list_job_events(&job_id, None, 10).await.unwrap();
    let max_id = events.iter().map(|e| e.event_id).max().unwrap_or(0);
    let (st, sse_resumed) = call(
        &app,
        "GET",
        &format!("/api/v2/jobs/{job_id}/events/stream?after_event_id={max_id}"),
        Some(&operator),
        None,
    )
    .await;
    assert_eq!(st, StatusCode::OK);
    assert_eq!(sse_resumed.trim(), ": keepalive");

    for ep in [
        format!("/api/v2/jobs/{job_id}"),
        format!("/api/v2/jobs/{job_id}/audit"),
        "/api/v2/workers".into(),
        "/api/v2/system/logs".into(),
        "/api/v2/settings/history".into(),
        "/api/hardware/metrics".into(),
    ] {
        let (st, _) = call(&app, "GET", &ep, Some(&operator), None).await;
        assert_eq!(st, StatusCode::OK, "expected 200 for {ep}");
    }

    for c in claimed {
        let _ = store
            .fail_task(control_plane::FailRequest {
                task_id: c.task_id,
                lease_id: c.lease_id,
                fencing_token: c.fencing_token,
                error_kind: control_plane::WorkerErrorKind::Permanent,
                error_code: "done".into(),
                error_message: "cleanup".into(),
                gpu_index: None,
                oom_cooldown_ms: 1000,
                retry_after_ms: None,
            })
            .await;
    }
}

#[tokio::test]
async fn t18_soak_60_jobs_concurrent_workers_complete_with_zero_stuck_leases() {
    let t0 = Instant::now();
    let store = Arc::new(InMemoryStore::new());
    let total_jobs = 60usize;
    for i in 0..total_jobs {
        store
            .create_job(CreateJobRequest {
                job_id: format!("soak_{i:03}"),
                source_url: format!("soak_{i:03}.mp4"),
                title: format!("Soak {i}"),
                target_languages: vec!["vi".into()],
                num_chunks: 1,
                priority_boost: (i % 5) as i32,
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
            })
            .await
            .unwrap();
        store
            .enqueue_task(control_plane::EnqueueTaskRequest {
                job_id: format!("soak_{i:03}"),
                stage: PipelineStage::JobInit,
                language: String::new(),
                chunk_index: None,
                segment_index: None,
                payload: json!({}),
            })
            .await
            .unwrap();
    }

    let mut handles = Vec::new();
    for w in 0..6 {
        let st = store.clone();
        handles.push(tokio::spawn(async move {
            let wid = format!("soak_w_{w}");
            let mut processed = 0usize;
            loop {
                let batch = st
                    .claim_tasks(ClaimRequest {
                        worker_id: wid.clone(),
                        node_id: "soak-node".into(),
                        stages: vec![PipelineStage::JobInit],
                        stt_profile: Default::default(),
                        max_tasks: 2,
                        lease_ttl_secs: 30,
                    })
                    .await
                    .unwrap();
                if batch.is_empty() {
                    break;
                }
                for t in batch {
                    st.commit_task(CommitRequest {
                        task_id: t.task_id,
                        lease_id: t.lease_id,
                        fencing_token: t.fencing_token,
                        worker_id: wid.clone(),
                        artifacts: json!({"kind": "initialized"}),
                        next_items: vec![],
                        set_remaining_chunks: Some(0),
                        set_job_status: Some(domain::JobStatus::Completed),
                    })
                    .await
                    .unwrap();
                    processed += 1;
                }
            }
            processed
        }));
    }

    let mut total_done = 0usize;
    for h in handles {
        total_done += h.await.unwrap();
    }
    assert_eq!(total_done, total_jobs);

    let health = store.health().await.unwrap();
    assert_eq!(health.pending_tasks, 0);
    assert_eq!(health.leased_tasks, 0);
    eprintln!(
        "t18 soak 60 jobs x 6 workers elapsed={:.3}s",
        t0.elapsed().as_secs_f64()
    );
}
