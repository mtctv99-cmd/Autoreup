use super::{
    build_router, json,
    local_graph::{intake, send},
    test_store, AppState, StatusCode, Value,
};

#[tokio::test]
async fn reviewed_retry_is_delayed_and_cannot_be_replayed() {
    let store = test_store().await;
    let app = build_router(AppState::new(store.clone()));
    intake(&app, "maint", 1, &["vi"]).await;
    let id:i64=sqlx::query_scalar("UPDATE stage_tasks SET status='dead_letter',retry_count=8,run_after=now()+interval '1 day',last_error_code='test_failure' WHERE job_id='maint' RETURNING id")
        .fetch_one(store.pool()).await.unwrap();
    let (status, review) = send(&app, "GET", "/api/v2/maintenance", Value::Null).await;
    assert_eq!(status, StatusCode::OK, "{review}");
    let task = &review["tasks"][0];
    assert_eq!(task["task_id"], id);
    assert_eq!(task["can_retry"], true);
    let retry = |rev: Value, seconds: i64| {
        send(
            &app,
            "POST",
            "/api/v2/maintenance/retry",
            json!({"task_id":id,"revision":rev,"delay_seconds":seconds}),
        )
    };
    let rev = task["revision"].clone();
    assert_eq!(retry(json!("stale"), 60).await.0, StatusCode::CONFLICT);
    assert_eq!(retry(rev.clone(), -1).await.0, StatusCode::BAD_REQUEST);
    sqlx::query("UPDATE jobs SET is_paused=true WHERE job_id='maint'")
        .execute(store.pool())
        .await
        .unwrap();
    assert_eq!(retry(rev.clone(), 60).await.0, StatusCode::CONFLICT);
    sqlx::query("UPDATE jobs SET is_paused=false WHERE job_id='maint'")
        .execute(store.pool())
        .await
        .unwrap();
    let (status, body) = retry(rev.clone(), 3600).await;
    assert_eq!(status, StatusCode::OK, "{body}");
    assert_eq!(body["scheduled"], true);
    assert_eq!(body["delay_seconds"], 3600);
    assert_eq!(retry(rev, 0).await.0, StatusCode::CONFLICT);
    assert!(sqlx::query_scalar::<_,bool>("SELECT status='pending' AND run_after>now()+interval '59 minutes' AND run_after=updated_at+interval '1 hour' AND retry_count=8 AND last_error_code='test_failure' FROM stage_tasks WHERE id=$1").bind(id).fetch_one(store.pool()).await.unwrap());
}

#[tokio::test]
async fn concurrent_manual_schedules_for_same_failed_revision_accept_once() {
    let store = test_store().await;
    let app = build_router(AppState::new(store.clone()));
    intake(&app, "schedule-race", 1, &["vi"]).await;
    let id: i64 = sqlx::query_scalar(
        "UPDATE stage_tasks SET status='failed', retry_count=3, last_error_code='test_failure',
         run_after=now()+interval '1 day' WHERE job_id='schedule-race' RETURNING id",
    )
    .fetch_one(store.pool())
    .await
    .unwrap();
    let task = reviews(&app).await[0].clone();
    assert_eq!(task["task_id"], id);
    assert_eq!(task["can_retry"], true);
    let schedule = |seconds: i64| {
        send(
            &app,
            "POST",
            "/api/v2/maintenance/retry",
            json!({"task_id":id,"revision":task["revision"],"delay_seconds":seconds}),
        )
    };
    // Distinct delays expose a losing request that overwrites the accepted intent.
    let (a, b) = tokio::join!(schedule(600), schedule(1200));
    let (body, seconds) = match (a.0, b.0) {
        (StatusCode::OK, StatusCode::CONFLICT) => (a.1, 600_i64),
        (StatusCode::CONFLICT, StatusCode::OK) => (b.1, 1200_i64),
        _ => panic!("unexpected schedule results {a:?} {b:?}"),
    };
    assert_eq!(body["scheduled"], true);
    assert_eq!(body["task_id"], id);
    assert_eq!(body["remaining_blockers"], 0);
    assert_eq!(body["requested_delay_seconds"], seconds);
    assert_eq!(body["delay_seconds"], seconds);
    let events: Vec<(String, String, Value)> = sqlx::query_as(
        "SELECT from_state, to_state, metadata FROM stage_events
         WHERE task_id=$1 AND actor='operator'",
    )
    .bind(id)
    .fetch_all(store.pool())
    .await
    .unwrap();
    assert_eq!(events.len(), 1);
    assert_eq!(events[0].0, "failed");
    assert_eq!(events[0].1, "pending");
    assert_eq!(events[0].2, body);
    let actual: Value = sqlx::query_scalar(
        "SELECT to_jsonb(run_after) FROM stage_tasks WHERE id=$1 AND status='pending'
         AND retry_count=3 AND last_error_code='test_failure'
         AND run_after=updated_at + $2::bigint * interval '1 second'",
    )
    .bind(id)
    .bind(seconds)
    .fetch_one(store.pool())
    .await
    .unwrap();
    assert_eq!(actual, body["run_after"]);
}

