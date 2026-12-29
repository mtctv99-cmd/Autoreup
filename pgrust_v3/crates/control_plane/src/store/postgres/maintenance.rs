use super::{local_graph::Task, GraphJob};
use super::{map_err, parse_stage, PgStore};
use crate::StoreError;
use serde_json::{json, Value};
use sqlx::Row;
use std::collections::{HashMap, HashSet};

struct Scope {
    job: Option<GraphJob>,
    done: Vec<String>,
    deliveries: Vec<String>,
}
impl Scope {
    fn affected(&self, task: &Value) -> Result<(bool, bool), StoreError> {
        if task["stage"] == "upload" {
            return Ok((true, false));
        }
        let Some(job) = &self.job else {
            return Ok((!self.deliveries.is_empty() || !self.done.is_empty(), false));
        };
        let graph = job.graph();
        // Probe a single failure so a committed final cannot mask the dependency.
        let probe = [Task {
            stage: parse_stage(task["stage"].as_str().unwrap())?,
            lane: task["language"].as_str().unwrap().to_owned(),
            chunk: None,
            output: None,
            failed: true,
        }];
        let affects = |lane: &str| graph.lane_result(lane, &probe).0 == "failed";
        let protected = self.done.iter().any(|l| affects(l))
            || self
                .deliveries
                .iter()
                .any(|l| !job.lanes.contains(l) || affects(l));
        let blocker = job
            .lanes
            .iter()
            .any(|l| !self.done.contains(l) && affects(l));
        Ok((protected, blocker))
    }
}
async fn scopes(
    tx: &mut sqlx::Transaction<'_, sqlx::Postgres>,
    ids: &[String],
) -> Result<HashMap<String, Scope>, StoreError> {
    let rows=sqlx::query(r#"WITH finals AS (
        SELECT t.job_id,t.language,t.artifacts->>'path' AS path,t.task_revision
        FROM stage_tasks t LEFT JOIN stage_revisions r USING(job_id,stage,language)
        WHERE t.job_id=ANY($1) AND t.stage='final_concat' AND t.status='done'
          AND t.task_revision=coalesce(r.revision,0))
        SELECT j.*,coalesce(intake_request->>'num_chunks'='0',false) AS auto_chunks,
          coalesce(intake_request->'outputs','[]'::jsonb) AS outputs,
          ARRAY(SELECT language FROM finals WHERE job_id=j.job_id) AS done,
          ARRAY(SELECT coalesce(f.language,CASE WHEN d.publication_intent LIKE 'review:%'
            THEN substr(d.publication_intent,8) ELSE '' END)
            FROM delivery_items d LEFT JOIN finals f ON f.job_id=d.job_id AND f.path=d.final_artifact_key
              AND f.task_revision=d.final_revision
            WHERE d.job_id=j.job_id AND d.state<>'cancelled') AS deliveries
        FROM jobs j WHERE j.job_id=ANY($1)"#).bind(ids).fetch_all(&mut **tx).await.map_err(map_err)?;
    rows.iter()
        .map(|r| {
            Ok((
                r.try_get("job_id").map_err(map_err)?,
                Scope {
                    job: r
                        .try_get::<bool, _>("graph_v1")
                        .map_err(map_err)?
                        .then(|| GraphJob::from_row(r))
                        .transpose()?,
                    done: r.try_get("done").map_err(map_err)?,
                    deliveries: r.try_get("deliveries").map_err(map_err)?,
                },
            ))
        })
        .collect()
}

