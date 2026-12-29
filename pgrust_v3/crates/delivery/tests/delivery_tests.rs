use std::sync::{
    atomic::{AtomicUsize, Ordering},
    Arc,
};

use async_trait::async_trait;
use delivery::{
    acquire_profile_lease, execute_delivery_item, export_manifest_compat, plan_delivery_items,
    release_profile_lease, DeliveryDestination, DeliveryItemRow, DryRunUploadAdapter,
    ReconcileOutcome, SeriesContext, UploadAdapter, UploadOutcome,
};
use domain::delivery::DeliveryState;
use serde_json::json;
use sqlx::postgres::PgPoolOptions;

async fn test_pool() -> Option<sqlx::PgPool> {
    let url = std::env::var("PGRUST_TEST_DATABASE_URL").ok()?;
    let options = url.parse::<sqlx::postgres::PgConnectOptions>().unwrap();
    assert_eq!(
        options.get_host(),
        "127.0.0.1",
        "disposable local database only"
    );
    Some(
        PgPoolOptions::new()
            .max_connections(4)
            .connect(&url)
            .await
            .unwrap(),
    )
}

struct AmbiguousThenConfirmedAdapter {
    submits: AtomicUsize,
    reconciles: AtomicUsize,
}

#[async_trait]
impl UploadAdapter for AmbiguousThenConfirmedAdapter {
    async fn submit(&self, _item: &DeliveryItemRow) -> UploadOutcome {
        self.submits.fetch_add(1, Ordering::SeqCst);
        UploadOutcome::AmbiguousUnknown {
            reason: "connection reset after upload POST".into(),
        }
    }

    async fn reconcile(&self, item: &DeliveryItemRow) -> ReconcileOutcome {
        self.reconciles.fetch_add(1, Ordering::SeqCst);
        ReconcileOutcome::Confirmed {
            external_id: format!("yt_video_{}", item.delivery_id),
            evidence: json!({"reconciled_via": "youtube.videos.list"}),
        }
    }
}

async fn seed_job(pool: &sqlx::PgPool, job_id: &str) {
    sqlx::query(
        "INSERT INTO jobs (job_id, source_url, title, target_languages, num_chunks, remaining_chunks) \
         VALUES ($1, 'sample.mp4', 'Delivery Test', '[\"vi\"]'::jsonb, 1, 0) ON CONFLICT DO NOTHING",
    )
    .bind(job_id)
    .execute(pool)
    .await
    .unwrap();
}

// Keep both races inside T11 to avoid racing its own global flag changes.
async fn assert_drain_wins(
    pool: &sqlx::PgPool,
    adapter: &AmbiguousThenConfirmedAdapter,
    id: i64,
    mut drain: sqlx::Transaction<'_, sqlx::Postgres>,
) {
    // Observe a real waiter before committing so late scheduling cannot mask a race.
    let acknowledge = async move {
        loop {
            let waiting: bool = sqlx::query_scalar(
                "SELECT EXISTS (SELECT 1 FROM pg_locks WHERE NOT granted
                 AND pg_backend_pid()=ANY(pg_blocking_pids(pid)))",
            )
            .fetch_one(&mut *drain)
            .await
            .unwrap();
            if waiting {
                break;
            }
            tokio::time::sleep(std::time::Duration::from_millis(10)).await;
        }
        drain.commit().await.unwrap();
    };
    let (state, ()) = tokio::time::timeout(std::time::Duration::from_secs(10), async {
        tokio::join!(execute_delivery_item(pool, adapter, id, "up1"), acknowledge)
    })
    .await
    .expect("delivery did not serialize with drain");
    assert_eq!(state.unwrap(), DeliveryState::Ready);
    assert_eq!(adapter.submits.load(Ordering::SeqCst), 0);
    let state: String = sqlx::query_scalar("SELECT state FROM delivery_items WHERE delivery_id=$1")
        .bind(id)
        .fetch_one(pool)
        .await
        .unwrap();
    assert_eq!(state, "ready");
}

