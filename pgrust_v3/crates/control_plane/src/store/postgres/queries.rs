use serde_json::{json, Value};
use sqlx::{PgPool, Row};
use uuid::Uuid;

use super::{artifacts, map_err, sql, GraphJob, PgStore};
use crate::{
    ActivateConfigRequest, AgentActionResult, ArtifactGcRequest, ArtifactGcResult, ConfigSnapshot,
    DrainRequest, HealthResponse, JobDetailView, JobEvent, JobLaneView, JobProgressView,
    PauseRequest, PipelineSettings, ReprioritizeRequest, StoreError, WorkerView,
};

// Latest committed cleanup reports only. Never infer AI charges or GPU utilization from lease time.
fn cleanup_cost(reports: &[Value], hourly: Option<&str>) -> Value {
    let rate = hourly
        .and_then(|s| s.parse::<f64>().ok())
        .filter(|r| r.is_finite() && *r > 0.0);
    let ms = reports
        .iter()
        .map(|r| &r["cleanup"])
        .filter(|r| r["gpu"] == true)
        .filter_map(|r| r["infer_ms"].as_f64())
        .filter(|ms| *ms >= 0.0)
        .reduce(|a, b| a + b)
        .filter(|t| t.is_finite());
    let usd = ms
        .zip(rate)
        .map(|(t, r)| t / 3_600_000.0 * r)
        .filter(|v| v.is_finite());
    json!({"status":if usd.is_some(){"partial"}else{"unpriced"},"cleanup_gpu_infer_ms":ms,
        "gpu_usd_per_hour":rate,"cleanup_gpu_usd":usd,"ai_usd":null})
}

#[test]
fn cleanup_cost_is_opt_in_and_uses_only_measured_gpu_inference() {
    let reports = [
        json!({"cleanup":{"gpu":true,"infer_ms":3600}}),
        json!({"cleanup":{"gpu":false,"infer_ms":2000}}),
    ];
    assert_eq!(cleanup_cost(&reports, Some("2"))["cleanup_gpu_usd"], 0.002);
    for rate in [None, Some("NaN"), Some("-1")] {
        assert!(cleanup_cost(&reports, rate)["cleanup_gpu_usd"].is_null());
    }
    assert!(cleanup_cost(&[], Some("2"))["cleanup_gpu_usd"].is_null());
}

impl PgStore {
    pub(super) async fn health_pg(&self) -> Result<HealthResponse, StoreError> {
        let active_jobs: i64 = sqlx::query_scalar(
            "SELECT count(*) FROM jobs \
             WHERE is_paused = false \
               AND status NOT IN ('completed', 'failed', 'cancelled', 'ready_local', 'ready_for_upload', 'uploading', 'uploaded', 'upload_failed')",
        )
        .fetch_one(&self.pool)
        .await
        .map_err(map_err)?;
        // Shared stage queues are independent of the number of registered workers.
        let rows: Vec<(String, i64, i64)> = sqlx::query_as(
            "SELECT stage, count(*) FILTER (WHERE status = 'pending'), count(*) FILTER (WHERE status = 'leased') FROM stage_tasks WHERE status IN ('pending', 'leased') GROUP BY stage",
        )
        .fetch_all(&self.pool)
        .await
        .map_err(map_err)?;
        let mut stage_queues = crate::empty_stage_queues();
        for (stage, pending, leased) in rows {
            stage_queues.insert(
                stage,
                crate::StageQueue {
                    pending: pending as usize,
                    leased: leased as usize,
                },
            );
        }
        let (slots_total, slots_busy): (i64, i64) = sqlx::query_as(
            "SELECT count(*), count(*) FILTER (WHERE quarantined OR lease_id IS NOT NULL) \
             FROM nvenc_slots",
        )
        .fetch_one(&self.pool)
        .await
        .map_err(map_err)?;
        let draining_all = Self::fetch_flag_simple(&self.pool, "draining_all")
            .await?
            .and_then(|v| v.as_bool())
            .unwrap_or(false);

        Ok(HealthResponse {
            status: "ok".to_string(),
            draining_all,
            active_jobs: active_jobs.max(0) as usize,
            pending_tasks: stage_queues.values().map(|q| q.pending).sum(),
            leased_tasks: stage_queues.values().map(|q| q.leased).sum(),
            stage_queues,
            gpu_slots_total: slots_total.max(0) as usize,
            gpu_slots_busy: slots_busy.max(0) as usize,
        })
    }