type Artifact = (String, String, String, String);
// Mirror resolve_claim_inputs for the read-only batch. Submission still resolves
// the real claim inputs under the job lock.
fn missing_registered(task: &Value, refs: &HashSet<Artifact>) -> bool {
    let p = &task["payload"];
    let lane = task["language"].as_str().unwrap();
    let missing = |stage: &str, lang: &str, key: &Value| {
        key.as_str().is_none_or(|k| {
            !refs.contains(&(
                task["job_id"].as_str().unwrap().into(),
                stage.into(),
                lang.into(),
                k.into(),
            ))
        })
    };
    let stage = task["stage"].as_str().unwrap();
    if task["has_mode"] == true
        && matches!(
            stage,
            "separate_audio"
                | "audio_chunk"
                | "metadata"
                | "watermark"
                | "thumbnail"
                | "clean_chunk"
                | "overlay_chunk"
                | "final_concat"
        )
        && missing("job_init", "", &p["source_artifact_path"])
    {
        return true;
    }
    if matches!(stage, "stt" | "final_concat")
        && p["dubbed_audio"].as_array().is_some_and(|items| {
            items.iter().any(|a| {
                a["path"].is_string()
                    && missing("tts", p["tts_lane"].as_str().unwrap_or(lane), &a["path"])
            })
        })
    {
        return true;
    }
    match stage {
        "job_init" => {
            p["source_artifact_path"].is_string()
                && missing("download", "", &p["source_artifact_path"])
        }
        "stt" => missing("audio_chunk", lane, &p["audio"]["path"]),
        "overlay_chunk" => {
            p["clean_artifact_path"].is_string()
                && missing(
                    "clean_chunk",
                    p["clean_lane"].as_str().unwrap_or_default(),
                    &p["clean_artifact_path"],
                )
        }
        "final_concat" => {
            let owner = match p.get("overlay_lane") {
                None => lane,
                Some(value) => match value.as_str() {
                    Some(owner) if !owner.trim().is_empty() => owner,
                    _ => return true,
                },
            };
            p["inputs"]
                .as_array()
                .is_none_or(|items| items.iter().any(|k| missing("overlay_chunk", owner, k)))
                || (p["accompaniment_artifact_path"].is_string()
                    && missing("separate_audio", "", &p["accompaniment_artifact_path"]))
        }
        _ => false,
    }
}

// PgRust rejects the joined recursive input inside a correlated subquery.
// Dependencies are job-local. Reverse UNION visits each blocked ancestor
// once across shared paths and cycles. REVIEW protects delivery roots directly.
fn delivery_guard(single: bool) -> String {
    let scope = if single { "AND t.id=$1" } else { "" };
    format!(
        r#"
WITH RECURSIVE candidates AS MATERIALIZED (
    SELECT t.id,t.job_id FROM stage_tasks t JOIN jobs j ON t.job_id=j.job_id
    LEFT JOIN stage_revisions r ON r.job_id=t.job_id AND r.stage=t.stage AND r.language=t.language
    WHERE t.status IN ('failed','dead_letter') AND t.task_revision=coalesce(r.revision,0) {scope}
), edges AS MATERIALIZED (
    SELECT dep.depends_on_task_id AS src,child.id,
           (child.status IN ('done','leased') OR child.stage IN ('publish','upload')) AS protected
    FROM (SELECT DISTINCT job_id FROM candidates) scoped
    JOIN stage_tasks child ON child.job_id=scoped.job_id
    JOIN task_dependencies dep ON child.id=dep.task_id AND child.barrier_generation=dep.barrier_generation
    LEFT JOIN stage_revisions rev ON rev.job_id=child.job_id AND rev.stage=child.stage AND rev.language=child.language
    WHERE child.task_revision=coalesce(rev.revision,0) AND child.status<>'cancelled'
), blocked(id) AS (
    SELECT src FROM edges WHERE protected
    UNION SELECT e.src FROM blocked b JOIN edges e ON e.id=b.id
)
"#
    )
}

