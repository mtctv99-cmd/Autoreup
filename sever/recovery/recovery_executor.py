"""Recovery execution — dispatches classifier decisions, requeues, rollbacks.

Extracted from recovery_worker.py.  Module-level functions take ``redis``,
``blackboard``, and ``event_emitter`` as first arguments.
"""

from __future__ import annotations

import json
import logging
import re
import time
import uuid
from typing import Any, Optional

import redis.asyncio as aioredis

from sever.core.blackboard import BlackboardClient
from sever.core.contracts import (
    QUEUE_ITEM_SCHEMAS,
    QueueItemScope,
    normalize_target_languages,
    recovery_item_aliases,
    recovery_item_identity,
    validate_queue_item,
)
from sever.core.enums import TERMINAL_JOB_STATUSES, JobStatus, StageState
from sever.core.event_emitter import EventEmitter
from sever.core.keys import chunk_key, job_key, lang_field, recovery_lock_key, segment_key
from sever.core.stage_readiness import check_stage_readiness, choose_artifact_resume_target
from sever.recovery.audit import write_audit_trail
from sever.recovery.candidate_builder import (
    PIPELINE_STAGES,
    ROLLBACK_FLOOR,
    queue_contains_item,
    clear_queued_state_for_key,
)
from sever.recovery.classifier import (
    ClassifierDecision,
    ClassifierDecisionType,
    _rollback_target,
)
from sever.recovery.models import QueueState, RecoveryAction, RecoveryCandidate, RuntimeState
from sever.recovery.parent_hold import automatic_recovery_allowed
from sever.telemetry.client import track

logger = logging.getLogger(__name__)

# === Recovery Executor ==========================

# Regex patterns (same as candidate_builder — needed for _rollback_chunk_segment_states).
_CHUNK_KEY_RE = re.compile(
    r"^job:(?P<job_id>[^:]+):chunk:(?P<chunk_index>\d+)$"
)
_SEGMENT_KEY_RE = re.compile(
    r"^job:(?P<job_id>[^:]+):chunk:(?P<chunk_index>\d+):segment:(?P<segment_index>\d+)$"
)

_RECOVERY_LOCK_TTL = 30
_MAX_STT_SAME_STAGE_RECOVERY_ATTEMPTS = 3
_MAX_TRANSLATE_RECOVERY_ATTEMPTS = 3

# Self-heal: SET NX mark (per re-emitted tts item, via BlackboardClient's
# distributed lock) guarding against double emission across concurrent heal
# invocations. TTL-bounded so a later, genuinely-needed re-emission is never
# blocked forever.
# Short enough that a popped/lost TTS item can be re-emitted by the next
# recovery pass; enqueue_stage_item dedup still prevents duplicate queue rows.
_TTS_REEMIT_MARK_TTL_SECONDS = 180
_TTS_REEMIT_MARK_HOLDER = "recovery_self_heal"


# ------------------------------------------------------------------
# Public entry — called from RecoveryWorker.run()
# ------------------------------------------------------------------


async def execute_decision(
    redis: aioredis.Redis,
    blackboard: BlackboardClient,
    event_emitter: Optional[EventEmitter],
    decision: ClassifierDecision,
    candidate: RecoveryCandidate,
) -> None:
    """Dispatch a ``ClassifierDecision`` to the appropriate execution path.

    Recovery may requeue, rollback, defer, or terminal-fail work.
    It MUST NOT mark business stages as ``done`` — that is owned by workers.
    """
    dependency_operation = decision.decision_type == ClassifierDecisionType.PROMOTE_FROM_DEPENDENCY or (
        decision.decision_type == ClassifierDecisionType.SKIP
        and ("waiting for dependency target" in decision.reason or "waiting for target recovery" in decision.reason)
    )
    if not await _candidate_recovery_allowed(
        blackboard, candidate, publish_dependency=dependency_operation,
    ):
        return
    logger.debug(
        "classifier decision: item=%s stage=%s decision=%s reason=%s rollback=%s",
        candidate.item_id,
        candidate.stage,
        decision.decision_type.value,
        decision.reason[:100],
        decision.rollback_target,
    )

    if decision.decision_type == ClassifierDecisionType.SKIP:
        logger.debug(
            "classifier skip item_id=%s stage=%s reason=%s",
            candidate.item_id,
            candidate.stage,
            decision.reason,
        )
        # If this candidate is blocked waiting on an earlier series episode,
        # proactively diagnose and heal the blocker so the series unblocks!
        if "waiting for dependency target" in decision.reason or "waiting for target recovery" in decision.reason:
            try:
                from sever.recovery.series_doctor import check_and_heal_series_dependency
                job_data = await blackboard.get_job_fields(candidate.job_id)
                target_id = job_data.get("waiting_for_job_id")
                series_key = job_data.get("series_key") or job_data.get("source_id") or ""
                if target_id and series_key:
                    await check_and_heal_series_dependency(
                        blackboard, redis, target_id, series_key, waiting_job_id=candidate.job_id
                    )
            except Exception as exc:
                logger.warning("Series doctor failed during skip resolution: %s", exc)
        return

    if decision.decision_type == ClassifierDecisionType.CLEANUP_STALE_QUEUE_STATE:
        logger.info(
            "classifier cleanup_stale_queue_state item_id=%s stage=%s reason=%s",
            candidate.item_id,
            candidate.stage,
            decision.reason,
        )
        # A missing-at-snapshot decision is not permission to delete any row.
        from sever.recovery.snapshot import RecoverySnapshotBuilder

        target = _target_candidate(candidate, candidate.stage)
        stage = _compatible_target_stage(candidate, candidate.stage)
        if target.segment_index is not None and target.chunk_index is not None:
            scope = segment_key(target.job_id, target.chunk_index, target.segment_index)
            fields = await blackboard.get_segment_fields(target.job_id, target.chunk_index, target.segment_index)
        elif target.chunk_index is not None:
            scope = chunk_key(target.job_id, target.chunk_index)
            fields = await blackboard.get_chunk_fields(target.job_id, target.chunk_index)
        else:
            scope = job_key(target.job_id)
            fields = await blackboard.get_job_fields(target.job_id)
        queue_cache = {}
        await blackboard.clear_missing_queue_state(
            target.job_id, stage, candidate.item_id, scope, fields,
            lambda tx, lane, revision: RecoverySnapshotBuilder(tx, blackboard, queue_cache).queue_contains_item(
                lane, scope if target.chunk_index is not None else target.job_id, revision,
            ), observed_revision=candidate.observed_revision,
        )
        return

    if decision.decision_type == ClassifierDecisionType.DEFER_WAITING_PREREQUISITE:
        logger.info(
            "classifier defer item_id=%s stage=%s reason=%s",
            candidate.item_id,
            candidate.stage,
            decision.reason,
        )
        target_candidate = _target_candidate(candidate, candidate.stage)
        if not await _mark_candidate_deferred(
            blackboard, target_candidate, _compatible_target_stage(candidate, candidate.stage), decision.reason,
            observed_revision=candidate.observed_revision,
        ):
            return
        audit_action = RecoveryAction(
            candidate=candidate,
            action_type="defer",
            target_stage=candidate.stage,
            reason=decision.reason,
        )
        await write_audit_trail(redis, audit_action)
        # A job-scope translate item deferred while translated_segments already
        # persist means tts items were lost — self-heal instead of deferring
        # forever (the deferred marker stays: readiness for translate is still
        # owned by the chunk stt states, and the pipeline proceeds via tts).
        if candidate.stage.split(":", 1)[0] == "translate":
            await _run_tts_reemit_heal(redis, blackboard, candidate)
        return

    if decision.decision_type == ClassifierDecisionType.TERMINAL_FAILURE:
        logger.warning(
            "classifier terminal_failure item_id=%s stage=%s reason=%s",
            candidate.item_id,
            candidate.stage,
            decision.reason,
        )
        if not await _mark_candidate_terminal_failure(
            redis, blackboard, candidate, decision.reason, fail_parent=True,
        ):
            return
        audit_action = RecoveryAction(
            candidate=candidate,
            action_type="terminal_failure",
            target_stage=candidate.stage,
            reason=decision.reason,
        )
        await write_audit_trail(redis, audit_action)
        return

    if decision.decision_type == ClassifierDecisionType.REQUEUE_SAME_STAGE:
        if candidate.error_code == 'QueueGap' and candidate.observed_revision is not None:
            stage = _compatible_target_stage(candidate, candidate.stage)
            job_status = await blackboard.get_job_status(candidate.job_id)
            if job_status in TERMINAL_JOB_STATUSES and job_status != JobStatus.UPLOADING:
                return
            if not await _candidate_recovery_allowed(blackboard, candidate):
                return
            expected_state = await blackboard.get_stage_state(
                candidate.job_id, stage, chunk_index=candidate.chunk_index, segment_index=candidate.segment_index
            )
            if expected_state is not None and expected_state not in {StageState.PENDING, StageState.RETRY_SCHEDULED}:
                return
            readiness = await check_stage_readiness(
                blackboard, candidate.job_id, stage,
                chunk_index=candidate.chunk_index, segment_index=candidate.segment_index,
            )
            if not readiness.ready:
                return
            await blackboard.schedule_stage_recovery(
                candidate.job_id, stage, expected_state,
                next_state=StageState.RETRY_SCHEDULED,
                chunk_index=candidate.chunk_index, segment_index=candidate.segment_index,
                payload=await _build_queue_payload(blackboard, candidate, stage),
                automatic_parent=True, require_missing_delivery=True, observed_revision=candidate.observed_revision,
            )
            return
        if candidate.stage == "audio_chunk" and candidate.error_code == "NVENCCapacityError":
            from sever.core.keys import read_stage_retry_at

            fields = await blackboard.get_job_fields(candidate.job_id)
            if read_stage_retry_at(fields, "audio_chunk") > time.time():
                return
            await blackboard.schedule_stage_recovery(
                candidate.job_id, "audio_chunk", StageState.RETRY_SCHEDULED,
                payload={"job_id": candidate.job_id, "item_id": candidate.job_id,
                         "revision": candidate.observed_revision or fields.get("revision:audio_chunk", "0")},
                expected_fields={"error_code": "NVENCCapacityError",
                                 "stage_retry_at:audio_chunk": fields.get("stage_retry_at:audio_chunk", "")},
                clear_fields=("stage_retry_at:audio_chunk",), automatic_parent=True,
            )
            return
        action = RecoveryAction(
            candidate=candidate,
            action_type="retry_same_stage",
            target_stage=decision.stage,
            reason=decision.reason,
        )
        action = await _refine_action_with_artifacts(redis, blackboard, action)
        if decision.translation_revision is None:
            await _execute_recovery(redis, blackboard, event_emitter, action)
        else:
            await _execute_recovery(redis, blackboard, event_emitter, action,
                                    translation_revision=decision.translation_revision)
        return

    if decision.decision_type == ClassifierDecisionType.ROLLBACK_TO_STAGE:
        rollback_target_stage = decision.rollback_target or decision.stage
        action = RecoveryAction(
            candidate=candidate,
            action_type="rollback",
            target_stage=rollback_target_stage,
            reason=decision.reason,
        )
        action = await _refine_action_with_artifacts(redis, blackboard, action)
        await _execute_recovery(redis, blackboard, event_emitter, action)
        return

    if decision.decision_type == ClassifierDecisionType.PROMOTE_FROM_DEPENDENCY:
        await _promote_from_dependency(redis, blackboard, candidate, decision)
        return

    logger.warning(
        "classifier unknown decision type %s for item_id=%s",
        decision.decision_type,
        candidate.item_id,
    )


