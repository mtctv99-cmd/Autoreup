// Resume requires a new slot once all leases from before pause/drain have closed.
pub const ACTIVE_JOBS_SQL: &str = r#"
SELECT count(*) FROM jobs j
WHERE j.status IN ('running', 'waiting_retry', 'interrupted')
AND ((NOT j.is_paused AND NOT j.draining AND NOT j.admission_parked)
     OR EXISTS (SELECT 1 FROM stage_tasks x WHERE x.job_id=j.job_id AND x.status='leased'))
"#;

macro_rules! eligible_tasks {
    () => {
        r#"
FROM stage_tasks t
JOIN jobs j ON j.job_id = t.job_id
LEFT JOIN config_versions profile ON profile.id = j.config_version_id
LEFT JOIN stage_revisions rev ON rev.job_id = t.job_id AND rev.stage = t.stage AND rev.language = t.language
WHERE (NOT j.graph_v1 OR t.task_revision = COALESCE(rev.revision, 0))
  AND t.status = 'pending'
  AND (j.workflow_mode IS NULL OR profile.settings->>'stt_profile' = $1)
  AND t.run_after <= now()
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
  AND ($2 OR (j.status <> 'pending' AND NOT j.admission_parked) OR j.status='ready_local'
       OR EXISTS (SELECT 1 FROM stage_tasks live WHERE live.job_id=t.job_id AND live.status='leased'))
  AND NOT (t.stage='final_concat' AND COALESCE(j.series_key,'')<>'' AND j.episode_number IS NOT NULL
       AND EXISTS (SELECT 1 FROM series sr WHERE sr.series_key=j.series_key AND sr.content_type='short_film')
       AND EXISTS (SELECT 1 FROM stage_tasks peer JOIN jobs owner ON owner.job_id=peer.job_id
                   WHERE owner.series_key=j.series_key AND peer.stage='final_concat'
                     AND peer.language=t.language AND peer.status='leased' AND peer.id<>t.id))
"#
    };
}

pub const ELIGIBLE_COUNTS_SQL: &str = concat!(
    "SELECT t.stage, j.workflow_mode, count(*) ",
    eligible_tasks!(),
    " GROUP BY t.stage, j.workflow_mode"
);

pub const BACKLOG_SQL: &str = concat!(
    "SELECT count(*) FILTER (WHERE t.stage='tts'), count(*) FILTER (WHERE t.stage IN ('clean_chunk','overlay_chunk')) ",
    eligible_tasks!(),
    " AND t.stage IN ('tts','clean_chunk','overlay_chunk')"
);

/// FIFO across videos. The score only breaks ties within the same video.
pub const CLAIM_CANDIDATES_SQL: &str = concat!(
    r#"SELECT t.id, t.job_id,
       (
         CASE t.stage
           WHEN 'publish' THEN 1100.0
           WHEN 'final_concat' THEN 1000.0
           WHEN 'clean_chunk' THEN 850.0 WHEN 'overlay_chunk' THEN 850.0
           WHEN 'tts' THEN 700.0
           WHEN 'translate' THEN 600.0
           WHEN 'stt' THEN 500.0
           WHEN 'separate_audio' THEN 850.0 WHEN 'audio_chunk' THEN 400.0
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
"#,
    eligible_tasks!(),
    r#" AND t.stage = ANY($3::text[]) AND NOT (t.id = ANY($4::bigint[]))
    AND (NOT $5 OR (t.stage NOT IN ('job_init','download','tts')
         AND NOT (t.stage='stt' AND COALESCE(j.workflow_mode,'')='subtitle_only')
         AND NOT (t.stage='translate' AND COALESCE(j.workflow_mode,'') IN ('subtitle_translated','original_vocals'))))
    AND (NOT $6 OR (t.stage NOT IN ('job_init','download')
         AND NOT (t.stage='translate' AND COALESCE(j.workflow_mode,'') NOT IN ('subtitle_translated','original_vocals'))))
ORDER BY j.enqueue_seq ASC, computed_priority DESC, t.run_after, t.created_at, t.id
LIMIT $7"#
);

pub const LOCK_CLAIM_JOBS_SQL: &str = r#"
SELECT job_id, status, workflow_mode, config_version_id, target_channels, admission_parked FROM jobs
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

// A batch may cover several chunks. Only report an unambiguous live assignment.
macro_rules! live_tasks {
    () => {
        r#"WITH live_tasks AS (
    SELECT l.worker_id, l.node_id, l.boot_id, l.worker_boot_id, l.task_id, t.job_id, t.stage
    FROM stage_leases l
    JOIN stage_tasks t ON t.id = l.task_id AND t.fencing_token = l.fencing_token
    JOIN jobs j ON j.job_id = t.job_id
    LEFT JOIN stage_revisions r ON (r.job_id, r.stage, r.language) = (t.job_id, t.stage, t.language)
    WHERE l.expires_at > now() AND t.status = 'leased'
      AND t.task_revision = COALESCE(r.revision, 0)
      AND NOT j.is_paused AND j.status IN ('pending', 'running', 'waiting_retry', 'interrupted')
)
"#
    };
}