// Both paths evaluate the same guards. xmin identifies the reviewed row version,
// including a second failure of the same task after another operator retried it.
const REVIEW: &str = r#"
SELECT t.id AS task_id,t.job_id,t.stage,t.language,t.item_key,t.chunk_index,t.segment_index,
       t.status,t.retry_count,t.run_after,t.updated_at,
       -- Never echo arbitrary worker strings, even in code fields.
       CASE WHEN t.last_error_code IN (
           'artifact_sha_mismatch', 'artifact_size_mismatch', 'artifact_sync_failed',
           'bad_background_stem', 'bad_clean_chunk', 'bad_dubbed_item', 'bad_interval', 'bad_path',
           'bad_tts_timeline', 'concat_failed', 'download_all_engines_failed', 'download_engine_invalid',
           'download_no_output', 'download_no_video', 'download_policy_denied', 'download_probe_join',
           'download_speed_failed', 'download_url_invalid', 'empty_download', 'ffmpeg_failed',
           'ffprobe_failed', 'final_decode_failed', 'gpu_admission', 'gpu_busy', 'gpu_oom',
           'intro_trim_failed', 'invalid_cleanup', 'invalid_downloaded_media', 'invalid_inputs',
           'invalid_source_media', 'invalid_wav', 'io_error', 'join_error', 'lama_report_invalid',
           'lease_expired', 'metadata_probe_failed', 'metadata_probe_join', 'missing_artifact',
           'missing_audio', 'missing_background_stem', 'missing_dubbed_audio', 'missing_frame',
           'missing_inputs', 'missing_mask', 'missing_output', 'missing_output_path',
           'missing_source_artifact', 'missing_source_path', 'missing_source_url', 'missing_transcript',
           'missing_transcripts', 'missing_translated', 'missing_video_stream', 'nvenc_busy',
           'ocr_bad_json', 'ocr_bin_unconfigured', 'ocr_cache_missing', 'orphan_attempt',
           'output_exists', 'rename_failed', 'sdk_error', 'sep_bad_json', 'sep_failed',
           'sep_license_blocked', 'sep_unconfigured', 'series_concat_failed', 'series_concat_invalid',
           'series_sync_failed', 'source_copy_failed', 'stem_cache_io', 'stt_align_failed',
           'stt_bad_segments', 'stt_bad_timeline', 'stt_bad_timestamps', 'stt_bad_tokens',
           'stt_bin_bad_json', 'stt_cwd', 'stt_http_error', 'stt_http_status', 'stt_invalid_json',
           'stt_model_missing', 'stt_rate_limited', 'stt_resident_error', 'stt_resident_io',
           'stt_spawn_failed', 'stt_stdin_missing', 'stt_stdout_missing', 'stt_tokens_missing',
           'stt_unconfigured', 'stt_url_invalid', 'symlink_denied', 'tiger_cpu_busy', 'translate_failed',
           'translate_incomplete', 'translate_rate_limited', 'translate_tier_invalid',
           'translate_unconfigured', 'tts_capacity_busy', 'tts_failed', 'tts_overflow', 'tts_rate_limited',
           'tts_tier_invalid', 'tts_unconfigured', 'tts_voice_unavailable', 'unsupported_stage',
           'watermark_probe_failed', 'watermark_probe_join', 'watermark_sample_failed',
           'wav_read_failed', 'wav_write_failed'
       ) THEN t.last_error_code END AS last_error_code,
       attempt.error_class,
       CASE WHEN t.status='pending' THEN t.run_after <= now() END AS delay_elapsed,
       CASE WHEN t.status='pending' THEN
         CASE WHEN attempt.error_class IN ('NvencCapacity','GpuOom') THEN 'capacity'
              ELSE 'retry' END
       END AS wait_kind,
       j.status AS job_state, t.payload, t.job_revision IS NOT NULL AS graph_task, j.workflow_mode IS NOT NULL AS has_mode,        concat(t.xmin::text,'/',j.edit_revision,'/',t.task_revision) AS revision,
       CASE
         WHEN t.status NOT IN ('failed','dead_letter') THEN 'already_scheduled'
         WHEN t.stage IN ('publish','upload') OR t.id IN (SELECT id FROM blocked)
           THEN 'review_delivery'
         WHEN t.stage IN ('metadata','thumbnail') AND EXISTS (
             SELECT 1 FROM delivery_items d WHERE d.job_id=j.job_id
               AND (d.state NOT IN ('planned','blocked','cancelled') OR d.external_id IS NOT NULL)
           ) THEN 'review_delivery'
         WHEN (j.status NOT IN ('pending','running','waiting_retry','interrupted','failed')
               AND NOT (j.status='ready_local' AND j.graph_v1 AND t.job_revision IS NOT NULL
                        AND t.stage IN ('metadata','thumbnail')))
              OR (j.status='failed' AND NOT j.graph_v1) THEN 'job_closed'
         WHEN t.stage IN ('metadata','thumbnail') AND EXISTS (
             SELECT 1 FROM stage_tasks s LEFT JOIN stage_revisions sr USING(job_id,stage,language)
             WHERE s.job_id=t.job_id AND s.id<>t.id AND s.status<>'cancelled'
               AND s.task_revision=coalesce(sr.revision,0)
               AND (s.stage=t.stage OR (t.stage='metadata' AND s.stage='thumbnail'))
           ) THEN 'duplicate_task'
         WHEN j.is_paused OR j.draining THEN 'resume_job_first'
         WHEN EXISTS (SELECT 1 FROM stage_leases l WHERE l.task_id=t.id)
           OR EXISTS (SELECT 1 FROM task_attempts a WHERE a.task_id=t.id AND a.finished_at IS NULL)
           THEN 'check_leases'
         WHEN t.artifacts <> '{}'::jsonb
           OR EXISTS (SELECT 1 FROM artifacts a WHERE a.task_id=t.id)
           OR EXISTS (SELECT 1 FROM completion_receipts c WHERE c.task_id=t.id)
           OR EXISTS (SELECT 1 FROM task_attempts a WHERE a.task_id=t.id AND a.status='succeeded')
           THEN 'output_exists'
         WHEN EXISTS (SELECT 1 FROM stage_tasks s WHERE s.stage=t.stage AND s.item_key=t.item_key
                      AND s.task_revision=t.task_revision AND s.status IN ('pending','leased','done'))
           THEN 'duplicate_task'
         WHEN EXISTS (SELECT 1 FROM task_dependencies d WHERE d.task_id=t.id
                      AND d.barrier_generation=t.barrier_generation AND NOT d.satisfied)
           THEN 'check_dependencies'
       END AS blocked_reason
