"""Transition validation for the sever state machine.

Defines the valid transition matrices for StageState and JobStatus, and provides
validation helpers that raise InvalidTransitionError on illegal transitions.
"""

from typing import Dict, Set

from sever.core.enums import JobStatus, StageState


class InvalidTransitionError(Exception):
    """Raised when a state transition is not permitted by the transition matrix.

    Attributes:
        current: The state the entity is currently in.
        next_state: The state that was requested.
    """

    def __init__(self, current: str, next_state: str) -> None:
        self.current = current
        self.next_state = next_state
        super().__init__(
            f"Invalid transition: {current!r} → {next_state!r} is not allowed."
        )


# ---------------------------------------------------------------------------
# Stage state transition matrix
# ---------------------------------------------------------------------------

VALID_STAGE_TRANSITIONS: Dict[StageState, Set[StageState]] = {
    StageState.PENDING: {StageState.RUNNING, StageState.FAILED, StageState.SKIPPED, StageState.RETRY_SCHEDULED},
    StageState.RUNNING: {StageState.DONE, StageState.FAILED, StageState.RETRY_SCHEDULED},
    StageState.FAILED: {StageState.RETRY_SCHEDULED, StageState.SKIPPED},
    StageState.RETRY_SCHEDULED: {StageState.RUNNING, StageState.FAILED, StageState.SKIPPED},
    # Terminal states — no valid outgoing transitions.
    StageState.DONE: set(),
    StageState.SKIPPED: set(),
}

# ---------------------------------------------------------------------------
# Job status transition matrix
# ---------------------------------------------------------------------------

VALID_JOB_TRANSITIONS: Dict[JobStatus, Set[JobStatus]] = {
    JobStatus.RUNNING: {
        JobStatus.WAITING_RETRY,
        JobStatus.COMPLETED,
        JobStatus.FAILED,
        JobStatus.CANCELLED,
        JobStatus.INTERRUPTED,
        JobStatus.READY_FOR_UPLOAD,
    },
    JobStatus.WAITING_RETRY: {JobStatus.RUNNING, JobStatus.FAILED, JobStatus.CANCELLED, JobStatus.READY_FOR_UPLOAD},
    JobStatus.INTERRUPTED: {
        JobStatus.RUNNING,
        JobStatus.WAITING_RETRY,
        JobStatus.FAILED,
        JobStatus.CANCELLED,
        JobStatus.READY_FOR_UPLOAD,
    },
    # Upload lifecycle (post-pipeline).
    JobStatus.READY_FOR_UPLOAD: {JobStatus.UPLOADING, JobStatus.CANCELLED},
    JobStatus.PENDING: {JobStatus.RUNNING, JobStatus.CANCELLED, JobStatus.READY_FOR_UPLOAD, JobStatus.UPLOADING, JobStatus.FAILED},
    JobStatus.UPLOADING: {JobStatus.UPLOADED, JobStatus.UPLOAD_FAILED},
    # Terminal states — no valid outgoing transitions (except upload retry).
    JobStatus.COMPLETED: set(),
    JobStatus.FAILED: set(),
    JobStatus.CANCELLED: set(),
    JobStatus.UPLOADED: set(),
    # A failed upload may be retried after fixing the session/page. When that
    # retry succeeds the job must be able to record UPLOADED directly; the old
    # matrix only allowed UPLOAD_FAILED -> UPLOADING and silently discarded the
    # success (4bfab95e, 2026-10-25).
    JobStatus.UPLOAD_FAILED: {JobStatus.UPLOADING, JobStatus.UPLOADED},
}

ALLOWED_TRANSITIONS = VALID_JOB_TRANSITIONS


# ---------------------------------------------------------------------------
# Validation helpers
# ---------------------------------------------------------------------------


def validate_stage_transition(current: StageState, next_state: StageState) -> None:
    """Assert that transitioning from *current* to *next_state* is permitted.

    Args:
        current: The stage's current StageState.
        next_state: The requested next StageState.

    Raises:
        InvalidTransitionError: If the transition is not in VALID_STAGE_TRANSITIONS.
    """
    allowed: Set[StageState] = VALID_STAGE_TRANSITIONS.get(current, set())
    if next_state not in allowed:
        raise InvalidTransitionError(current.value, next_state.value)


def validate_job_transition(current: JobStatus, next_state: JobStatus) -> None:
    """Assert that transitioning from *current* to *next_state* is permitted.

    Args:
        current: The job's current JobStatus.
        next_state: The requested next JobStatus.

    Raises:
        InvalidTransitionError: If the transition is not in VALID_JOB_TRANSITIONS.
    """
    allowed: Set[JobStatus] = VALID_JOB_TRANSITIONS.get(current, set())
    if next_state not in allowed:
        raise InvalidTransitionError(current.value, next_state.value)