async def _promote_from_dependency(
    redis: aioredis.Redis,
    blackboard: BlackboardClient,
    candidate: RecoveryCandidate,
    decision: ClassifierDecision,
) -> None:
    """Re-enqueue a publish candidate whose dependency just resolved."""
    if not await _candidate_recovery_allowed(blackboard, candidate, publish_dependency=True):
        return
    wait_fields = (
        "waiting_for_dependency", "waiting_for_reason", "waiting_for_job_id",
        "waiting_for_episode", "waiting_since", "series_stall_detected",
        "series_blocking_downstream",
    )
    current_state = await blackboard.get_stage_state(
        candidate.job_id, candidate.stage,
    )
    if current_state != StageState.RETRY_SCHEDULED:
        if not await _candidate_recovery_allowed(blackboard, candidate, publish_dependency=True):
            return
        await blackboard.clear_job_fields(candidate.job_id, wait_fields)
        logger.debug(
            "promote_from_dependency: state diverged for job %s (%s) — skipping requeue",
            candidate.job_id,
            current_state.value if current_state else "<missing>",
        )
        audit_action = RecoveryAction(
            candidate=candidate,
            action_type="promote_from_dependency_skipped",
            target_stage=candidate.stage,
            reason=decision.reason,
        )
        await write_audit_trail(redis, audit_action)
        return
    payload = await _build_queue_payload(blackboard, candidate, candidate.stage)
    if not await _candidate_recovery_allowed(blackboard, candidate, publish_dependency=True):
        return
    # Keep the exact wait/target evidence through the final fresh hold check.
    await blackboard.clear_job_fields(candidate.job_id, wait_fields)
    await blackboard.enqueue_stage_item(candidate.stage, payload)
    logger.info(
        "promote_from_dependency: requeued job %s to %s (%s)",
        candidate.job_id,
        candidate.stage,
        decision.reason,
    )
    audit_action = RecoveryAction(
        candidate=candidate,
        action_type="promote_from_dependency",
        target_stage=candidate.stage,
        reason=decision.reason,
    )
    await write_audit_trail(redis, audit_action)


# ------------------------------------------------------------------
# Recovery execution (core)
# ------------------------------------------------------------------


# === Decision Execution =======================

async def _candidate_recovery_allowed(
    blackboard: BlackboardClient, candidate: RecoveryCandidate, *, publish_dependency: bool = False,
) -> bool:
    is_parent = candidate.chunk_index is None and candidate.segment_index is None
    return await automatic_recovery_allowed(
        blackboard, candidate.job_id,
        require_parent=not is_parent,
        publish_dependency_stage=candidate.stage if is_parent and publish_dependency else None,
    )


