use domain::{compute_priority_score, LaneKey, PipelineStage, PriorityInput, StageScope};
use serde_json::{json, Value};
use sqlx::{Postgres, Row, Transaction};

use super::{
    local_graph::{self, Graph, Task},
    map_err, parse_job_status, parse_stage, scope_str, PgStore,
};
use crate::{CreateJobRequest, EnqueueTaskRequest, JobProgressView, StoreError, WorkflowMode};

impl PgStore {
    // ---- internal helpers -------------------------------------------------

    pub(super) async fn create(
        &self,
        req: CreateJobRequest,
        graph_v1: bool,
    ) -> Result<JobProgressView, StoreError> {
        self.create_with_seq(req, graph_v1, None, false).await
    }

    pub(super) async fn create_with_seq(
        &self,
        req: CreateJobRequest,
        graph_v1: bool,
        enqueue_seq: Option<i64>,
        v2: bool,
    ) -> Result<JobProgressView, StoreError> {
        self.require_configured_volume()?;
        if !graph_v1 && req.workflow_mode.is_some() {
            return Err(StoreError::InvalidInput(
                "workflow_mode requires /v1/jobs".into(),
            ));
        }
        let mut tx = self.pool.begin().await.map_err(map_err)?;
        let source_id = req
            .source_id
            .as_deref()
            .map(str::trim)
            .filter(|value| !value.is_empty());
        let snapshot_outputs =
            graph_v1 && req.workflow_mode.is_some() && (v2 || source_id.is_some());
        let mut langs = req.target_languages.clone();
        if snapshot_outputs {
            let mut seen = std::collections::HashSet::new();
            langs.retain_mut(|lang| {
                *lang = lang.trim().to_ascii_lowercase();
                !lang.is_empty() && seen.insert(lang.clone())
            });
        }
        if langs.is_empty() {
            langs.push("vi".into());
        }
        let target_json = serde_json::to_value(&langs)
            .map_err(|e| StoreError::InvalidInput(format!("target_languages: {e}")))?;
        let target_channels: Vec<String> = req
            .target_channels
            .iter()
            .map(|channel| channel.trim().to_string())
            .filter(|channel| !channel.is_empty())
            .collect();
        let render_profile_id = req
            .render_profile_id
            .as_deref()
            .map(str::trim)
            .filter(|value| !value.is_empty())
            .unwrap_or("0");
        let subtitle_policy = req
            .subtitle_policy
            .as_deref()
            .map(str::trim)
            .filter(|value| !value.is_empty())
            .unwrap_or("keep");
        let series_key = req
            .series_key
            .as_deref()
            .map(str::trim)
            .filter(|value| !value.is_empty());
        let included_series = match (series_key, req.episode_number) {
            (Some(key), Some(number)) => Self::series_config_tx(&mut tx, key)
                .await?
                .filter(|cfg| !super::series::parse_excluded_episodes(cfg).contains(&number))
                .map(|_| key),
            _ => None,
        };
        let mut voice_id = req
            .voice_id
            .as_deref()
            .map(str::trim)
            .filter(|value| !value.is_empty())
            .map(str::to_string);
        if voice_id.is_none() && !target_channels.is_empty() {
            voice_id = sqlx::query_scalar(
                "SELECT config->>'voice_id' FROM browser_profiles \
                 WHERE profile_id = ANY($1) AND COALESCE(config->>'voice_id','') <> '' \
                 ORDER BY profile_id LIMIT 1",
            )
            .bind(&target_channels)
            .fetch_optional(&mut *tx)
            .await
            .map_err(map_err)?;
        }

        // Keep zero in immutable intake JSON only. Counts reflect one pending probe until commit.
        let mut intake_request = graph_v1.then(|| json!(&req));
        let mut outputs = Vec::new();
        if snapshot_outputs {
            let mut ids = target_channels.clone();
            ids.sort();
            ids.dedup();
            let profiles: std::collections::HashMap<String, Value> =
                sqlx::query_as::<_, (String, Value)>(
                    "SELECT profile_id,config || jsonb_build_object('platform', platform) FROM browser_profiles WHERE profile_id = ANY($1)",
                )
                .bind(&ids)
                .fetch_all(&mut *tx)
                .await
                .map_err(map_err)?
                .into_iter()
                .collect();
            if let Some(id) = ids.iter().find(|id| !profiles.contains_key(*id)) {
                return Err(StoreError::InvalidInput(format!("unknown channel: {id}")));
            }
            let defaults: Option<Value> = sqlx::query_scalar(
                "SELECT c.settings FROM active_config a JOIN config_versions c ON c.id=a.version_id WHERE a.singleton FOR SHARE OF a",
            ).fetch_optional(&mut *tx).await.map_err(map_err)?;
            let chosen: Vec<_> = ids
                .into_iter()
                .map(|id| {
                    let cfg = profiles.get(&id).cloned().unwrap_or_else(|| json!({}));
                    (id, cfg)
                })
                .collect();
            outputs = local_graph::plan_outputs(
                &langs,
                &chosen,
                |cfg| {
                    super::leases::resolve_render_config_for_channel(
                        defaults
                            .as_ref()
                            .and_then(|s| s.pointer("/defaults/render_config")),
                        cfg["platform"].as_str(),
                        Some(cfg),
                    )
                },
                req.voice_id
                    .as_deref()
                    .map(str::trim)
                    .filter(|v| !v.is_empty()),
            )?;
            let share = match series_key {
                Some(key) => Self::series_sharing_tx(&mut tx, key).await?,
                None => true,
            };
            if let Some(mode) = req.workflow_mode.filter(|_| share) {
                local_graph::share_render_lanes(&mut outputs, mode);
            }
            local_graph::share_overlay_lanes(&mut outputs);
            if let Some(snapshot) = intake_request.as_mut() {
                snapshot["outputs"] = json!(outputs);
            }
            local_graph::retain_producers(&mut outputs);
        }
        let lanes: Vec<_> = if outputs.is_empty() {
            langs.clone()
        } else {
            outputs.iter().map(|o| o.lane.clone()).collect()
        };
        let chunks = req.num_chunks.max(u32::from(graph_v1));
        let inserted = sqlx::query(
            "INSERT INTO jobs (job_id, source_url, title, target_languages, num_chunks, remaining_chunks, priority_boost, graph_v1, workflow_mode, intake_request, config_version_id, source_id, voice_id, target_channels, render_profile_id, series_key, episode_number, subtitle_policy, series_title_reuse, intro_trim_seconds, enqueue_seq) \
             VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, (SELECT version_id FROM active_config WHERE $8 AND singleton), $11, $12, $13, $14, $15, $16, $17, $18, $19, COALESCE($20::bigint, nextval('job_intake_seq') * 256)) \
             ON CONFLICT (job_id) DO NOTHING",
        )
        .bind(&req.job_id)
        .bind(&req.source_url)
        .bind(&req.title)
        .bind(sqlx::types::Json(&target_json))
        .bind(chunks as i32)
        .bind(chunks as i32)
        .bind(req.priority_boost)
        .bind(graph_v1)
        .bind(req.workflow_mode.map(WorkflowMode::as_str))
        .bind(&intake_request)
        .bind(source_id)
        .bind(voice_id.as_deref())
        .bind(sqlx::types::Json(&target_channels))
        .bind(render_profile_id)
        .bind(series_key)
        .bind(req.episode_number)
        .bind(subtitle_policy)
        .bind(req.series_title_reuse)
        .bind(req.intro_trim_seconds)
        .bind(enqueue_seq)
        .execute(&mut *tx)
        .await
        .map_err(map_err)?;
        if inserted.rows_affected() == 0 {
            if intake_request.is_some() {
                let stored: Option<Value> =
                    sqlx::query_scalar("SELECT intake_request FROM jobs WHERE job_id = $1")
                        .bind(&req.job_id)
                        .fetch_one(&mut *tx)
                        .await
                        .map_err(map_err)?;
                if local_graph::matches_intake(stored.as_ref(), intake_request.as_ref()) {
                    return Self::load_job_progress_tx(&mut tx, &req.job_id).await;
                }
            }
            return Err(StoreError::AlreadyExists(format!("job {}", req.job_id)));
        }

        if let Some(key) = included_series {
            Self::clear_series_tx(&mut tx, key).await?;
        }
        if !outputs.is_empty() && outputs.iter().all(|o| o.skip_cleanup) {
            sqlx::query("UPDATE jobs SET watermark_state='skipped' WHERE job_id=$1")
                .bind(&req.job_id)
                .execute(&mut *tx)
                .await
                .map_err(map_err)?;
        }
        for lang in &lanes {
            sqlx::query(
                "INSERT INTO job_language_states (job_id, language) VALUES ($1, $2) \
                 ON CONFLICT (job_id, language) DO NOTHING",
            )
            .bind(&req.job_id)
            .bind(lang)
            .execute(&mut *tx)
            .await
            .map_err(map_err)?;
        }

        if graph_v1 {
            let root = Graph {
                job: &req.job_id,
                source: &req.source_url,
                title: &req.title,
                source_language: "zh",
                chunks,
                auto_chunks: req.num_chunks == 0,
                lanes: &lanes,
                outputs: &outputs,
                mode: req.workflow_mode,
                voice_id: voice_id.as_deref(),
                intro_trim_seconds: req.intro_trim_seconds,
            }
            .root();
            Self::insert_task_tx(&mut tx, &root).await?;
        }
        let view = Self::load_job_progress_tx(&mut tx, &req.job_id).await?;
        tx.commit().await.map_err(map_err)?;
        Ok(view)
    }

