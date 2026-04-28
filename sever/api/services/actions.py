from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any

import redis.asyncio as aioredis

from sever.api.services.system import desired_state_for_scale
from sever.control.reconciler import WorkerControlReconciler
from sever.control.registry import WORKER_TYPE_NAMES
from sever.control.runtime import WorkerRuntimeManager
from sever.core.blackboard import BlackboardClient
from sever.core.contracts import QUEUE_ITEM_SCHEMAS, validate_queue_item
from sever.core.enums import JobStatus
from sever.core.events import AuditTrailRecord
from sever.core.keys import audit_key


async def enqueue_manual_retry(
    redis: aioredis.Redis,
    *,
    job_id: str,
    stage: str,
    item_id: str,
    chunk_index: int | None,
    segment_index: int | None,
    reason: str,
) -> dict[str, str]:
    payload: dict[str, Any] = {"job_id": job_id, "item_id": item_id}
    if chunk_index is not None:
        payload["chunk_index"] = chunk_index
    if segment_index is not None:
        payload["segment_index"] = segment_index

    if stage not in QUEUE_ITEM_SCHEMAS:
        raise ValueError(f"Unsupported retry stage: {stage}")
    validate_queue_item(stage, payload)

    now = datetime.now(tz=timezone.utc).isoformat()
    audit_list_key = audit_key(job_id)
    attempt = await redis.llen(audit_list_key)
    record = AuditTrailRecord(
        job_id=job_id,
        stage=stage,
        attempt=attempt,
        decision="requeue_failed",
        reason=reason,
        actor="api_manual_retry",
        ts=now,
    )
    blackboard = BlackboardClient(redis)
    await blackboard.append_audit_record(record)
    await blackboard.enqueue_stage_item(stage, payload)
    return {"status": "queued", "job_id": job_id, "stage": stage}


def manual_retry_response_from_payload(payload: dict[str, str], response_model: type) -> object:
    return response_model(**payload)


async def cancel_job(redis: aioredis.Redis, *, job_id: str) -> dict[str, str]:
    blackboard = BlackboardClient(redis)
    current_status = await blackboard.get_job_status(job_id)
    if current_status is None:
        raise KeyError(job_id)

    if current_status in {
        JobStatus.COMPLETED,
        JobStatus.FAILED,
        JobStatus.CANCELLED,
    }:
        return {"job_id": job_id, "status": current_status.value}

    await blackboard.set_job_status(job_id, current_status, JobStatus.CANCELLED)
    now = datetime.now(tz=timezone.utc).isoformat()
    await blackboard.set_job_fields(job_id, {"updated_at": now})
    return {"job_id": job_id, "status": JobStatus.CANCELLED.value}


async def reconcile_worker_action(
    redis: aioredis.Redis,
    *,
    worker_name: str,
    desired_state: str,
    desired_scale: int,
    runtime_manager: WorkerRuntimeManager | None,
) -> None:
    await WorkerControlReconciler(redis, runtime_manager).write_control_state(
        worker_name,
        desired_state=desired_state,
        desired_scale=desired_scale,
    )
    if runtime_manager is not None:
        await WorkerControlReconciler(redis, runtime_manager).reconcile_once(worker_name)


async def reconcile_system_action(
    redis: aioredis.Redis,
    *,
    action: str,
    runtime_manager: WorkerRuntimeManager,
) -> None:
    desired_scale = 1 if action in {"start", "restart"} else 0
    desired_state = desired_state_for_scale(desired_scale)
    for worker_name in WORKER_TYPE_NAMES:
        await reconcile_worker_action(
            redis,
            worker_name=worker_name,
            desired_state=desired_state,
            desired_scale=desired_scale,
            runtime_manager=runtime_manager,
        )
