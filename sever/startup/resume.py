"""startup_resume — requeue interrupted work after server restart.

After startup_sanitize() has cleared all inflight keys, this module scans
job, chunk, and segment hashes for stages left in ``running`` state without a
valid inflight key and requeues them to the correct stage queue.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Sequence
from typing import Optional

import redis.asyncio as aioredis

from sever.core.blackboard import BlackboardClient
from sever.core.contracts import CHUNK_STAGES, JOB_STAGES, SEGMENT_STAGES
from sever.core.enums import JobStatus, StageState
from sever.core.event_emitter import EventEmitter
from sever.core.events import PipelineEvent
from sever.core.keys import chunk_key, inflight_key, job_key
from sever.core.transitions import InvalidTransitionError
from sever.recovery.models import QueueState

logger = logging.getLogger(__name__)

_TERMINAL_JOB_STATUSES = {
    JobStatus.COMPLETED,
    JobStatus.FAILED,
    JobStatus.CANCELLED,
}
_JOB_KEY_RE = re.compile(r"^job:(?P<job_id>[^:]+)$")
_CHUNK_KEY_RE = re.compile(r"^job:(?P<job_id>[^:]+):chunk:(?P<chunk_index>\d+)$")
_SEGMENT_KEY_RE = re.compile(
    r"^job:(?P<job_id>[^:]+):chunk:(?P<chunk_index>\d+):segment:(?P<segment_index>\d+)$"
)


async def _mark_job_interrupted(redis: aioredis.Redis, job_id: str) -> None:
    blackboard = BlackboardClient(redis)
    current_status = await blackboard.get_job_status(job_id)
    if current_status is None or current_status in _TERMINAL_JOB_STATUSES:
        return
    if current_status != JobStatus.RUNNING:
        logger.debug(
            "startup_resume: preserving job status for job=%s current_status=%s",
            job_id,
            current_status.value,
        )
        return
    try:
        await blackboard.set_job_status(job_id, current_status, JobStatus.INTERRUPTED)
    except InvalidTransitionError:
        logger.warning(
            "startup_resume: skipped job interruption for job=%s current_status=%s",
            job_id,
            current_status.value,
        )


async def _mark_resumed_stage(redis: aioredis.Redis, stage: str, *, job_id: str) -> None:
    blackboard = BlackboardClient(redis)
    current_state = await blackboard.get_stage_state(job_id, stage)
    if current_state is None:
        return
    await blackboard.set_stage_state(job_id, stage, current_state, StageState.RETRY_SCHEDULED)


async def _mark_resumed_chunk(redis: aioredis.Redis, stage: str, *, job_id: str, chunk_index: int) -> None:
    blackboard = BlackboardClient(redis)
    current_state = await blackboard.get_stage_state(job_id, stage, chunk_index=chunk_index)
    if current_state is None:
        return
    await blackboard.set_stage_state(
        job_id,
        stage,
        current_state,
        StageState.RETRY_SCHEDULED,
        chunk_index=chunk_index,
    )
    await blackboard.set_chunk_fields(
        job_id,
        chunk_index,
        {"queue_state": QueueState.QUEUED.value},
    )


async def _mark_resumed_segment(
    redis: aioredis.Redis,
    stage: str,
    *,
    job_id: str,
    chunk_index: int,
    segment_index: int,
) -> None:
    blackboard = BlackboardClient(redis)
    current_state = await blackboard.get_stage_state(
        job_id,
        stage,
        chunk_index=chunk_index,
        segment_index=segment_index,
    )
    if current_state is None:
        return
    await blackboard.set_stage_state(
        job_id,
        stage,
        current_state,
        StageState.RETRY_SCHEDULED,
        chunk_index=chunk_index,
        segment_index=segment_index,
    )
    await blackboard.set_segment_fields(
        job_id,
        chunk_index,
        segment_index,
        {"queue_state": QueueState.QUEUED.value},
    )


async def _emit_resume_event(
    event_emitter: Optional[EventEmitter],
    job_id: str,
    stage: str,
    *,
    chunk_index: Optional[int] = None,
    segment_index: Optional[int] = None,
) -> None:
    if event_emitter is None:
        return

    event = PipelineEvent(
        job_id=job_id,
        stage=stage,
        status=JobStatus.INTERRUPTED.value,
        actor="startup_resume",
        ts=PipelineEvent.now_ts(),
        chunk_index=chunk_index,
        segment_index=segment_index,
    )
    await event_emitter.emit(event)


def _build_resume_payload(
    job_id: str,
    *,
    item_id: str,
    chunk_index: Optional[int] = None,
    segment_index: Optional[int] = None,
) -> dict[str, object]:
    payload: dict[str, object] = {"job_id": job_id, "item_id": item_id}
    if chunk_index is not None:
        payload["chunk_index"] = chunk_index
    if segment_index is not None:
        payload["segment_index"] = segment_index
    return payload


async def _resume_job(
    redis: aioredis.Redis,
    key: str,
    stage: str,
    job_id: str,
    item_id: str,
    event_emitter: Optional[EventEmitter],
) -> None:
    await _mark_resumed_stage(redis, stage, job_id=job_id)
    payload = _build_resume_payload(job_id, item_id=item_id)
    await BlackboardClient(redis).enqueue_stage_item(stage, payload)
    await _mark_job_interrupted(redis, job_id)
    await _emit_resume_event(event_emitter, job_id, stage)


async def _resume_chunk(
    redis: aioredis.Redis,
    key: str,
    stage: str,
    job_id: str,
    chunk_index: int,
    item_id: str,
    event_emitter: Optional[EventEmitter],
) -> None:
    await _mark_resumed_chunk(redis, stage, job_id=job_id, chunk_index=chunk_index)
    payload = _build_resume_payload(job_id, item_id=item_id, chunk_index=chunk_index)
    await BlackboardClient(redis).enqueue_stage_item(stage, payload)
    await _mark_job_interrupted(redis, job_id)
    await _emit_resume_event(event_emitter, job_id, stage, chunk_index=chunk_index)


async def _resume_segment(
    redis: aioredis.Redis,
    key: str,
    stage: str,
    job_id: str,
    chunk_index: int,
    segment_index: int,
    item_id: str,
    event_emitter: Optional[EventEmitter],
) -> None:
    await _mark_resumed_segment(
        redis,
        stage,
        job_id=job_id,
        chunk_index=chunk_index,
        segment_index=segment_index,
    )
    payload = _build_resume_payload(
        job_id,
        item_id=item_id,
        chunk_index=chunk_index,
        segment_index=segment_index,
    )
    await BlackboardClient(redis).enqueue_stage_item(stage, payload)
    await _mark_job_interrupted(redis, job_id)
    await _emit_resume_event(
        event_emitter,
        job_id,
        stage,
        chunk_index=chunk_index,
        segment_index=segment_index,
    )


async def _scan_scope(
    redis: aioredis.Redis,
    *,
    pattern: str,
    stages: Sequence[str],
    handler,
    event_emitter: Optional[EventEmitter],
) -> tuple[int, int]:
    resumed_items = 0
    failed_items = 0
    cursor = 0

    while True:
        cursor, keys = await redis.scan(cursor=cursor, match=pattern, count=200)

        for raw_key in keys:
            key = raw_key.decode() if isinstance(raw_key, bytes) else raw_key
            raw_fields: dict = await redis.hgetall(key)
            if not raw_fields:
                continue

            fields: dict[str, str] = {
                (k.decode() if isinstance(k, bytes) else k): (
                    v.decode() if isinstance(v, bytes) else v
                )
                for k, v in raw_fields.items()
            }

            for stage in stages:
                if fields.get(f"{stage}_state") != StageState.RUNNING.value:
                    continue

                inflight_item_id = key if pattern != "job:*" else fields.get("item_id", key.removeprefix("job:"))
                if await redis.exists(inflight_key(stage, inflight_item_id)):
                    continue

                try:
                    await handler(redis, key, stage, fields, event_emitter)
                    resumed_items += 1
                except Exception as exc:
                    logger.error(
                        "startup_resume: error resuming %s stage=%s — %s",
                        key,
                        stage,
                        exc,
                        exc_info=True,
                    )
                    failed_items += 1

        if cursor == 0:
            break

    return resumed_items, failed_items


async def _handle_job(
    redis: aioredis.Redis,
    key: str,
    stage: str,
    fields: dict[str, str],
    event_emitter: Optional[EventEmitter],
) -> None:
    match = _JOB_KEY_RE.match(key)
    if match is None:
        return
    job_id = match.group("job_id")
    item_id = fields.get("item_id", job_id)
    await _resume_job(redis, key, stage, job_id, item_id, event_emitter)


async def _handle_chunk(
    redis: aioredis.Redis,
    key: str,
    stage: str,
    fields: dict[str, str],
    event_emitter: Optional[EventEmitter],
) -> None:
    match = _CHUNK_KEY_RE.match(key)
    if match is None:
        return
    job_id = match.group("job_id")
    chunk_index = int(match.group("chunk_index"))
    item_id = fields.get("item_id", key)
    await _resume_chunk(
        redis,
        key,
        stage,
        job_id,
        chunk_index,
        item_id,
        event_emitter,
    )


async def _handle_segment(
    redis: aioredis.Redis,
    key: str,
    stage: str,
    fields: dict[str, str],
    event_emitter: Optional[EventEmitter],
) -> None:
    match = _SEGMENT_KEY_RE.match(key)
    if match is None:
        return
    job_id = match.group("job_id")
    chunk_index = int(match.group("chunk_index"))
    segment_index = int(match.group("segment_index"))
    item_id = fields.get("item_id", key)
    await _resume_segment(
        redis,
        key,
        stage,
        job_id,
        chunk_index,
        segment_index,
        item_id,
        event_emitter,
    )


async def startup_resume(
    redis: aioredis.Redis,
    event_emitter: Optional[EventEmitter],
) -> dict:
    """Scan all ownership scopes and requeue interrupted work.

    Returns:
        {"resumed_items": N, "failed_items": N}
    """
    resumed_items = 0
    failed_items = 0

    scans = (
        ("job:*", JOB_STAGES, _handle_job),
        ("job:*:chunk:*", CHUNK_STAGES, _handle_chunk),
        ("job:*:chunk:*:segment:*", SEGMENT_STAGES, _handle_segment),
    )

    for pattern, stages, handler in scans:
        resumed, failed = await _scan_scope(
            redis,
            pattern=pattern,
            stages=stages,
            handler=handler,
            event_emitter=event_emitter,
        )
        resumed_items += resumed
        failed_items += failed

    logger.info(
        "startup_resume: complete — resumed=%d failed=%d", resumed_items, failed_items
    )
    return {"resumed_items": resumed_items, "failed_items": failed_items}