async fn submit(app: &axum::Router, t: &Value) -> (StatusCode, Value) {
    send(
        app,
        "POST",
        "/api/v2/maintenance/retry",
        json!({"task_id":t["task_id"],"revision":t["revision"],"delay_seconds":0}),
    )
    .await
}
async fn reviews(app: &axum::Router) -> Value {
    let (status, v) = send(app, "GET", "/api/v2/maintenance", Value::Null).await;
    assert_eq!(status, StatusCode::OK, "{v}");
    v["tasks"].clone()
}

#[tokio::test]
async fn terminal_failure_reclaims_after_unrelated_edit() {
    use super::local_graph::claim;
    let store = test_store().await;
    let app = build_router(AppState::new(store.clone()));
    intake(&app, "terminal", 1, &["vi"]).await;
    let t = claim(&app, &["job_init"], 1).await.pop().unwrap();
    let (status,v)=send(&app,"POST","/internal/workers/fail",json!({"task_id":t.task_id,"lease_id":t.lease_id,"fencing_token":t.fencing_token,"error_kind":"permanent"})).await;
    assert_eq!(status, StatusCode::OK, "{v}");
    let old = reviews(&app).await;
    assert_eq!(old[0]["job_state"], "failed");
    sqlx::query("UPDATE jobs SET edit_revision=edit_revision+1 WHERE job_id='terminal'")
        .execute(store.pool())
        .await
        .unwrap();
    assert_eq!(submit(&app, &old[0]).await.0, StatusCode::CONFLICT);
    let new = reviews(&app).await;
    assert_eq!(new[0]["can_retry"], true);
    let (status, v) = submit(&app, &new[0]).await;
    assert_eq!(status, StatusCode::OK, "{v}");
    assert_eq!(v["remaining_blockers"], 0);
    let next = claim(&app, &["job_init"], 1).await.pop().unwrap();
    assert_eq!(next.task_id, t.task_id);
    assert!(next.fencing_token > t.fencing_token);
}

#[tokio::test]
async fn missing_current_input_blocks_review_and_submission() {
    let store = test_store().await;
    let root = std::env::temp_dir().join(uuid::Uuid::new_v4().to_string());
    std::fs::create_dir(&root).unwrap();
    let app = build_router(AppState::new(std::sync::Arc::new(
        (*store).clone().with_artifact_root(&root).unwrap(),
    )));
    intake(&app, "missing", 1, &["vi"]).await;
    sqlx::query("UPDATE stage_tasks SET status='failed', payload=jsonb_build_object('source_artifact_path','missing.mp4') WHERE job_id='missing'").execute(store.pool()).await.unwrap();
    let tasks = reviews(&app).await;
    assert_eq!(
        tasks[0]["blocked_reason"],
        "repair_or_rollback_upstream_artifacts"
    );
    assert_eq!(tasks[0]["can_retry"], false);
    assert!(tasks[0].get("payload").is_none());
    assert_eq!(submit(&app, &tasks[0]).await.0, StatusCode::CONFLICT);
    sqlx::query("INSERT INTO stage_revisions(job_id,stage,language,revision) SELECT job_id,stage,language,task_revision+1 FROM stage_tasks WHERE job_id='missing' ON CONFLICT(job_id,stage,language) DO UPDATE SET revision=excluded.revision").execute(store.pool()).await.unwrap();
    assert_eq!(reviews(&app).await, json!([]));
    assert_eq!(submit(&app, &tasks[0]).await.0, StatusCode::CONFLICT);
    std::fs::remove_dir(root).unwrap();
}

