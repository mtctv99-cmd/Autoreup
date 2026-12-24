-- Keep legacy counts; graph v1 reports only effective stage/lane revisions.
CREATE OR REPLACE VIEW v_job_progress AS
SELECT
    j.job_id,
    j.title,
    j.status,
    j.is_paused,
    j.draining,
    j.priority_boost,
    j.num_chunks,
    j.remaining_chunks,
    COALESCE(c_stats.total_chunks, j.num_chunks, 0) AS tracked_chunks,
    COALESCE(c_stats.stt_done_chunks, 0) AS stt_done_chunks,
    COALESCE(cl_stats.overlay_done_lanes, 0) AS overlay_done_lanes,
    COALESCE(sl_stats.total_segment_lanes, 0) AS total_segment_lanes,
    COALESCE(sl_stats.tts_done_lanes, 0) AS tts_done_lanes,
    COALESCE(sl_stats.tts_pending_lanes, 0) AS tts_pending_lanes,
    COALESCE(t_stats.pending_tasks, 0) AS pending_tasks,
    COALESCE(t_stats.leased_tasks, 0) AS leased_tasks,
    COALESCE(t_stats.done_tasks, 0) AS done_tasks,
    COALESCE(t_stats.failed_tasks, 0) AS failed_tasks,
    CASE
        WHEN j.num_chunks <= 0 THEN 0.0
        ELSE ROUND(
            (
                (j.num_chunks - GREATEST(j.remaining_chunks, 0))::numeric
                / GREATEST(j.num_chunks, 1)::numeric
            ) * 100.0,
            2
        )::float8
    END AS completion_pct,
    j.updated_at
FROM jobs j
LEFT JOIN LATERAL (
    SELECT
        COUNT(*) AS total_chunks,
        COUNT(*) FILTER (WHERE stt_state = 'done') AS stt_done_chunks
    FROM chunks c
    WHERE c.job_id = j.job_id
) c_stats ON true
LEFT JOIN LATERAL (
    SELECT
        COUNT(*) FILTER (WHERE overlay_chunk_state = 'done') AS overlay_done_lanes
    FROM chunk_language_states cl
    WHERE cl.job_id = j.job_id
) cl_stats ON true
LEFT JOIN LATERAL (
    SELECT
        COUNT(*) AS total_segment_lanes,
        COUNT(*) FILTER (WHERE tts_state = 'done') AS tts_done_lanes,
        COUNT(*) FILTER (WHERE tts_state IN ('pending', 'retry_scheduled')) AS tts_pending_lanes
    FROM segment_language_states sl
    WHERE sl.job_id = j.job_id
) sl_stats ON true
LEFT JOIN LATERAL (
    SELECT
        COUNT(*) FILTER (WHERE status = 'pending') AS pending_tasks,
        COUNT(*) FILTER (WHERE status = 'leased') AS leased_tasks,
        COUNT(*) FILTER (WHERE status = 'done') AS done_tasks,
        COUNT(*) FILTER (WHERE status IN ('failed', 'dead_letter')) AS failed_tasks
    FROM stage_tasks st
    LEFT JOIN stage_revisions r USING (job_id, stage, language)
    WHERE st.job_id = j.job_id
      AND (NOT j.graph_v1 OR st.task_revision = COALESCE(r.revision, 0))
) t_stats ON true;
