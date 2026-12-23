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
from sever.core.keys import chunk_key, inflight_key, job_key, lang_field, queue_key
from sever.core.stage_readiness import (
    build_queue_payload_for_stage,
    check_stage_readiness,
    choose_artifact_resume_target,
)
from sever.core.transitions import InvalidTransitionError
from sever.recovery.classifier import (
    ClassifierDecisionType,
    ClassifierInput,
    classify,
)
from sever.recovery.models import QueueState, RecoveryCandidate, RuntimeState
from sever.recovery.parent_hold import automatic_recovery_allowed
from sever.recovery.snapshot import RecoverySnapshotBuilder

logger = logging.getLogger(__name__)

_JOB_KEY_RE = re.compile(r"^job:(?P<job_id>[^:]+)$")
_CHUNK_KEY_RE = re.compile(r"^job:(?P<job_id>[^:]+):chunk:(?P<chunk_index>\d+)$")
_SEGMENT_KEY_RE = re.compile(
    r"^job:(?P<job_id>[^:]+):chunk:(?P<chunk_index>\d+):segment:(?P<segment_index>\d+)$"
)


_LANGUAGE_LANE_STAGES = frozenset({"tts", "overlay_chunk", "final_concat", "publish"})


def _stage_language(stage: str, language: str | None) -> str | None:
    """Scope state access only for stages with independently queued language lanes."""
    return language if stage in _LANGUAGE_LANE_STAGES else None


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
    """Choose the active language-scoped state before the shared/base state."""
    base = f"{stage}_state"
    if stage not in _LANGUAGE_LANE_STAGES:
        return fields.get(base)
    prefix = f"{base}:"
    active = {
        StageState.RUNNING.value,
        StageState.RETRY_SCHEDULED.value,
        StageState.FAILED.value,
    }
    for key, val in fields.items():
        if key.startswith(prefix) and val in active:
            return val
    val = fields.get(base)
    if val:
        return val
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
    language: str = "vi",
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
        language=language,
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
    fields = await blackboard.get_job_fields(job_id)
    if fields.get("audio_replay_source_dir") and fields.get("audio_chunk_state") in {
        "pending", "running", "retry_scheduled",
    }:
        return  # admitted audio replay must remain running while its delivery is claimable
    try:
        current_status = JobStatus(fields.get("status"))
    except ValueError:
        return
    if current_status in TERMINAL_JOB_STATUSES or current_status == JobStatus.INTERRUPTED:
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
    language = _stage_language(stage, language)
    current_state = await blackboard.get_stage_state(job_id, stage, language=language)
    if current_state is None or current_state in {StageState.DONE, StageState.SKIPPED, StageState.RETRY_SCHEDULED}:
        return
    await blackboard.set_stage_state(job_id, stage, current_state, StageState.RETRY_SCHEDULED, language=language)


