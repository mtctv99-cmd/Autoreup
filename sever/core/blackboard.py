"""BlackboardClient — async Redis Blackboard access layer for sever.

All workflow state reads and writes go through this client so that key
construction, enum validation, and transition enforcement are centralised
in one place.

Usage::

    import redis.asyncio as aioredis
    from sever.core.blackboard import BlackboardClient

    redis_client = aioredis.from_url("redis://localhost:6379")
    bb = BlackboardClient(redis_client)

    status = await bb.get_job_status("job-123")
    await bb.set_job_status("job-123", JobStatus.PENDING, JobStatus.RUNNING)
"""

from __future__ import annotations

import json
import logging
from typing import Any, Optional

import redis.asyncio as aioredis

from sever.core.contracts import (
    CHUNK_STAGE_FIELDS,
    JOB_STAGE_FIELDS,
    QUEUE_ITEM_SCHEMAS,
    SEGMENT_STAGE_FIELDS,
    validate_queue_item,
)
from sever.core.enums import JobStatus, StageState
from sever.core.events import AuditTrailRecord
from sever.core.keys import audit_key, chunk_key, inflight_key, job_key, queue_key, segment_key
from sever.core.transitions import validate_job_transition, validate_stage_transition

logger = logging.getLogger(__name__)


def _stage_field(stage: str) -> str:
    return stage if stage.endswith("_state") else f"{stage}_state"


