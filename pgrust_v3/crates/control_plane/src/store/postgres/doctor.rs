//! Unified Doctor / Maintenance engine â€” **REPLACES AND INCLUDES legacy `recovery`**.
//!
//! There is no separate recovery service in `pgrust_v3`. Doctor owns all self-healing:
//! expired lease reaping (`reaper.rs`), orphan GPU/NVENC slot cleanup, expired upload
//! `profile_leases` sweep, orphan `task_attempts` closure, stuck non-terminal job rescue,
//! dead-letter reporting, and optional safe orphan artifact GC.

use serde_json::{json, Value};
use sqlx::Row;
use uuid::Uuid;

use super::{map_err, PgStore};
use crate::{AgentActionResult, ArtifactGcRequest, StoreError};

impl PgStore {
    /// Unified read-only Doctor diagnostic report (never mutates DB or files).
    pub(super) async fn doctor_report_pg(&self) -> Result<Value, StoreError> {
        let expired_leases: i64 =
            sqlx::query_scalar("SELECT count(*) FROM stage_leases WHERE expires_at <= now()")
                .fetch_one(&self.pool)
                .await
                .map_err(map_err)?;

        let orphan_gpu_slots: i64 = sqlx::query_scalar(
            "SELECT count(*) FROM nvenc_slots s \
             WHERE s.quarantined OR (s.expires_at IS NOT NULL AND s.expires_at <= now()) \
                OR (s.lease_id IS NOT NULL AND NOT EXISTS ( \
                    SELECT 1 FROM stage_leases l WHERE l.lease_id = s.lease_id))",
        )
        .fetch_one(&self.pool)
        .await
        .map_err(map_err)?;

        let expired_profile_leases: i64 =
            sqlx::query_scalar("SELECT count(*) FROM profile_leases WHERE expires_at <= now()")
                .fetch_one(&self.pool)
                .await
                .map_err(map_err)?;

        let orphan_attempts: i64 = sqlx::query_scalar(
            "SELECT count(*) FROM task_attempts a \
             WHERE a.finished_at IS NULL \
               AND NOT EXISTS (SELECT 1 FROM stage_leases l WHERE l.lease_id = a.lease_id)",
        )
        .fetch_one(&self.pool)
        .await
        .map_err(map_err)?;

        let stuck_rows = sqlx::query(
            "SELECT j.job_id, j.status, j.graph_v1, \
                    (SELECT count(*) FROM stage_tasks t WHERE t.job_id = j.job_id AND t.status = 'done') AS done_cnt, \
                    (SELECT count(*) FROM stage_tasks t WHERE t.job_id = j.job_id AND t.status IN ('failed', 'dead_letter')) AS fail_cnt \
             FROM jobs j \
             WHERE j.status IN ('running', 'waiting_retry', 'interrupted') \
               AND NOT j.is_paused AND NOT j.draining \
               AND NOT EXISTS ( \
                   SELECT 1 FROM stage_tasks t \
                   WHERE t.job_id = j.job_id AND t.status IN ('pending', 'leased') \
               ) \
             ORDER BY j.job_id LIMIT 100",
        )
        .fetch_all(&self.pool)
        .await
        .map_err(map_err)?;

        let stuck_jobs: Vec<Value> = stuck_rows
            .into_iter()
            .map(|r| {
                json!({
                    "job_id": r.get::<String, _>("job_id"),
                    "status": r.get::<String, _>("status"),
                    "graph_v1": r.get::<bool, _>("graph_v1"),
                    "done_tasks": r.get::<i64, _>("done_cnt"),
                    "failed_tasks": r.get::<i64, _>("fail_cnt"),
                })
            })
            .collect();

        let dl_rows = sqlx::query(
            "SELECT t.stage, COALESCE(NULLIF(t.last_error_code, ''), 'unknown') AS err_code, count(*) AS cnt \
             FROM stage_tasks t JOIN jobs j ON j.job_id = t.job_id \
             WHERE t.status = 'dead_letter' \
               AND (t.job_revision IS NULL OR t.job_revision = j.edit_revision) \
               AND j.status NOT IN ('completed','uploaded','ready_local','failed','cancelled') \
             GROUP BY t.stage, err_code ORDER BY cnt DESC, t.stage LIMIT 50",
        )
        .fetch_all(&self.pool)
        .await
        .map_err(map_err)?;
        let dead_letters: Vec<Value> = dl_rows
            .into_iter()
            .map(|r| {
                json!({
                    "stage": r.get::<String, _>("stage"),
                    "error_code": r.get::<String, _>("err_code"),
                    "count": r.get::<i64, _>("cnt"),
                })
            })
            .collect();

        let unknown_deliveries: i64 =
            sqlx::query_scalar("SELECT count(*) FROM delivery_items WHERE state IN ('unknown','submitting')")
                .fetch_one(&self.pool)
                .await
                .map_err(map_err)?;

        let gpu_cooldowns: i64 =
            sqlx::query_scalar("SELECT count(*) FROM gpu_health WHERE oom_cooldown_until > now()")
                .fetch_one(&self.pool)
                .await
                .map_err(map_err)?;

        let artifact_gc_preview = if self.artifact_root.is_some() {
            self.gc_artifacts_pg(ArtifactGcRequest {
                grace_period_secs: 3600,
                dry_run: true,
            })
            .await
            .ok()
            .map(|r| json!(r))
        } else {
            None
        };

        let integrity = self.artifact_integrity(false).await?;
        let healthy = integrity["status"] != "mount_mismatch"
            && integrity["issues"].as_array().is_none_or(Vec::is_empty)
            && unknown_deliveries == 0
            && expired_leases == 0
            && orphan_gpu_slots == 0
            && expired_profile_leases == 0
            && orphan_attempts == 0
            && stuck_jobs.is_empty()
            && dead_letters.is_empty();

        Ok(json!({
            "healthy": healthy,
            "artifact_integrity": integrity,
            "expired_leases": expired_leases,
            "orphan_gpu_slots": orphan_gpu_slots,
            "expired_profile_leases": expired_profile_leases,
            "orphan_attempts": orphan_attempts,
            "stuck_jobs": stuck_jobs,
            "dead_letters": dead_letters,
            "unknown_deliveries": unknown_deliveries,
            "gpu_cooldowns": gpu_cooldowns,
            "artifact_gc_preview": artifact_gc_preview,
        }))
    }

