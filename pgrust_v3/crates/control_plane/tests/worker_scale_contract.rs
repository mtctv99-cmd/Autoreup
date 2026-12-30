//! Real PostgreSQL contracts for multiple logical nodes on one test machine.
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
    let schema = format!("scale_{}", Uuid::new_v4().simple());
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

async fn claim(app: &axum::Router, node: &str) -> ClaimResponse {
    let (status, value) = post(
        app,
        "/internal/workers/claim",
        json!({
            "worker_id":format!("worker-{node}"),"node_id":node,"stages":["translate"],
            "max_tasks":1,"lease_ttl_secs":30
        }),
    )
    .await;
    assert_eq!(status, StatusCode::OK, "{value}");
    serde_json::from_value(value).unwrap()
}

#[tokio::test(flavor = "multi_thread", worker_threads = 8)]
async fn concurrent_nodes_claim_unique_tasks_and_preserve_eligible_fifo() {
    let store = test_store().await;
    let app = build_router(AppState::new(store.clone()));
    // More older jobs than concurrent claims keeps eligible older capacity
    // available even when another request temporarily holds a job row lock.
    for index in 0..24 {
        let job = format!("job-{index:02}");
        sqlx::query("INSERT INTO jobs(job_id,source_url,status) VALUES($1,$1,'running')")
            .bind(&job)
            .execute(store.pool())
            .await
            .unwrap();
        sqlx::query("INSERT INTO stage_tasks(job_id,stage,scope_type,item_key) VALUES($1,'translate','chunk',$1)")
            .bind(&job).execute(store.pool()).await.unwrap();
    }
    let barrier = Arc::new(Barrier::new(8));
    let mut handles = Vec::new();
    for index in 0..8 {
        let app = app.clone();
        let barrier = barrier.clone();
        handles.push(tokio::spawn(async move {
            let node = format!("node-{index}");
            barrier.wait().await;
            (node.clone(), claim(&app, &node).await)
        }));
    }
    let mut task_ids = HashSet::new();
    let mut lease_ids = HashSet::new();
    for handle in handles {
        let (node, response) = handle.await.unwrap();
        assert_eq!(response.tasks.len(), 1);
        let task = &response.tasks[0];
        assert!(task_ids.insert(task.task_id), "duplicate task across nodes");
        assert!(
            lease_ids.insert(task.lease_id),
            "duplicate lease across nodes"
        );
        assert!(
            task.job_id.as_str() < "job-16",
            "later job bypassed available older jobs"
        );
        let persisted: (String, String) =
            sqlx::query_as("SELECT worker_id,node_id FROM stage_leases WHERE lease_id=$1")
                .bind(task.lease_id)
                .fetch_one(store.pool())
                .await
                .unwrap();
        assert_eq!(persisted, (format!("worker-{node}"), node));
    }
    let leased: i64 = sqlx::query_scalar("SELECT count(*) FROM stage_leases")
        .fetch_one(store.pool())
        .await
        .unwrap();
    assert_eq!(leased, 8);
    let later_pending: i64 = sqlx::query_scalar(
        "SELECT count(*) FROM stage_tasks WHERE job_id >= 'job-16' AND status='pending'",
    )
    .fetch_one(store.pool())
    .await
    .unwrap();
    assert_eq!(later_pending, 8);
    // A blocked older item leaves spare capacity immediately available.
    sqlx::query("UPDATE stage_tasks SET run_after=now()+interval '1 day' WHERE status='pending' AND job_id<'job-16'")
        .execute(store.pool()).await.unwrap();
    assert_eq!(claim(&app, "spare").await.tasks[0].job_id, "job-16");
    // Once older work becomes eligible again it regains FIFO position.
    sqlx::query("UPDATE stage_tasks SET run_after=now()-interval '1 second' WHERE status='pending' AND job_id<'job-16'")
        .execute(store.pool()).await.unwrap();
    assert!(claim(&app, "resumed").await.tasks[0].job_id.as_str() < "job-16");
}

