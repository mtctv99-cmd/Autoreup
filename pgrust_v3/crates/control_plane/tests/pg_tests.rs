//! Integration tests for disposable local PostgreSQL only.
//! Missing disposable database configuration fails this test gate.

use std::sync::Arc;
use std::time::Duration;

use axum::{
    body::Body,
    http::{Request, StatusCode},
};
use serde_json::{json, Value};
use tower::ServiceExt;
use uuid::Uuid;

use control_plane::{
    build_router, AppState, ClaimResponse, CommitResponse, ControlPlaneStore, CreateJobRequest,
    EnqueueTaskRequest, FailResponse, HealthResponse, JobProgressView, PgStore, StoreError,
};
use domain::PipelineStage;

async fn test_store() -> Arc<PgStore> {
    use sqlx::postgres::{PgConnectOptions, PgPoolOptions};
    use std::str::FromStr;

    let url = std::env::var("PGRUST_TEST_DATABASE_URL")
        .expect("set PGRUST_TEST_DATABASE_URL for disposable local PostgreSQL");
    let options = PgConnectOptions::from_str(&url).expect("valid test DSN");
    assert_eq!(
        options.get_host(),
        "127.0.0.1",
        "PG tests require a loopback DSN"
    );
    let admin = PgPoolOptions::new()
        .connect_with(options.clone())
        .await
        .expect("connect test postgres");
    let schema = format!("test_{}", Uuid::new_v4().simple());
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
    Arc::new(PgStore::from_pool(pool))
}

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

fn unique(prefix: &str) -> String {
    format!("{prefix}-{}", Uuid::new_v4().simple())
}

#[path = "support/deferral_metrics.rs"]
mod deferral_metrics;
#[path = "support/registration.rs"]
mod registration;
#[path = "support/worker_assignments.rs"]
mod worker_assignments;
#[path = "support/local_graph.rs"]
mod local_graph;
#[path = "support/maintenance.rs"]
mod maintenance;
#[path = "support/reuse_qa.rs"]
mod reuse_qa;
#[path = "support/series_reuse_qa.rs"]
mod series_reuse_qa;

#[tokio::test]
async fn pg_v2_shared_cleanup_and_translation_join_distinct_channel_outputs() {
    use local_graph::{claim, complete, completion, finish_watermark, send, source_probe};
    let store = test_store().await;
    for (id, voice, zoom, erase) in [
        ("a", "voiceA", 1.0, true),
        ("b", "voiceA", 1.2, true),
        ("c", "voiceB", 1.3, false),
    ] {
        sqlx::query("INSERT INTO browser_profiles(profile_id,name,platform,config) VALUES($1,$1,'youtube',$2)").bind(id).bind(json!({"voice_id":voice,"language":"vi","zoom":zoom,"remove_sub":erase,"separate_vocals":id!="a"})).execute(store.pool()).await.unwrap();
    }
    let app = build_router(AppState::new(store.clone()));
    let app = &app;
    let input = json!({"job_id":"variants","source_url":"source.mp4","num_chunks":1,"target_channels":["b","a","c"],"workflow_mode":"tts_dubbed"});
    let mut invalid = input.clone();
    invalid["target_channels"] = json!(["missing"]);
    invalid["target_languages"] = json!(["vi"]);
    let (s, v) = send(app, "POST", "/api/v2/jobs", invalid).await;
    assert!(
        s.is_client_error() && v.to_string().contains("missing"),
        "{s} {v}"
    );
    for _ in 0..2 {
        let (s, v) = send(app, "POST", "/api/v2/jobs", input.clone()).await;
        assert_eq!(s, StatusCode::CREATED, "{v}");
        assert_eq!(v["data"]["outputs"].as_array().unwrap().len(), 3);
    }
    let commit = |t: &control_plane::ClaimedTask, artifacts: Value| json!({"task_id":t.task_id,"lease_id":t.lease_id,"fencing_token":t.fencing_token,"artifacts":artifacts});
    let probe = claim(app, &["job_init"], 1).await.pop().unwrap();
    assert_eq!(
        complete(app, commit(&probe, source_probe(&probe, 1000)))
            .await
            .0,
        StatusCode::OK
    );
    let stems = claim(app, &["separate_audio"], 4).await;
    assert_eq!(stems.len(), 1);
    let stem = &stems[0];
    assert_eq!(
        stem.payload["source_artifact_path"],
        probe.payload["output_path"]
    );
    sqlx::query("UPDATE browser_profiles SET config = '{}'::jsonb, platform='tiktok'")
        .execute(store.pool())
        .await
        .unwrap();
    finish_watermark(app, json!([])).await;
    let audio = claim(app, &["audio_chunk"], 1).await.pop().unwrap();
    assert_eq!(
        complete(
            app,
            commit(
                &audio,
                json!({"kind":"audio_chunk","path":audio.payload["output_path"],"size_bytes":32044})
            )
        )
        .await
        .0,
        StatusCode::OK
    );
    let stt = claim(app, &["stt"], 1).await.pop().unwrap();
    let speech =
        json!({"kind":"transcribed","segments":[{"start_ms":150,"end_ms":850,"text":"text"}]});
    assert_eq!(complete(app, commit(&stt, speech)).await.0, StatusCode::OK);
    let cleans = claim(app, &["clean_chunk"], 4).await;
    assert_eq!(cleans.len(), 2);
    let shared = cleans.iter().find(|t| t.language.is_empty()).unwrap();
    let other = cleans.iter().find(|t| t.language == "vi--c3").unwrap();
    assert_eq!(other.payload["render_config"]["remove_sub"], false);
    let translations = claim(app, &["translate"], 4).await;
    assert_eq!(translations.len(), 1);
    let mut clean = completion(shared, "cleaned_chunk");
    clean["artifacts"]["cleanup"] = json!({"engine":"lama","gpu":true,"infer_ms":50});
    assert_eq!(complete(app, clean).await.0, StatusCode::OK);
    assert!(claim(app, &["overlay_chunk"], 4).await.is_empty());
    let translated =
        json!({"kind":"translated","segments":[{"start_ms":150,"end_ms":850,"text":"hello"}]});
    assert_eq!(
        complete(app, commit(&translations[0], translated.clone()))
            .await
            .0,
        StatusCode::OK
    );
    let voices = claim(app, &["tts"], 4).await;
    assert_eq!(voices.len(), 2);
    let renders = claim(app, &["overlay_chunk"], 4).await;
    assert_eq!(renders.len(), 2);
    for t in &renders {
        assert_eq!(t.payload["channel_config"]["platform"], "youtube");
        assert_eq!(
            t.payload["render_config"]["zoom"],
            if t.language == "vi" { 1.0 } else { 1.2 }
        );
        assert_eq!(
            t.payload["clean_artifact_path"],
            shared.payload["output_path"]
        );
        assert_eq!(t.payload["transcript"], translated);
        let mut rendered = completion(t, "rendered_chunk");
        rendered["artifacts"]["duration_ms"] = json!(1000);
        rendered["artifacts"]["size_bytes"] = json!(17526);
        rendered["artifacts"]["cleanup"] = json!({"engine":"skip"});
        assert_eq!(complete(app, rendered).await.0, StatusCode::OK);
    }
    assert!(claim(app, &["final_concat"], 4).await.is_empty());
    for t in &voices {
        assert_eq!(
            t.payload["voice_id"],
            if t.language == "vi" {
                "voiceA"
            } else {
                "voiceB"
            }
        );
        assert_eq!(complete(app,commit(t,json!({"kind":"dubbed_audio","path":t.payload["output_path"],"size_bytes":32044}))).await.0,StatusCode::OK);
    }
    assert_eq!(
        complete(app, completion(other, "cleaned_chunk")).await.0,
        StatusCode::OK
    );
    let third = claim(app, &["overlay_chunk"], 4).await.pop().unwrap();
    assert_eq!(
        third.payload["clean_artifact_path"],
        other.payload["output_path"]
    );
    assert_eq!(
        complete(app, completion(&third, "rendered_chunk")).await.0,
        StatusCode::OK
    );
    let mut finals = claim(app, &["final_concat"], 4).await;
    assert_eq!(finals.len(), 1);
    assert_eq!(finals[0].language, "vi");
    assert!(finals[0]
        .payload
        .get("accompaniment_artifact_path")
        .is_none());
    let separated = |t: &control_plane::ClaimedTask| {
        commit(
            t,
            json!({"kind":"separated_audio","size_bytes":42,"path":t.payload["output_path"],"duration_ms":1000,"separation":{}}),
        )
    };
    let (s, v) = complete(app, separated(stem)).await;
    assert_eq!(s, StatusCode::OK, "{v}");
    finals.extend(claim(app, &["final_concat"], 4).await);
    assert_eq!(finals.len(), 3);
    for t in &finals {
        assert_eq!(t.payload["target_language"], "vi");
        assert_eq!(t.payload["separate_vocals"], t.language != "vi");
        if t.language != "vi" {
            assert_eq!(
                t.payload["accompaniment_artifact_path"],
                stem.payload["output_path"]
            );
        }
        let owner = if t.language == "vi--c3" {
            "vi--c3"
        } else {
            "vi"
        };
        assert_eq!(
            t.payload["dubbed_audio"][0]["path"],
            voices.iter().find(|v| v.language == owner).unwrap().payload["output_path"]
        );
        assert_eq!(
            complete(app, completion(t, "finalized")).await.0,
            StatusCode::OK
        );
    }
    let (s, detail) = send(app, "GET", "/api/v2/jobs/variants", Value::Null).await;
    assert_eq!(s, StatusCode::OK, "{detail}");
    assert_eq!(
        detail["data"]["cost_estimate"]["cleanup_gpu_infer_ms"],
        50.0
    );
    assert!(detail["data"]["stage_attempts"]
        .as_array()
        .unwrap()
        .iter()
        .any(|p| p["stage"] == "translate" && p["attempts"] == 1 && p["retries"] == 0));
    let reports = detail["data"]["cleanup_reports"].as_array().unwrap();
    assert_eq!(reports.len(), 3);
    assert_eq!(
        reports
            .iter()
            .filter(|r| r["stage"] == "clean_chunk")
            .count(),
        1
    );
    assert!(detail["data"]["stage_progress"]
        .as_array()
        .unwrap()
        .iter()
        .any(|p| p["stage"] == "clean_chunk" && p["done"] == 1));
    let (s, v) = send(
        app,
        "POST",
        "/api/v2/jobs/variants/retry",
        json!({"stage":"overlay_chunk","language":"vi--c2"}),
    )
    .await;
    assert_eq!(s, StatusCode::OK, "{v}");
    let retry = claim(
        app,
        &["translate", "tts", "overlay_chunk", "clean_chunk"],
        4,
    )
    .await;
    assert_eq!(retry.len(), 1);
    assert_eq!(retry[0].language, "vi--c2");
    assert_eq!(
        retry[0].payload["clean_artifact_path"],
        shared.payload["output_path"]
    );
    assert_eq!(
        complete(app, completion(&retry[0], "rendered_chunk"))
            .await
            .0,
        StatusCode::OK
    );
    let rejoined = claim(app, &["final_concat"], 4).await;
    assert_eq!(rejoined.len(), 1);
    assert_eq!(
        rejoined[0].payload["accompaniment_artifact_path"],
        stem.payload["output_path"]
    );
    assert_eq!(
        complete(app, completion(&rejoined[0], "finalized")).await.0,
        StatusCode::OK
    );
    let (s, v) = send(
        app,
        "POST",
        "/api/v2/jobs/variants/retry",
        json!({"stage":"separate_audio"}),
    )
    .await;
    assert_eq!(s, StatusCode::OK, "{v}");
    let next = claim(app, &["separate_audio", "final_concat"], 4).await;
    assert_eq!(next.len(), 1);
    assert_ne!(next[0].payload["output_path"], stem.payload["output_path"]);
    assert_eq!(complete(app, separated(&next[0])).await.0, StatusCode::OK);
    let rejoined = claim(app, &["final_concat"], 4).await;
    assert_eq!(rejoined.len(), 2);
    for t in &rejoined {
        assert_ne!(t.language, "vi");
        assert_eq!(
            t.payload["accompaniment_artifact_path"],
            next[0].payload["output_path"]
        );
    }
    let (s, v) = send(
        app,
        "POST",
        "/api/v2/jobs/variants/retry",
        json!({"stage":"clean_chunk"}),
    )
    .await;
    assert_eq!(s, StatusCode::OK, "{v}");
    assert_eq!(claim(app, &["clean_chunk"], 4).await.len(), 2);
    assert!(claim(app, &["translate", "tts", "overlay_chunk"], 4)
        .await
        .is_empty());
}

