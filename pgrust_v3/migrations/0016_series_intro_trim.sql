-- 0016: intro trim job setting and full-series artifact references

ALTER TABLE jobs ADD COLUMN IF NOT EXISTS intro_trim_seconds DOUBLE PRECISION NOT NULL DEFAULT 0;

-- Keep full-series artifacts protected from artifact GC.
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
SELECT storage_key FROM source_revisions WHERE storage_key IS NOT NULL
UNION
SELECT full_series_rel_path AS storage_key FROM job_language_states
WHERE full_series_rel_path IS NOT NULL
UNION
SELECT full_series_artifact_key AS storage_key FROM series
WHERE full_series_artifact_key IS NOT NULL;

CREATE OR REPLACE VIEW v_pgrust_schema_version AS SELECT 16::integer AS version;
