"""HeartbeatService — background asyncio task that keeps worker heartbeats alive.

Writes ``runtime_status`` and ``last_heartbeat_at`` to ``worker:{worker_id}``
every *interval* seconds so that the PipelineObserverWorker can detect dead
workers by checking whether the timestamp is stale.

Usage::

    import redis.asyncio as aioredis
    from sever.core.heartbeat import HeartbeatService

    redis_client = aioredis.from_url("redis://localhost:6379")
    hb = HeartbeatService(redis_client)

    await hb.start("translate-worker-1", interval=10)
    # … worker processes items …
    await hb.stop()
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from typing import Optional

import redis.asyncio as aioredis

from sever.core.enums import WorkerRuntimeStatus
from sever.core.keys import worker_key

logger = logging.getLogger(__name__)


class HeartbeatService:
    """Manages a background asyncio task that periodically renews a worker heartbeat.

    The heartbeat is stored as a Redis Hash at ``worker:{worker_id}`` with the
    fields ``runtime_status`` and ``last_heartbeat_at`` (ISO 8601 UTC).

    Args:
        redis: An already-connected ``redis.asyncio.Redis`` instance.
    """

    def __init__(self, redis: aioredis.Redis) -> None:
        self._redis = redis
        self._task: Optional[asyncio.Task] = None
        self._worker_id: Optional[str] = None
        self._interval: int = 10

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    async def start(self, worker_id: str, interval: int = 10) -> None:
        """Start the background heartbeat renewal loop.

        If a loop is already running it is stopped first before starting a new
        one.

        Args:
            worker_id: Unique identifier for this worker process.
            interval: Seconds between each heartbeat renewal.  Defaults to 10.
        """
        if self._task is not None and not self._task.done():
            logger.warning(
                "HeartbeatService.start called while already running for %s — stopping first",
                self._worker_id,
            )
            await self.stop()

        self._worker_id = worker_id
        self._interval = interval
        self._task = asyncio.create_task(
            self._renew_loop(), name=f"heartbeat-{worker_id}"
        )
        logger.info(
            "HeartbeatService started for worker %s (interval=%ds)", worker_id, interval
        )

    async def renew_once(self) -> None:
        await self._renew_once()

    async def stop(self) -> None:
        """Cancel the background heartbeat task and wait for it to finish."""
        if self._task is None or self._task.done():
            return

        self._task.cancel()
        try:
            await self._task
        except asyncio.CancelledError:
            pass

        logger.info("HeartbeatService stopped for worker %s", self._worker_id)
        self._task = None

    # ------------------------------------------------------------------
    # Internal loop
    # ------------------------------------------------------------------

    async def _renew_loop(self) -> None:
        """Async loop that writes heartbeat fields to Redis every *interval* seconds.

        Runs until cancelled by :meth:`stop`.
        """
        while True:
            await self._renew_once()
            await asyncio.sleep(self._interval)

    async def _renew_once(self) -> None:
        """Write a single heartbeat update to Redis."""
        if self._worker_id is None:
            return

        now_iso = datetime.now(tz=timezone.utc).isoformat()
        key = worker_key(self._worker_id)
        try:
            await self._redis.hset(
                key,
                mapping={
                    "runtime_status": WorkerRuntimeStatus.BUSY.value,
                    "last_heartbeat_at": now_iso,
                },
            )
            logger.debug("heartbeat renewed for worker %s at %s", self._worker_id, now_iso)
        except Exception:
            logger.exception(
                "HeartbeatService: failed to renew heartbeat for worker %s", self._worker_id
            )
