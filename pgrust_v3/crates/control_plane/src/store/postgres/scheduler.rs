use super::{map_err, parse_stage, sql, PgStore};
use crate::StoreError;
use domain::BackpressureSnapshot;
use serde_json::{json, Value};
use std::{
    collections::BTreeMap,
    path::Path,
    time::{Duration, Instant},
};

fn probe_free_mb(root: &Path) -> Option<u64> {
    #[cfg(unix)]
    {
        let output = std::process::Command::new("df")
            .arg("-Pk")
            .arg(root)
            .env("LC_ALL", "C")
            .output()
            .ok()?;
        if !output.status.success() {
            return None;
        }
        let data = String::from_utf8_lossy(&output.stdout);
        let fields: Vec<_> = data.lines().nth(1)?.split_whitespace().collect();
        let pct = fields.iter().position(|s| s.ends_with('%'))?;
        Some(fields.get(pct.checked_sub(1)?)?.parse::<u64>().ok()? / 1024)
    }
    #[cfg(windows)]
    {
        use std::os::windows::ffi::OsStrExt;
        #[link(name = "kernel32")]
        extern "system" {
            fn GetDiskFreeSpaceExW(
                path: *const u16,
                available: *mut u64,
                total: *mut u64,
                free: *mut u64,
            ) -> i32;
        }
        let path: Vec<_> = root.as_os_str().encode_wide().chain([0]).collect();
        let mut available = 0;
        // SAFETY: NUL-terminated path and available remain valid. Last two outputs are optional.
        let ok = unsafe {
            GetDiskFreeSpaceExW(
                path.as_ptr(),
                &mut available,
                std::ptr::null_mut(),
                std::ptr::null_mut(),
            )
        };
        (ok != 0).then_some(available / 1048576)
    }
}
impl PgStore {
    pub(super) async fn disk_space(&self) -> (Option<u64>, u64) {
        let min = std::env::var("PGRUST_MIN_DISK_FREE_MB")
            .ok()
            .and_then(|s| s.parse().ok())
            .unwrap_or(2048);
        let Some(root) = self.artifact_root.clone() else {
            return (None, min);
        };
        let mut cache = self.disk_cache.lock().await;
        if let Some((at, free)) = *cache {
            if at.elapsed() < Duration::from_secs(5) {
                return (free, min);
            }
        }
        let free = tokio::task::spawn_blocking(move || probe_free_mb(&root))
            .await
            .ok()
            .flatten();
        *cache = Some((Instant::now(), free));
        (free, min)
    }
    pub(super) async fn low_disk(
        &self,
        node: &str,
        space: (Option<u64>, u64),
    ) -> Result<bool, StoreError> {
        if space.0.is_some_and(|f| f < space.1) {
            return Ok(true);
        }
        if node.is_empty() {
            return Ok(false);
        }
        sqlx::query_scalar("SELECT EXISTS(SELECT 1 FROM worker_nodes WHERE node_id=$1 AND last_seen_at>now()-interval '90 seconds' AND (free_disk_mb>0 OR capabilities->>'disk_reported'='true') AND free_disk_mb < min_disk_headroom_mb)")
            .bind(node).fetch_one(&self.pool).await.map_err(map_err)
    }
    pub(super) async fn scheduler_scale_pg(&self) -> Result<Vec<Value>, StoreError> {
        sqlx::query_scalar("SELECT jsonb_build_object('node_id',node_id,'stage',stage,'desired',desired,'revision',revision) FROM scheduler_scale ORDER BY node_id,stage").fetch_all(&self.pool).await.map_err(map_err)
    }
    pub(super) async fn set_scheduler_scale_pg(
        &self,
        node: &str,
        stage: &str,
        desired: i32,
    ) -> Result<Value, StoreError> {
        sqlx::query_scalar("INSERT INTO scheduler_scale(node_id,stage,desired) VALUES ($1,$2,$3)
            ON CONFLICT(node_id,stage) DO UPDATE SET desired=EXCLUDED.desired, revision=scheduler_scale.revision+1,updated_at=clock_timestamp()
            RETURNING jsonb_build_object('node_id',node_id,'stage',stage,'desired',desired,'revision',revision)")
            .bind(node).bind(stage).bind(desired).fetch_one(&self.pool).await.map_err(map_err)
    }
    pub(super) async fn scheduler_status_pg(
        &self,
        node: &str,
        profile: &str,
    ) -> Result<Value, StoreError> {
        let space = self.disk_space().await;
        let low_disk = self.low_disk(node, space).await?;
        let health = self.health_pg().await?;
        let active: i64 = sqlx::query_scalar(sql::ACTIVE_JOBS_SQL)
            .fetch_one(&self.pool)
            .await
            .map_err(map_err)?;
        let cfg = self.backpressure;
        let rows: Vec<(String, Option<String>, i64)> = sqlx::query_as(sql::ELIGIBLE_COUNTS_SQL)
            .bind(profile)
            .bind(active < cfg.max_active_jobs as i64)
            .fetch_all(&self.pool)
            .await
            .map_err(map_err)?;
        let count = |name: &str| {
            rows.iter()
                .filter(|r| r.0 == name)
                .map(|r| r.2 as usize)
                .sum()
        };
        let snap = BackpressureSnapshot {
            pending_tts_segments: count("tts"),
            pending_overlay_chunks: count("overlay_chunk") + count("clean_chunk"),
            active_jobs: active as usize,
        };
        let was = Self::fetch_flag_simple(&self.pool, &format!("was_tts_throttled:{profile}"))
            .await?
            .and_then(|v| v.as_bool())
            .unwrap_or(false);
        let throttle = cfg.tts_throttled(snap, was);
        let mut ready = BTreeMap::<String, i64>::new();
        for (stage, mode, n) in rows {
            if !health.draining_all
                && !(low_disk && matches!(stage.as_str(), "download" | "job_init"))
                && cfg.allows_workflow(parse_stage(&stage)?, mode.as_deref(), snap, throttle)
            {
                *ready.entry(stage).or_default() += n;
            }
        }
        let mut queues:Vec<_>=health.stage_queues.iter().map(|(stage,q)|json!({"stage":stage,"pending":q.pending,"leased":q.leased,"runnable":ready.get(stage).copied().unwrap_or(0)})).collect();
        let (pending,leased,runnable):(i64,i64,i64)=sqlx::query_as("SELECT count(*) FILTER(WHERE d.state IN ('ready','retry_wait','unknown')),count(*) FILTER(WHERE d.state='submitting'),
           count(*) FILTER(WHERE p.profile_id IS NOT NULL AND NOT j.is_paused AND j.status NOT IN ('cancelled','failed')
             AND (d.state IN ('submitting','unknown') OR (NOT j.draining AND NOT $1))
             AND NOT EXISTS (SELECT 1 FROM profile_leases l WHERE l.profile_id=d.profile_id AND l.expires_at>now())
             AND (d.scheduled_at IS NULL OR d.scheduled_at <= now()) AND (d.next_retry_at IS NULL OR d.next_retry_at <= now()))
           FROM delivery_items d JOIN jobs j ON j.job_id=d.job_id LEFT JOIN browser_profiles p ON p.profile_id=d.profile_id AND p.platform=d.platform AND p.profile_type='upload'
           WHERE d.state IN ('ready','retry_wait','unknown','submitting')").bind(health.draining_all).fetch_one(&self.pool).await.map_err(map_err)?;
        queues
            .push(json!({"stage":"upload","pending":pending,"leased":leased,"runnable":runnable}));
        let workers:Vec<Value>=sqlx::query_scalar("SELECT jsonb_build_object('worker_id',w.worker_id,'node_id',w.node_id,'stages',w.stages,'online',w.last_seen_at>now()-interval '90 seconds',
            'last_seen_ms',(extract(epoch from w.last_seen_at)*1000)::bigint,'leased',(SELECT count(*) FROM stage_leases l WHERE l.worker_id=w.worker_id AND l.node_id=w.node_id AND l.expires_at>now())) FROM worker_registry w ORDER BY w.last_seen_at DESC,w.worker_id").fetch_all(&self.pool).await.map_err(map_err)?;
        let nodes:Vec<Value>=sqlx::query_scalar("SELECT jsonb_build_object('node_id',node_id,'online',last_seen_at>now()-interval '90 seconds','last_seen_ms',(extract(epoch from last_seen_at)*1000)::bigint,'total_cpu_millis',total_cpu_millis,'total_ram_mb',total_ram_mb,'free_disk_mb',free_disk_mb,'min_disk_headroom_mb',min_disk_headroom_mb,'gpus',capabilities->'gpus','disk_reported',COALESCE(capabilities->>'disk_reported'='true',false) OR free_disk_mb>0) FROM worker_nodes ORDER BY node_id").fetch_all(&self.pool).await.map_err(map_err)?;
        let slots:Vec<Value>=sqlx::query_scalar("SELECT jsonb_build_object('node_id',node_id,'device_id',device_id,'gpu_index',gpu_index,'slot_kind',slot_kind,'total',count(*),'quarantined',count(*) FILTER(WHERE quarantined),'busy',count(*) FILTER(WHERE lease_id IS NOT NULL AND NOT quarantined)) FROM nvenc_slots GROUP BY node_id,device_id,gpu_index,slot_kind ORDER BY node_id,gpu_index,slot_kind").fetch_all(&self.pool).await.map_err(map_err)?;
        Ok(
            json!({"stt_profile":profile,"draining":health.draining_all,"low_disk":low_disk,"free_disk_mb":space.0,"min_disk_headroom_mb":space.1,"active_jobs":active,"max_active_jobs":cfg.max_active_jobs,"tts_throttled":throttle,"overlay_full":snap.pending_overlay_chunks>=cfg.max_pending_overlay_chunks,"queues":queues,"workers":workers,"nodes":nodes,"slots":slots,"scale":self.scheduler_scale_pg().await?}),
        )
    }
}
