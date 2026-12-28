CREATE TABLE IF NOT EXISTS scheduler_scale (
    node_id TEXT NOT NULL,
    stage TEXT NOT NULL,
    desired INTEGER NOT NULL CHECK (desired BETWEEN -1 AND 64),
    revision BIGINT NOT NULL DEFAULT 1,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (node_id, stage)
);
CREATE OR REPLACE VIEW v_pgrust_schema_version AS SELECT 19::integer AS version;
