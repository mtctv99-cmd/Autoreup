use super::{map_err, PgStore};
use crate::models::WorkerIdentity;
use crate::{ClaimRequest, StoreError};
use sqlx::{Postgres, Transaction};
use uuid::Uuid;

impl crate::models::WorkerAdmission {
    pub(super) fn snapshot(&self, req: &ClaimRequest) -> Result<serde_json::Value, StoreError> {
        use std::collections::BTreeSet;
        let configured: BTreeSet<_> = self.configured_stages.iter().copied().collect();
        let admitted: BTreeSet<_> = self.admitted_stages.iter().copied().collect();
        if configured.len() != self.configured_stages.len()
            || configured != req.stages.iter().copied().collect::<BTreeSet<_>>()
            || admitted.len() != self.admitted_stages.len()
            || !admitted.is_subset(&configured)
            || !configured.difference(&admitted).eq(self.reasons.keys())
        {
            return Err(StoreError::InvalidInput(
                "invalid admission stage partition".into(),
            ));
        }
        let mut snapshot = serde_json::json!(self);
        if let Some(fields) = snapshot.as_object_mut() {
            fields.remove("report_seq");
            fields.remove("reporter_id");
        }
        snapshot["state"] = if admitted.is_empty() {
            "blocked"
        } else if admitted == configured {
            "ready"
        } else {
            "partial"
        }
        .into();
        Ok(snapshot)
    }
}

impl PgStore {
    pub(super) fn validate_inventory(node: &str, id: &WorkerIdentity) -> Result<(), StoreError> {
        let mut indices = std::collections::HashSet::new();
        let mut devices = std::collections::HashSet::new();
        if id.total_cpu_millis.is_some_and(|n| n <= 0)
            || id.total_ram_mb.is_some_and(|n| n <= 0)
            || id.free_disk_mb.is_some_and(|n| n < 0)
            || id.min_disk_headroom_mb.is_some_and(|n| n < 0)
            || node.is_empty()
            || id.boot_id.is_nil()
            || id.worker_boot_id.is_nil()
            || id.gpus.len() > 64
            || id.gpus.iter().any(|g| {
                g.index >= 64
                    || g.device_id.is_empty()
                    || g.device_id.len() > 128
                    || g.name.len() > 128
                    || !indices.insert(g.index)
                    || !devices.insert(&g.device_id)
            })
        {
            return Err(StoreError::InvalidInput(
                "invalid worker boot or inventory".into(),
            ));
        }
        Ok(())
    }

    // A missing node cannot be row-locked. Take this before any row locks,
    // in a separate statement so a waiter reads the committed boot afterwards.
    // Only identified claims write worker_nodes. Never upgrade a shared lock.
    pub(super) async fn lock_node_boot(
        tx: &mut Transaction<'_, Postgres>,
        node: &str,
        writer: bool,
    ) -> Result<(), StoreError> {
        sqlx::query(if writer {
            "SELECT pg_advisory_xact_lock(176436, hashtext($1))"
        } else {
            "SELECT pg_advisory_xact_lock_shared(176436, hashtext($1))"
        })
        .bind(node)
        .execute(&mut **tx)
        .await
        .map_err(map_err)?;
        Ok(())
    }

