"""MetricsAdapter — writes stage metrics to Redis Hash ``metrics:{stage}``.

Provides a focused API for Stage Workers to record duration, errors, and queue
depth without coupling workers to a specific metrics backend.  All data is
stored in Redis so the PipelineObserverWorker and the ``/metrics`` API endpoint
can read it directly.

Usage::

    import redis.asyncio as aioredis
    from sever.core.metrics import MetricsAdapter

    redis_client = aioredis.from_url("redis://localhost:6379")
    metrics = MetricsAdapter(redis_client)

    await metrics.record_stage_duration("translate", 1234.5)
    await metrics.record_stage_error("translate", "timeout")
    await metrics.record_queue_depth("translate", 42)
"""

from __future__ import annotations

import logging

import redis.asyncio as aioredis

from sever.core.keys import metrics_key

logger = logging.getLogger(__name__)


class MetricsAdapter:
    """Writes stage metrics to Redis Hash ``metrics:{stage}``.

    All counters are cumulative and stored as Redis hash fields so they survive
    process restarts.  The ``/metrics`` API endpoint reads these hashes directly.

    Args:
        redis: An already-connected ``redis.asyncio.Redis`` instance.
    """

    def __init__(self, redis: aioredis.Redis) -> None:
        self._redis = redis

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    async def record_stage_duration(self, stage: str, duration_ms: float) -> None:
        """Accumulate *duration_ms* into the ``total_duration_ms`` counter for *stage*.

        Uses ``HINCRBYFLOAT`` so the field is created with value 0 if absent.

        Args:
            stage: Pipeline stage name, e.g. ``"translate"``.
            duration_ms: Processing duration in milliseconds to add.
        """
        key = metrics_key(stage)
        await self._redis.hincrbyfloat(key, "total_duration_ms", duration_ms)
        logger.debug(
            "metrics: stage=%s total_duration_ms += %.2f", stage, duration_ms
        )

    async def record_stage_error(self, stage: str, error_code: str) -> None:
        """Increment the error counter for *(stage, error_code)* by 1.

        The field name is ``error:{error_code}`` so different error types are
        tracked separately.  Uses ``HINCRBY`` so the field is created with
        value 0 if absent.

        Args:
            stage: Pipeline stage name.
            error_code: Short error identifier, e.g. ``"timeout"`` or
                ``"validation_failed"``.
        """
        key = metrics_key(stage)
        field = f"error:{error_code}"
        await self._redis.hincrby(key, field, 1)
        logger.debug("metrics: stage=%s %s += 1", stage, field)

    async def record_queue_depth(self, stage: str, depth: int) -> None:
        """Set the current queue depth for *stage*.

        This is a point-in-time snapshot (``HSET``), not a cumulative counter.

        Args:
            stage: Pipeline stage name.
            depth: Current number of items waiting in the stage queue.
        """
        key = metrics_key(stage)
        await self._redis.hset(key, "queue_depth", depth)
        logger.debug("metrics: stage=%s queue_depth=%d", stage, depth)