macro_rules! job_activity {
    ($hint:literal) => {
        concat!(
            live_tasks!(),
            ", job_activity AS ",
            $hint,
            r#"(
    SELECT job_id, CASE WHEN min(stage) = max(stage) THEN min(stage) END AS current_stage
    FROM live_tasks GROUP BY job_id
)
"#
        )
    };
}

pub(super) const JOB_ACTIVITY_SQL: &str = job_activity!("");

// Apply the detail cap only after checking ambiguity across the full batch.
macro_rules! worker_activity {
    () => {
        concat!(
            live_tasks!(),
            r#", ranked_tasks AS (
    SELECT l.*, row_number() OVER (PARTITION BY l.worker_id, l.node_id ORDER BY l.task_id) AS rn
    FROM live_tasks l JOIN worker_registry w USING (worker_id, node_id)
    WHERE l.boot_id IS NOT DISTINCT FROM w.report_boot
      AND l.worker_boot_id IS NOT DISTINCT FROM w.report_worker
      AND NOT EXISTS (SELECT 1 FROM retired_boot_ids b WHERE b.node_id = l.node_id AND
          ((b.worker_id = '' AND b.boot_id = l.boot_id) OR
           (b.worker_id = l.worker_id AND b.boot_id = l.worker_boot_id)))
-- Keep the ordered aggregate separate from registry admission evaluation (pgrust D1371).
), worker_activity AS MATERIALIZED (
    SELECT worker_id, node_id,
           CASE WHEN min(job_id) = max(job_id) AND min(stage) = max(stage) THEN min(job_id) END AS job_id,
           CASE WHEN min(job_id) = max(job_id) AND min(stage) = max(stage) THEN min(stage) END AS stage,
           jsonb_agg(jsonb_build_object('task_id', task_id, 'job_id', job_id, 'stage', stage)
                     ORDER BY task_id) FILTER (WHERE rn <= 64) AS assignments
    FROM ranked_tasks GROUP BY worker_id, node_id
)
"#
        )
    };
}

pub(super) const SCHEDULER_WORKERS_SQL: &str = concat!(
    worker_activity!(),
    r#"SELECT jsonb_build_object('worker_id',w.worker_id,'node_id',w.node_id,'stages',w.stages,'admission',w.current_admission,'online',w.last_seen_at>now()-interval '90 seconds'
            AND NOT EXISTS (SELECT 1 FROM retired_boot_ids b WHERE b.node_id=w.node_id AND
                ((b.worker_id='' AND b.boot_id=w.report_boot) OR (b.worker_id=w.worker_id AND b.boot_id=w.report_worker))),
            'last_seen_ms',(extract(epoch from w.last_seen_at)*1000)::bigint,'assignments',COALESCE(a.assignments,'[]'::jsonb),'leased',(SELECT count(*) FROM stage_leases l WHERE l.worker_id=w.worker_id AND l.node_id=w.node_id AND l.expires_at>now())) FROM worker_registry_status w LEFT JOIN worker_activity a USING (worker_id, node_id) ORDER BY w.last_seen_at DESC,w.worker_id"#
);

pub(super) const LIST_WORKERS_SQL: &str = concat!(
    worker_activity!(),
    r#"SELECT w.worker_id, w.node_id, w.stages, (EXTRACT(EPOCH FROM w.last_seen_at) * 1000)::bigint AS last_seen_ms,
       (SELECT count(*) FROM stage_leases l WHERE l.worker_id = w.worker_id AND l.node_id = w.node_id AND l.expires_at > now()) AS active_leases,
       a.job_id AS current_job_id, a.stage, w.current_admission, COALESCE(a.assignments, '[]'::jsonb) AS assignments
FROM worker_registry_status w
LEFT JOIN worker_activity a USING (worker_id, node_id)
ORDER BY w.last_seen_at DESC, w.worker_id LIMIT 200"#
);

// Aggregate once; the per-job LATERAL view hits pgrust's D1108 at larger row counts.
pub const LIST_JOB_PROGRESS_SQL: &str = concat!(
    // PgRust D2129 when the live-stage aggregate is inlined alongside task counts.
    job_activity!("MATERIALIZED "),
    r#"
SELECT j.job_id, j.title, j.status, j.is_paused, j.draining, j.priority_boost,
       j.num_chunks, j.remaining_chunks,
       CASE WHEN j.num_chunks <= 0 THEN 0.0 ELSE ROUND(
           (j.num_chunks - GREATEST(j.remaining_chunks, 0))::numeric / j.num_chunks * 100.0, 2
       ) END::float8 AS completion_pct,
       COALESCE(t.pending_tasks, 0) AS pending_tasks,
       COALESCE(t.leased_tasks, 0) AS leased_tasks,
       COALESCE(t.done_tasks, 0) AS done_tasks,
       COALESCE(t.failed_tasks, 0) AS failed_tasks,
       j.thumbnail_state, j.intake_request->'outputs' AS outputs, a.current_stage
FROM jobs j
LEFT JOIN job_activity a USING (job_id)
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
ORDER BY j.enqueue_seq ASC
"#
);

pub const LIST_AGENT_ACTIONS_SQL: &str = r#"
SELECT result FROM agent_actions
ORDER BY action_id DESC
LIMIT $1
"#;
