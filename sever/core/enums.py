"""State machine enums for the sever pipeline.

All enums inherit from (str, Enum) so values can be stored/compared as plain strings
in Redis without extra serialization.
"""

from enum import Enum


class JobStatus(str, Enum):
    """Top-level status of a job in the pipeline.

    Lifecycle:
        pending → running → completed (happy path)
        running → waiting_retry → running (retry loop)
        running → interrupted → running (restart recovery)
        Any non-terminal → failed | cancelled (terminal)
    """

    PENDING = "pending"
    """Job has been created but no worker has started processing it yet."""

    RUNNING = "running"
    """At least one stage worker is actively processing this job."""

    WAITING_RETRY = "waiting_retry"
    """A stage failed and the job is waiting for RecoveryWorker to schedule a retry."""

    COMPLETED = "completed"
    """All stages finished successfully. Terminal state — no further transitions allowed."""

    FAILED = "failed"
    """Retry budget exhausted or unrecoverable error. Terminal state."""

    CANCELLED = "cancelled"
    """Job was cancelled by user or API. Terminal state."""

    INTERRUPTED = "interrupted"
    """Server restarted while the job was running; startup_resume() will requeue it."""

    # --- Upload lifecycle statuses (post-pipeline) ---
    READY_FOR_UPLOAD = "ready_for_upload"
    """Pipeline completed; job is waiting in the upload queue."""

    UPLOADING = "uploading"
    """A platform uploader is actively uploading this job's video."""

    UPLOADED = "uploaded"
    """Upload completed successfully. Terminal state."""

    UPLOAD_FAILED = "upload_failed"
    """Upload encountered an error. Terminal state."""


# Single source of truth for terminal job statuses used across the codebase.
# A terminal status stops all pipeline activity for the job: no more stages
# will be enqueued, no recovery retries will be scheduled, and startup_resume
# will ignore the job. The status value must never be a StageState enum value;
# leaking a stage state (e.g. "done") into the job status field strands the job.
TERMINAL_JOB_STATUSES = {
    JobStatus.COMPLETED,
    JobStatus.FAILED,
    JobStatus.CANCELLED,
    JobStatus.READY_FOR_UPLOAD,
    JobStatus.UPLOADING,
    JobStatus.UPLOADED,
    JobStatus.UPLOAD_FAILED,
}


class StageState(str, Enum):
    """State of a single pipeline stage for a given job/chunk/segment.

    Lifecycle:
        pending → running → done (happy path)
        running → failed → retry_scheduled → running (retry loop)
        pending | failed → skipped (explicit skip)
    """

    PENDING = "pending"
    """Stage has not been started yet."""

    RUNNING = "running"
    """A worker has claimed this stage and is actively processing it."""

    DONE = "done"
    """Stage completed successfully. Terminal state for normal flow."""

    FAILED = "failed"
    """Stage encountered a controlled error; eligible for retry or skip."""

    RETRY_SCHEDULED = "retry_scheduled"
    """RecoveryWorker has decided to retry this stage; item is queued."""

    SKIPPED = "skipped"
    """Stage was intentionally skipped (e.g. optional stage, manual override). Terminal state."""


class WorkerRuntimeStatus(str, Enum):
    """Runtime status of a worker process as reported via heartbeat.

    Used by PipelineObserverWorker to detect unhealthy workers.
    """

    IDLE = "idle"
    """Worker is running and waiting for items from its queue."""

    BUSY = "busy"
    """Worker is actively processing an item."""

    STOPPING = "stopping"
    """Worker received a shutdown signal and is finishing its current item."""

    DEAD = "dead"
    """Worker heartbeat has expired; considered offline by the observer."""
