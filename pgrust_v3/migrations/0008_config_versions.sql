CREATE TABLE config_versions (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    settings JSONB NOT NULL CHECK (jsonb_typeof(settings) = 'object'),
    activated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE active_config (
    singleton BOOLEAN PRIMARY KEY CHECK (singleton),
    version_id BIGINT NOT NULL REFERENCES config_versions(id) ON DELETE RESTRICT
);

WITH initial AS (
    INSERT INTO config_versions(settings) VALUES ('{"stt_profile":"funasr_local","render_threads":1}')
    RETURNING id
)
INSERT INTO active_config(singleton, version_id) SELECT TRUE, id FROM initial;

ALTER TABLE jobs ADD COLUMN config_version_id BIGINT REFERENCES config_versions(id) ON DELETE RESTRICT;
UPDATE jobs SET config_version_id = (SELECT version_id FROM active_config) WHERE graph_v1;
ALTER TABLE jobs ADD CHECK (NOT graph_v1 OR config_version_id IS NOT NULL);
