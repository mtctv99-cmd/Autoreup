use super::{
    local_graph::{self, claim, intake, send},
    *,
};

async fn exec(store: &PgStore, sql: &str) {
    sqlx::raw_sql(sql).execute(store.pool()).await.unwrap();
}

#[tokio::test]
async fn fifo_resume_keeps_capacity() {
    let store = test_store().await;
    let cfg = domain::BackpressureConfig {
        max_active_jobs: 1,
        ..Default::default()
    };
    let app = build_router(AppState::new(Arc::new(
        PgStore::from_pool(store.pool().clone()).with_backpressure(cfg),
    )));
    local_graph::fifo_resume(&app).await;
}

#[tokio::test]
async fn older_retry_regains_fifo_position_without_preempting_spare_work() {
    let store = test_store().await;
    let app = build_router(AppState::new(store.clone()));
    exec(
        &store,
        "INSERT INTO jobs(job_id,source_url,status) VALUES
        ('old','one','running'),('spare','two','running'),('later','three','running');
        INSERT INTO stage_tasks(job_id,stage,scope_type,item_key)
        SELECT job_id,'translate','chunk',job_id FROM jobs;",
    )
    .await;
    let original: i64 = sqlx::query_scalar("SELECT enqueue_seq FROM jobs WHERE job_id='old'")
        .fetch_one(store.pool())
        .await
        .unwrap();
    let old = claim(&app, &["translate"], 1).await.remove(0);
    assert_eq!(old.job_id, "old");
    assert_eq!(
        send(
            &app,
            "POST",
            "/internal/workers/fail",
            json!({
                "task_id":old.task_id,"lease_id":old.lease_id,"fencing_token":old.fencing_token,
                "error_kind":"transient","error_code":"test_retry"
            })
        )
        .await
        .0,
        StatusCode::OK
    );
    let delayed: bool = sqlx::query_scalar("SELECT status='pending' AND retry_count=1 AND run_after>now() FROM stage_tasks WHERE job_id='old'")
        .fetch_one(store.pool()).await.unwrap();
    assert!(delayed);
    let spare = claim(&app, &["translate"], 1).await.remove(0);
    assert_eq!(
        spare.job_id, "spare",
        "a future retry must leave eligible spare work claimable"
    );
    // Advance database eligibility deterministically without sleeping through backoff.
    exec(
        &store,
        "UPDATE stage_tasks SET run_after=now()-interval '1 second' WHERE job_id='old'",
    )
    .await;
    let next = claim(&app, &["translate"], 2).await;
    assert_eq!(
        next.iter().map(|t| t.job_id.as_str()).collect::<Vec<_>>(),
        ["old", "later"]
    );
    assert_eq!(next[0].task_id, old.task_id);
    assert!(next[0].fencing_token > old.fencing_token);
    let sequence: i64 = sqlx::query_scalar("SELECT enqueue_seq FROM jobs WHERE job_id='old'")
        .fetch_one(store.pool())
        .await
        .unwrap();
    assert_eq!(sequence, original);
    let lease: uuid::Uuid =
        sqlx::query_scalar("SELECT lease_id FROM stage_leases WHERE task_id=$1")
            .bind(i64::try_from(spare.task_id).unwrap())
            .fetch_one(store.pool())
            .await
            .unwrap();
    assert_eq!(
        lease, spare.lease_id,
        "older eligible retry must preserve already leased work"
    );
}

