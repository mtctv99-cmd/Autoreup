use domain::{validate_job_transition, PipelineStage};
use serde_json::Value;

use super::{artifacts, local_graph, map_err, parse_job_status, GraphJob, PgStore};
use crate::{
    CommitRequest, CommitResponse, CompletionReceipt, EnqueueTaskRequest, FailRequest,
    FailResponse, StoreError, WorkerErrorKind,
};

impl PgStore {
    pub(super) async fn commit_task_pg(
        &self,
        req: CommitRequest,
    ) -> Result<CommitResponse, StoreError> {
        let mut tx = self.pool.begin().await.map_err(map_err)?;
        let job_row = Self::lock_task_job(&mut tx, req.task_id).await?;
        let payload = serde_json::to_value(&req).expect("serializable completion");
        if let Some((request, response)) =
            sqlx::query_as::<_, (Value, sqlx::types::Json<CommitResponse>)>(
                "SELECT request, response FROM completion_receipts WHERE task_id = $1",
            )
            .bind(req.task_id as i64)
            .fetch_optional(&mut *tx)
            .await
            .map_err(map_err)?
        {
            return if request == payload {
                Ok(response.0)
            } else {
                Err(StoreError::Conflict(
                    "completion does not match receipt".into(),
                ))
            };
        }
        let info =
            Self::verify_lease_tx(&mut tx, req.task_id, req.lease_id, req.fencing_token).await?;

        self.require_configured_volume()?;
        let graph_job = info
            .job_revision
            .map(|_| GraphJob::from_row(&job_row))
            .transpose()?;
        let receipt = if let (Some(job_revision), Some(job)) = (info.job_revision, &graph_job) {
            local_graph::validate_output(
                &req,
                info.stage,
                info.task_revision as u64,
                job.mode,
                job.chunks,
                &info.payload,
            )?;
            Some(CompletionReceipt {
                lease_id: req.lease_id,
                fencing_token: req.fencing_token,
                task_revision: info.task_revision as u64,
                job_revision: job_revision as u64,
            })
        } else {
            None
        };

        if let (Some(root), Some(key), Some(_)) = (
            &self.artifact_root,
            req.artifacts["path"].as_str(),
            &receipt,
        ) {
            let root = root.clone();
            let storage_key = key.to_owned();
            let (bytes, hash) =
                tokio::task::spawn_blocking(move || artifacts::inspect(&root, &storage_key))
                    .await
                    .map_err(|_| {
                        StoreError::Unavailable("artifact verification interrupted".into())
                    })??;
            if req
                .artifacts
                .get("size_bytes")
                .is_some_and(|size| size.as_i64() != Some(bytes))
            {
                return Err(StoreError::InvalidInput(
                    "artifact size does not match file".into(),
                ));
            }
            Self::verify_lease_tx(&mut tx, req.task_id, req.lease_id, req.fencing_token).await?;
            sqlx::query("INSERT INTO artifacts (task_id, lease_id, storage_key, size_bytes, sha256) VALUES ($1, $2, $3, $4, $5)")
                .bind(info.task_id).bind(req.lease_id).bind(key).bind(bytes).bind(hash)
                .execute(&mut *tx).await.map_err(map_err)?;
            if info.stage == PipelineStage::FinalConcat {
                delivery::planner::plan_final_for_review(
                    &mut tx,
                    &info.job_id,
                    &info.language,
                    info.task_revision,
                    key,
                )
                .await
                .map_err(|e| StoreError::Unavailable(format!("delivery review planning: {e}")))?;
            }
        }

        Self::release_slots(&mut tx, req.lease_id, req.fencing_token as i64).await?;
        sqlx::query(
            "UPDATE task_attempts SET status = 'succeeded', finished_at = clock_timestamp() \
             WHERE task_id = $1 AND lease_id = $2 AND fencing_token = $3 AND finished_at IS NULL",
        )
        .bind(info.task_id)
        .bind(req.lease_id)
        .bind(req.fencing_token as i64)
        .execute(&mut *tx)
        .await
        .map_err(map_err)?;
        sqlx::query("DELETE FROM stage_leases WHERE task_id = $1 AND lease_id = $2")
            .bind(info.task_id)
            .bind(req.lease_id)
            .execute(&mut *tx)
            .await
            .map_err(map_err)?;

        let artifacts = if req.artifacts.is_null() {
            serde_json::json!({})
        } else {
            req.artifacts.clone()
        };
        sqlx::query(
            "UPDATE stage_tasks SET status = 'done', artifacts = $1, updated_at = now() \
             WHERE id = $2",
        )
        .bind(sqlx::types::Json(&artifacts))
        .bind(info.task_id)
        .execute(&mut *tx)
        .await
        .map_err(map_err)?;

        if info.stage == PipelineStage::FinalConcat {
            if let Some(full_path) = artifacts
                .get("full_series_path")
                .and_then(Value::as_str)
                .filter(|path| !path.is_empty())
            {
                domain::validate_relative_storage_key(full_path)
                    .map_err(|err| StoreError::InvalidInput(err.to_string()))?;
                if let Some(root) = self.artifact_root.clone() {
                    let storage_key = full_path.to_owned();
                    tokio::task::spawn_blocking(move || artifacts::inspect(&root, &storage_key))
                        .await
                        .map_err(|_| {
                            StoreError::Unavailable(
                                "series artifact verification interrupted".into(),
                            )
                        })??;
                }
                Self::persist_full_series_tx(&mut tx, &info.job_id, &info.language, full_path)
                    .await?;
            }
        }

        sqlx::query(
            "UPDATE task_dependencies SET satisfied = true \
             WHERE depends_on_task_id = $1 AND NOT satisfied",
        )
        .bind(info.task_id)
        .execute(&mut *tx)
        .await
        .map_err(map_err)?;

        if receipt.is_none() {
            if let Some(rem) = req.set_remaining_chunks {
                sqlx::query(
                    "UPDATE jobs SET remaining_chunks = $1, updated_at = now() WHERE job_id = $2",
                )
                .bind(rem as i32)
                .bind(&info.job_id)
                .execute(&mut *tx)
                .await
                .map_err(map_err)?;
            }

            if let Some(next_status) = req.set_job_status {
                let current_raw: String = sqlx::query_scalar(
                    "SELECT status FROM jobs WHERE job_id = $1 FOR NO KEY UPDATE",
                )
                .bind(&info.job_id)
                .fetch_one(&mut *tx)
                .await
                .map_err(map_err)?;
                let current = parse_job_status(&current_raw)?;
                validate_job_transition(current, next_status)?;
                let next_raw = serde_json::to_value(next_status)
                    .map_err(|e| StoreError::Unavailable(e.to_string()))?
                    .as_str()
                    .unwrap_or("pending")
                    .to_string();
                sqlx::query("UPDATE jobs SET status = $1, updated_at = now() WHERE job_id = $2")
                    .bind(next_raw)
                    .bind(&info.job_id)
                    .execute(&mut *tx)
                    .await
                    .map_err(map_err)?;
            }
        }

        Self::insert_event_tx(
            &mut tx,
            &info.job_id,
            Some(info.task_id),
            info.stage,
            &info.language,
            &info.item_key,
            "leased",
            "done",
            &format!("worker:{}", req.worker_id),
            Some(req.fencing_token as i64),
            None,
            None,
            &serde_json::json!({ "artifacts": artifacts }),
        )
        .await?;

        let next = if let Some(mut job) = graph_job {
            if info.stage == PipelineStage::JobInit {
                if let Some(bounds) = artifacts["boundaries_ms"].as_array() {
                    // validate_output checked the complete plan. Publish counts and fanout
                    // under the same job lock and transaction as the completion receipt.
                    job.chunks = (bounds.len() - 1) as u32;
                    sqlx::query("UPDATE jobs SET num_chunks = $1, remaining_chunks = $1, updated_at = now() WHERE job_id = $2")
                        .bind(job.chunks as i32)
                        .bind(&info.job_id)
                        .execute(&mut *tx)
                        .await
                        .map_err(map_err)?;
                }
            }
            let graph = job.graph();
            let tasks = Self::graph_tasks(&mut tx, &info.job_id).await?;
            Self::refresh_graph(&mut tx, &graph, &tasks).await?;
            graph.successors(info.stage, &info.language, info.chunk, &tasks)
        } else {
            req.next_items
                .into_iter()
                .map(|next| EnqueueTaskRequest {
                    job_id: info.job_id.clone(),
                    stage: next.stage,
                    language: next.language,
                    chunk_index: next.chunk_index,
                    segment_index: next.segment_index,
                    payload: next.payload,
                })
                .collect()
        };
        let mut enqueued_task_ids = Vec::with_capacity(next.len());
        for task in next {
            let is_final = task.stage == PipelineStage::FinalConcat;
            let lane = task.language.clone();
            let job_id_for_dep = task.job_id.clone();
            let new_id = Self::insert_task_tx(&mut tx, &task).await?;
            if is_final {
                let upstream_ids: Vec<i64> = sqlx::query_scalar(
                    "SELECT t.id FROM stage_tasks t \
                     LEFT JOIN stage_revisions r USING (job_id, stage, language) \
                     WHERE t.job_id = $1 AND t.stage = 'overlay_chunk' AND t.language = $2 \
                       AND t.status = 'done' AND t.task_revision = COALESCE(r.revision, 0) \
                     ORDER BY t.chunk_index ASC",
                )
                .bind(&job_id_for_dep)
                .bind(&lane)
                .fetch_all(&mut *tx)
                .await
                .map_err(map_err)?;
                let dep_count = upstream_ids.len() as i32;
                let rev: i64 =
                    sqlx::query_scalar("SELECT task_revision FROM stage_tasks WHERE id = $1")
                        .bind(new_id as i64)
                        .fetch_one(&mut *tx)
                        .await
                        .map_err(map_err)?;
                sqlx::query(
                    "UPDATE stage_tasks SET barrier_generation = $1, expected_dependency_count = $2 WHERE id = $3",
                )
                .bind(rev)
                .bind(dep_count)
                .bind(new_id as i64)
                .execute(&mut *tx)
                .await
                .map_err(map_err)?;
                for dep_id in upstream_ids {
                    sqlx::query(
                        "INSERT INTO task_dependencies (task_id, depends_on_task_id, barrier_generation, satisfied) \
                         VALUES ($1, $2, $3, true) ON CONFLICT DO NOTHING",
                    )
                    .bind(new_id as i64)
                    .bind(dep_id)
                    .bind(rev)
                    .execute(&mut *tx)
                    .await
                    .map_err(map_err)?;
                }
            }
            enqueued_task_ids.push(new_id);
        }
        let response = CommitResponse {
            committed_task_id: req.task_id,
            enqueued_task_ids,
            receipt,
        };
        sqlx::query("INSERT INTO completion_receipts (task_id, lease_id, fencing_token, task_revision, job_revision, request, response) VALUES ($1, $2, $3, $4, $5, $6, $7)")
            .bind(info.task_id).bind(req.lease_id).bind(req.fencing_token as i64).bind(info.task_revision).bind(info.job_revision)
            .bind(payload).bind(sqlx::types::Json(&response)).execute(&mut *tx).await.map_err(map_err)?;
        tx.commit().await.map_err(map_err)?;
        Ok(response)
    }

