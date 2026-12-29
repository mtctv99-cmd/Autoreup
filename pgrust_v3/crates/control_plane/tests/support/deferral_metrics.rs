use super::*;
use local_graph::{claim, intake, send};

#[tokio::test]
async fn capacity_waits_do_not_count_as_stage_retries() {
    let store = test_store().await;
    let app = build_router(AppState::new(store.clone()));
    intake(&app, "waits", 1, &["vi"]).await;
    for (index, kind) in ["nvenc_capacity", "transient", "gpu_oom", "permanent"]
        .into_iter()
        .enumerate()
    {
        let task = claim(&app, &["job_init"], 1).await.pop().unwrap();
        // Reuse the code so a code-only filter would mask genuine failures.
        let (status, fail) = send(
            &app,
            "POST",
            "/internal/workers/fail",
            json!({"task_id":task.task_id,"lease_id":task.lease_id,
                "fencing_token":task.fencing_token,"error_kind":kind,
                "error_code":if index == 2 { "private_fixture" } else { "gpu_busy" },"error_message":"fixture"}),
        )
        .await;
        assert_eq!(status, StatusCode::OK, "{fail}");
        assert_eq!(fail["retry_count"], [0, 1, 1, 2][index]);
        let (status, detail) = send(&app, "GET", "/api/v2/jobs/waits", Value::Null).await;
        assert_eq!(status, StatusCode::OK, "{detail}");
        let stage = &detail["data"]["stage_attempts"][0];
        assert_eq!(stage["attempts"], index + 1);
        assert_eq!(stage["capacity_deferrals"], [1, 1, 2, 2][index]);
        assert_eq!(stage["retries"], index.saturating_sub(2));
        if index < 3 {
            // Pin both sides of the deadline, including the short OOM backoff.
            for elapsed in [false, true] {
                sqlx::query(
                    "UPDATE stage_tasks SET run_after = CASE WHEN $2 THEN now()
                     ELSE now() + interval '1 hour' END WHERE id = $1",
                )
                .bind(task.task_id as i64)
                .bind(elapsed)
                .execute(store.pool())
                .await
                .unwrap();
                let (status, review) = send(&app, "GET", "/api/v2/maintenance", Value::Null).await;
                assert_eq!(status, StatusCode::OK, "{review}");
                assert!(!review.to_string().contains("private_fixture"));
                let row = &review["tasks"][0];
                assert_eq!(row["task_id"], task.task_id);
                assert_eq!(row["delay_elapsed"], elapsed);
                assert_eq!(row["can_retry"], false);
                assert_eq!(row["wait_kind"], ["capacity", "retry", "capacity"][index]);
                assert_eq!(row["reason"], ["gpu_busy", "gpu_busy", "gpu_oom"][index]);
                let counts = &review["stages"][0];
                assert_eq!(counts["capacity_waiting"], [1, 0, 1][index]);
                assert_eq!(counts["retrying"], [0, 1, 0][index]);
            }
            if index == 2 {
                // A newer fence invalidates the OOM reason but retains retry history.
                sqlx::query(
                    "UPDATE stage_tasks SET fencing_token = fencing_token + 1 WHERE id = $1",
                )
                .bind(task.task_id as i64)
                .execute(store.pool())
                .await
                .unwrap();
                let (status, review) = send(&app, "GET", "/api/v2/maintenance", Value::Null).await;
                assert_eq!(status, StatusCode::OK, "{review}");
                let row = &review["tasks"][0];
                assert_eq!(row["reason"], "unknown");
                assert_eq!(row["wait_kind"], "retry");
                assert_eq!(row["retry_count"], 1);
            }
        }
    }
}

#[tokio::test]
async fn repeated_tts_capacity_waits_preserve_retry_history() {
    for stage in ["tts", "final_concat"] {
        let store = test_store().await;
        let app = build_router(AppState::new(store.clone()));
        let job = json!({"job_id":"tts-waits", "source_url":"fixtures/input.mp4",
                         "num_chunks":1, "target_languages":["vi"]});
        store
            .create_job(serde_json::from_value(job).unwrap())
            .await
            .unwrap();
        let index = (stage == "tts").then_some(0);
        let request = json!({"job_id":"tts-waits", "stage":stage, "language":"vi",
                             "chunk_index":index, "segment_index":index, "payload":{}});
        let id = store
            .enqueue_task(serde_json::from_value(request).unwrap())
            .await
            .unwrap();
        for attempt in 1..=8 {
            let kind = match attempt {
                4 => "transient",
                8 => "permanent",
                _ => "nvenc_capacity",
            };
            let task = claim(&app, &[stage], 1).await.pop().unwrap();
            assert_eq!(task.task_id, id);
            let body = json!({"task_id":id, "lease_id":task.lease_id,
                "fencing_token":task.fencing_token, "error_kind":kind,
                "error_code":"tts_capacity_busy", "error_message":"fixture"});
            let failures = u32::from(attempt >= 4) + u32::from(attempt == 8);
            let (status, fail) = send(&app, "POST", "/internal/workers/fail", body).await;
            assert_eq!(status, StatusCode::OK, "{fail}");
            assert_eq!(fail["retry_count"], failures);
            let (status, detail) = send(&app, "GET", "/api/v2/jobs/tts-waits", Value::Null).await;
            assert_eq!(status, StatusCode::OK, "{detail}");
            let metrics = &detail["data"]["stage_attempts"][0];
            assert_eq!(metrics["stage"], stage);
            assert_eq!(metrics["attempts"], attempt);
            assert_eq!(metrics["capacity_deferrals"], attempt - failures);
            assert_eq!(metrics["retries"], failures.saturating_sub(1));
            if kind == "nvenc_capacity" {
                let (status, review) = send(&app, "GET", "/api/v2/maintenance", Value::Null).await;
                assert_eq!(status, StatusCode::OK, "{review}");
                let row = &review["tasks"][0];
                assert_eq!(row["task_id"], id);
                assert_eq!(row["reason"], "tts_capacity_busy");
                assert_eq!(row["wait_kind"], "capacity");
                assert_eq!(row["can_retry"], false);
                assert!(sqlx::query_scalar::<_, bool>(
                    "SELECT run_after = updated_at + interval '30 seconds' FROM stage_tasks WHERE id=$1"
                ).bind(id as i64).fetch_one(store.pool()).await.unwrap());
            }
            if attempt < 8 {
                sqlx::query("UPDATE stage_tasks SET run_after=now() WHERE id=$1")
                    .bind(id as i64)
                    .execute(store.pool())
                    .await
                    .unwrap();
            }
        }
    }
}
