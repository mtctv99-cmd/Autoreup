"""Recovery dataclasses for the sever RecoveryWorker.

RecoveryCandidate represents a segment item found during blackboard scanning
that may need recovery.  RecoveryAction is the decision produced by the retry
matrix and consumed by execute_recovery().
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Optional


class QueueState(str, Enum):
    QUEUED = "queued"
    DEQUEUED = "dequeued"
    NONE = "none"


class RuntimeState(str, Enum):
    PROCESSING = "processing"
    IDLE = "idle"
    FAILED = "failed"
    DONE = "done"


@dataclass
class RecoveryCandidate:
    """A segment item identified as a potential recovery target.

    Populated by ``RecoveryWorker.scan_blackboard()`` from the Redis segment hash.

    Attributes:
        job_id: Unique job identifier.
        item_id: Composite item identifier (e.g. ``"job:abc:chunk:0:segment:1"``).
        stage: Current pipeline stage the item is stuck at.
        queue_state: Queue membership as :class:`QueueState`.
        runtime_state: Execution state as :class:`RuntimeState`.
        retry_count: Number of recovery attempts already made for this stage.
        recovery_level: How many rollbacks have occurred for this item.
        last_success_stage: Last stage that completed successfully, or ``None``.
        chunk_index: Zero-based chunk index, or ``None`` for job-level items.
        segment_index: Zero-based segment index, or ``None`` for chunk/job-level items.
    """

    job_id: str
    item_id: str
    stage: str
    queue_state: QueueState
    runtime_state: RuntimeState
    retry_count: int
    recovery_level: int
    last_success_stage: Optional[str]
    chunk_index: Optional[int]
    segment_index: Optional[int]
    error_code: Optional[str] = None
    error_message: Optional[str] = None
    language: str = "vi"
    observed_revision: str | None = None


@dataclass
class RecoveryAction:
    """A recovery decision produced by the retry matrix.

    Consumed by ``RecoveryWorker.execute_recovery()`` to requeue the item.

    Attributes:
        candidate: The :class:`RecoveryCandidate` this action was decided for.
        action_type: Decision type — ``"retry_same_stage"`` | ``"rollback"`` | ``"terminal_failure"``.
        target_stage: The stage queue the item will be pushed to.
        reason: Human-readable explanation of why this action was chosen.
    """

    candidate: RecoveryCandidate
    action_type: str  # "retry_same_stage" | "rollback" | "terminal_failure"
    target_stage: str
    reason: str