async def _execute_recovery(
    redis: aioredis.Redis,
    blackboard: BlackboardClient,
    event_emitter: Optional[EventEmitter],
    action: RecoveryAction,
    *, translation_revision: str | None = None,
) -> None:
    """Execute a recovery action: acquire dedup lock, requeue, update state, audit.

    Uses Redis ``SET NX`` to acquire a per-item recovery lock (TTL 30s) so
    that concurrent RecoveryWorker instances cannot double-recover the same item.

    Same-stage retries commit admission, enqueue and retry accounting atomically.
    Rollback enqueue must be accepted before resetting state or artifacts.
    """
    candidate = action.candidate
    if not await _candidate_recovery_allowed(blackboard, candidate):
        return

    instance_id = uuid.uuid4().hex
    lock_key = recovery_lock_key(recovery_item_identity(candidate.stage, candidate.item_id))
    acquired = await redis.set(lock_key, instance_id, nx=True, ex=_RECOVERY_LOCK_TTL)
    if not acquired:
        logger.debug(
            "execute_recovery: lock not acquired for item_id=%s — skipping",
            candidate.item_id,
        )
        return

    try:
        try:
            # Direct callers and decisions queued before a hold must both stop.
            if not await _candidate_recovery_allowed(blackboard, candidate):
                return
            if action.action_type == "terminal_failure":
                logger.warning(
                    "execute_recovery: terminal_failure item_id=%s stage=%s reason=%s",
                    candidate.item_id,
                    candidate.stage,
                    action.reason,
                )
                if await _mark_candidate_terminal_failure(redis, blackboard, candidate, action.reason):
                    await write_audit_trail(redis, action)
                return

            if candidate.error_code == "BilibiliProfileExpiredError":
                await _handle_profile_swap(redis, blackboard, candidate)

            target_stage = _compatible_target_stage(candidate, action.target_stage)
            target_candidate = _target_candidate(candidate, target_stage)
            target_is_job_sibling = (
                target_stage.partition(":")[0] in {"final_concat", "publish"}
                and candidate.stage.partition(":")[0] in {"final_concat", "publish"}
                and candidate.chunk_index is None and candidate.segment_index is None
                and target_candidate.chunk_index is None and target_candidate.segment_index is None
            )
            job_status = await blackboard.get_job_status(candidate.job_id) if target_is_job_sibling else None
            if job_status in TERMINAL_JOB_STATUSES and job_status != JobStatus.UPLOADING:
                return
            uploading_sibling_recovery = target_is_job_sibling and job_status == JobStatus.UPLOADING

            readiness = await check_stage_readiness(
                blackboard,
                target_candidate.job_id,
                target_stage,
                chunk_index=target_candidate.chunk_index,
                segment_index=target_candidate.segment_index,
            )
            if not await _candidate_recovery_allowed(blackboard, candidate):
                return
            if not readiness.ready:
                logger.info(
                    "execute_recovery: target stage not ready item_id=%s target_stage=%s reason=%s",
                    target_candidate.item_id,
                    target_stage,
                    readiness.reason,
                )
                if await _mark_candidate_deferred(
                    blackboard, target_candidate, target_stage, readiness.reason,
                    observed_revision=candidate.observed_revision if candidate.stage == target_stage else None,
                ):
                    await write_audit_trail(redis, action)
                return

            if (
                action.action_type != "rollback"
                and candidate.stage == target_stage
                and candidate.chunk_index == target_candidate.chunk_index
                and candidate.segment_index == target_candidate.segment_index
                and await _skip_stale_done_candidate(redis, blackboard, target_candidate, target_stage)
            ):
                return

            if target_stage == candidate.stage == "translate" and action.action_type != "rollback":
                fields = await blackboard.get_job_fields(candidate.job_id)
                revision = fields.get("revision:translate", "")
                if translation_revision is not None and translation_revision != revision:
                    return
                if fields.get("error_code") == "TranslationProviderReview":
                    return
                retry_at = fields.get("translation_retry_at")
                if translation_revision is not None and not retry_at:
                    return
                if fields.get("error_code") == "TranslationProviderWait" or retry_at:
                    try:
                        now = time.time()
                        if not retry_at or float(retry_at) > now:
                            return
                        started = float(fields.get("translation_wait_started_at") or now)
                    except (TypeError, ValueError):
                        return
                    state = await blackboard.get_stage_state(candidate.job_id, target_stage)
                    if state not in {StageState.RUNNING, StageState.RETRY_SCHEDULED}:
                        return
                    expected_fields = {"translation_retry_at": retry_at, "error_code": fields.get("error_code", ""),
                                       "revision:translate": revision}
                    if now >= started + 86400:
                        await blackboard.schedule_stage_recovery(
                            candidate.job_id, target_stage, state,
                            next_state=StageState.FAILED, automatic_parent=True,
                            expected_fields=expected_fields,
                            updates={"error_code": "TranslationProviderReview", "translation_retry_at": "",
                                     "error_message": "provider wait expired without translation progress"},
                        )
                        return
                    if fields.get("error_code") == "TranslationProviderProbeQueued" and await queue_contains_item(
                        redis, "translate", candidate.item_id,
                    ):
                        return
                    payload = await _build_queue_payload(blackboard, target_candidate, target_stage)
                    accepted = await blackboard.schedule_stage_recovery(
                        candidate.job_id, target_stage, state,
                        payload=payload, automatic_parent=True, expected_fields=expected_fields,
                        updates={"error_code": "TranslationProviderProbeQueued"},
                    )
                    if accepted:
                        await write_audit_trail(redis, action)
                    return

            retry_limit = None
            if action.action_type == "retry_same_stage":
                from sever.config.static import get_recovery_item_retry_attempts

                aliases = recovery_item_aliases(
                    candidate.stage, candidate.item_id,
                    languages=normalize_target_languages(await blackboard.get_job_fields(candidate.job_id)),
                )
                attempts = []
                for alias in aliases:
                    try:
                        attempts.append(int(await redis.get(f"retry:attempt:{alias}") or 0))
                    except (TypeError, ValueError):
                        attempts.append(0)
                retry_attempt = max(attempts, default=0)
                retry_limit = get_recovery_item_retry_attempts()
                if retry_attempt >= retry_limit:
                    reason = f"retry storm limit ({retry_attempt}) reached {retry_limit}"
                    if await _mark_candidate_terminal_failure(redis, blackboard, candidate, reason):
                        await write_audit_trail(redis, RecoveryAction(
                            candidate=candidate,
                            action_type="terminal_failure",
                            target_stage=candidate.stage,
                            reason=reason,
                        ))
                    return

            # Build/validate payload before destructive rollback cleanup. Redis
            # enqueue remains the commit point: a failed enqueue must not reset
            # upstream state or discard artifacts.
            payload = await _build_queue_payload(blackboard, target_candidate, target_stage)
            base_target_stage = target_stage.split(":", 1)[0] if ":" in target_stage else target_stage
            if base_target_stage == "final_concat" or uploading_sibling_recovery:
                # The state comparison and lease exclusion must share the same
                # atomic enqueue commit. This also seeds absent uploading
                # publish lanes without exposing a queue row before the CAS.
                current = await blackboard.get_stage_state(target_candidate.job_id, target_stage)
                if uploading_sibling_recovery and current is None and candidate.error_code != "QueueGap":
                    return
                expected_fields = (
                    {"status": JobStatus.UPLOADING.value}
                    if uploading_sibling_recovery else {}
                )
                if current == StageState.DONE:
                    if action.action_type != "rollback" or base_target_stage != "final_concat":
                        return
                    from pathlib import Path
                    from sever.core.ffmpeg import FFmpegRunner
                    fields = await blackboard.get_job_fields(target_candidate.job_id)
                    artifact_field = lang_field("final_video_path", target_candidate.language)
                    path = fields.get(artifact_field, "")
                    expected_fields.update({artifact_field: path, "updated_at": fields.get("updated_at", "")})
                    if path and Path(path).is_file() and await FFmpegRunner().has_video_stream(path):
                        return
                if not await _candidate_recovery_allowed(blackboard, candidate):
                    return
                accepted = await blackboard.schedule_stage_recovery(
                    target_candidate.job_id, target_stage, current, payload=payload,
                    expected_fields=expected_fields, automatic_parent=True,
                    retry_item_id=candidate.item_id if retry_limit is not None else None,
                    retry_limit=retry_limit,
                )
                if not accepted:
                    return
                await _mark_interrupted_job_running(blackboard, target_candidate.job_id)
                await _increment_candidate_retry_count(redis, blackboard, target_candidate)
                await write_audit_trail(redis, action)
                return
            if not await _candidate_recovery_allowed(blackboard, candidate):
                return
            if base_target_stage in {"download", "watermark", "audio_chunk"}:
                job = await blackboard.get_job_fields(candidate.job_id)
                if any(job.get(lang_field("publish_state", lang)) == StageState.DONE.value
                       for lang in normalize_target_languages(job)):
                    reason = "upstream replay would reset an already published lane"
                    if await _mark_candidate_deferred(blackboard, candidate, candidate.stage, reason,
                                                      observed_revision=candidate.observed_revision):
                        await write_audit_trail(redis, RecoveryAction(candidate, "defer", candidate.stage, reason))
                    return
            if (action.action_type == "rollback" and base_target_stage in {"overlay_chunk", "tts"}
                    and candidate.stage == target_stage and candidate.error_code == "ArtifactMissing"):
                # A missing artifact needs only its own lane reset.
                from pathlib import Path
                from sever.core.ffmpeg import FFmpegRunner

                ffmpeg = FFmpegRunner()
                if base_target_stage == "tts":
                    fields = await blackboard.get_segment_fields(candidate.job_id, candidate.chunk_index, candidate.segment_index)
                    path_field = lang_field("audio_path", candidate.language)
                    probe = ffmpeg.has_audio_stream
                else:
                    fields = await blackboard.get_chunk_fields(candidate.job_id, candidate.chunk_index)
                    path_field = lang_field("overlay_chunk_path", candidate.language)
                    probe = ffmpeg.has_video_stream
                path = fields.get(path_field, "")
                if path and Path(path).is_file() and await probe(path):
                    return
                if not await blackboard.schedule_stage_recovery(
                    candidate.job_id, target_stage, StageState.DONE, payload=payload, automatic_parent=True,
                    chunk_index=candidate.chunk_index, segment_index=candidate.segment_index,
                    expected_fields={path_field: path}, clear_fields=(path_field,),
                ):
                    return
                await _increment_candidate_retry_count(redis, blackboard, target_candidate)
                await write_audit_trail(redis, action)
                return
            if action.action_type == "rollback":
                enqueued = await blackboard.enqueue_stage_item(base_target_stage, payload)
                if enqueued <= 0:
                    return
                if not await _candidate_recovery_allowed(blackboard, candidate):
                    return
                await _cleanup_after_rollback(redis, blackboard, target_candidate, target_stage)
                await _reset_target_stage_for_requeue(blackboard, target_candidate, target_stage)
                await _heal_rollback_with_persisted_translations(redis, blackboard, candidate, target_stage)
                await _clear_candidate_error_fields(blackboard, target_candidate)
                await _clear_candidate_deferred_fields(blackboard, target_candidate)
            else:
                resume_requeue = (
                    target_candidate.chunk_index is None
                    and target_candidate.segment_index is None
                    and target_stage in {"download", "audio_chunk"}
                )
                if not await _mark_candidate_retry_scheduled(
                    blackboard, target_candidate, payload=payload,
                    retry_item_id=candidate.item_id if retry_limit is not None else None,
                    retry_limit=retry_limit,
                    allow_done_state=resume_requeue,
                ):
                    return
                if resume_requeue:
                    await _reset_job_resume_target_for_requeue(blackboard, target_candidate, target_stage)

            logger.info(
                "execute_recovery: requeued item_id=%s to stage=%s action=%s",
                candidate.item_id,
                target_stage,
                action.action_type,
            )

            await _mark_interrupted_job_running(blackboard, target_candidate.job_id)
            if action.action_type == "rollback":
                count_escalation = True
                # Escalate once per failing chunk, using the *failed* candidate
                # (rollback usually targets a job-scoped stage such as translate,
                # which would otherwise look like a fresh job-level escalation on
                # every single chunk failure).
                chunk_index = getattr(candidate, "chunk_index", None)
                if chunk_index is not None:
                    # A 60-chunk job legitimately rolls a handful of chunks back
                    # for environmental reasons (GPU OOM, disk hiccup). Counting
                    # every retry as a whole-job escalation terminal-fails
                    # healthy jobs, so count each chunk at most once.
                    escalated_key = f"recovery:escalated_chunks:{target_candidate.job_id}"
                    try:
                        count_escalation = bool(await redis.sadd(escalated_key, str(chunk_index)))
                        await redis.expire(escalated_key, 7 * 86400)
                    except Exception:
                        count_escalation = True
                if count_escalation:
                    await redis.hincrby(job_key(target_candidate.job_id), "recovery_escalation_count", 1)
            await _increment_candidate_retry_count(redis, blackboard, target_candidate)
            await _mark_candidate_queued(blackboard, target_candidate)

            await write_audit_trail(redis, action)

        except Exception as exc:
            logger.error(
                "execute_recovery: failed for item_id=%s — %s",
                candidate.item_id,
                exc,
                exc_info=True,
            )
            raise
    finally:
        try:
            # Only delete if we still own the lock
            lua = """
            if redis.call('get', KEYS[1]) == ARGV[1] then
                return redis.call('del', KEYS[1])
            else
                return 0
            end
            """
            await redis.eval(lua, 1, lock_key, instance_id)
        except Exception:
            logger.debug(
                "execute_recovery: failed to release lock for item_id=%s",
                candidate.item_id,
                exc_info=True,
            )


# === Rollback Logic ============================

# ------------------------------------------------------------------
# Retry matrix (legacy — kept for backward compatibility with tests)
# ------------------------------------------------------------------


