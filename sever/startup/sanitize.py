"""startup_sanitize — delete ephemeral Redis state on server startup.

Removes stale worker heartbeat keys, inflight claim keys, and recovery lock
keys left over from a previous run.  Also drains stale pipeline-stage queue
items whose retry budget has been exhausted.

Durable state (job hashes, chunk hashes, segment hashes, audit lists) is
never touched.
"""

from __future__ import annotations

import json
import logging
from typing import List

import redis.asyncio as aioredis

from sever.core.contracts import QUEUE_ITEM_SCHEMAS
from sever.core.enums import TERMINAL_JOB_STATUSES
from sever.core.keys import (
    active_jobs_key,
    inflight_key_pattern,
    job_key,
    pipeline_active_jobs_key,
    queue_key,
    recovery_lock_key_pattern,
    worker_key_pattern,
)
from sever.core.stage_worker_base import _MAX_CONTROLLED_RETRY

logger = logging.getLogger(__name__)


async def _scan_and_delete(redis: aioredis.Redis, pattern: str) -> int:
    """Scan for all keys matching *pattern* and delete them in batches."""
    deleted_total = 0
    cursor = 0

    while True:
        cursor, keys = await redis.scan(cursor=cursor, match=pattern, count=200)
        if keys:
            batch: List[str] = [
                k.decode() if isinstance(k, bytes) else k for k in keys
            ]
            deleted = await redis.delete(*batch)
            deleted_total += deleted
        if cursor == 0:
            break

    return deleted_total


async def _clean_terminal_active_jobs(redis: aioredis.Redis) -> int:
    """Remove jobs that are terminal or missing from jobs:active and jobs:pipeline_active.

    On unclean shutdown or crash, jobs that failed or were cancelled may remain in
    the active sets, misleading supervisors and workers.
    """
    # ponytail: sequential SREM per set; batch via lua if active set grows past 10k
    cleaned_total = 0
    for set_name in (active_jobs_key(), pipeline_active_jobs_key()):
        job_ids = await redis.smembers(set_name)
        if not job_ids:
            continue
        to_remove = []
        for raw_id in job_ids:
            jid = raw_id.decode() if isinstance(raw_id, bytes) else raw_id
            st = await redis.hget(job_key(jid), "status")
            status = st.decode() if isinstance(st, bytes) else st
            if status in TERMINAL_JOB_STATUSES or status is None:
                to_remove.append(jid)
        if to_remove:
            removed = await redis.srem(set_name, *to_remove)
            cleaned_total += removed
            logger.info("startup_sanitize: removed %d terminal/stale job(s) from %s", removed, set_name)
    return cleaned_total


async def _drain_stale_queue_items(redis: aioredis.Redis) -> int:
    """Remove queue items whose ``retry_count`` exceeds ``_MAX_CONTROLLED_RETRY``
    or whose parent job is terminal (cancelled/failed/completed) or missing.

    These are zombie items stuck in infinite retry loops or belonging to
    abandoned jobs. Cleaning them at startup prevents workers from picking them
    up again and wasting compute/GPU or throwing errors.
    """
    # ponytail: in-memory status dict cache; TTL cache if queue depth exceeds 50k
    removed_total = 0
    job_status_cache: dict[str, str | None] = {}

    async def _get_status(jid: str) -> str | None:
        if jid not in job_status_cache:
            raw = await redis.hget(job_key(jid), "status")
            job_status_cache[jid] = raw.decode() if isinstance(raw, bytes) else raw
        return job_status_cache[jid]

    for stage in QUEUE_ITEM_SCHEMAS:
        qkey = queue_key(stage)
        raw_items = await redis.lrange(qkey, 0, -1)
        if not raw_items:
            continue
        stage_removed = 0
        for raw in raw_items:
            item_str = raw.decode() if isinstance(raw, bytes) else raw
            try:
                payload = json.loads(item_str)
            except json.JSONDecodeError:
                continue
            try:
                retry_count = int(payload.get("retry_count", 0))
            except (ValueError, TypeError):
                retry_count = 0

            jid = payload.get("job_id")
            is_stale_retry = retry_count > _MAX_CONTROLLED_RETRY
            is_dead_job = False
            if jid:
                st = await _get_status(jid)
                if st in TERMINAL_JOB_STATUSES or st is None:
                    is_dead_job = True

            if is_stale_retry or is_dead_job:
                removed = await redis.lrem(qkey, 0, raw)
                removed_total += removed
                stage_removed += removed
        if stage_removed:
            logger.info(
                "startup_sanitize: drained %d stale/dead item(s) from queue:%s",
                stage_removed, stage,
            )
    return removed_total


async def startup_sanitize(redis: aioredis.Redis) -> dict:
    """Delete all ephemeral Redis keys left over from a previous server run.

    Deletes: ``worker:*``, ``inflight:*``, ``recovery_lock:*``
    Cleans: terminal or missing jobs from ``jobs:active`` and ``jobs:pipeline_active``
    Also drains stale pipeline-stage queue items with excessive retry_count
    or belonging to terminal/missing jobs.

    NEVER touches: valid ``job:*``, ``metrics:*``, ``events:*``

    Returns:
        {"deleted_workers": N, "deleted_inflight": N, "deleted_locks": N,
         "cleaned_terminal_active_jobs": N, "drained_stale_queue_items": N}
    """
    deleted_workers = await _scan_and_delete(redis, worker_key_pattern())
    logger.info("startup_sanitize: deleted %d worker runtime keys", deleted_workers)

    deleted_inflight = await _scan_and_delete(redis, inflight_key_pattern())
    logger.info("startup_sanitize: deleted %d inflight claim keys", deleted_inflight)

    deleted_locks = await _scan_and_delete(redis, recovery_lock_key_pattern())
    logger.info("startup_sanitize: deleted %d recovery lock keys", deleted_locks)

    cleaned_terminal_active_jobs = await _clean_terminal_active_jobs(redis)

    drained_stale_queue_items = await _drain_stale_queue_items(redis)

    return {
        "deleted_workers": deleted_workers,
        "deleted_inflight": deleted_inflight,
        "deleted_locks": deleted_locks,
        "cleaned_terminal_active_jobs": cleaned_terminal_active_jobs,
        "drained_stale_queue_items": drained_stale_queue_items,
    }
