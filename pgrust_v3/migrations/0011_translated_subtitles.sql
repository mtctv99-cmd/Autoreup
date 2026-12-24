ALTER TABLE jobs DROP CONSTRAINT jobs_check;
ALTER TABLE jobs ADD CONSTRAINT jobs_workflow_mode_check
    CHECK (workflow_mode IS NULL OR (graph_v1 AND workflow_mode IN ('subtitle_only', 'subtitle_translated')));
