from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

import redis.asyncio as aioredis

from sever.control.reconciler import WorkerControlReconciler
from sever.control.registry import WORKER_TYPE_NAMES, get_worker_type_definition
from sever.control.runtime import WorkerRuntimeManager


HEARTBEAT_STALE_SECONDS = 60
# SCAN examines the full database even for a sparse worker:* match. Use a
# bounded work hint to avoid thousands of network roundtrips on busy databases.
WORKER_SCAN_COUNT = 2000


def decode_hash(raw: dict[Any, Any]) -> dict[str, str]:
    return {
        (k.decode() if isinstance(k, bytes) else k): (v.decode() if isinstance(v, bytes) else v)
        for k, v in raw.items()
    }


def worker_type_from_instance_name(instance_name: str) -> str:
    for worker_name in sorted(WORKER_TYPE_NAMES, key=len, reverse=True):
        if instance_name == worker_name or instance_name.startswith(f"{worker_name}-"):
            return worker_name
    return instance_name


def build_worker_runtime_payload(worker_key: str, data: dict[str, str]) -> dict[str, str | None]:
    instance_name = data.get("name") or worker_key.split(":", 1)[1]
    return {
        "worker_key": worker_key,
        "name": worker_type_from_instance_name(instance_name),
        "runtime_status": data.get("runtime_status", data.get("status", "unknown")),
        "last_heartbeat_at": data.get("last_heartbeat_at") or data.get("last_heartbeat"),
        "queue": data.get("queue"),
        "stage": data.get("stage"),
        "current_job": data.get("current_job"),
        "current_item": data.get("current_item"),
        "item_id": data.get("item_id"),
        "chunk_index": data.get("chunk_index"),
        "segment_index": data.get("segment_index"),
        "claimed_at": data.get("claimed_at"),
        "processed_count": data.get("processed_count"),
    }


async def _read_worker_hashes(redis: aioredis.Redis) -> list[tuple[str, dict[str, str]]]:
    cursor = 0
    all_keys: dict[str, None] = {}

    while True:
        cursor, keys = await redis.scan(cursor, match="worker:*", count=WORKER_SCAN_COUNT)
        for raw_key in keys:
            key = raw_key.decode() if isinstance(raw_key, bytes) else raw_key
            # SCAN may return keys more than once while the database changes.
            all_keys.setdefault(key, None)
        if cursor == 0:
            break

    if not all_keys:
        return []

    pipe = redis.pipeline()
    for key in all_keys:
        pipe.hgetall(key)
    raw_hashes = await pipe.execute()

    return [
        (key, decode_hash(raw))
        for key, raw in zip(all_keys, raw_hashes)
        if raw
    ]


async def read_worker_runtime_payloads(redis: aioredis.Redis) -> list[dict[str, str | None]]:
    return [build_worker_runtime_payload(key, data) for key, data in await _read_worker_hashes(redis)]


def legacy_worker_runtime_list_from_payloads(
    payloads: list[dict[str, str | None]],
) -> list[dict[str, str | None]]:
    return [dict(payload) for payload in payloads]


async def collect_worker_runtime(redis: aioredis.Redis) -> dict[str, list[dict[str, str | None]]]:
    grouped: dict[str, list[dict[str, str | None]]] = {}
    for payload in await read_worker_runtime_payloads(redis):
        worker_name = payload.get("name")
        if not isinstance(worker_name, str):
            worker_name = "unknown"
        grouped.setdefault(worker_name, []).append(payload)
    return grouped


async def collect_worker_health(redis: aioredis.Redis) -> list[dict[str, object]]:
    worker_hashes = await _read_worker_hashes(redis)
    now_ts = datetime.now(tz=timezone.utc)

    worker_health: list[dict[str, object]] = []
    for worker_key, data in worker_hashes:
        last_hb = data.get("last_heartbeat_at") or data.get("last_heartbeat")
        age_seconds = None
        healthy = False
        if last_hb:
            try:
                hb_dt = datetime.fromisoformat(last_hb)
                age_seconds = (now_ts - hb_dt).total_seconds()
                healthy = age_seconds < HEARTBEAT_STALE_SECONDS
            except (ValueError, TypeError):
                healthy = False
        worker_health.append(
            {
                "worker_key": worker_key,
                "runtime_status": data.get("runtime_status", data.get("status", "unknown")),
                "last_heartbeat_at": last_hb,
                "heartbeat_age_seconds": age_seconds,
                "healthy": healthy,
            }
        )
    return worker_health