    pub(super) async fn fail_task_pg(&self, req: FailRequest) -> Result<FailResponse, StoreError> {
        let mut tx = self.pool.begin().await.map_err(map_err)?;
        let info =
            Self::verify_lease_tx(&mut tx, req.task_id, req.lease_id, req.fencing_token).await?;

        if req.error_kind == WorkerErrorKind::GpuOom {
            if let Some(gpu_idx) = req.gpu_index {
                let cooldown = req.oom_cooldown_ms.max(1_000);
                sqlx::query(
                    "INSERT INTO gpu_health (gpu_index, oom_cooldown_until, last_error, updated_at,node_id) \
                     VALUES ($1, now() + ($2::bigint * interval '1 millisecond'), $3, now(),(SELECT CASE WHEN boot_id IS NULL THEN '' ELSE node_id END FROM stage_leases WHERE lease_id=$4)) \
                     ON CONFLICT (node_id,gpu_index) DO UPDATE SET \
                       oom_cooldown_until = EXCLUDED.oom_cooldown_until, \
                       last_error = EXCLUDED.last_error, \
                       updated_at = now()",
                )
                .bind(gpu_idx as i32)
                .bind(cooldown)
                .bind(&req.error_message)
                .bind(req.lease_id)
                .execute(&mut *tx)
                .await
                .map_err(map_err)?;
            }
        }

        Self::release_slots(&mut tx, req.lease_id, req.fencing_token as i64).await?;
        sqlx::query("DELETE FROM stage_leases WHERE task_id = $1 AND lease_id = $2")
            .bind(info.task_id)
            .bind(req.lease_id)
            .execute(&mut *tx)
            .await
            .map_err(map_err)?;

        let mut retry_count = info.retry_count;
        let (status_str, to_state): (&str, &str) = match req.error_kind {
            WorkerErrorKind::NvencCapacity => {
                sqlx::query(
                    "UPDATE stage_tasks SET status = 'pending', run_after = now() + interval '1 second', \
                     last_error_code = $1, last_error_msg = $2, updated_at = now() WHERE id = $3",
                )
                .bind(&req.error_code)
                .bind(&req.error_message)
                .bind(info.task_id)
                .execute(&mut *tx)
                .await
                .map_err(map_err)?;
                ("pending", "pending")
            }
            WorkerErrorKind::GpuOom => {
                sqlx::query(
                    "UPDATE stage_tasks SET status = 'pending', run_after = now() + interval '500 milliseconds', \
                     last_error_code = $1, last_error_msg = $2, updated_at = now() WHERE id = $3",
                )
                .bind(&req.error_code)
                .bind(&req.error_message)
                .bind(info.task_id)
                .execute(&mut *tx)
                .await
                .map_err(map_err)?;
                ("pending", "pending")
            }
            WorkerErrorKind::Transient | WorkerErrorKind::InvalidOutput => {
                let (count, status) = Self::schedule_retry(
                    &mut tx,
                    info.task_id,
                    retry_count,
                    &req.error_code,
                    &req.error_message,
                )
                .await?;
                retry_count = count;
                (status, status)
            }
            WorkerErrorKind::RateLimit => {
                let delay_ms = req.retry_after_ms.unwrap_or(5_000).clamp(1_000, 300_000) as i64;
                let next_count = retry_count.saturating_add(1);
                let status = if next_count < 5 {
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
                .bind(next_count as i32)
                .bind(delay_ms)
                .bind(&req.error_code)
                .bind(&req.error_message)
                .bind(info.task_id)
                .execute(&mut *tx)
                .await
                .map_err(map_err)?;
                retry_count = next_count;
                (status, status)
            }
            WorkerErrorKind::Permanent | WorkerErrorKind::InvalidInput => {
                retry_count += 1;
                sqlx::query(
                    "UPDATE stage_tasks SET status = 'failed', retry_count = $1, \
                     last_error_code = $2, last_error_msg = $3, updated_at = now() WHERE id = $4",
                )
                .bind(retry_count as i32)
                .bind(&req.error_code)
                .bind(&req.error_message)
                .bind(info.task_id)
                .execute(&mut *tx)
                .await
                .map_err(map_err)?;
                ("failed", "failed")
            }
            WorkerErrorKind::Cancelled => {
                sqlx::query(
                    "UPDATE stage_tasks SET status = 'cancelled', last_error_code = $1, \
                     last_error_msg = $2, updated_at = now() WHERE id = $3",
                )
                .bind(&req.error_code)
                .bind(&req.error_message)
                .bind(info.task_id)
                .execute(&mut *tx)
                .await
                .map_err(map_err)?;
                ("cancelled", "cancelled")
            }
        };

        let attempt_status = if status_str == "cancelled" {
            "cancelled"
        } else {
            "failed"
        };
        sqlx::query(
            "UPDATE task_attempts SET status = $1, error_class = $2, error_code = $3, \
             error_message = $4, finished_at = clock_timestamp() \
             WHERE task_id = $5 AND lease_id = $6 AND fencing_token = $7 AND finished_at IS NULL",
        )
        .bind(attempt_status)
        .bind(format!("{:?}", req.error_kind))
        .bind(&req.error_code)
        .bind(&req.error_message)
        .bind(info.task_id)
        .bind(req.lease_id)
        .bind(req.fencing_token as i64)
        .execute(&mut *tx)
        .await
        .map_err(map_err)?;

        Self::insert_event_tx(
            &mut tx,
            &info.job_id,
            Some(info.task_id),
            info.stage,
            &info.language,
            &info.item_key,
            "leased",
            to_state,
            "worker",
            Some(req.fencing_token as i64),
            Some(&req.error_code),
            Some(&req.error_message),
            &serde_json::json!({ "error_kind": format!("{:?}", req.error_kind) }),
        )
        .await?;

        if info.job_revision.is_some() && matches!(status_str, "dead_letter" | "failed") {
            Self::refresh_graph_job(&mut tx, &info.job_id).await?;
        }
        tx.commit().await.map_err(map_err)?;
        Ok(FailResponse {
            task_id: req.task_id,
            status: status_str.to_string(),
            retry_count,
        })
    }
}
