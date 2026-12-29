CREATE TABLE series_archive_repairs (
    series_key text NOT NULL REFERENCES series(series_key) ON DELETE CASCADE,
    language text NOT NULL,
    due_at timestamptz NOT NULL DEFAULT now(),
    lease_id uuid,
    lease_until timestamptz,
    failures integer NOT NULL DEFAULT 0,
    last_result text,
    published_path text,
    published_digest bytea,
    PRIMARY KEY (series_key, language),
    CHECK ((lease_id IS NULL) = (lease_until IS NULL))
);
CREATE INDEX series_archive_repairs_due ON series_archive_repairs
    (due_at, series_key, language);

-- Keyset pagination on the existing job_language_states primary key.
CREATE TABLE series_archive_cursor (
    singleton boolean PRIMARY KEY CHECK (singleton),
    job_id text NOT NULL DEFAULT '',
    language text NOT NULL DEFAULT '',
    next_scan timestamptz NOT NULL DEFAULT now()
);
INSERT INTO series_archive_cursor(singleton) VALUES (true);
CREATE OR REPLACE VIEW v_pgrust_schema_version AS SELECT 22::integer AS version;
