-- PgRust v3 Initial Schema (PostgreSQL 16+)
-- Single Source of Truth replacing Redis Blackboard + SQLite + manifest.json

CREATE EXTENSION IF NOT EXISTS pgcrypto;

-- 1) Jobs & Multi-Language Job States
CREATE TABLE IF NOT EXISTS jobs (
    job_id              TEXT PRIMARY KEY,
    source_url          TEXT NOT NULL,
    source_id           TEXT,
    content_type        TEXT NOT NULL DEFAULT 'video', -- 'video' | 'short_film' | 'playlist'
    series_key          TEXT,
    episode_number      INT,
    title               TEXT NOT NULL DEFAULT '',
    original_title      TEXT NOT NULL DEFAULT '',
    status              TEXT NOT NULL DEFAULT 'pending',
    is_paused           BOOLEAN NOT NULL DEFAULT false,
    orchestrator        TEXT NOT NULL DEFAULT 'pgrust', -- 'pgrust' | 'sever_v2'
    source_language     TEXT NOT NULL DEFAULT 'zh',
    target_languages    JSONB NOT NULL DEFAULT '["vi"]'::jsonb,
    render_profile_id   TEXT NOT NULL DEFAULT '0',
    voice_id            TEXT,
    target_channels     JSONB NOT NULL DEFAULT '[]'::jsonb,
    series_title_reuse  BOOLEAN NOT NULL DEFAULT false,
    output_volume_id    TEXT,
    output_rel_dir      TEXT,
    num_chunks          INT NOT NULL DEFAULT 0,
    remaining_chunks    INT NOT NULL DEFAULT 0,
    priority_boost      INT NOT NULL DEFAULT 0,
    edit_revision       BIGINT NOT NULL DEFAULT 0,

    -- Single-valued job stages
    job_init_state      TEXT NOT NULL DEFAULT 'pending',
    metadata_state      TEXT NOT NULL DEFAULT 'pending',
    download_state      TEXT NOT NULL DEFAULT 'pending',
    watermark_state     TEXT NOT NULL DEFAULT 'pending',
    audio_chunk_state   TEXT NOT NULL DEFAULT 'pending',
    thumbnail_state     TEXT NOT NULL DEFAULT 'pending',

    created_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_jobs_active_remaining
    ON jobs (remaining_chunks ASC, priority_boost DESC, created_at ASC)
    WHERE status NOT IN ('completed', 'uploaded', 'cancelled', 'failed') AND is_paused = false;

CREATE INDEX IF NOT EXISTS idx_jobs_series_ep
    ON jobs (series_key, episode_number)
    WHERE series_key IS NOT NULL;

CREATE TABLE IF NOT EXISTS job_language_states (
    job_id                  TEXT NOT NULL REFERENCES jobs(job_id) ON DELETE CASCADE,
    language                TEXT NOT NULL,
    translated_title        TEXT NOT NULL DEFAULT '',
    translate_state         TEXT NOT NULL DEFAULT 'pending',
    final_concat_state      TEXT NOT NULL DEFAULT 'pending',
    publish_state           TEXT NOT NULL DEFAULT 'pending',
    final_video_rel_path    TEXT,
    full_series_rel_path    TEXT,
    queued_for_upload       BOOLEAN NOT NULL DEFAULT false,
    updated_at              TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (job_id, language)
);

-- 2) Chunks & Multi-Language Chunk States
CREATE TABLE IF NOT EXISTS chunks (
    job_id              TEXT NOT NULL REFERENCES jobs(job_id) ON DELETE CASCADE,
    chunk_index         INT NOT NULL,
    stt_state           TEXT NOT NULL DEFAULT 'pending',
    audio_rel_path      TEXT,
    video_rel_path      TEXT,
    vocals_rel_path     TEXT,
    duration_ms         INT,
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (job_id, chunk_index)
);

CREATE TABLE IF NOT EXISTS chunk_language_states (
    job_id                  TEXT NOT NULL,
    chunk_index             INT NOT NULL,
    language                TEXT NOT NULL,
    translate_state         TEXT NOT NULL DEFAULT 'pending',
    overlay_chunk_state     TEXT NOT NULL DEFAULT 'pending',
    overlay_chunk_rel_path  TEXT,
    updated_at              TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (job_id, chunk_index, language),
    FOREIGN KEY (job_id, chunk_index) REFERENCES chunks(job_id, chunk_index) ON DELETE CASCADE
);