def decide_recovery_action(candidate: RecoveryCandidate) -> RecoveryAction:
    """Apply the retry matrix to produce a ``RecoveryAction``.

    .. deprecated::
        This function is kept for backward compatibility with legacy tests.
        New code should use :func:`sever.recovery.classifier.classify` directly
        and map the result via :func:`_decision_to_action`.

    See docstring in original ``RecoveryWorker.decide_recovery_action`` for full
    retry-matrix rules.
    """
    stage = candidate.stage
    retry_count = candidate.retry_count

    if candidate.error_code == "BilibiliProfileExpiredError":
        return RecoveryAction(
            candidate=candidate,
            action_type="retry_same_stage",
            target_stage=stage,
            reason=f"Bilibili profile expired at stage {stage} — swapping profile and retrying",
        )

    if candidate.error_code == "QueueGap":
        return RecoveryAction(
            candidate=candidate,
            action_type="retry_same_stage",
            target_stage=stage,
            reason="pending ready item missing from queue — retrying same stage",
        )

    if stage == "tts":
        if candidate.error_message and "Empty translated text" in candidate.error_message:
            return RecoveryAction(
                candidate=candidate,
                action_type="rollback",
                target_stage="translate",
                reason="tts missing translated text — rolling back to translate",
            )
        if retry_count <= 1:
            return RecoveryAction(
                candidate=candidate,
                action_type="retry_same_stage",
                target_stage="tts",
                reason=f"tts retry_count={retry_count} — retrying same stage",
            )
        rollback_target = _rollback_target(stage)
        if rollback_target is None:
            return RecoveryAction(
                candidate=candidate,
                action_type="terminal_failure",
                target_stage=stage,
                reason=f"tts rollback past floor ({ROLLBACK_FLOOR}) — terminal failure",
            )
        return RecoveryAction(
            candidate=candidate,
            action_type="rollback",
            target_stage=rollback_target,
            reason="tts retry_count > 1 — rolling back to translate for text re-generation",
        )

    if (
        stage == "publish"
        and candidate.error_message
        and "Earlier series episode is not ready for upload" in candidate.error_message
    ):
        return RecoveryAction(
            candidate=candidate,
            action_type="retry_same_stage",
            target_stage="publish",
            reason="publish waiting for earlier series episode before upload queue",
        )

    if candidate.error_code == "SeriesStallError":
        # When an earlier series episode stalled across an upload schedule window,
        # forcefully requeue or rollback the stalled stage to unblock downstream uploads.
        return RecoveryAction(
            candidate=candidate,
            action_type="retry_same_stage" if stage in ("publish", "download", "final_concat") else "rollback",
            target_stage=stage if stage in ("publish", "download", "final_concat") else ("audio_chunk" if stage == "stt" else "translate"),
            reason="earlier series episode stalled across upload schedule window — breaking stall for downstream upload",
        )

    if (
        stage == "publish"
        and candidate.error_message
        and "Final video file not found" in candidate.error_message
    ):
        return RecoveryAction(
            candidate=candidate,
            action_type="rollback",
            target_stage="final_concat",
            reason="publish missing final video file — rolling back to final_concat",
        )

    if (
        stage == "final_concat"
        and candidate.error_message
        and "Final video already exists" in candidate.error_message
    ):
        return RecoveryAction(
            candidate=candidate,
            action_type="retry_same_stage",
            target_stage="publish",
            reason="final concat artifact already exists after cleanup — retrying publish",
        )

    if (
        stage == "audio_chunk"
        and candidate.error_message
        and "Error opening input file" in candidate.error_message
        and "No such file or directory" in candidate.error_message
    ):
        return RecoveryAction(
            candidate=candidate,
            action_type="rollback",
            target_stage="download",
            reason="audio_chunk missing source video artifact — rolling back to download",
        )

    if (
        stage == "stt"
        and candidate.error_message
        and "Audio file not found" in candidate.error_message
    ):
        return RecoveryAction(
            candidate=candidate,
            action_type="rollback",
            target_stage="audio_chunk",
            reason="stt missing audio artifact — rolling back to audio_chunk",
        )

    if stage == "translate":
        if retry_count < _MAX_TRANSLATE_RECOVERY_ATTEMPTS:
            return RecoveryAction(
                candidate=candidate,
                action_type="retry_same_stage",
                target_stage="translate",
                reason=(
                    f"translate retry_count={retry_count} below same-stage budget "
                    f"{_MAX_TRANSLATE_RECOVERY_ATTEMPTS} — retrying same stage"
                ),
            )
        rollback_target = _rollback_target(stage)
        if rollback_target is None:
            return RecoveryAction(
                candidate=candidate,
                action_type="terminal_failure",
                target_stage="translate",
                reason=f"translate rollback past floor ({ROLLBACK_FLOOR}) — terminal failure",
            )
        return RecoveryAction(
            candidate=candidate,
            action_type="rollback",
            target_stage=rollback_target,
            reason=(
                f"translate retry_count={retry_count} exhausted same-stage budget "
                f"{_MAX_TRANSLATE_RECOVERY_ATTEMPTS} — rolling back to {rollback_target}"
            ),
        )

    if stage == "stt":
        if retry_count < _MAX_STT_SAME_STAGE_RECOVERY_ATTEMPTS:
            return RecoveryAction(
                candidate=candidate,
                action_type="retry_same_stage",
                target_stage="stt",
                reason=(
                    f"stt retry_count={retry_count} below same-stage budget "
                    f"{_MAX_STT_SAME_STAGE_RECOVERY_ATTEMPTS} — retrying same stage"
                ),
            )
        return RecoveryAction(
            candidate=candidate,
            action_type="terminal_failure",
            target_stage="stt",
            reason=(
                f"stt retry_count={retry_count} exhausted same-stage budget "
                f"{_MAX_STT_SAME_STAGE_RECOVERY_ATTEMPTS} — terminal failure"
            ),
        )

    if retry_count == 0:
        return RecoveryAction(
            candidate=candidate,
            action_type="retry_same_stage",
            target_stage=stage,
            reason=f"first recovery attempt at stage {stage} — retrying same stage",
        )

    if stage in PIPELINE_STAGES:
        stage_idx = PIPELINE_STAGES.index(stage)
        floor_idx = PIPELINE_STAGES.index(ROLLBACK_FLOOR)
        if stage_idx <= floor_idx:
            return RecoveryAction(
                candidate=candidate,
                action_type="retry_same_stage",
                target_stage=stage,
                reason=(
                    f"stage {stage} is at/below rollback floor ({ROLLBACK_FLOOR}) "
                    f"— retrying same stage"
                ),
            )

    rollback_target = _rollback_target(stage)
    if rollback_target is None:
        return RecoveryAction(
            candidate=candidate,
            action_type="terminal_failure",
            target_stage=stage,
            reason=(
                f"rollback from {stage} would go past floor ({ROLLBACK_FLOOR}) "
                f"— terminal failure after {retry_count} attempts"
            ),
        )

    return RecoveryAction(
        candidate=candidate,
        action_type="rollback",
        target_stage=rollback_target,
        reason=(
            f"retry_count={retry_count} at stage {stage} "
            f"— rolling back to {rollback_target}"
        ),
    )


def _decision_to_action(
    candidate: RecoveryCandidate, decision: ClassifierDecision
) -> RecoveryAction:
    """Convert a ``ClassifierDecision`` to a ``RecoveryAction`` for callers using the classifier."""
    if decision.decision_type == ClassifierDecisionType.SKIP:
        return RecoveryAction(
            candidate=candidate,
            action_type="retry_same_stage",
            target_stage=candidate.stage,
            reason=f"skip: {decision.reason}",
        )
    if decision.decision_type == ClassifierDecisionType.REQUEUE_SAME_STAGE:
        return RecoveryAction(
            candidate=candidate,
            action_type="retry_same_stage",
            target_stage=candidate.stage,
            reason=decision.reason,
        )
    if decision.decision_type == ClassifierDecisionType.ROLLBACK_TO_STAGE:
        return RecoveryAction(
            candidate=candidate,
            action_type="rollback",
            target_stage=decision.rollback_target or candidate.stage,
            reason=decision.reason,
        )
    if decision.decision_type == ClassifierDecisionType.TERMINAL_FAILURE:
        return RecoveryAction(
            candidate=candidate,
            action_type="terminal_failure",
            target_stage=candidate.stage,
            reason=decision.reason,
        )
    if decision.decision_type == ClassifierDecisionType.DEFER_WAITING_PREREQUISITE:
        return RecoveryAction(
            candidate=candidate,
            action_type="retry_same_stage",
            target_stage=candidate.stage,
            reason=f"defer: {decision.reason}",
        )
    if decision.decision_type == ClassifierDecisionType.CLEANUP_STALE_QUEUE_STATE:
        return RecoveryAction(
            candidate=candidate,
            action_type="retry_same_stage",
            target_stage=candidate.stage,
            reason=f"cleanup: {decision.reason}",
        )
    if decision.decision_type == ClassifierDecisionType.PROMOTE_FROM_DEPENDENCY:
        return RecoveryAction(
            candidate=candidate,
            action_type="retry_same_stage",
            target_stage=candidate.stage,
            reason=f"promote: {decision.reason}",
        )
    return RecoveryAction(
        candidate=candidate,
        action_type="retry_same_stage",
        target_stage=candidate.stage,
        reason=decision.reason,
    )


def _rollback_target(stage: str) -> Optional[str]:
    """Return the previous pipeline stage for *stage*, or None if at floor.

    Scope-aware: skips targets whose scope is narrower than *stage*'s scope.
    This is the executor's version — uses same-scope check for backward compatibility
    with legacy tests. The classifier has its own implementation with rank-based logic.
    """
    if stage not in PIPELINE_STAGES:
        logger.warning("_rollback_target: unknown stage %r", stage)
        return None

    current_idx = PIPELINE_STAGES.index(stage)
    floor_idx = PIPELINE_STAGES.index(ROLLBACK_FLOOR)
    schema = QUEUE_ITEM_SCHEMAS.get(stage)
    current_scope = schema.scope if schema else None

    for target_idx in range(current_idx - 1, floor_idx - 1, -1):
        target_stage = PIPELINE_STAGES[target_idx]
        target_schema = QUEUE_ITEM_SCHEMAS.get(target_stage)
        if current_scope is None or target_schema is None or target_schema.scope == current_scope:
            return target_stage

    return None


async def _refine_action_with_artifacts(
    redis: aioredis.Redis,
    blackboard: BlackboardClient,
    action: RecoveryAction,
) -> RecoveryAction:
    """Check artifact presence and adjust target stage when artifacts are missing.

    Only applies to retry_same_stage and rollback actions targeting download
    or audio_chunk.  Returns the input action unchanged when artifact
    adjustment is not needed or the requested stage matches.
    """
    if action.action_type == "terminal_failure":
        return action
    if action.action_type == "retry_same_stage" and action.target_stage not in {"download", "audio_chunk"}:
        return action
    if action.action_type == "rollback" and action.target_stage not in {"download", "audio_chunk"}:
        return action

    candidate = action.candidate
    if action.target_stage == "download":
        job_fields = await blackboard.get_job_fields(candidate.job_id)
        # persist_done stores video_path before subtitle erasure finishes. A
        # source file alone cannot advance an unfinished download to watermark,
        # whose readiness requires download DONE. Retry the owning stage instead.
        if job_fields.get("download_state") != StageState.DONE.value:
            return action
    target = await choose_artifact_resume_target(
        redis,
        job_id=candidate.job_id,
        current_stage=candidate.stage,
        chunk_index=candidate.chunk_index,
        segment_index=candidate.segment_index,
        requested_stage=action.target_stage,
        enforce_missing_artifacts=action.action_type == "rollback",
    )
    if target.stage == action.target_stage:
        return action
    action_type = "retry_same_stage" if target.stage == candidate.stage else "rollback"
    return RecoveryAction(
        candidate=candidate,
        action_type=action_type,
        target_stage=target.stage,
        reason=f"{action.reason}; artifact-aware target {target.stage}: {target.reason}",
    )


# ------------------------------------------------------------------
# Execution helpers
# ------------------------------------------------------------------


def _compatible_target_stage(candidate: RecoveryCandidate, stage: str) -> str:
    """Downgrade a SEGMENT-scoped target stage when the candidate lacks segment identity.

    If the candidate has no segment_index, a SEGMENT-scoped target (e.g. tts)
    cannot be meaningfully addressed — downgrade to translate (has chunk_index)
    or audio_chunk (job-scoped only).
    """
    base_stage = stage.split(":", 1)[0] if ":" in stage else stage
    if base_stage == "final_concat" and ":" not in stage and candidate.language != "vi":
        stage = f"{base_stage}:{candidate.language}"
    schema = QUEUE_ITEM_SCHEMAS.get(base_stage)
    if schema is None or schema.scope != QueueItemScope.SEGMENT:
        return stage
    if candidate.chunk_index is not None and candidate.segment_index is not None:
        return stage
    if candidate.chunk_index is not None:
        logger.warning(
            "downgrading segment target %s to translate for chunk-scoped item_id=%s",
            stage,
            candidate.item_id,
        )
        return "translate"
    logger.warning(
        "downgrading segment target %s to audio_chunk for job-scoped item_id=%s",
        stage,
        candidate.item_id,
    )
    return "audio_chunk"


