from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import redis.asyncio as aioredis

from sever.control.process_manager import ManagedProcess, ProcessWorkerManager

if TYPE_CHECKING:
    from sever.control.registry import WORKER_TYPE_NAMES

logger = logging.getLogger(__name__)


@dataclass
class ManagedWorker:
    worker_name: str
    instance_id: str
    pid: int
    log_path: str


class WorkerRuntimeManager:
    """Manage worker lifecycles via separate OS processes.

    Delegates process spawning, monitoring, and termination to
    :class:`ProcessWorkerManager`.  Each worker type runs as one or more
    independent subprocesses, eliminating GIL contention between workers.
    """

    def __init__(self, redis: aioredis.Redis, *, redis_url: str | None = None) -> None:
        self._redis = redis
        self._process_manager = ProcessWorkerManager(redis_url=redis_url)
        self._workers: dict[str, list[ManagedWorker]] = {}

    def _to_managed_worker(self, mp: ManagedProcess) -> ManagedWorker:
        return ManagedWorker(
            worker_name=mp.worker_name,
            instance_id=mp.instance_id,
            pid=mp.process.pid,
            log_path=mp.log_path,
        )

    def list_managed(self, worker_name: str) -> list[ManagedWorker]:
        return [
            self._to_managed_worker(mp)
            for mp in self._process_manager.list_managed(worker_name)
        ]

    async def start_worker(self, worker_name: str) -> ManagedWorker:
        mp = self._process_manager.start_worker(worker_name)
        return self._to_managed_worker(mp)

    async def stop_one(self, worker_name: str) -> bool:
        return self._process_manager.stop_one(worker_name)

    async def reconcile(self, worker_name: str, desired_scale: int) -> dict[str, int | str]:
        return self._process_manager.reconcile(worker_name, desired_scale)

    async def reconcile_all(self, desired_map: dict[str, int]) -> list[dict[str, int | str]]:
        return self._process_manager.reconcile_all(desired_map)

    async def shutdown(self) -> None:
        self._process_manager.shutdown()

    def count_alive(self, worker_name: str) -> int:
        return self._process_manager.count_alive(worker_name)