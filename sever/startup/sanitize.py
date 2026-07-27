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
from sever.core.keys import inflight_key_pattern, queue_key, recovery_lock_key_pattern, worker_key_pattern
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


async def _drain_stale_queue_items(redis: aioredis.Redis) -> int:
    """Remove queue items whose ``retry_count`` exceeds ``_MAX_CONTROLLED_RETRY``.

    These are zombie items stuck in infinite retry loops that the RecoveryWorker
    could not keep up with.  Cleaning them at startup prevents workers from
    picking them up again and filling logs with repeated error messages.
    """
    removed_total = 0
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
            if retry_count > _MAX_CONTROLLED_RETRY:
                removed = await redis.lrem(qkey, 0, raw)
                removed_total += removed
                stage_removed += removed
        if stage_removed:
            logger.info(
                "startup_sanitize: drained %d stale item(s) from queue:%s",
                stage_removed, stage,
            )
    return removed_total


async def startup_sanitize(redis: aioredis.Redis) -> dict:
    """Delete all ephemeral Redis keys left over from a previous server run.

    Deletes: ``worker:*``, ``inflight:*``, ``recovery_lock:*``
    Also drains stale pipeline-stage queue items with excessive retry_count.

    NEVER touches: ``job:*``, ``metrics:*``, ``events:*``

    Returns:
        {"deleted_workers": N, "deleted_inflight": N, "deleted_locks": N,
         "drained_stale_queue_items": N}
    """
    deleted_workers = await _scan_and_delete(redis, worker_key_pattern())
    logger.info("startup_sanitize: deleted %d worker runtime keys", deleted_workers)

    deleted_inflight = await _scan_and_delete(redis, inflight_key_pattern())
    logger.info("startup_sanitize: deleted %d inflight claim keys", deleted_inflight)

    deleted_locks = await _scan_and_delete(redis, recovery_lock_key_pattern())
    logger.info("startup_sanitize: deleted %d recovery lock keys", deleted_locks)

    drained_stale_queue_items = await _drain_stale_queue_items(redis)

    return {
        "deleted_workers": deleted_workers,
        "deleted_inflight": deleted_inflight,
        "deleted_locks": deleted_locks,
        "drained_stale_queue_items": drained_stale_queue_items,
    }
