from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any

import redis.asyncio as aioredis

logger = logging.getLogger(__name__)

from sever.api.services.system import desired_state_for_scale
from sever.control.reconciler import WorkerControlReconciler
from sever.control.registry import WORKER_TYPE_NAMES
from sever.control.runtime import WorkerRuntimeManager
from sever.core.blackboard import BlackboardClient
from sever.core.contracts import QUEUE_ITEM_SCHEMAS, validate_queue_item
from sever.core.enums import JobStatus, StageState
from sever.core.events import AuditTrailRecord
from sever.core.keys import audit_key
from sever.core.stage_readiness import build_queue_payload_for_stage, check_stage_readiness, choose_artifact_resume_target


async def enqueue_manual_retry(
    redis: aioredis.Redis,
    *,
    job_id: str,
    stage: str | None = None,
    item_id: str | None = None,
    chunk_index: int | None = None,
    segment_index: int | None = None,
    reason: str = "manual retry",
) -> dict[str, str]:
    blackboard = BlackboardClient(redis)
    # If stage or item_id is missing, auto-detect the failed stage
    if not stage:
        job_data = await blackboard.get_job_fields(job_id)
        if not job_data:
            raise KeyError(job_id)
        # Search pipeline stages for failed state
        from sever.core.contracts import PIPELINE_STAGES
        for st in PIPELINE_STAGES:
            st_val = job_data.get(f"{st}_state", "")
            if st_val in {"failed", "error", "interrupted"}:
                stage = st
                break
            if st in {"final_concat", "publish"}:
                stage = next((f"{st}:{key.split(':', 1)[1]}"
                              for key, value in sorted(job_data.items())
                              if key.startswith(f"{st}_state:")
                              and value in {"failed", "error", "interrupted"}), None)
                if stage:
                    break
        if not stage:
            # Preserve the terminal lane when retrying a multilingual final.
            stage = job_data.get("recovery_terminal_stage") or "download"

    if not item_id:
        item_id = job_id

    stage, _, stage_language = stage.partition(":")
    language = stage_language or "vi"
    if stage in {"final_concat", "publish"} and not stage_language:
        for prefix in (f"{job_id}:", f"job:{job_id}:"):
            if item_id.startswith(prefix):
                language = item_id[len(prefix):]
                break
    if stage not in QUEUE_ITEM_SCHEMAS or (stage_language and stage not in {"final_concat", "publish"}):
        raise ValueError(f"Unsupported retry stage: {stage}")
    requested_payload: dict[str, Any] = {"job_id": job_id, "item_id": item_id}
    if chunk_index is not None:
        requested_payload["chunk_index"] = chunk_index
    if segment_index is not None:
        requested_payload["segment_index"] = segment_index
    if "language" in QUEUE_ITEM_SCHEMAS[stage].required_fields:
        requested_payload["language"] = language
    validate_queue_item(stage, requested_payload)

    if stage == "translate":
        fields = await blackboard.get_job_fields(job_id)
        provider_code = fields.get("error_code", "")
        if provider_code in {"TranslationProviderReview", "TranslationProviderWait", "TranslationProviderProbeQueued"}:
            if not (await check_stage_readiness(blackboard, job_id, stage)).ready:
                return {"status": "blocked", "job_id": job_id, "stage": stage}
            state = fields.get("translate_state")
            if state not in {StageState.FAILED.value, StageState.RETRY_SCHEDULED.value}:
                return {"status": "busy", "job_id": job_id, "stage": stage}
            payload = build_queue_payload_for_stage(stage, job_id=job_id, item_id=f"{job_id}:translate")
            applied = await blackboard.schedule_stage_recovery(
                job_id, stage, StageState(state), payload=payload, automatic_parent=True,
                expected_fields={key: fields.get(key, "") for key in (
                    "error_code", "translation_retry_at", "revision:translate",
                )},
                clear_fields=("error_code", "error_message", "translation_retry_at",
                              "translation_wait_started_at", "translation_provider_probes"),
            )
            if not applied:
                return {"status": "busy", "job_id": job_id, "stage": stage}
            await blackboard.append_audit_record(AuditTrailRecord(
                job_id=job_id, stage=stage, attempt=await redis.llen(audit_key(job_id)),
                decision="requeue_failed", reason=reason, actor="api_manual_retry",
                ts=datetime.now(tz=timezone.utc).isoformat(),
            ))
            return {"status": "queued", "job_id": job_id, "stage": stage}

    target = await choose_artifact_resume_target(
        redis,
        job_id=job_id,
        current_stage=stage,
        chunk_index=chunk_index,
        segment_index=segment_index,
        requested_stage=stage,
        **({"language": language, "require_final_done_for_publish": True}
           if stage in {"final_concat", "publish"} else {}),
    )
    payload = build_queue_payload_for_stage(
        target.stage,
        job_id=job_id,
        chunk_index=chunk_index,
        segment_index=segment_index,
        item_id=item_id if target.stage == stage else None,
    )
    final_target = target.stage in {"final_concat", "publish"}
    effective_stage = target.stage
    if final_target:
        effective_stage = f"{target.stage}:{language}"
        payload = {"job_id": job_id, "item_id": f"{job_id}:{language}", "language": language}
        validate_queue_item(target.stage, payload)
    audit_reason = reason
    if target.stage != stage:
        audit_reason = f"{reason}; requested={stage}; artifact_target={target.stage}; {target.reason}"

    now = datetime.now(tz=timezone.utc).isoformat()
    audit_list_key = audit_key(job_id)
    attempt = await redis.llen(audit_list_key)
    record = AuditTrailRecord(
        job_id=job_id,
        stage=effective_stage,
        attempt=attempt,
        decision="requeue_failed",
        reason=audit_reason,
        actor="api_manual_retry",
        ts=now,
    )
    if final_target:
        # Lease validation, state/status reset, terminal cleanup and enqueue
        # must commit together: a worker may claim after the API reads state.
        fields = await blackboard.get_job_fields(job_id)
        current_state = await blackboard.get_stage_state(job_id, effective_stage)
        status = fields.get("status", "")
        updates = {"status": JobStatus.RUNNING.value} if status in {"failed", "cancelled"} else {}
        applied = await blackboard.schedule_stage_recovery(
            job_id, effective_stage, current_state,
            payload=payload, updates=updates,
            expected_fields={"status": status},
            clear_fields=_RECOVERY_TERMINAL_FIELDS,
        )
        if not applied:
            return {"status": "busy", "job_id": job_id, "stage": effective_stage}
        # Reset manual doctor budgets only after ownership was accepted.
        try:
            await blackboard.reset_series_doctor_retry_budget(job_id)
        except Exception:
            pass
        if updates:
            await blackboard.add_job_to_active(job_id)
        await blackboard.append_audit_record(record)
        await _reactivate_dependent_series_jobs(blackboard, job_id)
        return {"status": "queued", "job_id": job_id, "stage": effective_stage}

    await blackboard.append_audit_record(record)
    await _clear_recovery_terminal_fields(
        blackboard,
        job_id=job_id,
        chunk_index=chunk_index,
        segment_index=segment_index,
    )
    target_chunk_index = chunk_index if target.scope != "job" else None
    target_segment_index = segment_index if target.scope == "segment" else None
    current_state = await blackboard.get_stage_state(
        job_id,
        target.stage,
        chunk_index=target_chunk_index,
        segment_index=target_segment_index,
    )
    if current_state is not None and current_state != StageState.RETRY_SCHEDULED:
        if current_state == StageState.DONE:
            target_field = target.stage + "_state"
            if target_chunk_index is not None:
                await blackboard.set_chunk_fields(job_id, target_chunk_index, {target_field: StageState.RETRY_SCHEDULED.value})
            elif target_segment_index is not None:
                await blackboard.set_segment_fields(job_id, target_chunk_index or 0, target_segment_index, {target_field: StageState.RETRY_SCHEDULED.value})
            else:
                await blackboard.set_job_fields(job_id, {target_field: StageState.RETRY_SCHEDULED.value})
        else:
            await blackboard.set_stage_state(
                job_id,
                target.stage,
                current_state,
                StageState.RETRY_SCHEDULED,
                chunk_index=target_chunk_index,
                segment_index=target_segment_index,
            )

    # Reactivate failed job so stage workers do not drop it as terminal
    current_job_status = await blackboard.get_job_status(job_id)
    if current_job_status in {JobStatus.FAILED, JobStatus.CANCELLED}:
        await blackboard.reactivate_job_for_retry(job_id)

    # If this job was an earlier series episode blocking downstream episodes,
    # auto-reactivate dependent series episodes waiting for it
    await _reactivate_dependent_series_jobs(blackboard, job_id)

    await blackboard.enqueue_stage_item(target.stage, payload)
    return {"status": "queued", "job_id": job_id, "stage": target.stage}