#[tokio::test]
async fn pg_v1_intake_replays_without_replacing_job() {
    let app = build_router(AppState::new(test_store().await));
    local_graph::intake_replays_without_replacing_job(&app).await;
}

#[tokio::test]
async fn pg_configuration_activation_does_not_change_existing_jobs() {
    use local_graph::send;
    let store = test_store().await;
    let app = build_router(AppState::new(store.clone()));
    let intake = |id| {
        send(
            &app,
            "POST",
            "/v1/jobs",
            json!({"job_id":id, "source_url":"source.mp4",
        "num_chunks":1, "target_languages":["vi"], "workflow_mode":"subtitle_only"}),
        )
    };
    let (status, initial) = send(&app, "GET", "/v1/settings", Value::Null).await;
    assert_eq!(status, StatusCode::OK, "{initial}");
    assert_eq!(intake("before-config").await.0, StatusCode::CREATED);
    let change = json!({"expected_version_id":initial["version_id"],
        "settings":{"stt_profile":"mock", "render_threads":2}});
    let (status, updated) = send(&app, "POST", "/v1/settings", change.clone()).await;
    assert_eq!(status, StatusCode::OK, "{updated}");
    assert_ne!(updated["version_id"], initial["version_id"]);
    let (audit_status, actions) = send(&app, "GET", "/agent/actions?limit=10", Value::Null).await;
    assert_eq!(audit_status, StatusCode::OK);
    assert_eq!(
        actions
            .as_array()
            .unwrap()
            .iter()
            .filter(|action| action["action_type"] == "activate_config")
            .count(),
        1
    );
    assert_eq!(
        send(&app, "POST", "/v1/settings", change).await.0,
        StatusCode::CONFLICT
    );
    assert_eq!(intake("after-config").await.0, StatusCode::CREATED);
    let poll = |profile| {
        send(
            &app,
            "POST",
            "/internal/workers/claim",
            json!({"worker_id":"profile-worker",
        "stages":["job_init"], "max_tasks":8,"stt_profile":profile}),
        )
    };
    for (profile, job, config) in [
        ("funasr_local", "before-config", initial),
        ("mock", "after-config", updated),
    ] {
        let (status, work) = poll(profile).await;
        assert_eq!(status, StatusCode::OK, "{work}");
        assert_eq!(work["tasks"].as_array().unwrap().len(), 1);
        assert_eq!(work["tasks"][0]["job_id"], job);
        assert_eq!(work["tasks"][0]["payload"]["config"], config);
    }
    let count: i64 = sqlx::query_scalar("SELECT count(*) FROM config_versions")
        .fetch_one(store.pool())
        .await
        .unwrap();
    assert_eq!(
        count, 2,
        "stale activation must not persist a config version"
    );
}

#[tokio::test]
async fn pg_worker_registry_observes_idle_workers_without_granting_leases() {
    use local_graph::send;
    let store = test_store().await;
    let app = build_router(AppState::new(store.clone()));
    let claim = |node: &str| json!({"worker_id":"speech-01", "node_id":node, "stages":["audio_chunk", "stt"]});
    assert_eq!(
        send(&app, "POST", "/internal/workers/claim", claim("wsl-lab"))
            .await
            .0,
        StatusCode::NO_CONTENT
    );
    let (status, rows) = send(&app, "GET", "/v1/workers", Value::Null).await;
    assert_eq!(status, StatusCode::OK, "{rows}");
    assert_eq!(rows.as_array().unwrap().len(), 1);
    assert_eq!(rows[0]["worker_id"], "speech-01");
    assert_eq!(rows[0]["node_id"], "wsl-lab");
    assert_eq!(rows[0]["stages"], json!(["audio_chunk", "stt"]));
    assert_eq!(rows[0]["active_leases"], 0);
    assert_eq!(rows[0].get("current_job_id"), Some(&Value::Null));
    assert_eq!(rows[0].get("stage"), Some(&Value::Null));
    assert!(rows[0]["last_seen_ms"].as_i64().unwrap() > 0);
    assert_eq!(
        send(&app, "POST", "/internal/workers/claim", claim("other-node"))
            .await
            .0,
        StatusCode::CONFLICT
    );
    assert_eq!(
        send(
            &app,
            "POST",
            "/v1/jobs",
            json!({"job_id":"worker-heartbeat", "source_url":"source.mp4",
        "num_chunks":1, "target_languages":["vi"], "workflow_mode":"subtitle_only"})
        )
        .await
        .0,
        StatusCode::CREATED
    );
    let root = local_graph::claim(&app, &["job_init"], 1)
        .await
        .pop()
        .unwrap();
    assert_eq!(send(&app, "POST", "/internal/workers/complete", json!({"task_id":root.task_id,
        "lease_id":root.lease_id, "fencing_token":root.fencing_token, "artifacts":local_graph::source_probe(&root, 1000)})).await.0, StatusCode::OK);
    let (status, response) = send(&app, "POST", "/internal/workers/claim", claim("wsl-lab")).await;
    assert_eq!(status, StatusCode::OK, "{response}");
    let audio = &response["tasks"][0];
    let before = send(&app, "GET", "/v1/workers", Value::Null).await.1;
    let worker = before
        .as_array()
        .unwrap()
        .iter()
        .find(|row| row["worker_id"] == "speech-01")
        .unwrap();
    assert_eq!(worker["active_leases"], 1);
    assert_eq!(worker["current_job_id"], "worker-heartbeat");
    assert_eq!(worker["stage"], "audio_chunk");
    let (status, inventory) = send(&app, "GET", "/api/v2/workers", Value::Null).await;
    assert_eq!(status, StatusCode::OK, "{inventory}");
    let active = inventory["data"]["workers"]
        .as_array()
        .unwrap()
        .iter()
        .find(|row| row["worker_id"] == "speech-01")
        .unwrap();
    assert_eq!(active["current_job_id"], "worker-heartbeat");
    assert_eq!(active["stage"], "audio_chunk");
    let (status, jobs) = send(&app, "GET", "/api/v2/jobs?status=running", Value::Null).await;
    assert_eq!(status, StatusCode::OK, "{jobs}");
    assert_eq!(jobs["data"]["items"][0]["current_stage"], "audio_chunk");
    let detail = store.job_detail("worker-heartbeat").await.unwrap();
    assert_eq!(detail.job.current_stage.as_deref(), Some("audio_chunk"));
    tokio::time::sleep(Duration::from_millis(20)).await;
    assert_eq!(
        send(
            &app,
            "POST",
            "/internal/workers/heartbeat",
            json!({"task_id":audio["task_id"],
        "lease_id":audio["lease_id"], "fencing_token":audio["fencing_token"]})
        )
        .await
        .0,
        StatusCode::OK
    );
    let after = send(&app, "GET", "/v1/workers", Value::Null).await.1;
    let updated = after
        .as_array()
        .unwrap()
        .iter()
        .find(|row| row["worker_id"] == "speech-01")
        .unwrap();
    assert!(updated["last_seen_ms"].as_i64().unwrap() > worker["last_seen_ms"].as_i64().unwrap());

    // Simulate a concurrent lane and an expired lease before the reaper runs.
    sqlx::query(
        "WITH extra AS (INSERT INTO stage_tasks (job_id, stage, scope_type, item_key, status, fencing_token) \
         VALUES ('worker-heartbeat', 'stt', 'chunk', 'extra', 'leased', 1) RETURNING id) \
         INSERT INTO stage_leases (task_id, worker_id, node_id, fencing_token, expires_at) \
         SELECT id, 'speech-01', 'wsl-lab', 1, now() + interval '1 minute' FROM extra",
    )
    .execute(store.pool())
    .await
    .unwrap();
    for expected_count in [2, 0] {
        if expected_count == 0 {
            sqlx::query("UPDATE stage_leases SET expires_at = now() - interval '1 minute'")
                .execute(store.pool())
                .await
                .unwrap();
        }
        let workers = store.list_workers().await.unwrap();
        let speech = workers.iter().find(|w| w.worker_id == "speech-01").unwrap();
        assert_eq!(speech.active_leases, expected_count);
        assert!(speech.stage.is_none() && speech.current_job_id.is_none());
        assert!(store.list_jobs_progress().await.unwrap()[0]
            .current_stage
            .is_none());
    }
}

#[tokio::test]
async fn pg_v1_pause_respects_live_lease_and_blocks_next_claim() {
    let app = build_router(AppState::new(test_store().await));
    local_graph::pause_respects_live_lease_and_blocks_next_claim(&app).await;
}

#[tokio::test]
async fn pg_v1_pending_intake_does_not_starve_roots() {
    let app = build_router(AppState::new(test_store().await));
    local_graph::pending_intake_does_not_starve_roots(&app).await;
}

#[tokio::test]
async fn pg_v1_rollback_before_first_claim_respects_job_quota() {
    let app = build_router(AppState::new(test_store().await));
    local_graph::rollback_before_first_claim_respects_job_quota(&app).await;
}

#[tokio::test]
async fn pg_progress_lists_mixed_activity_in_enqueue_order() {
    use local_graph::{claim, complete, completion, intake, send};
    let app = build_router(AppState::new(test_store().await));
    intake(&app, "progress-first", 2, &["vi"]).await;
    let root = claim(&app, &["job_init"], 1).await.pop().unwrap();
    assert_eq!(
        complete(&app, completion(&root, "initialized")).await.0,
        StatusCode::OK
    );
    // Match the queue verifier's 61 jobs and keep FIFO distinct from lexical order.
    for i in (0..60).rev() {
        intake(&app, &format!("load_{i:02}"), 1, &["vi"]).await;
    }
    assert_eq!(claim(&app, &["overlay_chunk"], 1).await.len(), 1);
    let (status, rows) = send(&app, "GET", "/jobs/progress", Value::Null).await;
    assert_eq!(status, StatusCode::OK);
    let rows = rows.as_array().unwrap();
    assert_eq!(rows.len(), 61);
    assert_eq!(rows[0]["job_id"], "progress-first");
    assert_eq!(rows[0]["current_stage"], "overlay_chunk");
    assert_eq!(rows[0]["done_tasks"], 1);
    assert_eq!(rows[0]["leased_tasks"], 1);
    for (i, row) in rows[1..].iter().rev().enumerate() {
        assert_eq!(row["job_id"], format!("load_{i:02}"));
        assert_eq!(row["pending_tasks"], 1);
        assert!(row["current_stage"].is_null());
    }
}

