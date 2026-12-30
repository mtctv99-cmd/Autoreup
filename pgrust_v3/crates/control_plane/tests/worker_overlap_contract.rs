//! Real PostgreSQL contracts for five logical workers on one isolated node.
//! A missing disposable database fails this gate instead of skipping it.

use axum::{
    body::Body,
    http::{Request, StatusCode},
};
use control_plane::{build_router, AppState, ClaimResponse, PgStore};
use serde_json::{json, Value};
use sqlx::postgres::{PgConnectOptions, PgPoolOptions};
use std::{collections::HashSet, str::FromStr, sync::Arc};
use tokio::sync::Barrier;
use tower::ServiceExt;
use uuid::Uuid;

async fn test_store() -> Arc<PgStore> {
    let url = std::env::var("PGRUST_TEST_DATABASE_URL")
        .expect("set PGRUST_TEST_DATABASE_URL to disposable loopback pgrust_v3");
    let options = PgConnectOptions::from_str(&url).expect("valid test DSN");
    assert_eq!(options.get_host(), "127.0.0.1");
    assert_eq!(options.get_database(), Some("pgrust_v3"));
    let admin = PgPoolOptions::new()
        .connect_with(options.clone())
        .await
        .unwrap();
    let database: String = sqlx::query_scalar("SELECT current_database()")
        .fetch_one(&admin)
        .await
        .unwrap();
    assert_eq!(database, "pgrust_v3");
    let schema = format!("overlap_{}", Uuid::new_v4().simple());
    sqlx::query(&format!("CREATE SCHEMA {schema}"))
        .execute(&admin)
        .await
        .unwrap();
    admin.close().await;
    // No public fallback: every pooled connection uses only this UUID schema.
    let pool = PgPoolOptions::new()
        .max_connections(16)
        .connect_with(options.options([("search_path", schema.clone())]))
        .await
        .unwrap();
    let actual: String = sqlx::query_scalar("SELECT current_schema()")
        .fetch_one(&pool)
        .await
        .unwrap();
    assert_eq!(actual, schema);
    use control_plane::store::postgres::migrations::{
        run_migrations, CURRENT_SCHEMA_VERSION, MIGRATIONS,
    };
    assert_eq!(run_migrations(&pool).await.unwrap(), CURRENT_SCHEMA_VERSION);
    let count: i64 = sqlx::query_scalar("SELECT count(*) FROM schema_migrations")
        .fetch_one(&pool)
        .await
        .unwrap();
    assert_eq!(count, MIGRATIONS.len() as i64);
    let namespace: String = sqlx::query_scalar("SELECT n.nspname FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace WHERE c.oid='stage_tasks'::regclass")
        .fetch_one(&pool).await.unwrap();
    assert_eq!(namespace, schema);
    eprintln!("disposable database={database} schema={schema} migrations={count}");
    Arc::new(PgStore::from_pool(pool))
}

async fn post(app: &axum::Router, uri: &str, body: Value) -> (StatusCode, Value) {
    let response = app
        .clone()
        .oneshot(
            Request::builder()
                .method("POST")
                .uri(uri)
                .header("content-type", "application/json")
                .body(Body::from(body.to_string()))
                .unwrap(),
        )
        .await
        .unwrap();
    let status = response.status();
    let bytes = axum::body::to_bytes(response.into_body(), usize::MAX)
        .await
        .unwrap();
    let value = if bytes.is_empty() {
        Value::Null
    } else {
        serde_json::from_slice(&bytes).unwrap()
    };
    (status, value)
}

async fn claim(app: &axum::Router, role: &str, stages: &[&str]) -> ClaimResponse {
    let (status, value) = post(app, "/internal/workers/claim", json!({
        "worker_id":role,"node_id":"isolated-host","stages":stages,"max_tasks":1,"lease_ttl_secs":120
    })).await;
    assert_eq!(status, StatusCode::OK, "{value}");
    let response: ClaimResponse = serde_json::from_value(value).unwrap();
    assert_eq!(response.tasks.len(), 1);
    response
}