# Hard cap so one manual retry can never fan out into hundreds of
# reactivations and re-flood download/audio_chunk after a backlog.
_MAX_DEPENDENT_REACTIVATIONS = 10
_MAX_DEPENDENT_SCAN_KEYS = 500


async def _reactivate_dependent_series_jobs(blackboard: BlackboardClient, parent_job_id: str) -> None:
    """Find and reactivate jobs that were blocked waiting on parent_job_id.

    Only runs when the parent is actually DONE (completed/uploaded/
    ready_for_upload): reactivating dependents while the parent is still
    running/failed just makes them fail again and amplifies a retry storm.
    Uses SCAN (not KEYS) to avoid blocking Redis on large datasets.
    """
    try:
        parent_status = await blackboard.get_job_status(parent_job_id)
        if parent_status not in {JobStatus.COMPLETED, JobStatus.UPLOADED, JobStatus.READY_FOR_UPLOAD}:
            logger.info(
                "Skipping dependent reactivation for %s: parent status=%s (not done)",
                parent_job_id, parent_status,
            )
            return
        reactivated = 0
        scanned = 0
        async for key in blackboard.redis_client.scan_iter(match="job:*", count=100):
            scanned += 1
            if scanned > _MAX_DEPENDENT_SCAN_KEYS or reactivated >= _MAX_DEPENDENT_REACTIVATIONS:
                break
            def _to_str(k: Any) -> str:
                return k.decode("utf-8", errors="ignore") if isinstance(k, bytes) else str(k)
            text = _to_str(key)
            if text.count(":") != 1:
                continue
            jid = text.split(":")[1]
            if jid == parent_job_id:
                continue
            fields = await blackboard.get_job_fields(jid)
            if fields.get("waiting_for_job_id") == parent_job_id or (
                fields.get("error_message") and parent_job_id in fields.get("error_message")
            ):
                st = await blackboard.get_job_status(jid)
                if st in {JobStatus.FAILED, JobStatus.CANCELLED}:
                    await blackboard.reactivate_job_for_retry(jid)
                    await blackboard.set_job_fields(jid, {
                        "publish_state": StageState.RETRY_SCHEDULED.value,
                        "waiting_for_dependency": "true",
                        "waiting_for_job_id": parent_job_id,
                    })
                    reactivated += 1
                    logger.info("Auto-reactivated dependent series job %s waiting on %s", jid, parent_job_id)
        if reactivated >= _MAX_DEPENDENT_REACTIVATIONS:
            logger.warning(
                "Dependent reactivation for %s capped at %d; remainder left for manual retry",
                parent_job_id, _MAX_DEPENDENT_REACTIVATIONS,
            )
    except Exception as exc:
        logger.warning("Failed to auto-reactivate dependent series jobs for %s: %s", parent_job_id, exc)