#[tokio::test]
async fn pg_v1_progress_excludes_done_and_failed_from_old_revisions() {
    use local_graph::{claim, complete, completion, intake, send};
    let app = build_router(AppState::new(test_store().await));
    let job = "progress-revisions";
    intake(&app, job, 2, &["vi"]).await;
    let root = claim(&app, &["job_init"], 1).await.pop().unwrap();
    assert_eq!(
        complete(&app, completion(&root, "initialized")).await.0,
        StatusCode::OK
    );
    let chunks = claim(&app, &["overlay_chunk"], 2).await;
    assert_eq!(chunks.len(), 2);
    assert_eq!(
        complete(&app, completion(&chunks[0], "rendered_chunk"))
            .await
            .0,
        StatusCode::OK
    );
    assert_eq!(send(&app, "POST", "/internal/workers/fail", json!({
        "task_id":chunks[1].task_id,"lease_id":chunks[1].lease_id,"fencing_token":chunks[1].fencing_token,"error_kind":"permanent"
    })).await.0, StatusCode::OK);
    let (status, before) = send(&app, "GET", "/jobs/progress", Value::Null).await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(before[0]["done_tasks"], 2);
    assert_eq!(before[0]["failed_tasks"], 1);
    assert_eq!(send(&app, "POST", "/agent/rollback", json!({
        "job_id":job,"stage":"overlay_chunk","language":"vi","idempotency_key":"progress-revision","reason":"test"
    })).await.0, StatusCode::OK);
    let (status, after) = send(&app, "GET", "/jobs/progress", Value::Null).await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(
        after[0]["done_tasks"], 1,
        "completed job_init is still current"
    );
    assert_eq!(after[0]["failed_tasks"], 0);
    assert_eq!(after[0]["pending_tasks"], 2);
}

#[tokio::test]
async fn pg_claim_fifo_precedes_boost_set_after_enqueue() {
    use local_graph::{claim, intake, send};
    let app = build_router(AppState::new(test_store().await));
    intake(&app, "first", 1, &["vi"]).await;
    intake(&app, "boosted", 1, &["vi"]).await;
    assert_eq!(send(&app, "POST", "/agent/reprioritize", json!({
        "job_id":"boosted","idempotency_key":"after-enqueue","priority_boost":5,"reason":"test"
    })).await.0, StatusCode::OK);
    let roots = claim(&app, &["job_init"], 1).await;
    assert_eq!(roots.len(), 1);
    assert_eq!(roots[0].job_id, "first");
}

#[tokio::test]
async fn pg_concurrent_rollback_key_changes_only_one_job() {
    use local_graph::{intake, send};
    let store = test_store().await;
    let app = build_router(AppState::new(store.clone()));
    intake(&app, "first", 1, &["vi"]).await;
    intake(&app, "second", 1, &["vi"]).await;
    let request = |job| json!({"job_id":job,"stage":"job_init","idempotency_key":"shared-key","reason":"test"});
    // Hold the winner at receipt insert so the other request overlaps its uncommitted mutation.
    let mut barrier = store.pool().begin().await.unwrap();
    sqlx::query("LOCK TABLE agent_actions IN SHARE MODE")
        .execute(&mut *barrier)
        .await
        .unwrap();
    let (first, second, release) = tokio::time::timeout(Duration::from_secs(10), async {
        tokio::join!(
            send(&app, "POST", "/agent/rollback", request("first")),
            send(&app, "POST", "/agent/rollback", request("second")),
            async {
                loop {
                    let waiting: bool = sqlx::query_scalar("SELECT EXISTS (SELECT FROM pg_locks WHERE relation = 'agent_actions'::regclass AND mode = 'RowExclusiveLock' AND NOT granted)")
                        .fetch_one(store.pool()).await.unwrap();
                    if waiting { break; }
                    tokio::task::yield_now().await;
                }
                tokio::time::sleep(Duration::from_millis(100)).await;
                barrier.commit().await
            }
        )
    }).await.expect("concurrent rollbacks must finish");
    release.unwrap();
    assert_eq!(first.0, StatusCode::OK);
    assert_eq!(second, first);
    let revisions: Vec<i64> =
        sqlx::query_scalar("SELECT edit_revision FROM jobs ORDER BY edit_revision")
            .fetch_all(store.pool())
            .await
            .unwrap();
    assert_eq!(revisions, [0, 1]);
    let replacement_roots: i64 = sqlx::query_scalar(
        "SELECT count(*) FROM stage_tasks WHERE stage = 'job_init' AND task_revision = 1",
    )
    .fetch_one(store.pool())
    .await
    .unwrap();
    assert_eq!(replacement_roots, 1);
}

#[tokio::test]
async fn pg_job_events_expose_correlation_without_worker_payloads() {
    use local_graph::{claim, complete, completion, intake, send};
    let app = build_router(AppState::new(test_store().await));
    intake(&app, "events", 1, &["vi"]).await;
    let root = claim(&app, &["job_init"], 1).await.pop().unwrap();
    complete(&app, completion(&root, "initialized")).await;
    let (status, latest) = send(&app, "GET", "/v1/jobs/events/events?limit=1", Value::Null).await;
    assert_eq!(status, StatusCode::OK, "{latest}");
    assert_eq!(latest.as_array().unwrap().len(), 1);
    assert_eq!(latest[0]["stage"], "job_init");
    assert_eq!(latest[0]["to_state"], "done");
    assert_eq!(latest[0]["task_id"], root.task_id);
    assert_eq!(latest[0]["fencing_token"], root.fencing_token);
    assert!(latest[0].get("metadata").is_none());
    assert!(latest[0].get("error_message").is_none());
    let cursor = latest[0]["event_id"].as_i64().unwrap();
    let (_, older) = send(
        &app,
        "GET",
        &format!("/v1/jobs/events/events?before={cursor}&limit=1"),
        Value::Null,
    )
    .await;
    assert_eq!(older[0]["to_state"], "leased");
}

#[tokio::test]
async fn pg_job_detail_reports_lanes_without_returning_storage_paths() {
    use local_graph::{claim, complete, completion, intake, send};
    let app = build_router(AppState::new(test_store().await));
    intake(&app, "detail", 1, &["vi", "en"]).await;
    let init = claim(&app, &["job_init"], 1).await.pop().unwrap();
    complete(&app, completion(&init, "initialized")).await;
    let overlays = claim(&app, &["overlay_chunk"], 2).await;
    let en = overlays.iter().find(|task| task.language == "en").unwrap();
    complete(&app, completion(en, "rendered_chunk")).await;
    let final_task = claim(&app, &["final_concat"], 1).await.pop().unwrap();
    complete(&app, completion(&final_task, "finalized")).await;
    let (status, view) = send(&app, "GET", "/v1/jobs/detail", Value::Null).await;
    assert_eq!(status, StatusCode::OK, "{view}");
    assert_eq!(view["job"]["status"], "running");
    assert_eq!(
        view["lanes"],
        json!([{"language":"en","state":"ready_local","has_final":true},
        {"language":"vi","state":"pending","has_final":false}])
    );
    assert!(view["config_version_id"].is_number());
    assert!(!view.to_string().contains("attempts/"));
    assert_eq!(
        send(&app, "GET", "/v1/jobs/missing", Value::Null).await.0,
        StatusCode::NOT_FOUND
    );
}

#[tokio::test]
async fn pg_v1_thumbnail_failure_does_not_invalidate_final() {
    let app = build_router(AppState::new(test_store().await));
    local_graph::thumbnail_failure_does_not_invalidate_final(&app).await;
}

#[tokio::test]
async fn pg_v1_translated_subtitles_wait_for_their_own_lane() {
    let app = build_router(AppState::new(test_store().await));
    local_graph::translated_subtitles_wait_for_their_own_lane(&app, false).await;
}

#[tokio::test]
async fn pg_v1_dubbed_render_waits_for_verified_tts() {
    let app = build_router(AppState::new(test_store().await));
    local_graph::translated_subtitles_wait_for_their_own_lane(&app, true).await;
}

#[tokio::test]
async fn pg_v1_real_media_preserves_timeline_and_lane_revisions() {
    let store = test_store().await;
    let app = build_router(AppState::new(store.clone()));
    local_graph::real_media(&app).await;
    let scopes: Vec<String> = sqlx::query_scalar(
        "SELECT DISTINCT scope_type FROM stage_tasks WHERE stage = 'audio_chunk'",
    )
    .fetch_all(store.pool())
    .await
    .unwrap();
    assert_eq!(scopes, ["chunk"]);
}

#[tokio::test]
async fn pg_v1_server_owns_graph_and_replays_receipts() {
    let store = test_store().await;
    let app = build_router(AppState::new(store));
    local_graph::graph(&app, &unique("graph")).await;
}

