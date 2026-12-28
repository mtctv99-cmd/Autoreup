-- GPU visibility belongs to the worker, not the last report from its node.
ALTER TABLE worker_registry ADD COLUMN gpus JSONB NOT NULL DEFAULT '[]';
CREATE OR REPLACE VIEW v_pgrust_schema_version AS SELECT 20::integer AS version;
