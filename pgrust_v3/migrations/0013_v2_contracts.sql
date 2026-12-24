-- 0013: Durable V2 contracts (sources, variants, dependencies, attempts, nodes/resources, artifact lineage, provider/channel configs)

CREATE TABLE IF NOT EXISTS sources (
    source_id           TEXT PRIMARY KEY,
    provider            TEXT NOT NULL, -- 'local' | 'bilibili' | 'iqiyi' | 'youtube' | 'other'
    canonical_url       TEXT NOT NULL,
    external_id         TEXT NOT NULL DEFAULT '',
    access_scope        TEXT NOT NULL DEFAULT 'authorized_local',
    title               TEXT NOT NULL DEFAULT '',
    metadata            JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (provider, canonical_url, access_scope)
);

CREATE TABLE IF NOT EXISTS source_revisions (
    revision_id         BIGSERIAL PRIMARY KEY,
    source_id           TEXT NOT NULL REFERENCES sources(source_id) ON DELETE CASCADE,
    content_sha256      BYTEA CHECK (content_sha256 IS NULL OR octet_length(content_sha256) = 32),
    duration_ms         BIGINT,
    media_probe         JSONB NOT NULL DEFAULT '{}'::jsonb,
    storage_key         TEXT,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_source_revisions_source
    ON source_revisions (source_id, revision_id DESC);

ALTER TABLE jobs DROP CONSTRAINT IF EXISTS jobs_workflow_mode_check;
ALTER TABLE jobs ADD CONSTRAINT jobs_workflow_mode_check
    CHECK (workflow_mode IS NULL OR (graph_v1 AND workflow_mode IN ('subtitle_only', 'subtitle_translated', 'tts_dubbed', 'original_vocals')));

ALTER TABLE jobs ADD COLUMN IF NOT EXISTS source_revision_id BIGINT REFERENCES source_revisions(revision_id) ON DELETE RESTRICT;
ALTER TABLE jobs ADD COLUMN IF NOT EXISTS subtitle_policy TEXT NOT NULL DEFAULT 'keep';
ALTER TABLE jobs ADD COLUMN IF NOT EXISTS audio_mode TEXT NOT NULL DEFAULT 'tts_dubbed';
ALTER TABLE jobs ADD COLUMN IF NOT EXISTS failure_policy TEXT NOT NULL DEFAULT 'isolate_variant_failures';
ALTER TABLE jobs ADD COLUMN IF NOT EXISTS idempotency_key TEXT;
ALTER TABLE jobs ADD COLUMN IF NOT EXISTS cancellation_reason TEXT;

CREATE UNIQUE INDEX IF NOT EXISTS uq_jobs_idempotency_key
    ON jobs (idempotency_key) WHERE idempotency_key IS NOT NULL;

CREATE TABLE IF NOT EXISTS production_variants (
    variant_id          BIGSERIAL PRIMARY KEY,
    job_id              TEXT NOT NULL REFERENCES jobs(job_id) ON DELETE CASCADE,
    language            TEXT NOT NULL,
    workflow_mode       TEXT NOT NULL,
    subtitle_policy     TEXT NOT NULL DEFAULT 'keep',
    voice_id            TEXT NOT NULL DEFAULT '',
    render_profile_id   TEXT NOT NULL DEFAULT '0',
    config_fingerprint  TEXT NOT NULL DEFAULT '',
    state               TEXT NOT NULL DEFAULT 'pending',
    final_artifact_id   BIGINT,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (job_id, language, subtitle_policy)
);

-- Task barrier dependencies & budget tracking
ALTER TABLE stage_tasks ADD COLUMN IF NOT EXISTS barrier_generation BIGINT NOT NULL DEFAULT 0;
ALTER TABLE stage_tasks ADD COLUMN IF NOT EXISTS expected_dependency_count INT NOT NULL DEFAULT 0;
ALTER TABLE stage_tasks ADD COLUMN IF NOT EXISTS cost_microcents BIGINT NOT NULL DEFAULT 0;
ALTER TABLE stage_tasks ADD COLUMN IF NOT EXISTS max_elapsed_ms BIGINT NOT NULL DEFAULT 3600000;
ALTER TABLE stage_tasks ADD COLUMN IF NOT EXISTS first_queued_at TIMESTAMPTZ NOT NULL DEFAULT now();

CREATE TABLE IF NOT EXISTS task_dependencies (
    task_id             BIGINT NOT NULL REFERENCES stage_tasks(id) ON DELETE CASCADE,
    depends_on_task_id  BIGINT NOT NULL REFERENCES stage_tasks(id) ON DELETE CASCADE,
    barrier_generation  BIGINT NOT NULL DEFAULT 0,
    satisfied           BOOLEAN NOT NULL DEFAULT false,
    PRIMARY KEY (task_id, depends_on_task_id)
);

CREATE INDEX IF NOT EXISTS idx_task_dependencies_upstream
    ON task_dependencies (depends_on_task_id);

CREATE TABLE IF NOT EXISTS task_attempts (
    attempt_id          BIGSERIAL PRIMARY KEY,
    task_id             BIGINT NOT NULL REFERENCES stage_tasks(id) ON DELETE CASCADE,
    lease_id            UUID NOT NULL,
    fencing_token       BIGINT NOT NULL,
    worker_id           TEXT NOT NULL,
    node_id             TEXT NOT NULL DEFAULT '',
    status              TEXT NOT NULL DEFAULT 'leased', -- 'leased' | 'succeeded' | 'failed' | 'expired' | 'cancelled'
    error_class         TEXT,
    error_code          TEXT,
    error_message       TEXT,
    cost_microcents     BIGINT NOT NULL DEFAULT 0,
    started_at          TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    finished_at         TIMESTAMPTZ
);

CREATE INDEX IF NOT EXISTS idx_task_attempts_task
    ON task_attempts (task_id, attempt_id DESC);

-- Node-scoped worker capacity & resource allocations (replaces global gpu_index assumptions)
CREATE TABLE IF NOT EXISTS worker_nodes (
    node_id             TEXT PRIMARY KEY,
    hostname            TEXT NOT NULL DEFAULT '',
    capabilities        JSONB NOT NULL DEFAULT '{}'::jsonb,
    total_cpu_millis    INT NOT NULL DEFAULT 4000,
    total_ram_mb        INT NOT NULL DEFAULT 8192,
    free_disk_mb        BIGINT NOT NULL DEFAULT 0,
    min_disk_headroom_mb BIGINT NOT NULL DEFAULT 2048,
    last_seen_at        TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp()
);

CREATE TABLE IF NOT EXISTS resource_allocations (
    node_id             TEXT NOT NULL,
    device_id           TEXT NOT NULL,
    kind                TEXT NOT NULL, -- 'nvenc' | 'demucs' | 'image_gen' | 'cpu' | 'network'
    slot_no             INT NOT NULL,
    vram_mb             INT NOT NULL DEFAULT 0,
    task_id             BIGINT REFERENCES stage_tasks(id) ON DELETE SET NULL,
    lease_id            UUID REFERENCES stage_leases(lease_id) ON DELETE SET NULL,
    fencing_token       BIGINT,
    worker_id           TEXT,
    expires_at          TIMESTAMPTZ,
    cooldown_until      TIMESTAMPTZ,
    quarantine_until    TIMESTAMPTZ,
    process_exited      BOOLEAN NOT NULL DEFAULT true,
    last_error          TEXT,
    PRIMARY KEY (node_id, device_id, kind, slot_no)
);

-- Artifact metadata, lineage & GC safety
ALTER TABLE artifacts ADD COLUMN IF NOT EXISTS job_id TEXT REFERENCES jobs(job_id) ON DELETE RESTRICT;
ALTER TABLE artifacts ADD COLUMN IF NOT EXISTS artifact_kind TEXT NOT NULL DEFAULT 'stage_output';
ALTER TABLE artifacts ADD COLUMN IF NOT EXISTS media_metadata JSONB NOT NULL DEFAULT '{}'::jsonb;
ALTER TABLE artifacts ADD COLUMN IF NOT EXISTS producer_stage TEXT NOT NULL DEFAULT '';
ALTER TABLE artifacts ADD COLUMN IF NOT EXISTS input_fingerprints JSONB NOT NULL DEFAULT '[]'::jsonb;
ALTER TABLE artifacts ADD COLUMN IF NOT EXISTS implementation_version TEXT NOT NULL DEFAULT 'v1';
ALTER TABLE artifacts ADD COLUMN IF NOT EXISTS retention_policy TEXT NOT NULL DEFAULT 'standard';
ALTER TABLE artifacts ADD COLUMN IF NOT EXISTS validation_status TEXT NOT NULL DEFAULT 'validated';
ALTER TABLE artifacts ADD COLUMN IF NOT EXISTS deleted_at TIMESTAMPTZ;

CREATE TABLE IF NOT EXISTS artifact_inputs (
    artifact_task_id    BIGINT NOT NULL REFERENCES artifacts(task_id) ON DELETE CASCADE,
    input_task_id       BIGINT NOT NULL REFERENCES artifacts(task_id) ON DELETE RESTRICT,
    role                TEXT NOT NULL DEFAULT 'input',
    PRIMARY KEY (artifact_task_id, input_task_id, role)
);

-- Provider & channel configs (secrets stored by reference only, never returned in plaintext)
CREATE TABLE IF NOT EXISTS provider_configs (
    provider_id         TEXT PRIMARY KEY,
    name                TEXT NOT NULL,
    provider_type       TEXT NOT NULL, -- 'llm' | 'tts' | 'stt' | 'vision' | 'source'
    role_tier           TEXT NOT NULL DEFAULT 'balanced', -- 'economical' | 'balanced' | 'high_reasoning' | 'reviewer' | 'speech'
    base_url            TEXT NOT NULL DEFAULT '',
    model_id            TEXT NOT NULL DEFAULT '',
    secret_ref          TEXT NOT NULL DEFAULT '',
    timeout_ms          INT NOT NULL DEFAULT 30000,
    batch_size          INT NOT NULL DEFAULT 50,
    rate_limit_rpm      INT NOT NULL DEFAULT 60,
    priority            INT NOT NULL DEFAULT 100,
    enabled             BOOLEAN NOT NULL DEFAULT true,
    cooldown_until      TIMESTAMPTZ,
    config              JSONB NOT NULL DEFAULT '{}'::jsonb,
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS tts_voices (
    voice_id            TEXT PRIMARY KEY,
    provider_id         TEXT REFERENCES provider_configs(provider_id) ON DELETE SET NULL,
    engine              TEXT NOT NULL, -- 'remote_tts' | 'piper'
    name                TEXT NOT NULL,
    language            TEXT NOT NULL DEFAULT 'vi',
    gender              TEXT NOT NULL DEFAULT '',
    local_model_path    TEXT NOT NULL DEFAULT '',
    config              JSONB NOT NULL DEFAULT '{}'::jsonb,
    enabled             BOOLEAN NOT NULL DEFAULT true,
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS channel_policies (
    channel_id          TEXT PRIMARY KEY,
    profile_id          TEXT NOT NULL DEFAULT '',
    platform            TEXT NOT NULL, -- 'youtube' | 'facebook' | 'tiktok'
    name                TEXT NOT NULL,
    language            TEXT NOT NULL DEFAULT 'vi',
    subtitle_policy     TEXT NOT NULL DEFAULT 'keep',
    upload_immediately  BOOLEAN NOT NULL DEFAULT false,
    daily_cap           INT NOT NULL DEFAULT 10,
    enabled             BOOLEAN NOT NULL DEFAULT true,
    config              JSONB NOT NULL DEFAULT '{}'::jsonb,
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT now()
);
