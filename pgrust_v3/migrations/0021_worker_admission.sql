ALTER TABLE worker_registry ADD COLUMN admission JSONB, ADD COLUMN admission_at TIMESTAMPTZ,
    ADD COLUMN report_boot UUID, ADD COLUMN report_worker UUID, ADD COLUMN reporter_id UUID;
UPDATE worker_registry SET report_boot=boot_id, report_worker=worker_boot_id;
CREATE TABLE worker_report_sequences (
    worker_id TEXT NOT NULL REFERENCES worker_registry(worker_id) ON DELETE CASCADE,
    reporter_id UUID NOT NULL, report_seq BIGINT NOT NULL CHECK (report_seq > 0),
    PRIMARY KEY(worker_id, reporter_id)
);
CREATE VIEW worker_registry_status AS
SELECT w.*, CASE WHEN w.admission_at > now() - interval '90 seconds'
    AND w.admission IS NOT NULL
    THEN w.admission || jsonb_build_object('observed_at_ms', (extract(epoch FROM w.admission_at)*1000)::bigint)
    ELSE '{"state":"unknown"}'::jsonb END AS current_admission
FROM worker_registry w;
CREATE OR REPLACE VIEW v_pgrust_schema_version AS SELECT 21::integer AS version;
