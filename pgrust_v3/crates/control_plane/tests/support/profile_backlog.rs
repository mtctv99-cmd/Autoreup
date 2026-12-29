use super::{local_graph::send, *};

#[tokio::test]
async fn coverage_is_global_but_runnable_uses_selected_profile() {
    let store = test_store().await;
    let app = build_router(AppState::new(store.clone()));
    sqlx::raw_sql(
        r#"INSERT INTO config_versions(settings) VALUES ('{"stt_profile":"mock"}');
        INSERT INTO jobs(job_id,source_url,status,graph_v1,workflow_mode,config_version_id) VALUES
        ('mock','one','running',true,'subtitle_only',2),('local','two','running',true,'subtitle_only',1),
        ('legacy','three','running',false,NULL,1);
        INSERT INTO stage_tasks(job_id,stage,scope_type,item_key,run_after)
        SELECT job_id,'stt','chunk',job_id,now()-interval '2 minutes' FROM jobs;
        INSERT INTO stage_tasks(job_id,stage,scope_type,item_key,run_after)
        VALUES ('mock','stt','chunk','later',now()+interval '1 day');"#,
    )
    .execute(store.pool())
    .await
    .unwrap();
    let worker = json!({"worker_id":"one","node_id":"remote","stages":["stt"],
        "admission":{"stt_profile":"mock","configured_stages":["stt"],"admitted_stages":[],"reasons":{"stt":"gpu_busy"}}});
    assert_eq!(
        send(&app, "POST", "/internal/workers/register", worker)
            .await
            .0,
        StatusCode::NO_CONTENT
    );
    let status = store
        .scheduler_status("node", "funasr_local")
        .await
        .unwrap();
    let groups = status["profile_backlog"].as_array().unwrap();
    assert_eq!(groups.len(), 3);
    for g in groups {
        assert_eq!(g["eligible_count"], 1);
        assert!(g["oldest_due_age_sec"].as_i64().unwrap() >= 120);
        assert_eq!(
            g["matching_online"],
            if g["stt_profile"] == "funasr_local" {
                0
            } else {
                1
            }
        );
        assert_eq!(g["matching_admitted"], 0);
        assert_eq!(g["unknown_profile"], 0);
    }
    assert_eq!(
        status["queues"]
            .as_array()
            .unwrap()
            .iter()
            .find(|q| q["stage"] == "stt")
            .unwrap()["runnable"],
        2
    );
    sqlx::query("UPDATE worker_registry SET admission_at=now()-interval '2 minutes'")
        .execute(store.pool())
        .await
        .unwrap();
    let status = store.scheduler_status("node", "mock").await.unwrap();
    for g in status["profile_backlog"].as_array().unwrap() {
        assert_eq!(g["unknown_profile"], 1);
        assert_eq!(
            g["matching_online"],
            if g["stt_profile"].is_null() { 1 } else { 0 }
        );
    }
}