#[tokio::test]
async fn failures_beyond_first_page_remain_individually_actionable() {
    let store = test_store().await;
    let app = build_router(AppState::new(store.clone()));
    intake(&app, "many", 1, &["vi"]).await;
    sqlx::query("UPDATE stage_tasks SET status='failed' WHERE job_id='many'")
        .execute(store.pool())
        .await
        .unwrap();
    sqlx::query("INSERT INTO stage_tasks(job_id,stage,scope_type,item_key,status,job_revision) SELECT 'many','audio_chunk','chunk','many/'||n,'failed',0 FROM generate_series(1,501) n").execute(store.pool()).await.unwrap();
    sqlx::query("UPDATE jobs SET status='failed' WHERE job_id='many'")
        .execute(store.pool())
        .await
        .unwrap();
    let tasks = reviews(&app).await;
    assert_eq!(tasks.as_array().unwrap().len(), 502);
    let (status, review) = send(&app, "GET", "/api/v2/maintenance", Value::Null).await;
    assert_eq!(status, StatusCode::OK);
    let stage = review["stages"]
        .as_array()
        .unwrap()
        .iter()
        .find(|s| s["stage"] == "audio_chunk")
        .unwrap();
    assert_eq!(stage["failed"], 501);
    assert_eq!(stage["actionable"], 501);
    let (status, v) = submit(&app, &tasks[501]).await;
    assert_eq!(status, StatusCode::OK, "{v}");
    assert_eq!(v["job_state"], "failed");
    assert_eq!(v["remaining_blockers"], 501);
    let current = reviews(&app).await;
    assert_eq!(current[501]["blocked_reason"], "retry_remaining_failures");
    assert_eq!(current[501]["remaining_blockers"], 501);
    assert_eq!(current[501]["job_state"], "failed");
    assert_eq!(submit(&app, &current[0]).await.1["remaining_blockers"], 500);
}

