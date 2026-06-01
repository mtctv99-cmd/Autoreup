from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Optional

import redis.asyncio as aioredis

from sever.control.registry import (
    WORKER_TYPE_NAMES,
    enforce_singleton_scale,
    get_worker_type_definition,
)
from sever.core.keys import worker_control_key

_ALLOWED_DESIRED_STATES = frozenset({"running", "stopped"})

if TYPE_CHECKING:
    from sever.control.runtime import WorkerRuntimeManager


@dataclass(frozen=True)
class WorkerControlState:
    worker_name: str
    desired_state: str
    desired_scale: int
    updated_at: str


def build_worker_control_fields(
    worker_name: str,
    *,
    desired_state: str,
    desired_scale: int,
    updated_at: str,
) -> dict[str, str]:
    """Build the authoritative control-plane payload for a worker type."""
    desired_state = parse_desired_state(desired_state, worker_name=worker_name)
    desired_scale = parse_desired_scale(desired_scale, worker_name=worker_name)
    return {
        "worker_name": worker_name,
        "desired_state": desired_state,
        "desired_scale": str(desired_scale),
        "updated_at": updated_at,
    }


async def write_worker_control_fields(
    redis: aioredis.Redis,
    worker_name: str,
    *,
    desired_state: str,
    desired_scale: int,
    updated_at: str,
) -> None:
    """Persist desired worker control state through a single helper."""
    await redis.hset(
        worker_control_key(worker_name),
        mapping=build_worker_control_fields(
            worker_name,
            desired_state=desired_state,
            desired_scale=desired_scale,
            updated_at=updated_at,
        ),
    )


def _decode_hash(raw: dict[object, object]) -> dict[str, str]:
    return {
        (key.decode() if isinstance(key, bytes) else str(key)): (
            value.decode() if isinstance(value, bytes) else str(value)
        )
        for key, value in raw.items()
    }


def parse_desired_scale(value: object | None, *, worker_name: str | None = None, default: int = 0) -> int:
    if value is None:
        return default
    if isinstance(value, bool):
        raise ValueError(_desired_scale_error(value, worker_name))
    if isinstance(value, bytes):
        raise ValueError(_desired_scale_error(value, worker_name))
    if isinstance(value, float):
        raise ValueError(_desired_scale_error(value, worker_name))
    try:
        desired_scale = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(_desired_scale_error(value, worker_name)) from exc
    if desired_scale < 0:
        raise ValueError(_desired_scale_error(value, worker_name, reason="must be >= 0"))
    return desired_scale


def _desired_scale_error(value: object, worker_name: str | None, *, reason: str = "must be an integer") -> str:
    if worker_name is None:
        return f"desired_scale {reason}: {value!r}"
    return f"Invalid desired_scale for worker {worker_name}: {value!r} ({reason})"


def parse_desired_state(value: object | None, *, worker_name: str | None = None, default: str = "stopped") -> str:
    if value is None:
        value = default
    if not isinstance(value, str):
        if worker_name is None:
            raise ValueError(f"Invalid desired_state: {value!r}")
        raise ValueError(f"Invalid desired_state for worker {worker_name}: {value!r}")
    desired_state = value.strip().lower()
    if desired_state not in _ALLOWED_DESIRED_STATES:
        if worker_name is None:
            raise ValueError(f"Invalid desired_state: {value!r}")
        raise ValueError(f"Invalid desired_state for worker {worker_name}: {value!r}")
    return desired_state


class WorkerControlReconciler:
    """Own desired worker control-state reads/writes and runtime reconciliation."""

    def __init__(self, redis: aioredis.Redis, runtime_manager: "WorkerRuntimeManager" | None = None) -> None:
        self._redis = redis
        self._runtime_manager = runtime_manager

    async def read_control_state(self, worker_name: str) -> Optional[WorkerControlState]:
        raw = await self._redis.hgetall(worker_control_key(worker_name))
        if not raw:
            return None
        data = _decode_hash(raw)
        return WorkerControlState(
            worker_name=data.get("worker_name", worker_name),
            desired_state=parse_desired_state(data.get("desired_state"), worker_name=worker_name, default="running"),
            desired_scale=parse_desired_scale(data.get("desired_scale"), worker_name=worker_name),
            updated_at=data.get("updated_at", ""),
        )

    async def write_control_state(
        self,
        worker_name: str,
        *,
        desired_state: str,
        desired_scale: int,
    ) -> WorkerControlState:
        if get_worker_type_definition(worker_name) is None:
            raise ValueError(f"Unknown worker type: {worker_name}")
        desired_state = parse_desired_state(desired_state, worker_name=worker_name)
        desired_scale = parse_desired_scale(desired_scale, worker_name=worker_name)
        enforce_singleton_scale(worker_name, desired_scale)
        updated_at = datetime.now(tz=timezone.utc).isoformat()
        await write_worker_control_fields(
            self._redis,
            worker_name,
            desired_state=desired_state,
            desired_scale=desired_scale,
            updated_at=updated_at,
        )
        return WorkerControlState(
            worker_name=worker_name,
            desired_state=desired_state,
            desired_scale=desired_scale,
            updated_at=updated_at,
        )

    async def build_desired_scale_map(self) -> dict[str, int]:
        desired_map: dict[str, int] = {}
        for worker_name in WORKER_TYPE_NAMES:
            state = await self.read_control_state(worker_name)
            if state is None:
                defn = get_worker_type_definition(worker_name)
                desired_scale = defn.default_scale if defn else 1
                state = await self.write_control_state(
                    worker_name,
                    desired_state="running" if desired_scale > 0 else "stopped",
                    desired_scale=desired_scale,
                )
            target_scale = 0 if state.desired_state == "stopped" else state.desired_scale
            # Defense-in-depth: clamp legacy/manually-edited control hashes that
            # carry a desired_scale > 1 for a singleton worker.
            defn = get_worker_type_definition(worker_name)
            if defn is not None and defn.singleton and target_scale > 1:
                target_scale = 1
            desired_map[worker_name] = target_scale
        return desired_map

    async def reconcile_all_control_state(self) -> list[dict[str, int | str]]:
        if self._runtime_manager is None:
            raise RuntimeError("runtime_manager is required for reconciliation")
        return await self._runtime_manager.reconcile_all(await self.build_desired_scale_map())

    async def reconcile_once(self, worker_name: str) -> dict[str, object]:
        state = await self.read_control_state(worker_name)
        if state is None:
            return {"worker_name": worker_name, "status": "no_control_state"}
        if self._runtime_manager is None:
            return {
                "worker_name": worker_name,
                "status": "pending_runtime_reconcile",
                "desired_state": state.desired_state,
                "desired_scale": state.desired_scale,
            }
        target_scale = 0 if state.desired_state == "stopped" else state.desired_scale
        result = await self._runtime_manager.reconcile(worker_name, target_scale)
        return {
            "worker_name": worker_name,
            "status": "reconciled",
            "desired_state": state.desired_state,
            "desired_scale": target_scale,
            "actual_scale": result["actual_scale"],
        }