def _target_candidate(candidate: RecoveryCandidate, stage: str) -> RecoveryCandidate:
    """Produce a RecoveryCandidate scoped to the queue item for *stage*.

    The returned candidate has item_id and chunk/segment indices set to match
    the scope required by *stage*'s schema (job, chunk, or segment).
    """
    base_stage = stage.split(":", 1)[0] if ":" in stage else stage
    schema = QUEUE_ITEM_SCHEMAS.get(base_stage)
    if schema is None:
        return candidate
    if schema.scope == QueueItemScope.JOB:
        return RecoveryCandidate(
            job_id=candidate.job_id,
            item_id=candidate.job_id,
            stage=stage,
            queue_state=candidate.queue_state,
            runtime_state=candidate.runtime_state,
            retry_count=candidate.retry_count,
            recovery_level=candidate.recovery_level,
            last_success_stage=candidate.last_success_stage,
            chunk_index=None,
            segment_index=None,
            error_code=candidate.error_code,
            error_message=candidate.error_message,
            language=stage.split(":", 1)[1] if ":" in stage else candidate.language,
            observed_revision=candidate.observed_revision if base_stage == candidate.stage.split(":", 1)[0] else None,
        )
    if schema.scope == QueueItemScope.CHUNK:
        if candidate.chunk_index is None:
            raise ValueError(f"chunk_index is required to target {stage}")
        return RecoveryCandidate(
            job_id=candidate.job_id,
            item_id=f"job:{candidate.job_id}:chunk:{candidate.chunk_index}",
            stage=stage,
            queue_state=candidate.queue_state,
            runtime_state=candidate.runtime_state,
            retry_count=candidate.retry_count,
            recovery_level=candidate.recovery_level,
            last_success_stage=candidate.last_success_stage,
            chunk_index=candidate.chunk_index,
            segment_index=None,
            error_code=candidate.error_code,
            error_message=candidate.error_message,
            language=stage.split(":", 1)[1] if ":" in stage else candidate.language,
            observed_revision=candidate.observed_revision if base_stage == candidate.stage.split(":", 1)[0] else None,
        )
    if candidate.chunk_index is None or candidate.segment_index is None:
        raise ValueError(f"chunk_index and segment_index are required to target {stage}")
    return RecoveryCandidate(
        job_id=candidate.job_id,
        item_id=f"job:{candidate.job_id}:chunk:{candidate.chunk_index}:segment:{candidate.segment_index}",
        stage=stage,
        queue_state=candidate.queue_state,
        runtime_state=candidate.runtime_state,
        retry_count=candidate.retry_count,
        recovery_level=candidate.recovery_level,
        last_success_stage=candidate.last_success_stage,
        chunk_index=candidate.chunk_index,
        segment_index=candidate.segment_index,
        error_code=candidate.error_code,
        error_message=candidate.error_message,
        language=candidate.language,
        observed_revision=candidate.observed_revision if base_stage == candidate.stage.split(":", 1)[0] else None,
    )


async def _build_queue_payload(blackboard: BlackboardClient, candidate: RecoveryCandidate, stage: str) -> dict[str, object]:
    """Build the queue payload dict for *stage* from a RecoveryCandidate.

    Sets item_id, chunk_index, segment_index as required by the stage schema.
    Defaults "language" to target_languages of the job when the schema requires it.
    """
    base_stage = stage.split(":", 1)[0] if ":" in stage else stage
    payload: dict[str, object] = {
        "job_id": candidate.job_id,
        "item_id": _target_item_id(candidate, stage),
    }
    schema = QUEUE_ITEM_SCHEMAS.get(base_stage)
    if schema is not None:
        if schema.scope.value in {"chunk", "segment"}:
            if candidate.chunk_index is None:
                raise ValueError(
                    f"chunk_index is required to requeue {stage} for candidate {candidate.item_id}"
                )
            payload["chunk_index"] = candidate.chunk_index
        if schema.scope.value == "segment":
            if candidate.segment_index is None:
                raise ValueError(
                    f"segment_index is required to requeue {stage} for candidate {candidate.item_id}"
                )
            payload["segment_index"] = candidate.segment_index
        if "language" not in payload and "language" in schema.required_fields:
            payload["language"] = stage.split(":", 1)[1] if ":" in stage else candidate.language
        validate_queue_item(base_stage, payload)
    return payload


def _target_item_id(candidate: RecoveryCandidate, stage: str) -> str:
    """Return the item_id string for a queue payload targeting *stage*.

    Uses the schema scope to determine whether the item_id is job-level
    (just the job_id), chunk-level (``job:{id}:chunk:{n}``), or segment-level
    (``job:{id}:chunk:{n}:segment:{m}``).
    """
    base_stage = stage.split(":", 1)[0] if ":" in stage else stage
    schema = QUEUE_ITEM_SCHEMAS.get(base_stage)
    if schema is None:
        return candidate.item_id
    if schema.scope.value == "job":
        if base_stage in {"final_concat", "publish"}:
            language = stage.split(":", 1)[1] if ":" in stage else candidate.language
            return f"{candidate.job_id}:{language}"
        return candidate.job_id
    if schema.scope.value == "chunk":
        if candidate.chunk_index is None:
            raise ValueError(f"chunk_index is required to build chunk item_id for stage {stage}")
        if base_stage == "overlay_chunk":
            language = stage.split(":", 1)[1] if ":" in stage else candidate.language
            return f"job:{candidate.job_id}:chunk:{candidate.chunk_index}:{language}"
        return f"job:{candidate.job_id}:chunk:{candidate.chunk_index}"
    if schema.scope.value == "segment":
        if candidate.chunk_index is None or candidate.segment_index is None:
            raise ValueError(
                f"chunk_index and segment_index are required to build segment item_id for stage {stage}"
            )
        language = stage.split(":", 1)[1] if ":" in stage else candidate.language
        if base_stage == "overlay_chunk":
            return f"job:{candidate.job_id}:chunk:{candidate.chunk_index}:{language}"
        return f"job:{candidate.job_id}:chunk:{candidate.chunk_index}:segment:{candidate.segment_index}:{language}"
    return candidate.item_id


async def _skip_stale_done_candidate(
    redis: aioredis.Redis,
    blackboard: BlackboardClient,
    candidate: RecoveryCandidate,
    stage: str,
) -> bool:
    """Check if the stage is already DONE and skip requeue if so.

    When DONE is detected, removes any stale queue item and clears runtime
    fields so the candidate is not picked up again on the next scan cycle.
    Returns True when skipped (already done), False when recovery should
    proceed.
    """
    current = await blackboard.get_stage_state(
        candidate.job_id,
        stage,
        chunk_index=candidate.chunk_index,
        segment_index=candidate.segment_index,
    )
    if current is not StageState.DONE:
        return False
    if stage.partition(":")[0] == "final_concat":
        # Job runtime metadata is shared across language lanes. A stale DONE
        # candidate has no authority to erase another final/publish owner's data.
        return True
    await blackboard.schedule_stage_recovery(
        candidate.job_id, stage, current, next_state=current,
        chunk_index=candidate.chunk_index, segment_index=candidate.segment_index,
        updates={"queue_state": QueueState.NONE.value}, automatic_parent=True, preserve_scope=True,
        remove_queued=True, observed_revision=candidate.observed_revision,
        clear_fields=(
            "runtime_state",
            "current_stage",
            "error_code",
            "error_message",
            "recovery_deferred",
            "recovery_deferred_stage",
            "recovery_deferred_reason",
        ),
    )
    logger.info(
        "skipped stale done candidate item_id=%s target_stage=%s",
        candidate.item_id,
        stage,
    )
    return True


async def _mark_candidate_retry_scheduled(
    blackboard: BlackboardClient,
    candidate: RecoveryCandidate,
    *,
    payload: dict[str, Any] | None = None,
    retry_item_id: str | None = None,
    retry_limit: int | None = None,
    allow_done_state: bool = False,
) -> bool:
    """Commit retry admission, state, queue and budget in one Redis operation."""
    current = await blackboard.get_stage_state(
        candidate.job_id,
        candidate.stage,
        chunk_index=candidate.chunk_index,
        segment_index=candidate.segment_index,
    )
    if current == StageState.DONE:
        # Only an artifact-aware job resume re-runs a DONE job-scoped stage;
        # the reset is committed by the same atomic admission as the enqueue.
        if not allow_done_state:
            return False
        current = StageState.PENDING
    if current not in {
        StageState.RUNNING,
        StageState.FAILED,
        StageState.PENDING,
        StageState.RETRY_SCHEDULED,
    }:
        message = (
            f"Recovery refused for item_id={candidate.item_id}: "
            f"stage={candidate.stage} current_state={current!r} is not recoverable"
        )
        logger.error(message)
        raise RuntimeError(message)
    applied = await blackboard.schedule_stage_recovery(
        candidate.job_id, candidate.stage, current,
        next_state=current if current in {StageState.PENDING, StageState.RETRY_SCHEDULED} else StageState.RETRY_SCHEDULED,
        chunk_index=candidate.chunk_index, segment_index=candidate.segment_index,
        payload=payload, automatic_parent=True,
        retry_item_id=retry_item_id, retry_limit=retry_limit,
        allow_done_state=allow_done_state,
        observed_revision=candidate.observed_revision,
    )
    if not applied:
        logger.info(
            "_mark_candidate_retry_scheduled: CAS failed for item_id=%s stage=%s "
            "— state diverged (likely DONE), skipping",
            candidate.item_id,
            candidate.stage,
        )
        return False
    return True


def _stage_state_field_name(stage: str) -> str:
    if ":" in stage:
        parts = stage.split(":", 1)
        base_stage = parts[0]
        lang = parts[1]
        field = f"{base_stage}_state"
        if lang and lang != "vi":
            field = f"{field}:{lang}"
        return field
    return f"{stage}_state"


