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
        let query = profile_counts_sql()?;
        let groups: Vec<EligibleGroup> = sqlx::query_as(&query)
            .bind(active < cfg.max_active_jobs as i64)
            .fetch_all(&self.pool)
            .await
            .map_err(map_err)?;
        let rows = groups
            .iter()
            .filter(|r| r.1.is_none() || r.3.as_deref() == Some(profile));
        let count = |name: &str| {
            rows.clone()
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
        for (stage, mode, n, _, _) in rows {
            if !health.draining_all
                && !(low_disk && matches!(stage.as_str(), "download" | "job_init"))
                && cfg.allows_workflow(parse_stage(stage)?, mode.as_deref(), snap, throttle)
            {
                *ready.entry(stage.clone()).or_default() += *n;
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
        let workers:Vec<Value>=sqlx::query_scalar(sql::SCHEDULER_WORKERS_SQL).fetch_all(&self.pool).await.map_err(map_err)?;
        let nodes:Vec<Value>=sqlx::query_scalar("SELECT jsonb_build_object('node_id',node_id,'online',last_seen_at>now()-interval '90 seconds','last_seen_ms',(extract(epoch from last_seen_at)*1000)::bigint,'total_cpu_millis',total_cpu_millis,'total_ram_mb',total_ram_mb,'free_disk_mb',free_disk_mb,'min_disk_headroom_mb',min_disk_headroom_mb,'gpus',capabilities->'gpus','disk_reported',COALESCE(capabilities->>'disk_reported'='true',false) OR free_disk_mb>0) FROM worker_nodes ORDER BY node_id").fetch_all(&self.pool).await.map_err(map_err)?;
        let slots:Vec<Value>=sqlx::query_scalar("SELECT jsonb_build_object('node_id',node_id,'device_id',device_id,'gpu_index',gpu_index,'slot_kind',slot_kind,'total',count(*),'quarantined',count(*) FILTER(WHERE quarantined),'busy',count(*) FILTER(WHERE lease_id IS NOT NULL AND NOT quarantined)) FROM nvenc_slots GROUP BY node_id,device_id,gpu_index,slot_kind ORDER BY node_id,gpu_index,slot_kind").fetch_all(&self.pool).await.map_err(map_err)?;
        Ok(
            json!({"stt_profile":profile,"profile_backlog":profile_backlog(groups, &workers),"draining":health.draining_all,"low_disk":low_disk,"free_disk_mb":space.0,"min_disk_headroom_mb":space.1,"active_jobs":active,"max_active_jobs":cfg.max_active_jobs,"tts_throttled":throttle,"overlay_full":snap.pending_overlay_chunks>=cfg.max_pending_overlay_chunks,"queues":queues,"workers":workers,"nodes":nodes,"slots":slots,"scale":self.scheduler_scale_pg().await?}),
        )
    }
}

type EligibleGroup = (String, Option<String>, i64, Option<String>, i64);

// Reuse the claim predicate and scan once for both selected queues and global coverage.
// Fail closed if the SQL template changes. Missing workflow pins cannot pass the lease check.
fn profile_counts_sql() -> Result<String, StoreError> {
    let mismatch = || StoreError::Unavailable("unexpected eligibility query shape".into());
    let (_, body) = sql::ELIGIBLE_COUNTS_SQL
        .split_once("FROM stage_tasks t")
        .ok_or_else(mismatch)?;
    let body = body
        .strip_suffix(" GROUP BY t.stage, j.workflow_mode")
        .ok_or_else(mismatch)?;
    let (first, last) = body
        .split_once("(j.workflow_mode IS NULL OR profile.settings->>'stt_profile' = $1)")
        .ok_or_else(mismatch)?;
    Ok(format!("SELECT t.stage, j.workflow_mode, count(*),
        CASE WHEN j.workflow_mode IS NOT NULL THEN profile.settings->>'stt_profile' END,
        floor(extract(epoch FROM now()-min(t.run_after)))::bigint
        FROM stage_tasks t{first}(j.workflow_mode IS NULL OR jsonb_typeof(profile.settings->'stt_profile')='string'){last}
        AND j.status IN ('pending','running','waiting_retry','interrupted','ready_local')
        GROUP BY t.stage, j.workflow_mode, 4", last=last.replace("$2", "$1")))
}

fn profile_backlog(groups: Vec<EligibleGroup>, workers: &[Value]) -> Vec<Value> {
    let mut totals = BTreeMap::new();
    for (stage, _, n, profile, age) in groups {
        let row = totals.entry((stage, profile)).or_insert((0_i64, 0_i64));
        row.0 += n;
        row.1 = row.1.max(age);
    }
    let mut result = Vec::new();
    for ((stage, profile), (count, oldest)) in totals {
        let mut online = 0;
        let mut admitted = 0;
        let mut unknown = 0;
        let has_stage = |list: &Value| {
            list.as_array()
                .is_some_and(|a| a.iter().any(|s| s.as_str() == Some(stage.as_str())))
        };
        for worker in workers {
            if worker["online"] != true || !has_stage(&worker["stages"]) {
                continue;
            }
            let report = &worker["admission"];
            let reported = report["stt_profile"].as_str();
            let fresh =
                has_stage(&report["configured_stages"]) && report["admitted_stages"].is_array();
            if !fresh || (profile.is_some() && reported.is_none()) {
                unknown += 1;
            }
            // Legacy jobs match every configured worker, even without profile telemetry.
            if profile.is_none() || (fresh && profile.as_deref() == reported) {
                online += 1;
                if fresh && has_stage(&report["admitted_stages"]) {
                    admitted += 1;
                }
            }
        }
        result.push(
            json!({"stage":stage,"stt_profile":profile,"eligible_count":count,
            "oldest_due_age_sec":oldest,"matching_online":online,
            "matching_admitted":admitted,"unknown_profile":unknown}),
        );
    }
    result
}
