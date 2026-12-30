use async_trait::async_trait;
use domain::delivery::{validate_delivery_transition, DeliveryState};
use serde_json::{json, Value};
use sqlx::{PgPool, Row};

use crate::planner::{delivery_state_str, parse_delivery_state, DeliveryItemRow, PlannerError};

#[derive(Debug, Clone)]
pub enum UploadOutcome {
    Confirmed {
        external_id: String,
        evidence: Value,
    },
    AmbiguousUnknown {
        reason: String,
    },
    Retryable {
        reason: String,
        retry_after_ms: i64,
    },
    Permanent {
        reason: String,
    },
}

#[derive(Debug, Clone)]
pub enum ReconcileOutcome {
    Confirmed {
        external_id: String,
        evidence: Value,
    },
    NotFoundOnRemote,
    RetryLater {
        reason: String,
    },
}

#[async_trait]
pub trait UploadAdapter: Send + Sync {
    fn dry_run(&self) -> bool {
        false
    }
    fn timeout_secs(&self) -> u64 {
        300
    }
    async fn submit(&self, item: &DeliveryItemRow) -> UploadOutcome;
    async fn reconcile(&self, item: &DeliveryItemRow) -> ReconcileOutcome;
}

/// Safe non-network dry-run adapter (never publishes real videos).
pub struct DryRunUploadAdapter;

#[async_trait]
impl UploadAdapter for DryRunUploadAdapter {
    fn dry_run(&self) -> bool {
        true
    }
    async fn submit(&self, _: &DeliveryItemRow) -> UploadOutcome {
        UploadOutcome::AmbiguousUnknown {
            reason: "dry run: no upload performed".into(),
        }
    }
    async fn reconcile(&self, _: &DeliveryItemRow) -> ReconcileOutcome {
        ReconcileOutcome::RetryLater {
            reason: "dry run: no remote evidence".into(),
        }
    }
}

/// Executes one delivery item safely:
/// - `Ready` / `RetryWait` -> transitions to `Submitting` -> calls `adapter.submit()`
/// - `Unknown` -> NEVER blind-retries `submit()`; calls `adapter.reconcile()` first (`T11`)
/// - On `Confirmed` -> unblocks `episode_number + 1` in the same series & destination.
pub async fn execute_delivery_item(
    pool: &PgPool,
    adapter: &dyn UploadAdapter,
    delivery_id: i64,
    worker_id: &str,
) -> Result<DeliveryState, PlannerError> {
    execute_with_ttl(pool, adapter, delivery_id, worker_id, 120).await
}

pub async fn execute_with_ttl(
    pool: &PgPool,
    adapter: &dyn UploadAdapter,
    delivery_id: i64,
    worker_id: &str,
    requested_ttl: i64,
) -> Result<DeliveryState, PlannerError> {
    execute_with_policy(pool, adapter, delivery_id, worker_id, requested_ttl, false).await
}

pub async fn execute_with_policy(
    pool: &PgPool,
    adapter: &dyn UploadAdapter,
    delivery_id: i64,
    worker_id: &str,
    requested_ttl: i64,
    operator_only: bool,
) -> Result<DeliveryState, PlannerError> {
    let (profile, state): (String, String) =
        sqlx::query_as("SELECT profile_id, state FROM delivery_items WHERE delivery_id = $1")
            .bind(delivery_id)
            .fetch_one(pool)
            .await?;
    let current = parse_delivery_state(&state)?;
    if adapter.dry_run()
        || current.is_terminal()
        || matches!(current, DeliveryState::Blocked | DeliveryState::Planned)
    {
        return Ok(current);
    }
    let timeout = adapter.timeout_secs().clamp(1, 3600);
    let ttl = requested_ttl.max(timeout as i64 + 60);
    let Some(lease) = crate::acquire_profile_lease(pool, &profile, worker_id, ttl).await? else {
        return Err(PlannerError::Invalid(
            "upload profile missing or busy".into(),
        ));
    };
    let result = execute_leased(pool, adapter, delivery_id, &lease, timeout, operator_only).await;
    crate::release_profile_lease(pool, &lease).await?;
    result
}