    pub(super) async fn progress_row_to_view(
        row: &sqlx::postgres::PgRow,
    ) -> Result<JobProgressView, StoreError> {
        let status_raw: String = row.try_get("status").map_err(map_err)?;
        Ok(JobProgressView {
            current_stage: row.try_get("current_stage").map_err(map_err)?,
            job_id: row.try_get("job_id").map_err(map_err)?,
            title: row.try_get("title").map_err(map_err)?,
            status: parse_job_status(&status_raw)?,
            is_paused: row.try_get("is_paused").map_err(map_err)?,
            draining: row.try_get("draining").map_err(map_err)?,
            priority_boost: row.try_get("priority_boost").map_err(map_err)?,
            num_chunks: row.try_get::<i32, _>("num_chunks").map_err(map_err)?.max(0) as u32,
            remaining_chunks: row
                .try_get::<i32, _>("remaining_chunks")
                .map_err(map_err)?
                .max(0) as u32,
            completion_pct: row.try_get("completion_pct").map_err(map_err)?,
            pending_tasks: row.try_get::<i64, _>("pending_tasks").map_err(map_err)? as usize,
            leased_tasks: row.try_get::<i64, _>("leased_tasks").map_err(map_err)? as usize,
            done_tasks: row.try_get::<i64, _>("done_tasks").map_err(map_err)? as usize,
            failed_tasks: row.try_get::<i64, _>("failed_tasks").map_err(map_err)? as usize,
            outputs: row
                .try_get::<Option<sqlx::types::Json<Vec<Value>>>, _>("outputs")
                .map_err(map_err)?
                .map(|v| v.0)
                .unwrap_or_default(),
            thumbnail_state: row.try_get("thumbnail_state").map_err(map_err)?,
        })
    }