async def _reset_target_stage_for_requeue(
    blackboard: BlackboardClient,
    candidate: RecoveryCandidate,
    stage: str,
) -> None:
    """Reset scope-level stage state to PENDING for a rollback target.

    Sets ``{stage}_state`` on the owning job/chunk/segment hash so the
    state machine allows the next worker to pick up the item.
    """
    base_stage = stage.split(":", 1)[0] if ":" in stage else stage
    schema = QUEUE_ITEM_SCHEMAS.get(base_stage)
    scope = schema.scope if schema else None
    if scope == QueueItemScope.SEGMENT and (
        candidate.chunk_index is None or candidate.segment_index is None
    ):
        raise ValueError(f"segment rollback target {stage} requires segment identity")
    if scope == QueueItemScope.CHUNK and candidate.chunk_index is None:
        raise ValueError(f"chunk rollback target {stage} requires chunk identity")
    await blackboard.reset_stage_state_for_recovery(
        candidate.job_id,
        stage,
        chunk_index=candidate.chunk_index,
        segment_index=candidate.segment_index,
    )


async def _mark_interrupted_job_running(
    blackboard: BlackboardClient,
    job_id: str,
) -> None:
    """Transition job status from INTERRUPTED back to RUNNING when requeued."""
    current_status = await blackboard.get_job_status(job_id)
    if current_status is JobStatus.INTERRUPTED:
        await blackboard.set_job_status(job_id, current_status, JobStatus.RUNNING)


async def _reset_job_resume_target_for_requeue(
    blackboard: BlackboardClient,
    candidate: RecoveryCandidate,
    stage: str,
) -> None:
    field_name = _stage_state_field_name(stage)
    updates = {field_name: StageState.PENDING.value}
    base_stage = stage.split(":", 1)[0] if ":" in stage else stage
    if base_stage == "download":
        updates.update(
            {
                "watermark_state": StageState.PENDING.value,
                "audio_chunk_state": StageState.PENDING.value,
                "final_concat_state": StageState.PENDING.value,
                "publish_state": StageState.PENDING.value,
            }
        )
    elif base_stage == "watermark":
        updates.update(
            {
                "audio_chunk_state": StageState.PENDING.value,
                "final_concat_state": StageState.PENDING.value,
                "publish_state": StageState.PENDING.value,
            }
        )
    elif base_stage == "audio_chunk":
        updates.update(
            {
                "final_concat_state": StageState.PENDING.value,
                "publish_state": StageState.PENDING.value,
            }
        )
    for field in list(updates):
        if field in {"final_concat_state", "publish_state"}:
            updates.pop(field)
            await blackboard.reset_stage_state_for_recovery(candidate.job_id, field.removesuffix("_state"))
    await blackboard.set_job_fields(candidate.job_id, updates)


# === Queue Management =========================

# ------------------------------------------------------------------
# Candidate state helpers
# ------------------------------------------------------------------


async def _increment_candidate_retry_count(
    redis: aioredis.Redis,
    blackboard: BlackboardClient,
    candidate: RecoveryCandidate,
) -> None:
    # Seed retry_count from candidate value if scope key has a lower value.
    # Rollback carries retry counts across scopes.
    old_val = int(candidate.retry_count) if candidate.retry_count else 0
    if candidate.segment_index is not None and candidate.chunk_index is not None:
        existing = int(
            (await blackboard.get_segment_fields(
                candidate.job_id, candidate.chunk_index, candidate.segment_index
            )).get("retry_count", "0") or "0"
        )
        if existing < old_val:
            await blackboard.set_segment_fields(
                candidate.job_id, candidate.chunk_index, candidate.segment_index,
                {"retry_count": str(old_val)},
            )
        new_retry = await blackboard.increment_retry_count(
            candidate.job_id,
            chunk_index=candidate.chunk_index,
            segment_index=candidate.segment_index,
        )
    elif candidate.chunk_index is not None:
        existing = int(
            (await blackboard.get_chunk_fields(
                candidate.job_id, candidate.chunk_index
            )).get("retry_count", "0") or "0"
        )
        if existing < old_val:
            await blackboard.set_chunk_fields(
                candidate.job_id, candidate.chunk_index,
                {"retry_count": str(old_val)},
            )
        new_retry = await blackboard.increment_retry_count(
            candidate.job_id, chunk_index=candidate.chunk_index,
        )
    else:
        existing = int(
            (await blackboard.get_job_fields(candidate.job_id)).get("retry_count", "0") or "0"
        )
        if existing < old_val:
            await blackboard.set_job_fields(
                candidate.job_id, {"retry_count": str(old_val)},
            )
        new_retry = await blackboard.increment_retry_count(candidate.job_id)

    updates = {"retry_count_current_stage": str(new_retry)}
    if candidate.segment_index is not None and candidate.chunk_index is not None:
        await blackboard.set_segment_fields(
            candidate.job_id, candidate.chunk_index, candidate.segment_index, updates
        )
    elif candidate.chunk_index is not None:
        await blackboard.set_chunk_fields(candidate.job_id, candidate.chunk_index, updates)
    else:
        await blackboard.set_job_fields(candidate.job_id, updates)


async def _clear_candidate_error_fields(
    blackboard: BlackboardClient,
    candidate: RecoveryCandidate,
) -> None:
    await _clear_candidate_fields(blackboard, candidate, ("error_code", "error_message"))


async def _mark_candidate_deferred(
    blackboard: BlackboardClient,
    candidate: RecoveryCandidate,
    target_stage: str,
    reason: str,
    *, observed_revision: str | None = None,
) -> bool:
    fields = {
        "queue_state": QueueState.NONE.value,
        "recovery_deferred": "true",
        "recovery_deferred_stage": target_stage,
        "recovery_deferred_reason": reason,
    }
    current = await blackboard.get_stage_state(candidate.job_id, target_stage,
        chunk_index=candidate.chunk_index, segment_index=candidate.segment_index)
    base = target_stage.partition(":")[0]
    if current is StageState.SKIPPED or (current is StageState.DONE and base != "translate"):
        return False
    return await blackboard.schedule_stage_recovery(
        candidate.job_id, target_stage, current, next_state=current or StageState.PENDING,
        chunk_index=candidate.chunk_index, segment_index=candidate.segment_index,
        updates=fields, automatic_parent=True, preserve_scope=True, remove_queued=True,
        observed_revision=observed_revision,
    )


async def _clear_candidate_deferred_fields(
    blackboard: BlackboardClient,
    candidate: RecoveryCandidate,
) -> None:
    await _clear_candidate_fields(
        blackboard,
        candidate,
        (
            "recovery_deferred",
            "recovery_deferred_stage",
            "recovery_deferred_reason",
        ),
    )


async def _set_candidate_fields(
    blackboard: BlackboardClient,
    candidate: RecoveryCandidate,
    fields: dict[str, str],
) -> None:
    if candidate.segment_index is not None and candidate.chunk_index is not None:
        await blackboard.set_segment_fields(
            candidate.job_id, candidate.chunk_index, candidate.segment_index, fields
        )
        return
    if candidate.chunk_index is not None:
        await blackboard.set_chunk_fields(candidate.job_id, candidate.chunk_index, fields)
        return
    await blackboard.set_job_fields(candidate.job_id, fields)


async def _clear_candidate_fields(
    blackboard: BlackboardClient,
    candidate: RecoveryCandidate,
    fields: tuple[str, ...],
) -> None:
    if candidate.segment_index is not None and candidate.chunk_index is not None:
        await blackboard.clear_segment_fields(
            candidate.job_id, candidate.chunk_index, candidate.segment_index, fields
        )
        return
    if candidate.chunk_index is not None:
        await blackboard.clear_chunk_fields(candidate.job_id, candidate.chunk_index, fields)
        return
    await blackboard.clear_job_fields(candidate.job_id, fields)


# === Audit Helpers ===========================

# ------------------------------------------------------------------
# Cleanup helpers (rollback)
# ------------------------------------------------------------------


async def _cleanup_after_rollback(
    redis: aioredis.Redis,
    blackboard: BlackboardClient,
    candidate: RecoveryCandidate,
    target_stage: str,
) -> None:
    if candidate.segment_index is not None and candidate.chunk_index is not None:
        await _cleanup_segment_rollback(blackboard, candidate, target_stage)
        return
    if candidate.chunk_index is not None:
        await _cleanup_chunk_rollback(blackboard, candidate, target_stage)
        return
    await _cleanup_job_rollback(redis, blackboard, candidate, target_stage)


async def _clear_final_artifact_for_recovery(blackboard: BlackboardClient, job_id: str) -> None:
    current = await blackboard.get_stage_state(job_id, "final_concat")
    await blackboard.schedule_stage_recovery(
        job_id, "final_concat", current, next_state=current or StageState.PENDING,
        updates={"final_video_path": ""}, automatic_parent=True,
    )


async def _cleanup_job_rollback(
    redis: aioredis.Redis,
    blackboard: BlackboardClient,
    candidate: RecoveryCandidate,
    target_stage: str,
) -> None:
    job_id = candidate.job_id
    if target_stage != candidate.stage:
        await blackboard.set_job_fields(
            job_id, {"retry_count": "0", "retry_count_current_stage": "0"}
        )

    if target_stage == "audio_chunk":
        await _clear_final_artifact_for_recovery(blackboard, job_id)
        for stage in ("watermark", "audio_chunk", "final_concat", "publish"):
            await blackboard.reset_stage_state_for_recovery(job_id, stage)
        if candidate.stage.split(":", 1)[0] != "translate":
            await _rollback_chunk_segment_states(redis, blackboard, job_id)
        return

    if target_stage == "watermark":
        await _clear_final_artifact_for_recovery(blackboard, job_id)
        for stage in ("watermark", "audio_chunk", "final_concat", "publish"):
            await blackboard.reset_stage_state_for_recovery(job_id, stage)
        await blackboard.clear_job_fields(job_id, ("watermark_blur_regions",))
        if candidate.stage.split(":", 1)[0] != "translate":
            await _rollback_chunk_segment_states(redis, blackboard, job_id)
        return

    if target_stage == "download":
        await blackboard.clear_job_fields(job_id, ("video_path", "vocals_path"))
        await blackboard.reset_stage_state_for_recovery(job_id, "download")
        for stage in ("watermark", "audio_chunk", "final_concat", "publish"):
            await blackboard.reset_stage_state_for_recovery(job_id, stage)
        if candidate.stage.split(":", 1)[0] != "translate":
            await _rollback_chunk_segment_states(redis, blackboard, job_id)
        return

    if target_stage == "final_concat":
        await _clear_final_artifact_for_recovery(blackboard, job_id)
        await blackboard.reset_stage_state_for_recovery(job_id, "final_concat")


