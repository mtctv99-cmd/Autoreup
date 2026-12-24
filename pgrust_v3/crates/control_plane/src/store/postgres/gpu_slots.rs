use domain::SlotAllocation;
use sqlx::Row;

use super::{map_err, PgStore};
use crate::{
    AgentActionResult, GpuAcquireRequest, GpuReleaseRequest, NvencBudgetRequest, StoreError,
};

impl PgStore {
    pub(super) async fn acquire_gpu_pg(
        &self,
        req: GpuAcquireRequest,
    ) -> Result<SlotAllocation, StoreError> {
        let mut tx = self.pool.begin().await.map_err(map_err)?;
        let info =
            Self::verify_lease_tx(&mut tx, req.task_id, req.lease_id, req.fencing_token).await?;
        let ttl_secs = req.lease_ttl_secs.unwrap_or(60).clamp(5, 3_600) as i64;
        let kind = req.slot_kind.as_str();

        let preferred = req.preferred_gpu.map(|g| g as i32).unwrap_or(-1);
        let candidates: Vec<(i32, i32)> = sqlx::query_as(
            "SELECT s.gpu_index, s.slot_no \
             FROM nvenc_slots s \
             LEFT JOIN gpu_health h ON h.gpu_index = s.gpu_index \
             WHERE s.slot_kind = $1 \
               AND (s.lease_id IS NULL OR s.expires_at <= now()) \
               AND (h.oom_cooldown_until IS NULL OR h.oom_cooldown_until <= now()) \
             ORDER BY \
               (CASE WHEN s.gpu_index = $2 THEN 0 ELSE 1 END), \
               (SELECT count(*) FROM nvenc_slots a \
                WHERE a.gpu_index = s.gpu_index AND a.slot_kind = s.slot_kind \
                  AND a.lease_id IS NOT NULL AND (a.expires_at IS NULL OR a.expires_at > now())) ASC, \
               s.gpu_index ASC, s.slot_no ASC",
        )
        .bind(kind)
        .bind(preferred)
        .fetch_all(&mut *tx)
        .await
        .map_err(map_err)?;

        let mut slot = None;
        for (gpu_index, slot_no) in candidates {
            let available: Option<i32> = sqlx::query_scalar(
                "SELECT slot_no FROM nvenc_slots WHERE gpu_index = $1 AND slot_kind = $2 AND slot_no = $3 \
                 AND (lease_id IS NULL OR expires_at <= now()) FOR UPDATE SKIP LOCKED",
            )
            .bind(gpu_index)
            .bind(kind)
            .bind(slot_no)
            .fetch_optional(&mut *tx)
            .await
            .map_err(map_err)?;
            if available.is_none() {
                continue;
            }
            let cooling: bool = sqlx::query_scalar(
                "SELECT EXISTS (SELECT 1 FROM gpu_health WHERE gpu_index = $1 AND oom_cooldown_until > now())",
            )
            .bind(gpu_index)
            .fetch_one(&mut *tx)
            .await
            .map_err(map_err)?;
            if !cooling {
                slot = Some((gpu_index, slot_no));
                break;
            }
        }
        let Some((gpu_index, slot_no)) = slot else {
            return Err(StoreError::GpuBusy(format!(
                "no available {kind} slots (all busy or in OOM cooldown)"
            )));
        };

        let updated = sqlx::query(
            "UPDATE nvenc_slots SET task_id = $1, lease_id = $2, fencing_token = $3, \
             worker_id = $4, expires_at = clock_timestamp() + ($5::bigint * interval '1 second') \
             WHERE gpu_index = $6 AND slot_kind = $7 AND slot_no = $8 \
             RETURNING (EXTRACT(EPOCH FROM expires_at) * 1000)::bigint AS expires_at_ms",
        )
        .bind(info.task_id)
        .bind(req.lease_id)
        .bind(req.fencing_token as i64)
        .bind(&req.worker_id)
        .bind(ttl_secs)
        .bind(gpu_index)
        .bind(kind)
        .bind(slot_no)
        .fetch_one(&mut *tx)
        .await
        .map_err(map_err)?;
        let expires_at_ms: i64 = updated.try_get("expires_at_ms").map_err(map_err)?;

        Self::insert_event_tx(
            &mut tx,
            &info.job_id,
            Some(info.task_id),
            info.stage,
            &info.language,
            &info.item_key,
            "leased",
            "leased",
            &format!("worker:{}", req.worker_id),
            Some(req.fencing_token as i64),
            None,
            None,
            &serde_json::json!({ "gpu_alloc": { "gpu_index": gpu_index, "slot_kind": kind, "slot_no": slot_no } }),
        )
        .await?;

        tx.commit().await.map_err(map_err)?;
        Ok(SlotAllocation {
            gpu_index: gpu_index.max(0) as u32,
            slot_kind: req.slot_kind,
            slot_no: slot_no.max(0) as u32,
            expires_at_ms,
        })
    }

