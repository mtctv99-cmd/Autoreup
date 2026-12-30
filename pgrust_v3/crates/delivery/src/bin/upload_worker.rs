//! Upload / Delivery Worker binary.
//! Polls `delivery_items` due for submission, holds exclusive `profile_leases`,
//! executes the idempotent delivery state machine (`dry-run` by default, or external
//! browser/API sidecar via `--adapter-cmd`).

use std::sync::Arc;
use std::time::Duration;

use delivery::{
    executor::execute_with_policy, CommandUploadAdapter, DryRunUploadAdapter, UploadAdapter,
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
}

async fn fetch_due(
    pool: &PgPool,
    limit: i64,
    operator_only: bool,
) -> Result<Vec<DueItem>, sqlx::Error> {
    let rows = sqlx::query(&format!(
        "SELECT d.delivery_id FROM delivery_items d JOIN jobs j USING(job_id)
         JOIN browser_profiles p ON p.profile_id=d.profile_id AND p.platform=d.platform AND p.profile_type='upload'
         WHERE d.state IN ('ready', 'retry_wait', 'unknown','submitting')
           AND NOT j.is_paused AND j.status NOT IN ('cancelled','failed')
           AND (d.state IN ('submitting','unknown') OR (NOT j.draining AND NOT EXISTS (SELECT 1 FROM control_plane_flags WHERE key='draining_all' AND value='true'::jsonb)))
           AND NOT EXISTS (SELECT 1 FROM profile_leases l WHERE l.profile_id=d.profile_id AND l.expires_at>clock_timestamp())
           AND (d.scheduled_at IS NULL OR d.scheduled_at <= clock_timestamp())
           AND (d.next_retry_at IS NULL OR d.next_retry_at <= clock_timestamp())
           AND (NOT $2::bool OR {})
         ORDER BY delivery_id ASC LIMIT $1",
        delivery::approval::OPERATOR_AUTHORIZED_SQL,
    ))
    .bind(limit)
    .bind(operator_only)
    .fetch_all(pool)
    .await?;
    Ok(rows
        .into_iter()
        .map(|r| DueItem {
            delivery_id: r.get("delivery_id"),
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
    let operator_only = match std::env::var("PGRUST_UPLOAD_OPERATOR_ONLY") {
        Err(std::env::VarError::NotPresent) => false,
        Ok(v) if v == "true" => true,
        Ok(v) if v == "false" => false,
        _ => panic!("invalid PGRUST_UPLOAD_OPERATOR_ONLY"),
    };
    if has_flag(&args, "--operator-only") && !operator_only {
        panic!("--operator-only requires PGRUST_UPLOAD_OPERATOR_ONLY=true");
    }
    let once = has_flag(&args, "--once");

    let adapter: Arc<dyn UploadAdapter> = match (has_flag(&args, "--live")
        && !has_flag(&args, "--dry-run"))
    .then(|| {
        arg_or_env(&args, "--adapter-cmd", "PGRUST_UPLOAD_ADAPTER_CMD")
            .expect("--live requires adapter command")
    }) {
        Some(program) => {
            let timeout = arg_or_env(&args, "--adapter-timeout", "PGRUST_UPLOAD_ADAPTER_TIMEOUT")
                .and_then(|v| v.parse().ok())
                .unwrap_or(300);
            let adapter_args = args
                .windows(2)
                .filter(|w| w[0] == "--adapter-arg")
                .map(|w| w[1].clone())
                .collect();
            Arc::new(CommandUploadAdapter::new(program, adapter_args, timeout))
        }
        None => Arc::new(DryRunUploadAdapter),
    };

    let pool = PgPool::connect(&database_url)
        .await
        .expect("connect PostgreSQL database");

    loop {
        let mut processed = 0usize;
        match fetch_due(&pool, 16, operator_only).await {
            Ok(items) => {
                for item in items {
                    let result = execute_with_policy(
                        &pool,
                        adapter.as_ref(),
                        item.delivery_id,
                        &worker_id,
                        lease_ttl_secs,
                        operator_only,
                    )
                    .await;
                    match result {
                        Ok(state) => {
                            processed += 1;
                            println!(
                                "{}",
                                json!({
                                    "worker": "upload", "dry_run": adapter.dry_run(),
                                    "worker_id": worker_id,
                                    "delivery_id": item.delivery_id,
                                    "state": state.as_str(),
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
