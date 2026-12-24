CREATE TABLE artifacts (
    task_id BIGINT PRIMARY KEY REFERENCES stage_tasks(id) ON DELETE RESTRICT,
    lease_id UUID NOT NULL,
    storage_key TEXT NOT NULL UNIQUE,
    size_bytes BIGINT NOT NULL CHECK (size_bytes > 0),
    sha256 BYTEA NOT NULL CHECK (octet_length(sha256) = 32),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE VIEW v_current_artifacts AS
SELECT a.*, t.job_id, t.stage, t.language, t.chunk_index, t.task_revision
FROM artifacts a
JOIN stage_tasks t ON t.id = a.task_id
LEFT JOIN stage_revisions r USING (job_id, stage, language)
WHERE t.status = 'done' AND t.task_revision = COALESCE(r.revision, 0);