#[tokio::test(flavor = "multi_thread", worker_threads = 5)]
async fn fixed_five_roles_overlap_and_retry_keeps_original_priority() {
    let store = test_store().await;
    let app = build_router(AppState::new(store.clone()));
    // Explicit scheduler fixtures, with no media, platform or production access.
    for (job, stage) in [
        ("a", "stt"),
        ("b", "stt"),
        ("c", "stt"),
        ("cpu", "translate"),
        ("render", "overlay_chunk"),
        ("clean", "clean_chunk"),
        ("download", "download"),
    ] {
        sqlx::query("INSERT INTO jobs(job_id,source_url,status) VALUES($1,$1,'running')")
            .bind(job)
            .execute(store.pool())
            .await
            .unwrap();
        sqlx::query(
            "INSERT INTO stage_tasks(job_id,stage,scope_type,item_key) VALUES($1,$2,'chunk',$1)",
        )
        .bind(job)
        .bind(stage)
        .execute(store.pool())
        .await
        .unwrap();
    }
    let original_sequence: i64 = sqlx::query_scalar("SELECT enqueue_seq FROM jobs WHERE job_id='a'")
        .fetch_one(store.pool())
        .await
        .unwrap();
    let first = claim(&app, "stt", &["stt"]).await.tasks.remove(0);
    assert_eq!(first.job_id, "a");
    let (status, value) = post(&app, "/internal/workers/fail", json!({"task_id":first.task_id,"lease_id":first.lease_id,"fencing_token":first.fencing_token,"error_kind":"transient","error_code":"isolated_retry"})).await;
    assert_eq!(status, StatusCode::OK, "{value}");
    let backoff: bool = sqlx::query_scalar("SELECT status='pending' AND run_after>now() AND retry_count=1 FROM stage_tasks WHERE id=$1").bind(first.task_id as i64).fetch_one(store.pool()).await.unwrap();
    assert!(backoff);
    let roles: [(&str, &[&str]); 5] = [
        ("stt", &["stt"]),
        (
            "cpu",
            &[
                "job_init",
                "metadata",
                "audio_chunk",
                "translate",
                "tts",
                "thumbnail",
            ],
        ),
        ("render", &["watermark", "overlay_chunk", "final_concat"]),
        ("clean", &["clean_chunk", "separate_audio"]),
        ("download", &["download"]),
    ];
    let barrier = Arc::new(Barrier::new(5));
    let mut handles = Vec::new();
    for (role, stages) in roles {
        let app = app.clone();
        let barrier = barrier.clone();
        handles.push(tokio::spawn(async move {
            barrier.wait().await;
            (role, claim(&app, role, stages).await)
        }));
    }
    let mut task_ids = HashSet::new();
    let mut stt = None;
    for handle in handles {
        let (role, response) = handle.await.unwrap();
        let task = response.tasks.into_iter().next().unwrap();
        assert!(task_ids.insert(task.task_id));
        if role == "stt" {
            assert_eq!(task.job_id, "b", "B runs while A is in backoff");
            stt = Some(task);
        }
    }
    let active: i64 = sqlx::query_scalar("SELECT count(*) FROM stage_leases")
        .fetch_one(store.pool())
        .await
        .unwrap();
    assert_eq!(active, 5, "all five role leases overlap");
    let b = stt.unwrap();
    let (status,value) = post(&app, "/internal/workers/complete",json!({"task_id":b.task_id,"lease_id":b.lease_id,"fencing_token":b.fencing_token,"worker_id":"stt","artifacts":{},"next_items":[]})).await;
    assert_eq!(status, StatusCode::OK, "{value}");
    // Advance only the disposable fixture's retry clock, without waiting.
    sqlx::query("UPDATE stage_tasks SET run_after=now()-interval '1 second' WHERE id=$1")
        .bind(first.task_id as i64)
        .execute(store.pool())
        .await
        .unwrap();
    let resumed = claim(&app, "stt", &["stt"]).await.tasks.remove(0);
    assert_eq!(
        resumed.task_id, first.task_id,
        "retry A retains priority ahead of C"
    );
    assert_ne!(resumed.lease_id, first.lease_id);
    assert!(resumed.fencing_token > first.fencing_token);
    let retained: i64 = sqlx::query_scalar("SELECT enqueue_seq FROM jobs WHERE job_id='a'")
        .fetch_one(store.pool())
        .await
        .unwrap();
    assert_eq!(retained, original_sequence);
    let active: i64 = sqlx::query_scalar("SELECT count(*) FROM stage_leases")
        .fetch_one(store.pool())
        .await
        .unwrap();
    assert_eq!(
        active, 5,
        "STT rolls forward while other four roles retain leases"
    );
    let c_pending: bool =
        sqlx::query_scalar("SELECT status='pending' FROM stage_tasks WHERE job_id='c'")
            .fetch_one(store.pool())
            .await
            .unwrap();
    assert!(c_pending);
    eprintln!("fixed5 concurrent role leases=5; B during A backoff; B complete; retry A before C; original sequence retained");
}