async def _cleanup_segment_rollback(
    blackboard: BlackboardClient,
    candidate: RecoveryCandidate,
    target_stage: str,
) -> None:
    assert candidate.chunk_index is not None
    assert candidate.segment_index is not None
    job_id = candidate.job_id
    chunk_index = candidate.chunk_index
    segment_index = candidate.segment_index

    # Preserve retry_count on same-stage rollback so the classifier's
    # ArtifactMissing retry-budget guard can accumulate and eventually
    # escalate to terminal failure. Only reset when rolling upstream.
    if target_stage != candidate.stage:
        await blackboard.set_segment_fields(
            job_id, chunk_index, segment_index,
            {"retry_count": "0", "retry_count_current_stage": "0"},
        )

    if target_stage == "translate":
        await blackboard.clear_segment_fields(
            job_id, chunk_index, segment_index,
            (
                "translated", "tier", "audio_path", "tts_audio_check_mode",
                "tts_trimmed", "qc_mode", "qc_trimmed", "render_path",
            ),
        )
        await blackboard.reset_stage_state_for_recovery(
            job_id, "tts", chunk_index=chunk_index, segment_index=segment_index
        )
        return

    if target_stage == "tts":
        await blackboard.clear_segment_fields(
            job_id, chunk_index, segment_index,
            (
                "audio_path", "tts_audio_check_mode", "tts_trimmed",
                "qc_mode", "qc_trimmed", "render_path",
            ),
        )
        await blackboard.reset_stage_state_for_recovery(
            job_id, "tts", chunk_index=chunk_index, segment_index=segment_index
        )
        return


async def _cleanup_chunk_rollback(
    blackboard: BlackboardClient,
    candidate: RecoveryCandidate,
    target_stage: str,
) -> None:
    assert candidate.chunk_index is not None
    job_id = candidate.job_id
    chunk_index = candidate.chunk_index

    if target_stage != candidate.stage:
        await blackboard.set_chunk_fields(
            job_id, chunk_index,
            {"retry_count": "0", "retry_count_current_stage": "0"},
        )

    if target_stage == "translate":
        await blackboard.clear_chunk_fields(
            candidate.job_id, candidate.chunk_index,
            ("translated_segments", "translated_segments_count"),
        )
        await blackboard.reset_stage_state_for_recovery(
            candidate.job_id, "translate", chunk_index=candidate.chunk_index
        )
        return

    if target_stage == "stt":
        await blackboard.clear_chunk_fields(
            candidate.job_id, candidate.chunk_index,
            (
                "segments", "stt_segments_count", "total_segments",
                "translated_segments", "translated_segments_count",
            ),
        )
        for stage in ("stt", "translate"):
            await blackboard.reset_stage_state_for_recovery(
                candidate.job_id, stage, chunk_index=candidate.chunk_index
            )
        return


async def _rollback_chunk_segment_states(
    redis: aioredis.Redis,
    blackboard: BlackboardClient,
    job_id: str,
) -> None:
    cursor = 0
    chunk_pattern = f"job:{job_id}:chunk:*"
    while True:
        cursor, keys = await redis.scan(cursor=cursor, match=chunk_pattern, count=100)
        for raw_key in keys:
            key = raw_key.decode() if isinstance(raw_key, bytes) else raw_key
            match = _CHUNK_KEY_RE.match(key)
            if match is None:
                continue
            ci = int(match.group("chunk_index"))
            chunk_fields = {
                "stt_state": StageState.PENDING.value,
                "translate_state": StageState.PENDING.value,
            }
            r_job = await blackboard.get_job_fields(job_id)
            if r_job:
                try:
                    dev_langs: list[Any] = json.loads(r_job.get("target_languages") or '["vi"]')
                except (TypeError, ValueError, json.JSONDecodeError):
                    dev_langs = ["vi"]
                for dev_lang in dev_langs:
                    if dev_lang != "vi":
                        chunk_fields[f"translate_state:{dev_lang}"] = StageState.PENDING.value
            await blackboard.set_chunk_fields(job_id, ci, chunk_fields)
            seg_cursor = 0
            seg_pattern = f"job:{job_id}:chunk:{ci}:segment:*"
            while True:
                seg_cursor, seg_keys = await redis.scan(
                    cursor=seg_cursor, match=seg_pattern, count=100
                )
                for raw_seg_key in seg_keys:
                    seg_key = raw_seg_key.decode() if isinstance(raw_seg_key, bytes) else raw_seg_key
                    seg_match = _SEGMENT_KEY_RE.match(seg_key)
                    if seg_match is None:
                        continue
                    si = int(seg_match.group("segment_index"))
                    seg_fields = {"tts_state": StageState.PENDING.value}
                    seg_job = await blackboard.get_job_fields(job_id)
                    if seg_job:
                        try:
                            dev_langs = json.loads(seg_job.get("target_languages") or '["vi"]')
                        except (TypeError, ValueError, json.JSONDecodeError):
                            dev_langs = ["vi"]
                        for dev_lang in dev_langs:
                            if dev_lang != "vi":
                                seg_fields[f"tts_state:{dev_lang}"] = StageState.PENDING.value
                    await blackboard.set_segment_fields(job_id, ci, si, seg_fields)
                if seg_cursor == 0:
                    break
        if cursor == 0:
            break


# ------------------------------------------------------------------
# Self-heal: re-emit tts items for already-persisted translations
# ------------------------------------------------------------------


def _parse_json_list(raw: str | None) -> list:
    if not raw:
        return []
    try:
        value = json.loads(raw)
    except (TypeError, ValueError, json.JSONDecodeError):
        return []
    return value if isinstance(value, list) else []


async def _heal_rollback_with_persisted_translations(
    redis: aioredis.Redis,
    blackboard: BlackboardClient,
    candidate: RecoveryCandidate,
    target_stage: str,
) -> None:
    """Self-heal a job-scope rollback from translate that reset segment tts_state.

    Rolling translate back to audio_chunk/watermark/download resets every
    chunk ``translate_state`` and segment ``tts_state`` while keeping
    ``translated_segments`` intact — and nothing re-enqueues the lost tts
    items (translate's cached-translation path skips re-emission on re-run),
    deadlocking the pipeline. Best-effort: never breaks the rollback itself.
    """
    if candidate.stage.split(":", 1)[0] != "translate":
        return
    if target_stage not in {"audio_chunk", "watermark", "download"}:
        return
    await _run_tts_reemit_heal(redis, blackboard, candidate)


async def _run_tts_reemit_heal(
    redis: aioredis.Redis,
    blackboard: BlackboardClient,
    candidate: RecoveryCandidate,
) -> None:
    """Run the tts re-emission heal and audit the outcome (best-effort)."""
    try:
        emitted = await _reemit_missing_tts_segments(redis, blackboard, candidate.job_id)
    except Exception:
        logger.warning(
            "tts self-heal failed for job %s", candidate.job_id, exc_info=True
        )
        return
    if not emitted:
        return
    logger.info(
        "tts self-heal: re-emitted %d segment(s) to queue:tts for job %s",
        emitted,
        candidate.job_id,
    )
    try:
        await write_audit_trail(
            redis,
            RecoveryAction(
                candidate=candidate,
                action_type="heal_reemit_tts",
                target_stage="tts",
                reason=(
                    "rollback/defer left translated_segments without queue:tts items "
                    f"— re-emitted {emitted} segment(s)"
                ),
            ),
        )
    except Exception:
        logger.warning(
            "tts self-heal audit failed for job %s", candidate.job_id, exc_info=True
        )


async def _automatic_tts_recovery_job(
    blackboard: BlackboardClient, job_id: str,
) -> dict[str, str] | None:
    """Fail closed when automatic cached recovery cannot exclude a parent hold.

    This is a fresh precheck, not a cross-hash atomic fence. Already acquired
    workers are not cancelled; operator hold changes still require draining.
    """
    try:
        fields = await blackboard.get_job_fields(job_id)
    except Exception as exc:
        logger.warning("automatic TTS recovery parent read failed: job_id=%s error_type=%s",
                       job_id, type(exc).__name__)
        return None
    if not fields or fields.get("recovery_terminal") == "true":
        return None
    return fields


async def _reemit_missing_tts_segments(
    redis: aioredis.Redis,
    blackboard: BlackboardClient,
    job_id: str,
) -> int:
    """Re-prime ``queue:tts`` for segments whose translation already persisted.

    For every chunk whose ``translated_segments`` blob still matches the
    chunk's stt ``segments`` count (same staleness guard as translate_worker's
    cached path): flip chunk ``translate_state`` pending→done, emit a tts queue
    item for each segment whose ``tts_state`` is absent or pending (seeding the
    segment's translated text from the blob when missing), and mark the job's
    tts phase running when anything was emitted.

    Idempotent: segments with tts_state running/done are never touched, and a
    ``SET NX`` mark key per item_id plus ``enqueue_stage_item``'s LREM dedup
    prevent double emission.  A queued or in-flight translate run owns
    emission, so the heal backs off in that case.

    Returns the number of segments (re-)emitted.
    """
    job_fields = await _automatic_tts_recovery_job(blackboard, job_id)
    if job_fields is None:
        return 0
    try:
        target_langs: list[Any] = json.loads(job_fields.get("target_languages") or '["vi"]')
    except (TypeError, ValueError, json.JSONDecodeError):
        target_langs = ["vi"]

    if await queue_contains_item(redis, "translate", job_id):
        return 0
    if await blackboard.is_inflight_valid("translate", job_id):
        return 0

    emitted = 0
    cursor = 0
    while True:
        cursor, keys = await redis.scan(cursor=cursor, match=f"job:{job_id}:chunk:*", count=100)
        for raw_key in keys:
            key = raw_key.decode() if isinstance(raw_key, bytes) else raw_key
            match = _CHUNK_KEY_RE.match(key)
            if match is None:
                continue
            ci = int(match.group("chunk_index"))
            emitted += await _reemit_chunk_tts_segments(
                blackboard, job_id, ci, target_langs
            )
        if cursor == 0:
            break

    if emitted and await _automatic_tts_recovery_job(blackboard, job_id) is not None:
        await blackboard.set_job_fields(job_id, {"tts_state": StageState.RUNNING.value})
    return emitted


