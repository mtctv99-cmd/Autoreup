CREATE TABLE worker_registry (
    worker_id TEXT PRIMARY KEY,
    node_id TEXT NOT NULL,
    stages TEXT[] NOT NULL,
    first_seen_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    last_seen_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp()
);

CREATE INDEX worker_registry_last_seen ON worker_registry(last_seen_at DESC, worker_id);
CREATE INDEX stage_leases_worker_expiry ON stage_leases(worker_id, expires_at);