#[tokio::test]
async fn t11_unknown_reconciliation_prevents_duplicate_upload_and_series_unblocks() {
    let Some(pool) = test_pool().await else {
        return;
    };
    let pid = std::process::id();
    let j1 = format!("deliv_ep1_{pid}");
    let j2 = format!("deliv_ep2_{pid}");
    seed_job(&pool, &j1).await;
    seed_job(&pool, &j2).await;

    let series_key = format!("series_{pid}");
    let dest = DeliveryDestination {
        destination: format!("chan_{pid}"),
        profile_id: format!("prof_{pid}"),
        platform: "youtube".into(),
        publication_intent: "default".into(),
    };

    sqlx::query("INSERT INTO browser_profiles(profile_id,name,platform) VALUES ($1,'Test','youtube') ON CONFLICT DO NOTHING").bind(&dest.profile_id).execute(&pool).await.unwrap();
    // Plan episode 1 (Ready) and episode 2 (Blocked behind episode 1)
    let ep1 = plan_delivery_items(
        &pool,
        &j1,
        1,
        "attempts/1/0/a/output.mp4",
        std::slice::from_ref(&dest),
        Some(&SeriesContext {
            series_key: series_key.clone(),
            episode_number: 1,
        }),
    )
    .await
    .unwrap();
    assert_eq!(ep1[0].state, DeliveryState::Ready);

    // Idempotent re-plan returns same row without duplicate
    let ep1_again = plan_delivery_items(
        &pool,
        &j1,
        1,
        "attempts/1/0/a/output.mp4",
        std::slice::from_ref(&dest),
        Some(&SeriesContext {
            series_key: series_key.clone(),
            episode_number: 1,
        }),
    )
    .await
    .unwrap();
    assert_eq!(ep1_again[0].delivery_id, ep1[0].delivery_id);

    let ep2 = plan_delivery_items(
        &pool,
        &j2,
        1,
        "attempts/2/0/b/output.mp4",
        &[dest],
        Some(&SeriesContext {
            series_key: series_key.clone(),
            episode_number: 2,
        }),
    )
    .await
    .unwrap();
    assert_eq!(ep2[0].state, DeliveryState::Blocked);

    // Blocked episode 2 refuses submit
    let dry = DryRunUploadAdapter;
    let st_blocked = execute_delivery_item(&pool, &dry, ep2[0].delivery_id, "up1")
        .await
        .unwrap();
    assert_eq!(st_blocked, DeliveryState::Blocked);

    // Episode 1 submits -> AmbiguousUnknown -> reconciles -> Confirmed (submit_count == 1, NO duplicate submit!)
    let adapter = Arc::new(AmbiguousThenConfirmedAdapter {
        submits: AtomicUsize::new(0),
        reconciles: AtomicUsize::new(0),
    });
    let id = ep1[0].delivery_id;
    assert_eq!(
        execute_delivery_item(&pool, &dry, id, "up1").await.unwrap(),
        DeliveryState::Ready
    );
    let mut drain = pool.begin().await.unwrap();
    sqlx::query("UPDATE jobs SET draining=true, admission_parked=true WHERE job_id=$1")
        .bind(&j1)
        .execute(&mut *drain)
        .await
        .unwrap();
    assert_drain_wins(&pool, adapter.as_ref(), id, drain).await;
    sqlx::query("UPDATE jobs SET draining=false WHERE job_id=$1")
        .bind(&j1)
        .execute(&pool)
        .await
        .unwrap();
    let mut drain = pool.begin().await.unwrap();
    sqlx::query("SELECT pg_advisory_xact_lock(712190001::bigint)")
        .execute(&mut *drain)
        .await
        .unwrap();
    sqlx::query(
        "INSERT INTO control_plane_flags(key,value) VALUES ('draining_all','true'::jsonb)
         ON CONFLICT (key) DO UPDATE SET value=EXCLUDED.value",
    )
    .execute(&mut *drain)
    .await
    .unwrap();
    assert_drain_wins(&pool, adapter.as_ref(), id, drain).await;
    sqlx::query("DELETE FROM control_plane_flags WHERE key='draining_all'")
        .execute(&pool)
        .await
        .unwrap();
    let s1 = execute_delivery_item(&pool, adapter.as_ref(), ep1[0].delivery_id, "up1")
        .await
        .unwrap();
    assert_eq!(s1, DeliveryState::Unknown);
    assert_eq!(
        execute_delivery_item(&pool, &dry, id, "up1").await.unwrap(),
        DeliveryState::Unknown
    );
    sqlx::query("UPDATE delivery_items SET next_retry_at=NULL WHERE delivery_id=$1")
        .bind(id)
        .execute(&pool)
        .await
        .unwrap();
    let s2 = execute_delivery_item(&pool, adapter.as_ref(), ep1[0].delivery_id, "up1")
        .await
        .unwrap();
    assert_eq!(s2, DeliveryState::Confirmed);
    assert_eq!(adapter.submits.load(Ordering::SeqCst), 1);
    assert_eq!(adapter.reconciles.load(Ordering::SeqCst), 1);

    // Confirming episode 1 automatically unblocked episode 2 -> Ready, without a dry-run confirmation.
    let s_ep2 = execute_delivery_item(&pool, &dry, ep2[0].delivery_id, "up1")
        .await
        .unwrap();
    assert_eq!(s_ep2, DeliveryState::Ready);
    sqlx::query("UPDATE delivery_items SET state='submitting' WHERE delivery_id=$1")
        .bind(ep2[0].delivery_id)
        .execute(&pool)
        .await
        .unwrap();
    sqlx::query("INSERT INTO control_plane_flags(key,value) VALUES('draining_all','true'::jsonb) ON CONFLICT(key) DO UPDATE SET value=EXCLUDED.value").execute(&pool).await.unwrap();
    assert_eq!(execute_delivery_item(&pool, &dry, ep2[0].delivery_id, "restart").await.unwrap(), DeliveryState::Submitting);
    assert_eq!(
        execute_delivery_item(&pool, adapter.as_ref(), ep2[0].delivery_id, "restart")
            .await
            .unwrap(),
        DeliveryState::Confirmed
    );
    assert_eq!(adapter.submits.load(Ordering::SeqCst), 1);
    assert_eq!(adapter.reconciles.load(Ordering::SeqCst), 2);

    sqlx::query("DELETE FROM control_plane_flags WHERE key='draining_all'")
        .execute(&pool)
        .await
        .unwrap();
    let manifest = export_manifest_compat(&ep1);
    assert_eq!(manifest["authoritative"], false);
}

