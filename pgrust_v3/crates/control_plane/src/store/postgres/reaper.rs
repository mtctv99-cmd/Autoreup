//! Internal lease-reaping helpers invoked by `doctor.rs` (the unified replacement for legacy recovery).

use sqlx::{Postgres, Row, Transaction};
use uuid::Uuid;

use super::{local_graph, map_err, parse_stage, PgStore};
use crate::StoreError;

impl PgStore {
    pub(super) async fn schedule_retry(
        tx: &mut Transaction<'_, Postgres>,
        task: i64,
        previous: u32,
        code: &str,
        message: &str,
    ) -> Result<(u32, &'static str), StoreError> {
        let (count, delay) = local_graph::transient_retry(previous);
        let status = if delay.is_some() {
            "pending"
        } else {
            "dead_letter"
        };
        sqlx::query(
            "UPDATE stage_tasks SET status = $1, retry_count = $2, \
             run_after = clock_timestamp() + ($3::bigint * interval '1 millisecond'), \
             last_error_code = $4, last_error_msg = $5, updated_at = now() WHERE id = $6",
        )
        .bind(status)
        .bind(count as i32)
        .bind(delay.unwrap_or(0))
        .bind(code)
        .bind(message)
        .bind(task)
        .execute(&mut **tx)
        .await
        .map_err(map_err)?;
        Ok((count, status))
    }

    pub(super) async fn quarantine_slots(
        tx: &mut Transaction<'_, Postgres>,
        lease: Uuid,
        fencing: i64,
    ) -> Result<(), StoreError> {
        sqlx::query(
            "UPDATE nvenc_slots SET quarantined=true, quarantine_lease_id=lease_id, task_id=NULL, lease_id = NULL, fencing_token = NULL, \
             worker_id = NULL, expires_at = NULL WHERE lease_id = $1 AND fencing_token = $2",
        )
        .bind(lease)
        .bind(fencing)
        .execute(&mut **tx)
        .await
        .map_err(map_err)?;
        Ok(())
    }

    pub(super) async fn release_slots(
        tx: &mut Transaction<'_, Postgres>,
        lease: Uuid,
        fencing: i64,
    ) -> Result<(), StoreError> {
        sqlx::query(
            "UPDATE nvenc_slots SET task_id = NULL, lease_id = NULL, fencing_token = NULL, \
             worker_id = NULL, expires_at = NULL WHERE lease_id = $1 AND fencing_token = $2",
        )
        .bind(lease)
        .bind(fencing)
        .execute(&mut **tx)
        .await
        .map_err(map_err)?;
        Ok(())
    }

    pub(super) async fn reap_expired_tx(
        tx: &mut Transaction<'_, Postgres>,
    ) -> Result<usize, StoreError> {
        let mut candidates: Vec<(String, i64)> = sqlx::query_as(
            "SELECT t.job_id, t.id FROM stage_leases l JOIN stage_tasks t ON t.id = l.task_id \
             WHERE l.expires_at <= now() ORDER BY l.expires_at, l.task_id LIMIT 128",
        )
        .fetch_all(&mut **tx)
        .await
        .map_err(map_err)?;
        candidates.sort_unstable();
        let mut reaped = 0;
        let mut jobs = std::collections::BTreeSet::new();
        for (job, task) in candidates {
            if sqlx::query_scalar::<_, String>(
                "SELECT job_id FROM jobs WHERE job_id = $1 FOR NO KEY UPDATE SKIP LOCKED",
            )
            .bind(&job)
            .fetch_optional(&mut **tx)
            .await
            .map_err(map_err)?
            .is_none()
            {
                continue;
            }
            let row = sqlx::query(
                "SELECT l.lease_id, l.fencing_token, t.stage, t.language, t.item_key, t.retry_count \
                 FROM stage_leases l JOIN stage_tasks t ON t.id = l.task_id \
                 WHERE t.id = $1 AND l.expires_at <= clock_timestamp() AND t.status = 'leased' \
                 FOR UPDATE OF t, l",
            )
            .bind(task)
            .fetch_optional(&mut **tx)
            .await
            .map_err(map_err)?;
            let Some(row) = row else { continue };
            let lease: Uuid = row.try_get("lease_id").map_err(map_err)?;
            let fencing: i64 = row.try_get("fencing_token").map_err(map_err)?;
            let stage = parse_stage(row.try_get("stage").map_err(map_err)?)?;
            Self::quarantine_slots(tx, lease, fencing).await?;
            sqlx::query(
                "UPDATE task_attempts SET status = 'expired', error_class = 'transient', \
                 error_code = 'lease_expired', finished_at = clock_timestamp() \
                 WHERE task_id = $1 AND lease_id = $2 AND fencing_token = $3 AND finished_at IS NULL",
            )
            .bind(task)
            .bind(lease)
            .bind(fencing)
            .execute(&mut **tx)
            .await
            .map_err(map_err)?;
            sqlx::query("DELETE FROM stage_leases WHERE task_id = $1")
                .bind(task)
                .execute(&mut **tx)
                .await
                .map_err(map_err)?;
            let (_, status) = Self::schedule_retry(
                tx,
                task,
                row.try_get::<i32, _>("retry_count").map_err(map_err)? as u32,
                "lease_expired",
                "",
            )
            .await?;
            Self::insert_event_tx(
                tx,
                &job,
                Some(task),
                stage,
                row.try_get("language").map_err(map_err)?,
                row.try_get("item_key").map_err(map_err)?,
                "leased",
                status,
                "reaper",
                Some(fencing),
                Some("lease_expired"),
                None,
                &serde_json::json!({"reason":"lease_expired"}),
            )
            .await?;
            if status == "dead_letter" {
                jobs.insert(job);
            }
            reaped += 1;
        }
        for job in jobs {
            Self::refresh_graph_job(tx, &job).await?;
        }
        Ok(reaped)
    }
}
