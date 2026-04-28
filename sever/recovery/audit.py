"""Audit trail writer for the sever RecoveryWorker.

Writes AuditTrailRecord entries to the Redis List ``job:{job_id}:audit``
via RPUSH so that every retry/rollback decision is permanently recorded.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone

import redis.asyncio as aioredis

from sever.core.blackboard import BlackboardClient
from sever.core.events import AuditTrailRecord
from sever.recovery.models import RecoveryAction

logger = logging.getLogger(__name__)

_ACTOR = "workflow_recovery_worker"


async def write_audit_trail(redis: aioredis.Redis, decision: RecoveryAction) -> None:
    """Append an :class:`AuditTrailRecord` to the job's audit list in Redis.

    Uses ``RPUSH`` so records are ordered chronologically (oldest first).
    All required fields are populated from *decision*; ``actor`` is always
    ``"workflow_recovery_worker"``.

    Args:
        redis: An already-connected ``redis.asyncio.Redis`` instance.
        decision: The :class:`RecoveryAction` to record.
    """
    candidate = decision.candidate
    ts = datetime.now(tz=timezone.utc).isoformat()

    record = AuditTrailRecord(
        job_id=candidate.job_id,
        stage=candidate.stage,
        attempt=candidate.retry_count,
        decision=decision.action_type,
        reason=decision.reason,
        actor=_ACTOR,
        ts=ts,
        chunk_index=candidate.chunk_index,
        segment_index=candidate.segment_index,
    )

    await BlackboardClient(redis).append_audit_record(record)

    logger.info(
        "audit trail written: job_id=%s stage=%s decision=%s attempt=%d actor=%s",
        candidate.job_id,
        candidate.stage,
        decision.action_type,
        candidate.retry_count,
        _ACTOR,
    )