-- 3) Segments & Multi-Language Segment States
CREATE TABLE IF NOT EXISTS segments (
    job_id              TEXT NOT NULL,
    chunk_index         INT NOT NULL,
    segment_index       INT NOT NULL,
    start_sec           DOUBLE PRECISION NOT NULL,
    end_sec             DOUBLE PRECISION NOT NULL,
    source_text         TEXT NOT NULL DEFAULT '',
    manual_source_text  TEXT,
    edit_revision       BIGINT NOT NULL DEFAULT 0,
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (job_id, chunk_index, segment_index),
    FOREIGN KEY (job_id, chunk_index) REFERENCES chunks(job_id, chunk_index) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS segment_language_states (
    job_id              TEXT NOT NULL,
    chunk_index         INT NOT NULL,
    segment_index       INT NOT NULL,
    language            TEXT NOT NULL,
    translated_text     TEXT NOT NULL DEFAULT '',
    manual_translation  TEXT,
    tier_used           TEXT NOT NULL DEFAULT '',
    tts_state           TEXT NOT NULL DEFAULT 'pending',
    duration_ms         INT,
    raw_audio_ref       TEXT,
    tts_audio_rel_path  TEXT,
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (job_id, chunk_index, segment_index, language),
    FOREIGN KEY (job_id, chunk_index, segment_index) REFERENCES segments(job_id, chunk_index, segment_index) ON DELETE CASCADE
);

-- 4) Independent Revisions per (job_id, stage, language)
CREATE TABLE IF NOT EXISTS stage_revisions (
    job_id              TEXT NOT NULL REFERENCES jobs(job_id) ON DELETE CASCADE,
    stage               TEXT NOT NULL,
    language            TEXT NOT NULL DEFAULT '',
    revision            BIGINT NOT NULL DEFAULT 0,
    PRIMARY KEY (job_id, stage, language)
);

