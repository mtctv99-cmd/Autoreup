-- A manual submission has at most 200 videos. Reserve 256 positions per intake
-- to keep children in input order even if another submission races the batch.
CREATE SEQUENCE IF NOT EXISTS job_intake_seq;
ALTER TABLE jobs ADD COLUMN IF NOT EXISTS enqueue_seq BIGINT;
ALTER TABLE jobs ADD COLUMN IF NOT EXISTS admission_parked BOOLEAN NOT NULL DEFAULT false;

-- Historical jobs occupy non-positive positions. New submissions start at 256.
WITH ranked AS (
    SELECT j.job_id,
           row_number() OVER (ORDER BY j.created_at, t.first_task NULLS LAST, j.job_id)
           - count(*) OVER () AS position_no
    FROM jobs j
    LEFT JOIN (SELECT job_id, min(id) AS first_task FROM stage_tasks GROUP BY job_id) t
      ON j.job_id = t.job_id
    WHERE j.enqueue_seq IS NULL
)
UPDATE jobs SET enqueue_seq = ranked.position_no FROM ranked WHERE jobs.job_id = ranked.job_id;
ALTER TABLE jobs ALTER COLUMN enqueue_seq SET DEFAULT (nextval('job_intake_seq') * 256);
ALTER TABLE jobs ALTER COLUMN enqueue_seq SET NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS idx_jobs_enqueue_seq ON jobs (enqueue_seq);
UPDATE jobs SET admission_parked = true WHERE is_paused OR draining;
CREATE INDEX IF NOT EXISTS idx_tasks_leased_job ON stage_tasks (job_id, stage, language) WHERE status = 'leased';
CREATE OR REPLACE VIEW v_pgrust_schema_version AS SELECT 17::integer AS version;
