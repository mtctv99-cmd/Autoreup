use control_plane::{ControlPlaneStore, CreateJobRequest, PgStore};
use domain::PipelineStage;
use serde_json::json;
use std::sync::Arc;
use uuid::Uuid;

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

#[tokio::test]
async fn trusted_volume_recovery_and_exclusions() {
    let store = test_store().await;
    let dir = std::env::temp_dir().join(format!("pgrust-gc-{}", Uuid::new_v4().simple()));
    std::fs::create_dir_all(&dir).unwrap();
    let store = Arc::new(
        PgStore::from_pool(store.pool().clone())
            .with_artifact_root(&dir)
            .unwrap(),
    );

    let job_ok = Uuid::new_v4().simple().to_string();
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

    assert_eq!(
        store.artifact_integrity(true).await.unwrap()["status"],
        "disabled"
    );
    let volume = Uuid::new_v4();
    let store = store
        .as_ref()
        .clone()
        .with_artifact_recovery(volume, Some(dir.clone()));
    assert_eq!(
        store.artifact_integrity(true).await.unwrap()["status"],
        "mount_mismatch"
    );
    let claim = control_plane::ClaimRequest {
        stt_profile: Default::default(),
        worker_id: "guard".into(),
        node_id: "n1".into(),
        stages: vec![PipelineStage::JobInit],
        max_tasks: 1,
        lease_ttl_secs: 30,
    };
    assert!(matches!(store.claim_tasks(claim.clone()).await, Err(control_plane::StoreError::Conflict(_))));
    std::fs::write(dir.join(".pgrust-volume-id"), Uuid::new_v4().to_string()).unwrap();
    assert!(matches!(store.claim_tasks(claim.clone()).await, Err(control_plane::StoreError::Conflict(_))));
    std::fs::write(dir.join(".pgrust-volume-id"), volume.to_string()).unwrap();
    assert!(store.claim_tasks(claim).await.unwrap().is_empty());
    assert_eq!(store.artifact_integrity(false).await.unwrap()["held"], 0);
    std::fs::write(&out_abs, b"wrong-mp4-bytes").unwrap();
    assert_eq!(store.artifact_integrity(true).await.unwrap()["held"], 1);
    std::fs::create_dir(dir.join("fixtures")).unwrap();
    std::fs::write(dir.join("fixtures/ok.mp4"), b"valid-mp4-bytes").unwrap();
    assert_eq!(store.artifact_integrity(false).await.unwrap()["held"], 1);
    std::fs::remove_file(&out_abs).unwrap();
    for sql in [
        "UPDATE artifacts SET deleted_at=now()",
        "UPDATE artifacts SET deleted_at=NULL,retention_policy='cleanup'",
        "UPDATE jobs SET draining=true",
        "UPDATE artifacts SET retention_policy='standard'",
    ] {
        sqlx::query(sql).execute(store.pool()).await.unwrap();
        assert_eq!(store.artifact_integrity(true).await.unwrap()["held"], 1);
    }
    sqlx::query("UPDATE jobs SET draining=false")
        .execute(store.pool())
        .await
        .unwrap();
    let report = store.artifact_integrity(true).await.unwrap();
    assert_eq!(report["repaired"], 1, "{report}");
    assert_eq!(store.artifact_integrity(true).await.unwrap()["repaired"], 0);
    assert_eq!(sqlx::query_scalar::<_,i64>("SELECT count(*) FROM stage_tasks WHERE stage='job_init' AND status='pending' AND task_revision=1").fetch_one(store.pool()).await.unwrap(),1);
    std::fs::remove_dir_all(dir).unwrap();
}

#[tokio::test]
async fn worker_restart_fences_and_quarantines_until_reboot() {
    use control_plane::{
        ClaimRequest, GpuAcquireRequest, HeartbeatRequest, StoreError, WorkerGpu, WorkerIdentity,
    };
    let store = test_store().await;
    let job_ok = Uuid::new_v4().simple().to_string();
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

    let req = ClaimRequest {
        worker_id: "boot-w".into(),
        node_id: "host-a".into(),
        stt_profile: Default::default(),
        stages: vec![PipelineStage::JobInit],
        max_tasks: 1,
        lease_ttl_secs: 30,
    };
    let mut id = WorkerIdentity {
        boot_id: Uuid::new_v4(),
        worker_boot_id: Uuid::new_v4(),
        gpus: vec![WorkerGpu {
            index: 3,
            device_id: "GPU-A".into(),
            name: "test".into(),
            vram_mb: 4096,
        }],
        total_cpu_millis: Some(16000),
        total_ram_mb: Some(32000),
        free_disk_mb: Some(30000),
        min_disk_headroom_mb: Some(2048),
    };
    let t = store
        .claim_with_identity(req.clone(), Some(&id))
        .await
        .unwrap()
        .remove(0);
    let mut cpu_identity = id.clone();
    cpu_identity.worker_boot_id = Uuid::new_v4();
    cpu_identity.gpus.clear();
    store
        .claim_with_identity(
            ClaimRequest { worker_id: "cpu-only".into(), ..req.clone() },
            Some(&cpu_identity),
        )
        .await
        .unwrap();
    let slot = store
        .acquire_gpu(GpuAcquireRequest {
            task_id: t.task_id,
            lease_id: t.lease_id,
            fencing_token: t.fencing_token,
            worker_id: req.worker_id.clone(),
            slot_kind: domain::SlotKind::Nvenc,
            preferred_gpu: Some(0),
            lease_ttl_secs: None,
        })
        .await
        .unwrap();
    assert_eq!(slot.gpu_index, 3);
    let other = ClaimRequest {
        node_id: "host-b".into(),
        worker_id: "boot-b".into(),
        ..req.clone()
    };
    store.claim_with_identity(other, Some(&id)).await.unwrap();
    let count: i64 = sqlx::query_scalar(
        "SELECT count(*) FROM nvenc_slots WHERE gpu_index=3 AND node_id IN ('host-a','host-b')",
    )
    .fetch_one(store.pool())
    .await
    .unwrap();
    assert_eq!(count, 2);
    let prior = id.clone();
    id.worker_boot_id = Uuid::new_v4();
    store
        .claim_with_identity(req.clone(), Some(&id))
        .await
        .unwrap();
    let hb = HeartbeatRequest {
        task_id: t.task_id,
        lease_id: t.lease_id,
        fencing_token: t.fencing_token,
        progress_pct: 50.0,
        lease_ttl_secs: None,
    };
    assert!(matches!(
        store.heartbeat(hb).await,
        Err(StoreError::Conflict(_))
    ));
    store.reap_expired_leases().await.unwrap();
    let quarantined = || {
        sqlx::query_scalar::<_, Option<Uuid>>(
            "SELECT quarantine_lease_id FROM nvenc_slots WHERE node_id='host-a' AND gpu_index=3",
        )
        .fetch_one(store.pool())
    };
    assert_eq!(quarantined().await.unwrap(), Some(t.lease_id));
    assert!(matches!(
        store.claim_with_identity(req.clone(), Some(&prior)).await,
        Err(StoreError::Conflict(_))
    ));
    let old = id.clone();
    id.boot_id = Uuid::new_v4();
    id.worker_boot_id = Uuid::new_v4();
    store
        .claim_with_identity(req.clone(), Some(&id))
        .await
        .unwrap();
    assert_eq!(quarantined().await.unwrap(), None);
    assert!(matches!(
        store.claim_with_identity(req, Some(&old)).await,
        Err(StoreError::Conflict(_))
    ));
}
