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
    async fn submit(&self, item: &DeliveryItemRow) -> UploadOutcome;
    async fn reconcile(&self, item: &DeliveryItemRow) -> ReconcileOutcome;
}

/// Safe non-network dry-run adapter (never publishes real videos).
pub struct DryRunUploadAdapter;

#[async_trait]
impl UploadAdapter for DryRunUploadAdapter {
    async fn submit(&self, item: &DeliveryItemRow) -> UploadOutcome {
        UploadOutcome::Confirmed {
            external_id: format!("dryrun:{}:{}", item.platform, item.delivery_id),
            evidence: json!({ "dry_run": true, "intent_key": item.intent_key }),
        }
    }

    async fn reconcile(&self, item: &DeliveryItemRow) -> ReconcileOutcome {
        ReconcileOutcome::Confirmed {
            external_id: format!("dryrun:{}:{}", item.platform, item.delivery_id),
            evidence: json!({ "dry_run_reconciled": true }),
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
    let mut tx = pool.begin().await?;
    let row = sqlx::query(
        "SELECT delivery_id, job_id, destination, profile_id, platform, series_key, \
                episode_number, final_revision, final_artifact_key, intent_key, state, \
                external_id, retry_count \
         FROM delivery_items WHERE delivery_id = $1 FOR UPDATE",
    )
    .bind(delivery_id)
    .fetch_one(&mut *tx)
    .await?;

    let current = parse_delivery_state(row.get("state"))?;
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
            match adapter.reconcile(&item).await {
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
            match adapter.submit(&item).await {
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
    validate_delivery_transition(from_state, next_state)
        .map_err(|e| PlannerError::Transition(e.to_string()))?;

    let mut tx2 = pool.begin().await?;
    sqlx::query(
        "INSERT INTO delivery_attempts (delivery_id, worker_id, outcome, external_id, error_message, response_evidence, finished_at) \
         VALUES ($1, $2, $3, $4, $5, $6, clock_timestamp())",
    )
    .bind(delivery_id)
    .bind(worker_id)
    .bind(outcome_str)
    .bind(&ext_id)
    .bind(&err_msg)
    .bind(&evidence)
    .execute(&mut *tx2)
    .await?;

    sqlx::query(
        "UPDATE delivery_items SET \
           state = $2, \
           external_id = COALESCE($3, external_id), \
           platform_evidence = CASE WHEN $4::jsonb <> '{}'::jsonb THEN $4::jsonb ELSE platform_evidence END, \
           last_error = $5, \
           retry_count = CASE WHEN $2 IN ('retry_wait', 'unknown') THEN retry_count + 1 ELSE retry_count END, \
           next_retry_at = CASE WHEN $6 > 0 THEN clock_timestamp() + ($6::bigint * interval '1 millisecond') ELSE NULL END, \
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