    pub(super) async fn load_job_progress_tx(
        tx: &mut Transaction<'_, Postgres>,
        job_id: &str,
    ) -> Result<JobProgressView, StoreError> {
        let row = sqlx::query(&format!(
            "{} SELECT current_stage, job_id, title, status, is_paused, draining, priority_boost, num_chunks, \
             remaining_chunks, completion_pct, pending_tasks, leased_tasks, done_tasks, failed_tasks, \
             (SELECT intake_request->'outputs' FROM jobs WHERE jobs.job_id=$1) AS outputs, (SELECT thumbnail_state FROM jobs WHERE jobs.job_id = $1) AS thumbnail_state \
             FROM v_job_progress LEFT JOIN job_activity USING (job_id) WHERE job_id = $1",
            super::sql::JOB_ACTIVITY_SQL
        ))
        .bind(job_id)
        .fetch_optional(&mut **tx)
        .await
        .map_err(map_err)?
        .ok_or_else(|| StoreError::NotFound(format!("job {job_id}")))?;
        Self::progress_row_to_view(&row).await
    }

    pub(super) async fn insert_task_tx(
        tx: &mut Transaction<'_, Postgres>,
        req: &EnqueueTaskRequest,
    ) -> Result<u64, StoreError> {
        if req.stage == PipelineStage::Publish {
            return Err(StoreError::InvalidInput("publish disabled in lab".into()));
        }
        let job_row = sqlx::query(
            "SELECT num_chunks, remaining_chunks, priority_boost, graph_v1, edit_revision \
             FROM jobs WHERE job_id = $1 FOR NO KEY UPDATE",
        )
        .bind(&req.job_id)
        .fetch_optional(&mut **tx)
        .await
        .map_err(map_err)?
        .ok_or_else(|| StoreError::NotFound(format!("job {}", req.job_id)))?;

        let num_chunks: i32 = job_row.try_get("num_chunks").map_err(map_err)?;
        let remaining: i32 = job_row.try_get("remaining_chunks").map_err(map_err)?;
        let boost: i32 = job_row.try_get("priority_boost").map_err(map_err)?;
        let job_revision: Option<i64> =
            if job_row.try_get::<bool, _>("graph_v1").map_err(map_err)? {
                Some(job_row.try_get("edit_revision").map_err(map_err)?)
            } else {
                None
            };

        let lane = LaneKey::new(
            req.job_id.clone(),
            req.stage,
            req.language.clone(),
            req.chunk_index,
            req.segment_index,
        );
        let revision: i64 = sqlx::query_scalar(
            "SELECT revision FROM stage_revisions WHERE job_id = $1 AND stage = $2 AND language = $3",
        )
        .bind(&req.job_id)
        .bind(req.stage.as_str())
        .bind(&lane.language)
        .fetch_optional(&mut **tx)
        .await
        .map_err(map_err)?
        .unwrap_or(0);

        let active: i64 = sqlx::query_scalar(
            "SELECT count(*) FROM stage_tasks WHERE job_id = $1 AND status = 'leased'",
        )
        .bind(&req.job_id)
        .fetch_one(&mut **tx)
        .await
        .map_err(map_err)?;

        let total = num_chunks.max(0) as u32;
        let rem = remaining.max(0) as u32;
        // Keep parity with InMemoryStore (remaining clamped to total.max(1) in scoring)
        let score = compute_priority_score(PriorityInput {
            stage: req.stage,
            total_chunks: total,
            remaining_chunks: rem.min(total),
            priority_boost: boost,
            active_tasks_for_job: active.max(0) as u32,
        });
        let payload = if req.payload.is_null() {
            serde_json::json!({})
        } else {
            req.payload.clone()
        };

        let id: i64 = sqlx::query_scalar(
            "INSERT INTO stage_tasks \
             (job_id, stage, scope_type, item_key, language, chunk_index, segment_index, \
              task_revision, priority_score, remaining_chunks, payload, job_revision) \
             VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12) \
             RETURNING id",
        )
        .bind(&req.job_id)
        .bind(req.stage.as_str())
        .bind(scope_str(
            if job_revision.is_some()
                && matches!(req.stage, PipelineStage::AudioChunk | PipelineStage::Tts)
            {
                StageScope::Chunk
            } else {
                req.stage.scope()
            },
        ))
        .bind(lane.item_key())
        .bind(&lane.language)
        .bind(req.chunk_index)
        .bind(req.segment_index)
        .bind(revision)
        .bind(score)
        .bind(remaining)
        .bind(sqlx::types::Json(&payload))
        .bind(job_revision)
        .fetch_one(&mut **tx)
        .await
        .map_err(map_err)?;
        Ok(id as u64)
    }

