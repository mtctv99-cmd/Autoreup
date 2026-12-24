ALTER TABLE jobs ADD COLUMN workflow_mode TEXT
    CHECK (workflow_mode IS NULL OR (graph_v1 AND workflow_mode = 'subtitle_only'));