async fn verify_lease(
    tx: &mut sqlx::Transaction<'_, sqlx::Postgres>,
    lease: &crate::ProfileLease,
    seconds: i64,
) -> Result<(), PlannerError> {
    let valid = sqlx::query("SELECT 1 FROM profile_leases WHERE profile_id=$1 AND lease_id=$2 AND fencing_token=$3 AND expires_at > clock_timestamp() + ($4::bigint * interval '1 second') FOR UPDATE")
        .bind(&lease.profile_id).bind(lease.lease_id).bind(lease.fencing_token).bind(seconds).fetch_optional(&mut **tx).await?;
    if valid.is_none() {
        return Err(PlannerError::Invalid("lost profile lease".into()));
    }
    Ok(())
}

async fn execute_leased(
    pool: &PgPool,
    adapter: &dyn UploadAdapter,
    delivery_id: i64,
    lease: &crate::ProfileLease,
    timeout: u64,
    operator_only: bool,
) -> Result<DeliveryState, PlannerError> {
    let worker_id = &lease.owner_worker_id;
    let mut tx = pool.begin().await?;
    // Match control_plane admission and rollback order: global gate, job,
    // delivery, profile lease. Shared locks allow concurrent admissions but
    // conflict with global drain's exclusive gate and the job drain UPDATE.
    sqlx::query("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
        .execute(&mut *tx)
        .await?;
    sqlx::query("SELECT pg_advisory_xact_lock_shared(712190001::bigint)")
        .execute(&mut *tx)
        .await?;
    let locked_job: String = sqlx::query_scalar(
        "SELECT j.job_id FROM jobs j JOIN delivery_items d ON d.job_id=j.job_id
         WHERE d.delivery_id=$1 FOR SHARE OF j",
    )
    .bind(delivery_id)
    .fetch_one(&mut *tx)
    .await?;

    // Read eligibility in a fresh statement after both waits. Hold the gates
    // through intent commit only. Interrupted uploads can still reconcile.
    let row = sqlx::query(&format!(
        "SELECT delivery_id, job_id, destination, profile_id, platform, series_key, \
                episode_number, final_revision, final_artifact_key, intent_key, state, \
                external_id, retry_count, (SELECT o.payload FROM outbox o WHERE o.dedup_key='delivery.authorized:'||d.intent_key) AS publish_authorization, \
            ((NOT $3::bool OR {}) AND (scheduled_at IS NULL OR scheduled_at <= clock_timestamp()) AND \
            (next_retry_at IS NULL OR next_retry_at <= clock_timestamp()) AND \
            (state IN ('submitting','unknown') OR NOT EXISTS (SELECT 1 FROM control_plane_flags WHERE key='draining_all' AND value='true'::jsonb)) AND \
            EXISTS (SELECT 1 FROM jobs j WHERE j.job_id=d.job_id AND (d.state IN ('submitting','unknown') OR NOT j.draining) AND NOT j.is_paused AND j.status NOT IN ('cancelled','failed')) AND \
            EXISTS (SELECT 1 FROM browser_profiles p WHERE p.profile_id=d.profile_id AND p.platform=d.platform AND p.profile_type='upload')) AS eligible \
         FROM delivery_items d WHERE delivery_id = $1 AND job_id = $2 FOR UPDATE",
        crate::approval::OPERATOR_AUTHORIZED_SQL,
    ))
    .bind(delivery_id)
    .bind(&locked_job)
    .bind(operator_only)
    .fetch_one(&mut *tx)
    .await?;

    let current = parse_delivery_state(row.get("state"))?;
    if !row.get::<bool, _>("eligible") || row.get::<String, _>("profile_id") != lease.profile_id {
        return Ok(current);
    }
    verify_lease(&mut tx, lease, timeout as i64).await?;
    // The exclusive profile lease proves the previous worker no longer owns this submission.
    let current = if current == DeliveryState::Submitting {
        sqlx::query("UPDATE delivery_items SET state='unknown', last_error='interrupted submission', updated_at=now() WHERE delivery_id=$1").bind(delivery_id).execute(&mut *tx).await?;
        DeliveryState::Unknown
    } else {
        current
    };
    let item = DeliveryItemRow {
        delivery_id: row.get("delivery_id"),
        job_id: row.get("job_id"),
        destination: row.get("destination"),
        profile_id: row.get("profile_id"),
        platform: row.get("platform"),
        series_key: row.get("series_key"),
        episode_number: row.get("episode_number"),
        final_revision: row.get("final_revision"),
        final_artifact_key: row.get("final_artifact_key"),
        intent_key: row.get("intent_key"),
        state: current,
        external_id: row.get("external_id"),
        retry_count: row.get("retry_count"),
        publish_authorization: row.get("publish_authorization"),
    };

    if matches!(
        current,
        DeliveryState::Confirmed
            | DeliveryState::Failed
            | DeliveryState::Cancelled
            | DeliveryState::Blocked
    ) {
        tx.commit().await?;
        return Ok(current);
    }

    if current != DeliveryState::Unknown {
        validate_delivery_transition(current, DeliveryState::Submitting)
            .map_err(|e| PlannerError::Transition(e.to_string()))?;
        sqlx::query("UPDATE delivery_items SET state = 'submitting', updated_at = now() WHERE delivery_id = $1")
            .bind(delivery_id)
            .execute(&mut *tx)
            .await?;
    }
    tx.commit().await?;

    // Perform adapter I/O outside transaction lock.
    let (next_state, outcome_str, ext_id, err_msg, evidence, retry_ms) =
        if current == DeliveryState::Unknown {
            match tokio::time::timeout(
                std::time::Duration::from_secs(timeout),
                adapter.reconcile(&item),
            )
            .await
            .unwrap_or_else(|_| ReconcileOutcome::RetryLater {
                reason: "reconcile timeout".into(),
            }) {
                ReconcileOutcome::Confirmed {
                    external_id,
                    evidence,
                } => (
                    DeliveryState::Confirmed,
                    "confirmed",
                    Some(external_id),
                    None,
                    evidence,
                    0i64,
                ),
                ReconcileOutcome::NotFoundOnRemote => (
                    DeliveryState::RetryWait,
                    "retry_wait",
                    None,
                    Some("not_found_on_remote".into()),
                    json!({}),
                    5_000,
                ),
                ReconcileOutcome::RetryLater { reason } => (
                    DeliveryState::Unknown,
                    "unknown",
                    None,
                    Some(reason),
                    json!({}),
                    15_000,
                ),
            }
        } else {
            match tokio::time::timeout(
                std::time::Duration::from_secs(timeout),
                adapter.submit(&item),
            )
            .await
            .unwrap_or_else(|_| UploadOutcome::AmbiguousUnknown {
                reason: "submission timeout".into(),
            }) {
                UploadOutcome::Confirmed {
                    external_id,
                    evidence,
                } => (
                    DeliveryState::Confirmed,
                    "confirmed",
                    Some(external_id),
                    None,
                    evidence,
                    0i64,
                ),
                UploadOutcome::AmbiguousUnknown { reason } => (
                    DeliveryState::Unknown,
                    "unknown",
                    None,
                    Some(reason),
                    json!({}),
                    10_000,
                ),
                UploadOutcome::Retryable {
                    reason,
                    retry_after_ms,
                } => (
                    DeliveryState::RetryWait,
                    "retry_wait",
                    None,
                    Some(reason),
                    json!({}),
                    retry_after_ms.max(1000),
                ),
                UploadOutcome::Permanent { reason } => (
                    DeliveryState::Failed,
                    "failed",
                    None,
                    Some(reason),
                    json!({}),
                    0,
                ),
            }
        };

    let from_state = if current == DeliveryState::Unknown {
        DeliveryState::Unknown
    } else {
        DeliveryState::Submitting
    };
    if from_state != next_state {
        validate_delivery_transition(from_state, next_state)
            .map_err(|e| PlannerError::Transition(e.to_string()))?;
    }
    let mut tx2 = pool.begin().await?;
    let active = sqlx::query("SELECT 1 FROM delivery_items WHERE delivery_id=$1 AND state=$2 AND profile_id=$3 FOR UPDATE").bind(delivery_id).bind(from_state.as_str()).bind(&lease.profile_id).fetch_optional(&mut *tx2).await?;
    if active.is_none() {
        return Err(PlannerError::Invalid(
            "delivery changed while adapter was running".into(),
        ));
    }
    verify_lease(&mut tx2, lease, 0).await?;
    sqlx::query(
        "INSERT INTO delivery_attempts (delivery_id, worker_id, outcome, external_id, error_message, response_evidence, finished_at, lease_id) \
         VALUES ($1, $2, $3, $4, $5, $6, clock_timestamp(), $7)",
    )
    .bind(delivery_id)
    .bind(worker_id)
    .bind(outcome_str)
    .bind(&ext_id)
    .bind(&err_msg)
    .bind(&evidence)
    .bind(lease.lease_id)
    .execute(&mut *tx2)
    .await?;

    sqlx::query(
        "UPDATE delivery_items SET \
           state = $2, \
           external_id = COALESCE($3, external_id), \
           platform_evidence = CASE WHEN $4::jsonb <> '{}'::jsonb THEN $4::jsonb ELSE platform_evidence END, \
           last_error = $5, \
           retry_count = CASE WHEN $2 IN ('retry_wait', 'unknown') THEN retry_count + 1 ELSE retry_count END, \
           next_retry_at = CASE WHEN $6::bigint > 0 THEN clock_timestamp() + ($6::bigint * interval '1 millisecond') ELSE NULL END, \
           updated_at = now() \
         WHERE delivery_id = $1",
    )
    .bind(delivery_id)
    .bind(delivery_state_str(next_state))
    .bind(&ext_id)
    .bind(&evidence)
    .bind(&err_msg)
    .bind(retry_ms)
    .execute(&mut *tx2)
    .await?;

    // Unblock episode N+1 when episode N confirms.
    if next_state == DeliveryState::Confirmed {
        if let (Some(series_key), Some(ep)) = (&item.series_key, item.episode_number) {
            sqlx::query(
                "UPDATE delivery_items SET state = 'ready', updated_at = now() \
                 WHERE destination = $1 AND series_key = $2 AND episode_number = $3 AND state = 'blocked'",
            )
            .bind(&item.destination)
            .bind(series_key)
            .bind(ep + 1)
            .execute(&mut *tx2)
            .await?;
        }
        sqlx::query(
            "INSERT INTO outbox (topic, aggregate_id, dedup_key, payload) \
             VALUES ('delivery.confirmed', $1, $2, $3) ON CONFLICT (dedup_key) DO NOTHING",
        )
        .bind(delivery_id.to_string())
        .bind(format!("delivery.confirmed:{}", item.intent_key))
        .bind(json!({
            "delivery_id": delivery_id,
            "external_id": ext_id,
            "destination": item.destination,
            "platform": item.platform,
        }))
        .execute(&mut *tx2)
        .await?;
    }

    tx2.commit().await?;
    Ok(next_state)
}

/// Generates a non-authoritative legacy `manifest.json` compatibility projection from PostgreSQL delivery rows.
pub fn export_manifest_compat(items: &[DeliveryItemRow]) -> Value {
    json!({
        "schema": "autoreup.manifest.compat.v1",
        "authoritative": false,
        "entries": items.iter().map(|i| json!({
            "delivery_id": i.delivery_id,
            "job_id": i.job_id,
            "destination": i.destination,
            "platform": i.platform,
            "final_artifact_key": i.final_artifact_key,
            "intent_key": i.intent_key,
            "state": delivery_state_str(i.state),
            "external_id": i.external_id,
        })).collect::<Vec<_>>()
    })
}