    pub(super) async fn lock_job(
        tx: &mut Transaction<'_, Postgres>,
        job: &str,
    ) -> Result<sqlx::postgres::PgRow, StoreError> {
        sqlx::query("SELECT job_id, source_url, title, source_language, target_languages, num_chunks, graph_v1, workflow_mode, voice_id, intro_trim_seconds, COALESCE(intake_request->>'num_chunks' = '0', false) AS auto_chunks,COALESCE(intake_request->'outputs','[]'::jsonb) AS outputs FROM jobs WHERE job_id = $1 FOR NO KEY UPDATE")
            .bind(job).fetch_optional(&mut **tx).await.map_err(map_err)?
            .ok_or_else(|| StoreError::NotFound(format!("job {job}")))
    }

    pub(super) async fn lock_task_job(
        tx: &mut Transaction<'_, Postgres>,
        task: u64,
    ) -> Result<sqlx::postgres::PgRow, StoreError> {
        sqlx::query("SELECT j.job_id, j.source_url, j.title, j.source_language, j.target_languages, j.num_chunks, j.graph_v1, j.workflow_mode, j.voice_id, j.intro_trim_seconds, COALESCE(j.intake_request->>'num_chunks' = '0', false) AS auto_chunks,COALESCE(j.intake_request->'outputs','[]'::jsonb) AS outputs FROM jobs j JOIN stage_tasks t USING (job_id) WHERE t.id = $1 FOR NO KEY UPDATE OF j")
            .bind(task as i64).fetch_optional(&mut **tx).await.map_err(map_err)?
            .ok_or_else(|| StoreError::NotFound(format!("task {task}")))
    }