    pub(super) async fn active_config_pg(&self) -> Result<ConfigSnapshot, StoreError> {
        let (version_id, settings): (i64, sqlx::types::Json<PipelineSettings>) = sqlx::query_as(
            "SELECT c.id, c.settings FROM active_config a JOIN config_versions c ON c.id = a.version_id WHERE a.singleton",
        )
        .fetch_one(&self.pool)
        .await
        .map_err(map_err)?;
        Ok(ConfigSnapshot {
            version_id,
            settings: settings.0,
        })
    }

    pub(super) async fn activate_config_pg(
        &self,
        req: ActivateConfigRequest,
    ) -> Result<ConfigSnapshot, StoreError> {
        if req.expected_version_id <= 0 || !(1..=16).contains(&req.settings.render_threads) {
            return Err(StoreError::InvalidInput(
                "invalid configuration version or render thread count".into(),
            ));
        }
        let mut tx = self.pool.begin().await.map_err(map_err)?;
        let active: i64 =
            sqlx::query_scalar("SELECT version_id FROM active_config WHERE singleton FOR UPDATE")
                .fetch_one(&mut *tx)
                .await
                .map_err(map_err)?;
        if active != req.expected_version_id {
            return Err(StoreError::Conflict(
                "configuration changed since it was read".into(),
            ));
        }
        let version_id =
            sqlx::query_scalar("INSERT INTO config_versions(settings) VALUES ($1) RETURNING id")
                .bind(sqlx::types::Json(&req.settings))
                .fetch_one(&mut *tx)
                .await
                .map_err(map_err)?;
        sqlx::query("UPDATE active_config SET version_id = $1 WHERE singleton")
            .bind(version_id)
            .execute(&mut *tx)
            .await
            .map_err(map_err)?;
        let action = AgentActionResult {
            idempotency_key: Uuid::new_v4().to_string(),
            action_type: "activate_config".into(),
            applied: true,
            detail: format!("activated configuration {version_id}, previous {active}"),
        };
        Self::record_agent_action_tx(
            &mut tx,
            &action,
            None,
            "operator activation",
            &json!({"previous_version_id": active, "version_id": version_id}),
        )
        .await?;
        tx.commit().await.map_err(map_err)?;
        Ok(ConfigSnapshot {
            version_id,
            settings: req.settings,
        })
    }