    // Only an unretired machine boot can attest that all previous GPU processes
    // exited. A worker restart fences its leases but leaves its GPU quarantined.
    pub(super) async fn register_identity(
        tx: &mut Transaction<'_, Postgres>,
        req: &ClaimRequest,
        identity: Option<&WorkerIdentity>,
    ) -> Result<(), StoreError> {
        let node = &req.node_id;
        let worker = &req.worker_id;
        Self::lock_node_boot(tx, node, identity.is_some()).await?;
        if let Some(id) = identity {
            Self::validate_inventory(node, id)?;
            sqlx::query("INSERT INTO worker_nodes(node_id) VALUES($1) ON CONFLICT DO NOTHING")
                .bind(node)
                .execute(&mut **tx)
                .await
                .map_err(map_err)?;
            let old: Option<Uuid> =
                sqlx::query_scalar("SELECT boot_id FROM worker_nodes WHERE node_id=$1 FOR UPDATE")
                    .bind(node)
                    .fetch_one(&mut **tx)
                    .await
                    .map_err(map_err)?;
            let retired:bool=sqlx::query_scalar("SELECT EXISTS(SELECT 1 FROM retired_boot_ids WHERE node_id=$1 AND ((worker_id='' AND boot_id=$2) OR (worker_id=$3 AND boot_id=$4)))").bind(node).bind(id.boot_id).bind(worker).bind(id.worker_boot_id).fetch_one(&mut **tx).await.map_err(map_err)?;
            if retired {
                return Err(StoreError::Conflict("retired node or worker boot".into()));
            }
            if old != Some(id.boot_id) {
                sqlx::query("UPDATE worker_registry SET admission=NULL, admission_at=NULL WHERE node_id=$1 AND report_boot IS DISTINCT FROM $2 AND admission IS NOT NULL")
                    .bind(node).bind(id.boot_id).execute(&mut **tx).await.map_err(map_err)?;
            }
            if let Some(previous) = old.filter(|old| *old != id.boot_id) {
                sqlx::query(
                    "INSERT INTO retired_boot_ids(node_id,worker_id,boot_id) VALUES($1,'',$2)",
                )
                .bind(node)
                .bind(previous)
                .execute(&mut **tx)
                .await
                .map_err(map_err)?;
                sqlx::query("UPDATE stage_leases SET expires_at=clock_timestamp() WHERE node_id=$1 AND boot_id=$2").bind(node).bind(previous).execute(&mut **tx).await.map_err(map_err)?;
                sqlx::query("UPDATE nvenc_slots SET quarantined=false,quarantine_lease_id=NULL,task_id=NULL,lease_id=NULL,worker_id=NULL,fencing_token=NULL,expires_at=NULL WHERE node_id=$1").bind(node).execute(&mut **tx).await.map_err(map_err)?;
            }
            sqlx::query("UPDATE worker_nodes SET boot_id=$2,capabilities=capabilities || jsonb_build_object(
                'gpus',CASE WHEN boot_id=$2 AND $3::jsonb='[]'::jsonb THEN coalesce(capabilities->'gpus','[]'::jsonb) ELSE $3::jsonb END,
                'disk_reported',$4::bigint IS NOT NULL),free_disk_mb=coalesce($4,0),total_cpu_millis=coalesce($5,total_cpu_millis),total_ram_mb=coalesce($6,total_ram_mb),min_disk_headroom_mb=coalesce($7,min_disk_headroom_mb),last_seen_at=clock_timestamp() WHERE node_id=$1").bind(node).bind(id.boot_id).bind(serde_json::json!(id.gpus)).bind(id.free_disk_mb).bind(id.total_cpu_millis).bind(id.total_ram_mb).bind(id.min_disk_headroom_mb).execute(&mut **tx).await.map_err(map_err)?;
            // Seed one conservative NVENC slot on discovery. Keep an explicitly
            // configured zero budget by recording the discovered device in health.
            for gpu in &id.gpus {
                let fresh=sqlx::query("INSERT INTO gpu_health(node_id,gpu_index,device_name,vram_mb) VALUES($1,$2,$3,$4) ON CONFLICT DO NOTHING").bind(node).bind(gpu.index as i32).bind(&gpu.name).bind(gpu.vram_mb).execute(&mut **tx).await.map_err(map_err)?.rows_affected();
                if fresh > 0 {
                    sqlx::query("INSERT INTO nvenc_slots(node_id,gpu_index,device_id,slot_kind,slot_no) VALUES($1,$2,$3,'nvenc',0) ON CONFLICT DO NOTHING").bind(node).bind(gpu.index as i32).bind(&gpu.device_id).execute(&mut **tx).await.map_err(map_err)?;
                }
            }
            let old_worker:Option<Uuid>=sqlx::query_scalar("SELECT worker_boot_id FROM worker_registry WHERE worker_id=$1 AND node_id=$2 FOR UPDATE").bind(worker).bind(node).fetch_optional(&mut **tx).await.map_err(map_err)?.flatten();
            if let Some(previous) = old_worker.filter(|old| *old != id.worker_boot_id) {
                sqlx::query(
                    "INSERT INTO retired_boot_ids(node_id,worker_id,boot_id) VALUES($1,$2,$3)",
                )
                .bind(node)
                .bind(worker)
                .bind(previous)
                .execute(&mut **tx)
                .await
                .map_err(map_err)?;
                sqlx::query("UPDATE stage_leases SET expires_at=clock_timestamp() WHERE node_id=$1 AND worker_id=$2 AND worker_boot_id=$3").bind(node).bind(worker).bind(previous).execute(&mut **tx).await.map_err(map_err)?;
            }
        } else if sqlx::query_scalar::<_, bool>(
            "SELECT EXISTS(SELECT 1 FROM worker_nodes WHERE node_id=$1 AND boot_id IS NOT NULL)",
        )
        .bind(node)
        .fetch_one(&mut **tx)
        .await
        .map_err(map_err)?
        {
            return Err(StoreError::Conflict("node requires boot identity".into()));
        }
        let stages: Vec<_> = req.stages.iter().map(|s| s.as_str()).collect();
        let changed=sqlx::query("INSERT INTO worker_registry(worker_id,node_id,stages,boot_id,worker_boot_id,gpus,report_boot,report_worker) VALUES($1,$2,$3,$4,$5,$6,$4,$5)
            ON CONFLICT(worker_id) DO UPDATE SET last_seen_at=clock_timestamp(),
                stages=CASE WHEN worker_registry.admission IS NOT NULL AND worker_registry.report_boot IS NOT DISTINCT FROM EXCLUDED.boot_id
                    AND worker_registry.report_worker IS NOT DISTINCT FROM EXCLUDED.worker_boot_id
                    AND worker_registry.stages @> EXCLUDED.stages
                    THEN worker_registry.stages ELSE EXCLUDED.stages END,
                admission=CASE WHEN worker_registry.report_boot IS NOT DISTINCT FROM EXCLUDED.boot_id
                    AND worker_registry.report_worker IS NOT DISTINCT FROM EXCLUDED.worker_boot_id
                    AND worker_registry.stages @> EXCLUDED.stages THEN worker_registry.admission END,
                admission_at=CASE WHEN worker_registry.report_boot IS NOT DISTINCT FROM EXCLUDED.boot_id
                    AND worker_registry.report_worker IS NOT DISTINCT FROM EXCLUDED.worker_boot_id
                    AND worker_registry.stages @> EXCLUDED.stages THEN worker_registry.admission_at END,
                reporter_id=CASE WHEN EXCLUDED.boot_id IS NULL THEN worker_registry.reporter_id END,
                report_boot=EXCLUDED.boot_id,report_worker=EXCLUDED.worker_boot_id,
                boot_id=EXCLUDED.boot_id,worker_boot_id=EXCLUDED.worker_boot_id,gpus=EXCLUDED.gpus
            WHERE worker_registry.node_id=EXCLUDED.node_id AND (worker_registry.boot_id IS NULL OR EXCLUDED.boot_id IS NOT NULL)")
            .bind(worker).bind(node).bind(stages).bind(identity.map(|id|id.boot_id)).bind(identity.map(|id|id.worker_boot_id))
            .bind(serde_json::json!(identity.map_or(&[][..], |id| id.gpus.as_slice())))
            .execute(&mut **tx).await.map_err(map_err)?.rows_affected();
        if changed != 1 {
            return Err(StoreError::Conflict(
                "worker ID already registered to another node or boot".into(),
            ));
        }
        Ok(())
    }
}
