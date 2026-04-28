from __future__ import annotations

import asyncio
from dataclasses import dataclass

import redis.asyncio as aioredis

from sever.control.factory import build_worker_runtime
from sever.control.registry import WORKER_TYPE_NAMES, get_worker_type_definition


@dataclass
class ManagedWorker:
    worker_name: str
    instance_id: str
    runtime: object
    task: asyncio.Task


class WorkerRuntimeManager:
    def __init__(self, redis: aioredis.Redis) -> None:
        self._redis = redis
        self._workers: dict[str, list[ManagedWorker]] = {}

    def list_managed(self, worker_name: str) -> list[ManagedWorker]:
        return list(self._workers.get(worker_name, []))

    async def start_worker(self, worker_name: str) -> ManagedWorker:
        runtime = build_worker_runtime(worker_name, self._redis)
        instance_id = getattr(runtime, "worker_id", f"{worker_name}-service")
        task = asyncio.create_task(runtime.start(), name=f"sv2-{worker_name}-{instance_id}")
        managed = ManagedWorker(worker_name=worker_name, instance_id=instance_id, runtime=runtime, task=task)
        self._workers.setdefault(worker_name, []).append(managed)
        task.add_done_callback(lambda _: self._remove_instance(worker_name, instance_id))
        return managed

    async def stop_one(self, worker_name: str) -> bool:
        managed_list = self._workers.get(worker_name, [])
        if not managed_list:
            return False
        managed = managed_list[-1]
        await managed.runtime.stop()
        managed.task.cancel()
        try:
            await managed.task
        except asyncio.CancelledError:
            pass
        return True

    async def reconcile(self, worker_name: str, desired_scale: int) -> dict[str, int | str]:
        if get_worker_type_definition(worker_name) is None:
            raise ValueError(f"Unknown worker type: {worker_name}")
        current = len(self._workers.get(worker_name, []))
        while current < desired_scale:
            await self.start_worker(worker_name)
            current += 1
        while current > desired_scale:
            stopped = await self.stop_one(worker_name)
            if not stopped:
                break
            current -= 1
        return {"worker_name": worker_name, "actual_scale": current, "desired_scale": desired_scale}

    async def reconcile_all(self, desired_map: dict[str, int]) -> list[dict[str, int | str]]:
        results = []
        for worker_name in WORKER_TYPE_NAMES:
            desired_scale = desired_map.get(worker_name, 0)
            results.append(await self.reconcile(worker_name, desired_scale))
        return results

    async def shutdown(self) -> None:
        for worker_name in list(self._workers.keys()):
            for managed in list(self._workers.get(worker_name, [])):
                await managed.runtime.stop()
                managed.task.cancel()
                try:
                    await managed.task
                except asyncio.CancelledError:
                    pass

    def _remove_instance(self, worker_name: str, instance_id: str) -> None:
        items = self._workers.get(worker_name, [])
        self._workers[worker_name] = [item for item in items if item.instance_id != instance_id]