class BlackboardClient:
    """Async client for reading and writing workflow state on the Redis Blackboard.

    All write helpers enforce the state transition matrix before persisting
    changes.  Inflight claim records are serialised as JSON strings so that
    the full payload is stored in a single Redis key (with TTL).

    Args:
        redis: An already-connected ``redis.asyncio.Redis`` instance.
    """

    def __init__(self, redis: aioredis.Redis) -> None:
        self._redis = redis

    # ------------------------------------------------------------------
    # Read helpers
    # ------------------------------------------------------------------

    async def get_job_status(self, job_id: str) -> Optional[JobStatus]:
        """Return the current ``job.status`` for *job_id*, or ``None`` if absent.

        Args:
            job_id: Unique job identifier.

        Returns:
            A :class:`~sever.core.enums.JobStatus` member, or ``None`` when
            the key or field does not exist.
        """
        raw: Optional[bytes] = await self._redis.hget(job_key(job_id), "status")
        if raw is None:
            return None
        value = raw.decode() if isinstance(raw, bytes) else raw
        try:
            return JobStatus(value)
        except ValueError:
            logger.warning("Unknown job status value %r for job %s", value, job_id)
            return None

    async def get_job_fields(self, job_id: str) -> dict[str, str]:
        raw: dict = await self._redis.hgetall(job_key(job_id))
        return {
            (key.decode() if isinstance(key, bytes) else key): (
                value.decode() if isinstance(value, bytes) else value
            )
            for key, value in raw.items()
        }

    async def get_chunk_fields(self, job_id: str, chunk_index: int) -> dict[str, str]:
        raw: dict = await self._redis.hgetall(chunk_key(job_id, chunk_index))
        return {
            (key.decode() if isinstance(key, bytes) else key): (
                value.decode() if isinstance(value, bytes) else value
            )
            for key, value in raw.items()
        }

    async def get_stage_state(
        self,
        job_id: str,
        stage: str,
        *,
        chunk_index: int | None = None,
        segment_index: int | None = None,
    ) -> Optional[StageState]:
        """Return the current state of *stage* for *job_id* at its owning scope."""
        field = _stage_field(stage)

        if field in JOB_STAGE_FIELDS:
            key = job_key(job_id)
        elif field in CHUNK_STAGE_FIELDS:
            if chunk_index is None:
                raise ValueError(f"chunk_index is required for chunk-scoped stage {stage}")
            key = chunk_key(job_id, chunk_index)
        elif field in SEGMENT_STAGE_FIELDS:
            if chunk_index is None or segment_index is None:
                raise ValueError(
                    f"chunk_index and segment_index are required for segment-scoped stage {stage}"
                )
            key = segment_key(job_id, chunk_index, segment_index)
        else:
            raise ValueError(f"Unknown stage: {stage}")

        raw: Optional[bytes] = await self._redis.hget(key, field)
        if raw is None:
            return None
        value = raw.decode() if isinstance(raw, bytes) else raw
        try:
            return StageState(value)
        except ValueError:
            logger.warning(
                "Unknown stage state value %r for job %s stage %s", value, job_id, stage
            )
            return None

    async def get_segment_fields(
        self, job_id: str, chunk_index: int, segment_index: int
    ) -> dict[str, str]:
        """Return all fields of a segment hash as a plain ``dict[str, str]``.

        Args:
            job_id: Unique job identifier.
            chunk_index: Zero-based chunk index.
            segment_index: Zero-based segment index.

        Returns:
            Dictionary of field → value strings.  Empty dict when the key
            does not exist.
        """
        key = segment_key(job_id, chunk_index, segment_index)
        raw: dict = await self._redis.hgetall(key)
        return {
            (k.decode() if isinstance(k, bytes) else k): (
                v.decode() if isinstance(v, bytes) else v
            )
            for k, v in raw.items()
        }

    async def get_inflight(
        self, stage: str, item_id: str
    ) -> Optional[dict[str, str]]:
        """Return the inflight claim payload for *(stage, item_id)*, or ``None``.

        The value is stored as a JSON string in a plain Redis key (with TTL).

        Args:
            stage: Pipeline stage name.
            item_id: Item identifier used when the claim was created.

        Returns:
            Decoded payload dict, or ``None`` when the key is absent / expired.
        """
        key = inflight_key(stage, item_id)
        raw: Optional[bytes] = await self._redis.get(key)
        if raw is None:
            return None
        text = raw.decode() if isinstance(raw, bytes) else raw
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            logger.warning("Corrupt inflight payload for %s/%s: %r", stage, item_id, text)
            return None

    async def is_inflight_valid(self, stage: str, item_id: str) -> bool:
        """Return ``True`` when a non-expired inflight key exists for *(stage, item_id)*.

        Args:
            stage: Pipeline stage name.
            item_id: Item identifier.

        Returns:
            ``True`` if the key exists (TTL > 0), ``False`` otherwise.
        """
        key = inflight_key(stage, item_id)
        exists: int = await self._redis.exists(key)
        return bool(exists)

    # ------------------------------------------------------------------
    # Write helpers
    # ------------------------------------------------------------------

    async def set_job_status(
        self, job_id: str, current: JobStatus, next_status: JobStatus
    ) -> None:
        """Transition *job_id* from *current* to *next_status*.

        Calls :func:`~sever.core.transitions.validate_job_transition` first;
        raises :class:`~sever.core.transitions.InvalidTransitionError` on an
        illegal transition.

        Args:
            job_id: Unique job identifier.
            current: The job's current :class:`JobStatus`.
            next_status: The desired next :class:`JobStatus`.

        Raises:
            InvalidTransitionError: When the transition is not permitted.
        """
        validate_job_transition(current, next_status)
        await self._redis.hset(job_key(job_id), "status", next_status.value)
        logger.debug(
            "job %s status %s → %s", job_id, current.value, next_status.value
        )

    async def set_stage_state(
        self,
        job_id: str,
        stage: str,
        current: StageState,
        next_state: StageState,
        *,
        chunk_index: int | None = None,
        segment_index: int | None = None,
    ) -> None:
        """Transition *stage* for *job_id* from *current* to *next_state* at the owning scope."""
        validate_stage_transition(current, next_state)

        field = _stage_field(stage)

        if field in JOB_STAGE_FIELDS:
            await self.set_job_stage_state(job_id, stage, current, next_state)
            return
        if field in CHUNK_STAGE_FIELDS:
            if chunk_index is None:
                raise ValueError(f"chunk_index is required for chunk-scoped stage {stage}")
            await self.set_chunk_stage_state(job_id, chunk_index, stage, current, next_state)
            return
        if field in SEGMENT_STAGE_FIELDS:
            if chunk_index is None or segment_index is None:
                raise ValueError(
                    f"chunk_index and segment_index are required for segment-scoped stage {stage}"
                )
            await self.set_segment_stage_state(
                job_id, chunk_index, segment_index, stage, current, next_state
            )
            return
        raise ValueError(f"Unknown stage: {stage}")

    async def set_job_fields(self, job_id: str, fields: dict[str, str]) -> None:
        if not fields:
            return
        await self._redis.hset(job_key(job_id), mapping=fields)

    async def set_chunk_fields(self, job_id: str, chunk_index: int, fields: dict[str, str]) -> None:
        if not fields:
            return
        await self._redis.hset(chunk_key(job_id, chunk_index), mapping=fields)

    async def set_job_stage_state(
        self, job_id: str, stage: str, current: StageState, next_state: StageState
    ) -> None:
        validate_stage_transition(current, next_state)
        await self.set_job_fields(job_id, {f"{stage}_state": next_state.value})

    async def set_chunk_stage_state(
        self,
        job_id: str,
        chunk_index: int,
        stage: str,
        current: StageState,
        next_state: StageState,
    ) -> None:
        validate_stage_transition(current, next_state)
        await self.set_chunk_fields(job_id, chunk_index, {f"{stage}_state": next_state.value})

    async def set_segment_stage_state(
        self,
        job_id: str,
        chunk_index: int,
        segment_index: int,
        stage: str,
        current: StageState,
        next_state: StageState,
    ) -> None:
        validate_stage_transition(current, next_state)
        await self.set_segment_fields(
            job_id,
            chunk_index,
            segment_index,
            {f"{stage}_state": next_state.value},
        )

    async def set_segment_fields(
        self,
        job_id: str,
        chunk_index: int,
        segment_index: int,
        fields: dict[str, str],
    ) -> None:
        """Write *fields* into the segment hash for *(job_id, chunk_index, segment_index)*.

        Args:
            job_id: Unique job identifier.
            chunk_index: Zero-based chunk index.
            segment_index: Zero-based segment index.
            fields: Mapping of field names to string values to set.
        """
        if not fields:
            return
        key = segment_key(job_id, chunk_index, segment_index)
        await self._redis.hset(key, mapping=fields)
        logger.debug(
            "segment %s/%s/%s fields updated: %s",
            job_id,
            chunk_index,
            segment_index,
            list(fields.keys()),
        )

    async def append_audit_record(self, record: AuditTrailRecord) -> int:
        """Append *record* to the owning job audit list and return new length."""
        key = audit_key(record.job_id)
        length = await self._redis.rpush(key, record.to_json())
        logger.debug(
            "audit appended: job=%s stage=%s decision=%s actor=%s",
            record.job_id,
            record.stage,
            record.decision,
            record.actor,
        )
        return int(length)

    async def create_job_record(self, job_id: str, fields: dict[str, str]) -> None:
        """Create or replace the durable job hash for *job_id*."""
        if not fields:
            raise ValueError("Job record fields must not be empty")
        await self.set_job_fields(job_id, fields)
        logger.debug("job record created: job=%s fields=%s", job_id, list(fields.keys()))

    async def enqueue_stage_item(self, stage: str, payload: dict[str, Any]) -> int:
        """Validate and enqueue *payload* on the owning stage queue."""
        if stage not in QUEUE_ITEM_SCHEMAS:
            raise ValueError(f"Unsupported queue stage: {stage}")
        validate_queue_item(stage, payload)
        queue_length = await self._redis.rpush(queue_key(stage), json.dumps(payload))
        logger.debug(
            "queue enqueued: stage=%s item_id=%s",
            stage,
            payload.get("item_id", "<unknown>"),
        )
        return int(queue_length)

    async def create_inflight(
        self,
        stage: str,
        item_id: str,
        worker_id: str,
        ttl: int,
        extra: dict[str, str],
    ) -> bool:
        """Atomically create an inflight claim for *(stage, item_id)* using SET NX.

        The payload is serialised as JSON and stored with the given *ttl* (seconds).
        Returns ``False`` immediately if a claim already exists (another worker
        holds the lock).

        Args:
            stage: Pipeline stage name.
            item_id: Item identifier.
            worker_id: ID of the worker creating the claim.
            ttl: Time-to-live in seconds for the inflight key.
            extra: Additional fields to include in the payload (e.g. ``job_id``,
                ``chunk_index``, ``segment_index``, ``claimed_at``, ``heartbeat_at``).

        Returns:
            ``True`` when the claim was created, ``False`` when it already existed.
        """
        key = inflight_key(stage, item_id)
        payload: dict[str, str] = {"worker_id": worker_id, "stage": stage, **extra}
        serialised = json.dumps(payload)
        result = await self._redis.set(key, serialised, nx=True, ex=ttl)
        if result:
            logger.debug("inflight created: %s/%s worker=%s ttl=%ds", stage, item_id, worker_id, ttl)
        else:
            logger.debug("inflight already exists: %s/%s — claim rejected", stage, item_id)
        return bool(result)

    async def renew_inflight(self, stage: str, item_id: str, ttl: int) -> bool:
        """Extend the TTL of an existing inflight key.

        Args:
            stage: Pipeline stage name.
            item_id: Item identifier.
            ttl: New time-to-live in seconds.

        Returns:
            ``True`` when the key existed and its TTL was updated, ``False``
            when the key had already expired.
        """
        key = inflight_key(stage, item_id)
        result: bool = await self._redis.expire(key, ttl)
        if not result:
            logger.warning("renew_inflight: key not found for %s/%s", stage, item_id)
        return bool(result)

    async def delete_inflight(self, stage: str, item_id: str) -> None:
        """Delete the inflight claim for *(stage, item_id)*.

        A no-op when the key does not exist (already expired or never created).

        Args:
            stage: Pipeline stage name.
            item_id: Item identifier.
        """
        key = inflight_key(stage, item_id)
        deleted: int = await self._redis.delete(key)
        if deleted:
            logger.debug("inflight deleted: %s/%s", stage, item_id)
        else:
            logger.debug("inflight delete: key not found for %s/%s (already gone)", stage, item_id)