    pub(super) async fn rollback_config_pg(
        &self,
        target_version_id: Option<i64>,
    ) -> Result<ConfigSnapshot, StoreError> {
        let mut tx = self.pool.begin().await.map_err(map_err)?;
        let active: i64 =
            sqlx::query_scalar("SELECT version_id FROM active_config WHERE singleton FOR UPDATE")
                .fetch_one(&mut *tx)
                .await
                .map_err(map_err)?;
        let row: Option<(i64, sqlx::types::Json<PipelineSettings>)> = match target_version_id {
            Some(id) => {
                if id <= 0 {
                    return Err(StoreError::InvalidInput(
                        "target version id must be positive".into(),
                    ));
                }
                sqlx::query_as("SELECT id, settings FROM config_versions WHERE id = $1")
                    .bind(id)
                    .fetch_optional(&mut *tx)
                    .await
                    .map_err(map_err)?
            }
            None => sqlx::query_as(
                "SELECT id, settings FROM config_versions WHERE id < $1 ORDER BY id DESC LIMIT 1",
            )
            .bind(active)
            .fetch_optional(&mut *tx)
            .await
            .map_err(map_err)?,
        };
        let Some((target, settings)) = row else {
            return match target_version_id {
                Some(id) => Err(StoreError::NotFound(format!("config version {id}"))),
                None => Err(StoreError::NotFound(
                    "no previous settings version available".into(),
                )),
            };
        };
        sqlx::query("UPDATE active_config SET version_id = $1 WHERE singleton")
            .bind(target)
            .execute(&mut *tx)
            .await
            .map_err(map_err)?;
        let action = AgentActionResult {
            idempotency_key: Uuid::new_v4().to_string(),
            action_type: "rollback_config".into(),
            applied: true,
            detail: format!("rolled back configuration to {target}, previous {active}"),
        };
        Self::record_agent_action_tx(
            &mut tx,
            &action,
            None,
            "operator rollback",
            &json!({"previous_version_id": active, "version_id": target}),
        )
        .await?;
        tx.commit().await.map_err(map_err)?;
        Ok(ConfigSnapshot {
            version_id: target,
            settings: settings.0,
        })
    }