#[tokio::test]
async fn fifo_refills_past_locked_page_and_busy_short_film() {
    let store = test_store().await;
    let app = build_router(AppState::new(store.clone()));
    exec(&store, "INSERT INTO series(series_key,content_type) VALUES ('sf','short_film');
        INSERT INTO jobs(job_id,source_url,series_key,episode_number,status) VALUES
        ('a','a','sf',1,'running'), ('b','b','sf',2,'running'), ('c','c',NULL,NULL,'running');
        INSERT INTO stage_tasks(job_id,stage,scope_type,item_key) SELECT job_id,'final_concat','job',job_id FROM jobs;").await;
    let batch = claim(&app, &["final_concat"], 2).await;
    assert_eq!(
        batch.iter().map(|t| t.job_id.as_str()).collect::<Vec<_>>(),
        ["a", "c"]
    );
    exec(&store,"INSERT INTO stage_tasks(job_id,stage,scope_type,item_key) SELECT 'b','tts','chunk',i::text FROM generate_series(1,20) i;
        INSERT INTO stage_tasks(job_id,stage,scope_type,item_key) VALUES ('c','tts','chunk','next');").await;
    let mut tx = store.pool().begin().await.unwrap();
    sqlx::query("SELECT job_id FROM jobs WHERE job_id='b' FOR UPDATE")
        .execute(&mut *tx)
        .await
        .unwrap();
    assert_eq!(claim(&app, &["tts"], 1).await[0].job_id, "c");
    tx.rollback().await.unwrap();
    assert_eq!(claim(&app, &["tts"], 1).await[0].job_id, "b");
}

#[tokio::test]
async fn overload_ignores_ineligible_work_and_protects_overlay_producers() {
    let store = test_store().await;
    let app = build_router(AppState::new(store.clone()));
    exec(&store,"INSERT INTO jobs(job_id,source_url,status,graph_v1,workflow_mode,config_version_id) VALUES
        ('stt','one','running',true,'subtitle_only',1),('translate','two','running',true,'subtitle_translated',1),
        ('original','three','running',true,'original_vocals',1),('tts','four','running',true,'tts_dubbed',1),('backlog','five','running',true,'tts_dubbed',1);
        INSERT INTO stage_tasks(job_id,stage,scope_type,item_key) SELECT job_id,CASE WHEN job_id='original' THEN 'translate' ELSE job_id END,'chunk',job_id FROM jobs WHERE job_id<>'backlog';
        INSERT INTO stage_tasks(job_id,stage,scope_type,item_key) SELECT 'backlog','overlay_chunk','chunk',i::text FROM generate_series(1,200) i;").await;
    let stages = ["tts", "stt", "translate"];
    assert!(claim(&app, &stages, 4).await.is_empty());
    exec(
        &store,
        "UPDATE stage_tasks SET run_after=now()+interval '1 day' WHERE item_key='1'",
    )
    .await;
    assert_eq!(claim(&app, &stages, 1).await[0].job_id, "stt");
    exec(&store,"UPDATE stage_tasks SET run_after=now(); INSERT INTO task_dependencies(task_id,depends_on_task_id) SELECT t.id,d.id FROM stage_tasks t,stage_tasks d WHERE t.item_key='1' AND d.item_key='tts';").await;
    assert_eq!(claim(&app, &stages, 1).await[0].job_id, "translate");
    exec(&store,"UPDATE task_dependencies SET satisfied=true; INSERT INTO config_versions(settings) VALUES ('{\"stt_profile\":\"mock\"}'); UPDATE jobs SET config_version_id=2 WHERE job_id='backlog';").await;
    assert_eq!(claim(&app, &stages, 1).await[0].job_id, "original");
    exec(
        &store,
        "UPDATE jobs SET config_version_id=1,is_paused=true WHERE job_id='backlog'",
    )
    .await;
    assert_eq!(
        claim(&app, &["tts", "overlay_chunk"], 1).await[0].job_id,
        "tts"
    );
    exec(
        &store,
        "UPDATE jobs SET is_paused=false WHERE job_id='backlog'",
    )
    .await;
    assert_eq!(
        claim(&app, &["overlay_chunk"], 1).await[0].job_id,
        "backlog"
    );
}

#[tokio::test]
async fn tts_hysteresis_and_fifo_compatible_work() {
    let store = test_store().await;
    let app = build_router(AppState::new(store.clone()));
    exec(&store,"INSERT INTO jobs(job_id,source_url,status) VALUES ('old','one','running'),('new','two','running');
        INSERT INTO stage_tasks(job_id,stage,scope_type,item_key) VALUES ('old','translate','chunk','x'),('old','translate','chunk','y'),('new','final_concat','job','z');
        INSERT INTO stage_tasks(job_id,stage,scope_type,item_key) SELECT 'new','tts','chunk',i::text FROM generate_series(1,500) i;").await;
    assert!(claim(&app, &["translate"], 1).await.is_empty());
    assert_eq!(claim(&app, &["tts"], 150).await.len(), 150);
    assert!(claim(&app, &["translate"], 1).await.is_empty());
    assert_eq!(claim(&app, &["tts"], 1).await.len(), 1);
    let batch = claim(&app, &["translate", "final_concat"], 3).await;
    assert_eq!(
        batch.iter().map(|t| t.job_id.as_str()).collect::<Vec<_>>(),
        ["old", "old", "new"]
    );
}

#[tokio::test]
async fn concurrent_manual_urls_keep_input_order_and_replay_keeps_position() {
    let store = test_store().await;
    let app = build_router(AppState::new(store.clone()));
    let url = "https://www.bilibili.com/video/BV1xx411c7mD";
    let one = format!("{url}?p=2");
    let two = format!("{url}?p=1");
    let manual = send(
        &app,
        "POST",
        "/api/v2/short-films",
        json!({"urls":[one,one,two],"workflow_mode":"subtitle_only"}),
    );
    let (result, _) = tokio::join!(manual, intake(&app, "direct", 1, &["vi"]));
    assert_eq!(result.0, StatusCode::OK, "{}", result.1);
    let rows = sqlx::query_as::<_, (String, i64)>(
        "SELECT source_url,enqueue_seq FROM jobs WHERE series_key IS NOT NULL ORDER BY enqueue_seq",
    )
    .fetch_all(store.pool())
    .await
    .unwrap();
    assert_eq!(rows.len(), 2);
    assert_eq!(rows[0].0, one);
    assert_eq!(rows[1].0, two);
    assert_eq!(rows[1].1, rows[0].1 + 1);
    let order = || {
        sqlx::query_scalar::<_, i64>("SELECT enqueue_seq FROM jobs WHERE job_id='direct'")
            .fetch_one(store.pool())
    };
    let before = order().await.unwrap();
    intake(&app, "direct", 1, &["vi"]).await;
    assert_eq!(order().await.unwrap(), before);
    intake(&app, "discovered", 1, &["vi"]).await;
    assert_eq!(
        store
            .list_jobs_progress()
            .await
            .unwrap()
            .last()
            .unwrap()
            .job_id,
        "discovered"
    );
}

#[tokio::test]
async fn scheduler_status_scale_auth_and_disk_drain() {
    let store = test_store().await;
    let app = build_router(AppState::new(store.clone()));
    exec(&store,"INSERT INTO worker_nodes(node_id,free_disk_mb) VALUES ('small',100);
        INSERT INTO jobs(job_id,source_url,status) VALUES ('one','url','running');
        INSERT INTO stage_tasks(job_id,stage,scope_type,item_key) VALUES ('one','download','job','x'),('one','overlay_chunk','chunk','y');").await;
    let (code, view) = send(
        &app,
        "GET",
        "/api/v2/worker-pool/status?node_id=small",
        Value::Null,
    )
    .await;
    assert_eq!(code, StatusCode::OK, "{view}");
    assert_eq!(view["low_disk"], true);
    let queue = |s: &str| {
        view["queues"]
            .as_array()
            .unwrap()
            .iter()
            .find(|q| q["stage"] == s)
            .unwrap()
    };
    assert_eq!(queue("download")["runnable"], 0);
    assert_eq!(queue("overlay_chunk")["runnable"], 1);
    let (code, batch)=send(&app,"POST","/internal/workers/claim",json!({"node_id":"small","worker_id":"w","stages":["download","overlay_chunk"],"max_tasks":2})).await;
    assert_eq!(code, StatusCode::OK, "{batch}");
    assert_eq!(batch["tasks"].as_array().unwrap().len(), 1);
    assert_eq!(batch["tasks"][0]["stage"], "overlay_chunk");
    let (code, result) = send(
        &app,
        "POST",
        "/api/v2/workers/render/scale",
        json!({"desired_scale":2}),
    )
    .await;
    assert_eq!(code, StatusCode::OK, "{result}");
    let (code, result) = send(
        &app,
        "PUT",
        "/api/scheduler/scale",
        json!({"stage":"render","desired":-1}),
    )
    .await;
    assert_eq!(code, StatusCode::OK, "{result}");
    assert_eq!(result["revision"], 2);
    assert_eq!(
        send(
            &app,
            "PUT",
            "/api/scheduler/scale",
            json!({"stage":"mixed","desired":65})
        )
        .await
        .0,
        StatusCode::BAD_REQUEST
    );
    let token = "a".repeat(64);
    let app = build_router(
        AppState::new(store)
            .with_tokens(control_plane::http::ApiTokens::new(&"b".repeat(64), &token).unwrap()),
    );
    for (path, expected) in [
        ("/api/v2/worker-pool/status", StatusCode::OK),
        ("/api/scheduler/status", StatusCode::FORBIDDEN),
        ("/api/scheduler/scale", StatusCode::FORBIDDEN),
    ] {
        let request = Request::builder()
            .uri(path)
            .header("authorization", format!("Bearer {token}"))
            .body(Body::empty())
            .unwrap();
        let response = app.clone().oneshot(request).await.unwrap();
        assert_eq!(response.status(), expected);
        if expected == StatusCode::OK {
            let data: Value = serde_json::from_slice(
                &axum::body::to_bytes(response.into_body(), usize::MAX)
                    .await
                    .unwrap(),
            )
            .unwrap();
            assert_eq!(data["scale"][0]["desired"], -1);
            assert_eq!(data["workers"][0]["leased"], 1);
        }
    }
}

#[tokio::test]
async fn hundred_videos_keep_fifo_across_worker_batches() {
    let store = test_store().await;
    exec(&store, "INSERT INTO jobs(job_id,source_url,priority_boost) SELECT seed.i::text,'x',seed.i FROM generate_series(1,100) AS seed(i) ORDER BY seed.i;
        INSERT INTO stage_tasks(job_id,stage,scope_type,item_key) SELECT job_id,'job_init','job',job_id FROM jobs ORDER BY enqueue_seq DESC;").await;
    let app = build_router(AppState::new(store.clone()));
    let mut ids = Vec::new();
    while ids.len() < 100 {
        let batch = claim(&app, &["job_init"], 16).await;
        assert_eq!(batch.len(), (100 - ids.len()).min(16));
        assert!(claim(&app, &["job_init"], 1).await.is_empty());
        ids.extend(
            batch
                .into_iter()
                .map(|task| task.job_id.parse::<usize>().unwrap()),
        );
        exec(&store, "DELETE FROM stage_leases; UPDATE stage_tasks SET status='completed' WHERE status='leased'; UPDATE jobs SET status='completed' WHERE status='running';").await;
    }
    assert_eq!(ids, (1..=100).collect::<Vec<_>>());
}
