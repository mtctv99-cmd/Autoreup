/// Rank candidate IDs without locks. Claim rechecks eligibility after locking jobs.
pub const CLAIM_CANDIDATES_SQL: &str = r#"
WITH candidates AS MATERIALIZED (
SELECT t.id, t.job_id, j.remaining_chunks, t.run_after, t.created_at,
       (j.status = 'pending' AND t.stage IN ('job_init', 'download')) AS starts_job,
       (
         CASE t.stage
           WHEN 'publish' THEN 1100.0
           WHEN 'final_concat' THEN 1000.0
           WHEN 'overlay_chunk' THEN 850.0
           WHEN 'tts' THEN 700.0
           WHEN 'translate' THEN 600.0
           WHEN 'stt' THEN 500.0
           WHEN 'audio_chunk' THEN 400.0
           WHEN 'watermark' THEN 300.0
           WHEN 'download' THEN 200.0
           WHEN 'metadata' THEN 450.0
           WHEN 'job_init' THEN 100.0
           WHEN 'thumbnail' THEN 900.0
           ELSE 0.0
         END
         + ((GREATEST(j.num_chunks, 1) - LEAST(GREATEST(j.remaining_chunks, 0), GREATEST(j.num_chunks, 1)))::float8
            / GREATEST(j.num_chunks, 1)::float8) * 300.0
         + 250.0 / (1.0 + LEAST(GREATEST(j.remaining_chunks, 0), GREATEST(j.num_chunks, 1))::float8)
         + j.priority_boost::float8 * 50.0
         + LEAST(GREATEST(EXTRACT(EPOCH FROM (now() - t.created_at)), 0.0) / 10.0, 600.0)
         - (SELECT count(*) FROM stage_tasks x WHERE x.job_id = t.job_id AND x.status = 'leased')::float8 * 5.0
       ) AS computed_priority
FROM stage_tasks t
JOIN jobs j ON j.job_id = t.job_id
LEFT JOIN config_versions profile ON profile.id = j.config_version_id
WHERE t.status = 'pending'
  AND (j.workflow_mode IS NULL OR profile.settings->>'stt_profile' = $4)
  AND t.run_after <= now()
  AND t.stage = ANY($1::text[])
  AND t.stage <> 'publish'
  AND j.is_paused = false
  AND j.draining = false
  AND NOT EXISTS (
        SELECT 1 FROM task_dependencies d
        WHERE d.task_id = t.id
          AND d.barrier_generation = t.barrier_generation
          AND NOT d.satisfied
      )
  AND (j.status NOT IN ('completed', 'failed', 'cancelled', 'ready_local', 'ready_for_upload', 'uploading', 'uploaded', 'upload_failed')
       OR (j.status = 'ready_local' AND t.stage IN ('thumbnail', 'metadata', 'watermark')))
), new_jobs AS (
    SELECT job_id FROM (
        SELECT DISTINCT ON (job_id) job_id, computed_priority, remaining_chunks, run_after, created_at, id
        FROM candidates WHERE starts_job
        ORDER BY job_id, computed_priority DESC, remaining_chunks, run_after, created_at, id
    ) first_task
    ORDER BY computed_priority DESC, remaining_chunks, run_after, created_at, id
    LIMIT $3
)
SELECT id, job_id, computed_priority FROM candidates
WHERE NOT starts_job OR job_id IN (SELECT job_id FROM new_jobs)
ORDER BY computed_priority DESC, remaining_chunks, run_after, created_at, id
LIMIT $2
"#;

pub const LOCK_CLAIM_JOBS_SQL: &str = r#"
SELECT job_id, status, workflow_mode, config_version_id, target_channels FROM jobs
WHERE job_id = ANY($1::text[]) AND NOT is_paused AND NOT draining
  AND status IN ('pending', 'running', 'waiting_retry', 'interrupted', 'ready_local')
ORDER BY job_id FOR NO KEY UPDATE SKIP LOCKED
"#;

pub const LOCK_CLAIM_TASKS_SQL: &str = r#"
SELECT t.id, t.stage, t.language, t.chunk_index, t.segment_index,
       t.item_key, t.task_revision, t.payload, t.job_revision
FROM stage_tasks t
WHERE t.id = ANY($1::bigint[]) AND t.status = 'pending' AND t.run_after <= now()
FOR UPDATE OF t SKIP LOCKED
"#;

// Aggregate once; the per-job LATERAL view hits pgrust's D1108 at larger row counts.
pub const LIST_JOB_PROGRESS_SQL: &str = r#"
SELECT j.job_id, j.title, j.status, j.is_paused, j.draining, j.priority_boost,
       j.num_chunks, j.remaining_chunks,
       CASE WHEN j.num_chunks <= 0 THEN 0.0 ELSE ROUND(
           (j.num_chunks - GREATEST(j.remaining_chunks, 0))::numeric / j.num_chunks * 100.0, 2
       ) END::float8 AS completion_pct,
       COALESCE(t.pending_tasks, 0) AS pending_tasks,
       COALESCE(t.leased_tasks, 0) AS leased_tasks,
       COALESCE(t.done_tasks, 0) AS done_tasks,
       COALESCE(t.failed_tasks, 0) AS failed_tasks,
       j.thumbnail_state
FROM jobs j
LEFT JOIN (
    SELECT st.job_id,
           count(*) FILTER (WHERE st.status = 'pending') AS pending_tasks,
           count(*) FILTER (WHERE st.status = 'leased') AS leased_tasks,
           count(*) FILTER (WHERE st.status = 'done') AS done_tasks,
           count(*) FILTER (WHERE st.status IN ('failed', 'dead_letter')) AS failed_tasks
    FROM stage_tasks st
    JOIN jobs owner USING (job_id)
    LEFT JOIN stage_revisions r USING (job_id, stage, language)
    WHERE NOT owner.graph_v1 OR st.task_revision = COALESCE(r.revision, 0)
    GROUP BY st.job_id
) t USING (job_id)
ORDER BY j.remaining_chunks ASC, j.priority_boost DESC, j.job_id ASC
"#;

pub const LIST_AGENT_ACTIONS_SQL: &str = r#"
SELECT result FROM agent_actions
ORDER BY action_id DESC
LIMIT $1
"#;