_RECOVERY_TERMINAL_FIELDS = (
    "recovery_terminal", "recovery_terminal_stage", "recovery_terminal_reason",
    "series_doctor_attempts", "series_doctor_tried_clean", "series_doctor_stage",
    "series_doctor_last_action",
)


async def _clear_recovery_terminal_fields(
    blackboard: BlackboardClient,
    *,
    job_id: str,
    chunk_index: int | None,
    segment_index: int | None,
) -> None:
    fields = _RECOVERY_TERMINAL_FIELDS
    # Clear series doctor attempt counters in Redis strings
    try:
        await blackboard.reset_series_doctor_retry_budget(job_id)
    except Exception:
        pass
    if segment_index is not None and chunk_index is not None:
        await blackboard.clear_segment_fields(job_id, chunk_index, segment_index, fields)
        return
    if chunk_index is not None:
        await blackboard.clear_chunk_fields(job_id, chunk_index, fields)
        return
    await blackboard.clear_job_fields(job_id, fields)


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
        JobStatus.UPLOADED,
        JobStatus.UPLOAD_FAILED,
    }:
        return {"job_id": job_id, "status": current_status.value}

    await blackboard.set_job_status(job_id, current_status, JobStatus.CANCELLED)
    # ponytail: drain queue items on cancel; workers also drop terminal items via _job_is_terminal
    from sever.api.services.jobs import _remove_queue_payloads
    await _remove_queue_payloads(redis, job_id)
    now = datetime.now(tz=timezone.utc).isoformat()
    await blackboard.set_job_fields(job_id, {"updated_at": now})

    # Write audit trail for job cancellation
    from sever.core.events import AuditTrailRecord
    record = AuditTrailRecord(
        job_id=job_id,
        stage="job_init",
        attempt=0,
        decision="cancelled",
        reason=f"Job cancelled via API (was {current_status.value})",
        actor="api_cancel",
        ts=now,
    )
    await blackboard.append_audit_record(record)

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
    reconciler = WorkerControlReconciler(redis, runtime_manager)
    for worker_name in WORKER_TYPE_NAMES:
        if action in {"start", "restart"}:
            current = await reconciler.read_control_state(worker_name)
            scale = current.desired_scale if current is not None and current.desired_scale > 0 else 1
            state = "running"
        else:
            scale = 0
            state = "stopped"
        await reconcile_worker_action(
            redis,
            worker_name=worker_name,
            desired_state=state,
            desired_scale=scale,
            runtime_manager=runtime_manager,
        )