struct Volume(std::path::PathBuf);
impl Drop for Volume {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.0);
    }
}
impl Volume {
    fn output(&self, task: &control_plane::ClaimedTask, kind: &str) -> Value {
        let mut body = super::local_graph::completion(task, kind);
        let file = self.0.join(body["artifacts"]["path"].as_str().unwrap());
        std::fs::create_dir_all(file.parent().unwrap()).unwrap();
        std::fs::write(file, b"abc").unwrap();
        if matches!(kind, "source_probed" | "audio_chunk") {
            body["artifacts"]["size_bytes"] = json!(3);
        }
        body
    }
}
async fn translated_fixture() -> (Volume, std::sync::Arc<super::PgStore>, axum::Router) {
    use super::local_graph::{claim, complete};
    let volume = Volume(std::env::temp_dir().join(uuid::Uuid::new_v4().to_string()));
    std::fs::create_dir(&volume.0).unwrap();
    let store = test_store().await;
    let app = build_router(AppState::new(std::sync::Arc::new(
        (*store).clone().with_artifact_root(&volume.0).unwrap(),
    )));
    for lang in ["vi", "en"] {
        sqlx::query("INSERT INTO browser_profiles(profile_id,name,platform,profile_type,config) VALUES($1,$1,'youtube','upload',$2)")
            .bind(lang).bind(json!({"language":lang,"inpaint_engine":"skip","delivery_plan_enabled":lang=="vi"}))
            .execute(store.pool()).await.unwrap();
    }
    let input = json!({"job_id":"translated","source_url":"source.mp4","num_chunks":1,"target_channels":["vi","en"],"target_languages":["vi","en"],"workflow_mode":"subtitle_translated"});
    let (status, body) = send(&app, "POST", "/api/v2/jobs", input).await;
    assert_eq!(status, StatusCode::CREATED, "{body}");
    let probe = claim(&app, &["job_init"], 1).await.pop().unwrap();
    let mut body = volume.output(&probe, "source_probed");
    body["artifacts"]["duration_ms"] = json!(1000);
    assert_eq!(complete(&app, body).await.0, StatusCode::OK);
    (volume, store, app)
}
#[tokio::test]
async fn registered_input_requires_intact_file_and_only_one_retrier_wins() {
    use super::local_graph::claim;
    let (volume, store, app) = translated_fixture().await;
    let t = claim(&app, &["audio_chunk"], 1).await.pop().unwrap();
    let path = volume
        .0
        .join(t.payload["source_artifact_path"].as_str().unwrap());
    let (status,v)=send(&app,"POST","/internal/workers/fail",json!({"task_id":t.task_id,"lease_id":t.lease_id,"fencing_token":t.fencing_token,"error_kind":"permanent"})).await;
    assert_eq!(status, StatusCode::OK, "{v}");
    std::fs::remove_file(&path).unwrap();
    let review = reviews(&app).await;
    let task = &review[0];
    assert_eq!(task["can_retry"], true);
    for bytes in [None, Some(&b"xyz"[..]), Some(&b"abcd"[..])] {
        if let Some(bytes) = bytes {
            std::fs::write(&path, bytes).unwrap();
        }
        let (status, v) = submit(&app, task).await;
        assert_eq!(status, StatusCode::CONFLICT, "{v}");
        assert!(
            v.to_string()
                .contains("repair_or_rollback_upstream_artifacts"),
            "{v}"
        );
    }
    std::fs::write(&path, b"abc").unwrap();
    let (a, b) = tokio::join!(submit(&app, task), submit(&app, task));
    assert!(
        matches!(
            (a.0, b.0),
            (StatusCode::OK, StatusCode::CONFLICT) | (StatusCode::CONFLICT, StatusCode::OK)
        ),
        "{a:?} {b:?}"
    );
    assert_eq!(sqlx::query_scalar::<_,i64>("SELECT count(*) FROM stage_events WHERE task_id=$1 AND actor='operator' AND to_state='pending'").bind(t.task_id as i64).fetch_one(store.pool()).await.unwrap(),1);
}
#[tokio::test]
async fn retry_only_failed_translation_preserves_other_final_and_draft() {
    use super::local_graph::{claim, complete};
    use control_plane::ClaimedTask;
    let (volume, store, router) = translated_fixture().await;

    let app = &router;
    let volume = &volume;
    let commit = |t: &ClaimedTask, artifacts| {
        json!({"task_id":t.task_id,"lease_id":t.lease_id,
        "fencing_token":t.fencing_token,"artifacts":artifacts})
    };
    let audio = claim(app, &["audio_chunk"], 1).await.pop().unwrap();
    assert_eq!(
        complete(app, volume.output(&audio, "audio_chunk")).await.0,
        StatusCode::OK
    );
    let stt = claim(app, &["stt"], 1).await.pop().unwrap();
    let speech =
        json!({"kind":"transcribed","segments":[{"start_ms":150,"end_ms":850,"text":"你好"}]});
    assert_eq!(complete(app, commit(&stt, speech)).await.0, StatusCode::OK);
    assert!(claim(app, &["overlay_chunk", "tts"], 4).await.is_empty());
    let tasks = claim(app, &["translate"], 2).await;
    assert_eq!(tasks.len(), 2);

    let en = tasks.iter().find(|t| t.language == "en").unwrap();
    let vi = tasks.iter().find(|t| t.language == "vi").unwrap();
    let (status,v)=send(app,"POST","/internal/workers/fail",json!({"task_id":en.task_id,"lease_id":en.lease_id,"fencing_token":en.fencing_token,"error_kind":"permanent"})).await;
    assert_eq!(status, StatusCode::OK, "{v}");
    let finish_lane = |t: &ClaimedTask, text: &str| {
        let translated =
            json!({"kind":"translated","segments":[{"start_ms":150,"end_ms":850,"text":text}]});
        let body = commit(t, translated.clone());
        let lane = t.language.clone();
        async move {
            assert_eq!(complete(app, body).await.0, StatusCode::OK);
            let rendered = claim(app, &["overlay_chunk"], 2).await;
            assert_eq!(rendered.len(), 1);
            assert_eq!(rendered[0].language, lane);
            assert_eq!(rendered[0].payload["transcript"], translated);
            assert_eq!(
                complete(app, volume.output(&rendered[0], "rendered_chunk"))
                    .await
                    .0,
                StatusCode::OK
            );
            let finals = claim(app, &["final_concat"], 2).await;
            assert_eq!(finals.len(), 1);
            assert_eq!(finals[0].language, lane);
            assert_eq!(finals[0].payload["transcripts"], json!([translated]));
            assert_eq!(
                complete(app, volume.output(&finals[0], "finalized"))
                    .await
                    .0,
                StatusCode::OK
            );
        }
    };
    finish_lane(vi, "Xin chao").await;
    let snapshot = || async {
        sqlx::query_scalar::<_,Value>("SELECT jsonb_build_array(
        (SELECT jsonb_agg(to_jsonb(d) ORDER BY delivery_id) FROM delivery_items d WHERE job_id='translated'),
        (SELECT jsonb_agg(to_jsonb(t) ORDER BY id) FROM stage_tasks t WHERE job_id='translated' AND language='vi'))").fetch_one(store.pool()).await.unwrap()
    };
    let before = snapshot().await;
    assert_eq!(before[0].as_array().unwrap().len(), 1);
    assert_eq!(before[0][0]["state"], "planned");
    assert_eq!(before[0][0]["profile_id"], "vi");
    let review = reviews(app).await;
    assert_eq!(review[0]["task_id"], en.task_id);
    assert_eq!(review[0]["can_retry"], true);
    let (status, v) = send(
        app,
        "POST",
        "/api/v2/maintenance/retry",
        json!({"task_id":en.task_id,"revision":review[0]["revision"],"delay_seconds":3600}),
    )
    .await;
    assert_eq!(status, StatusCode::OK, "{v}");
    assert_eq!(submit(app, &review[0]).await.0, StatusCode::CONFLICT);
    assert!(claim(app, &["translate"], 2).await.is_empty());
    assert_eq!(sqlx::query("UPDATE stage_tasks SET run_after=now() WHERE id=$1 AND run_after>now()+interval '59 minutes'").bind(en.task_id as i64).execute(store.pool()).await.unwrap().rows_affected(),1);
    let retry = claim(app, &["translate"], 2).await;
    assert_eq!(retry.len(), 1);
    assert_eq!(retry[0].task_id, en.task_id);
    assert_eq!(retry[0].language, "en");
    assert!(retry[0].fencing_token > en.fencing_token);
    finish_lane(&retry[0], "Hello").await;
    assert_eq!(snapshot().await, before);
    // Inject an inconsistent shared failure while open to exercise the delivery guard alone.
    sqlx::query("UPDATE jobs SET status='running' WHERE job_id='translated'")
        .execute(store.pool())
        .await
        .unwrap();
    sqlx::query("INSERT INTO stage_tasks(job_id,stage,scope_type,item_key,status,job_revision) VALUES('translated','audio_chunk','chunk','mixed/shared','failed',0)").execute(store.pool()).await.unwrap();
    let shared = reviews(app).await;
    assert_eq!(shared[0]["blocked_reason"], "review_delivery");
    assert_eq!(submit(app, &shared[0]).await.0, StatusCode::CONFLICT);
}