async def _mark_resumed_chunk(redis: aioredis.Redis, stage: str, *, job_id: str, chunk_index: int, language: str | None = None) -> None:
    blackboard = BlackboardClient(redis)
    language = _stage_language(stage, language)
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
    language = _stage_language(stage, language)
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

    Returns ``vi`` for an active base lane. Shared stages have no independent
    language lane and return ``None``.
    """
    if stage not in _LANGUAGE_LANE_STAGES:
        return None
    prefix = f"{stage}_state:"
    active = {
        StageState.RUNNING.value,
        StageState.RETRY_SCHEDULED.value,
        StageState.FAILED.value,
    }
    for key, val in fields.items():
        if key.startswith(prefix) and val in active:
            return key[len(prefix):]
    if fields.get(f"{stage}_state") in active:
        return "vi"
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


async def _publish_admission_ready(
    blackboard: BlackboardClient,
    job_id: str,
    language: str,
) -> bool:
    """Recheck lane readiness and parent holds before startup publish admission."""
    readiness_stage = "publish" if language == "vi" else f"publish:{language}"
    readiness = await check_stage_readiness(blackboard, job_id, readiness_stage)
    if not readiness.ready:
        logger.info(
            "startup_resume: withholding publish for job=%s language=%s reason=%s",
            job_id, language, readiness.reason,
        )
        return False
    if not await automatic_recovery_allowed(blackboard, job_id):
        logger.info(
            "startup_resume: withholding publish for job=%s language=%s due to recovery hold",
            job_id, language,
        )
        return False
    return True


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
    from sever.core.keys import read_stage_retry_at

    blackboard = BlackboardClient(redis)
    live_fields = await blackboard.get_job_fields(job_id)
    if stage == "audio_chunk" and live_fields.get("audio_replay_source_dir"):
        return await blackboard.schedule_missing_audio_replay(job_id, live_fields, resume=True)
    if live_fields.get("pipeline_slot_released") == "true":
        return False  # Recovery re-admits parked jobs with an atomic slot claim.
    # Recovery owns timed retries instead of replaying job_init.
    if stage.partition(":")[0] == "translate" and (
        live_fields.get("translation_retry_at") or live_fields.get("error_code") in {
            "TranslationProviderWait", "TranslationProviderProbeQueued", "TranslationProviderReview",
        }
    ):
        return False
    detected = _detect_stage_language(fields, stage) if fields else None
    lang = detected or await _get_job_language(blackboard, job_id, fields)
    if read_stage_retry_at(fields or {}, stage, lang):
        return False

    # Build classifier input for non-trivial cases (deferred, retry_scheduled, failed)
    source_lang = _stage_language(stage, lang)
    observed_revision = live_fields.get(f"revision:{stage.split(':', 1)[0]}", "0")
    observed_state = await blackboard.get_stage_state(job_id, stage, language=source_lang)
    rollback_from_stage = None
    if fields is not None:
        clf_input = await _build_startup_classifier_input(
            redis,
            job_id=job_id,
            item_id=item_id,
            stage=stage,
            fields=fields,
            language=lang,
            queue_cache=queue_cache,
        )
        decision = classify(clf_input)

        if decision.decision_type in {
            ClassifierDecisionType.SKIP,
            ClassifierDecisionType.CLEANUP_STALE_QUEUE_STATE,
            ClassifierDecisionType.DEFER_WAITING_PREREQUISITE,
            ClassifierDecisionType.TERMINAL_FAILURE,
        }:
            # Startup can overlap live writers. Only periodic recovery may clean or
            # mark a hold, using a fresh snapshot and the fenced queue mutation.
            return False

        if decision.decision_type == ClassifierDecisionType.ROLLBACK_TO_STAGE:
            rollback_from_stage = stage
            stage = (decision.rollback_target or stage).split(":", 1)[0]

    target = await choose_artifact_resume_target(
        redis,
        job_id=job_id,
        current_stage=stage,
        language=lang,
        require_final_done_for_publish=True,
    )
    if target.stage == "publish" and not await _publish_admission_ready(
        blackboard, job_id, lang
    ):
        return False
    if target.stage == "audio_chunk" and live_fields.get("audio_replay_source_dir"):
        return await blackboard.schedule_missing_audio_replay(job_id, live_fields, resume=True)
    payload = build_queue_payload_for_stage(target.stage, job_id=job_id, language=lang)
    target_lang = _stage_language(target.stage, lang)
    target_base = target.stage.split(":", 1)[0]
    source_stage = rollback_from_stage or stage
    source_base = source_stage.split(":", 1)[0]
    source_field = lang_field(f"{source_base}_state", _stage_language(source_stage, lang))
    target_expected = await blackboard.get_stage_state(job_id, target.stage, language=target_lang)
    if target_expected in {StageState.DONE, StageState.SKIPPED} and target_base != source_base:
        target_expected = StageState.PENDING
    target_observed_rev = observed_revision if target_base == source_base else live_fields.get(f"revision:{target_base}", "0")
    updates: dict[str, str] = {}
    if target_base != source_base:
        if observed_state is not None and observed_state not in {StageState.DONE, StageState.SKIPPED}:
            updates[source_field] = StageState.PENDING.value if rollback_from_stage else StageState.RETRY_SCHEDULED.value
        expected_fields = {source_field: observed_state.value} if observed_state is not None else {}
    else:
        target_expected = observed_state
        expected_fields = {}
    next_target_state = (
        StageState.RETRY_SCHEDULED
        if target_expected not in {StageState.DONE, StageState.SKIPPED}
        else target_expected
    )
    scoped_target = (
        f"{target_base}:{target_lang}"
        if target_base in {"final_concat", "publish"} and target_lang and target_lang != "vi"
        else target_base if target_base not in _LANGUAGE_LANE_STAGES else target.stage
    )
    if not await blackboard.schedule_stage_recovery(
        job_id, scoped_target, target_expected,
        next_state=next_target_state,
        payload=payload,
        updates=updates or None,
        expected_fields=expected_fields or None,
        automatic_parent=True,
        allow_done_state=(target_base == source_base and observed_state == StageState.DONE),
        observed_revision=target_observed_rev,
    ):
        return False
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
    parent_fields = await blackboard.get_job_fields(job_id)
    if parent_fields.get("pipeline_slot_released") == "true":
        return False
    detected = _detect_stage_language(fields, stage) if fields else None
    lang = detected or await _get_job_language(blackboard, job_id, fields)
    source_stage = stage
    source_base = source_stage.split(":", 1)[0]
    source_lang = _stage_language(source_stage, lang)
    observed_revision = parent_fields.get(f"revision:{source_base}", "0")
    observed_state = await blackboard.get_stage_state(
        job_id, source_stage, chunk_index=chunk_index, language=source_lang
    )
    rollback_from_stage = None

    if fields is not None:
        clf_input = await _build_startup_classifier_input(
            redis,
            job_id=job_id,
            item_id=item_id,
            stage=stage,
            fields=fields,
            language=lang,
            chunk_index=chunk_index,
            queue_cache=queue_cache,
        )
        decision = classify(clf_input)

        if decision.decision_type in {
            ClassifierDecisionType.SKIP,
            ClassifierDecisionType.CLEANUP_STALE_QUEUE_STATE,
            ClassifierDecisionType.DEFER_WAITING_PREREQUISITE,
            ClassifierDecisionType.TERMINAL_FAILURE,
        }:
            # Startup can overlap live writers. Only periodic recovery may clean or
            # mark a hold, using a fresh snapshot and the fenced queue mutation.
            return False

        if decision.decision_type == ClassifierDecisionType.ROLLBACK_TO_STAGE:
            rollback_from_stage = stage
            stage = (decision.rollback_target or stage).split(":", 1)[0]

    target = await choose_artifact_resume_target(
        redis,
        job_id=job_id,
        current_stage=stage,
        chunk_index=chunk_index,
        language=lang,
        require_final_done_for_publish=True,
    )
    if target.stage == "publish" and not await _publish_admission_ready(
        blackboard, job_id, lang
    ):
        return False
    if target.stage == "audio_chunk":
        parent = await blackboard.get_job_fields(job_id)
        if parent.get("audio_replay_source_dir"):
            return await blackboard.schedule_missing_audio_replay(job_id, parent, resume=True)
    payload = build_queue_payload_for_stage(
        target.stage,
        job_id=job_id,
        chunk_index=chunk_index if target.scope != "job" else None,
        language=lang,
    )
    target_base = target.stage.split(":", 1)[0]
    target_lang = _stage_language(target.stage, lang)
    if target.scope == "chunk" and target_base == source_base:
        scoped_target = f"{target_base}:{target_lang}" if target_base == "overlay_chunk" and target_lang and target_lang != "vi" else target_base
        if not await blackboard.schedule_stage_recovery(
            job_id, scoped_target, observed_state,
            next_state=StageState.RETRY_SCHEDULED if observed_state not in {None, StageState.DONE, StageState.SKIPPED} else (observed_state or StageState.RETRY_SCHEDULED),
            chunk_index=chunk_index,
            payload=payload,
            automatic_parent=True,
            observed_revision=observed_revision,
        ):
            return False
    else:
        target_rev = parent_fields.get(f"revision:{target_base}", "0")
        target_chunk = chunk_index if target.scope == "chunk" else None
        target_expected = await blackboard.get_stage_state(
            job_id, target.stage, chunk_index=target_chunk, language=target_lang
        )
        scoped_target = (
            f"{target_base}:{target_lang}"
            if target_base in {"overlay_chunk", "final_concat", "publish"} and target_lang and target_lang != "vi"
            else target_base
        )
        if await blackboard.get_stage_state(job_id, source_stage, chunk_index=chunk_index, language=source_lang) != observed_state:
            return False
        if (await blackboard.get_job_fields(job_id)).get(f"revision:{source_base}", "0") != observed_revision:
            return False
        if not await blackboard.schedule_stage_recovery(
            job_id, scoped_target, target_expected,
            next_state=StageState.RETRY_SCHEDULED if target_expected not in {StageState.DONE, StageState.SKIPPED} else target_expected,
            chunk_index=target_chunk,
            payload=payload,
            automatic_parent=True,
            observed_revision=target_rev,
        ):
            return False
        if observed_state is not None and observed_state not in {StageState.DONE, StageState.SKIPPED}:
            next_src = StageState.PENDING if rollback_from_stage else StageState.RETRY_SCHEDULED
            if next_src != observed_state:
                await blackboard.set_stage_state(
                    job_id, source_stage, observed_state, next_src,
                    chunk_index=chunk_index, language=source_lang,
                )
        await blackboard.set_chunk_fields(job_id, chunk_index, {"queue_state": QueueState.QUEUED.value})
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
    parent_fields = await blackboard.get_job_fields(job_id)
    if parent_fields.get("pipeline_slot_released") == "true":
        return False
    detected = _detect_stage_language(fields, stage) if fields else None
    lang = detected or await _get_job_language(blackboard, job_id, fields)
    source_stage = stage
    source_base = source_stage.split(":", 1)[0]
    source_lang = _stage_language(source_stage, lang)
    observed_revision = parent_fields.get(f"revision:{source_base}", "0")
    observed_state = await blackboard.get_stage_state(
        job_id, source_stage, chunk_index=chunk_index, segment_index=segment_index, language=source_lang
    )
    rollback_from_stage = None

    if fields is not None:
        clf_input = await _build_startup_classifier_input(
            redis,
            job_id=job_id,
            item_id=item_id,
            stage=stage,
            fields=fields,
            language=lang,
            chunk_index=chunk_index,
            segment_index=segment_index,
            queue_cache=queue_cache,
        )
        decision = classify(clf_input)

        if decision.decision_type in {
            ClassifierDecisionType.SKIP,
            ClassifierDecisionType.CLEANUP_STALE_QUEUE_STATE,
            ClassifierDecisionType.DEFER_WAITING_PREREQUISITE,
            ClassifierDecisionType.TERMINAL_FAILURE,
        }:
            # Startup can overlap live writers. Only periodic recovery may clean or
            # mark a hold, using a fresh snapshot and the fenced queue mutation.
            return False

        if decision.decision_type == ClassifierDecisionType.ROLLBACK_TO_STAGE:
            rollback_from_stage = stage
            stage = (decision.rollback_target or stage).split(":", 1)[0]

    target = await choose_artifact_resume_target(
        redis,
        job_id=job_id,
        current_stage=stage,
        chunk_index=chunk_index,
        segment_index=segment_index,
        language=lang,
        require_final_done_for_publish=True,
    )
    if target.stage == "publish" and not await _publish_admission_ready(
        blackboard, job_id, lang
    ):
        return False
    if target.stage == "audio_chunk":
        parent = await blackboard.get_job_fields(job_id)
        if parent.get("audio_replay_source_dir"):
            return await blackboard.schedule_missing_audio_replay(job_id, parent, resume=True)
    payload = build_queue_payload_for_stage(
        target.stage,
        job_id=job_id,
        chunk_index=chunk_index if target.scope != "job" else None,
        segment_index=segment_index if target.scope == "segment" else None,
        language=lang,
    )
    target_base = target.stage.split(":", 1)[0]
    target_lang = _stage_language(target.stage, lang)
    if target.scope == "segment" and target_base == source_base:
        scoped_target = f"{target_base}:{target_lang}" if target_base == "tts" and target_lang and target_lang != "vi" else target_base
        if not await blackboard.schedule_stage_recovery(
            job_id, scoped_target, observed_state,
            next_state=StageState.RETRY_SCHEDULED if observed_state not in {None, StageState.DONE, StageState.SKIPPED} else (observed_state or StageState.RETRY_SCHEDULED),
            chunk_index=chunk_index,
            segment_index=segment_index,
            payload=payload,
            automatic_parent=True,
            observed_revision=observed_revision,
        ):
            return False
    else:
        target_rev = parent_fields.get(f"revision:{target_base}", "0")
        target_chunk = chunk_index if target.scope in {"chunk", "segment"} else None
        target_seg = segment_index if target.scope == "segment" else None
        target_expected = await blackboard.get_stage_state(
            job_id, target.stage, chunk_index=target_chunk, segment_index=target_seg, language=target_lang
        )
        scoped_target = (
            f"{target_base}:{target_lang}"
            if target_base in {"tts", "overlay_chunk", "final_concat", "publish"} and target_lang and target_lang != "vi"
            else target_base
        )
        if await blackboard.get_stage_state(job_id, source_stage, chunk_index=chunk_index, segment_index=segment_index, language=source_lang) != observed_state:
            return False
        if (await blackboard.get_job_fields(job_id)).get(f"revision:{source_base}", "0") != observed_revision:
            return False
        if not await blackboard.schedule_stage_recovery(
            job_id, scoped_target, target_expected,
            next_state=StageState.RETRY_SCHEDULED if target_expected not in {StageState.DONE, StageState.SKIPPED} else target_expected,
            chunk_index=target_chunk,
            segment_index=target_seg,
            payload=payload,
            automatic_parent=True,
            observed_revision=target_rev,
        ):
            return False
        if observed_state is not None and observed_state not in {StageState.DONE, StageState.SKIPPED}:
            next_src = StageState.PENDING if rollback_from_stage else StageState.RETRY_SCHEDULED
            if next_src != observed_state:
                await blackboard.set_stage_state(
                    job_id, source_stage, observed_state, next_src,
                    chunk_index=chunk_index, segment_index=segment_index,
                    language=source_lang,
                )
        await blackboard.set_segment_fields(job_id, chunk_index, segment_index, {"queue_state": QueueState.QUEUED.value})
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
    """Read shared state directly; prefer an active suffix for language lanes."""
    if base.removesuffix("_state") not in _LANGUAGE_LANE_STAGES:
        return fields.get(base, "")
    active_states = {"running", "retry_scheduled", "failed"}
    for key, val in fields.items():
        if key.startswith(f"{base}:") and val in active_states:
            return val
    base_val = fields.get(base, "")
    if base_val in active_states:
        return base_val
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
                if stage == 'audio_chunk' and fields.get('audio_replay_source_dir'):
                    try:
                        resumed_items += await BlackboardClient(redis).schedule_missing_audio_replay(jid, fields, resume=True)
                    except Exception:
                        logger.exception('startup_resume: cannot restore audio replay for job=%s', jid)
                        failed_items += 1
                    continue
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