#[tokio::test]
async fn t12_profile_lease_prevents_concurrent_same_profile_upload() {
    let Some(pool) = test_pool().await else {
        return;
    };
    let profile_id = format!("fb_prof_{}", std::process::id());
    sqlx::query(
        "INSERT INTO browser_profiles (profile_id, name, platform, business_asset_id) \
         VALUES ($1, 'FB Page', 'facebook', 'asset_123') ON CONFLICT DO NOTHING",
    )
    .bind(&profile_id)
    .execute(&pool)
    .await
    .unwrap();

    let (l1, l2) = tokio::join!(
        acquire_profile_lease(&pool, &profile_id, "worker_a", 60),
        acquire_profile_lease(&pool, &profile_id, "worker_b", 60),
    );
    let l1 = l1.unwrap();
    let l2 = l2.unwrap();
    assert_ne!(
        l1.is_some(),
        l2.is_some(),
        "strictly one worker acquires profile lease"
    );

    let held = l1.or(l2).unwrap();
    assert!(
        acquire_profile_lease(&pool, &profile_id, &held.owner_worker_id, 60)
            .await
            .unwrap()
            .is_none()
    );
    assert!(release_profile_lease(&pool, &held).await.unwrap());
    let reacquired = acquire_profile_lease(&pool, &profile_id, "worker_b", 60)
        .await
        .unwrap();
    assert!(reacquired.is_some());
}