#[tokio::test]
async fn rate_limit_respects_retry_after_and_dead_letters_on_fifth_failure() {
    check_quota_retry(0).await;
}

#[tokio::test]
async fn manual_retry_can_extend_fifth_rate_limit_deadline() {
    check_quota_retry(3600).await;
}

async fn check_quota_retry(seconds: i64) {
    use super::local_graph::claim;
    let store = test_store().await;
    let app = build_router(AppState::new(store.clone()));
    intake(&app, "limited", 1, &["vi"]).await;
    for (attempt, (delay, expected_ms)) in [
        (Some(12_345_u64), 12_345_i64),
        (Some(0), 1_000),
        (Some(999_999), 300_000),
        (None, 5_000),
        (Some(120_000), 120_000),
    ]
    .into_iter()
    .enumerate()
    {
        let t = claim(&app, &["job_init"], 1).await.pop().unwrap();
        let mut request = json!({
            "task_id": t.task_id, "lease_id": t.lease_id, "fencing_token": t.fencing_token,
            "error_kind": "rate_limit", "error_code": "http_429"
        });
        if let Some(ms) = delay {
            request["retry_after_ms"] = json!(ms);
        }
        let before: i64 = sqlx::query_scalar(
            "SELECT floor(extract(epoch FROM clock_timestamp()) * 1000)::bigint",
        )
        .fetch_one(store.pool())
        .await
        .unwrap();
        let (status, body) = send(&app, "POST", "/internal/workers/fail", request).await;
        assert_eq!(status, StatusCode::OK, "{body}");
        assert_eq!(body["retry_count"], attempt + 1);
        let expected_status = if attempt == 4 {
            "dead_letter"
        } else {
            "pending"
        };
        assert_eq!(body["status"], expected_status);
        assert!(sqlx::query_scalar::<_, bool>(
            "SELECT status = $1 AND retry_count = $2 AND \
             extract(epoch FROM run_after) * 1000 - $3::bigint BETWEEN $4::bigint AND \
             extract(epoch FROM clock_timestamp()) * 1000 FROM stage_tasks WHERE id = $5",
        )
        .bind(expected_status)
        .bind(attempt as i32 + 1)
        .bind(expected_ms)
        .bind(before)
        .bind(t.task_id as i64)
        .fetch_one(store.pool())
        .await
        .unwrap());
        if attempt == 4 {
            break;
        }
        sqlx::query("UPDATE stage_tasks SET run_after = now() WHERE id = $1")
            .bind(t.task_id as i64)
            .execute(store.pool())
            .await
            .unwrap();
    }
    assert!(claim(&app, &["job_init"], 1).await.is_empty());
    let task = reviews(&app).await[0].clone();
    let (status, body) = send(
        &app,
        "POST",
        "/api/v2/maintenance/retry",
        json!({"task_id":task["task_id"],"revision":task["revision"],"delay_seconds":seconds}),
    )
    .await;
    assert_eq!(status, StatusCode::OK, "{body}");
    assert_eq!(body["requested_delay_seconds"], seconds);
    if seconds == 0 {
        assert_eq!(body["run_after"], task["run_after"]);
        assert!(matches!(body["delay_seconds"].as_i64(), Some(1..=120)));
    } else {
        assert_ne!(body["run_after"], task["run_after"]);
        assert_eq!(body["delay_seconds"], seconds);
    }
    assert_eq!(submit(&app, &task).await.0, StatusCode::CONFLICT);
    assert!(claim(&app, &["job_init"], 1).await.is_empty());
    let (actual, event): (Value, Value) = sqlx::query_as(
        "SELECT to_jsonb(t.run_after), e.metadata FROM stage_tasks t
         JOIN stage_events e ON e.task_id=t.id WHERE t.id=$1 AND t.status='pending'
         AND t.retry_count=5 AND e.actor='operator' AND e.to_state='pending'
         AND t.run_after >= t.updated_at + $2::bigint * interval '1 second'",
    )
    .bind(task["task_id"].as_i64().unwrap())
    .bind(seconds)
    .fetch_one(store.pool())
    .await
    .unwrap();
    assert_eq!(actual, body["run_after"]);
    assert_eq!(event, body);
}

