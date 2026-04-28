"""startup_sanitize — delete ephemeral Redis state on server startup.

Removes stale worker heartbeat keys, inflight claim keys, and recovery lock
keys left over from a previous run.  Durable state (job hashes, chunk hashes,
segment hashes, audit lists) is never touched.
"""

from __future__ import annotations

import logging
from typing import List

import redis.asyncio as aioredis

from sever.core.keys import inflight_key_pattern, recovery_lock_key_pattern, worker_key_pattern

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


async def startup_sanitize(redis: aioredis.Redis) -> dict:
    """Delete all ephemeral Redis keys left over from a previous server run.

    Deletes: ``worker:*``, ``inflight:*``, ``recovery_lock:*``
    NEVER touches: ``job:*``, ``queue:*``, ``metrics:*``, ``events:*``

    Returns:
        {"deleted_workers": N, "deleted_inflight": N, "deleted_locks": N}
    """
    deleted_workers = await _scan_and_delete(redis, worker_key_pattern())
    logger.info("startup_sanitize: deleted %d worker runtime keys", deleted_workers)

    deleted_inflight = await _scan_and_delete(redis, inflight_key_pattern())
    logger.info("startup_sanitize: deleted %d inflight claim keys", deleted_inflight)

    deleted_locks = await _scan_and_delete(redis, recovery_lock_key_pattern())
    logger.info("startup_sanitize: deleted %d recovery lock keys", deleted_locks)

    return {
        "deleted_workers": deleted_workers,
        "deleted_inflight": deleted_inflight,
        "deleted_locks": deleted_locks,
    }