    /// Unified idempotent self-healing cycle (replaces legacy fragmented recovery):
    /// 1. Reap expired task leases (delegates to `reap_expired_tx`).
    /// 2. Quarantine orphan/expired `nvenc_slots`.
    /// 3. Sweep expired upload `profile_leases`.
    /// 4. Close orphan open `task_attempts`.
    /// 5. Rescue stuck non-terminal jobs with zero active tasks (`refresh_graph_job` or promote complete legacy jobs).
    /// 6. Optionally sweep orphan artifact files (`gc_delete = true`, grace >= 300s).
    pub(super) async fn doctor_heal_pg(
        &self,
        gc_delete: bool,
        gc_grace_secs: u64,
        record_audit: bool,
    ) -> Result<Value, StoreError> {
        let mut tx = self.pool.begin().await.map_err(map_err)?;
        let reaped_leases = Self::reap_expired_tx(&mut tx).await?;

        let released_orphan_gpu_slots = sqlx::query(
            "UPDATE nvenc_slots s \
             SET quarantined=true, quarantine_lease_id=lease_id,task_id=NULL,lease_id=NULL,fencing_token=NULL,worker_id=NULL,expires_at=NULL
             WHERE (s.lease_id IS NOT NULL AND NOT EXISTS ( \
                    SELECT 1 FROM stage_leases l WHERE l.lease_id = s.lease_id))",
        )
        .execute(&mut *tx)
        .await
        .map_err(map_err)?
        .rows_affected();

        let swept_profile_leases =
            sqlx::query("DELETE FROM profile_leases WHERE expires_at <= now()")
                .execute(&mut *tx)
                .await
                .map_err(map_err)?
                .rows_affected();

        let closed_orphan_attempts = sqlx::query(
            "UPDATE task_attempts a \
             SET status = 'expired', error_class = 'transient', error_code = 'orphan_attempt', \
                 finished_at = clock_timestamp() \
             WHERE a.finished_at IS NULL \
               AND NOT EXISTS (SELECT 1 FROM stage_leases l WHERE l.lease_id = a.lease_id)",
        )
        .execute(&mut *tx)
        .await
        .map_err(map_err)?
        .rows_affected();

        let stuck_candidates: Vec<(String, bool, i64, i64)> = sqlx::query_as(
            "SELECT j.job_id, j.graph_v1, \
                    (SELECT count(*) FROM stage_tasks t WHERE t.job_id = j.job_id AND t.status = 'done'), \
                    (SELECT count(*) FROM stage_tasks t WHERE t.job_id = j.job_id AND t.status IN ('failed', 'dead_letter')) \
             FROM jobs j \
             WHERE j.status IN ('running', 'waiting_retry', 'interrupted') \
               AND NOT j.is_paused AND NOT j.draining \
               AND NOT EXISTS ( \
                   SELECT 1 FROM stage_tasks t \
                   WHERE t.job_id = j.job_id AND t.status IN ('pending', 'leased') \
               ) \
             ORDER BY j.job_id LIMIT 64",
        )
        .fetch_all(&mut *tx)
        .await
        .map_err(map_err)?;

        let mut rescued_jobs: Vec<String> = Vec::new();
        for (job_id, graph_v1, done_cnt, fail_cnt) in stuck_candidates {
            if graph_v1 {
                if Self::refresh_graph_job(&mut tx, &job_id).await? {
                    rescued_jobs.push(job_id);
                }
            } else if done_cnt > 0 && fail_cnt == 0 {
                let updated = sqlx::query(
                    "UPDATE jobs SET status = 'completed', remaining_chunks = 0, updated_at = now() \
                     WHERE job_id = $1 AND status IN ('running', 'waiting_retry', 'interrupted')",
                )
                .bind(&job_id)
                .execute(&mut *tx)
                .await
                .map_err(map_err)?
                .rows_affected();
                if updated > 0 {
                    rescued_jobs.push(job_id);
                }
            }
        }

        let summary = json!({
            "reaped_leases": reaped_leases,
            "released_orphan_gpu_slots": released_orphan_gpu_slots,
            "swept_profile_leases": swept_profile_leases,
            "closed_orphan_attempts": closed_orphan_attempts,
            "rescued_jobs": rescued_jobs,
        });

        let changed = reaped_leases > 0
            || released_orphan_gpu_slots > 0
            || swept_profile_leases > 0
            || closed_orphan_attempts > 0
            || !rescued_jobs.is_empty();

        if changed {
            let action = AgentActionResult {
                idempotency_key: format!("doctor-heal-{}", Uuid::new_v4().simple()),
                action_type: "doctor_heal".into(),
                applied: changed,
                detail: format!(
                    "leases={reaped_leases} gpu={released_orphan_gpu_slots} profiles={swept_profile_leases} attempts={closed_orphan_attempts} rescued={}",
                    rescued_jobs.len()
                ),
            };
            Self::record_agent_action_tx(&mut tx, &action, None, "doctor auto-heal", &summary)
                .await?;
        }
        tx.commit().await.map_err(map_err)?;

        let integrity = if record_audit {
            Some(self.artifact_integrity(true).await?)
        } else { None };
        let gc_result = if gc_delete && self.artifact_root.is_some() {
            Some(
                self.gc_artifacts_pg(ArtifactGcRequest {
                    grace_period_secs: gc_grace_secs.max(300),
                    dry_run: false,
                })
                .await?,
            )
        } else {
            None
        };

        let mut out = summary;
        if let Some(integrity) = integrity { out["artifact_integrity"] = integrity; }
        out["gc_result"] = gc_result.map(|g| json!(g)).unwrap_or(Value::Null);
        Ok(out)
    }
}