    pub(super) async fn graph_tasks(
        tx: &mut Transaction<'_, Postgres>,
        job: &str,
    ) -> Result<Vec<Task>, StoreError> {
        sqlx::query("SELECT t.stage, t.language, t.chunk_index, t.status, CASE WHEN t.status = 'done' THEN t.artifacts END AS output              FROM stage_tasks t LEFT JOIN stage_revisions r USING (job_id, stage, language)              WHERE t.job_id = $1 AND t.task_revision = COALESCE(r.revision, 0)")
            .bind(job).fetch_all(&mut **tx).await.map_err(map_err)?.iter().map(|r| {
                Ok(Task { stage: parse_stage(r.try_get("stage").map_err(map_err)?)?, lane: r.try_get("language").map_err(map_err)?,
                    chunk: r.try_get("chunk_index").map_err(map_err)?, output: r.try_get("output").map_err(map_err)?,
                    failed: matches!(r.try_get::<&str, _>("status").map_err(map_err)?, "failed" | "dead_letter") })
            }).collect()
    }

    pub(super) async fn refresh_graph(
        tx: &mut Transaction<'_, Postgres>,
        job: &Graph<'_>,
        tasks: &[Task],
    ) -> Result<bool, StoreError> {
        let (status, remaining) = job.progress(tasks);
        let status = serde_json::to_value(status).expect("serializable job status");
        let thumb = local_graph::thumbnail_state(tasks);
        let metadata = local_graph::metadata_state(tasks);
        let current: Option<(String, i32, String, String)> = sqlx::query_as(
            "SELECT status, remaining_chunks, COALESCE(thumbnail_state, ''), metadata_state FROM jobs WHERE job_id = $1",
        )
        .bind(job.job)
        .fetch_optional(&mut **tx)
        .await
        .map_err(map_err)?;
        let mut changed = false;
        if let Some((old_status, old_remaining, old_thumb, old_metadata)) = current {
            if old_status == "cancelled" {
                return Ok(false);
            }
            let next_status = if old_status == "pending" && status == "running" {
                old_status.clone()
            } else {
                status.as_str().unwrap_or_default().to_string()
            };
            if next_status != old_status
                || old_remaining != remaining as i32
                || old_thumb != thumb
                || old_metadata != metadata
            {
                sqlx::query(
                    "UPDATE jobs SET status = $1, remaining_chunks = $2, thumbnail_state = $3, metadata_state = $4, updated_at = now() \
                     WHERE job_id = $5",
                )
                .bind(&next_status)
                .bind(remaining as i32)
                .bind(&thumb)
                .bind(metadata)
                .bind(job.job)
                .execute(&mut **tx)
                .await
                .map_err(map_err)?;
                changed = true;
            }
        }
        for lane in job.lanes {
            let (state, path) = job.lane_result(lane, tasks);
            let existing: Option<(String, Option<String>)> = sqlx::query_as(
                "SELECT final_concat_state, final_video_rel_path FROM job_language_states \
                 WHERE job_id = $1 AND language = $2",
            )
            .bind(job.job)
            .bind(lane)
            .fetch_optional(&mut **tx)
            .await
            .map_err(map_err)?;
            if existing.as_ref().map(|(s, p)| (s.as_str(), p.as_deref())) != Some((state, path)) {
                sqlx::query("UPDATE job_language_states SET final_concat_state = $1, final_video_rel_path = $2, updated_at = now() WHERE job_id = $3 AND language = $4")
                    .bind(state).bind(path).bind(job.job).bind(lane).execute(&mut **tx).await.map_err(map_err)?;
                changed = true;
            }
        }
        Ok(changed)
    }

