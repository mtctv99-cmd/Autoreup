use super::{local_graph::send, *};

#[tokio::test]
async fn idle_registry_survives_drain_without_claiming_or_renewing() {
    let store = test_store().await;
    let app = build_router(AppState::new(store.clone()));
    sqlx::raw_sql("INSERT INTO jobs(job_id,source_url,status) VALUES ('idle','src','running');
        INSERT INTO stage_tasks(job_id,stage,scope_type,item_key) VALUES ('idle','final_concat','job','idle');")
        .execute(store.pool()).await.unwrap();
    let worker = json!({"worker_id":"specialist","node_id":"node","stages":["final_concat","separate_audio"]});
    let register = "/internal/workers/register";
    for drain in [true, false] {
        let body =
            json!({"idempotency_key":unique("drain"),"drain":drain,"reason":"registry test"});
        assert_eq!(
            send(&app, "POST", "/agent/drain", body).await.0,
            StatusCode::OK
        );
        assert_eq!(
            send(&app, "POST", register, worker.clone()).await.0,
            StatusCode::NO_CONTENT
        );
        let workers = store.list_workers().await.unwrap();
        assert_eq!(workers.len(), 1);
        let fresh: bool = sqlx::query_scalar(
            "SELECT last_seen_at > now()-interval '90 seconds' FROM worker_registry WHERE worker_id='specialist'",
        ).fetch_one(store.pool()).await.unwrap();
        assert!(fresh);
        assert_eq!(workers[0].stages, ["final_concat", "separate_audio"]);
        assert_eq!(workers[0].active_leases, 0);
        sqlx::query("UPDATE worker_registry SET last_seen_at=now()-interval '5 minutes'")
            .execute(store.pool())
            .await
            .unwrap();
    }
    assert_eq!(
        send(&app, "POST", "/internal/workers/claim", worker.clone())
            .await
            .0,
        StatusCode::OK
    );
    let expiry = "SELECT expires_at::text FROM stage_leases WHERE worker_id='specialist'";
    let before: String = sqlx::query_scalar(expiry)
        .fetch_one(store.pool())
        .await
        .unwrap();
    assert_eq!(
        send(&app, "POST", register, worker).await.0,
        StatusCode::NO_CONTENT
    );
    let after: String = sqlx::query_scalar(expiry)
        .fetch_one(store.pool())
        .await
        .unwrap();
    assert_eq!(before, after);
    assert_eq!(store.list_workers().await.unwrap()[0].active_leases, 1);
}

#[tokio::test]
async fn admission_is_a_bounded_snapshot_independent_of_claim_liveness() {
    let store = test_store().await;
    let app = build_router(AppState::new(store.clone()));
    let path = "/internal/workers/register";
    let mut worker = json!({"worker_id":"mixed","node_id":"node","stages":["download","stt"],
        "admission":{"configured_stages":["download","stt"],"admitted_stages":["download"],
        "reasons":{"stt":"gpu_busy"}}});
    assert_eq!(
        send(&app, "POST", path, worker.clone()).await.0,
        StatusCode::NO_CONTENT
    );
    let status = store.scheduler_status("node", "default").await.unwrap();
    let current = &status["workers"][0]["admission"];
    assert_eq!(current["state"], "partial");
    assert!(current["observed_at_ms"].as_i64().unwrap() > 0);
    let (code, inventory) = send(&app, "GET", "/api/v2/workers", Value::Null).await;
    assert_eq!(code, StatusCode::OK);
    assert_eq!(&inventory["data"]["workers"][0]["admission"], current);
    for invalid in [
        json!({"stt":"arbitrary diagnostic"}),
        json!({"download":"gpu_busy"}),
        json!({}),
    ] {
        let mut bad = worker.clone();
        bad["admission"]["reasons"] = invalid;
        assert!(send(&app, "POST", path, bad).await.0.is_client_error());
    }
    let claim = json!({"worker_id":"mixed","node_id":"node","stages":["download"]});
    assert_eq!(
        send(&app, "POST", "/internal/workers/claim", claim).await.0,
        StatusCode::NO_CONTENT
    );
    let rows = store.list_workers().await.unwrap();
    assert_eq!(rows[0].stages, ["download", "stt"]);
    assert_eq!(&rows[0].admission, current);
    sqlx::query("UPDATE worker_registry SET admission_at=now()-interval '91 seconds'")
        .execute(store.pool())
        .await
        .unwrap();
    assert_eq!(
        store.list_workers().await.unwrap()[0].admission,
        json!({"state":"unknown"})
    );
    worker["admission"]["admitted_stages"] = json!(["download", "stt"]);
    worker["admission"]["reasons"] = json!({});
    assert_eq!(
        send(&app, "POST", path, worker.clone()).await.0,
        StatusCode::NO_CONTENT
    );
    let rows = store.list_workers().await.unwrap();
    assert_eq!(rows[0].admission["state"], "ready");
    assert_eq!(rows[0].admission["reasons"], json!({}));
    worker.as_object_mut().unwrap().remove("admission");
    assert_eq!(
        send(&app, "POST", path, worker).await.0,
        StatusCode::NO_CONTENT
    );
    assert_eq!(
        store.list_workers().await.unwrap()[0].admission,
        json!({"state":"unknown"})
    );
}

#[tokio::test]
async fn admission_is_fenced_by_worker_and_node_boot() {
    let store = test_store().await;
    let app = build_router(AppState::new(store.clone()));
    let path = "/internal/workers/register";
    let old = json!({"worker_id":"specialist","node_id":"node","stages":["stt"],
        "identity":{"boot_id":Uuid::new_v4(),"worker_boot_id":Uuid::new_v4()},
        "admission":{"configured_stages":["stt"],"admitted_stages":[],"reasons":{"stt":"gpu_lock"}}});
    assert_eq!(
        send(&app, "POST", path, old.clone()).await.0,
        StatusCode::NO_CONTENT
    );
    assert_eq!(
        store.list_workers().await.unwrap()[0].admission["state"],
        "blocked"
    );
    assert_eq!(
        send(&app, "POST", "/internal/workers/claim", old.clone())
            .await
            .0,
        StatusCode::NO_CONTENT
    );
    let mut next = old.clone();
    next["identity"]["worker_boot_id"] = json!(Uuid::new_v4());
    next.as_object_mut().unwrap().remove("admission");
    assert_eq!(
        send(&app, "POST", "/internal/workers/claim", next.clone())
            .await
            .0,
        StatusCode::NO_CONTENT
    );
    assert_eq!(
        send(&app, "POST", path, old.clone()).await.0,
        StatusCode::CONFLICT
    );
    assert_eq!(
        store.list_workers().await.unwrap()[0].admission,
        json!({"state":"unknown"})
    );
    next["admission"] = old["admission"].clone();
    assert_eq!(
        send(&app, "POST", path, next.clone()).await.0,
        StatusCode::NO_CONTENT
    );
    let other = json!({"worker_id":"other","node_id":"node","stages":["download"],
        "identity":{"boot_id":Uuid::new_v4(),"worker_boot_id":Uuid::new_v4()}});
    assert_eq!(
        send(&app, "POST", "/internal/workers/claim", other).await.0,
        StatusCode::NO_CONTENT
    );
    assert_eq!(send(&app, "POST", path, next).await.0, StatusCode::CONFLICT);
    assert!(store
        .list_workers()
        .await
        .unwrap()
        .iter()
        .all(|w| w.admission == json!({"state":"unknown"})));
}

fn guarded(name: &str, boot: Uuid) -> Value {
    json!({"worker_id":name,"node_id":"node","stages":["final_concat"],
        "identity":{"boot_id":boot,"worker_boot_id":Uuid::new_v4()},
        "admission":{"report_seq":1,"configured_stages":["final_concat"],"admitted_stages":[],"reasons":{"final_concat":"gpu_lock"}}})
}

#[tokio::test]
async fn reversed_reports_do_not_refresh_either_timestamp() {
    let store = test_store().await;
    let app = build_router(AppState::new(store.clone()));
    let path = "/internal/workers/register";
    let mut old = guarded("gpu", Uuid::new_v4());
    let mut new = old.clone();
    new["admission"]["report_seq"] = json!(2);
    new["admission"]["admitted_stages"] = json!(["final_concat"]);
    new["admission"]["reasons"] = json!({});
    assert_eq!(
        send(&app, "POST", path, new).await.0,
        StatusCode::NO_CONTENT
    );
    sqlx::query("UPDATE worker_registry SET last_seen_at=now()-interval '2 minutes', admission_at=now()-interval '2 minutes'").execute(store.pool()).await.unwrap();
    for seq in [1, 2] {
        old["admission"]["report_seq"] = json!(seq);
        assert_eq!(
            send(&app, "POST", path, old.clone()).await.0,
            StatusCode::NO_CONTENT
        );
    }
    let unchanged:bool=sqlx::query_scalar("SELECT admission->>'state'='ready' AND last_seen_at<now()-interval '90 seconds' AND admission_at<now()-interval '90 seconds' FROM worker_registry WHERE worker_id='gpu'").fetch_one(store.pool()).await.unwrap();
    assert!(unchanged);
}

#[tokio::test]
async fn unseen_registration_cannot_displace_active_claim() {
    let store = test_store().await;
    let app = build_router(AppState::new(store.clone()));
    sqlx::raw_sql("INSERT INTO jobs(job_id,source_url,status) VALUES ('idle','src','running');
        INSERT INTO stage_tasks(job_id,stage,scope_type,item_key) VALUES ('idle','final_concat','job','idle');").execute(store.pool()).await.unwrap();
    let boot = Uuid::new_v4();
    let mut b = guarded("gpu", boot);
    b.as_object_mut().unwrap().remove("admission");
    assert_eq!(
        send(&app, "POST", "/internal/workers/claim", b).await.0,
        StatusCode::OK
    );
    sqlx::query("UPDATE worker_registry SET last_seen_at=now()-interval '3 minutes'")
        .execute(store.pool())
        .await
        .unwrap();
    let query =
        "SELECT expires_at::text,boot_id,worker_boot_id FROM stage_leases WHERE worker_id='gpu'";
    let before: (String, Uuid, Uuid) = sqlx::query_as(query).fetch_one(store.pool()).await.unwrap();
    for a in [guarded("gpu", boot), guarded("gpu", Uuid::new_v4())] {
        assert_eq!(
            send(&app, "POST", "/internal/workers/register", a).await.0,
            StatusCode::SERVICE_UNAVAILABLE
        );
    }
    let after: (String, Uuid, Uuid) = sqlx::query_as(query).fetch_one(store.pool()).await.unwrap();
    assert_eq!(before, after);
    let current: Uuid = sqlx::query_scalar("SELECT boot_id FROM worker_nodes WHERE node_id='node'")
        .fetch_one(store.pool())
        .await
        .unwrap();
    assert_eq!(current, boot);
}

#[tokio::test]
async fn blocked_replacements_on_shared_node_are_passive_until_claim() {
    let store = test_store().await;
    let app = build_router(AppState::new(store.clone()));
    let old = Uuid::new_v4();
    let new = Uuid::new_v4();
    let path = "/internal/workers/register";
    for name in ["gpu1", "gpu2"] {
        assert_eq!(
            send(&app, "POST", "/internal/workers/claim", guarded(name, old))
                .await
                .0,
            StatusCode::NO_CONTENT
        );
        assert_eq!(
            send(&app, "POST", path, guarded(name, new)).await.0,
            StatusCode::SERVICE_UNAVAILABLE
        );
    }
    sqlx::query("UPDATE worker_registry SET last_seen_at=now()-interval '3 minutes'")
        .execute(store.pool())
        .await
        .unwrap();
    let first = guarded("gpu1", new);
    for report in [first.clone(), guarded("gpu2", new)] {
        assert_eq!(
            send(&app, "POST", path, report).await.0,
            StatusCode::NO_CONTENT
        );
    }
    let current: Uuid = sqlx::query_scalar("SELECT boot_id FROM worker_nodes WHERE node_id='node'")
        .fetch_one(store.pool())
        .await
        .unwrap();
    assert_eq!(current, old);
    assert_eq!(
        send(&app, "POST", "/internal/workers/claim", first).await.0,
        StatusCode::NO_CONTENT
    );
    let rows = store.list_workers().await.unwrap();
    assert_eq!(rows.len(), 2);
    assert!(rows.iter().all(|w| w.admission["state"] == "blocked"));
}

fn session_report(name: &str, session: Uuid, seq: i64) -> Value {
    json!({"worker_id":name,"node_id":"node","stages":["final_concat"],
        "admission":{"reporter_id":session,"report_seq":seq,"configured_stages":["final_concat"],
            "admitted_stages":["final_concat"],"reasons":{}}})
}

#[tokio::test]
async fn expired_session_cannot_be_replaced_during_a_live_lease() {
    let store = test_store().await;
    let app = build_router(AppState::new(store.clone()));
    sqlx::raw_sql("INSERT INTO jobs(job_id,source_url,status) VALUES ('idle','src','running');
        INSERT INTO stage_tasks(job_id,stage,scope_type,item_key) VALUES ('idle','final_concat','job','idle');")
        .execute(store.pool()).await.unwrap();
    let path = "/internal/workers/register";
    let owner = Uuid::new_v4();
    let other = session_report("cpu", Uuid::new_v4(), 1);
    assert_eq!(
        send(&app, "POST", path, session_report("cpu", owner, 1))
            .await
            .0,
        StatusCode::NO_CONTENT
    );
    let claim = json!({"worker_id":"cpu","node_id":"node","stages":["final_concat"]});
    assert_eq!(
        send(&app, "POST", "/internal/workers/claim", claim).await.0,
        StatusCode::OK
    );
    assert_eq!(
        send(&app, "POST", path, session_report("cpu", owner, 2))
            .await
            .0,
        StatusCode::NO_CONTENT
    );
    sqlx::query(
        "UPDATE worker_registry SET admission_at=now()-interval '3 minutes' WHERE worker_id='cpu'",
    )
    .execute(store.pool())
    .await
    .unwrap();
    assert_eq!(
        send(&app, "POST", path, other.clone()).await.0,
        StatusCode::SERVICE_UNAVAILABLE
    );
    let current: Uuid =
        sqlx::query_scalar("SELECT reporter_id FROM worker_registry WHERE worker_id='cpu'")
            .fetch_one(store.pool())
            .await
            .unwrap();
    assert_eq!(current, owner);
    assert_eq!(
        store.list_workers().await.unwrap()[0].admission["state"],
        "unknown"
    );
    sqlx::query(
        "UPDATE stage_leases SET expires_at=now()-interval '1 second' WHERE worker_id='cpu'",
    )
    .execute(store.pool())
    .await
    .unwrap();
    assert_eq!(
        send(&app, "POST", path, other).await.0,
        StatusCode::NO_CONTENT
    );
    assert_eq!(
        store.list_workers().await.unwrap()[0].admission["state"],
        "ready"
    );
}

#[tokio::test]
async fn first_identified_claim_invalidates_identityless_siblings() {
    let store = test_store().await;
    let app = build_router(AppState::new(store.clone()));
    let path = "/internal/workers/register";
    for name in ["cpu1", "cpu2"] {
        assert_eq!(
            send(&app, "POST", path, session_report(name, Uuid::new_v4(), 1))
                .await
                .0,
            StatusCode::NO_CONTENT
        );
    }
    let rows = store.list_workers().await.unwrap();
    assert_eq!(rows.len(), 2);
    assert!(rows.iter().all(|w| w.admission["state"] == "ready"));
    assert_eq!(
        send(
            &app,
            "POST",
            "/internal/workers/claim",
            guarded("cpu1", Uuid::new_v4())
        )
        .await
        .0,
        StatusCode::NO_CONTENT
    );
    let rows = store.list_workers().await.unwrap();
    assert_eq!(rows.len(), 2);
    assert!(rows.iter().all(|w| w.admission["state"] == "unknown"));
    assert_eq!(
        send(
            &app,
            "POST",
            path,
            session_report("cpu2", Uuid::new_v4(), 1)
        )
        .await
        .0,
        StatusCode::CONFLICT
    );
}

#[tokio::test]
async fn first_boot_waits_for_in_flight_identityless_registration() {
    let store = test_store().await;
    let app = build_router(AppState::new(store.clone()));
    let path = "/internal/workers/register";
    let session = Uuid::new_v4();
    let node = Uuid::new_v4().to_string();
    let report = |seq| {
        let mut body = session_report("cpu", session, seq);
        body["node_id"] = json!(node);
        body
    };
    let mut boot = guarded("other", Uuid::new_v4());
    boot["node_id"] = json!(node);
    assert_eq!(
        send(&app, "POST", path, report(1)).await.0,
        StatusCode::NO_CONTENT
    );
    assert_eq!(
        store.list_workers().await.unwrap()[0].admission["state"],
        "ready"
    );

    // Pause the refresh after its missing-node check, before writing admission.
    let mut gate = store.pool().begin().await.unwrap();
    sqlx::query("SELECT 1 FROM worker_registry WHERE worker_id='cpu' FOR UPDATE")
        .fetch_one(&mut *gate)
        .await
        .unwrap();
    let refresh = send(&app, "POST", path, report(2));
    let claim = async {
        let reader = loop {
            if let Some(pid) = sqlx::query_scalar::<_, i32>(
                "SELECT pid FROM pg_locks WHERE relation='worker_registry'::regclass AND pg_backend_pid()=ANY(pg_blocking_pids(pid)) LIMIT 1",
            ).fetch_optional(&mut *gate).await.unwrap() {
                break pid;
            }
            tokio::time::sleep(Duration::from_millis(10)).await;
        };
        let release = async {
            // The boot writer must wait on the reader, before touching siblings.
            while !sqlx::query_scalar::<_, bool>(
                "SELECT EXISTS(SELECT FROM pg_locks WHERE locktype='advisory' AND mode='ExclusiveLock' AND NOT granted AND $1=ANY(pg_blocking_pids(pid)))",
            ).bind(reader).fetch_one(&mut *gate).await.unwrap() {
                tokio::time::sleep(Duration::from_millis(10)).await;
            }
            gate.commit().await.unwrap();
        };
        let (response, ()) =
            tokio::join!(send(&app, "POST", "/internal/workers/claim", boot), release);
        response
    };
    let (registered, claimed) = tokio::time::timeout(Duration::from_secs(15), async {
        tokio::join!(refresh, claim)
    })
    .await
    .expect("first boot must contend with registration and then complete");
    assert_eq!(registered.0, StatusCode::NO_CONTENT);
    assert_eq!(claimed.0, StatusCode::NO_CONTENT);
    let rows = store.list_workers().await.unwrap();
    assert_eq!(rows.len(), 2);
    assert!(rows.iter().all(|w| w.admission["state"] == "unknown"));
    assert_eq!(
        send(&app, "POST", path, report(3)).await.0,
        StatusCode::CONFLICT
    );
}
