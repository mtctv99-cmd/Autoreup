//! Upload / Delivery Worker binary.
//! Polls `delivery_items` due for submission, holds exclusive `profile_leases`,
//! executes the idempotent delivery state machine (`dry-run` by default, or external
//! browser/API sidecar via `--adapter-cmd`).

use std::sync::Arc;
use std::time::Duration;

use delivery::{
    acquire_profile_lease, execute_delivery_item, release_profile_lease, CommandUploadAdapter,
    DryRunUploadAdapter, UploadAdapter,
};
use serde_json::json;
use sqlx::{PgPool, Row};

fn arg_or_env(args: &[String], flag: &str, env_name: &str) -> Option<String> {
    args.windows(2)
        .find(|w| w[0] == flag)
        .map(|w| w[1].clone())
        .or_else(|| std::env::var(env_name).ok().filter(|v| !v.is_empty()))
}

fn has_flag(args: &[String], flag: &str) -> bool {
    args.iter().any(|a| a == flag)
}

struct DueItem {
    delivery_id: i64,
    profile_id: String,
}

async fn fetch_due(pool: &PgPool, limit: i64) -> Result<Vec<DueItem>, sqlx::Error> {
    let rows = sqlx::query(
        "SELECT delivery_id, profile_id FROM delivery_items \
         WHERE state IN ('ready', 'retry_wait', 'unknown') \
           AND (next_retry_at IS NULL OR next_retry_at <= clock_timestamp()) \
         ORDER BY delivery_id ASC LIMIT $1",
    )
    .bind(limit)
    .fetch_all(pool)
    .await?;
    Ok(rows
        .into_iter()
        .map(|r| DueItem {
            delivery_id: r.get("delivery_id"),
            profile_id: r.get("profile_id"),
        })
        .collect())
}

#[tokio::main]
async fn main() {
    let args: Vec<String> = std::env::args().collect();
    let database_url = arg_or_env(&args, "--database-url", "PGRUST_DATABASE_URL")
        .expect("PGRUST_DATABASE_URL or --database-url required");
    let worker_id = arg_or_env(&args, "--worker-id", "PGRUST_UPLOAD_WORKER_ID")
        .unwrap_or_else(|| format!("upload-worker-{}", std::process::id()));
    let poll_ms = arg_or_env(&args, "--poll-ms", "PGRUST_UPLOAD_POLL_MS")
        .and_then(|v| v.parse::<u64>().ok())
        .unwrap_or(1_000);
    let lease_ttl_secs = arg_or_env(&args, "--profile-lease-ttl", "PGRUST_PROFILE_LEASE_TTL")
        .and_then(|v| v.parse::<i64>().ok())
        .unwrap_or(120);
    let once = has_flag(&args, "--once");

    let adapter: Arc<dyn UploadAdapter> =
        match arg_or_env(&args, "--adapter-cmd", "PGRUST_UPLOAD_ADAPTER_CMD") {
            Some(program) => {
                let timeout =
                    arg_or_env(&args, "--adapter-timeout", "PGRUST_UPLOAD_ADAPTER_TIMEOUT")
                        .and_then(|v| v.parse().ok())
                        .unwrap_or(300);
                Arc::new(CommandUploadAdapter::new(program, Vec::new(), timeout))
            }
            None => Arc::new(DryRunUploadAdapter),
        };

    let pool = PgPool::connect(&database_url)
        .await
        .expect("connect PostgreSQL database");

    loop {
        let mut processed = 0usize;
        match fetch_due(&pool, 16).await {
            Ok(items) => {
                for item in items {
                    let profile_lease = if item.profile_id.trim().is_empty() {
                        None
                    } else {
                        let exists: bool = sqlx::query_scalar(
                            "SELECT EXISTS(SELECT 1 FROM browser_profiles WHERE profile_id = $1)",
                        )
                        .bind(&item.profile_id)
                        .fetch_one(&pool)
                        .await
                        .unwrap_or(false);
                        if !exists {
                            None
                        } else {
                            match acquire_profile_lease(
                                &pool,
                                &item.profile_id,
                                &worker_id,
                                lease_ttl_secs,
                            )
                            .await
                            {
                                Ok(Some(lease)) => Some(lease),
                                Ok(None) => {
                                    // Another upload worker holds this profile; try again next poll.
                                    continue;
                                }
                                Err(err) => {
                                    eprintln!(
                                        "[{worker_id}] profile lease error profile={}: {err}",
                                        item.profile_id
                                    );
                                    continue;
                                }
                            }
                        }
                    };

                    let result = execute_delivery_item(
                        &pool,
                        adapter.as_ref(),
                        item.delivery_id,
                        &worker_id,
                    )
                    .await;
                    if let Some(lease) = &profile_lease {
                        if let Err(err) = release_profile_lease(&pool, lease).await {
                            eprintln!(
                                "[{worker_id}] release profile lease error profile={}: {err}",
                                item.profile_id
                            );
                        }
                    }
                    match result {
                        Ok(state) => {
                            processed += 1;
                            println!(
                                "{}",
                                json!({
                                    "worker": "upload",
                                    "worker_id": worker_id,
                                    "delivery_id": item.delivery_id,
                                    "state": format!("{state:?}").to_ascii_lowercase(),
                                })
                            );
                        }
                        Err(err) => {
                            eprintln!("[{worker_id}] delivery={} error: {err}", item.delivery_id)
                        }
                    }
                }
            }
            Err(err) => eprintln!("[{worker_id}] fetch due deliveries error: {err}"),
        }
        if once {
            if processed == 0 {
                break;
            }
            // Process one full pass in --once mode.
            break;
        }
        tokio::time::sleep(Duration::from_millis(poll_ms.max(100))).await;
    }
}