#[tokio::test]
async fn lost_node_lease_is_reaped_and_stale_completion_cannot_modify_replacement() {
    let store = test_store().await;
    let app = build_router(AppState::new(store.clone()));
    sqlx::raw_sql("INSERT INTO jobs(job_id,source_url,status) VALUES('recover','source','running');
        INSERT INTO stage_tasks(job_id,stage,scope_type,item_key) VALUES('recover','translate','chunk','0');")
        .execute(store.pool()).await.unwrap();
    let old = claim(&app, "lost").await.tasks.remove(0);
    // Deterministic lost-heartbeat fixture. Registry age alone does not revoke
    // a lease. The reaper acts on the database lease expiry boundary.
    let aged = sqlx::query("UPDATE worker_registry SET last_seen_at=now()-interval '5 minutes' WHERE worker_id='worker-lost'")
        .execute(store.pool()).await.unwrap();
    assert_eq!(aged.rows_affected(), 1);
    let (status, result) = post(&app, "/internal/reaper/run", json!({})).await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(
        result["reaped"], 0,
        "registry age must not expire a live lease"
    );
    let retained: bool = sqlx::query_scalar("SELECT t.status='leased' FROM stage_leases l JOIN stage_tasks t ON t.id=l.task_id WHERE l.lease_id=$1")
        .bind(old.lease_id).fetch_one(store.pool()).await.unwrap();
    assert!(retained);
    sqlx::query("UPDATE stage_leases SET heartbeat_at=now()-interval '5 minutes',expires_at=now()-interval '1 second' WHERE lease_id=$1")
        .bind(old.lease_id).execute(store.pool()).await.unwrap();
    let (status, result) = post(&app, "/internal/reaper/run", json!({})).await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(result["reaped"], 1);
    let pending: bool = sqlx::query_scalar("SELECT status='pending' AND retry_count=1 AND run_after>now() FROM stage_tasks WHERE id=$1")
        .bind(old.task_id as i64).fetch_one(store.pool()).await.unwrap();
    assert!(pending);
    let stale = json!({"task_id":old.task_id,"lease_id":old.lease_id,"fencing_token":old.fencing_token,
        "worker_id":"worker-lost","artifacts":{"ok":true},"next_items":[]});
    assert_eq!(
        post(&app, "/internal/workers/complete", stale.clone())
            .await
            .0,
        StatusCode::CONFLICT
    );
    let (blocked, _) = post(
        &app,
        "/internal/workers/claim",
        json!({"worker_id":"worker-new","node_id":"new","stages":["translate"]}),
    )
    .await;
    assert_eq!(
        blocked,
        StatusCode::NO_CONTENT,
        "retry backoff must be respected"
    );
    sqlx::query("UPDATE stage_tasks SET run_after=now()-interval '1 second' WHERE id=$1")
        .bind(old.task_id as i64)
        .execute(store.pool())
        .await
        .unwrap();
    let new = claim(&app, "new").await.tasks.remove(0);
    assert_eq!(new.task_id, old.task_id);
    assert_ne!(new.lease_id, old.lease_id);
    assert!(new.fencing_token > old.fencing_token);
    assert_eq!(
        post(&app, "/internal/workers/complete", stale).await.0,
        StatusCode::CONFLICT
    );
    // Check lease identity and fencing separately using the current worker.
    for (lease_id, fencing_token) in [
        (new.lease_id, old.fencing_token),
        (old.lease_id, new.fencing_token),
    ] {
        let invalid = json!({"task_id":new.task_id,"lease_id":lease_id,"fencing_token":fencing_token,
            "worker_id":"worker-new","artifacts":{"ok":true},"next_items":[]});
        assert_eq!(
            post(&app, "/internal/workers/complete", invalid).await.0,
            StatusCode::CONFLICT
        );
    }
    let live: (Uuid, i64, String, String) = sqlx::query_as("SELECT l.lease_id,l.fencing_token,l.node_id,t.status FROM stage_leases l JOIN stage_tasks t ON t.id=l.task_id WHERE t.id=$1")
        .bind(new.task_id as i64).fetch_one(store.pool()).await.unwrap();
    assert_eq!(
        live,
        (
            new.lease_id,
            new.fencing_token as i64,
            "new".into(),
            "leased".into()
        )
    );
    let expired: i64 = sqlx::query_scalar("SELECT count(*) FROM task_attempts WHERE lease_id=$1 AND status='expired' AND error_code='lease_expired'")
        .bind(old.lease_id).fetch_one(store.pool()).await.unwrap();
    assert_eq!(expired, 1);
    let (status, result) = post(&app, "/internal/reaper/run", json!({})).await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(result["reaped"], 0);
}