async def _reemit_chunk_tts_segments(
    blackboard: BlackboardClient,
    job_id: str,
    chunk_index: int,
    target_langs: list[Any],
) -> int:
    """Heal one chunk: flip translate_state and re-emit its pending tts items."""
    if await _automatic_tts_recovery_job(blackboard, job_id) is None:
        return 0
    chunk = await blackboard.get_chunk_fields(job_id, chunk_index)
    if not chunk:
        return 0
    segments = _parse_json_list(chunk.get("segments"))
    emitted = 0
    for lang in target_langs:
        blob_field = f"translated_segments:{lang}" if lang != "vi" else "translated_segments"
        blob = _parse_json_list(chunk.get(blob_field))
        if not blob or len(blob) != len(segments):
            # No persisted translation data (or stale after a re-chunk) —
            # leave the chunk untouched so translate re-runs it normally.
            continue
        state_field = f"translate_state:{lang}" if lang != "vi" else "translate_state"
        if chunk.get(state_field) == StageState.PENDING.value:
            if await _automatic_tts_recovery_job(blackboard, job_id) is None:
                return emitted
            await blackboard.set_chunk_fields(
                job_id, chunk_index, {state_field: StageState.DONE.value}
            )
        for position, entry in enumerate(blob):
            if not isinstance(entry, dict):
                continue
            try:
                segment_index = int(entry.get("index", position))
            except (TypeError, ValueError):
                continue
            emitted += await _reemit_segment_tts_item(
                blackboard, job_id, chunk_index, segment_index, lang, entry
            )
    return emitted


async def _reemit_segment_tts_item(
    blackboard: BlackboardClient,
    job_id: str,
    chunk_index: int,
    segment_index: int,
    language: str,
    entry: dict[str, Any],
) -> int:
    """Emit one canonical tts queue item for a segment, idempotently."""
    if await _automatic_tts_recovery_job(blackboard, job_id) is None:
        return 0
    stage = f"tts:{language}" if language != "vi" else "tts"
    tts_state_field = f"tts_state:{language}" if language != "vi" else "tts_state"
    translated_field = f"translated_{language}" if language != "vi" else "translated"

    seg = await blackboard.get_segment_fields(job_id, chunk_index, segment_index)
    if not seg:
        return 0
    state = seg.get(tts_state_field)
    if state not in (None, "", StageState.PENDING.value, StageState.RETRY_SCHEDULED.value):
        # running/done/failed are owned by the worker or the normal recovery
        # flow. retry_scheduled is healable when its queue item was lost.
        return 0

    item_id = f"job:{job_id}:chunk:{chunk_index}:segment:{segment_index}:{language}"
    acquired = await blackboard.acquire_lock(
        "tts_reemit", item_id, _TTS_REEMIT_MARK_HOLDER, _TTS_REEMIT_MARK_TTL_SECONDS
    )
    if not acquired:
        return 0
    try:
        updates: dict[str, str] = {}
        if not str(seg.get(translated_field) or "").strip():
            text = str(entry.get("translated") or "").strip()
            if not text:
                # Never emit a segment without its translated text — tts would
                # produce silent audio and CAS the wrong-language state.
                await blackboard.release_lock("tts_reemit", item_id)
                return 0
            updates[translated_field] = text
        if not state:
            # None-state segments must be seeded pending before emission.
            updates[tts_state_field] = StageState.PENDING.value
        if await _automatic_tts_recovery_job(blackboard, job_id) is None:
            await blackboard.release_lock("tts_reemit", item_id)
            return 0
        if updates:
            await blackboard.set_segment_fields(
                job_id, chunk_index, segment_index, updates
            )
        segment_candidate = RecoveryCandidate(
            job_id=job_id,
            item_id=item_id,
            stage=stage,
            queue_state=QueueState.NONE,
            runtime_state=RuntimeState.FAILED,
            retry_count=0,
            recovery_level=0,
            last_success_stage=None,
            chunk_index=chunk_index,
            segment_index=segment_index,
            language=language,
        )
        payload = await _build_queue_payload(blackboard, segment_candidate, stage)
        if await _automatic_tts_recovery_job(blackboard, job_id) is None:
            await blackboard.release_lock("tts_reemit", item_id)
            return 0
        await blackboard.enqueue_stage_item("tts", payload)
        return 1
    except Exception:
        await blackboard.release_lock("tts_reemit", item_id)
        raise


# === Lock Management ==========================

# ------------------------------------------------------------------
# Terminal / profile / queued helpers
# ------------------------------------------------------------------


async def _has_runnable_chunks(
    blackboard: BlackboardClient,
    job_id: str,
    *,
    exclude_chunk: int | None = None,
) -> bool:
    """True when another chunk still has unfinished overlay work."""
    job = await blackboard.get_job_fields(job_id)
    if not job:
        return False
    languages = normalize_target_languages(job) or ["vi"]
    try:
        async for raw_key in blackboard.redis_client.scan_iter(
            match=f"job:{job_id}:chunk:*", count=1000
        ):
            key = raw_key.decode() if isinstance(raw_key, bytes) else str(raw_key)
            parts = key.split(":")
            if len(parts) != 4 or parts[2] != "chunk":
                continue
            try:
                chunk_index = int(parts[3])
            except (TypeError, ValueError):
                continue
            if chunk_index == exclude_chunk:
                continue
            chunk = await blackboard.get_chunk_fields(job_id, chunk_index)
            if not chunk:
                continue
            if str(chunk.get("recovery_terminal") or "") == "true":
                continue
            for lang in languages:
                field = (
                    "overlay_chunk_state"
                    if lang == "vi"
                    else f"overlay_chunk_state:{lang}"
                )
                if str(chunk.get(field) or "") != StageState.DONE.value:
                    return True
    except Exception:
        return False
    return False


async def _mark_candidate_terminal_failure(
    redis: aioredis.Redis,
    blackboard: BlackboardClient,
    candidate: RecoveryCandidate,
    reason: str,
    *,
    fail_parent: bool = False,
) -> bool:
    if not await _candidate_recovery_allowed(blackboard, candidate):
        return False
    if fail_parent and candidate.chunk_index is not None:
        # One lane's chunk exhausting its budget must not fail the whole job
        # while other chunks still have renderable work.
        if await _has_runnable_chunks(
            blackboard, candidate.job_id, exclude_chunk=candidate.chunk_index
        ):
            logger.info(
                "terminal_failure keeps parent running: item=%s other chunks still runnable",
                candidate.item_id,
            )
            fail_parent = False
    stage = _compatible_target_stage(candidate, candidate.stage)
    if candidate.segment_index is not None and candidate.chunk_index is not None:
        fields = await blackboard.get_segment_fields(
            candidate.job_id, candidate.chunk_index, candidate.segment_index,
        )
    elif candidate.chunk_index is not None:
        fields = await blackboard.get_chunk_fields(candidate.job_id, candidate.chunk_index)
    else:
        fields = await blackboard.get_job_fields(candidate.job_id)
    base, _, language = stage.partition(":")
    state_field = f"{base}_state"
    if language and language != "vi" and base in {"tts", "overlay_chunk", "final_concat", "publish"}:
        state_field += f":{language}"
    current_value = fields.get(state_field)
    current = StageState(current_value) if current_value else None
    if current in {StageState.DONE, StageState.SKIPPED}:
        if base != "final_concat":
            return False
        # A DONE final_concat with a missing/empty artifact is an inconsistent
        # state that the classifier escalates after retry-budget exhaustion.
        # Only the race where the artifact now exists should veto terminal.
        from pathlib import Path
        from sever.core.keys import lang_field
        artifact_path = fields.get(lang_field("final_video_path", language or "vi"), "")
        if artifact_path and Path(artifact_path).is_file():
            return False
    updates = {
        "queue_state": QueueState.NONE.value,
        "runtime_state": RuntimeState.FAILED.value,
        "recovery_terminal": "true",
        "recovery_terminal_stage": candidate.stage,
        "recovery_terminal_reason": reason,
        "status": JobStatus.FAILED.value,
    }
    accepted = await blackboard.schedule_stage_recovery(
        candidate.job_id, stage, current,
        next_state=current or StageState.FAILED,
        chunk_index=candidate.chunk_index, segment_index=candidate.segment_index,
        updates=updates, automatic_parent=True, fail_parent=fail_parent,
        preserve_scope=True, guard_all_final_languages=base == "final_concat",
        remove_queued=True, observed_revision=candidate.observed_revision,
        clear_fields=("recovery_deferred", "recovery_deferred_stage", "recovery_deferred_reason"),
    )
    if not accepted:
        return False
    if fail_parent or (candidate.chunk_index is None and candidate.segment_index is None):
        await track("job.failed", {
            "job_id": candidate.job_id,
            "failed_stage": candidate.stage,
            "error_code": reason,
        })
    return True


async def _handle_profile_swap(
    redis: aioredis.Redis,
    blackboard: BlackboardClient,
    candidate: RecoveryCandidate,
) -> None:
    from sever.services.bilibili_service import BilibiliService

    job_data = await blackboard.get_job_fields(candidate.job_id)
    old_profile_id = job_data.get("profile_id", "")

    service = BilibiliService()

    if old_profile_id:
        await service.mark_failed(int(old_profile_id), reason="expired")
        logger.info(
            "recovery: job_id=%s marked profile_id=%s as EXPIRED",
            candidate.job_id,
            old_profile_id,
        )

    new_account = await service.get_account_for_task(min_tier="guest")
    if not new_account:
        message = (
            f"recovery: job_id={candidate.job_id} cannot recover "
            "BilibiliProfileExpiredError because no healthy Bilibili profile is available"
        )
        logger.error(message)
        await _mark_candidate_terminal_failure(redis, blackboard, candidate, message)
        raise RuntimeError(message)

    new_profile_id = str(new_account["id"])
    await blackboard.set_job_fields(candidate.job_id, {"profile_id": new_profile_id})
    logger.info(
        "recovery: job_id=%s assigned NEW profile_id=%s",
        candidate.job_id,
        new_profile_id,
    )


async def _mark_candidate_queued(
    blackboard: BlackboardClient,
    candidate: RecoveryCandidate,
) -> None:
    updates = {
        "queue_state": QueueState.QUEUED.value,
        "queue_gap_recovered_at": str(time.time()),
    }
    if candidate.segment_index is not None and candidate.chunk_index is not None:
        await blackboard.set_segment_fields(
            candidate.job_id, candidate.chunk_index, candidate.segment_index, updates
        )
        return
    if candidate.chunk_index is not None:
        await blackboard.set_chunk_fields(candidate.job_id, candidate.chunk_index, updates)
        return
    await blackboard.set_job_fields(candidate.job_id, updates)
