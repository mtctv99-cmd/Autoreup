"""startup_resume — requeue interrupted work after server restart.

After startup_sanitize() has cleared all inflight keys, this module scans
job, chunk, and segment hashes for stages left in ``running`` state without a
valid inflight key and requeues them to the correct stage queue.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Sequence
from typing import Optional

import redis.asyncio as aioredis

from datetime import datetime, timezone

from sever.core.blackboard import BlackboardClient
from sever.core.contracts import CHUNK_STAGES, JOB_STAGES, SEGMENT_STAGES
from sever.core.enums import TERMINAL_JOB_STATUSES, JobStatus, StageState
from sever.core.event_emitter import EventEmitter
from sever.core.events import AuditTrailRecord, PipelineEvent
from sever.core.keys import chunk_key, inflight_key, job_key, queue_key, stage_queue_keys
from sever.core.stage_readiness import build_queue_payload_for_stage, choose_artifact_resume_target
from sever.core.transitions import InvalidTransitionError
from sever.recovery.classifier import (
    ClassifierDecisionType,
    ClassifierInput,
    classify,
)
from sever.recovery.models import QueueState, RecoveryCandidate, RuntimeState
from sever.recovery.snapshot import RecoverySnapshotBuilder

logger = logging.getLogger(__name__)

_JOB_KEY_RE = re.compile(r"^job:(?P<job_id>[^:]+)$")
_CHUNK_KEY_RE = re.compile(r"^job:(?P<job_id>[^:]+):chunk:(?P<chunk_index>\d+)$")
_SEGMENT_KEY_RE = re.compile(
    r"^job:(?P<job_id>[^:]+):chunk:(?P<chunk_index>\d+):segment:(?P<segment_index>\d+)$"
)


def _parse_int(value: str | None) -> int:
    """Parse *value* as int, defaulting to 0 when None (not falsy)."""
    if value is None:
        return 0
    try:
        return int(value)
    except ValueError:
        return 0


def _runtime_state_for_stage(stage_state: str | None) -> RuntimeState:
    if stage_state == StageState.RUNNING.value:
        return RuntimeState.PROCESSING
    if stage_state in {StageState.FAILED.value, StageState.RETRY_SCHEDULED.value}:
        return RuntimeState.FAILED
    return RuntimeState.IDLE


def _state_field_for_stage(fields: dict[str, str], stage: str) -> str | None:
    """Read a stage-state field, preferring language-suffixed variant when present.

    For multi-language stages (tts, overlay_chunk, final_concat, publish), the
    state may be stored as ``{stage}_state:{lang}``.  This returns the first
    non-empty suffixed value, falling back to the base field.
    """
    base = f"{stage}_state"
    val = fields.get(base)
    if val:
        return val
    prefix = f"{base}:"
    for key, val in fields.items():
        if key.startswith(prefix) and val:
            return val
    return None


async def _build_startup_classifier_input(
    redis: aioredis.Redis,
    *,
    job_id: str,
    item_id: str,
    stage: str,
    fields: dict[str, str],
    chunk_index: int | None = None,
    segment_index: int | None = None,
    queue_cache: dict[str, set[str]] | None = None,
) -> ClassifierInput:
    blackboard = BlackboardClient(redis)
    candidate = RecoveryCandidate(
        job_id=job_id,
        item_id=item_id,
        stage=stage,
        queue_state=QueueState(fields.get("queue_state", QueueState.NONE.value)),
        runtime_state=_runtime_state_for_stage(_state_field_for_stage(fields, stage)),
        retry_count=_parse_int(fields.get("retry_count") or fields.get("retry_count_current_stage")),
        recovery_level=_parse_int(fields.get("recovery_level")),
        last_success_stage=fields.get("last_success_stage") or None,
        chunk_index=chunk_index,
        segment_index=segment_index,
        error_code=fields.get("error_code"),
        error_message=fields.get("error_message"),
    )
    snapshot = await RecoverySnapshotBuilder(redis, blackboard, queue_cache=queue_cache).build_for_candidate(candidate)
    return snapshot.to_classifier_input()


async def _build_queue_cache(redis: aioredis.Redis) -> dict[str, set[str]]:
    cache: dict[str, set[str]] = {}
    for stage in (
        "tts", "stt", "translate", "overlay_chunk", "final_concat",
        "download", "watermark", "publish", "metadata", "job_init",
    ):
        raw_items = await redis.lrange(queue_key(stage), 0, -1)
        ids: set[str] = set()
        for raw in raw_items:
            item = raw.decode() if isinstance(raw, bytes) else str(raw)
            try:
                payload = json.loads(item)
            except json.JSONDecodeError:
                ids.add(item)
                continue
            p_item_id = payload.get("item_id")
            if p_item_id:
                s_id = str(p_item_id)
                ids.add(s_id)
                if s_id.startswith("job:"):
                    ids.add(s_id[len("job:"):])
                else:
                    ids.add("job:" + s_id)
            p_job_id = payload.get("job_id")
            if p_job_id:
                ids.add(str(p_job_id))
        cache[stage] = ids
    return cache


async def _mark_job_interrupted(redis: aioredis.Redis, job_id: str) -> None:
    blackboard = BlackboardClient(redis)
    current_status = await blackboard.get_job_status(job_id)
    if current_status is None or current_status in TERMINAL_JOB_STATUSES:
        return
    if current_status == JobStatus.INTERRUPTED:
        return
    if current_status != JobStatus.RUNNING:
        logger.debug(
            "startup_resume: preserving job status for job=%s current_status=%s",
            job_id,
            current_status.value,
        )
        return
    try:
        await blackboard.set_job_status(job_id, current_status, JobStatus.INTERRUPTED)
    except InvalidTransitionError:
        logger.warning(
            "startup_resume: skipped job interruption for job=%s current_status=%s",
            job_id,
            current_status.value,
        )


async def _mark_resumed_stage(redis: aioredis.Redis, stage: str, *, job_id: str, language: str | None = None) -> None:
    blackboard = BlackboardClient(redis)
    current_state = await blackboard.get_stage_state(job_id, stage, language=language)
    if current_state is None or current_state in {StageState.DONE, StageState.SKIPPED, StageState.RETRY_SCHEDULED}:
        return
    await blackboard.set_stage_state(job_id, stage, current_state, StageState.RETRY_SCHEDULED, language=language)


async def _mark_resumed_chunk(redis: aioredis.Redis, stage: str, *, job_id: str, chunk_index: int, language: str | None = None) -> None:
    blackboard = BlackboardClient(redis)
    current_state = await blackboard.get_stage_state(job_id, stage, chunk_index=chunk_index, language=language)
    if current_state in {StageState.DONE, StageState.SKIPPED}:
        return
    if current_state is not None and current_state != StageState.RETRY_SCHEDULED:
        await blackboard.set_stage_state(
            job_id,
            stage,
            current_state,
            StageState.RETRY_SCHEDULED,
            chunk_index=chunk_index,
            language=language,
        )
    await blackboard.set_chunk_fields(
        job_id,
        chunk_index,
        {"queue_state": QueueState.QUEUED.value},
    )


async def _mark_resumed_segment(
    redis: aioredis.Redis,
    stage: str,
    *,
    job_id: str,
    chunk_index: int,
    segment_index: int,
    language: str | None = None,
) -> None:
    blackboard = BlackboardClient(redis)
    current_state = await blackboard.get_stage_state(
        job_id,
        stage,
        chunk_index=chunk_index,
        segment_index=segment_index,
        language=language,
    )
    if current_state in {StageState.DONE, StageState.SKIPPED}:
        return
    if current_state is not None and current_state != StageState.RETRY_SCHEDULED:
        await blackboard.set_stage_state(
            job_id,
            stage,
            current_state,
            StageState.RETRY_SCHEDULED,
            chunk_index=chunk_index,
            segment_index=segment_index,
            language=language,
        )
    await blackboard.set_segment_fields(
        job_id,
        chunk_index,
        segment_index,
        {"queue_state": QueueState.QUEUED.value},
    )


async def _emit_resume_event(
    event_emitter: Optional[EventEmitter],
    job_id: str,
    stage: str,
    *,
    chunk_index: Optional[int] = None,
    segment_index: Optional[int] = None,
) -> None:
    if event_emitter is None:
        return

    event = PipelineEvent(
        job_id=job_id,
        stage=stage,
        status=JobStatus.INTERRUPTED.value,
        actor="startup_resume",
        ts=PipelineEvent.now_ts(),
        chunk_index=chunk_index,
        segment_index=segment_index,
    )
    await event_emitter.emit(event)


async def _write_startup_resume_audit(
    redis: aioredis.Redis,
    job_id: str,
    stage: str,
    reason: str,
    *,
    chunk_index: Optional[int] = None,
    segment_index: Optional[int] = None,
    retry_count: int = 0,
) -> None:
    """Write an audit trail record for a startup resume action."""
    ts = datetime.now(tz=timezone.utc).isoformat()
    record = AuditTrailRecord(
        job_id=job_id,
        stage=stage,
        attempt=retry_count,
        decision="requeue_same_stage",
        reason=reason,
        actor="startup_resume",
        ts=ts,
        chunk_index=chunk_index,
        segment_index=segment_index,
    )
    await BlackboardClient(redis).append_audit_record(record)
    logger.debug(
        "startup_resume audit: job_id=%s stage=%s reason=%s",
        job_id, stage, reason,
    )


def _detect_stage_language(fields: dict[str, str], stage: str) -> str | None:
    """Detect which language suffix has an active stage state.

    When a multi-language job crashes mid-TTS for ``language=en``, the segment
    hash contains ``tts_state:en = running`` but ``tts_state`` (without suffix)
    may be ``pending``.  This helper scans for ``{stage}_state:{lang}`` whose
    value is RUNNING, RETRY_SCHEDULED, or FAILED and returns the language.

    Returns ``None`` when only the base (non-suffixed) field is active, meaning
    ``vi`` (or single-language) processing — callers fall back to their default.
    """
    prefix = f"{stage}_state:"
    active = {
        StageState.RUNNING.value,
        StageState.RETRY_SCHEDULED.value,
        StageState.FAILED.value,
    }
    for key, val in fields.items():
        if key.startswith(prefix) and val in active:
            return key[len(prefix):]
    return None


async def _get_job_language(blackboard: BlackboardClient, job_id: str, fields: dict[str, str] | None = None) -> str:
    raw_langs = (fields or {}).get("target_languages")
    if not raw_langs:
        try:
            job_data = await blackboard.get_job_fields(job_id)
            raw_langs = job_data.get("target_languages")
        except Exception:
            pass
    if raw_langs:
        try:
            langs = json.loads(raw_langs)
            if langs:
                return str(langs[0])
        except Exception:
            pass
    return "vi"


async def _resume_job(
    redis: aioredis.Redis,
    key: str,
    stage: str,
    job_id: str,
    item_id: str,
    event_emitter: Optional[EventEmitter],
    *,
    fields: dict[str, str] | None = None,
    queue_cache: dict[str, set[str]] | None = None,
) -> bool:
    blackboard = BlackboardClient(redis)

    # Build classifier input for non-trivial cases (deferred, retry_scheduled, failed)
    if fields is not None:
        clf_input = await _build_startup_classifier_input(
            redis,
            job_id=job_id,
            item_id=item_id,
            stage=stage,
            fields=fields,
            queue_cache=queue_cache,
        )
        decision = classify(clf_input)

        if decision.decision_type in {
            ClassifierDecisionType.SKIP,
            ClassifierDecisionType.CLEANUP_STALE_QUEUE_STATE,
        }:
            if decision.decision_type == ClassifierDecisionType.CLEANUP_STALE_QUEUE_STATE:
                # Clean every physical lane (base + priority sibling).
                for queue_name in stage_queue_keys(stage):
                    raw_items = await redis.lrange(queue_name, 0, -1)
                    for raw_item in raw_items:
                        item_str = raw_item.decode() if isinstance(raw_item, bytes) else raw_item
                        try:
                            payload_data = json.loads(item_str)
                            if payload_data.get("item_id") == item_id:
                                await redis.lrem(queue_name, 0, item_str)
                        except json.JSONDecodeError:
                            pass
                await blackboard.set_job_fields(job_id, {"queue_state": QueueState.NONE.value})
            return False

        if decision.decision_type == ClassifierDecisionType.DEFER_WAITING_PREREQUISITE:
            # Remove stale queue items from every lane so no worker picks them up while deferred.
            for queue_name in stage_queue_keys(stage):
                raw_items = await redis.lrange(queue_name, 0, -1)
                for raw_item in raw_items:
                    item_str = raw_item.decode() if isinstance(raw_item, bytes) else raw_item
                    try:
                        payload_data = json.loads(item_str)
                        if payload_data.get("item_id") == item_id:
                            await redis.lrem(queue_name, 0, raw_item)
                    except json.JSONDecodeError:
                        pass
            await blackboard.set_job_fields(job_id, {
                "queue_state": QueueState.NONE.value,
                "recovery_deferred": "true",
                "recovery_deferred_stage": stage,
                "recovery_deferred_reason": decision.reason,
            })
            return False

        if decision.decision_type == ClassifierDecisionType.TERMINAL_FAILURE:
            updates = {
                "queue_state": QueueState.NONE.value,
                "runtime_state": "failed",
                "recovery_terminal": "true",
                "recovery_terminal_stage": stage,
                "recovery_terminal_reason": decision.reason,
            }
            await blackboard.set_job_fields(job_id, updates)
            return False

        if decision.decision_type == ClassifierDecisionType.ROLLBACK_TO_STAGE:
            rollback = decision.rollback_target or stage
            await blackboard.set_job_fields(job_id, {f"{stage}_state": StageState.PENDING.value})
            stage = rollback

    detected = _detect_stage_language(fields, stage) if fields else None
    await _mark_resumed_stage(redis, stage, job_id=job_id, language=detected)
    target = await choose_artifact_resume_target(redis, job_id=job_id, current_stage=stage)
    lang = detected or await _get_job_language(blackboard, job_id, fields)
    payload = build_queue_payload_for_stage(target.stage, job_id=job_id, language=lang)
    await blackboard.enqueue_stage_item(target.stage, payload)
    await _mark_job_interrupted(redis, job_id)
    if target.stage != stage:
        logger.warning(
            "startup_resume: artifact-aware target overrides classifier rollback for job=%s "
            "source_stage=%s target_stage=%s reason=%s",
            job_id,
            stage,
            target.stage,
            target.reason,
        )
    await _emit_resume_event(event_emitter, job_id, target.stage)
    await _write_startup_resume_audit(
        redis, job_id, target.stage,
        f"startup resume: requeued from {stage} to {target.stage}",
    )
    return True


async def _resume_chunk(
    redis: aioredis.Redis,
    key: str,
    stage: str,
    job_id: str,
    chunk_index: int,
    item_id: str,
    event_emitter: Optional[EventEmitter],
    *,
    fields: dict[str, str] | None = None,
    queue_cache: dict[str, set[str]] | None = None,
) -> bool:
    blackboard = BlackboardClient(redis)

    if fields is not None:
        clf_input = await _build_startup_classifier_input(
            redis,
            job_id=job_id,
            item_id=item_id,
            stage=stage,
            fields=fields,
            chunk_index=chunk_index,
            queue_cache=queue_cache,
        )
        decision = classify(clf_input)

        if decision.decision_type in {
            ClassifierDecisionType.SKIP,
            ClassifierDecisionType.CLEANUP_STALE_QUEUE_STATE,
        }:
            return False

        if decision.decision_type == ClassifierDecisionType.DEFER_WAITING_PREREQUISITE:
            for queue_name in stage_queue_keys(stage):
                raw_items = await redis.lrange(queue_name, 0, -1)
                for raw_item in raw_items:
                    item_str = raw_item.decode() if isinstance(raw_item, bytes) else raw_item
                    try:
                        payload_data = json.loads(item_str)
                        if payload_data.get("item_id") == item_id:
                            await redis.lrem(queue_name, 0, raw_item)
                    except json.JSONDecodeError:
                        pass
            await blackboard.set_chunk_fields(job_id, chunk_index, {
                "queue_state": QueueState.NONE.value,
                "recovery_deferred": "true",
                "recovery_deferred_stage": stage,
                "recovery_deferred_reason": decision.reason,
            })
            return False

        if decision.decision_type == ClassifierDecisionType.TERMINAL_FAILURE:
            updates = {
                "queue_state": QueueState.NONE.value,
                "runtime_state": "failed",
                "recovery_terminal": "true",
                "recovery_terminal_stage": stage,
                "recovery_terminal_reason": decision.reason,
            }
            await blackboard.set_chunk_fields(job_id, chunk_index, updates)
            return False

        if decision.decision_type == ClassifierDecisionType.ROLLBACK_TO_STAGE:
            rollback = decision.rollback_target or stage
            await blackboard.set_chunk_fields(job_id, chunk_index, {f"{stage}_state": StageState.PENDING.value})
            stage = rollback

    detected = _detect_stage_language(fields, stage) if fields else None
    await _mark_resumed_chunk(redis, stage, job_id=job_id, chunk_index=chunk_index, language=detected)
    target = await choose_artifact_resume_target(
        redis,
        job_id=job_id,
        current_stage=stage,
        chunk_index=chunk_index,
    )
    lang = detected or await _get_job_language(blackboard, job_id, fields)
    payload = build_queue_payload_for_stage(
        target.stage,
        job_id=job_id,
        chunk_index=chunk_index if target.scope != "job" else None,
        language=lang,
    )
    await blackboard.enqueue_stage_item(target.stage, payload)
    await _mark_job_interrupted(redis, job_id)
    if target.stage != stage:
        logger.warning(
            "startup_resume: artifact-aware target overrides classifier rollback for chunk=%s "
            "source_stage=%s target_stage=%s reason=%s",
            key,
            stage,
            target.stage,
            target.reason,
        )
    await _emit_resume_event(
        event_emitter,
        job_id,
        target.stage,
        chunk_index=chunk_index if target.scope != "job" else None,
    )
    await _write_startup_resume_audit(
        redis, job_id, target.stage,
        f"startup resume: requeued chunk {chunk_index} from {stage} to {target.stage}",
        chunk_index=chunk_index,
    )
    return True


async def _resume_segment(
    redis: aioredis.Redis,
    key: str,
    stage: str,
    job_id: str,
    chunk_index: int,
    segment_index: int,
    item_id: str,
    event_emitter: Optional[EventEmitter],
    *,
    fields: dict[str, str] | None = None,
    queue_cache: dict[str, set[str]] | None = None,
) -> bool:
    blackboard = BlackboardClient(redis)

    if fields is not None:
        clf_input = await _build_startup_classifier_input(
            redis,
            job_id=job_id,
            item_id=item_id,
            stage=stage,
            fields=fields,
            chunk_index=chunk_index,
            segment_index=segment_index,
            queue_cache=queue_cache,
        )
        decision = classify(clf_input)

        if decision.decision_type in {
            ClassifierDecisionType.SKIP,
            ClassifierDecisionType.CLEANUP_STALE_QUEUE_STATE,
        }:
            return False

        if decision.decision_type == ClassifierDecisionType.DEFER_WAITING_PREREQUISITE:
            for queue_name in stage_queue_keys(stage):
                raw_items = await redis.lrange(queue_name, 0, -1)
                for raw_item in raw_items:
                    item_str = raw_item.decode() if isinstance(raw_item, bytes) else raw_item
                    try:
                        payload_data = json.loads(item_str)
                        if payload_data.get("item_id") == item_id:
                            await redis.lrem(queue_name, 0, raw_item)
                    except json.JSONDecodeError:
                        pass
            await blackboard.set_segment_fields(job_id, chunk_index, segment_index, {
                "queue_state": QueueState.NONE.value,
                "recovery_deferred": "true",
                "recovery_deferred_stage": stage,
                "recovery_deferred_reason": decision.reason,
            })
            return False

        if decision.decision_type == ClassifierDecisionType.TERMINAL_FAILURE:
            updates = {
                "queue_state": QueueState.NONE.value,
                "runtime_state": "failed",
                "recovery_terminal": "true",
                "recovery_terminal_stage": stage,
                "recovery_terminal_reason": decision.reason,
            }
            await blackboard.set_segment_fields(job_id, chunk_index, segment_index, updates)
            return False

        if decision.decision_type == ClassifierDecisionType.ROLLBACK_TO_STAGE:
            rollback = decision.rollback_target or stage
            await blackboard.set_segment_fields(
                job_id, chunk_index, segment_index,
                {f"{stage}_state": StageState.PENDING.value}
            )
            stage = rollback

    detected = _detect_stage_language(fields, stage) if fields else None
    await _mark_resumed_segment(
        redis,
        stage,
        job_id=job_id,
        chunk_index=chunk_index,
        segment_index=segment_index,
        language=detected,
    )
    target = await choose_artifact_resume_target(
        redis,
        job_id=job_id,
        current_stage=stage,
        chunk_index=chunk_index,
        segment_index=segment_index,
    )
    lang = detected or await _get_job_language(blackboard, job_id, fields)
    payload = build_queue_payload_for_stage(
        target.stage,
        job_id=job_id,
        chunk_index=chunk_index if target.scope != "job" else None,
        segment_index=segment_index if target.scope == "segment" else None,
        language=lang,
    )
    await blackboard.enqueue_stage_item(target.stage, payload)
    await _mark_job_interrupted(redis, job_id)
    if target.stage != stage:
        logger.warning(
            "startup_resume: artifact-aware target overrides classifier rollback for segment=%s "
            "source_stage=%s target_stage=%s reason=%s",
            key,
            stage,
            target.stage,
            target.reason,
        )
    await _emit_resume_event(
        event_emitter,
        job_id,
        target.stage,
        chunk_index=chunk_index if target.scope != "job" else None,
        segment_index=segment_index if target.scope == "segment" else None,
    )
    await _write_startup_resume_audit(
        redis, job_id, target.stage,
        f"startup resume: requeued segment {chunk_index}:{segment_index} from {stage} to {target.stage}",
        chunk_index=chunk_index,
        segment_index=segment_index,
    )
    return True


def _lang_state(fields: dict, base: str) -> str:
    """Return an active state value matching `{base}:*` first, or fallback to base/first non-empty value."""
    active_states = {"running", "retry_scheduled", "failed"}
    base_val = fields.get(base, "")
    if base_val in active_states:
        return base_val
    for key, val in fields.items():
        if key.startswith(f"{base}:") and val in active_states:
            return val
    if base_val:
        return base_val
    for key, val in fields.items():
        if key.startswith(f"{base}:") and val:
            return val
    return ""


def _job_id_from_scanned_key(key: str) -> str | None:
    for matcher in (_SEGMENT_KEY_RE, _CHUNK_KEY_RE, _JOB_KEY_RE):
        match = matcher.match(key)
        if match is not None:
            return match.group("job_id")
    return None


def _matches_scan_scope(pattern: str, key: str) -> bool:
    if pattern == "job:*":
        return _JOB_KEY_RE.match(key) is not None
    if pattern == "job:*:chunk:*":
        return _CHUNK_KEY_RE.match(key) is not None
    if pattern == "job:*:chunk:*:segment:*":
        return _SEGMENT_KEY_RE.match(key) is not None
    return True


async def _job_is_resumable_authority(redis: aioredis.Redis, job_id: str) -> bool:
    blackboard = BlackboardClient(redis)
    if await blackboard.job_is_active(job_id):
        return True
    if not await blackboard.job_is_authoritative(job_id):
        return False
    fields = await blackboard.get_job_fields(job_id)
    status = fields.get("status", "")
    if status in TERMINAL_JOB_STATUSES:
        return False
    if status:
        try:
            JobStatus(status)
        except ValueError:
            # Corrupt status (e.g. a StageState value like "done"). Heal it to a
            # terminal value so the job is not resurrected into the pipeline;
            # the upload_queue worker (or terminal-failure handling) owns it.
            await blackboard.heal_corrupt_job_status(job_id, fields)
            return False
    logger.warning(
        "startup_resume: including non-terminal job missing from jobs:active job_id=%s",
        job_id,
    )
    return True


async def _scan_scope(
    redis: aioredis.Redis,
    *,
    pattern: str,
    stages: Sequence[str],
    handler,
    event_emitter: Optional[EventEmitter],
    active_job_ids: set[str] | None = None,
) -> tuple[int, int, int]:
    resumed_items = 0
    failed_items = 0
    skipped_orphan_items = 0
    cursor = 0

    while True:
        cursor, keys = await redis.scan(cursor=cursor, match=pattern, count=500)

        for raw_key in keys:
            key = raw_key.decode() if isinstance(raw_key, bytes) else raw_key
            if not _matches_scan_scope(pattern, key):
                continue
            job_id = _job_id_from_scanned_key(key)
            if job_id is None:
                continue
            if active_job_ids is not None and job_id not in active_job_ids:
                skipped_orphan_items += 1
                continue
            if not await _job_is_resumable_authority(redis, job_id):
                skipped_orphan_items += 1
                continue

            raw_fields: dict = await redis.hgetall(key)
            if not raw_fields:
                continue

            fields: dict[str, str] = {
                (k.decode() if isinstance(k, bytes) else k): (
                    v.decode() if isinstance(v, bytes) else v
                )
                for k, v in raw_fields.items()
            }

            for stage in stages:
                stage_state = _lang_state(fields, f"{stage}_state")
                if stage_state not in {
                    StageState.RUNNING.value,
                    StageState.RETRY_SCHEDULED.value,
                    StageState.FAILED.value,
                }:
                    continue

                # Check for deferred marker — if deferred, run through classifier
                if fields.get("recovery_deferred") == "true":
                    if stage_state == StageState.FAILED.value or fields.get("recovery_deferred_stage") == stage:
                        try:
                            await handler(redis, key, stage, fields, event_emitter)
                            resumed_items += 1
                        except Exception as exc:
                            logger.error(
                                "startup_resume: error resuming deferred %s stage=%s — %s",
                                key,
                                stage,
                                exc,
                                exc_info=True,
                            )
                            failed_items += 1
                    continue

                inflight_item_id = key if pattern != "job:*" else fields.get("item_id", key.removeprefix("job:"))
                if await redis.exists(inflight_key(stage, inflight_item_id)):
                    continue

                try:
                    did_resume = await handler(redis, key, stage, fields, event_emitter)
                    if did_resume:
                        resumed_items += 1
                except Exception as exc:
                    logger.error(
                        "startup_resume: error resuming %s stage=%s — %s",
                        key,
                        stage,
                        exc,
                        exc_info=True,
                    )
                    failed_items += 1

        if cursor == 0:
            break

    return resumed_items, failed_items, skipped_orphan_items


async def _handle_job(
    redis: aioredis.Redis,
    key: str,
    stage: str,
    fields: dict[str, str],
    event_emitter: Optional[EventEmitter],
    queue_cache: dict[str, set[str]] | None = None,
) -> bool:
    match = _JOB_KEY_RE.match(key)
    if match is None:
        return False
    job_id = match.group("job_id")
    item_id = fields.get("item_id", job_id)
    return await _resume_job(
        redis, key, stage, job_id, item_id, event_emitter,
        fields=fields, queue_cache=queue_cache,
    )


async def _handle_chunk(
    redis: aioredis.Redis,
    key: str,
    stage: str,
    fields: dict[str, str],
    event_emitter: Optional[EventEmitter],
    queue_cache: dict[str, set[str]] | None = None,
) -> bool:
    match = _CHUNK_KEY_RE.match(key)
    if match is None:
        return False
    job_id = match.group("job_id")
    chunk_index = int(match.group("chunk_index"))
    item_id = fields.get("item_id", key)
    return await _resume_chunk(
        redis,
        key,
        stage,
        job_id,
        chunk_index,
        item_id,
        event_emitter,
        fields=fields,
        queue_cache=queue_cache,
    )


async def _handle_segment(
    redis: aioredis.Redis,
    key: str,
    stage: str,
    fields: dict[str, str],
    event_emitter: Optional[EventEmitter],
    queue_cache: dict[str, set[str]] | None = None,
) -> bool:
    match = _SEGMENT_KEY_RE.match(key)
    if match is None:
        return False
    job_id = match.group("job_id")
    chunk_index = int(match.group("chunk_index"))
    segment_index = int(match.group("segment_index"))
    item_id = fields.get("item_id", key)
    return await _resume_segment(
        redis,
        key,
        stage,
        job_id,
        chunk_index,
        segment_index,
        item_id,
        event_emitter,
        fields=fields,
        queue_cache=queue_cache,
    )


_STARTUP_RESUME_LOCK_KEY = "sv2:startup_resume:lock"
_STARTUP_RESUME_LOCK_TTL = 300

async def startup_resume(
    redis: aioredis.Redis,
    event_emitter: Optional[EventEmitter],
) -> dict:
    """Scan active/authoritative jobs and requeue interrupted work.

    Guarded by a SETNX lock so concurrent callers (run_stack's supervisor task
    and the uvicorn lifespan both call initialize_runtime -> startup_resume)
    cannot requeue the same items twice.

    Returns:
        {"resumed_items": N, "failed_items": N}
    """
    acquired = await redis.set(
        _STARTUP_RESUME_LOCK_KEY, "1", nx=True, ex=_STARTUP_RESUME_LOCK_TTL
    )
    if not acquired:
        logger.info(
            "startup_resume: lock held by concurrent caller — skipping duplicate pass"
        )
        return {"resumed_items": 0, "failed_items": 0, "skipped_orphan_items": 0}

    try:
        return await _startup_resume_locked(redis, event_emitter)
    finally:
        await redis.delete(_STARTUP_RESUME_LOCK_KEY)

async def _startup_resume_locked(
    redis: aioredis.Redis,
    event_emitter: Optional[EventEmitter],
) -> dict:
    resumed_items = 0
    failed_items = 0
    skipped_orphan_items = 0

    queue_cache = await _build_queue_cache(redis)

    raw_active = await redis.smembers("jobs:active")
    raw_all = await redis.smembers("jobs:all")
    active_job_ids = (
        {(k.decode() if isinstance(k, bytes) else k) for k in raw_active | raw_all}
        if (raw_active or raw_all)
        else set()
    )

    if not active_job_ids:
        # Fast path: no active jobs in set, scan Redis generally
        scans = (
            ("job:*", JOB_STAGES, _handle_job),
            ("job:*:chunk:*", CHUNK_STAGES, _handle_chunk),
            ("job:*:chunk:*:segment:*", SEGMENT_STAGES, _handle_segment),
        )
        for pattern, stages, handler in scans:
            resumed, failed, skipped_orphan = await _scan_scope(
                redis,
                pattern=pattern,
                stages=stages,
                handler=handler,
                event_emitter=event_emitter,
            )
            resumed_items += resumed
            failed_items += failed
            skipped_orphan_items += skipped_orphan
    else:
        # 1. Direct O(1) Pipeline lookup for job-level hashes
        pipe = redis.pipeline()
        job_id_list = list(active_job_ids)
        for jid in job_id_list:
            pipe.hgetall(f"job:{jid}")
        job_hashes = await pipe.execute()

        resumable_job_ids = []
        for jid, raw_fields in zip(job_id_list, job_hashes):
            if not raw_fields:
                continue
            fields = {
                (k.decode() if isinstance(k, bytes) else k): (
                    v.decode() if isinstance(v, bytes) else v
                )
                for k, v in raw_fields.items()
            }
            key = f"job:{jid}"
            if not await _job_is_resumable_authority(redis, jid):
                skipped_orphan_items += 1
                continue

            status = fields.get("status", "")
            if status in {JobStatus.RUNNING.value, JobStatus.INTERRUPTED.value, JobStatus.PENDING.value}:
                resumable_job_ids.append(jid)

            for stage in JOB_STAGES:
                stage_state = _lang_state(fields, f"{stage}_state")
                if stage_state not in {
                    StageState.RUNNING.value,
                    StageState.RETRY_SCHEDULED.value,
                    StageState.FAILED.value,
                }:
                    continue
                try:
                    did_resume = await _handle_job(redis, key, stage, fields, event_emitter, queue_cache=queue_cache)
                    if did_resume:
                        resumed_items += 1
                except Exception as exc:
                    logger.error("startup_resume: error resuming job %s stage=%s — %s", key, stage, exc, exc_info=True)
                    failed_items += 1

        # 2. Pipeline-accelerated target scan only for active/resumable jobs (chunk & segment stages)
        resumable_job_set = set(resumable_job_ids)
        if resumable_job_set:
            cur = 0
            while True:
                cur, keys = await redis.scan(cursor=cur, match="job:*:chunk:*", count=5000)
                sub_keys = []
                for k in keys:
                    sk = k.decode() if isinstance(k, bytes) else k
                    parts = sk.split(":")
                    if len(parts) >= 2 and parts[1] in resumable_job_set:
                        sub_keys.append(sk)
                if sub_keys:
                    spipe = redis.pipeline()
                    for sk in sub_keys:
                        spipe.hgetall(sk)
                    sub_hashes = await spipe.execute()
                    for sk, raw_sf in zip(sub_keys, sub_hashes):
                        if not raw_sf:
                            continue
                        sf = {
                            (rk.decode() if isinstance(rk, bytes) else rk): (
                                rv.decode() if isinstance(rv, bytes) else rv
                            )
                            for rk, rv in raw_sf.items()
                        }
                        if ":segment:" in sk:
                            for stage in SEGMENT_STAGES:
                                # _lang_state also matches language-suffixed
                                # fields ({stage}_state:{lang}); a bare get()
                                # would miss multi-lang chunks crashed mid-TTS.
                                if _lang_state(sf, f"{stage}_state") in {
                                    StageState.RUNNING.value,
                                    StageState.RETRY_SCHEDULED.value,
                                    StageState.FAILED.value,
                                }:
                                    try:
                                        did_resume = await _handle_segment(redis, sk, stage, sf, event_emitter, queue_cache=queue_cache)
                                        if did_resume:
                                            resumed_items += 1
                                    except Exception as exc:
                                        logger.error("startup_resume: error resuming segment %s stage=%s — %s", sk, stage, exc, exc_info=True)
                                        failed_items += 1
                        else:
                            for stage in CHUNK_STAGES:
                                # Same language-suffix coverage as segments.
                                if _lang_state(sf, f"{stage}_state") in {
                                    StageState.RUNNING.value,
                                    StageState.RETRY_SCHEDULED.value,
                                    StageState.FAILED.value,
                                }:
                                    try:
                                        did_resume = await _handle_chunk(redis, sk, stage, sf, event_emitter, queue_cache=queue_cache)
                                        if did_resume:
                                            resumed_items += 1
                                    except Exception as exc:
                                        logger.error("startup_resume: error resuming chunk %s stage=%s — %s", sk, stage, exc, exc_info=True)
                                        failed_items += 1
                if cur == 0:
                    break

    logger.info(
        "startup_resume: complete — resumed=%d failed=%d skipped_orphan=%d",
        resumed_items,
        failed_items,
        skipped_orphan_items,
    )
    return {
        "resumed_items": resumed_items,
        "failed_items": failed_items,
        "skipped_orphan_items": skipped_orphan_items,
    }
