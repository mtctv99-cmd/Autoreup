from __future__ import annotations

from typing import TYPE_CHECKING

import redis.asyncio as aioredis
from fastapi import HTTPException

from sever.control.registry import (
    SingletonScaleViolation,
    get_worker_type_definition,
    is_singleton_worker,
)
from sever.api.services.workers import build_worker_detail_payload, read_worker_control

if TYPE_CHECKING:
    from sever.control.runtime import WorkerRuntimeManager


SYSTEM_CAPABILITIES: dict[str, bool] = {
    "jobs": True,
    "workers": True,
    "metrics": True,
    "settings": True,
    "profiles": True,
    "logs": True,
    "worker_scale": True,
    "worker_runtime_reconcile": True,
    "job_cancel": True,
    "job_retry": True,
    "system_control": True,
}


async def build_system_status_payload(redis: aioredis.Redis) -> dict[str, object]:
    redis_connected = True
    try:
        await redis.ping()
    except Exception:
        redis_connected = False

    return {
        "service": "sever",
        "api_version": "v2",
        "redis_connected": redis_connected,
        "capabilities": build_system_capabilities_payload(),
    }


def system_status_response_from_payload(payload: dict[str, object], response_model: type) -> object:
    return response_model(**payload)


def build_system_capabilities_payload() -> dict[str, bool]:
    return dict(SYSTEM_CAPABILITIES)


def build_system_control_response(action: str, message: str) -> dict[str, str]:
    return {"action": action, "status": "accepted", "message": message}


def build_missing_worker_error(worker_name: str) -> HTTPException:
    return HTTPException(status_code=404, detail=f"Worker {worker_name!r} not found")


def build_invalid_scale_error() -> HTTPException:
    return HTTPException(status_code=400, detail="desired_scale must be >= 0")


def build_singleton_scale_error(worker_name: str, desired_scale: int) -> HTTPException:
    return HTTPException(
        status_code=400,
        detail=(
            f"Worker {worker_name!r} is a singleton and may only run as 0 or 1 "
            f"instance (got desired_scale={desired_scale})."
        ),
    )


def build_unsupported_system_action_error(action: str) -> HTTPException:
    return HTTPException(status_code=404, detail=f"Unsupported system control action: {action}")


def ensure_known_worker(worker_name: str) -> None:
    if get_worker_type_definition(worker_name) is None:
        raise KeyError(worker_name)


def ensure_supported_system_action(action: str) -> None:
    if action not in {"start", "stop", "restart"}:
        raise ValueError(action)


def desired_scale_for_start(control: dict[str, str]) -> int:
    return max(1, int(control.get("desired_scale", "0")))


def desired_state_for_scale(desired_scale: int) -> str:
    return "running" if desired_scale > 0 else "stopped"


def worker_start_target(control: dict[str, str], worker_name: str | None = None) -> tuple[str, int]:
    desired_scale = desired_scale_for_start(control)
    # Honour singleton invariant on start path even if the control hash carries
    # a stale desired_scale > 1 from before the constraint existed.
    if worker_name is not None and is_singleton_worker(worker_name) and desired_scale > 1:
        desired_scale = 1
    return desired_state_for_scale(desired_scale), desired_scale


def worker_stop_target() -> tuple[str, int]:
    return "stopped", 0


def worker_scale_target(desired_scale: int) -> tuple[str, int]:
    return desired_state_for_scale(desired_scale), desired_scale


async def get_worker_detail_payload(
    worker_name: str,
    redis: aioredis.Redis,
    runtime_manager: WorkerRuntimeManager | None,
) -> dict[str, object]:
    return await build_worker_detail_payload(redis, worker_name, runtime_manager)


async def get_worker_detail_payload_or_error(
    worker_name: str,
    redis: aioredis.Redis,
    runtime_manager: WorkerRuntimeManager | None,
) -> dict[str, object]:
    try:
        return await get_worker_detail_payload(worker_name, redis, runtime_manager)
    except KeyError:
        raise build_missing_worker_error(worker_name) from None


async def reconcile_worker_and_fetch_detail_payload(
    worker_name: str,
    *,
    redis: aioredis.Redis,
    runtime_manager: WorkerRuntimeManager | None,
    desired_state: str,
    desired_scale: int,
) -> dict[str, object]:
    from sever.api.services.actions import reconcile_worker_action

    await reconcile_worker_action(
        redis,
        worker_name=worker_name,
        desired_state=desired_state,
        desired_scale=desired_scale,
        runtime_manager=runtime_manager,
    )
    return await get_worker_detail_payload(worker_name, redis, runtime_manager)