#[tokio::test]
async fn pg_v1_artifact_commit_requires_file_and_tracks_effective_revision() {
    use local_graph::{claim, complete, completion, intake, send};
    let root = std::env::temp_dir().join(unique("pgrust-artifacts"));
    std::fs::create_dir(&root).unwrap();
    struct Cleanup(std::path::PathBuf);
    impl Drop for Cleanup {
        fn drop(&mut self) {
            let _ = std::fs::remove_dir_all(&self.0);
        }
    }
    let _cleanup = Cleanup(root.clone());
    let store = test_store().await;
    let verified = (*store).clone().with_artifact_root(&root).unwrap();
    let app = build_router(AppState::new(Arc::new(verified)));
    let job = unique("artifact-commit");
    intake(&app, &job, 1, &["vi"]).await;
    let init = claim(&app, &["job_init"], 1).await.pop().unwrap();
    assert_eq!(
        complete(&app, completion(&init, "initialized")).await.0,
        StatusCode::OK
    );
    let overlay = claim(&app, &["overlay_chunk"], 1).await.pop().unwrap();
    let body = completion(&overlay, "rendered_chunk");
    let path = root.join(body["artifacts"]["path"].as_str().unwrap());
    assert_eq!(
        complete(&app, body.clone()).await.0,
        StatusCode::BAD_REQUEST
    );
    assert!(claim(&app, &["final_concat"], 1).await.is_empty());
    std::fs::create_dir_all(path.parent().unwrap()).unwrap();
    std::fs::write(&path, b"").unwrap();
    assert_eq!(
        complete(&app, body.clone()).await.0,
        StatusCode::BAD_REQUEST
    );
    std::fs::write(&path, b"abc").unwrap();
    let accepted = complete(&app, body.clone()).await;
    assert_eq!(accepted.0, StatusCode::OK, "{}", accepted.1);
    assert_eq!(complete(&app, body).await, accepted);
    let stored: (i64, String) = sqlx::query_as(
        "SELECT size_bytes, encode(sha256, 'hex') FROM v_current_artifacts WHERE task_id = $1",
    )
    .bind(overlay.task_id as i64)
    .fetch_one(store.pool())
    .await
    .unwrap();
    assert_eq!(
        stored,
        (
            3,
            "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad".into()
        )
    );
    let final_task = claim(&app, &["final_concat"], 1).await.pop().unwrap();
    assert_eq!(
        final_task.payload["input_artifacts"],
        json!([{
            "path": overlay.payload["output_path"], "size_bytes": stored.0, "sha256": stored.1,
        }])
    );
    sqlx::query(
        r#"INSERT INTO browser_profiles(profile_id,name,platform,config) VALUES
        ('draft','Draft','youtube','{"language":"vi","delivery_plan_enabled":true}'),
        ('disabled','Disabled','youtube','{"language":"vi"}'),
        ('wrong_lane','Other','youtube','{"language":"en","delivery_plan_enabled":true}')"#,
    )
    .execute(store.pool())
    .await
    .unwrap();
    sqlx::query("UPDATE jobs SET target_channels=$1 WHERE job_id=$2")
        .bind(json!(["draft", "disabled", "wrong_lane"]))
        .bind(&job)
        .execute(store.pool())
        .await
        .unwrap();
    let body = completion(&final_task, "finalized");
    let key = body["artifacts"]["path"].as_str().unwrap();
    let final_path = root.join(key);
    std::fs::create_dir_all(final_path.parent().unwrap()).unwrap();
    std::fs::write(&final_path, b"mp4").unwrap();
    let accepted = complete(&app, body.clone()).await;
    assert_eq!(accepted.0, StatusCode::OK, "{}", accepted.1);
    assert_eq!(complete(&app, body.clone()).await, accepted);
    let drafts: Vec<(String, String, String)> = sqlx::query_as(
        "SELECT profile_id,state,final_artifact_key FROM delivery_items WHERE job_id=$1",
    )
    .bind(&job)
    .fetch_all(store.pool())
    .await
    .unwrap();
    assert_eq!(
        drafts,
        vec![("draft".to_string(), "planned".to_string(), key.to_string())]
    );
    assert_eq!(send(&app, "POST", "/agent/rollback", json!({
        "job_id":job,"stage":"overlay_chunk","language":"vi","idempotency_key":"invalidate-artifact","reason":"test"
    })).await.0, StatusCode::OK);
    let effective: i64 = sqlx::query_scalar("SELECT count(*) FROM v_current_artifacts")
        .fetch_one(store.pool())
        .await
        .unwrap();
    assert_eq!(effective, 0);
    let history: i64 = sqlx::query_scalar("SELECT count(*) FROM artifacts")
        .fetch_one(store.pool())
        .await
        .unwrap();
    assert_eq!(history, 2);
    let state: String = sqlx::query_scalar("SELECT state FROM delivery_items WHERE job_id=$1")
        .bind(&job)
        .fetch_one(store.pool())
        .await
        .unwrap();
    assert_eq!(state, "cancelled");
    assert!(path.is_file(), "rollback is not file cleanup");
}

#[tokio::test]
async fn pg_speech_source_is_registered_before_consumers_and_superseded_on_rollback() {
    use local_graph::{claim, complete, completion, send};
    let root = std::env::temp_dir().join(unique("source-artifact"));
    std::fs::create_dir(&root).unwrap();
    let store = test_store().await;
    let app = build_router(AppState::new(Arc::new(
        (*store).clone().with_artifact_root(&root).unwrap(),
    )));
    let job = unique("source-artifact");
    assert_eq!(
        send(
            &app,
            "POST",
            "/v1/jobs",
            json!({
                "job_id":job,"source_url":"local.mp4","num_chunks":1,"target_languages":["vi"],
                "workflow_mode":"subtitle_only"
            })
        )
        .await
        .0,
        StatusCode::CREATED
    );
    let init = claim(&app, &["job_init"], 1).await.pop().unwrap();
    let mut body = completion(&init, "source_probed");
    let key = body["artifacts"]["path"].as_str().unwrap().to_owned();
    body["artifacts"]["duration_ms"] = json!(1000);
    body["artifacts"]["size_bytes"] = json!(3);
    assert_eq!(
        complete(&app, body.clone()).await.0,
        StatusCode::BAD_REQUEST
    );
    assert!(claim(&app, &["audio_chunk", "thumbnail"], 2)
        .await
        .is_empty());
    let path = root.join(&key);
    std::fs::create_dir_all(path.parent().unwrap()).unwrap();
    std::fs::write(&path, b"abc").unwrap();
    let mut wrong_size = body.clone();
    wrong_size["artifacts"]["size_bytes"] = json!(1);
    assert_eq!(complete(&app, wrong_size).await.0, StatusCode::BAD_REQUEST);
    assert_eq!(complete(&app, body).await.0, StatusCode::OK);
    // Audio is independent, but the thumbnail consumes the metadata result.
    assert!(claim(&app, &["thumbnail"], 1).await.is_empty());
    let meta = claim(&app, &["metadata"], 1).await.pop().unwrap();
    let output = json!({"task_id":meta.task_id,"lease_id":meta.lease_id,
        "fencing_token":meta.fencing_token,"artifacts":{"kind":"metadata","duration_ms":1000}});
    assert_eq!(complete(&app, output).await.0, StatusCode::OK);
    let inputs = claim(&app, &["audio_chunk", "thumbnail"], 2).await;
    assert_eq!(inputs.len(), 2);
    for task in inputs {
        assert_eq!(task.payload["source_artifact_path"], key);
        assert_eq!(
            task.payload["source_artifacts"],
            json!([{
                "path":key,"size_bytes":3,
                "sha256":"ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
            }])
        );
    }
    assert_eq!(send(&app, "POST", "/agent/rollback", json!({
        "job_id":job,"stage":"job_init","language":"","idempotency_key":"reprobe","reason":"test"
    })).await.0, StatusCode::OK);
    let count: i64 =
        sqlx::query_scalar("SELECT count(*) FROM v_current_artifacts WHERE job_id = $1")
            .bind(job)
            .fetch_one(store.pool())
            .await
            .unwrap();
    assert_eq!(count, 0);
    assert!(path.is_file());
    std::fs::remove_dir_all(root).unwrap();
}

#[tokio::test]
async fn pg_v1_receipt_survives_worker_and_store_reconnect() {
    use local_graph::{claim, complete, completion, intake};
    let store = test_store().await;
    let app = build_router(AppState::new(store.clone()));
    let job = unique("lost-response");
    intake(&app, &job, 1, &["vi"]).await;
    let init = claim(&app, &["job_init"], 1).await.pop().unwrap();
    let body = completion(&init, "initialized");
    // Transport received the response; simulate worker never seeing it.
    assert_eq!(complete(&app, body.clone()).await.0, StatusCode::OK);
    let stored: Value =
        sqlx::query_scalar("SELECT response FROM completion_receipts WHERE task_id = $1")
            .bind(init.task_id as i64)
            .fetch_one(store.pool())
            .await
            .unwrap();
    let options = (*store.pool().connect_options()).clone();
    drop(app);
    store.pool().close().await;
    let pool = sqlx::postgres::PgPoolOptions::new()
        .connect_with(options)
        .await
        .unwrap();
    let app = build_router(AppState::new(Arc::new(PgStore::from_pool(pool))));
    assert_eq!(complete(&app, body).await, (StatusCode::OK, stored.clone()));
    assert_eq!(
        stored["receipt"],
        json!({
            "lease_id":init.lease_id, "fencing_token":init.fencing_token,
            "task_revision":0, "job_revision":0
        })
    );
    assert_eq!(claim(&app, &["overlay_chunk"], 2).await.len(), 1);
}

#[tokio::test]
async fn pg_control_plane_process_restart_keeps_live_lease_and_receipt() {
    use std::io::{BufRead, BufReader, Read, Write};
    use std::net::TcpStream;
    use std::process::{Child, Command, Stdio};

    struct Server(Child, String);
    impl Drop for Server {
        fn drop(&mut self) {
            let _ = self.0.kill();
            let _ = self.0.wait();
        }
    }
    fn run(dsn: &str, root: &std::path::Path, operator: &str, worker: &str) -> Server {
        let mut server = Server(
            Command::new(env!("CARGO_BIN_EXE_control_plane"))
                .env("PGRUST_BIND", "127.0.0.1:0")
                .env("PGRUST_STORE", "postgres")
                .env("PGRUST_DATABASE_URL", dsn)
                .env("PGRUST_ARTIFACT_ROOT", root)
                .env("PGRUST_OPERATOR_TOKEN", operator)
                .env("PGRUST_WORKER_TOKEN", worker)
                .stdout(Stdio::piped())
                .stderr(Stdio::inherit())
                .spawn()
                .unwrap(),
            String::new(),
        );
        let (tx, rx) = std::sync::mpsc::channel();
        let out = server.0.stdout.take().unwrap();
        std::thread::spawn(move || {
            for line in BufReader::new(out).lines().map_while(Result::ok) {
                if let Some((_, address)) = line.rsplit_once("listening on http://") {
                    let _ = tx.send(address.to_owned());
                }
            }
        });
        server.1 = rx
            .recv_timeout(Duration::from_secs(10))
            .expect("wait for postgres server");
        server
    }
    fn post(server: &Server, path: &str, token: &str, payload: Value) -> (u16, Value) {
        let mut socket = TcpStream::connect(&server.1).unwrap();
        socket
            .set_read_timeout(Some(Duration::from_secs(10)))
            .unwrap();
        let body = payload.to_string();
        write!(socket, "POST {path} HTTP/1.1\r\nHost: {}\r\nConnection: close\r\nAuthorization: Bearer {token}\r\nContent-Type: application/json\r\nContent-Length: {}\r\n\r\n{body}", server.1, body.len()).unwrap();
        let mut response = String::new();
        socket.read_to_string(&mut response).unwrap();
        let (header, body) = response.split_once("\r\n\r\n").unwrap();
        (
            header.split_whitespace().nth(1).unwrap().parse().unwrap(),
            serde_json::from_str(body).unwrap_or(Value::Null),
        )
    }

    let store = test_store().await;
    let schema: String = sqlx::query_scalar("SELECT current_schema()")
        .fetch_one(store.pool())
        .await
        .unwrap();
    assert!(
        schema.starts_with("test_")
            && schema
                .bytes()
                .all(|b| b.is_ascii_alphanumeric() || b == b'_')
    );
    let url = std::env::var("PGRUST_TEST_DATABASE_URL").unwrap();
    let separator = if url.contains('?') { '&' } else { '?' };
    let dsn = format!("{url}{separator}options[search_path]={schema}");
    let root = std::env::temp_dir();
    let operator = Uuid::new_v4().simple().to_string().repeat(2);
    let worker = Uuid::new_v4().simple().to_string().repeat(2);
    let server = run(&dsn, &root, &operator, &worker);
    assert_eq!(
        post(
            &server,
            "/v1/jobs",
            &operator,
            json!({"job_id":"restart", "source_url":"test.mp4",
        "num_chunks":1, "target_languages":["vi"]})
        )
        .0,
        201
    );
    let poll = || json!({"worker_id":"restart-worker", "stages":["job_init", "overlay_chunk"]});
    let (status, claimed) = post(&server, "/internal/workers/claim", &worker, poll());
    assert_eq!(status, 200);
    let task = &claimed["tasks"][0];
    assert_eq!(task["stage"], "job_init");
    drop(server);

    let server = run(&dsn, &root, &operator, &worker);
    assert_eq!(
        post(&server, "/internal/workers/claim", &worker, poll()).0,
        204,
        "restart must not reissue a live lease"
    );
    let commit = json!({"task_id":task["task_id"],"lease_id":task["lease_id"],"fencing_token":task["fencing_token"],
        "artifacts":{"kind":"initialized"}});
    let receipt = post(&server, "/internal/workers/commit", &worker, commit.clone());
    assert_eq!(receipt.0, 200, "{}", receipt.1);
    drop(server);

    let server = run(&dsn, &root, &operator, &worker);
    assert_eq!(
        post(&server, "/internal/workers/commit", &worker, commit),
        receipt
    );
    let (status, claimed) = post(&server, "/internal/workers/claim", &worker, poll());
    assert_eq!(status, 200);
    assert_eq!(claimed["tasks"][0]["stage"], "overlay_chunk");
    assert_eq!(
        post(&server, "/internal/workers/claim", &worker, poll()).0,
        204
    );
}

