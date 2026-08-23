from __future__ import annotations

import asyncio
from typing import Any

import redis.asyncio as aioredis

from sever.api.services.workers import collect_worker_health
from sever.core.keys import metrics_key, latency_key, stage_queue_keys
from sever.core.contracts import PIPELINE_STAGES
from sever.core.metrics import MetricsAdapter


STAGES: list[str] = PIPELINE_STAGES


def decode_hash(raw: dict[Any, Any]) -> dict[str, str]:
    return {
        (k.decode() if isinstance(k, bytes) else k): (v.decode() if isinstance(v, bytes) else v)
        for k, v in raw.items()
    }


async def collect_stage_metrics(redis: aioredis.Redis) -> list[dict[str, object]]:
    metrics_adapter = MetricsAdapter(redis)
    stage_metrics: list[dict[str, object]] = []
    for stage in STAGES:
        raw_metrics = await redis.hgetall(metrics_key(stage))
        metrics_data = decode_hash(raw_metrics)
        # Sum every physical lane so priority siblings count toward depth.
        queue_depth = sum(await asyncio.gather(*(redis.llen(k) for k in stage_queue_keys(stage))))
        # Add latency percentiles
        percentiles = await metrics_adapter.get_stage_latency_percentiles(stage)
        metrics_data["latency_p50"] = str(percentiles["p50"])
        metrics_data["latency_p95"] = str(percentiles["p95"])
        metrics_data["latency_p99"] = str(percentiles["p99"])
        stage_metrics.append({"stage": stage, "queue_depth": queue_depth, "metrics": metrics_data})
    return stage_metrics


async def build_metrics_snapshot(redis: aioredis.Redis) -> dict[str, object]:
    return {
        "stages": await collect_stage_metrics(redis),
        "workers": await collect_worker_health(redis),
    }


async def build_legacy_metrics_payload(redis: aioredis.Redis) -> dict[str, object]:
    payload = await build_metrics_snapshot(redis)
    return {
        "stages": [dict(item) for item in payload["stages"]],
        "workers": [dict(item) for item in payload["workers"]],
    }


def legacy_metrics_response_from_payload(payload: dict[str, object], response_model: type) -> object:
    return response_model(**payload)


async def build_queue_metrics_snapshot(redis: aioredis.Redis) -> dict[str, object]:
    return {"stages": await collect_stage_metrics(redis)}


async def build_worker_metrics_snapshot(redis: aioredis.Redis) -> dict[str, object]:
    return {"workers": await collect_worker_health(redis)}


def build_metrics_response_payload(payload: dict[str, object]) -> dict[str, object]:
    return {
        "stages": [dict(item) for item in payload["stages"]],
        "workers": [dict(item) for item in payload["workers"]],
    }


def metrics_snapshot_response_from_payload(payload: dict[str, object], response_model: type) -> object:
    return response_model(**build_metrics_response_payload(payload))


def build_queue_metrics_response_payload(payload: dict[str, object]) -> dict[str, object]:
    return {"stages": [dict(item) for item in payload["stages"]]}


def queue_metrics_snapshot_response_from_payload(payload: dict[str, object], response_model: type) -> object:
    return response_model(**build_queue_metrics_response_payload(payload))


def build_worker_metrics_response_payload(payload: dict[str, object]) -> dict[str, object]:
    return {"workers": [dict(item) for item in payload["workers"]]}


def worker_metrics_snapshot_response_from_payload(payload: dict[str, object], response_model: type) -> object:
    return response_model(**build_worker_metrics_response_payload(payload))
