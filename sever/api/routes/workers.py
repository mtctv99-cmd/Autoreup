"""Worker control endpoints for the sever API.

Routes:
    GET  /workers                    — list all worker runtime statuses
    POST /jobs/{job_id}/retry        — manual retry for a specific stage item
"""

from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional

import redis.asyncio as aioredis
from fastapi import APIRouter, Depends
from pydantic import BaseModel

from sever.api.services.actions import enqueue_manual_retry, manual_retry_response_from_payload
from sever.api.services.workers import legacy_worker_runtime_list_from_payloads, read_worker_runtime_payloads

logger = logging.getLogger(__name__)

router = APIRouter(tags=["workers"])


# ---------------------------------------------------------------------------
# Request / Response schemas
# ---------------------------------------------------------------------------


class RetryRequest(BaseModel):
    stage: str
    item_id: str
    chunk_index: Optional[int] = None
    segment_index: Optional[int] = None
    reason: str = "manual retry"


class RetryResponse(BaseModel):
    status: str
    job_id: str
    stage: str


# ---------------------------------------------------------------------------
# Dependency
# ---------------------------------------------------------------------------


async def _get_redis() -> aioredis.Redis:
    from sever.api.app import get_redis
    return await get_redis()


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------


@router.get("/workers", response_model=List[Dict[str, Any]])
async def list_workers(
    redis: aioredis.Redis = Depends(_get_redis),
) -> List[Dict[str, Any]]:
    """List worker runtime statuses via the shared runtime-state query service."""
    return legacy_worker_runtime_list_from_payloads(await read_worker_runtime_payloads(redis))


@router.post("/jobs/{job_id}/retry", response_model=RetryResponse)
async def manual_retry(
    job_id: str,
    body: RetryRequest,
    redis: aioredis.Redis = Depends(_get_redis),
) -> RetryResponse:
    """Manually retry a stage item via the shared operational action path."""
    result = await enqueue_manual_retry(
        redis,
        job_id=job_id,
        stage=body.stage,
        item_id=body.item_id,
        chunk_index=body.chunk_index,
        segment_index=body.segment_index,
        reason=body.reason,
    )
    logger.info(
        "manual retry: job_id=%s stage=%s item_id=%s reason=%s",
        job_id, body.stage, body.item_id, body.reason,
    )
    return manual_retry_response_from_payload(result, RetryResponse)
