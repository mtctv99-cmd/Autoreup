-- Stop claims and drain the old fleet before migrating. Empty node_id is the
-- compatibility pool for workers without boot identity; never share it with
-- boot-aware workers. Slot expiry alone does not prove that a process exited.
ALTER TABLE worker_nodes ADD COLUMN boot_id UUID;
ALTER TABLE worker_registry ADD COLUMN boot_id UUID, ADD COLUMN worker_boot_id UUID;
ALTER TABLE stage_leases ADD COLUMN boot_id UUID, ADD COLUMN worker_boot_id UUID;
CREATE TABLE retired_boot_ids (
    node_id TEXT NOT NULL,
    worker_id TEXT NOT NULL,
    boot_id UUID NOT NULL,
    retired_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (node_id,worker_id,boot_id)
);
ALTER TABLE nvenc_slots DROP CONSTRAINT nvenc_slots_pkey,
    ADD COLUMN node_id TEXT NOT NULL DEFAULT '',
    ADD COLUMN device_id TEXT NOT NULL DEFAULT '',
    ADD COLUMN quarantined BOOLEAN NOT NULL DEFAULT false,
    ADD COLUMN quarantine_lease_id UUID,
    ADD PRIMARY KEY (node_id,gpu_index,slot_kind,slot_no);
ALTER TABLE gpu_health DROP CONSTRAINT gpu_health_pkey,
    ADD COLUMN node_id TEXT NOT NULL DEFAULT '',
    ADD PRIMARY KEY (node_id,gpu_index);
CREATE INDEX stage_leases_host_worker ON stage_leases(node_id,worker_id);
CREATE OR REPLACE VIEW v_pgrust_schema_version AS SELECT 18::integer AS version;
