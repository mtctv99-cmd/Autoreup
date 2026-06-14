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
from typing import Any, Optional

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
        self._runtime_status: WorkerRuntimeStatus = WorkerRuntimeStatus.IDLE
        self._context: dict[str, str] = {}
        self._processed_count: int = 0

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    async def start(
        self,
        worker_id: str,
        interval: int = 10,
        *,
        stage: str | None = None,
        queue: str | None = None,
        name: str | None = None,
    ) -> None:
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
        self._runtime_status = WorkerRuntimeStatus.IDLE
        self._context = self._base_context(stage=stage, queue=queue, name=name)
        self._task = asyncio.create_task(
            self._renew_loop(), name=f"heartbeat-{worker_id}"
        )
        logger.info(
            "HeartbeatService started for worker %s (interval=%ds)", worker_id, interval
        )

    async def renew_once(self) -> None:
        await self._renew_once()

    async def mark_busy(
        self,
        *,
        stage: str,
        queue: str,
        item: dict[str, Any],
        claimed_at: str,
    ) -> None:
        self._runtime_status = WorkerRuntimeStatus.BUSY
        self._context = self._base_context(stage=stage, queue=queue, name=stage)
        self._context.update(
            {
                "current_job": str(item.get("job_id", "")),
                "current_item": str(item.get("item_id", "")),
                "item_id": str(item.get("item_id", "")),
                "claimed_at": claimed_at,
            }
        )
        if item.get("chunk_index") is not None:
            self._context["chunk_index"] = str(item["chunk_index"])
        if item.get("segment_index") is not None:
            self._context["segment_index"] = str(item["segment_index"])
        await self._renew_once()

    async def mark_idle(self, *, processed: bool = False) -> None:
        if processed:
            self._processed_count += 1
        self._runtime_status = WorkerRuntimeStatus.IDLE
        self._context = {
            key: value
            for key, value in self._context.items()
            if key in {"name", "stage", "queue"}
        }
        self._context.update(
            {
                "current_job": "",
                "current_item": "",
                "item_id": "",
                "chunk_index": "",
                "segment_index": "",
                "claimed_at": "",
            }
        )
        await self._renew_once()

    async def mark_stopping(self) -> None:
        """Mark runtime_status as STOPPING and renew once.

        Call this before :meth:`stop` so the observer sees a clean shutdown
        rather than a silent disappearance.
        """
        self._runtime_status = WorkerRuntimeStatus.STOPPING
        await self._renew_once()
        logger.info(
            "HeartbeatService marked STOPPING for worker %s", self._worker_id
        )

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
        mapping = {
            "runtime_status": self._runtime_status.value,
            "last_heartbeat_at": now_iso,
            "processed_count": str(self._processed_count),
            **self._context,
        }
        try:
            await self._redis.hset(key, mapping=mapping)
            await self._redis.expire(key, self._interval * 6)
            logger.debug("heartbeat renewed for worker %s at %s", self._worker_id, now_iso)
        except Exception:
            logger.exception(
                "HeartbeatService: failed to renew heartbeat for worker %s", self._worker_id
            )

    def _base_context(
        self,
        *,
        stage: str | None = None,
        queue: str | None = None,
        name: str | None = None,
    ) -> dict[str, str]:
        context: dict[str, str] = {}
        if name is not None:
            context["name"] = name
        if stage is not None:
            context["stage"] = stage
        if queue is not None:
            context["queue"] = queue
        return context
