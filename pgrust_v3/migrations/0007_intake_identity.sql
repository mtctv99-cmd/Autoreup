ALTER TABLE jobs ADD COLUMN intake_request JSONB
    CHECK (intake_request IS NULL OR (graph_v1 AND jsonb_typeof(intake_request) = 'object'));
