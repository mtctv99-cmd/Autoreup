#[tokio::test]
async fn ready_local_side_retries_preserve_finals_and_reject_published_work() {
    use super::local_graph::{claim, complete};
    let (_volume, store, app) = translated_fixture().await;
    let pool = store.pool();
    // Graph refresh counts rendered chunks independently of completed finals.
    sqlx::query("INSERT INTO stage_tasks(job_id,stage,scope_type,item_key,language,chunk_index,status,job_revision,artifacts)
        SELECT 'translated','overlay_chunk','chunk','translated:c0:'||lang,lang,0,'done',0,
               jsonb_build_object('kind','rendered_chunk','path',lang||'-0.mp4')
        FROM unnest(ARRAY['vi','en']) AS lanes(lang)")
        .execute(pool).await.unwrap();
    sqlx::query("INSERT INTO stage_tasks(job_id,stage,scope_type,item_key,language,status,job_revision,artifacts)
        SELECT 'translated','final_concat','job','final/'||lang,lang,'done',0,jsonb_build_object('path',lang||'.mp4')
        FROM unnest(ARRAY['vi','en']) AS lanes(lang)")
        .execute(pool).await.unwrap();
    sqlx::query(
        "UPDATE jobs SET status='ready_local',remaining_chunks=0 WHERE job_id='translated'",
    )
    .execute(pool)
    .await
    .unwrap();
    let snapshot = || {
        sqlx::query_scalar::<_,Value>("SELECT jsonb_agg(to_jsonb(t) ORDER BY id) FROM stage_tasks t WHERE job_id='translated' AND stage='final_concat'").fetch_one(pool)
    };
    let before = snapshot().await.unwrap();
    for stage in ["metadata", "thumbnail"] {
        let t = claim(&app, &[stage], 1).await.pop().unwrap();
        let failure = json!({"task_id":t.task_id,"lease_id":t.lease_id,"fencing_token":t.fencing_token,"error_kind":"permanent"});
        assert_eq!(
            send(&app, "POST", "/internal/workers/fail", failure)
                .await
                .0,
            StatusCode::OK
        );
        let review = reviews(&app).await;
        let task = review
            .as_array()
            .unwrap()
            .iter()
            .find(|r| r["task_id"] == t.task_id)
            .unwrap();
        assert_eq!(task["can_retry"], true);
        assert!(sqlx::query_scalar::<_,bool>("SELECT status='ready_local' AND remaining_chunks=0 AND thumbnail_state='failed' FROM jobs WHERE job_id='translated'").fetch_one(pool).await.unwrap());
        let direct = json!({"job_id":"translated","stage":stage,"reason":"retry",
            "idempotency_key":format!("direct-{stage}")});
        for (state, external) in [
            ("confirmed", None),
            ("ready", None),
            ("cancelled", Some("external-reference")),
        ] {
            sqlx::query("INSERT INTO delivery_items(job_id,destination,platform,final_artifact_key,intent_key,state,publication_intent,external_id)
                VALUES('translated','vi','youtube','vi.mp4',$1,$2,'review:vi',$3)
                ON CONFLICT(intent_key) DO UPDATE SET state=excluded.state, external_id=excluded.external_id")
                .bind(stage).bind(state).bind(external).execute(pool).await.unwrap();
            assert_eq!(submit(&app, task).await.0, StatusCode::CONFLICT);
            assert_eq!(
                send(&app, "POST", "/agent/rollback", direct.clone())
                    .await
                    .0,
                StatusCode::CONFLICT
            );
        }
        sqlx::query("DELETE FROM delivery_items WHERE intent_key=$1")
            .bind(stage)
            .execute(pool)
            .await
            .unwrap();
        let (status, result) = submit(&app, task).await;
        assert_eq!(status, StatusCode::OK, "{result}");
        assert_eq!(result["job_state"], "ready_local");
        assert_eq!(submit(&app, task).await.0, StatusCode::CONFLICT);
        assert_eq!(before, snapshot().await.unwrap());
        assert_eq!(
            sqlx::query_scalar::<_, i32>(
                "SELECT remaining_chunks FROM jobs WHERE job_id='translated'"
            )
            .fetch_one(pool)
            .await
            .unwrap(),
            0
        );
        let mut attempts = claim(&app, &[stage], 2).await;
        assert_eq!(attempts.len(), 1);
        let retry = attempts.pop().unwrap();
        assert_eq!(retry.task_id, t.task_id);
        if stage == "metadata" {
            let body = json!({"task_id":retry.task_id,"lease_id":retry.lease_id,"fencing_token":retry.fencing_token,"artifacts":{"kind":"metadata","duration_ms":1000}});
            assert_eq!(complete(&app, body).await.0, StatusCode::OK);
        }
    }

    // Supersede the leased thumbnail, then invalidate its replacement via metadata.
    for (stage, metadata) in [("thumbnail", "done"), ("metadata", "pending")] {
        let direct = json!({"job_id":"translated","stage":stage,"reason":"retry",
            "idempotency_key":format!("direct-{stage}")});
        let (status, result) = send(&app, "POST", "/agent/rollback", direct.clone()).await;
        assert_eq!(status, StatusCode::OK, "{result}");
        assert_eq!(
            send(&app, "POST", "/agent/rollback", direct).await.1,
            result
        );
        assert_eq!(before, snapshot().await.unwrap());
        assert!(sqlx::query_scalar::<_, bool>(
            "SELECT status='ready_local' AND remaining_chunks=0 AND metadata_state=$1
             AND thumbnail_state='pending' FROM jobs WHERE job_id='translated'"
        )
        .bind(metadata)
        .fetch_one(pool)
        .await
        .unwrap());
        let active = sqlx::query_scalar::<_, String>(
            "SELECT stage FROM stage_tasks WHERE job_id='translated' AND stage IN ('metadata','thumbnail')
             AND status IN ('pending','leased')"
        ).fetch_all(pool).await.unwrap();
        assert_eq!(active, vec![stage]);
    }
}

#[tokio::test]
async fn running_side_retry_rechecks_delivery_after_review() {
    use super::local_graph::claim;
    let (_volume, store, app) = translated_fixture().await;
    let pool = store.pool();
    let t = claim(&app, &["metadata"], 1).await.pop().unwrap();
    let failure = json!({"task_id":t.task_id,"lease_id":t.lease_id,"fencing_token":t.fencing_token,"error_kind":"permanent"});
    assert_eq!(
        send(&app, "POST", "/internal/workers/fail", failure)
            .await
            .0,
        StatusCode::OK
    );
    sqlx::query("INSERT INTO stage_tasks(job_id,stage,scope_type,item_key,language,status,job_revision,artifacts)
        VALUES('translated','final_concat','job','final/vi','vi','done',0,jsonb_build_object('path','vi.mp4'))")
        .execute(pool).await.unwrap();
    sqlx::query("UPDATE jobs SET status='running' WHERE job_id='translated'")
        .execute(pool)
        .await
        .unwrap();
    let review = reviews(&app).await;
    let task = review
        .as_array()
        .unwrap()
        .iter()
        .find(|r| r["task_id"] == t.task_id)
        .unwrap();
    assert_eq!(task["can_retry"], true);
    let snapshot = || {
        sqlx::query_scalar::<_, Value>(
            "SELECT jsonb_build_array(to_jsonb(j),
                (SELECT jsonb_agg(to_jsonb(s) ORDER BY id) FROM stage_tasks s WHERE s.job_id=j.job_id),
                (SELECT jsonb_agg(to_jsonb(d) ORDER BY delivery_id) FROM delivery_items d WHERE d.job_id=j.job_id))
             FROM jobs j WHERE job_id='translated'",
        ).fetch_one(pool)
    };
    for (state, external) in [
        ("confirmed", None),
        ("cancelled", Some("external-reference")),
    ] {
        sqlx::query("INSERT INTO delivery_items(job_id,destination,platform,final_artifact_key,intent_key,state,publication_intent,external_id)
            VALUES('translated','vi','youtube','vi.mp4','running-vi',$1,'review:vi',$2)
            ON CONFLICT(intent_key) DO UPDATE SET state=excluded.state, external_id=excluded.external_id")
            .bind(state).bind(external).execute(pool).await.unwrap();
        let before = snapshot().await.unwrap();
        let current = reviews(&app).await;
        let blocked = current
            .as_array()
            .unwrap()
            .iter()
            .find(|r| r["task_id"] == t.task_id)
            .unwrap();
        assert_eq!(blocked["can_retry"], false);
        assert_eq!(blocked["blocked_reason"], "review_delivery");
        assert_eq!(submit(&app, task).await.0, StatusCode::CONFLICT);
        assert_eq!(before, snapshot().await.unwrap());
    }
}