async def build_worker_start_detail_payload(
    worker_name: str,
    redis: aioredis.Redis,
    runtime_manager: WorkerRuntimeManager | None,
) -> dict[str, object]:
    ensure_known_worker(worker_name)
    desired_state, desired_scale = worker_start_target(
        await read_worker_control(redis, worker_name, runtime_manager),
        worker_name=worker_name,
    )
    return await reconcile_worker_and_fetch_detail_payload(
        worker_name,
        redis=redis,
        runtime_manager=runtime_manager,
        desired_state=desired_state,
        desired_scale=desired_scale,
    )


async def build_worker_start_detail_payload_or_error(
    worker_name: str,
    redis: aioredis.Redis,
    runtime_manager: WorkerRuntimeManager | None,
) -> dict[str, object]:
    try:
        return await build_worker_start_detail_payload(worker_name, redis, runtime_manager)
    except KeyError:
        raise build_missing_worker_error(worker_name) from None


async def build_worker_stop_detail_payload(
    worker_name: str,
    redis: aioredis.Redis,
    runtime_manager: WorkerRuntimeManager | None,
) -> dict[str, object]:
    ensure_known_worker(worker_name)
    desired_state, desired_scale = worker_stop_target()
    return await reconcile_worker_and_fetch_detail_payload(
        worker_name,
        redis=redis,
        runtime_manager=runtime_manager,
        desired_state=desired_state,
        desired_scale=desired_scale,
    )


async def build_worker_stop_detail_payload_or_error(
    worker_name: str,
    redis: aioredis.Redis,
    runtime_manager: WorkerRuntimeManager | None,
) -> dict[str, object]:
    try:
        return await build_worker_stop_detail_payload(worker_name, redis, runtime_manager)
    except KeyError:
        raise build_missing_worker_error(worker_name) from None


async def build_worker_scale_detail_payload(
    worker_name: str,
    desired_scale: int,
    redis: aioredis.Redis,
    runtime_manager: WorkerRuntimeManager | None,
) -> dict[str, object]:
    ensure_known_worker(worker_name)
    if desired_scale < 0:
        raise ValueError("desired_scale must be >= 0")
    if is_singleton_worker(worker_name) and desired_scale > 1:
        raise SingletonScaleViolation(worker_name, desired_scale)
    desired_state, desired_scale = worker_scale_target(desired_scale)
    return await reconcile_worker_and_fetch_detail_payload(
        worker_name,
        redis=redis,
        runtime_manager=runtime_manager,
        desired_state=desired_state,
        desired_scale=desired_scale,
    )


async def build_worker_scale_detail_payload_or_error(
    worker_name: str,
    desired_scale: int,
    redis: aioredis.Redis,
    runtime_manager: WorkerRuntimeManager | None,
) -> dict[str, object]:
    try:
        return await build_worker_scale_detail_payload(worker_name, desired_scale, redis, runtime_manager)
    except KeyError:
        raise build_missing_worker_error(worker_name) from None
    except SingletonScaleViolation as exc:
        raise build_singleton_scale_error(exc.worker_name, exc.desired_scale) from None
    except ValueError:
        raise build_invalid_scale_error() from None


async def build_system_control_response_payload(
    action: str,
    redis: aioredis.Redis,
    runtime_manager: WorkerRuntimeManager | None,
) -> dict[str, str]:
    ensure_supported_system_action(action)

    if runtime_manager is None:
        return build_system_control_response(action, "runtime manager unavailable")

    from sever.api.services.actions import reconcile_system_action

    await reconcile_system_action(redis, action=action, runtime_manager=runtime_manager)
    return build_system_control_response(action, f"system {action} requested")


def system_control_response_from_payload(payload: dict[str, object], response_model: type) -> object:
    return response_model(**payload)


async def build_system_control_response_payload_or_error(
    action: str,
    redis: aioredis.Redis,
    runtime_manager: WorkerRuntimeManager | None,
) -> dict[str, str]:
    try:
        return await build_system_control_response_payload(action, redis, runtime_manager)
    except ValueError:
        raise build_unsupported_system_action_error(action) from None
