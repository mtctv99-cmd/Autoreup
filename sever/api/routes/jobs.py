"""Job endpoints for the sever API.

Routes:
    POST /jobs              — create a new job
    GET  /jobs/{job_id}     — get full job state
    GET  /jobs/{job_id}/audit — get audit trail
"""

from __future__ import annotations

import logging
from typing import List, Optional

import redis.asyncio as aioredis
from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel

from sever.api.routes.api import _validate_source_url
from sever.api.services.jobs import (
    create_legacy_job_payload,
    legacy_job_audit_response_from_payloads,
    legacy_job_detail_response_from_payload,
    legacy_job_response_from_payload,
    read_legacy_job_audit_payloads,
    read_legacy_job_detail_payload,
)

logger = logging.getLogger(__name__)

router = APIRouter(tags=["jobs"])

# ---------------------------------------------------------------------------
# Request / Response schemas
# ---------------------------------------------------------------------------


class CreateJobRequest(BaseModel):
    source_url: str
    title: Optional[str] = None


class JobResponse(BaseModel):
    job_id: str
    status: str
    created_at: str


class JobDetailResponse(BaseModel):
    job_id: str
    status: str
    source_url: str
    title: Optional[str]
    created_at: str
    updated_at: str
    job_stage_states: dict[str, str]
    chunk_stage_scopes: List[str]
    segment_stage_scopes: List[str]


class AuditTrailResponse(BaseModel):
    job_id: str
    stage: str
    attempt: int
    decision: str
    reason: str
    actor: str
    ts: str
    chunk_index: Optional[int]
    segment_index: Optional[int]


# ---------------------------------------------------------------------------
# Dependency
# ---------------------------------------------------------------------------


async def _get_redis() -> aioredis.Redis:
    """Import lazily to avoid circular imports with app.py."""
    from sever.api.app import get_redis
    return await get_redis()


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------


@router.post("/jobs", response_model=JobResponse, status_code=status.HTTP_201_CREATED)
async def create_job(
    body: CreateJobRequest,
    redis: aioredis.Redis = Depends(_get_redis),
) -> JobResponse:
    """Create a new job and write its initial state to Redis."""
    await _validate_source_url(body.source_url)
    payload = await create_legacy_job_payload(
        redis,
        source_url=body.source_url,
        title=body.title,
    )

    logger.info("job created: job_id=%s source_url=%s", payload["job_id"], body.source_url)
    return legacy_job_response_from_payload(payload, JobResponse)


@router.get("/jobs/{job_id}", response_model=JobDetailResponse)
async def get_job(
    job_id: str,
    redis: aioredis.Redis = Depends(_get_redis),
) -> JobDetailResponse:
    """Return the full state of a job from Redis."""
    try:
        return legacy_job_detail_response_from_payload(
            await read_legacy_job_detail_payload(redis, job_id),
            JobDetailResponse,
        )
    except KeyError:
        raise HTTPException(status_code=404, detail=f"Job {job_id!r} not found") from None


@router.get("/jobs/{job_id}/audit", response_model=List[AuditTrailResponse])
async def get_job_audit(
    job_id: str,
    redis: aioredis.Redis = Depends(_get_redis),
) -> List[AuditTrailResponse]:
    """Return the full audit trail for a job."""
    return legacy_job_audit_response_from_payloads(
        await read_legacy_job_audit_payloads(
            redis,
            job_id,
            on_parse_error=lambda bad_job_id: logger.warning(
                "audit: failed to parse entry for job %s — skipping", bad_job_id
            ),
        ),
        AuditTrailResponse,
    )