FROM stage_tasks t JOIN jobs j ON t.job_id=j.job_id
LEFT JOIN stage_revisions r ON r.job_id=t.job_id AND r.stage=t.stage AND r.language=t.language
-- Each claim advances the fence, invalidating the previous wait.
LEFT JOIN LATERAL (
    SELECT CASE WHEN a.error_class='transient' THEN 'Transient'
                WHEN a.error_class IN ('Transient','RateLimit','NvencCapacity','GpuOom',
                                       'InvalidInput','InvalidOutput','Permanent','Cancelled')
                THEN a.error_class END AS error_class
    FROM task_attempts a
    WHERE a.task_id=t.id AND a.fencing_token=t.fencing_token
      AND a.finished_at IS NOT NULL AND a.status IN ('failed','expired')
    ORDER BY a.attempt_id DESC LIMIT 1
) attempt ON true
WHERE t.task_revision=coalesce(r.revision,0)
  AND (t.status IN ('failed','dead_letter') OR (t.status='pending' AND (t.retry_count>0 OR t.run_after>now()
      OR attempt.error_class IN ('NvencCapacity','GpuOom') OR EXISTS (
      SELECT 1 FROM stage_events e WHERE e.task_id=t.id AND e.actor='operator' AND e.to_state='pending'))))
"#;

const REPAIR: &str = "repair_or_rollback_upstream_artifacts";
const WAIT: &str = "retry_remaining_failures";