    pub(super) async fn job_detail_pg(&self, id: &str) -> Result<JobDetailView, StoreError> {
        let row = sqlx::query(&format!(
            "{} SELECT p.*, a.current_stage, j.workflow_mode, j.config_version_id, j.thumbnail_state, j.intake_request->'outputs' AS outputs, \
            (SELECT COALESCE(jsonb_agg(jsonb_build_object('language', l.language, 'state', l.final_concat_state, \
                'has_final', l.final_video_rel_path IS NOT NULL) ORDER BY l.language), '[]'::jsonb) \
             FROM job_language_states l WHERE l.job_id = j.job_id) AS lanes \
            FROM v_job_progress p JOIN jobs j USING (job_id) LEFT JOIN job_activity a USING (job_id) WHERE p.job_id = $1",
            sql::JOB_ACTIVITY_SQL
        ))
        .bind(id)
        .fetch_optional(&self.pool)
        .await
        .map_err(map_err)?
        .ok_or_else(|| StoreError::NotFound(format!("job {id}")))?;
        let stage_progress = sqlx::query_scalar(
            r#"
            SELECT jsonb_build_object('stage', stage, 'language', language, 'total', count(*),
                'done', count(*) FILTER(WHERE t.status='done'),
                'failed', count(*) FILTER(WHERE t.status IN ('failed','dead_letter')),
                'running', count(*) FILTER(WHERE t.status='leased'))
            FROM stage_tasks t LEFT JOIN stage_revisions r USING(job_id,stage,language)
            WHERE t.job_id=$1 AND t.task_revision=COALESCE(r.revision,0)
            GROUP BY stage,language ORDER BY stage,language"#,
        )
        .bind(id)
        .fetch_all(&self.pool)
        .await
        .map_err(map_err)?;
        let cleanup_reports: Vec<Value> = sqlx::query_scalar(
            r#"
            SELECT jsonb_build_object('stage',stage,'language',language,'chunk_index',t.chunk_index,
                'cleanup',t.artifacts->'cleanup','qa',t.artifacts->'qa')
            FROM stage_tasks t LEFT JOIN stage_revisions r USING(job_id,stage,language)
            WHERE t.job_id=$1 AND t.status='done' AND t.task_revision=COALESCE(r.revision,0)
              AND (t.artifacts->'cleanup' IS NOT NULL OR t.artifacts->'qa' IS NOT NULL)
            ORDER BY stage,language,t.chunk_index"#,
        )
        .bind(id)
        .fetch_all(&self.pool)
        .await
        .map_err(map_err)?;
        // Attempts span revisions. Parallel attempts can overlap, so the sum is not job latency.
        let stage_attempts = sqlx::query_scalar(r#"
            SELECT jsonb_build_object('stage',t.stage,'language',t.language,'attempts',count(*),
                'capacity_deferrals',count(*) FILTER (WHERE a.error_class IN ('NvencCapacity','GpuOom')),
                'retries',count(*) FILTER (WHERE coalesce(a.error_class,'') NOT IN ('NvencCapacity','GpuOom'))
                    - count(DISTINCT t.id) FILTER (WHERE coalesce(a.error_class,'') NOT IN ('NvencCapacity','GpuOom')),
                'finished_wall_ms',round(sum(EXTRACT(epoch FROM (a.finished_at-a.started_at))*1000)))
            FROM stage_tasks t JOIN task_attempts a ON a.task_id=t.id WHERE t.job_id=$1
            GROUP BY t.stage,t.language ORDER BY t.stage,t.language"#)
            .bind(id).fetch_all(&self.pool).await.map_err(map_err)?;
        let cost_estimate = cleanup_cost(
            &cleanup_reports,
            std::env::var("PGRUST_GPU_USD_PER_HOUR").ok().as_deref(),
        );
        Ok(JobDetailView {
            stage_progress,
            cleanup_reports,
            stage_attempts,
            cost_estimate,
            job: Self::progress_row_to_view(&row).await?,
            workflow_mode: GraphJob::mode_from_row(&row)?,
            config_version_id: row.try_get("config_version_id").map_err(map_err)?,
            lanes: row
                .try_get::<sqlx::types::Json<Vec<JobLaneView>>, _>("lanes")
                .map_err(map_err)?
                .0,
        })
    }

    pub(super) async fn list_job_events_pg(
        &self,
        job: &str,
        before: Option<i64>,
        limit: u32,
    ) -> Result<Vec<JobEvent>, StoreError> {
        let rows = sqlx::query(
            "SELECT event_id, job_id, task_id, stage, language, to_state, fencing_token, \
            (EXTRACT(EPOCH FROM created_at) * 1000)::bigint AS at_ms FROM stage_events \
            WHERE job_id = $1 AND event_id < $2 ORDER BY event_id DESC LIMIT $3",
        )
        .bind(job)
        .bind(before.unwrap_or(i64::MAX))
        .bind(i64::from(limit.clamp(1, 200)))
        .fetch_all(&self.pool)
        .await
        .map_err(map_err)?;
        rows.iter()
            .map(|row| {
                Ok(JobEvent {
                    event_id: row.try_get("event_id").map_err(map_err)?,
                    job_id: row.try_get("job_id").map_err(map_err)?,
                    task_id: row.try_get("task_id").map_err(map_err)?,
                    stage: row.try_get("stage").map_err(map_err)?,
                    language: row.try_get("language").map_err(map_err)?,
                    to_state: row.try_get("to_state").map_err(map_err)?,
                    fencing_token: row.try_get("fencing_token").map_err(map_err)?,
                    at_ms: row.try_get("at_ms").map_err(map_err)?,
                })
            })
            .collect()
    }

    pub(super) async fn list_workers_pg(&self) -> Result<Vec<WorkerView>, StoreError> {
        let rows = sqlx::query(sql::LIST_WORKERS_SQL)
            .fetch_all(&self.pool)
            .await
            .map_err(map_err)?;
        rows.iter()
            .map(|row| {
                Ok(WorkerView {
                    admission: row.try_get("current_admission").map_err(map_err)?,
                    worker_id: row.try_get("worker_id").map_err(map_err)?,
                    node_id: row.try_get("node_id").map_err(map_err)?,
                    stages: row.try_get("stages").map_err(map_err)?,
                    last_seen_ms: row.try_get("last_seen_ms").map_err(map_err)?,
                    assignments: row
                        .try_get::<sqlx::types::Json<Vec<Value>>, _>("assignments")
                        .map_err(map_err)?
                        .0,
                    active_leases: row.try_get("active_leases").map_err(map_err)?,
                    current_job_id: row.try_get("current_job_id").map_err(map_err)?,
                    stage: row.try_get("stage").map_err(map_err)?,
                })
            })
            .collect()
    }

    pub(super) async fn list_jobs_progress_pg(&self) -> Result<Vec<JobProgressView>, StoreError> {
        let rows = sqlx::query(sql::LIST_JOB_PROGRESS_SQL)
            .fetch_all(&self.pool)
            .await
            .map_err(map_err)?;
        let mut views = Vec::with_capacity(rows.len());
        for row in &rows {
            views.push(Self::progress_row_to_view(row).await?);
        }
        Ok(views)
    }

    pub(super) async fn reprioritize_pg(
        &self,
        req: ReprioritizeRequest,
    ) -> Result<AgentActionResult, StoreError> {
        let mut tx = self.pool.begin().await.map_err(map_err)?;
        if let Some(previous) = Self::lock_agent_action_tx(&mut tx, &req.idempotency_key).await? {
            tx.commit().await.map_err(map_err)?;
            return Ok(previous);
        }
        let res = sqlx::query(
            "UPDATE jobs SET priority_boost = $1, updated_at = now() WHERE job_id = $2",
        )
        .bind(req.priority_boost)
        .bind(&req.job_id)
        .execute(&mut *tx)
        .await
        .map_err(map_err)?;
        if res.rows_affected() == 0 {
            return Err(StoreError::NotFound(format!("job {}", req.job_id)));
        }
        let result = AgentActionResult {
            idempotency_key: req.idempotency_key.clone(),
            action_type: "reprioritize".to_string(),
            applied: true,
            detail: format!(
                "job {} priority_boost={} ({})",
                req.job_id, req.priority_boost, req.reason
            ),
        };
        Self::record_agent_action_tx(
            &mut tx,
            &result,
            Some(&req.job_id),
            &req.reason,
            &json!({ "priority_boost": req.priority_boost }),
        )
        .await?;
        tx.commit().await.map_err(map_err)?;
        Ok(result)
    }

    pub(super) async fn set_pause_pg(
        &self,
        req: PauseRequest,
    ) -> Result<AgentActionResult, StoreError> {
        let payload = json!(&req);
        let mut tx = self.pool.begin().await.map_err(map_err)?;
        if let Some(previous) = Self::lock_agent_action_tx(&mut tx, &req.idempotency_key).await? {
            let stored: Value =
                sqlx::query_scalar("SELECT payload FROM agent_actions WHERE idempotency_key = $1")
                    .bind(&req.idempotency_key)
                    .fetch_one(&mut *tx)
                    .await
                    .map_err(map_err)?;
            return if previous.action_type == "pause" && stored == payload {
                Ok(previous)
            } else {
                Err(StoreError::Conflict(
                    "pause request does not match prior action".into(),
                ))
            };
        }
        let updated = sqlx::query(
            "UPDATE jobs SET is_paused = $1, admission_parked = admission_parked OR $1, updated_at = now() WHERE job_id = $2 AND graph_v1",
        )
        .bind(req.paused)
        .bind(&req.job_id)
        .execute(&mut *tx)
        .await
        .map_err(map_err)?;
        if updated.rows_affected() == 0 {
            return Err(StoreError::NotFound(format!("v1 job {}", req.job_id)));
        }
        let result = AgentActionResult {
            idempotency_key: req.idempotency_key,
            action_type: "pause".into(),
            applied: true,
            detail: format!("job {} paused={}", req.job_id, req.paused),
        };
        Self::record_agent_action_tx(&mut tx, &result, Some(&req.job_id), &req.reason, &payload)
            .await?;
        tx.commit().await.map_err(map_err)?;
        Ok(result)
    }

    pub(super) async fn lock_admission(
        tx: &mut sqlx::Transaction<'_, sqlx::Postgres>,
    ) -> Result<(), StoreError> {
        sqlx::query("SELECT pg_advisory_xact_lock(712190001::bigint)")
            .execute(&mut **tx)
            .await
            .map_err(map_err)?;
        Ok(())
    }

    pub(super) async fn set_drain_pg(
        &self,
        req: DrainRequest,
    ) -> Result<AgentActionResult, StoreError> {
        let mut tx = self.pool.begin().await.map_err(map_err)?;
        if let Some(previous) = Self::lock_agent_action_tx(&mut tx, &req.idempotency_key).await? {
            tx.commit().await.map_err(map_err)?;
            return Ok(previous);
        }
        let detail = if let Some(ref job_id) = req.job_id {
            let res =
                sqlx::query("UPDATE jobs SET draining = $1, admission_parked = admission_parked OR $1, updated_at = now() WHERE job_id = $2")
                    .bind(req.drain)
                    .bind(job_id)
                    .execute(&mut *tx)
                    .await
                    .map_err(map_err)?;
            if res.rows_affected() == 0 {
                return Err(StoreError::NotFound(format!("job {job_id}")));
            }
            format!("job {job_id} draining={} ({})", req.drain, req.reason)
        } else {
            Self::lock_admission(&mut tx).await?;
            Self::set_flag_tx(&mut tx, "draining_all", &Value::Bool(req.drain)).await?;
            format!("global draining_all={} ({})", req.drain, req.reason)
        };
        let result = AgentActionResult {
            idempotency_key: req.idempotency_key.clone(),
            action_type: "drain".to_string(),
            applied: true,
            detail,
        };
        Self::record_agent_action_tx(
            &mut tx,
            &result,
            req.job_id.as_deref(),
            &req.reason,
            &json!({ "drain": req.drain }),
        )
        .await?;
        tx.commit().await.map_err(map_err)?;
        Ok(result)
    }

    pub(super) async fn gc_artifacts_pg(
        &self,
        req: ArtifactGcRequest,
    ) -> Result<ArtifactGcResult, StoreError> {
        let Some(root) = self.artifact_root.clone() else {
            return Err(StoreError::Unavailable(
                "artifact_root not configured".into(),
            ));
        };
        if !req.dry_run && self.volume_id.is_some() {
            self.verify_volume()?;
        }
        // Freeze ages before any marks so query and queue delays cannot age
        // newly published files into this collection.
        let cutoff = std::time::SystemTime::now();
        // Read leases first so a concurrent commit is covered by the lease
        // snapshot or the subsequent reference snapshot. New files are young.
        let active: Vec<i64> = sqlx::query_scalar("SELECT task_id FROM stage_leases")
            .fetch_all(&self.pool)
            .await
            .map_err(map_err)?;
        let active_tasks = active.iter().map(ToString::to_string).collect();
        let has_repairs: bool =
            sqlx::query_scalar("SELECT to_regclass('series_archive_repairs') IS NOT NULL")
                .fetch_one(&self.pool)
                .await
                .map_err(map_err)?;
        // Read claims and publications in one snapshot. Keep expired claims until
        // reassignment and include cancelled/failed deliveries omitted by 0016.
        // Limit extra history to repair paths (including absolute Windows paths)
        // so unrelated task artifacts retain their existing collection policy.
        let marks = if has_repairs {
            r#"SELECT storage_key FROM v_referenced_artifact_keys
               UNION ALL
               SELECT 'series-repairs/' || lease_id::text || '/full.mp4'
               FROM series_archive_repairs WHERE lease_id IS NOT NULL
               UNION ALL
               SELECT published_path FROM series_archive_repairs WHERE published_path IS NOT NULL
               UNION ALL
               SELECT final_artifact_key FROM delivery_items WHERE final_artifact_key ILIKE '%series-repairs%'
               UNION ALL
               SELECT final_video_rel_path FROM job_language_states WHERE final_video_rel_path ILIKE '%series-repairs%'
               UNION ALL
               SELECT storage_key FROM artifacts WHERE storage_key ILIKE '%series-repairs%'
               UNION ALL
               SELECT '/gc/series-repairs/v1'"#
        } else {
            // A stored key must never enable repair sweeping on a legacy schema.
            "SELECT storage_key FROM v_referenced_artifact_keys WHERE storage_key <> '/gc/series-repairs/v1'"
        };
        let keys: Vec<String> = sqlx::query_scalar(marks)
            .fetch_all(&self.pool)
            .await
            .map_err(map_err)?;
        let referenced_keys: std::collections::HashSet<String> = keys.into_iter().collect();
        let (scanned_files, referenced_files, deleted_files, reclaimed_bytes) =
            tokio::task::spawn_blocking(move || {
                artifacts::sweep_orphans(
                    &root,
                    &referenced_keys,
                    &active_tasks,
                    cutoff,
                    req.grace_period_secs,
                    req.dry_run,
                )
            })
            .await
            .map_err(|_| StoreError::Unavailable("gc worker interrupted".into()))??;
        Ok(ArtifactGcResult {
            scanned_files,
            referenced_files,
            deleted_files,
            reclaimed_bytes,
            dry_run: req.dry_run,
        })
    }

    pub(super) async fn list_agent_actions_pg(
        &self,
        limit: usize,
    ) -> Result<Vec<AgentActionResult>, StoreError> {
        let rows = sqlx::query(sql::LIST_AGENT_ACTIONS_SQL)
            .bind(limit.max(1) as i64)
            .fetch_all(&self.pool)
            .await
            .map_err(map_err)?;
        let mut out = Vec::with_capacity(rows.len());
        for row in rows {
            let value: Value = row.try_get("result").map_err(map_err)?;
            if let Ok(action) = serde_json::from_value::<AgentActionResult>(value) {
                out.push(action);
            }
        }
        Ok(out)
    }

    pub(super) async fn list_config_history_pg(
        &self,
        limit: usize,
    ) -> Result<Vec<Value>, StoreError> {
        let rows = sqlx::query(
            "SELECT id, settings, (EXTRACT(EPOCH FROM activated_at) * 1000)::bigint AS ts_ms \
             FROM config_versions ORDER BY id DESC LIMIT $1",
        )
        .bind(limit.clamp(1, 200) as i64)
        .fetch_all(&self.pool)
        .await
        .map_err(map_err)?;
        let mut out = Vec::with_capacity(rows.len());
        for r in rows {
            let id: i64 = r.try_get("id").map_err(map_err)?;
            let settings: Value = r.try_get("settings").map_err(map_err)?;
            let ts_ms: i64 = r.try_get("ts_ms").map_err(map_err)?;
            out.push(json!({
                "version_id": id.to_string(),
                "timestamp": ts_ms,
                "actor": "control_plane",
                "reason": "config_version",
                "snapshot": settings,
            }));
        }
        Ok(out)
    }

    pub(super) async fn upload_queue_stats_pg(&self) -> Result<Value, StoreError> {
        let (queued, uploading, uploaded, error): (i64, i64, i64, i64) = sqlx::query_as(
            "SELECT \
               count(*) FILTER (WHERE state IN ('planned', 'blocked', 'ready', 'retry_wait')), \
               count(*) FILTER (WHERE state IN ('submitting', 'unknown')), \
               count(*) FILTER (WHERE state = 'confirmed'), \
               count(*) FILTER (WHERE state IN ('failed', 'cancelled')) \
             FROM delivery_items",
        )
        .fetch_one(&self.pool)
        .await
        .map_err(map_err)?;
        Ok(json!({
            "queued": queued.max(0),
            "uploading": uploading.max(0),
            "uploaded": uploaded.max(0),
            "error": error.max(0),
        }))
    }

    pub(super) async fn list_upload_queue_entries_pg(
        &self,
        limit: usize,
    ) -> Result<Vec<Value>, StoreError> {
        let rows = sqlx::query(
            "SELECT delivery_id, job_id, destination, profile_id, platform, series_key, \
                    episode_number, state, external_id, retry_count, last_error, \
                    (EXTRACT(EPOCH FROM updated_at) * 1000)::bigint AS updated_ms \
             FROM delivery_items ORDER BY updated_at DESC, delivery_id DESC LIMIT $1",
        )
        .bind(limit.clamp(1, 200) as i64)
        .fetch_all(&self.pool)
        .await
        .map_err(map_err)?;
        let mut out = Vec::with_capacity(rows.len());
        for r in rows {
            out.push(json!({
                "delivery_id": r.try_get::<i64, _>("delivery_id").map_err(map_err)?,
                "job_id": r.try_get::<String, _>("job_id").map_err(map_err)?,
                "destination": r.try_get::<String, _>("destination").map_err(map_err)?,
                "profile_id": r.try_get::<String, _>("profile_id").map_err(map_err)?,
                "platform": r.try_get::<String, _>("platform").map_err(map_err)?,
                "series_key": r.try_get::<Option<String>, _>("series_key").map_err(map_err)?,
                "episode_number": r.try_get::<Option<i32>, _>("episode_number").map_err(map_err)?,
                "state": r.try_get::<String, _>("state").map_err(map_err)?,
                "external_id": r.try_get::<Option<String>, _>("external_id").map_err(map_err)?,
                "retry_count": r.try_get::<i32, _>("retry_count").map_err(map_err)?,
                "last_error": r.try_get::<Option<String>, _>("last_error").map_err(map_err)?,
                "updated_ms": r.try_get::<i64, _>("updated_ms").map_err(map_err)?,
            }));
        }
        Ok(out)
    }

    pub(super) async fn list_browser_profiles_pg(&self) -> Result<Vec<Value>, StoreError> {
        let rows = sqlx::query(
            "SELECT profile_id, name, platform, profile_type, business_asset_id, \
                    session_status, cookies_valid, config \
             FROM browser_profiles ORDER BY name, profile_id LIMIT 200",
        )
        .fetch_all(&self.pool)
        .await
        .map_err(map_err)?;
        let mut out = Vec::with_capacity(rows.len());
        for r in rows {
            let mut merged = r
                .try_get::<Value, _>("config")
                .map_err(map_err)?
                .as_object()
                .cloned()
                .unwrap_or_default();
            // Canonical DB columns always win over stale config mirrors.
            merged.insert(
                "profile_id".into(),
                json!(r.try_get::<String, _>("profile_id").map_err(map_err)?),
            );
            merged.insert(
                "name".into(),
                json!(r.try_get::<String, _>("name").map_err(map_err)?),
            );
            merged.insert(
                "platform".into(),
                json!(r.try_get::<String, _>("platform").map_err(map_err)?),
            );
            merged.insert(
                "profile_type".into(),
                json!(r.try_get::<String, _>("profile_type").map_err(map_err)?),
            );
            merged.insert(
                "business_asset_id".into(),
                json!(r
                    .try_get::<String, _>("business_asset_id")
                    .map_err(map_err)?),
            );
            merged.insert(
                "session_status".into(),
                json!(r.try_get::<String, _>("session_status").map_err(map_err)?),
            );
            merged.insert(
                "cookies_valid".into(),
                json!(r.try_get::<bool, _>("cookies_valid").map_err(map_err)?),
            );
            out.push(Value::Object(merged));
        }
        Ok(out)
    }

    pub(super) async fn fetch_flag_simple(
        pool: &PgPool,
        key: &str,
    ) -> Result<Option<Value>, StoreError> {
        let row = sqlx::query("SELECT value FROM control_plane_flags WHERE key = $1")
            .bind(key)
            .fetch_optional(pool)
            .await
            .map_err(map_err)?;
        match row {
            Some(r) => Ok(Some(r.try_get::<Value, _>("value").map_err(map_err)?)),
            None => Ok(None),
        }
    }
}
