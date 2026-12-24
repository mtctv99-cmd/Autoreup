-- 0014: Series ordering, discovery cursors, browser profiles & leases, durable delivery ledger and outbox

CREATE TABLE IF NOT EXISTS series (
    series_key          TEXT PRIMARY KEY,
    title               TEXT NOT NULL DEFAULT '',
    content_type        TEXT NOT NULL DEFAULT 'video', -- 'video' | 'short_film' | 'playlist'
    subtitle_policy     TEXT NOT NULL DEFAULT 'keep',
    full_series_artifact_key TEXT,
    config              JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS series_episodes (
    series_key          TEXT NOT NULL REFERENCES series(series_key) ON DELETE CASCADE,
    episode_number      INT NOT NULL,
    job_id              TEXT REFERENCES jobs(job_id) ON DELETE SET NULL,
    external_id         TEXT NOT NULL DEFAULT '',
    title               TEXT NOT NULL DEFAULT '',
    status              TEXT NOT NULL DEFAULT 'pending',
    PRIMARY KEY (series_key, episode_number)
);

CREATE TABLE IF NOT EXISTS discovery_cursors (
    source_id           TEXT PRIMARY KEY,
    source_type         TEXT NOT NULL, -- 'playlist' | 'short_film' | 'hunter'
    canonical_url       TEXT NOT NULL,
    anchor_url          TEXT NOT NULL DEFAULT '',
    cursor_token        TEXT NOT NULL DEFAULT '',
    enabled             BOOLEAN NOT NULL DEFAULT true,
    drip_interval_secs  INT NOT NULL DEFAULT 300,
    last_scanned_at     TIMESTAMPTZ,
    next_scan_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    config              JSONB NOT NULL DEFAULT '{}'::jsonb,
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS discovery_items (
    source_id           TEXT NOT NULL REFERENCES discovery_cursors(source_id) ON DELETE CASCADE,
    external_episode_id TEXT NOT NULL,
    episode_number      INT,
    title               TEXT NOT NULL DEFAULT '',
    episode_url         TEXT NOT NULL,
    subtitle_policy     TEXT NOT NULL DEFAULT 'keep',
    status              TEXT NOT NULL DEFAULT 'discovered', -- 'discovered' | 'queued' | 'skipped' | 'rejected'
    job_id              TEXT REFERENCES jobs(job_id) ON DELETE SET NULL,
    payload             JSONB NOT NULL DEFAULT '{}'::jsonb,
    discovered_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (source_id, external_episode_id, subtitle_policy)
);

CREATE TABLE IF NOT EXISTS browser_profiles (
    profile_id          TEXT PRIMARY KEY,
    name                TEXT NOT NULL,
    platform            TEXT NOT NULL, -- 'youtube' | 'facebook' | 'tiktok' | 'bilibili'
    profile_type        TEXT NOT NULL DEFAULT 'upload',
    business_asset_id   TEXT NOT NULL DEFAULT '',
    session_status      TEXT NOT NULL DEFAULT 'unknown',
    cookies_valid       BOOLEAN NOT NULL DEFAULT false,
    config              JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS profile_leases (
    profile_id          TEXT PRIMARY KEY REFERENCES browser_profiles(profile_id) ON DELETE CASCADE,
    owner_worker_id     TEXT NOT NULL,
    lease_id            UUID NOT NULL,
    fencing_token       BIGINT NOT NULL DEFAULT 1,
    expires_at          TIMESTAMPTZ NOT NULL
);

CREATE TABLE IF NOT EXISTS delivery_items (
    delivery_id         BIGSERIAL PRIMARY KEY,
    job_id              TEXT NOT NULL REFERENCES jobs(job_id) ON DELETE CASCADE,
    variant_id          BIGINT REFERENCES production_variants(variant_id) ON DELETE SET NULL,
    destination         TEXT NOT NULL, -- channel_id
    profile_id          TEXT NOT NULL DEFAULT '',
    platform            TEXT NOT NULL,
    series_key          TEXT,
    episode_number      INT,
    final_revision      BIGINT NOT NULL DEFAULT 0,
    final_artifact_key  TEXT NOT NULL,
    publication_intent  TEXT NOT NULL DEFAULT 'default',
    intent_key          TEXT NOT NULL UNIQUE, -- unique (destination, final_revision, publication_intent)
    state               TEXT NOT NULL DEFAULT 'planned', -- planned | blocked | ready | submitting | confirmed | unknown | retry_wait | failed | cancelled
    external_id         TEXT,
    platform_evidence   JSONB NOT NULL DEFAULT '{}'::jsonb,
    scheduled_at        TIMESTAMPTZ,
    retry_count         INT NOT NULL DEFAULT 0,
    next_retry_at       TIMESTAMPTZ,
    last_error          TEXT,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_delivery_items_state
    ON delivery_items (state, next_retry_at, scheduled_at);

CREATE INDEX IF NOT EXISTS idx_delivery_items_series
    ON delivery_items (destination, series_key, episode_number)
    WHERE series_key IS NOT NULL;

CREATE TABLE IF NOT EXISTS delivery_attempts (
    attempt_id          BIGSERIAL PRIMARY KEY,
    delivery_id         BIGINT NOT NULL REFERENCES delivery_items(delivery_id) ON DELETE CASCADE,
    worker_id           TEXT NOT NULL,
    lease_id            UUID,
    outcome             TEXT NOT NULL, -- 'confirmed' | 'unknown' | 'retry_wait' | 'failed'
    external_id         TEXT,
    error_message       TEXT,
    response_evidence   JSONB NOT NULL DEFAULT '{}'::jsonb,
    started_at          TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    finished_at         TIMESTAMPTZ
);

CREATE TABLE IF NOT EXISTS outbox (
    outbox_id           BIGSERIAL PRIMARY KEY,
    topic               TEXT NOT NULL,
    aggregate_id        TEXT NOT NULL,
    dedup_key           TEXT NOT NULL UNIQUE,
    payload             JSONB NOT NULL DEFAULT '{}'::jsonb,
    published_at        TIMESTAMPTZ,
    attempts            INT NOT NULL DEFAULT 0,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_outbox_pending
    ON outbox (outbox_id) WHERE published_at IS NULL;

CREATE OR REPLACE VIEW v_pgrust_schema_version AS SELECT 14::integer AS version;