#[tokio::test]
async fn pg_v1_commit_races_rollback_without_crossing_revisions() {
    use local_graph::{claim, complete, completion, intake, send};
    let store = test_store().await;
    let app = build_router(AppState::new(store.clone()));
    let job = unique("race");
    intake(&app, &job, 1, &["vi"]).await;
    let init = claim(&app, &["job_init"], 1).await.pop().unwrap();
    let body = completion(&init, "initialized");
    let race = tokio::time::timeout(Duration::from_secs(10), async {
        tokio::join!(complete(&app, body.clone()), send(&app, "POST", "/agent/rollback", json!({
            "job_id":job,"stage":"job_init","idempotency_key":unique("rollback"),"reason":"race"
        })))
    }).await.expect("commit and rollback must not deadlock");
    let ((commit_status, receipt), (rollback_status, detail)) = race;
    assert_eq!(rollback_status, StatusCode::OK, "{detail}");
    assert!(
        claim(&app, &["overlay_chunk", "final_concat", "publish"], 4)
            .await
            .is_empty()
    );
    let next = claim(&app, &["job_init"], 1).await.pop().unwrap();
    assert!(next.task_revision > init.task_revision);
    assert_ne!(next.task_id, init.task_id);
    let replay = complete(&app, body).await;
    match commit_status {
        StatusCode::OK => assert_eq!(replay, (commit_status, receipt)),
        StatusCode::CONFLICT => assert_eq!(replay.0, commit_status),
        _ => panic!("unexpected commit {commit_status}: {receipt}"),
    }
    assert_eq!(
        complete(&app, completion(&next, "initialized")).await.0,
        StatusCode::OK
    );
    assert_eq!(claim(&app, &["overlay_chunk"], 2).await.len(), 1);
}

#[tokio::test]
async fn pg_expiry_uses_transient_budget_and_gets_are_read_only() {
    use local_graph::{claim, complete, completion, intake, send};
    let store = test_store().await;
    let app = build_router(AppState::new(store.clone()));
    let job = unique("budget");
    intake(&app, &job, 1, &["vi"]).await;
    let mut first = None;
    for count in 1..=5 {
        let task = claim(&app, &["job_init"], 1).await.pop().unwrap();
        if let Some(stale) = first.clone() {
            assert_eq!(complete(&app, stale).await.0, StatusCode::CONFLICT);
        } else {
            first = Some(completion(&task, "initialized"));
        }
        if count == 2 {
            let (status, failed) = send(&app, "POST", "/internal/workers/fail", json!({
                "task_id":task.task_id, "lease_id":task.lease_id,"fencing_token":task.fencing_token,"error_kind":"transient"
            })).await;
            assert_eq!(status, StatusCode::OK, "{failed}");
            assert_eq!(failed["retry_count"], count);
        } else {
            sqlx::query("UPDATE stage_leases SET expires_at = now() - interval '1 second' WHERE lease_id = $1")
                .bind(task.lease_id).execute(store.pool()).await.unwrap();
            let snapshot = || async {
                sqlx::query_scalar::<_, Value>("SELECT jsonb_build_array(to_jsonb(t), to_jsonb(l), to_jsonb(j), (SELECT count(*) FROM stage_events e WHERE e.job_id = j.job_id)) FROM stage_tasks t JOIN jobs j USING (job_id) LEFT JOIN stage_leases l ON l.task_id = t.id WHERE t.id = $1")
                    .bind(task.task_id as i64).fetch_one(store.pool()).await.unwrap()
            };
            let before = snapshot().await;
            assert_eq!(
                send(&app, "GET", "/health", Value::Null).await.0,
                StatusCode::OK
            );
            assert_eq!(
                send(&app, "GET", "/jobs/progress", Value::Null).await.0,
                StatusCode::OK
            );
            assert_eq!(snapshot().await, before);
            assert_eq!(
                send(&app, "POST", "/internal/reaper/run", Value::Null)
                    .await
                    .1["reaped"],
                1
            );
        }
        let (status, retries, delayed): (String, i32, bool) = sqlx::query_as(
            "SELECT status, retry_count, run_after > now() FROM stage_tasks WHERE id = $1",
        )
        .bind(task.task_id as i64)
        .fetch_one(store.pool())
        .await
        .unwrap();
        assert_eq!(retries, count);
        assert!(claim(&app, &["job_init"], 1).await.is_empty());
        if count == 5 {
            assert_eq!(status, "dead_letter");
            let status: String = sqlx::query_scalar("SELECT status FROM jobs WHERE job_id = $1")
                .bind(&job)
                .fetch_one(store.pool())
                .await
                .unwrap();
            assert_eq!(status, "failed");
        } else {
            assert_eq!(status, "pending");
            assert!(delayed);
            sqlx::query("UPDATE stage_tasks SET run_after = now() WHERE id = $1")
                .bind(task.task_id as i64)
                .execute(store.pool())
                .await
                .unwrap();
        }
    }
}

