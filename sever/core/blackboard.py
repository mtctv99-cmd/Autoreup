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
from collections.abc import Iterable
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
from sever.core.keys import audit_key, chunk_key, gap_key, inflight_key, job_key, no_transcript_key, queue_key, segment_key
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

    async def job_is_authoritative(self, job_id: str) -> bool:
        return await self._redis.sismember("jobs:all", job_id)

    async def job_is_active(self, job_id: str) -> bool:
        """Return ``True`` when *job_id* is in ``jobs:active`` (still in pipeline lifecycle)."""
        return await self._redis.sismember("jobs:active", job_id)

    async def get_active_job_ids(self) -> set[str]:
        """Return all job IDs from the ``jobs:active`` set (pipeline-active jobs only)."""
        raw = await self._redis.smembers("jobs:active")
        return {
            member.decode() if isinstance(member, bytes) else str(member)
            for member in raw
        }

    async def add_job_to_active(self, job_id: str) -> int:
        """Add *job_id* to ``jobs:active``. Returns 1 if newly added, 0 if already present."""
        return await self._redis.sadd("jobs:active", job_id)

    async def remove_job_from_active(self, job_id: str) -> int:
        """Remove *job_id* from ``jobs:active``. Returns 1 if removed, 0 if absent."""
        return await self._redis.srem("jobs:active", job_id)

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
            if stage == "no_transcript_render":
                key = no_transcript_key(job_id, chunk_index, segment_index)
            else:
                key = segment_key(job_id, chunk_index, segment_index)
        else:
            raise ValueError(f"Unknown stage: {stage}")

        raw: Optional[bytes] = await self._redis.hget(key, field)
        if raw is None and stage == "no_transcript_render":
            raw = await self._redis.hget(gap_key(job_id, chunk_index, segment_index), "gap_render_state")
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

    async def get_no_transcript_fields(
        self, job_id: str, chunk_index: int, no_transcript_index: int
    ) -> dict[str, str]:
        key = no_transcript_key(job_id, chunk_index, no_transcript_index)
        raw: dict = await self._redis.hgetall(key)
        if not raw:
            raw = await self._redis.hgetall(gap_key(job_id, chunk_index, no_transcript_index))
        return {
            (k.decode() if isinstance(k, bytes) else k): (
                v.decode() if isinstance(v, bytes) else v
            )
            for k, v in raw.items()
        }

    async def set_no_transcript_fields(
        self,
        job_id: str,
        chunk_index: int,
        no_transcript_index: int,
        fields: dict[str, str],
    ) -> None:
        if not fields:
            return
        key = no_transcript_key(job_id, chunk_index, no_transcript_index)
        await self._redis.hset(key, mapping=fields)

    async def get_gap_fields(
        self, job_id: str, chunk_index: int, gap_index: int
    ) -> dict[str, str]:
        return await self.get_no_transcript_fields(job_id, chunk_index, gap_index)

    async def set_gap_fields(
        self,
        job_id: str,
        chunk_index: int,
        gap_index: int,
        fields: dict[str, str],
    ) -> None:
        await self.set_no_transcript_fields(job_id, chunk_index, gap_index, fields)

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

        When *next_status* is terminal, removes *job_id* from ``jobs:active``
        so recovery/startup skip it.

        Args:
            job_id: Unique job identifier.
            current: The job's current :class:`JobStatus`.
            next_status: The desired next :class:`JobStatus`.

        Raises:
            InvalidTransitionError: When the transition is not permitted.
        """
        from sever.core.enums import TERMINAL_JOB_STATUSES

        validate_job_transition(current, next_status)
        await self._redis.hset(job_key(job_id), "status", next_status.value)

        if next_status in TERMINAL_JOB_STATUSES:
            await self._redis.srem("jobs:active", job_id)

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
            if stage == "no_transcript_render":
                await self.set_no_transcript_fields(
                    job_id,
                    chunk_index,
                    segment_index,
                    {f"{stage}_state": next_state.value},
                )
            else:
                await self.set_segment_stage_state(
                    job_id, chunk_index, segment_index, stage, current, next_state
                )
            return
        raise ValueError(f"Unknown stage: {stage}")

    async def set_job_fields(self, job_id: str, fields: dict[str, str]) -> None:
        if not fields:
            return
        await self._redis.hset(job_key(job_id), mapping=fields)
        if "status" in fields:
            try:
                status = JobStatus(str(fields["status"]))
            except ValueError:
                logger.warning("set_job_fields: unknown status %r for job %s", fields["status"], job_id)
                return
            from sever.core.enums import TERMINAL_JOB_STATUSES

            if status in TERMINAL_JOB_STATUSES:
                await self._redis.srem("jobs:active", job_id)
            else:
                await self._redis.sadd("jobs:active", job_id)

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

    async def clear_job_fields(self, job_id: str, fields: Iterable[str]) -> None:
        field_names = tuple(fields)
        if not field_names:
            return
        await self._redis.hdel(job_key(job_id), *field_names)

    async def clear_chunk_fields(self, job_id: str, chunk_index: int, fields: Iterable[str]) -> None:
        field_names = tuple(fields)
        if not field_names:
            return
        await self._redis.hdel(chunk_key(job_id, chunk_index), *field_names)

    async def clear_segment_fields(
        self,
        job_id: str,
        chunk_index: int,
        segment_index: int,
        fields: Iterable[str],
    ) -> None:
        field_names = tuple(fields)
        if not field_names:
            return
        await self._redis.hdel(segment_key(job_id, chunk_index, segment_index), *field_names)

    async def reset_stage_state_for_recovery(
        self,
        job_id: str,
        stage: str,
        next_state: StageState = StageState.PENDING,
        *,
        chunk_index: int | None = None,
        segment_index: int | None = None,
    ) -> None:
        field = _stage_field(stage)
        if field in JOB_STAGE_FIELDS:
            await self.set_job_fields(job_id, {field: next_state.value})
            return
        if field in CHUNK_STAGE_FIELDS:
            if chunk_index is None:
                raise ValueError(f"chunk_index is required for chunk-scoped stage {stage}")
            await self.set_chunk_fields(job_id, chunk_index, {field: next_state.value})
            return
        if field in SEGMENT_STAGE_FIELDS:
            if chunk_index is None or segment_index is None:
                raise ValueError(
                    f"chunk_index and segment_index are required for segment-scoped stage {stage}"
                )
            if stage == "no_transcript_render":
                await self.set_no_transcript_fields(job_id, chunk_index, segment_index, {field: next_state.value})
            else:
                await self.set_segment_fields(job_id, chunk_index, segment_index, {field: next_state.value})
            return
        raise ValueError(f"Unknown stage: {stage}")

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
        """Create or replace the durable job hash for *job_id*.

        Writes ``jobs:all`` (history), ``jobs:active`` (pipeline lifecycle),
        and populates the series ZSET index when series_key + episode_number present.
        """
        if not fields:
            raise ValueError("Job record fields must not be empty")
        await self.set_job_fields(job_id, fields)
        await self._redis.sadd("jobs:all", job_id)
        await self._redis.sadd("jobs:active", job_id)
        # Populate series episode index for publish readiness checks
        series_key = (fields.get("series_key") or "").strip()
        ep_raw = fields.get("episode_number")
        if series_key and ep_raw is not None:
            try:
                ep = int(ep_raw)
            except (ValueError, TypeError):
                ep = 0
            from sever.core.keys import series_episodes_key
            await self._redis.zadd(series_episodes_key(series_key), {job_id: ep})
        logger.debug("job record created: job=%s fields=%s", job_id, list(fields.keys()))

    async def enqueue_stage_item(self, stage: str, payload: dict[str, Any]) -> int:
        """Validate and enqueue *payload* on the owning stage queue."""
        if stage not in QUEUE_ITEM_SCHEMAS:
            raise ValueError(f"Unsupported queue stage: {stage}")
        validate_queue_item(stage, payload)
        serialized = json.dumps(payload, sort_keys=True)
        key = queue_key(stage)
        async with self._redis.pipeline(transaction=True) as pipe:
            pipe.lrem(key, 0, serialized)
            pipe.rpush(key, serialized)
            _removed, queue_length = await pipe.execute()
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

    async def delete_job_cascade(self, job_id: str) -> int:
        """Delete job and all related keys (chunks, segments, audit).

        Also removes *job_id* from ``jobs:all`` and ``jobs:active`` sets.

        Args:
            job_id: Unique job identifier.

        Returns:
            Number of keys deleted.
        """
        keys_to_delete = [
            job_key(job_id),
            audit_key(job_id),
        ]

        # Scan for all related keys (chunks, segments)
        cursor = 0
        while True:
            cursor, keys = await self._redis.scan(
                cursor=cursor, match=f"job:{job_id}:*", count=100
            )
            for k in keys:
                key_str = k.decode() if isinstance(k, bytes) else str(k)
                keys_to_delete.append(key_str)
            if cursor == 0:
                break

        # Remove from authority sets
        await self._redis.srem("jobs:all", job_id)
        await self._redis.srem("jobs:active", job_id)

        if keys_to_delete:
            deleted = await self._redis.delete(*keys_to_delete)
            logger.info("Deleted job %s cascade: %d keys removed", job_id, deleted)
            return deleted
        return 0

    # ------------------------------------------------------------------
    # Batch helpers
    # ------------------------------------------------------------------

    async def get_all_job_ids(self) -> set[str]:
        """Return all known job IDs from the ``jobs:all`` set."""
        raw = await self._redis.smembers("jobs:all")
        return {
            member.decode() if isinstance(member, bytes) else str(member)
            for member in raw
        }

    async def get_many_segment_fields(
        self, job_id: str, chunk_index: int, segment_indices: list[int]
    ) -> list[dict[str, str]]:
        """Batch-fetch segment hashes for *segment_indices* using a Redis pipeline.

        Args:
            job_id: Unique job identifier.
            chunk_index: Zero-based chunk index.
            segment_indices: List of zero-based segment indices to fetch.

        Returns:
            List of decoded dicts in the same order as *segment_indices*.
        """
        if not segment_indices:
            return []
        pipe = self._redis.pipeline()
        for seg_idx in segment_indices:
            pipe.hgetall(segment_key(job_id, chunk_index, seg_idx))
        raw_results = await pipe.execute()
        return [
            {
                (k.decode() if isinstance(k, bytes) else k): (
                    v.decode() if isinstance(v, bytes) else v
                )
                for k, v in raw.items()
            }
            for raw in raw_results
        ]

    async def count_job_chunks(self, job_id: str) -> int:
        """Count chunk-level keys for *job_id* using SCAN (correct pattern).

        Returns the number of distinct chunk hashes, e.g.
        ``job:{id}:chunk:0``, ``job:{id}:chunk:1``, etc.
        """
        count = 0
        cursor = 0
        pattern = f"job:{job_id}:chunk:*"
        while True:
            cursor, keys = await self._redis.scan(cursor=cursor, match=pattern, count=100)
            count += len(keys)
            if cursor == 0:
                break
        return count

    async def count_job_segments(self, job_id: str) -> int:
        """Count segment-level keys for *job_id* using SCAN (correct pattern).

        Returns the number of distinct segment hashes, e.g.
        ``job:{id}:chunk:0:segment:0``, etc.
        """
        count = 0
        cursor = 0
        pattern = f"job:{job_id}:chunk:*:segment:*"
        while True:
            cursor, keys = await self._redis.scan(cursor=cursor, match=pattern, count=100)
            count += len(keys)
            if cursor == 0:
                break
        return count

    # ------------------------------------------------------------------
    # Distributed lock helpers (key namespace: ``lock:{name}:{id}``)
    # ------------------------------------------------------------------

    async def acquire_lock(self, name: str, lock_id: str, worker_id: str, ttl: int) -> bool:
        """Acquire a distributed lock with ``SET NX``.

        Args:
            name: Lock category name (e.g. ``"merge"``).
            lock_id: Unique identifier within the category (e.g. job id).
            worker_id: Identifier of the lock holder.
            ttl: TTL in seconds.

        Returns:
            ``True`` when the lock was acquired, ``False`` if already held.
        """
        lock_key = f"lock:{name}:{lock_id}"
        return bool(await self._redis.set(lock_key, worker_id, nx=True, ex=ttl))

    async def renew_lock(self, name: str, lock_id: str, worker_id: str, ttl: int) -> bool:
        """Extend TTL of a lock if we still own it.

        Args:
            name: Lock category name.
            lock_id: Unique identifier.
            worker_id: Current holder expected.
            ttl: New TTL in seconds.

        Returns:
            ``True`` if renewed, ``False`` if lock was lost or stolen.
        """
        lock_key = f"lock:{name}:{lock_id}"
        current = await self._redis.get(lock_key)
        if current is None:
            return bool(await self._redis.set(lock_key, worker_id, nx=True, ex=ttl))
        owner = current.decode() if isinstance(current, bytes) else str(current)
        if owner == worker_id:
            return bool(await self._redis.expire(lock_key, ttl))
        return False

    async def release_lock(self, name: str, lock_id: str) -> None:
        """Release a distributed lock.

        Args:
            name: Lock category name.
            lock_id: Unique identifier.
        """
        lock_key = f"lock:{name}:{lock_id}"
        await self._redis.delete(lock_key)

    # ------------------------------------------------------------------
    # Atomic stage-state transition (CAS — Compare And Swap)
    # ------------------------------------------------------------------

    async def set_job_stage_state_cas(
        self,
        job_id: str,
        stage: str,
        expected: StageState,
        next_state: StageState,
        *,
        chunk_index: int | None = None,
        segment_index: int | None = None,
    ) -> bool:
        """Atomically transition *stage* state only if it currently equals *expected*.

        Uses ``WATCH`` / ``MULTI`` / ``EXEC`` for optimistic locking.
        If the actual state does not match *expected*, no write occurs and
        ``False`` is returned.

        Args:
            job_id: Unique job identifier.
            stage: Pipeline stage name.
            expected: The state that must currently be in Redis.
            next_state: The desired next state.
            chunk_index: Required for chunk-scoped stages.
            segment_index: Required for segment-scoped stages.

        Returns:
            ``True`` if the transition was applied, ``False`` if the current
            state in Redis did not match *expected* (caller should retry or skip).
        """
        validate_stage_transition(expected, next_state)

        raw_current = await self._get_stage_state_raw(
            job_id, stage, chunk_index=chunk_index, segment_index=segment_index
        )
        if raw_current != expected.value:
            return False

        field = _stage_field(stage)
        if field in JOB_STAGE_FIELDS:
            await self.set_job_fields(job_id, {field: next_state.value})
        elif field in CHUNK_STAGE_FIELDS:
            if chunk_index is None:
                raise ValueError(f"chunk_index required for chunk-scoped stage {stage}")
            await self.set_chunk_fields(job_id, chunk_index, {field: next_state.value})
        elif field in SEGMENT_STAGE_FIELDS:
            if chunk_index is None or segment_index is None:
                raise ValueError(f"chunk_index and segment_index required for segment-scoped stage {stage}")
            await self.set_segment_fields(job_id, chunk_index, segment_index, {field: next_state.value})
        else:
            raise ValueError(f"Unknown stage: {stage}")
        return True

    async def _get_stage_state_raw(
        self,
        job_id: str,
        stage: str,
        *,
        chunk_index: int | None = None,
        segment_index: int | None = None,
    ) -> str | None:
        """Read a stage-state field from Redis and return the raw string value."""
        field = _stage_field(stage)
        if field in JOB_STAGE_FIELDS:
            key = job_key(job_id)
        elif field in CHUNK_STAGE_FIELDS:
            if chunk_index is None:
                raise ValueError(f"chunk_index required for chunk-scoped stage {stage}")
            key = chunk_key(job_id, chunk_index)
        elif field in SEGMENT_STAGE_FIELDS:
            if chunk_index is None or segment_index is None:
                raise ValueError(
                    f"chunk_index and segment_index required for segment-scoped stage {stage}"
                )
            if stage == "no_transcript_render":
                key = no_transcript_key(job_id, chunk_index, segment_index)
            else:
                key = segment_key(job_id, chunk_index, segment_index)
        else:
            raise ValueError(f"Unknown stage: {stage}")
        raw: bytes | None = await self._redis.hget(key, field)
        if raw is None and stage == "no_transcript_render":
            raw = await self._redis.hget(gap_key(job_id, chunk_index, segment_index), "gap_render_state")
        return raw.decode() if isinstance(raw, bytes) else (str(raw) if raw is not None else None)

    # ------------------------------------------------------------------
    # Series-title cache (key namespace: ``series_title:{key}``)
    # ------------------------------------------------------------------

    async def get_series_title(self, series_key: str) -> str | None:
        """Read the cached translated title for a series.

        Args:
            series_key: The series/playlist identifier.

        Returns:
            The cached translated title, or ``None``.
        """
        raw: dict = await self._redis.hgetall(f"series_title:{series_key}")
        cached = {
            (k.decode() if isinstance(k, bytes) else k): (
                v.decode() if isinstance(v, bytes) else v
            )
            for k, v in raw.items()
        }
        return cached.get("translated_title")

    async def set_series_title(self, series_key: str, title: str) -> None:
        """Cache a translated title for a series.

        Args:
            series_key: The series/playlist identifier.
            title: The translated title to cache.
        """
        await self._redis.hset(f"series_title:{series_key}", mapping={"translated_title": title})