#[tokio::test]
async fn targeted_cleanup_restarts_only_shared_consumers() {
    use super::local_graph::{claim, complete, completion, finish_watermark, source_probe};
    let store = test_store().await;
    let app = &build_router(AppState::new(store.clone()));
    for id in ["a", "b", "c", "d"] {
        let config = json!({"language":"vi", "voice_id":"voiceA", "separate_vocals":true,
            "zoom":if id == "b" { 1.2 } else { 1.0 },
            "remove_sub":matches!(id, "a" | "b"), "remove_watermark":id != "d"});
        sqlx::query("INSERT INTO browser_profiles(profile_id,name,platform,config) VALUES($1,$1,'youtube',$2)")
            .bind(id).bind(config).execute(store.pool()).await.unwrap();
    }
    let input = json!({"job_id":"groups","source_url":"source.mp4","num_chunks":1,
        "target_channels":["a","b","c","d"],"workflow_mode":"tts_dubbed"});
    let (status, body) = send(app, "POST", "/api/v2/jobs", input).await;
    assert_eq!(status, StatusCode::CREATED, "{body}");
    let probe = claim(app, &["job_init"], 1).await.pop().unwrap();
    let mut init = completion(&probe, "initialized");
    init["artifacts"] = source_probe(&probe, 1000);
    assert_eq!(complete(app, init).await.0, StatusCode::OK);
    finish_watermark(app, json!([])).await;
    for (stage, kind, count) in [
        ("audio_chunk", "audio_chunk", 1),
        ("separate_audio", "separated_audio", 1),
        ("stt", "transcribed", 1),
        ("translate", "translated", 1),
        ("tts", "dubbed_audio", 1),
        ("clean_chunk", "cleaned_chunk", 2),
        ("overlay_chunk", "rendered_chunk", 4),
        ("final_concat", "finalized", 4),
    ] {
        let tasks = claim(app, &[stage], 8).await;
        assert_eq!(tasks.len(), count, "{stage}");
        for task in tasks {
            let mut body = completion(
                &task,
                if matches!(stage, "stt" | "translate") {
                    "initialized"
                } else {
                    kind
                },
            );
            match stage {
                "stt" | "translate" => {
                    body["artifacts"] = json!({"kind":kind,"segments":[{"start_ms":150,"end_ms":850,"text":"text"}]})
                }
                "audio_chunk" | "tts" => body["artifacts"]["size_bytes"] = json!(32044),
                "separate_audio" => {
                    body["artifacts"] = json!({"kind":kind,"path":task.payload["output_path"],"duration_ms":1000,"size_bytes":42,"separation":{}})
                }
                _ => {}
            }
            let (status, result) = complete(app, body).await;
            assert_eq!(status, StatusCode::OK, "{stage} {result}");
        }
    }
    let finals = || {
        sqlx::query_as::<_, (String, Option<String>)>(
        "SELECT language, final_video_rel_path FROM job_language_states WHERE job_id='groups' ORDER BY language",
    ).fetch_all(store.pool())
    };
    let before = finals().await.unwrap();
    assert_eq!(before.len(), 4);
    assert!(before.iter().all(|(_, path)| path.is_some()));
    let retry = |lane: &str| {
        send(
            app,
            "POST",
            "/api/v2/jobs/groups/retry",
            json!({"stage":"clean_chunk","language":lane}),
        )
    };
    for invalid in ["vi--c4", "unknown"] {
        assert!(retry(invalid).await.0.is_client_error());
    }
    assert_eq!(finals().await.unwrap(), before);
    assert_eq!(retry("vi--c2").await.0, StatusCode::OK);
    let after = finals().await.unwrap();
    assert_eq!(after[2..], before[2..]);
    assert!(after[..2].iter().all(|(_, path)| path.is_none()));
    let bumped: Vec<(String, String)> = sqlx::query_as(
        "SELECT stage, language FROM stage_revisions WHERE job_id='groups' AND revision > 0 ORDER BY stage, language",
    ).fetch_all(store.pool()).await.unwrap();
    assert_eq!(
        bumped,
        [
            ("clean_chunk", ""),
            ("final_concat", "vi"),
            ("final_concat", "vi--c2"),
            ("overlay_chunk", "vi"),
            ("overlay_chunk", "vi--c2"),
            ("publish", "vi"),
            ("publish", "vi--c2"),
        ]
        .map(|(stage, lane)| (stage.to_owned(), lane.to_owned()))
    );
    let next = claim(
        app,
        &[
            "clean_chunk",
            "stt",
            "translate",
            "tts",
            "separate_audio",
            "overlay_chunk",
            "final_concat",
        ],
        8,
    )
    .await;
    assert_eq!(next.len(), 1);
    assert!(next[0].language.is_empty());
    assert_eq!(
        complete(app, completion(&next[0], "cleaned_chunk")).await.0,
        StatusCode::OK
    );
    for (stage, kind) in [
        ("overlay_chunk", "rendered_chunk"),
        ("final_concat", "finalized"),
    ] {
        let tasks = claim(app, &[stage], 8).await;
        let mut lanes: Vec<_> = tasks.iter().map(|task| task.language.as_str()).collect();
        lanes.sort();
        assert_eq!(lanes, ["vi", "vi--c2"]);
        for task in tasks {
            let (status, result) = complete(app, completion(&task, kind)).await;
            assert_eq!(status, StatusCode::OK, "{stage} {result}");
        }
    }
    let replaced = finals().await.unwrap();
    let status: String = sqlx::query_scalar("SELECT status FROM jobs WHERE job_id='groups'")
        .fetch_one(store.pool())
        .await
        .unwrap();
    assert_eq!(status, "ready_local");
    assert_eq!(replaced[2..], before[2..]);
    assert!(replaced[..2].iter().all(|(_, path)| path.is_some()));
    let cancel = send(app, "POST", "/api/v2/jobs/groups/cancel", json!({})).await;
    assert_eq!(cancel.0, StatusCode::OK);
    let snapshot = || {
        sqlx::query_scalar::<_, Value>(
            "SELECT jsonb_build_object(
                'job', to_jsonb(j),
                'tasks', (SELECT jsonb_agg(t ORDER BY t.id) FROM stage_tasks t WHERE t.job_id=j.job_id),
                'lanes', (SELECT jsonb_agg(l ORDER BY l.language) FROM job_language_states l WHERE l.job_id=j.job_id),
                'revisions', (SELECT jsonb_agg(r ORDER BY r.stage,r.language) FROM stage_revisions r WHERE r.job_id=j.job_id)
            ) FROM jobs j WHERE j.job_id='groups'",
        ).fetch_one(store.pool())
    };
    let cancelled = snapshot().await.unwrap();
    assert_eq!(cancelled["job"]["status"], "cancelled");
    assert_eq!(retry("vi--c2").await.0, StatusCode::CONFLICT);
    assert_eq!(snapshot().await.unwrap(), cancelled);
    assert_eq!(finals().await.unwrap(), replaced);
}
include!("metadata_maintenance.rs");