impl PgStore {
    pub(super) async fn maintenance_review_pg(&self) -> Result<Value, StoreError> {
        let guard = delivery_guard(false);
        let sql = format!(
            r#"{guard}, review AS MATERIALIZED ({REVIEW})
        SELECT jsonb_build_object(
          'stages', coalesce((SELECT jsonb_agg(s ORDER BY stage) FROM (
            SELECT stage,count(*) FILTER (WHERE status='failed') failed,
              count(*) FILTER (WHERE status='dead_letter') dead_letter,
              count(*) FILTER (WHERE wait_kind='retry') retrying,
              count(*) FILTER (WHERE wait_kind='capacity') capacity_waiting,
              count(*) FILTER (WHERE blocked_reason IS NULL) actionable
            FROM review GROUP BY stage) s),'[]'::jsonb),
          'tasks', coalesce((SELECT jsonb_agg(to_jsonb(v) || jsonb_build_object('can_retry',blocked_reason IS NULL,
             'reason',coalesce(last_error_code, CASE error_class
               WHEN 'NvencCapacity' THEN 'capacity_unavailable'
               WHEN 'GpuOom' THEN 'gpu_oom'
               WHEN 'RateLimit' THEN 'rate_limited'
               WHEN 'InvalidInput' THEN 'invalid_input'
               WHEN 'InvalidOutput' THEN 'invalid_output'
               WHEN 'Permanent' THEN 'permanent_failure'
               WHEN 'Transient' THEN 'transient_failure'
               WHEN 'Cancelled' THEN 'cancelled'
               ELSE 'unknown' END))
             ORDER BY blocked_reason IS NOT NULL,updated_at DESC,task_id) FROM review v),'[]'::jsonb))"#
        );
        let mut tx = self.pool.begin().await.map_err(map_err)?;
        sqlx::query("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            .execute(&mut *tx)
            .await
            .map_err(map_err)?;
        let mut review: Value = sqlx::query_scalar(&sql)
            .fetch_one(&mut *tx)
            .await
            .map_err(map_err)?;
        let mut blocked = std::collections::HashMap::<String, u64>::new();
        let mut counts = std::collections::HashMap::<String, usize>::new();
        let tasks = review["tasks"].as_array_mut().unwrap();
        let ids: Vec<String> = tasks
            .iter()
            .map(|t| t["job_id"].as_str().unwrap().to_owned())
            .collect::<HashSet<_>>()
            .into_iter()
            .collect();
        let scope = scopes(&mut tx, &ids).await?;
        let refs: HashSet<Artifact> = if self.artifact_root.is_some() {
            sqlx::query_as::<_,Artifact>("SELECT job_id,stage,language,storage_key FROM v_current_artifacts WHERE job_id=ANY($1)").bind(&ids).fetch_all(&mut *tx).await.map_err(map_err)?.into_iter().collect()
        } else {
            HashSet::new()
        };
        for task in tasks.iter_mut() {
            let job = task["job_id"].as_str().unwrap();
            let (protected, blocker) = scope[job].affected(task)?;
            if task["job_state"] == "failed" && task["status"] != "pending" && blocker {
                *counts.entry(job.to_owned()).or_default() += 1;
            }
            if task["can_retry"] == true
                && (protected
                    || (self.artifact_root.is_some()
                        && task["graph_task"] == true
                        && missing_registered(task, &refs)))
            {
                task["can_retry"] = json!(false);
                task["blocked_reason"] = json!(if protected { "review_delivery" } else { REPAIR });
                *blocked
                    .entry(task["stage"].as_str().unwrap().to_owned())
                    .or_default() += 1;
            } else if task["status"] == "pending" && task["job_state"] == "failed" {
                task["blocked_reason"] = json!(WAIT);
            }
            for key in ["payload", "graph_task", "has_mode"] {
                task.as_object_mut().unwrap().remove(key);
            }
        }
        for task in tasks.iter_mut() {
            task["remaining_blockers"] = json!(counts
                .get(task["job_id"].as_str().unwrap())
                .copied()
                .unwrap_or_default());
        }
        tasks.sort_by_key(|t| t["can_retry"] != true);
        for stage in review["stages"].as_array_mut().unwrap() {
            if let Some(n) = blocked.get(stage["stage"].as_str().unwrap()) {
                stage["actionable"] = json!(stage["actionable"].as_u64().unwrap() - n);
            }
        }
        tx.commit().await.map_err(map_err)?;
        Ok(review)
    }

    // Count each failure once, only if it affects a currently failed lane.
    async fn failed_blockers(
        tx: &mut sqlx::Transaction<'_, sqlx::Postgres>,
        job: &str,
    ) -> Result<usize, StoreError> {
        let row=sqlx::query("SELECT jobs.*, COALESCE(intake_request->>'num_chunks'='0',false) AS auto_chunks, COALESCE(intake_request->'outputs','[]'::jsonb) AS outputs FROM jobs WHERE job_id=$1").bind(job).fetch_one(&mut **tx).await.map_err(map_err)?;
        if !row.try_get::<bool, _>("graph_v1").map_err(map_err)? {
            return Ok(0);
        }
        let record = super::GraphJob::from_row(&row)?;
        let graph = record.graph();
        let tasks = Self::graph_tasks(tx, job).await?;
        let failed_lanes: Vec<_> = record
            .lanes
            .iter()
            .filter(|lane| graph.lane_result(lane, &tasks).0 == "failed")
            .collect();
        Ok(tasks
            .iter()
            .filter(|task| {
                task.failed
                    && failed_lanes.iter().any(|lane| {
                        graph.lane_result(lane, std::slice::from_ref(*task)).0 == "failed"
                    })
            })
            .count())
    }

    async fn retry_inputs(
        &self,
        tx: &mut sqlx::Transaction<'_, sqlx::Postgres>,
        task: &mut Value,
    ) -> Result<Vec<Value>, StoreError> {
        if self.artifact_root.is_none() || task["graph_task"] != true {
            return Ok(Vec::new());
        }
        let mut payload = task["payload"].take();
        // Only inspect references supplied by the resolver, never payload overrides.
        let fields = [
            "source_artifacts",
            "input_artifacts",
            "dubbed_artifacts",
            "clean_artifacts",
            "accompaniment_artifacts",
        ];
        if let Some(obj) = payload.as_object_mut() {
            for field in fields {
                obj.remove(field);
            }
        }
        match self
            .resolve_claim_inputs(
                tx,
                task["job_id"].as_str().unwrap(),
                parse_stage(task["stage"].as_str().unwrap())?,
                task["language"].as_str().unwrap(),
                task["has_mode"] == true,
                &mut payload,
            )
            .await
        {
            Ok(()) => Ok(fields
                .into_iter()
                .filter_map(|field| payload[field].as_array())
                .flatten()
                .cloned()
                .collect()),
            Err(StoreError::Unavailable(msg))
                if matches!(
                    msg.as_str(),
                    "input artifact is not registered for this revision"
                        | "STT input reference missing"
                        | "final input references missing"
                        | "source artifact missing; roll back from job_init"
                ) =>
            {
                Err(StoreError::Conflict(REPAIR.into()))
            }
            Err(e) => Err(e),
        }
    }

    async fn retry_snapshot(
        &self,
        tx: &mut sqlx::Transaction<'_, sqlx::Postgres>,
        id: i64,
        revision: &str,
        lock: bool,
    ) -> Result<(sqlx::postgres::PgRow, Vec<Value>), StoreError> {
        if lock {
            Self::lock_task_job(tx, id as u64).await?;
            // Side tasks span all lanes. Stabilize delivery state before REVIEW
            // takes its statement snapshot, using the same lock order as rollback.
            sqlx::query(
                "SELECT d.delivery_id FROM delivery_items d JOIN stage_tasks t USING(job_id)
                 WHERE t.id=$1 AND t.stage IN ('metadata','thumbnail')
                 ORDER BY d.delivery_id FOR UPDATE OF d",
            )
            .bind(id)
            .fetch_all(&mut **tx)
            .await
            .map_err(map_err)?;
            // PgRust rejects ROW_MARK_COPY on the joined review. Lock before
            // re-reading xmin and guards, and reject skipped rows.
            sqlx::query("SELECT id FROM stage_tasks WHERE id=$1 FOR UPDATE SKIP LOCKED")
                .bind(id)
                .fetch_optional(&mut **tx)
                .await
                .map_err(map_err)?
                .ok_or_else(|| {
                    StoreError::Conflict("task unavailable, refresh maintenance".into())
                })?;
        }
        let guard = delivery_guard(true);
        let sql = format!("{guard} SELECT q.*,to_jsonb(q) AS task FROM ({REVIEW} AND t.id=$1) q");
        let row = sqlx::query(&sql)
            .bind(id)
            .fetch_optional(&mut **tx)
            .await
            .map_err(map_err)?
            .ok_or_else(|| StoreError::Conflict("task unavailable, refresh maintenance".into()))?;
        if row.try_get::<&str, _>("revision").map_err(map_err)? != revision {
            return Err(StoreError::Conflict("review changed".into()));
        }
        if let Some(reason) = row
            .try_get::<Option<String>, _>("blocked_reason")
            .map_err(map_err)?
        {
            return Err(StoreError::Conflict(reason));
        }
        let mut task: Value = row.try_get("task").map_err(map_err)?;
        let job: &str = row.try_get("job_id").map_err(map_err)?;
        if scopes(tx, &[job.to_owned()]).await?[job].affected(&task)?.0 {
            return Err(StoreError::Conflict("review_delivery".into()));
        }
        let inputs = self.retry_inputs(tx, &mut task).await?;
        Ok((row, inputs))
    }

    fn verify_retry_inputs(&self, inputs: Vec<Value>) -> Result<Vec<Value>, StoreError> {
        let root = self
            .artifact_root
            .as_ref()
            .expect("configured artifact root");
        self.require_configured_volume()?;
        for input in &inputs {
            let key = input["path"]
                .as_str()
                .ok_or_else(|| StoreError::Conflict(REPAIR.into()))?;
            domain::validate_relative_storage_key(key)
                .map_err(|_| StoreError::Conflict(REPAIR.into()))?;
            let (size, hash) =
                super::artifacts::read_artifact(root, key).map_err(|err| match err.kind() {
                    std::io::ErrorKind::NotFound | std::io::ErrorKind::InvalidData => {
                        StoreError::Conflict(REPAIR.into())
                    }
                    _ => StoreError::Unavailable("cannot verify upstream artifact volume".into()),
                })?;
            if input["size_bytes"] != size || input["sha256"] != hex::encode(hash) {
                return Err(StoreError::Conflict(REPAIR.into()));
            }
        }
        self.require_configured_volume()?;
        Ok(inputs)
    }

    pub(super) async fn maintenance_retry_pg(
        &self,
        id: i64,
        revision: &str,
        delay: i64,
    ) -> Result<Value, StoreError> {
        if id <= 0 || !(0..=604800).contains(&delay) {
            return Err(StoreError::InvalidInput("invalid task or delay".into()));
        }
        // Hash immutable attempt files without holding locks or a pool connection.
        let verified = if self.artifact_root.is_some() {
            let mut tx = self.pool.begin().await.map_err(map_err)?;
            let (_, inputs) = self.retry_snapshot(&mut tx, id, revision, false).await?;
            tx.commit().await.map_err(map_err)?;
            if inputs.is_empty() {
                Some(inputs)
            } else {
                let store = self.clone();
                Some(
                    tokio::task::spawn_blocking(move || store.verify_retry_inputs(inputs))
                        .await
                        .map_err(|_| {
                            StoreError::Unavailable("artifact verification interrupted".into())
                        })??,
                )
            }
        } else {
            None
        };
        let mut tx = self.pool.begin().await.map_err(map_err)?;
        let (row, inputs) = self.retry_snapshot(&mut tx, id, revision, true).await?;
        if verified.is_some_and(|snapshot| snapshot != inputs) {
            return Err(StoreError::Conflict("review changed".into()));
        }
        let job: &str = row.try_get("job_id").map_err(map_err)?;
        // Keep retry history and exhaustion count. A manual retry grants one attempt.
        // Other failures can retain an old run_after. Match only the current attempt.
        let (run_after, effective_delay): (Value, i64) = sqlx::query_as(
            "WITH stamp AS (SELECT clock_timestamp() AS ts)
             UPDATE stage_tasks t SET status='pending', updated_at=stamp.ts,
                run_after=GREATEST(stamp.ts + $2::bigint * interval '1 second',
                    CASE WHEN t.status='dead_letter' AND EXISTS (
                        SELECT 1 FROM task_attempts a WHERE a.task_id=t.id
                          AND a.fencing_token=t.fencing_token AND a.status='failed'
                          AND a.finished_at IS NOT NULL AND a.error_class='RateLimit'
                    ) THEN t.run_after END)
             FROM stamp WHERE t.id=$1
             RETURNING to_jsonb(t.run_after),
                       ceil(extract(epoch FROM (t.run_after - stamp.ts)))::bigint",
        )
        .bind(id)
        .bind(delay)
        .fetch_one(&mut *tx)
        .await
        .map_err(map_err)?;

        if row.try_get::<&str, _>("job_state").map_err(map_err)? == "ready_local" {
            // Side work never reopens media lanes or changes delivery plans.
            sqlx::query(
                "UPDATE jobs SET thumbnail_state='pending',updated_at=now() WHERE job_id=$1",
            )
            .bind(job)
            .execute(&mut *tx)
            .await
            .map_err(map_err)?;
        } else {
            sqlx::query(
                "UPDATE jobs SET status='pending',updated_at=now() WHERE job_id=$1 AND status='failed'",
            )
            .bind(job)
            .execute(&mut *tx)
            .await
            .map_err(map_err)?;
            Self::refresh_graph_job(&mut tx, job).await?;
        }
        let state: String = sqlx::query_scalar("SELECT status FROM jobs WHERE job_id=$1")
            .bind(job)
            .fetch_one(&mut *tx)
            .await
            .map_err(map_err)?;
        let count = if state == "failed" {
            Self::failed_blockers(&mut tx, job).await?
        } else {
            0
        };
        let result = json!({"scheduled":true,"task_id":id,"run_after":run_after,"delay_seconds":effective_delay,"requested_delay_seconds":delay,"job_state":state,"remaining_blockers":count,"blocked_reason":(state=="failed").then_some(WAIT)});
        Self::insert_event_tx(
            &mut tx,
            job,
            Some(id),
            parse_stage(row.try_get("stage").map_err(map_err)?)?,
            row.try_get("language").map_err(map_err)?,
            row.try_get("item_key").map_err(map_err)?,
            row.try_get("status").map_err(map_err)?,
            "pending",
            "operator",
            None,
            None,
            None,
            &result,
        )
        .await?;
        tx.commit().await.map_err(map_err)?;
        Ok(result)
    }
}

#[test]
fn final_review_checks_shared_overlay_and_own_audio() {
    let mut task = json!({"job_id":"j", "language":"secondary", "stage":"final_concat",
        "payload":{"inputs":["video"], "overlay_lane":"primary",
                   "dubbed_audio":[{"path":"audio"}]}});
    let artifact = |stage: &str, lane: &str, key: &str| -> Artifact {
        ("j".into(), stage.into(), lane.into(), key.into())
    };
    let audio = artifact("tts", "secondary", "audio");
    let mut refs = HashSet::from([artifact("overlay_chunk", "primary", "video"), audio.clone()]);
    assert!(!missing_registered(&task, &refs));
    refs.remove(&audio);
    assert!(missing_registered(&task, &refs));
    refs.insert(audio);
    task["payload"]
        .as_object_mut()
        .unwrap()
        .remove("overlay_lane");
    assert!(missing_registered(&task, &refs));
    refs.insert(artifact("overlay_chunk", "secondary", "video"));
    assert!(!missing_registered(&task, &refs));
    task["payload"]["overlay_lane"] = json!("");
    assert!(missing_registered(&task, &refs));
}