#[tokio::test]
async fn pg_store_full_worker_lifecycle_and_fencing() {
    let store = test_store().await;
    let app = build_router(AppState::new(store.clone()));

    // Health sees seeded GPU slots (2 GPUs x (3 nvenc + 1 demucs + 1 image_gen) = 10).
    let (st, health_val) = send_json(&app, "GET", "/health", None).await;
    assert_eq!(st, StatusCode::OK);
    let health: HealthResponse = serde_json::from_value(health_val).unwrap();
    assert_eq!(health.status, "ok");
    assert_eq!(health.gpu_slots_total, 10);

    // Create two jobs and enqueue overlay tasks; near-complete job must win.
    let job_new = unique("pg-new");
    let job_near = unique("pg-near");
    for (job_id, chunks) in [(&job_new, 50), (&job_near, 50)] {
        let (st, _) = send_json(
            &app,
            "POST",
            "/jobs",
            Some(json!({
                "job_id": job_id,
                "source_url": "https://example.com/pg",
                "title": "PG Test",
                "num_chunks": chunks
            })),
        )
        .await;
        assert_eq!(st, StatusCode::CREATED);
    }
    // Reprioritize near job before enqueueing.
    let (st, _) = send_json(
        &app,
        "POST",
        "/agent/reprioritize",
        Some(json!({
            "idempotency_key": unique("reprio"),
            "job_id": job_near,
            "priority_boost": 5,
            "reason": "finish near-complete first"
        })),
    )
    .await;
    assert_eq!(st, StatusCode::OK);

    for (job_id, chunk_index) in [(&job_new, 0), (&job_near, 49)] {
        let (st, _) = send_json(
            &app,
            "POST",
            "/tasks",
            Some(json!({
                "job_id": job_id,
                "stage": "overlay_chunk",
                "language": "vi",
                "chunk_index": chunk_index
            })),
        )
        .await;
        assert_eq!(st, StatusCode::CREATED);
    }

    // Enqueue duplicate active task must conflict.
    let (st, _) = send_json(
        &app,
        "POST",
        "/tasks",
        Some(json!({
            "job_id": job_near,
            "stage": "overlay_chunk",
            "language": "vi",
            "chunk_index": 49
        })),
    )
    .await;
    assert_eq!(st, StatusCode::CONFLICT);

    // The first intake still wins after boosting the second.
    let (st, claim_val) = send_json(
        &app,
        "POST",
        "/internal/workers/claim",
        Some(json!({
            "worker_id": "pg-w1",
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
    assert_eq!(task.job_id, job_new);
    assert_eq!(task.fencing_token, 1);
    assert_eq!(task.language, "vi");
    assert_eq!(task.chunk_index, Some(0));

    // Acquire GPU slot -> heartbeat renews slot -> release
    let (st, slot_val) = send_json(
        &app,
        "POST",
        "/internal/workers/gpu/acquire",
        Some(json!({
            "task_id": task.task_id,
            "lease_id": task.lease_id,
            "fencing_token": task.fencing_token,
            "worker_id": "pg-w1",
            "slot_kind": "nvenc"
        })),
    )
    .await;
    assert_eq!(st, StatusCode::OK);
    assert_eq!(slot_val["slot_kind"], "nvenc");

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

    let (st, rel_val) = send_json(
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
    assert_eq!(rel_val["released"], 1);

    // Commit task and enqueue final_concat in same transaction.
    let (st, commit_val) = send_json(
        &app,
        "POST",
        "/internal/workers/commit",
        Some(json!({
            "task_id": task.task_id,
            "lease_id": task.lease_id,
            "fencing_token": task.fencing_token,
            "worker_id": "pg-w1",
            "artifacts": {"overlay_rel_path": "vol://out/c49.mp4"},
            "set_remaining_chunks": 0,
            "next_items": [{"stage": "final_concat", "language": "vi"}]
        })),
    )
    .await;
    assert_eq!(st, StatusCode::OK);
    let commit: CommitResponse = serde_json::from_value(commit_val).unwrap();
    assert_eq!(commit.enqueued_task_ids.len(), 1);

    // Reusing consumed lease must fail with conflict.
    let (st, _) = send_json(
        &app,
        "POST",
        "/internal/workers/commit",
        Some(json!({
            "task_id": task.task_id,
            "lease_id": task.lease_id,
            "fencing_token": task.fencing_token
        })),
    )
    .await;
    assert_eq!(st, StatusCode::CONFLICT);

    // Progress view shows near job completed and 1 pending final_concat task.
    let (st, prog_val) = send_json(&app, "GET", "/jobs/progress", None).await;
    assert_eq!(st, StatusCode::OK);
    let views: Vec<JobProgressView> = serde_json::from_value(prog_val).unwrap();
    let near = views.iter().find(|v| v.job_id == task.job_id).unwrap();
    assert_eq!(near.remaining_chunks, 0);
    assert_eq!(near.completion_pct, 100.0);
    assert_eq!(near.done_tasks, 1);
    assert_eq!(near.pending_tasks, 1);

    // Exercise both capacity delays on the same task without sleeping.
    for (code, seconds) in [("NvencBusy", 1_i64), ("gpu_busy", 30)] {
        let (st, claim_val) = send_json(
            &app,
            "POST",
            "/internal/workers/claim",
            Some(json!({"worker_id": "pg-w2", "stages": ["final_concat"], "max_tasks": 1})),
        )
        .await;
        assert_eq!(st, StatusCode::OK);
        let claim2: ClaimResponse = serde_json::from_value(claim_val).unwrap();
        let fc = &claim2.tasks[0];
        let (st, fail_val) = send_json(
            &app,
            "POST",
            "/internal/workers/fail",
            Some(json!({
                "task_id": fc.task_id,
                "lease_id": fc.lease_id,
                "fencing_token": fc.fencing_token,
                "error_kind": "nvenc_capacity",
                "error_code": code,
                "error_message": "capacity unavailable"
            })),
        )
        .await;
        assert_eq!(st, StatusCode::OK);
        let fail: FailResponse = serde_json::from_value(fail_val).unwrap();
        assert_eq!(fail.retry_count, 0);
        assert_eq!(fail.status, "pending");
        let delay: i64 = sqlx::query_scalar(
            "SELECT EXTRACT(EPOCH FROM run_after - updated_at)::bigint FROM stage_tasks WHERE id = $1",
        )
        .bind(fc.task_id as i64)
        .fetch_one(store.pool())
        .await
        .unwrap();
        assert_eq!(delay, seconds);
        if code == "NvencBusy" {
            sqlx::query("UPDATE stage_tasks SET run_after = now() WHERE id = $1")
                .bind(fc.task_id as i64)
                .execute(store.pool())
                .await
                .unwrap();
        }
    }

    // Agent actions list includes reprioritize.
    let (st, actions_val) = send_json(&app, "GET", "/agent/actions", None).await;
    assert_eq!(st, StatusCode::OK);
    assert!(actions_val
        .as_array()
        .unwrap()
        .iter()
        .any(|a| a["action_type"] == "reprioritize"));
}

#[tokio::test]
async fn pg_store_expired_lease_reaper_and_agent_controls() {
    let store = test_store().await;
    let app = build_router(AppState::new(store.clone()));
    let job_id = unique("pg-reap");
    let (st, _) = send_json(
        &app,
        "POST",
        "/jobs",
        Some(json!({"job_id": job_id, "source_url": "https://example.com/reap", "num_chunks": 1})),
    )
    .await;
    assert_eq!(st, StatusCode::CREATED);
    let _ = send_json(
        &app,
        "POST",
        "/tasks",
        Some(json!({"job_id": job_id, "stage": "stt", "chunk_index": 0})),
    )
    .await;
    let (st, claim_val) = send_json(
        &app,
        "POST",
        "/internal/workers/claim",
        Some(json!({
            "worker_id": "pg-w3",
            "stages": ["stt"],
            "max_tasks": 1,
            "lease_ttl_secs": 5
        })),
    )
    .await;
    assert_eq!(st, StatusCode::OK);
    let claim: ClaimResponse = serde_json::from_value(claim_val).unwrap();
    let task = &claim.tasks[0];

    // An expired lease must remain for the reaper, even after a health probe.
    sqlx::query(
        "UPDATE stage_leases SET expires_at = now() - interval '1 second' WHERE lease_id = $1",
    )
    .bind(task.lease_id)
    .execute(store.pool())
    .await
    .unwrap();
    let (st, _) = send_json(&app, "GET", "/health", None).await;
    assert_eq!(st, StatusCode::OK);
    let (st, reap_val) = send_json(&app, "POST", "/internal/reaper/run", None).await;
    assert_eq!(st, StatusCode::OK);
    assert_eq!(reap_val["reaped"], 1);

    // Old lease is now stale (fencing conflict).
    let (st, _) = send_json(
        &app,
        "POST",
        "/internal/workers/heartbeat",
        Some(json!({
            "task_id": task.task_id,
            "lease_id": task.lease_id,
            "fencing_token": task.fencing_token
        })),
    )
    .await;
    assert_eq!(st, StatusCode::CONFLICT);

    // Backoff blocks claim; move the test clock boundary without sleeping.
    let (st, _) = send_json(
        &app,
        "POST",
        "/internal/workers/claim",
        Some(json!({"worker_id":"pg-w4", "stages":["stt"], "max_tasks":1})),
    )
    .await;
    assert_eq!(st, StatusCode::NO_CONTENT);
    sqlx::query("UPDATE stage_tasks SET run_after = now() WHERE id = $1")
        .bind(task.task_id as i64)
        .execute(store.pool())
        .await
        .unwrap();

    // Reclaim returns new fencing token = 2 and retry_count=1.
    let (st, claim_val) = send_json(
        &app,
        "POST",
        "/internal/workers/claim",
        Some(json!({"worker_id": "pg-w4", "stages": ["stt"], "max_tasks": 1})),
    )
    .await;
    assert_eq!(st, StatusCode::OK);
    let claim2: ClaimResponse = serde_json::from_value(claim_val).unwrap();
    let t2 = &claim2.tasks[0];
    assert_eq!(t2.task_id, task.task_id);
    assert_eq!(t2.fencing_token, 2);

    // Drain job stops claims, then resume restores them.
    let (st, _) = send_json(
        &app,
        "POST",
        "/agent/drain",
        Some(json!({"idempotency_key": unique("drain"), "job_id": job_id, "drain": true, "reason": "test"})),
    )
    .await;
    assert_eq!(st, StatusCode::OK);
    let _ = send_json(
        &app,
        "POST",
        "/agent/drain",
        Some(json!({"idempotency_key": unique("undrain"), "job_id": job_id, "drain": false, "reason": "test"})),
    )
    .await;

    // Complete the task via direct store call (already claimed) then global drain via flag.
    store
        .commit_task(control_plane::CommitRequest {
            task_id: t2.task_id,
            lease_id: t2.lease_id,
            fencing_token: t2.fencing_token,
            worker_id: "pg-w4".into(),
            artifacts: json!({"ok": true}),
            next_items: vec![],
            set_remaining_chunks: Some(0),
            set_job_status: Some(domain::JobStatus::Completed),
        })
        .await
        .unwrap();

    let (st, _) = send_json(
        &app,
        "POST",
        "/agent/nvenc-budget",
        Some(json!({
            "idempotency_key": unique("nv"),
            "gpu_index": 0,
            "slot_kind": "nvenc",
            "slot_count": 3,
            "clear_oom_cooldown": true,
            "reason": "reset budget"
        })),
    )
    .await;
    assert_eq!(st, StatusCode::OK);

    // Direct store smoke: create job via trait and list progress.
    let created = store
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
            job_id: unique("pg-direct"),
            source_url: "https://example.com/direct".into(),
            title: "Direct".into(),
            target_languages: vec!["vi".into(), "en".into()],
            num_chunks: 3,
            priority_boost: 0,
        })
        .await
        .unwrap();
    assert_eq!(created.num_chunks, 3);
    let _ = store
        .enqueue_task(EnqueueTaskRequest {
            job_id: created.job_id.clone(),
            stage: PipelineStage::Tts,
            language: "en".into(),
            chunk_index: Some(0),
            segment_index: Some(0),
            payload: json!({"text": "xin chao"}),
        })
        .await
        .unwrap();
}

#[tokio::test]
async fn pg_store_concurrent_claims_do_not_double_lease() {
    let store = test_store().await;
    let job_id = unique("pg-conc");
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
            job_id: job_id.clone(),
            source_url: "https://example.com/c".into(),
            title: "Concurrent".into(),
            target_languages: vec!["vi".into()],
            num_chunks: 4,
            priority_boost: 0,
        })
        .await
        .unwrap();
    for i in 0..4 {
        store
            .enqueue_task(EnqueueTaskRequest {
                job_id: job_id.clone(),
                stage: PipelineStage::Stt,
                language: String::new(),
                chunk_index: Some(i),
                segment_index: None,
                payload: json!({}),
            })
            .await
            .unwrap();
    }
    let s1 = store.clone();
    let s2 = store.clone();
    let w1 = tokio::spawn(async move {
        s1.claim_tasks(control_plane::ClaimRequest {
            stt_profile: Default::default(),
            worker_id: "c1".into(),
            node_id: "n1".into(),
            stages: vec![PipelineStage::Stt],
            max_tasks: 2,
            lease_ttl_secs: 30,
        })
        .await
        .unwrap()
    });
    let w2 = tokio::spawn(async move {
        s2.claim_tasks(control_plane::ClaimRequest {
            stt_profile: Default::default(),
            worker_id: "c2".into(),
            node_id: "n2".into(),
            stages: vec![PipelineStage::Stt],
            max_tasks: 2,
            lease_ttl_secs: 30,
        })
        .await
        .unwrap()
    });
    let (a, b) = tokio::join!(w1, w2);
    let a = a.unwrap();
    let b = b.unwrap();
    let ids: std::collections::HashSet<u64> = a.iter().chain(b.iter()).map(|t| t.task_id).collect();
    assert_eq!(
        ids.len(),
        4,
        "each task leased exactly once; got a={} b={}",
        a.len(),
        b.len()
    );

    // New tasks cannot be created while all pending/leased until all done; release leases.
    for t in a.iter().chain(b.iter()) {
        let _ = store
            .release_gpu(control_plane::GpuReleaseRequest {
                task_id: t.task_id,
                lease_id: t.lease_id,
                fencing_token: t.fencing_token,
            })
            .await;
        store
            .fail_task(control_plane::FailRequest {
                task_id: t.task_id,
                lease_id: t.lease_id,
                fencing_token: t.fencing_token,
                error_kind: control_plane::WorkerErrorKind::Transient,
                error_code: "test".into(),
                error_message: "cleanup".into(),
                gpu_index: None,
                oom_cooldown_ms: 1000,
                retry_after_ms: None,
            })
            .await
            .unwrap();
    }
    let _ = tokio::time::sleep(Duration::from_millis(10)).await;
}

#[tokio::test]
async fn pg_store_rollback_bumps_revisions_cancels_and_releases_gpu() {
    let store = test_store().await;
    let app = build_router(AppState::new(store.clone()));
    let job_id = unique("pg-rb");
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
            job_id: job_id.clone(),
            source_url: "https://example.com/rb".into(),
            title: "PG Rollback".into(),
            target_languages: vec!["vi".into(), "en".into()],
            num_chunks: 1,
            priority_boost: 100,
        })
        .await
        .unwrap();
    sqlx::query("INSERT INTO chunks (job_id, chunk_index, stt_state) VALUES ($1, 0, 'done')")
        .bind(&job_id)
        .execute(store.pool())
        .await
        .unwrap();
    for lang in ["vi", "en"] {
        sqlx::query(
            "UPDATE job_language_states \
             SET translate_state = 'done', final_concat_state = 'done', publish_state = 'done' \
             WHERE job_id = $1 AND language = $2",
        )
        .bind(&job_id)
        .bind(lang)
        .execute(store.pool())
        .await
        .unwrap();
        sqlx::query(
            "INSERT INTO chunk_language_states \
             (job_id, chunk_index, language, translate_state, overlay_chunk_state) \
             VALUES ($1, 0, $2, 'done', 'done')",
        )
        .bind(&job_id)
        .bind(lang)
        .execute(store.pool())
        .await
        .unwrap();
    }

    let tts_id = store
        .enqueue_task(EnqueueTaskRequest {
            job_id: job_id.clone(),
            stage: PipelineStage::Tts,
            language: "vi".into(),
            chunk_index: Some(0),
            segment_index: Some(0),
            payload: json!({"text": "xin chao"}),
        })
        .await
        .unwrap();
    let overlay_vi = store
        .enqueue_task(EnqueueTaskRequest {
            job_id: job_id.clone(),
            stage: PipelineStage::OverlayChunk,
            language: "vi".into(),
            chunk_index: Some(0),
            segment_index: None,
            payload: json!({}),
        })
        .await
        .unwrap();
    let overlay_en = store
        .enqueue_task(EnqueueTaskRequest {
            job_id: job_id.clone(),
            stage: PipelineStage::OverlayChunk,
            language: "en".into(),
            chunk_index: Some(0),
            segment_index: None,
            payload: json!({}),
        })
        .await
        .unwrap();

    let claimed = store
        .claim_tasks(control_plane::ClaimRequest {
            stt_profile: Default::default(),
            worker_id: "pg-rb-w".into(),
            node_id: "n".into(),
            stages: vec![PipelineStage::Tts],
            max_tasks: 1,
            lease_ttl_secs: 30,
        })
        .await
        .unwrap();
    let t = claimed
        .iter()
        .find(|x| x.task_id == tts_id)
        .expect("rollback tts task claimed");
    let _slot = store
        .acquire_gpu(control_plane::GpuAcquireRequest {
            task_id: t.task_id,
            lease_id: t.lease_id,
            fencing_token: t.fencing_token,
            worker_id: "pg-rb-w".into(),
            slot_kind: domain::SlotKind::Nvenc,
            preferred_gpu: None,
            lease_ttl_secs: Some(30),
        })
        .await
        .unwrap();

    let key = unique("rb");
    let body = json!({
        "idempotency_key": key,
        "job_id": job_id,
        "stage": "tts",
        "language": "vi",
        "known_languages": ["vi", "en"],
        "reason": "bad tts"
    });
    let (st, res) = send_json(&app, "POST", "/agent/rollback", Some(body.clone())).await;
    assert_eq!(st, StatusCode::OK, "rollback failed: {res}");
    assert_eq!(res["action_type"], "rollback");
    assert_eq!(res["applied"], true);
    let (st, replay) = send_json(&app, "POST", "/agent/rollback", Some(body)).await;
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
    assert!(matches!(stale, Err(StoreError::Conflict(_))));

    // Old task cancelled, new task pending at bumped revision; en overlay untouched.
    let old_status: String = sqlx::query_scalar("SELECT status FROM stage_tasks WHERE id = $1")
        .bind(tts_id as i64)
        .fetch_one(store.pool())
        .await
        .unwrap();
    assert_eq!(old_status, "cancelled");
    let vi_overlay_status: String =
        sqlx::query_scalar("SELECT status FROM stage_tasks WHERE id = $1")
            .bind(overlay_vi as i64)
            .fetch_one(store.pool())
            .await
            .unwrap();
    assert_eq!(vi_overlay_status, "cancelled");
    let en_overlay_status: String =
        sqlx::query_scalar("SELECT status FROM stage_tasks WHERE id = $1")
            .bind(overlay_en as i64)
            .fetch_one(store.pool())
            .await
            .unwrap();
    assert_eq!(en_overlay_status, "pending");

    // vi lane revisions bumped; en lane not bumped; GPU slot released.
    for (stage, lang, expected) in [
        ("tts", "vi", 1_i64),
        ("overlay_chunk", "vi", 1),
        ("final_concat", "vi", 1),
        ("publish", "vi", 1),
    ] {
        let rev: i64 = sqlx::query_scalar(
            "SELECT revision FROM stage_revisions WHERE job_id = $1 AND stage = $2 AND language = $3",
        )
        .bind(&job_id)
        .bind(stage)
        .bind(lang)
        .fetch_one(store.pool())
        .await
        .unwrap();
        assert_eq!(rev, expected, "revision for {stage}:{lang}");
    }
    let en_rev: i64 = sqlx::query_scalar(
        "SELECT count(*) FROM stage_revisions WHERE job_id = $1 AND language = 'en'",
    )
    .bind(&job_id)
    .fetch_one(store.pool())
    .await
    .unwrap();
    assert_eq!(en_rev, 0);
    let held_slots: i64 =
        sqlx::query_scalar("SELECT count(*) FROM nvenc_slots WHERE lease_id = $1")
            .bind(t.lease_id)
            .fetch_one(store.pool())
            .await
            .unwrap();
    assert_eq!(held_slots, 0);

    // State reset for affected vi lanes only.
    let vi_fc: String = sqlx::query_scalar(
        "SELECT final_concat_state FROM job_language_states WHERE job_id = $1 AND language = 'vi'",
    )
    .bind(&job_id)
    .fetch_one(store.pool())
    .await
    .unwrap();
    assert_eq!(vi_fc, "pending");
    let en_fc: String = sqlx::query_scalar(
        "SELECT final_concat_state FROM job_language_states WHERE job_id = $1 AND language = 'en'",
    )
    .bind(&job_id)
    .fetch_one(store.pool())
    .await
    .unwrap();
    assert_eq!(en_fc, "done");
    let vi_overlay_state: String = sqlx::query_scalar(
        "SELECT overlay_chunk_state FROM chunk_language_states WHERE job_id = $1 AND language = 'vi' AND chunk_index = 0",
    )
    .bind(&job_id)
    .fetch_one(store.pool())
    .await
    .unwrap();
    assert_eq!(vi_overlay_state, "pending");

    // New rollback task claimable with bumped revision=1 and fencing_token=1.
    let claimed_new = store
        .claim_tasks(control_plane::ClaimRequest {
            stt_profile: Default::default(),
            worker_id: "pg-rb-w2".into(),
            node_id: "n".into(),
            stages: vec![PipelineStage::Tts],
            max_tasks: 1,
            lease_ttl_secs: 30,
        })
        .await
        .unwrap();
    let nt = claimed_new
        .iter()
        .find(|x| x.job_id == job_id)
        .expect("new rollback tts task claimable");
    assert_eq!(nt.task_revision, 1);
    assert_eq!(nt.fencing_token, 1);
}