#[tokio::test]
async fn fresh_review_and_retry_recheck_current_descendants_and_row_version() {
    let store = test_store().await;
    let app = build_router(AppState::new(store.clone()));
    intake(&app, "maint-tree", 1, &["vi"]).await;
    assert_eq!(reviews(&app).await, json!([]));
    let root: i64 = sqlx::query_scalar(
        "UPDATE stage_tasks SET status='failed' WHERE job_id='maint-tree' RETURNING id",
    )
    .fetch_one(store.pool())
    .await
    .unwrap();
    let first = reviews(&app).await[0].clone();
    assert_eq!(first["can_retry"], true);
    let mut parent = root;
    for (stage, status) in [("metadata", "pending"), ("thumbnail", "done")] {
        let child: i64 = sqlx::query_scalar(
            "INSERT INTO stage_tasks(job_id,stage,scope_type,item_key,status)
             VALUES('maint-tree',$1,'job',$1,$2) RETURNING id",
        )
        .bind(stage)
        .bind(status)
        .fetch_one(store.pool())
        .await
        .unwrap();
        sqlx::query("INSERT INTO task_dependencies(task_id,depends_on_task_id) VALUES($1,$2)")
            .bind(child)
            .bind(parent)
            .execute(store.pool())
            .await
            .unwrap();
        parent = child;
    }
    assert_eq!(reviews(&app).await[0]["blocked_reason"], "review_delivery");
    assert_eq!(submit(&app, &first).await.0, StatusCode::CONFLICT);
    sqlx::query("UPDATE task_dependencies SET barrier_generation=1 WHERE task_id=$1")
        .bind(parent)
        .execute(store.pool())
        .await
        .unwrap();
    assert_eq!(reviews(&app).await[0]["can_retry"], true);
    for status in ["pending", "failed"] {
        sqlx::query("UPDATE stage_tasks SET status=$1 WHERE id=$2")
            .bind(status)
            .bind(root)
            .execute(store.pool())
            .await
            .unwrap();
    }
    let current = reviews(&app).await[0].clone();
    assert_ne!(first["revision"], current["revision"]);
    assert_eq!(current["can_retry"], true);
    assert_eq!(submit(&app, &first).await.0, StatusCode::CONFLICT);
}

