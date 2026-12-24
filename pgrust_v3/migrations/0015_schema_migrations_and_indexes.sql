-- 0015: Schema migration tracking table, stage task aging/retry indexes, and artifact GC view

CREATE TABLE IF NOT EXISTS schema_migrations (
    version             INT PRIMARY KEY,
    name                TEXT NOT NULL,
    checksum            TEXT NOT NULL,
    applied_at          TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Index supporting starvation-free aging + priority claim without full table scan
CREATE INDEX IF NOT EXISTS idx_stage_tasks_ready_aging
    ON stage_tasks (stage, run_after, created_at)
    WHERE status = 'pending';

-- Index supporting fast task attempt history lookup
CREATE INDEX IF NOT EXISTS idx_task_attempts_lease
    ON task_attempts (lease_id);

-- Active referenced storage keys for mark-and-sweep artifact GC (never delete active or referenced files)
CREATE OR REPLACE VIEW v_referenced_artifact_keys AS
SELECT storage_key FROM v_current_artifacts
UNION
SELECT storage_key FROM artifacts a
JOIN stage_leases l ON l.task_id = a.task_id
WHERE a.deleted_at IS NULL
UNION
SELECT final_artifact_key AS storage_key FROM delivery_items
WHERE state NOT IN ('cancelled', 'failed')
UNION
SELECT storage_key FROM source_revisions WHERE storage_key IS NOT NULL;

CREATE OR REPLACE VIEW v_pgrust_schema_version AS SELECT 15::integer AS version;
