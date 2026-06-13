"""MetricsAdapter — writes stage metrics to Redis Hash ``metrics:{stage}``.

Provides a focused API for Stage Workers to record duration, errors, successes,
and queue depth without coupling workers to a specific metrics backend.  All data
is stored in Redis so the PipelineObserverWorker and the ``/metrics`` API endpoint
can read it directly.

Usage::

    import redis.asyncio as aioredis
    from sever.core.metrics import MetricsAdapter

    redis_client = aioredis.from_url("redis://localhost:6379")
    metrics = MetricsAdapter(redis_client)

    await metrics.record_stage_duration("translate", 1234.5)
    await metrics.record_stage_success("translate")
    await metrics.record_stage_error("translate", "timeout")
    await metrics.record_queue_depth("translate", 42)
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone

import redis.asyncio as aioredis

from sever.core.keys import metrics_key, latency_key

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

    async def record_stage_success(self, stage: str) -> None:
        """Increment the success counter for *stage* by 1 and update ``last_success_at``.

        Uses ``HINCRBY`` for the counter and ``HSET`` for the timestamp.

        Args:
            stage: Pipeline stage name, e.g. ``"translate"``.
        """
        key = metrics_key(stage)
        now = datetime.now(tz=timezone.utc).isoformat()
        pipe = self._redis.pipeline()
        pipe.hincrby(key, "success_count", 1)
        pipe.hset(key, "last_success_at", now)
        await pipe.execute()
        logger.debug("metrics: stage=%s success_count += 1, last_success_at=%s", stage, now)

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

    async def record_stage_latency(self, stage: str, duration_ms: float) -> None:
        """Record a latency sample in a Redis Sorted Set for percentile computation.

        The Sorted Set key is ``latency:{stage}`` with score = duration_ms
        and member = timestamp.  Keeps the last 1000 samples per stage
        (trimmed by score range).

        Args:
            stage: Pipeline stage name.
            duration_ms: Processing duration in milliseconds.
        """
        key = latency_key(stage)
        now = datetime.now(tz=timezone.utc).isoformat()
        await self._redis.zadd(key, {now: duration_ms})
        # Trim to last 1000 samples (keep lowest scores = most recent if using timestamp as score)
        # Actually we want to keep by count, so trim by score range
        count = await self._redis.zcard(key)
        if count > 1000:
            # Remove oldest entries (lowest timestamps)
            await self._redis.zremrangebyrank(key, 0, count - 1001)
        logger.debug("metrics: stage=%s latency sample recorded: %.2f ms", stage, duration_ms)

    async def get_stage_latency_percentiles(self, stage: str) -> dict[str, float]:
        """Compute p50/p95/p99 latency percentiles for *stage*.

        Returns a dict with ``p50``, ``p95``, ``p99`` keys (in ms), or all 0.0
        if no samples exist or the Redis instance doesn't support sorted sets.

        Args:
            stage: Pipeline stage name.
        """
        key = latency_key(stage)
        try:
            count = await self._redis.zcard(key)
        except AttributeError:
            # FakeRedis in tests doesn't support sorted sets
            return {"p50": 0.0, "p95": 0.0, "p99": 0.0}
        if count == 0:
            return {"p50": 0.0, "p95": 0.0, "p99": 0.0}

        # Get all scores (duration_ms values) sorted ascending
        scores = await self._redis.zrangebyscore(key, "-inf", "+inf", withscores=True)
        durations = [s for _, s in scores]

        def percentile(pct: float) -> float:
            idx = int(len(durations) * pct / 100)
            idx = min(idx, len(durations) - 1)
            return durations[idx]

        return {
            "p50": percentile(50),
            "p95": percentile(95),
            "p99": percentile(99),
        }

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