-- 5) Atomic Task Queue & Fencing Leases
CREATE TABLE IF NOT EXISTS stage_tasks (
    id                  BIGSERIAL PRIMARY KEY,
    job_id              TEXT NOT NULL REFERENCES jobs(job_id) ON DELETE CASCADE,
    stage               TEXT NOT NULL,
    scope_type          TEXT NOT NULL, -- 'job' | 'chunk' | 'segment'
    item_key            TEXT NOT NULL,
    language            TEXT NOT NULL DEFAULT '',
    chunk_index         INT,
    segment_index       INT,
    task_revision       BIGINT NOT NULL DEFAULT 0,
    status              TEXT NOT NULL DEFAULT 'pending', -- 'pending' | 'leased' | 'done' | 'failed' | 'dead_letter' | 'cancelled'
    priority_score      DOUBLE PRECISION NOT NULL DEFAULT 0,
    remaining_chunks    INT NOT NULL DEFAULT 0,
    run_after           TIMESTAMPTZ NOT NULL DEFAULT now(),
    retry_count         INT NOT NULL DEFAULT 0,
    last_error_code     TEXT,
    last_error_msg      TEXT,
    payload             JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_stage_tasks_active_rev
    ON stage_tasks (stage, item_key, task_revision)
    WHERE status IN ('pending', 'leased');

-- Index ưu tiên job sắp hoàn tất (priority_score DESC, remaining_chunks ASC) để tránh kẹt 99%
CREATE INDEX IF NOT EXISTS idx_stage_tasks_claim_near_complete
    ON stage_tasks (stage, priority_score DESC, remaining_chunks ASC, run_after ASC, created_at ASC)
    WHERE status = 'pending';

CREATE INDEX IF NOT EXISTS idx_stage_tasks_job_stage
    ON stage_tasks (job_id, stage, status);

CREATE TABLE IF NOT EXISTS stage_leases (
    lease_id            UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    task_id             BIGINT NOT NULL UNIQUE REFERENCES stage_tasks(id) ON DELETE CASCADE,
    fencing_token       BIGINT NOT NULL,
    worker_id           TEXT NOT NULL,
    node_id             TEXT NOT NULL DEFAULT '',
    progress_pct        REAL NOT NULL DEFAULT 0,
    leased_at           TIMESTAMPTZ NOT NULL DEFAULT now(),
    heartbeat_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_at          TIMESTAMPTZ NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_stage_leases_expires_at
    ON stage_leases (expires_at);

-- 6) NVENC / GPU Slot Governor & Health & Series Locks
CREATE TABLE IF NOT EXISTS nvenc_slots (
    gpu_index           INT NOT NULL,
    slot_kind           TEXT NOT NULL DEFAULT 'nvenc', -- 'nvenc' | 'demucs' | 'image_gen'
    slot_no             INT NOT NULL,
    task_id             BIGINT REFERENCES stage_tasks(id) ON DELETE SET NULL,
    lease_id            UUID REFERENCES stage_leases(lease_id) ON DELETE SET NULL,
    fencing_token       BIGINT,
    worker_id           TEXT,
    expires_at          TIMESTAMPTZ,
    PRIMARY KEY (gpu_index, slot_kind, slot_no)
);

CREATE INDEX IF NOT EXISTS idx_nvenc_slots_avail
    ON nvenc_slots (slot_kind, gpu_index)
    WHERE lease_id IS NULL;

CREATE TABLE IF NOT EXISTS gpu_health (
    gpu_index           INT PRIMARY KEY,
    device_name         TEXT NOT NULL DEFAULT '',
    vram_mb             INT,
    oom_cooldown_until  TIMESTAMPTZ,
    last_error          TEXT,
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS short_film_series_locks (
    series_key          TEXT NOT NULL,
    language            TEXT NOT NULL,
    holder_lease_id     UUID NOT NULL REFERENCES stage_leases(lease_id) ON DELETE CASCADE,
    fencing_token       BIGINT NOT NULL,
    worker_id           TEXT NOT NULL,
    expires_at          TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (series_key, language)
);

-- 7) Stage Transition Events & AI Agent Actions (Audit)
CREATE TABLE IF NOT EXISTS stage_events (
    event_id            BIGSERIAL PRIMARY KEY,
    job_id              TEXT NOT NULL REFERENCES jobs(job_id) ON DELETE CASCADE,
    task_id             BIGINT REFERENCES stage_tasks(id) ON DELETE SET NULL,
    stage               TEXT NOT NULL,
    language            TEXT NOT NULL DEFAULT '',
    item_key            TEXT NOT NULL DEFAULT '',
    from_state          TEXT,
    to_state            TEXT NOT NULL,
    actor               TEXT NOT NULL, -- 'worker:<id>' | 'reaper' | 'admin' | 'agent'
    fencing_token       BIGINT,
    error_code          TEXT,
    error_message       TEXT,
    metadata            JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_stage_events_job_time
    ON stage_events (job_id, created_at DESC);

CREATE TABLE IF NOT EXISTS agent_actions (
    action_id           BIGSERIAL PRIMARY KEY,
    idempotency_key     TEXT NOT NULL UNIQUE,
    actor_role          TEXT NOT NULL,
    action_type         TEXT NOT NULL, -- 'reprioritize' | 'drain' | 'nvenc_budget' | 'requeue' | 'pause' | 'resume' | 'rollback'
    target_job_id       TEXT,
    target_task_id      BIGINT,
    reason              TEXT NOT NULL,
    payload             JSONB NOT NULL DEFAULT '{}'::jsonb,
    status              TEXT NOT NULL DEFAULT 'executed', -- 'executed' | 'pending_approval' | 'rejected'
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- 8) Read-Only Views for AI Agent & Monitoring Dashboard
CREATE OR REPLACE VIEW v_job_progress AS
SELECT
    j.job_id,
    j.title,
    j.status,
    j.is_paused,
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
    COALESCE(t_stats.failed_tasks, 0) AS failed_tasks,
    CASE
        WHEN COALESCE(c_stats.total_chunks, j.num_chunks, 0) = 0 THEN 0.0
        ELSE ROUND(
            (
                (COALESCE(c_stats.total_chunks, j.num_chunks) - GREATEST(j.remaining_chunks, 0))::numeric
                / GREATEST(COALESCE(c_stats.total_chunks, j.num_chunks), 1)::numeric
            ) * 100.0,
            2
        )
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
        COUNT(*) FILTER (WHERE status IN ('failed', 'dead_letter')) AS failed_tasks
    FROM stage_tasks st
    WHERE st.job_id = j.job_id
) t_stats ON true;

CREATE OR REPLACE VIEW v_stalled_tasks AS
SELECT
    st.id AS task_id,
    st.job_id,
    st.stage,
    st.language,
    st.item_key,
    st.status,
    st.task_revision,
    st.retry_count,
    st.priority_score,
    st.remaining_chunks,
    st.last_error_code,
    st.last_error_msg,
    sl.lease_id,
    sl.fencing_token,
    sl.worker_id,
    sl.heartbeat_at,
    sl.expires_at,
    CASE
        WHEN st.status = 'leased' AND sl.expires_at < now() THEN 'lease_expired'
        WHEN st.status = 'dead_letter' THEN 'dead_letter'
        WHEN st.status = 'failed' THEN 'failed'
        WHEN st.status = 'pending' AND st.retry_count > 0 THEN 'retrying'
        WHEN st.status = 'pending' AND st.created_at < now() - interval '10 minutes' THEN 'queued_long'
        ELSE 'other'
    END AS stall_reason,
    st.updated_at
FROM stage_tasks st
LEFT JOIN stage_leases sl ON sl.task_id = st.id
WHERE (st.status = 'leased' AND sl.expires_at < now())
   OR st.status IN ('failed', 'dead_letter')
   OR (st.status = 'pending' AND (st.retry_count > 0 OR st.created_at < now() - interval '10 minutes'));
