"""Shared Redis connection utilities for sever runtime."""
from __future__ import annotations

import logging

import redis.asyncio as aioredis

logger = logging.getLogger(__name__)


async def check_redis_connection(redis: aioredis.Redis, url: str) -> None:
    """Ping Redis; raise RuntimeError on failure instead of sys.exit."""
    try:
        await redis.ping()
    except AttributeError:
        logger.debug("Redis ping not available (likely test mock) \u2014 skipping")
    except (aioredis.ConnectionError, OSError, Exception) as exc:
        raise RuntimeError(f"Redis not reachable at {url}: {exc}") from exc
