use super::{local_graph::send, *};

async fn fixture(size: i64) -> Arc<PgStore> {
    let store = test_store().await;
    sqlx::raw_sql("INSERT INTO jobs(job_id,source_url,status) VALUES
        ('a','src-a','running'), ('b','src-b','running');
        INSERT INTO worker_registry(worker_id,node_id,stages,report_boot,report_worker)
        VALUES ('batch','node',ARRAY['download','final_concat'],gen_random_uuid(),gen_random_uuid());")
        .execute(store.pool()).await.unwrap();
    sqlx::query("WITH tasks AS (
        INSERT INTO stage_tasks(id,job_id,stage,scope_type,item_key,status,fencing_token)
        SELECT n,'a','download','job',n::text,'leased',1 FROM generate_series(1::bigint,$1) n
        RETURNING id)
        INSERT INTO stage_leases(task_id,worker_id,node_id,boot_id,worker_boot_id,fencing_token,expires_at)
        SELECT id,worker_id,node_id,report_boot,report_worker,1,now()+interval '1 hour'
        FROM tasks CROSS JOIN worker_registry ORDER BY id DESC")
        .bind(size).execute(store.pool()).await.unwrap();
    store
}

fn assignment(id: i64, job: &str, stage: &str) -> Value {
    json!({"task_id":id,"job_id":job,"stage":stage})
}

async fn check(store: &Arc<PgStore>, expected: Vec<Value>, count: i64, online: bool) -> Value {
    let app = build_router(AppState::new(store.clone()));
    let (code, inventory) = send(&app, "GET", "/api/v2/workers", Value::Null).await;
    assert_eq!(code, StatusCode::OK);
    let status = store.scheduler_status("node", "default").await.unwrap();
    let worker = |rows: &Value| {
        rows.as_array()
            .unwrap()
            .iter()
            .find(|w| w["worker_id"] == "batch")
            .unwrap()
            .clone()
    };
    let row = worker(&inventory["data"]["workers"]);
    let scheduler = worker(&status["workers"]);
    assert_eq!(row["active_leases"], count);
    assert_eq!(scheduler["leased"], count);
    assert_eq!(scheduler["online"], online);
    assert_eq!(row["assignments"], Value::Array(expected));
    assert_eq!(scheduler["assignments"], row["assignments"]);
    assert_eq!(scheduler["admission"], row["admission"]);
    row
}

#[tokio::test]
async fn blocked_worker_without_leases_is_visible() {
    let store = test_store().await;
    sqlx::query(
        r#"INSERT INTO worker_registry(worker_id, node_id, stages, admission, admission_at)
           VALUES ('batch', 'node', ARRAY['download'], '{"state":"blocked"}'::jsonb, now())"#,
    )
    .execute(store.pool())
    .await
    .unwrap();
    let row = check(&store, vec![], 0, true).await;
    assert_eq!(row["admission"]["state"], "blocked");
    assert!(row["admission"]["observed_at_ms"].as_i64().unwrap() > 0);
}

#[tokio::test]
async fn raw_counts_include_previous_boot_but_exclude_another_node() {
    let store = fixture(3).await;
    sqlx::raw_sql(
        "UPDATE stage_leases SET node_id='old-node' WHERE task_id=1;
        UPDATE stage_leases SET boot_id=gen_random_uuid() WHERE task_id=2;",
    )
    .execute(store.pool())
    .await
    .unwrap();
    check(&store, vec![assignment(3, "a", "download")], 2, true).await;
}

#[tokio::test]
async fn mixed_assignments_exclude_expired_leases_and_restore_single_job_fields() {
    let store = fixture(3).await;
    sqlx::raw_sql(
        "UPDATE stage_tasks SET stage='final_concat' WHERE id=2;
        UPDATE stage_tasks SET job_id='b' WHERE id=3;",
    )
    .execute(store.pool())
    .await
    .unwrap();
    let mut expected = vec![
        assignment(1, "a", "download"),
        assignment(2, "a", "final_concat"),
        assignment(3, "b", "download"),
    ];
    for id in [3, 2, 1] {
        let row = check(&store, expected.clone(), id, true).await;
        if id == 1 {
            assert_eq!(row["current_job_id"], "a");
            assert_eq!(row["stage"], "download");
        } else {
            assert_eq!(row["current_job_id"], Value::Null);
            assert_eq!(row["stage"], Value::Null);
        }
        sqlx::query(
            "UPDATE stage_leases SET expires_at=now()-interval '1 minute' WHERE task_id=$1",
        )
        .bind(id)
        .execute(store.pool())
        .await
        .unwrap();
        expected.pop();
    }
    check(&store, vec![], 0, true).await;
}

#[tokio::test]
async fn boot_fences_hide_details_without_changing_unexpired_counts() {
    let store = fixture(3).await;
    sqlx::raw_sql(
        "UPDATE stage_leases SET boot_id=gen_random_uuid() WHERE task_id=1;
        UPDATE stage_leases SET worker_boot_id=gen_random_uuid() WHERE task_id=2;",
    )
    .execute(store.pool())
    .await
    .unwrap();
    check(&store, vec![assignment(3, "a", "download")], 3, true).await;
    for host in [false, true] {
        sqlx::query(
            "INSERT INTO retired_boot_ids(node_id,worker_id,boot_id)
            SELECT node_id, CASE WHEN $1 THEN '' ELSE worker_id END,
            CASE WHEN $1 THEN report_boot ELSE report_worker END FROM worker_registry",
        )
        .bind(host)
        .execute(store.pool())
        .await
        .unwrap();
        let row = check(&store, vec![], 3, false).await;
        assert_eq!(row["current_job_id"], Value::Null);
        assert_eq!(row["stage"], Value::Null);
        sqlx::query("DELETE FROM retired_boot_ids")
            .execute(store.pool())
            .await
            .unwrap();
    }
}

#[tokio::test]
async fn assignment_cap_preserves_total_and_checks_ambiguity_beyond_visible_tasks() {
    let store = fixture(65).await;
    sqlx::query("UPDATE stage_tasks SET job_id='b' WHERE id=65")
        .execute(store.pool())
        .await
        .unwrap();
    let expected = (1..=64).map(|id| assignment(id, "a", "download")).collect();
    let row = check(&store, expected, 65, true).await;
    assert_eq!(row["current_job_id"], Value::Null);
    assert_eq!(row["stage"], Value::Null);
}