    pub(super) async fn refresh_graph_job(
        tx: &mut Transaction<'_, Postgres>,
        job: &str,
    ) -> Result<bool, StoreError> {
        let row = Self::lock_job(tx, job).await?;
        if row.try_get::<bool, _>("graph_v1").map_err(map_err)? {
            let record = GraphJob::from_row(&row)?;
            let tasks = Self::graph_tasks(tx, job).await?;
            return Self::refresh_graph(tx, &record.graph(), &tasks).await;
        }
        Ok(false)
    }
}

pub(super) struct GraphJob {
    id: String,
    source: String,
    title: String,
    source_language: String,
    pub(super) chunks: u32,
    auto_chunks: bool,
    pub(super) lanes: Vec<String>,
    pub(super) outputs: Vec<local_graph::ChannelOutput>,
    pub(super) mode: Option<WorkflowMode>,
    voice_id: Option<String>,
    intro_trim_seconds: f64,
}

impl GraphJob {
    pub(super) fn mode_from_row(
        row: &sqlx::postgres::PgRow,
    ) -> Result<Option<WorkflowMode>, StoreError> {
        let mode: Option<&str> = row.try_get("workflow_mode").map_err(map_err)?;
        mode.map(|mode| {
            serde_json::from_value(json!(mode))
                .map_err(|_| StoreError::Unavailable("invalid stored workflow mode".into()))
        })
        .transpose()
    }

    pub(super) fn from_row(row: &sqlx::postgres::PgRow) -> Result<Self, StoreError> {
        let mode = Self::mode_from_row(row)?;
        let mut outputs = row
            .try_get::<sqlx::types::Json<Vec<local_graph::ChannelOutput>>, _>("outputs")
            .map_err(map_err)?
            .0;
        local_graph::retain_producers(&mut outputs);
        Ok(Self {
            id: row.try_get("job_id").map_err(map_err)?,
            source: row.try_get("source_url").map_err(map_err)?,
            title: row.try_get("title").map_err(map_err)?,
            source_language: row.try_get("source_language").map_err(map_err)?,
            chunks: row.try_get::<i32, _>("num_chunks").map_err(map_err)? as u32,
            auto_chunks: row.try_get("auto_chunks").map_err(map_err)?,
            lanes: if outputs.is_empty() {
                row.try_get::<sqlx::types::Json<Vec<String>>, _>("target_languages")
                    .map_err(map_err)?
                    .0
            } else {
                outputs.iter().map(|o| o.lane.clone()).collect()
            },
            outputs,
            mode,
            voice_id: row
                .try_get::<Option<String>, _>("voice_id")
                .map_err(map_err)?
                .map(|voice| voice.trim().to_string())
                .filter(|voice| !voice.is_empty()),
            intro_trim_seconds: row
                .try_get::<f64, _>("intro_trim_seconds")
                .map_err(map_err)?
                .max(0.0),
        })
    }

    pub(super) fn graph(&self) -> Graph<'_> {
        Graph {
            job: &self.id,
            source: &self.source,
            title: &self.title,
            source_language: &self.source_language,
            chunks: self.chunks,
            auto_chunks: self.auto_chunks,
            lanes: &self.lanes,
            outputs: &self.outputs,
            mode: self.mode,
            voice_id: self.voice_id.as_deref(),
            intro_trim_seconds: self.intro_trim_seconds,
        }
    }
}
