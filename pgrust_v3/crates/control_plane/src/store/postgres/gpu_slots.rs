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
        let node:String=sqlx::query_scalar("SELECT CASE WHEN boot_id IS NULL THEN '' ELSE node_id END FROM stage_leases WHERE lease_id=$1 AND worker_id=$2").bind(req.lease_id).bind(&req.worker_id).fetch_optional(&mut *tx).await.map_err(map_err)?.ok_or_else(||StoreError::Conflict("GPU lease worker mismatch".into()))?;
        let slot:Option<(i32,i32)>=sqlx::query_as("SELECT s.gpu_index,s.slot_no FROM nvenc_slots s LEFT JOIN gpu_health h USING(node_id,gpu_index) WHERE s.node_id=$1 AND s.slot_kind=$2 AND s.lease_id IS NULL AND NOT s.quarantined AND (h.oom_cooldown_until IS NULL OR h.oom_cooldown_until<=clock_timestamp()) AND (s.node_id='' OR EXISTS (SELECT 1 FROM worker_registry w, jsonb_array_elements(w.gpus) g WHERE w.node_id=s.node_id AND w.worker_id=$4 AND g->>'device_id'=s.device_id AND (g->>'index')::int=s.gpu_index)) ORDER BY (s.gpu_index=$3) DESC,(SELECT count(*) FROM nvenc_slots a WHERE a.node_id=s.node_id AND a.gpu_index=s.gpu_index AND a.slot_kind=s.slot_kind AND (a.lease_id IS NOT NULL OR a.quarantined)),s.gpu_index,s.slot_no LIMIT 1 FOR UPDATE OF s SKIP LOCKED").bind(&node).bind(kind).bind(preferred).bind(&req.worker_id).fetch_optional(&mut *tx).await.map_err(map_err)?;
        let Some((gpu_index, slot_no)) = slot else {
            return Err(StoreError::GpuBusy(format!(
                "no available {kind} slots (all busy or in OOM cooldown)"
            )));
        };

        let updated = sqlx::query(
            "UPDATE nvenc_slots SET task_id = $1, lease_id = $2, fencing_token = $3, \
             worker_id = $4, expires_at = clock_timestamp() + ($5::bigint * interval '1 second') \
             WHERE gpu_index = $6 AND slot_kind = $7 AND slot_no = $8 AND node_id=$9 \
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
        .bind(&node)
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

        if req.slot_count > 256 || req.gpu_index > 63 {
            return Err(StoreError::InvalidInput(
                "invalid GPU index or slot count".into(),
            ));
        }
        let node = &req.node_id;
        let gpu = req.gpu_index as i32;
        let device = if node.is_empty() {
            String::new()
        } else {
            sqlx::query_scalar::<_,String>("SELECT g->>'device_id' FROM worker_nodes n,jsonb_array_elements(n.capabilities->'gpus') g WHERE n.node_id=$1 AND (g->>'index')::int=$2 FOR UPDATE OF n").bind(node).bind(gpu).fetch_optional(&mut *tx).await.map_err(map_err)?.ok_or_else(||StoreError::InvalidInput("GPU absent from node inventory".into()))?
        };
        sqlx::query("INSERT INTO gpu_health(node_id,gpu_index,device_name,vram_mb) VALUES($1,$2,$3,$4) ON CONFLICT(node_id,gpu_index) DO UPDATE SET device_name=EXCLUDED.device_name,vram_mb=EXCLUDED.vram_mb,updated_at=now(),oom_cooldown_until=CASE WHEN $5 THEN NULL ELSE gpu_health.oom_cooldown_until END").bind(node).bind(gpu).bind(&req.device_name).bind(req.vram_mb as i32).bind(req.clear_oom_cooldown).execute(&mut *tx).await.map_err(map_err)?;
        if let Some(lease) = req.confirmed_exit_lease_id {
            let changed=sqlx::query("UPDATE nvenc_slots SET quarantined=false,quarantine_lease_id=NULL WHERE node_id=$1 AND gpu_index=$2 AND slot_kind=$3 AND quarantined AND quarantine_lease_id=$4 AND lease_id IS NULL").bind(node).bind(gpu).bind(kind).bind(lease).execute(&mut *tx).await.map_err(map_err)?.rows_affected();
            if changed == 0 {
                return Err(StoreError::Conflict("quarantined lease not found".into()));
            }
        }
        // A shrink cannot silently succeed while a retained busy row would
        // become allocatable again on release. Lock the entire affected tail
        // before checking it so concurrent acquisition cannot undo the budget.
        let occupied = sqlx::query_scalar::<_, bool>(
            "SELECT lease_id IS NOT NULL OR quarantined FROM nvenc_slots
             WHERE node_id=$1 AND gpu_index=$2 AND slot_kind=$3 AND slot_no>=$4
             ORDER BY slot_no FOR UPDATE",
        )
        .bind(node)
        .bind(gpu)
        .bind(kind)
        .bind(req.slot_count as i32)
        .fetch_all(&mut *tx)
        .await
        .map_err(map_err)?;
        if occupied.into_iter().any(|busy| busy) {
            return Err(StoreError::Conflict(
                "drain occupied or quarantined slots before shrinking the GPU budget".into(),
            ));
        }
        sqlx::query("DELETE FROM nvenc_slots WHERE node_id=$1 AND gpu_index=$2 AND slot_kind=$3 AND slot_no>=$4 AND lease_id IS NULL AND NOT quarantined").bind(node).bind(gpu).bind(kind).bind(req.slot_count as i32).execute(&mut *tx).await.map_err(map_err)?;
        sqlx::query("INSERT INTO nvenc_slots(node_id,gpu_index,slot_kind,slot_no,device_id) SELECT $1,$2,$3,n,$5 FROM generate_series(0,$4::int-1) n ON CONFLICT(node_id,gpu_index,slot_kind,slot_no) DO UPDATE SET device_id=EXCLUDED.device_id WHERE nvenc_slots.lease_id IS NULL AND NOT nvenc_slots.quarantined").bind(node).bind(gpu).bind(kind).bind(req.slot_count as i32).bind(&device).execute(&mut *tx).await.map_err(map_err)?;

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
                "node_id":node,"confirmed_exit_lease_id":req.confirmed_exit_lease_id,"gpu_index": req.gpu_index,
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