#[test]
fn store_error_is_send_sync() {
    fn assert_send_sync<T: Send + Sync>() {}
    assert_send_sync::<PgStore>();
    let _ = StoreError::Unavailable("x".into());
}

#[tokio::test]
async fn pg_v2_migrations_and_contracts_roundtrip() {
    let store = test_store().await;
    store
        .verify_schema()
        .await
        .expect("current schema verified");

    let count: i64 = sqlx::query_scalar("SELECT count(*) FROM schema_migrations")
        .fetch_one(store.pool())
        .await
        .unwrap();
    use control_plane::store::postgres::migrations::{CURRENT_SCHEMA_VERSION, MIGRATIONS};
    assert_eq!(count, MIGRATIONS.len() as i64);

    // Idempotent second run must succeed without re-applying.
    let ver = control_plane::store::postgres::migrations::run_migrations(store.pool())
        .await
        .unwrap();
    assert_eq!(ver, CURRENT_SCHEMA_VERSION);

    // Verify original_vocals mode and durable source/delivery/outbox/profile lease constraints.
    let job_id = unique("v2-orig");
    let created = store
        .intake_local_job(CreateJobRequest {
            job_id: job_id.clone(),
            source_url: "fixtures/vocals.mp4".into(),
            title: "Original Vocals Test".into(),
            target_languages: vec!["vi".into(), "en".into()],
            num_chunks: 2,
            priority_boost: 0,
            workflow_mode: Some(control_plane::WorkflowMode::OriginalVocals),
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
    assert_eq!(created.job_id, job_id);

    sqlx::query(
        "INSERT INTO sources (source_id, provider, canonical_url, access_scope) \
         VALUES ($1, 'local', 'fixtures/vocals.mp4', 'authorized_local')",
    )
    .bind(unique("src"))
    .execute(store.pool())
    .await
    .unwrap();

    let intent_key = format!("ch1:rev1:ep1:{}", Uuid::new_v4().simple());
    sqlx::query(
        "INSERT INTO delivery_items \
         (job_id, destination, platform, final_revision, final_artifact_key, intent_key) \
         VALUES ($1, 'ch1', 'youtube', 1, 'attempts/1/0/a/output.mp4', $2)",
    )
    .bind(&job_id)
    .bind(&intent_key)
    .execute(store.pool())
    .await
    .unwrap();

    // Duplicate delivery intent key MUST be rejected by unique constraint.
    let dup = sqlx::query(
        "INSERT INTO delivery_items \
         (job_id, destination, platform, final_revision, final_artifact_key, intent_key) \
         VALUES ($1, 'ch1', 'youtube', 1, 'attempts/1/0/a/output.mp4', $2)",
    )
    .bind(&job_id)
    .bind(&intent_key)
    .execute(store.pool())
    .await;
    assert!(dup.is_err());

    // Browser profile lease enforces single active owner per profile_id.
    let profile_id = unique("prof");
    sqlx::query(
        "INSERT INTO browser_profiles (profile_id, name, platform) VALUES ($1, 'P1', 'facebook')",
    )
    .bind(&profile_id)
    .execute(store.pool())
    .await
    .unwrap();
    sqlx::query(
        "INSERT INTO profile_leases (profile_id, owner_worker_id, lease_id, expires_at) \
         VALUES ($1, 'w1', $2, now() + interval '60 seconds')",
    )
    .bind(&profile_id)
    .bind(Uuid::new_v4())
    .execute(store.pool())
    .await
    .unwrap();
    let second_owner = sqlx::query(
        "INSERT INTO profile_leases (profile_id, owner_worker_id, lease_id, expires_at) \
         VALUES ($1, 'w2', $2, now() + interval '60 seconds')",
    )
    .bind(&profile_id)
    .bind(Uuid::new_v4())
    .execute(store.pool())
    .await;
    assert!(second_owner.is_err());
}

#[tokio::test]
async fn pg_concurrent_10_workers_claim_disjoint_tasks() {
    let store = test_store().await;
    let mut expected_ids = std::collections::BTreeSet::new();
    for i in 0..8 {
        let jid = unique(&format!("conc-{i}"));
        store
            .intake_local_job(CreateJobRequest {
                job_id: jid.clone(),
                source_url: "fixtures/c.mp4".into(),
                title: jid.clone(),
                target_languages: vec!["vi".into()],
                num_chunks: 1,
                priority_boost: 0,
                workflow_mode: Some(control_plane::WorkflowMode::SubtitleOnly),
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
        let tid: i64 = sqlx::query_scalar("SELECT id FROM stage_tasks WHERE job_id = $1")
            .bind(&jid)
            .fetch_one(store.pool())
            .await
            .unwrap();
        expected_ids.insert(tid as u64);
    }

    let mut handles = Vec::new();
    for w in 0..10 {
        let s = store.clone();
        handles.push(tokio::spawn(async move {
            s.claim_tasks(control_plane::ClaimRequest {
                worker_id: format!("w-{w}"),
                node_id: "n1".into(),
                stages: vec![PipelineStage::JobInit],
                stt_profile: Default::default(),
                max_tasks: 1,
                lease_ttl_secs: 30,
            })
            .await
            .unwrap()
        }));
    }

    let mut claimed_ids = Vec::new();
    for h in handles {
        for t in h.await.unwrap() {
            claimed_ids.push(t.task_id);
        }
    }
    if claimed_ids.len() != 8 {
        let states: Vec<Value> = sqlx::query_scalar(
            "SELECT jsonb_build_object('stage', t.stage, 'state', t.status, 'job', j.status,
             'delay_ms', EXTRACT(EPOCH FROM (t.run_after-now()))*1000,
             'profile', c.settings->>'stt_profile', 'revision', t.task_revision,
             'paused', j.is_paused, 'draining', j.draining) FROM stage_tasks t
             JOIN jobs j ON j.job_id=t.job_id LEFT JOIN config_versions c ON c.id=j.config_version_id",
        ).fetch_all(store.pool()).await.unwrap();
        panic!("claimed {claimed_ids:?}, expected {expected_ids:?}, states {states:?}");
    }
    let unique_claimed: std::collections::BTreeSet<u64> = claimed_ids.into_iter().collect();
    assert_eq!(unique_claimed, expected_ids);
}

#[tokio::test]
async fn pg_v2_orphan_gc_cancel_and_rate_limit_attempts() {
    let store = test_store().await;
    let dir = std::env::temp_dir().join(format!("pgrust-gc-{}", Uuid::new_v4().simple()));
    std::fs::create_dir_all(&dir).unwrap();
    let store = Arc::new(
        PgStore::from_pool(store.pool().clone())
            .with_artifact_root(&dir)
            .unwrap(),
    );

    let job_ok = unique("gc-ok");
    store
        .intake_local_job(CreateJobRequest {
            job_id: job_ok.clone(),
            source_url: "fixtures/ok.mp4".into(),
            title: "GC OK".into(),
            target_languages: vec!["vi".into()],
            num_chunks: 1,
            priority_boost: 0,
            workflow_mode: Some(control_plane::WorkflowMode::SubtitleOnly),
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

    let claimed = store
        .claim_tasks(control_plane::ClaimRequest {
            stt_profile: Default::default(),
            worker_id: "gc-w1".into(),
            node_id: "n1".into(),
            stages: vec![PipelineStage::JobInit],
            max_tasks: 1,
            lease_ttl_secs: 30,
        })
        .await
        .unwrap();
    let t = &claimed[0];
    let out_rel = t.payload["output_path"].as_str().unwrap();
    let out_abs = dir.join(out_rel);
    std::fs::create_dir_all(out_abs.parent().unwrap()).unwrap();
    std::fs::write(&out_abs, b"valid-mp4-bytes").unwrap();

    let orphan_abs = dir.join("attempts/999999/0/deadbeef/orphan.mp4");
    std::fs::create_dir_all(orphan_abs.parent().unwrap()).unwrap();
    std::fs::write(&orphan_abs, b"partial-orphan").unwrap();

    store
        .commit_task(control_plane::CommitRequest {
            task_id: t.task_id,
            lease_id: t.lease_id,
            fencing_token: t.fencing_token,
            worker_id: "gc-w1".into(),
            artifacts: json!({"kind": "source_probed", "duration_ms": 2000, "path": out_rel, "size_bytes": 15}),
            next_items: vec![],
            set_remaining_chunks: None,
            set_job_status: None,
        })
        .await
        .unwrap();

    let dry = store
        .gc_artifacts(control_plane::ArtifactGcRequest {
            grace_period_secs: 0,
            dry_run: true,
        })
        .await
        .unwrap();
    assert_eq!(dry.referenced_files, 1);
    assert_eq!(dry.deleted_files, 1);
    assert!(out_abs.exists() && orphan_abs.exists());

    let spared = store
        .gc_artifacts(control_plane::ArtifactGcRequest {
            grace_period_secs: 3600,
            dry_run: false,
        })
        .await
        .unwrap();
    assert_eq!(spared.deleted_files, 0);
    let swept = store
        .gc_artifacts(control_plane::ArtifactGcRequest {
            grace_period_secs: 0,
            dry_run: false,
        })
        .await
        .unwrap();
    assert_eq!(swept.deleted_files, 1);
    assert!(
        out_abs.exists(),
        "referenced artifact must NEVER be deleted"
    );
    assert!(!orphan_abs.exists(), "unreferenced orphan must be swept");

    let att_status: String =
        sqlx::query_scalar("SELECT status FROM task_attempts WHERE task_id = $1")
            .bind(t.task_id as i64)
            .fetch_one(store.pool())
            .await
            .unwrap();
    assert_eq!(att_status, "succeeded");

    let audio_task = store
        .claim_tasks(control_plane::ClaimRequest {
            stt_profile: Default::default(),
            worker_id: "gc-w2".into(),
            node_id: "n1".into(),
            stages: vec![PipelineStage::AudioChunk],
            max_tasks: 1,
            lease_ttl_secs: 30,
        })
        .await
        .unwrap()
        .remove(0);
    store
        .acquire_gpu(control_plane::GpuAcquireRequest {
            task_id: audio_task.task_id,
            lease_id: audio_task.lease_id,
            fencing_token: audio_task.fencing_token,
            worker_id: "gc-w2".into(),
            slot_kind: domain::SlotKind::Demucs,
            preferred_gpu: Some(0),
            lease_ttl_secs: Some(30),
        })
        .await
        .unwrap();
    let cancel_res = store
        .cancel_job(control_plane::CancelJobRequest {
            idempotency_key: unique("cancel"),
            job_id: job_ok.clone(),
            reason: "stop now".into(),
        })
        .await
        .unwrap();
    assert_eq!(cancel_res.action_type, "cancel");
    let held: i64 = sqlx::query_scalar("SELECT count(*) FROM nvenc_slots WHERE lease_id = $1")
        .bind(audio_task.lease_id)
        .fetch_one(store.pool())
        .await
        .unwrap();
    assert_eq!(held, 0);
    let late = store
        .commit_task(control_plane::CommitRequest {
            task_id: audio_task.task_id,
            lease_id: audio_task.lease_id,
            fencing_token: audio_task.fencing_token,
            worker_id: "gc-w2".into(),
            artifacts: json!({}),
            next_items: vec![],
            set_remaining_chunks: None,
            set_job_status: None,
        })
        .await;
    assert!(matches!(late, Err(StoreError::Conflict(_))));

    let _ = std::fs::remove_dir_all(&dir);
}

#[tokio::test]
async fn doctor_diagnoses_and_heals_orphans_and_stuck_jobs() {
    let store = test_store().await;
    let job_id = unique("doctor-stuck");
    store
        .create_job(CreateJobRequest {
            job_id: job_id.clone(),
            source_url: "https://example.com/doctor".into(),
            title: "doctor test".into(),
            target_languages: vec!["vi".into()],
            num_chunks: 1,
            priority_boost: 0,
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
    let tid = store
        .enqueue_task(EnqueueTaskRequest {
            job_id: job_id.clone(),
            stage: PipelineStage::Download,
            language: String::new(),
            chunk_index: None,
            segment_index: None,
            payload: json!({}),
        })
        .await
        .unwrap() as i64;
    sqlx::query("UPDATE jobs SET status = 'running', graph_v1 = false WHERE job_id = $1")
        .bind(&job_id)
        .execute(store.pool())
        .await
        .unwrap();
    sqlx::query("UPDATE stage_tasks SET status = 'done' WHERE id = $1")
        .bind(tid)
        .execute(store.pool())
        .await
        .unwrap();

    // Inject orphan open task_attempt (no matching stage_leases row).
    let orphan_lease = uuid::Uuid::new_v4();
    sqlx::query(
        "INSERT INTO task_attempts (task_id, lease_id, fencing_token, worker_id, status) \
         VALUES ($1, $2, 1, 'dead-w', 'leased')",
    )
    .bind(tid)
    .bind(orphan_lease)
    .execute(store.pool())
    .await
    .unwrap();

    // Inject expired profile_lease.
    let prof_id = unique("doc-prof");
    sqlx::query(
        "INSERT INTO browser_profiles (profile_id, name, platform) VALUES ($1, 'doc', 'youtube')",
    )
    .bind(&prof_id)
    .execute(store.pool())
    .await
    .unwrap();
    sqlx::query(
        "INSERT INTO profile_leases (profile_id, owner_worker_id, lease_id, fencing_token, expires_at) \
         VALUES ($1, 'dead-up', $2, 1, now() - interval '60 seconds')",
    )
    .bind(&prof_id)
    .bind(uuid::Uuid::new_v4())
    .execute(store.pool())
    .await
    .unwrap();

    // Read-only report must detect all 3 issues without mutating DB.
    let rep = store.doctor_report().await.unwrap();
    assert_eq!(rep["healthy"], json!(false));
    assert!(rep["orphan_attempts"].as_i64().unwrap() >= 1);
    assert!(rep["expired_profile_leases"].as_i64().unwrap() >= 1);
    assert!(rep["stuck_jobs"]
        .as_array()
        .unwrap()
        .iter()
        .any(|j| j["job_id"].as_str() == Some(job_id.as_str())));

    // Heal must fix all 3 and record audit action.
    let healed = store.doctor_heal(false, 3600, true).await.unwrap();
    assert!(healed["closed_orphan_attempts"].as_u64().unwrap() >= 1);
    assert!(healed["swept_profile_leases"].as_u64().unwrap() >= 1);
    assert!(healed["rescued_jobs"]
        .as_array()
        .unwrap()
        .iter()
        .any(|j| j.as_str() == Some(job_id.as_str())));

    let job_status: String = sqlx::query_scalar("SELECT status FROM jobs WHERE job_id = $1")
        .bind(&job_id)
        .fetch_one(store.pool())
        .await
        .unwrap();
    assert_eq!(job_status, "completed");

    let att_code: String =
        sqlx::query_scalar("SELECT error_code FROM task_attempts WHERE lease_id = $1")
            .bind(orphan_lease)
            .fetch_one(store.pool())
            .await
            .unwrap();
    assert_eq!(att_code, "orphan_attempt");

    let left_prof: i64 =
        sqlx::query_scalar("SELECT count(*) FROM profile_leases WHERE profile_id = $1")
            .bind(&prof_id)
            .fetch_one(store.pool())
            .await
            .unwrap();
    assert_eq!(left_prof, 0);

    sqlx::query("DELETE FROM browser_profiles WHERE profile_id = $1")
        .bind(&prof_id)
        .execute(store.pool())
        .await
        .unwrap();
}

#[path = "support/scheduler.rs"]
mod scheduler;
#[path = "support/profile_backlog.rs"]
mod profile_backlog;