    pub(super) async fn release_gpu_pg(&self, req: GpuReleaseRequest) -> Result<usize, StoreError> {
        let mut tx = self.pool.begin().await.map_err(map_err)?;
        let _info =
            Self::verify_lease_tx(&mut tx, req.task_id, req.lease_id, req.fencing_token).await?;
        let res = sqlx::query(
            "UPDATE nvenc_slots SET task_id = NULL, lease_id = NULL, fencing_token = NULL, \
             worker_id = NULL, expires_at = NULL WHERE lease_id = $1 AND fencing_token = $2",
        )
        .bind(req.lease_id)
        .bind(req.fencing_token as i64)
        .execute(&mut *tx)
        .await
        .map_err(map_err)?;
        tx.commit().await.map_err(map_err)?;
        Ok(res.rows_affected() as usize)
    }

    pub(super) async fn update_nvenc_budget_pg(
        &self,
        req: NvencBudgetRequest,
    ) -> Result<AgentActionResult, StoreError> {
        let mut tx = self.pool.begin().await.map_err(map_err)?;
        let kind = req.slot_kind.as_str();

        if let Some(previous) = Self::lock_agent_action_tx(&mut tx, &req.idempotency_key).await? {
            tx.commit().await.map_err(map_err)?;
            return Ok(previous);
        }

        sqlx::query(
            "INSERT INTO gpu_health (gpu_index, device_name, vram_mb) VALUES ($1, $2, $3) \
             ON CONFLICT (gpu_index) DO UPDATE SET \
               device_name = EXCLUDED.device_name, vram_mb = EXCLUDED.vram_mb, updated_at = now()",
        )
        .bind(req.gpu_index as i32)
        .bind(&req.device_name)
        .bind(req.vram_mb as i32)
        .execute(&mut *tx)
        .await
        .map_err(map_err)?;

        let slot_rows = sqlx::query(
            "SELECT slot_no, (lease_id IS NOT NULL AND (expires_at IS NULL OR expires_at > now())) AS busy \
             FROM nvenc_slots WHERE gpu_index = $1 AND slot_kind = $2 ORDER BY slot_no FOR UPDATE",
        )
        .bind(req.gpu_index as i32)
        .bind(kind)
        .fetch_all(&mut *tx)
        .await
        .map_err(map_err)?;

        let mut existing_slots = std::collections::BTreeSet::new();
        for row in slot_rows {
            let slot_no: i32 = row.try_get("slot_no").map_err(map_err)?;
            let busy: bool = row.try_get("busy").map_err(map_err)?;
            if slot_no < req.slot_count as i32 || busy {
                existing_slots.insert(slot_no);
            } else {
                sqlx::query(
                    "DELETE FROM nvenc_slots WHERE gpu_index = $1 AND slot_kind = $2 AND slot_no = $3",
                )
                .bind(req.gpu_index as i32)
                .bind(kind)
                .bind(slot_no)
                .execute(&mut *tx)
                .await
                .map_err(map_err)?;
            }
        }
        for slot_no in 0..req.slot_count as i32 {
            if !existing_slots.contains(&slot_no) {
                sqlx::query(
                    "INSERT INTO nvenc_slots (gpu_index, slot_kind, slot_no) VALUES ($1, $2, $3) \
                     ON CONFLICT (gpu_index, slot_kind, slot_no) DO NOTHING",
                )
                .bind(req.gpu_index as i32)
                .bind(kind)
                .bind(slot_no)
                .execute(&mut *tx)
                .await
                .map_err(map_err)?;
            }
        }

        if req.clear_oom_cooldown {
            sqlx::query(
                "UPDATE gpu_health SET oom_cooldown_until = NULL, updated_at = now() WHERE gpu_index = $1",
            )
            .bind(req.gpu_index as i32)
            .execute(&mut *tx)
            .await
            .map_err(map_err)?;
        }

        let result = AgentActionResult {
            idempotency_key: req.idempotency_key.clone(),
            action_type: "nvenc_budget".to_string(),
            applied: true,
            detail: format!(
                "gpu={} kind={kind} slot_count={} clear_oom={} ({})",
                req.gpu_index, req.slot_count, req.clear_oom_cooldown, req.reason
            ),
        };
        Self::record_agent_action_tx(
            &mut tx,
            &result,
            None,
            &req.reason,
            &serde_json::json!({
                "gpu_index": req.gpu_index,
                "slot_kind": kind,
                "slot_count": req.slot_count,
                "clear_oom_cooldown": req.clear_oom_cooldown,
            }),
        )
        .await?;
        tx.commit().await.map_err(map_err)?;
        Ok(result)
    }
}