#[tokio::test]
async fn blocked_failure_in_another_job_does_not_prevent_retry() {
    let store = test_store().await;
    let app = build_router(AppState::new(store.clone()));
    for job in ["maint-free", "maint-blocked"] {
        intake(&app, job, 1, &["vi"]).await;
        sqlx::query("UPDATE stage_tasks SET status='failed' WHERE job_id=$1")
            .bind(job)
            .execute(store.pool())
            .await
            .unwrap();
    }
    let child: i64 = sqlx::query_scalar(
        "INSERT INTO stage_tasks(job_id,stage,scope_type,item_key,status)
         VALUES('maint-blocked','metadata','job','blocked-output','done') RETURNING id",
    )
    .fetch_one(store.pool())
    .await
    .unwrap();
    sqlx::query(
        "INSERT INTO task_dependencies(task_id,depends_on_task_id)
                 SELECT $1,id FROM stage_tasks WHERE job_id='maint-blocked' AND status='failed'",
    )
    .bind(child)
    .execute(store.pool())
    .await
    .unwrap();
    let tasks = reviews(&app).await;
    assert_eq!(tasks.as_array().unwrap().len(), 2);
    assert_eq!(tasks[0]["job_id"], "maint-free");
    assert_eq!(tasks[0]["can_retry"], true);
    assert_eq!(tasks[1]["blocked_reason"], "review_delivery");
    assert_eq!(submit(&app, &tasks[1]).await.0, StatusCode::CONFLICT);
    assert_eq!(submit(&app, &tasks[0]).await.0, StatusCode::OK);
}
