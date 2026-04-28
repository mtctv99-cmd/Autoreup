"""Metrics endpoint for the sever API.

Routes:
    GET /metrics — return pipeline metrics (stage metrics, queue depths, worker health)
"""

from __future__ import annotations

import logging
from typing import Dict, List, Optional

import redis.asyncio as aioredis
from fastapi import APIRouter, Depends
from pydantic import BaseModel

from sever.api.services.metrics import build_legacy_metrics_payload, legacy_metrics_response_from_payload

logger = logging.getLogger(__name__)

router = APIRouter(tags=["metrics"])

# ---------------------------------------------------------------------------
# Response schemas
# ---------------------------------------------------------------------------


class StageMetrics(BaseModel):
    stage: str
    queue_depth: int
    metrics: Dict[str, str]


class WorkerHealth(BaseModel):
    worker_key: str
    runtime_status: str
    last_heartbeat_at: Optional[str]
    heartbeat_age_seconds: Optional[float]
    healthy: bool


class MetricsResponse(BaseModel):
    stages: List[StageMetrics]
    workers: List[WorkerHealth]


# ---------------------------------------------------------------------------
# Dependency
# ---------------------------------------------------------------------------


async def _get_redis() -> aioredis.Redis:
    from sever.api.app import get_redis
    return await get_redis()


# ---------------------------------------------------------------------------
# Endpoint
# ---------------------------------------------------------------------------


@router.get("/metrics", response_model=MetricsResponse)
async def get_metrics(
    redis: aioredis.Redis = Depends(_get_redis),
) -> MetricsResponse:
    """Return pipeline metrics: stage metrics hashes, queue depths, and worker health."""
    return legacy_metrics_response_from_payload(await build_legacy_metrics_payload(redis), MetricsResponse)
