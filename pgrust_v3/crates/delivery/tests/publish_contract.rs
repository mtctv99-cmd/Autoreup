use delivery::{
    approval::{manual_drafts, review_action, ApproveDelivery, OPERATOR_AUTHORIZED_SQL},
    planner::plan_final_for_review,
};
use serde_json::json;
use sqlx::{PgPool, Row};

// Run only against a migrated disposable local database. No platform I/O.
async fn pool() -> Option<PgPool> {
    let url = std::env::var("PGRUST_TEST_DATABASE_URL").ok()?;
    assert_eq!(
        url.parse::<sqlx::postgres::PgConnectOptions>()
            .unwrap()
            .get_host(),
        "127.0.0.1"
    );
    Some(
        sqlx::postgres::PgPoolOptions::new()
            .max_connections(4)
            .connect(&url)
            .await
            .unwrap(),
    )
}
async fn final_for(pool: &PgPool, job: &str, profile: &str) -> String {
    sqlx::query("INSERT INTO jobs(job_id,source_url,title,target_channels) VALUES($1,'mock.mp4','Reviewed title',$2)")
        .bind(job).bind(json!([profile])).execute(pool).await.unwrap();
    let task: i64 = sqlx::query_scalar("INSERT INTO stage_tasks(job_id,stage,scope_type,item_key,language,status) VALUES($1,'final_concat','job',$1,'vi','done') RETURNING id")
        .bind(job).fetch_one(pool).await.unwrap();
    let key = format!("{job}.mp4");
    sqlx::query("INSERT INTO artifacts(task_id,lease_id,storage_key,size_bytes,sha256) VALUES($1,$2,$3,1,decode($4,'hex'))")
        .bind(task).bind(uuid::Uuid::new_v4()).bind(&key).bind("ab".repeat(32)).execute(pool).await.unwrap();
    let mut tx = pool.begin().await.unwrap();
    plan_final_for_review(&mut tx, job, "vi", 0, &key)
        .await
        .unwrap();
    tx.commit().await.unwrap();
    key
}
#[tokio::test]
async fn approval_cas_and_auto_only_new_final() {
    let Some(pool) = pool().await else {
        eprintln!("SKIP PostgreSQL publish contract, PGRUST_TEST_DATABASE_URL absent");
        return;
    };
    let suffix = uuid::Uuid::new_v4().simple().to_string();
    for platform in ["youtube", "tiktok", "facebook"] {
        let profile = format!("pub-{platform}-{suffix}");
        sqlx::query("INSERT INTO browser_profiles(profile_id,name,platform,profile_type,config) VALUES($1,$1,$2,'upload',$3)")
            .bind(&profile).bind(platform).bind(json!({"delivery_plan_enabled":true,"language":"vi"})).execute(&pool).await.unwrap();
        assert_eq!(
            manual_drafts(&pool, &profile, Some(false)).await.unwrap()["delivery_plan_enabled"],
            false
        );
        let skipped = format!("skip-{platform}-{suffix}");
        final_for(&pool, &skipped, &profile).await;
        assert_eq!(
            manual_drafts(&pool, &profile, Some(true)).await.unwrap()["auto_publish_enabled"],
            false
        );
        assert_eq!(
            manual_drafts(&pool, &profile, None).await.unwrap()["delivery_plan_enabled"],
            true
        );
        assert!(!sqlx::query_scalar::<_, bool>(
            "SELECT EXISTS(SELECT 1 FROM delivery_items WHERE job_id=$1)"
        )
        .bind(&skipped)
        .fetch_one(&pool)
        .await
        .unwrap());
        let job = format!("manual-{platform}-{suffix}");
        let key = final_for(&pool, &job, &profile).await;
        let row =
            sqlx::query("SELECT delivery_id,intent_key,state FROM delivery_items WHERE job_id=$1")
                .bind(&job)
                .fetch_one(&pool)
                .await
                .unwrap();
        assert_eq!(row.get::<String, _>("state"), "planned");
        let req = ApproveDelivery {
            delivery_id: row.get("delivery_id"),
            intent_key: row.get("intent_key"),
            final_revision: 0,
            final_artifact_key: key.clone(),
            sha256: "ab".repeat(32),
            metadata: None,
        };
        let mut stale = req.clone();
        stale.sha256 = "cd".repeat(32);
        assert!(review_action(&pool, Some(stale)).await.is_err());
        let (a, b) = tokio::join!(
            review_action(&pool, Some(req.clone())),
            review_action(&pool, Some(req.clone()))
        );
        let (a, b) = (a.unwrap(), b.unwrap());
        assert_ne!(a["replayed"], b["replayed"]);
        let count: i64 = sqlx::query_scalar("SELECT count(*) FROM outbox WHERE dedup_key=$1")
            .bind(format!("delivery.approved:{}", req.intent_key))
            .fetch_one(&pool)
            .await
            .unwrap();
        assert_eq!(count, 1);
        let authorization: serde_json::Value =
            sqlx::query_scalar("SELECT payload FROM outbox WHERE dedup_key=$1")
                .bind(format!("delivery.authorized:{}", req.intent_key))
                .fetch_one(&pool)
                .await
                .unwrap();
        assert_eq!(authorization["source"], "operator");
        assert_eq!(authorization["sha256"], req.sha256);
        assert_eq!(authorization["channel_id"], profile);
        let check =
            format!("SELECT {OPERATOR_AUTHORIZED_SQL} FROM delivery_items d WHERE job_id=$1");
        let mut tx = pool.begin().await.unwrap();
        for state in ["ready", "retry_wait", "unknown", "submitting"] {
            sqlx::query("UPDATE delivery_items SET state=$2 WHERE delivery_id=$1")
                .bind(req.delivery_id)
                .bind(state)
                .execute(&mut *tx)
                .await
                .unwrap();
            assert!(sqlx::query_scalar::<_, bool>(&check)
                .bind(&job)
                .fetch_one(&mut *tx)
                .await
                .unwrap());
        }
        sqlx::query("DELETE FROM outbox WHERE dedup_key=$1")
            .bind(format!("delivery.approved:{}", req.intent_key))
            .execute(&mut *tx)
            .await
            .unwrap();
        assert!(!sqlx::query_scalar::<_, bool>(&check)
            .bind(&job)
            .fetch_one(&mut *tx)
            .await
            .unwrap());
        tx.rollback().await.unwrap();
        let historical = format!("historical-{platform}-{suffix}");
        let old_key = final_for(&pool, &historical, &profile).await;
        sqlx::query("UPDATE browser_profiles SET config=config||'{\"auto_publish_enabled\":true}'::jsonb WHERE profile_id=$1").bind(&profile).execute(&pool).await.unwrap();
        let mut tx = pool.begin().await.unwrap();
        plan_final_for_review(&mut tx, &historical, "vi", 0, &old_key)
            .await
            .unwrap();
        tx.commit().await.unwrap();
        let old=sqlx::query("SELECT state,EXISTS(SELECT 1 FROM outbox o WHERE o.dedup_key='delivery.authorized:'||d.intent_key) AS authorized FROM delivery_items d WHERE job_id=$1").bind(&historical).fetch_one(&pool).await.unwrap();
        assert_eq!(old.get::<String, _>("state"), "planned");
        assert!(!old.get::<bool, _>("authorized"));
        assert!(manual_drafts(&pool, &profile, Some(true)).await.is_err());
        assert!(manual_drafts(&pool, &profile, Some(false)).await.is_err());
        let auto = format!("auto-{platform}-{suffix}");
        final_for(&pool, &auto, &profile).await;
        let new=sqlx::query("SELECT state,(SELECT payload->>'source' FROM outbox o WHERE o.dedup_key='delivery.authorized:'||d.intent_key) AS source FROM delivery_items d WHERE job_id=$1").bind(&auto).fetch_one(&pool).await.unwrap();
        assert_eq!(new.get::<String, _>("state"), "ready");
        assert_eq!(new.get::<String, _>("source"), "profile_auto");
        assert!(!sqlx::query_scalar::<_, bool>(&check)
            .bind(&auto)
            .fetch_one(&pool)
            .await
            .unwrap());
    }
}