async def read_worker_control(
    redis: aioredis.Redis,
    worker_name: str,
    runtime_manager: WorkerRuntimeManager | None = None,
) -> dict[str, str]:
    reconciler = WorkerControlReconciler(redis, runtime_manager)
    state = await reconciler.read_control_state(worker_name)
    if state is None:
        return {}
    return {
        "worker_name": state.worker_name,
        "desired_state": state.desired_state,
        "desired_scale": str(state.desired_scale),
        "updated_at": state.updated_at,
    }


async def build_worker_summary_payload(
    redis: aioredis.Redis,
    worker_name: str,
    instances: list[dict[str, str | None]],
    runtime_manager: WorkerRuntimeManager | None = None,
) -> dict[str, object]:
    control = await read_worker_control(redis, worker_name, runtime_manager)
    desired_scale = int(control.get("desired_scale", "0"))
    actual_scale = len(instances)
    if runtime_manager is not None:
        actual_scale = runtime_manager.count_alive(worker_name) or actual_scale
    return {
        "name": worker_name,
        "instances": instances,
        "actual_scale": actual_scale,
        "desired_scale": desired_scale,
        "desired_state": control.get("desired_state", "stopped"),
        "capabilities": {"start": True, "stop": True, "scale": True},
    }


async def list_worker_summaries(
    redis: aioredis.Redis,
    runtime_manager: WorkerRuntimeManager | None = None,
) -> list[dict[str, object]]:
    grouped = await collect_worker_runtime(redis)
    known_names = sorted(set(WORKER_TYPE_NAMES) | set(grouped.keys()))
    items: list[dict[str, object]] = []
    for name in known_names:
        items.append(await build_worker_summary_payload(redis, name, grouped.get(name, []), runtime_manager))
    return items


def build_workers_list_payload(payloads: list[dict[str, object]]) -> dict[str, object]:
    return {"items": [dict(payload) for payload in payloads]}


def workers_list_response_from_payloads(payloads: list[dict[str, object]], response_model: Any) -> object:
    return response_model(**build_workers_list_payload(payloads))


def worker_instances_from_payload(payloads: list[dict[str, str | None]]) -> list[dict[str, str | None]]:
    return [dict(payload) for payload in payloads]


def worker_detail_from_payload(payload: dict[str, object]) -> dict[str, object]:
    return {
        "name": str(payload["name"]),
        "instances": worker_instances_from_payload(payload["instances"]),
        "actual_scale": int(payload["actual_scale"]),
        "desired_scale": int(payload["desired_scale"]),
        "desired_state": str(payload["desired_state"]),
        "capabilities": dict(payload["capabilities"]),
    }


def worker_detail_response_from_payload(payload: dict[str, object], response_model: Any) -> object:
    return response_model(**worker_detail_from_payload(payload))


async def build_worker_detail_payload(
    redis: aioredis.Redis,
    worker_name: str,
    runtime_manager: WorkerRuntimeManager | None = None,
) -> dict[str, object]:
    grouped = await collect_worker_runtime(redis)
    if get_worker_type_definition(worker_name) is None and worker_name not in grouped:
        raise KeyError(worker_name)
    summary = await build_worker_summary_payload(redis, worker_name, grouped.get(worker_name, []), runtime_manager)
    return {
        "name": summary["name"],
        "instances": summary["instances"],
        "actual_scale": summary["actual_scale"],
        "desired_scale": summary["desired_scale"] or 0,
        "desired_state": summary["desired_state"],
        "capabilities": summary["capabilities"],
    }
