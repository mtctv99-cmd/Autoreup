ALTER TABLE jobs ADD COLUMN graph_v1 BOOLEAN NOT NULL DEFAULT false;
ALTER TABLE stage_tasks ADD COLUMN job_revision BIGINT;

-- Legacy permits re-enqueueing finished tasks. V1 never reuses one work unit at the same stage revision.
CREATE UNIQUE INDEX uq_stage_tasks_graph_rev
    ON stage_tasks (job_id, stage, item_key, task_revision) WHERE job_revision IS NOT NULL;

CREATE TABLE completion_receipts (
    task_id BIGINT PRIMARY KEY REFERENCES stage_tasks(id) ON DELETE CASCADE,
    lease_id UUID NOT NULL,
    fencing_token BIGINT NOT NULL,
    task_revision BIGINT NOT NULL,
    job_revision BIGINT,
    request JSONB NOT NULL,
    response JSONB NOT NULL
);
