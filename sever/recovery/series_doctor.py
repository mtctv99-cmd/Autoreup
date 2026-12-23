"""Series Dependency Doctor & Reconciler.

Proactively diagnoses and unblocks earlier episodes in a series (playlist / shortfilm)
when downstream episodes are finished or waiting.

Cross-references dependent jobs, checks physical artifacts on disk, and makes
intelligent, controlled recovery decisions:
  1. RESUME (giữ những gì đã có): Video & artifacts are valid; resume from the furthest safe stage.
  2. NEEDS_REVIEW: No safe automatic resume; preserve artifacts and series order.
  3. UNBLOCK_PRUNE: Target job is cancelled, deleted, or ghost in ZSET; prune from series ZSET.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any, Optional

import redis.asyncio as aioredis

from sever.core.blackboard import BlackboardClient
from sever.core.contracts import (
    CHUNK_STAGES,
    PIPELINE_STAGES,
    SEGMENT_STAGES,
    all_target_languages_published,
    normalize_target_languages,
)
from sever.core.enums import (
    JobStatus,
    StageState,
)
from sever.core.ffmpeg import FFmpegRunner
from sever.core.keys import (
    job_key,
    lang_field,
    queue_key,
    series_episodes_key,
)
from sever.recovery.parent_hold import automatic_recovery_allowed
from sever.core.stage_readiness import (
    build_queue_payload_for_stage,
    check_stage_readiness,
    cached_audio_chunks_state,
    choose_artifact_resume_target,
)

logger = logging.getLogger(__name__)

_DOCTOR_COOLDOWN_SECONDS = 60
_MAX_DOCTOR_HEAL_ATTEMPTS = 5
_MIN_VALID_VIDEO_SIZE_BYTES = 100 * 1024  # 100 KB minimum for a valid video file
_MAX_STALL_INACTIVE_SECONDS = 900  # 15 phut khong progress -> 80% treo
_PROVIDER_HOLDS = {"TranslationProviderWait", "TranslationProviderProbeQueued", "TranslationProviderReview"}


class SeriesDoctorDecision(str, Enum):
    WAIT_ACTIVE = "wait_active"
    IN_QUEUE = "in_queue"
    RESUME = "resume"
    CLEAN_RESTART = "clean_restart"
    UNBLOCK_PRUNE = "unblock_prune"
    ALREADY_DONE = "already_done"
    COOLDOWN = "cooldown"
    MAX_HEALS_EXCEEDED = "max_heals_exceeded"
    NEEDS_REVIEW = "needs_review"


@dataclass
class SeriesBlockerDiagnosis:
    blocker_job_id: str
    series_key: str
    episode_number: Optional[int]
    waiting_job_id: Optional[str]
    decision: SeriesDoctorDecision
    target_stage: Optional[str]
    reason: str
    video_path: Optional[str] = None
    video_valid: bool = False
    video_size: int = 0
    final_video_valid: bool = False
    source_url: Optional[str] = None
    attempts: int = 0
    target_language: Optional[str] = None


def _get_file_size(path_str: Optional[str]) -> int:
    """Return file size in bytes if file exists and is accessible, else 0."""
    if not path_str:
        return 0
    try:
        p = Path(path_str)
        if p.is_file():
            return p.stat().st_size
    except (OSError, ValueError):
        pass
    return 0


def _select_pending_language(job: dict[str, str]) -> str:
    languages = normalize_target_languages(job)
    pending = [
        language
        for language in languages
        if job.get(lang_field("publish_state", language)) != StageState.DONE.value
    ]
    return next(
        (
            language
            for language in pending
            if job.get(lang_field("final_concat_state", language)) == StageState.DONE.value
            and _get_file_size(job.get(lang_field("final_video_path", language)))
            >= _MIN_VALID_VIDEO_SIZE_BYTES
        ),
        pending[0] if pending else languages[0],
    )


async def _has_active_inflight(redis: aioredis.Redis, job_id: str) -> tuple[bool, str]:
    """Check if any worker currently holds an active inflight claim for job_id."""
    for pattern in (f"inflight:*:{job_id}*", f"inflight:*:job:{job_id}:*"):
        cursor = 0
        while True:
            cursor, keys = await redis.scan(cursor=cursor, match=pattern, count=20)
            for raw in keys:
                key = raw.decode() if isinstance(raw, bytes) else str(raw)
                if await redis.ttl(key) != -2:
                    return True, key.split(":", 2)[1]
            if cursor == 0:
                break
    return False, ""


async def _is_job_in_queue(
    redis: aioredis.Redis,
    stage: str,
    job_id: str,
    language: str | None = None,
) -> bool:
    """Check matching job work, restricting language-scoped queues to its lane."""
    base_stage = stage.split(":", 1)[0] if ":" in stage else stage
    q_key = queue_key(base_stage)
    items = await redis.lrange(q_key, 0, 500)
    for raw_item in items:
        try:
            item_str = raw_item.decode() if isinstance(raw_item, bytes) else raw_item
            payload = json.loads(item_str)
            if payload.get("job_id") != job_id:
                continue
            if language and base_stage in {"publish", "final_concat", "tts", "overlay_chunk"}:
                if str(payload.get("language") or "vi").lower() != language:
                    continue
            return True
        except (json.JSONDecodeError, TypeError):
            continue
    return False


async def diagnose_series_blocker(
    blackboard: BlackboardClient,
    redis: aioredis.Redis,
    blocker_job_id: str,
    series_key: str,
    waiting_job_id: Optional[str] = None,
) -> SeriesBlockerDiagnosis:
    """Inspect the earlier episode blocker and find a safe resume point without discarding work."""
    cooldown_key = f"series:doctor:cooldown:{blocker_job_id}"
    if await redis.exists(cooldown_key):
        return SeriesBlockerDiagnosis(
            blocker_job_id=blocker_job_id,
            series_key=series_key,
            episode_number=None,
            waiting_job_id=waiting_job_id,
            decision=SeriesDoctorDecision.COOLDOWN,
            target_stage=None,
            reason="doctor cooldown active (< 60s since last diagnosis/heal)",
        )

    attempts_key = f"series:doctor:attempts:{blocker_job_id}"
    raw_attempts = await redis.get(attempts_key)
    attempts = int(raw_attempts.decode() if isinstance(raw_attempts, bytes) else (raw_attempts or 0))

    job = await blackboard.get_job_fields(blocker_job_id)
    if not job:
        return SeriesBlockerDiagnosis(
            blocker_job_id=blocker_job_id,
            series_key=series_key,
            episode_number=None,
            waiting_job_id=waiting_job_id,
            decision=SeriesDoctorDecision.UNBLOCK_PRUNE,
            target_stage=None,
            reason="blocker job record missing from Redis — ghost in series index",
            attempts=attempts,
        )

    ep_raw = job.get("episode_number")
    try:
        episode_number = int(ep_raw) if ep_raw is not None else None
    except (ValueError, TypeError):
        episode_number = None

    status = (job.get("status") or "").lower()
    if status in {"cancelled", "deleted"}:
        return SeriesBlockerDiagnosis(
            blocker_job_id=blocker_job_id,
            series_key=series_key,
            episode_number=episode_number,
            waiting_job_id=waiting_job_id,
            decision=SeriesDoctorDecision.UNBLOCK_PRUNE,
            target_stage=None,
            reason=f"blocker job was cancelled/deleted (status={status})",
            attempts=attempts,
        )

    if (
        status in {"uploaded", "ready_for_upload", "completed", "done"}
        or all_target_languages_published(job)
    ):
        return SeriesBlockerDiagnosis(
            blocker_job_id=blocker_job_id,
            series_key=series_key,
            episode_number=episode_number,
            waiting_job_id=waiting_job_id,
            decision=SeriesDoctorDecision.ALREADY_DONE,
            target_stage=None,
            reason=f"blocker is already completed (status={status})",
            attempts=attempts,
        )

    # 1. Check if a live worker is actively processing this job right now
    has_inflight, active_stage = await _has_active_inflight(redis, blocker_job_id)
    if has_inflight:
        return SeriesBlockerDiagnosis(
            blocker_job_id=blocker_job_id,
            series_key=series_key,
            episode_number=episode_number,
            waiting_job_id=waiting_job_id,
            decision=SeriesDoctorDecision.WAIT_ACTIVE,
            target_stage=active_stage,
            reason=f"worker is actively processing stage '{active_stage}' with live inflight lease",
            attempts=attempts,
        )

    target_language = _select_pending_language(job)

    # 2. Inspect physical files for the selected language lane.
    final_path_field = lang_field("final_video_path", target_language)
    final_video_path = job.get(final_path_field)
    final_size = _get_file_size(final_video_path)
    final_done = (
        job.get(lang_field("final_concat_state", target_language))
        == StageState.DONE.value
    )
    final_video_valid = bool(final_done and final_video_path and final_size
                             and await FFmpegRunner().has_video_stream(final_video_path))

    if final_video_valid:
        return SeriesBlockerDiagnosis(
            blocker_job_id=blocker_job_id,
            series_key=series_key,
            episode_number=episode_number,
            waiting_job_id=waiting_job_id,
            decision=SeriesDoctorDecision.RESUME,
            target_stage=("publish" if target_language == "vi" else f"publish:{target_language}"),
            reason=(
                f"final video already rendered for {target_language} "
                f"({final_size} bytes); resuming publish"
            ),
            video_path=final_video_path,
            video_valid=True,
            video_size=final_size,
            final_video_valid=True,
            attempts=attempts,
            target_language=target_language,
        )

    video_path = job.get("video_path")
    video_size = _get_file_size(video_path)
    video_valid = video_size >= _MIN_VALID_VIDEO_SIZE_BYTES
    source_url = job.get("source_url")

    # A missing source or exhausted upstream budget cannot invalidate downstream work.
    for language in normalize_target_languages(job):
        if job.get(lang_field("publish_state", language)) == StageState.DONE.value:
            continue
        for stage in ("publish", "final_concat"):
            if await _is_job_in_queue(redis, stage, blocker_job_id, language=language):
                return SeriesBlockerDiagnosis(
                    blocker_job_id, series_key, episode_number, waiting_job_id,
                    SeriesDoctorDecision.IN_QUEUE,
                    stage if language == "vi" else f"{stage}:{language}",
                    f"job item already queued in queue:{stage} for {language}",
                    attempts=attempts, target_language=language,
                )

    for language in normalize_target_languages(job):
        if job.get(lang_field("publish_state", language)) == StageState.DONE.value:
            continue
        final_stage = "final_concat" if language == "vi" else f"final_concat:{language}"
        if attempts >= _MAX_DOCTOR_HEAL_ATTEMPTS and job.get("series_doctor_stage") == final_stage:
            continue
        if (await check_stage_readiness(blackboard, blocker_job_id, final_stage)).ready:
            return SeriesBlockerDiagnosis(
                blocker_job_id, series_key, episode_number, waiting_job_id,
                SeriesDoctorDecision.RESUME, final_stage,
                f"overlay chunks ready for {language}; resuming final concat",
                attempts=attempts, target_language=language,
            )

    if job.get("error_code") in _PROVIDER_HOLDS or job.get("translation_retry_at"):
        review = job.get("error_code") == "TranslationProviderReview"
        return SeriesBlockerDiagnosis(
            blocker_job_id, series_key, episode_number, waiting_job_id,
            SeriesDoctorDecision.NEEDS_REVIEW if review else SeriesDoctorDecision.COOLDOWN,
            None, "translation provider requires review" if review else "translation retry owned by recovery",
            attempts=attempts, target_language=target_language,
        )

    if attempts >= _MAX_DOCTOR_HEAL_ATTEMPTS or not video_valid:
        reason = (
            f"maximum automatic heal attempts ({_MAX_DOCTOR_HEAL_ATTEMPTS}) exceeded"
            if attempts >= _MAX_DOCTOR_HEAL_ATTEMPTS
            else f"source video missing or incomplete ({video_size} bytes)"
        )
        return SeriesBlockerDiagnosis(
            blocker_job_id, series_key, episode_number, waiting_job_id,
            SeriesDoctorDecision.NEEDS_REVIEW, None, reason,
            video_path=video_path, video_valid=video_valid, video_size=video_size,
            source_url=source_url, attempts=attempts,
        )

    from datetime import datetime, timezone
    now_utc = datetime.now(tz=timezone.utc)
    updated_str = job.get("updated_at") or job.get("created_at")
    is_stale_in_queue = False
    if updated_str:
        try:
            up_dt = datetime.fromisoformat(str(updated_str).replace("Z", "+00:00"))
            if up_dt.tzinfo is None:
                up_dt = up_dt.replace(tzinfo=timezone.utc)
            if (now_utc - up_dt).total_seconds() > _MAX_STALL_INACTIVE_SECONDS:
                is_stale_in_queue = True
        except Exception:
            pass

    for st in reversed(PIPELINE_STAGES):
        if st in {"final_concat", "publish"}:
            continue
        state_language = target_language if st in {"final_concat", "publish"} else None
        st_val = job.get(lang_field(f"{st}_state", state_language))
        if st_val != StageState.DONE.value:
            if not is_stale_in_queue and await _is_job_in_queue(
                redis, st, blocker_job_id, language=target_language
            ):
                return SeriesBlockerDiagnosis(
                    blocker_job_id=blocker_job_id,
                    series_key=series_key,
                    episode_number=episode_number,
                    waiting_job_id=waiting_job_id,
                    decision=SeriesDoctorDecision.IN_QUEUE,
                    target_stage=(f"{st}:{target_language}" if st in {"publish", "final_concat"} and target_language != "vi" else st),
                    reason=f"job item already queued in queue:{st} for {target_language}",
                    video_path=video_path,
                    video_valid=True,
                    video_size=video_size,
                    attempts=attempts,
                    target_language=target_language,
                )

    stuck_stage = "download"
    for st in PIPELINE_STAGES:
        state_language = target_language if st in {"final_concat", "publish"} else None
        if job.get(lang_field(f"{st}_state", state_language)) != StageState.DONE.value:
            stuck_stage = st
            break

    if stuck_stage == "audio_chunk":
        cached_reusable, _ = await cached_audio_chunks_state(redis, blocker_job_id, job)
        if cached_reusable:
            return SeriesBlockerDiagnosis(
                blocker_job_id=blocker_job_id,
                series_key=series_key,
                episode_number=episode_number,
                waiting_job_id=waiting_job_id,
                decision=SeriesDoctorDecision.RESUME,
                target_stage="job_init",
                reason="cached audio chunks reusable; re-routing via job_init",
                video_path=video_path,
                video_valid=True,
                video_size=video_size,
                source_url=source_url,
                attempts=attempts,
                target_language=target_language,
            )

    # Use stage readiness artifact resolution
    try:
        resume_target = await choose_artifact_resume_target(
            redis,
            job_id=blocker_job_id,
            current_stage=stuck_stage,
            requested_stage=stuck_stage,
            language=target_language,
            require_final_done_for_publish=True,
        )
        target_stage = resume_target.stage
    except Exception as exc:
        logger.debug("choose_artifact_resume_target fallback for %s: %s", blocker_job_id, exc)
        target_stage = stuck_stage

    if target_stage in CHUNK_STAGES or target_stage in SEGMENT_STAGES:
        # Re-route through job_init so cached audio chunks are reused instead of
        # replaying audio_chunk over them (which trips the split-replay guard).
        target_stage = "job_init"
    elif target_stage in {"final_concat", "publish"} and target_language != "vi":
        target_stage = f"{target_stage}:{target_language}"

    return SeriesBlockerDiagnosis(
        blocker_job_id=blocker_job_id,
        series_key=series_key,
        episode_number=episode_number,
        waiting_job_id=waiting_job_id,
        decision=SeriesDoctorDecision.RESUME,
        target_stage=target_stage,
        reason=f"source video intact ({video_size} bytes); resuming from {target_stage}",
        video_path=video_path,
        video_valid=True,
        video_size=video_size,
        source_url=source_url,
        attempts=attempts,
        target_language=target_language,
    )


async def heal_series_blocker(
    blackboard: BlackboardClient,
    redis: aioredis.Redis,
    diagnosis: SeriesBlockerDiagnosis,
) -> bool:
    """Execute the recovery decision determined by diagnose_series_blocker."""
    decision = diagnosis.decision
    blocker_job_id = diagnosis.blocker_job_id
    series_key = diagnosis.series_key

    async def allowed(language: str | None = None) -> bool:
        # Ghost pruning remains possible, but an unreadable or held record is
        # never authority for a reset, child unlink, queue cleanup or restart.
        if not await automatic_recovery_allowed(
            blackboard, blocker_job_id,
            require_parent=decision != SeriesDoctorDecision.UNBLOCK_PRUNE,
        ):
            return False
        waiter_language = language or diagnosis.target_language
        return not diagnosis.waiting_job_id or await automatic_recovery_allowed(
            blackboard, diagnosis.waiting_job_id, require_parent=False,
            publish_dependency_stage=(
                f"publish:{waiter_language}"
                if waiter_language and waiter_language != "vi"
                else "publish"
            ),
        )

    if not await allowed():
        return False

    if decision in {
        SeriesDoctorDecision.WAIT_ACTIVE,
        SeriesDoctorDecision.IN_QUEUE,
        SeriesDoctorDecision.COOLDOWN,
        SeriesDoctorDecision.ALREADY_DONE,
    }:
        return False

    lock_key = f"series:doctor:lock:{blocker_job_id}"
    acquired = await redis.set(lock_key, "1", nx=True, ex=30)
    if not acquired:
        return False

    try:
        if not await allowed():
            return False
        # Diagnosis can become stale while a worker takes ownership.
        if decision != SeriesDoctorDecision.UNBLOCK_PRUNE:
            active, _ = await _has_active_inflight(redis, blocker_job_id)
            if active:
                return False
        cooldown_key = f"series:doctor:cooldown:{blocker_job_id}"
        attempts_key = f"series:doctor:attempts:{blocker_job_id}"

        if decision == SeriesDoctorDecision.RESUME:
            target_stage = diagnosis.target_stage or "job_init"
            if target_stage in CHUNK_STAGES or target_stage in SEGMENT_STAGES:
                target_stage = "job_init"
            base_stage = target_stage.split(":", 1)[0]
            stage_language = target_stage.partition(":")[2]
            language = diagnosis.target_language or stage_language
            if not language and base_stage in {"final_concat", "publish"}:
                current_fields = await blackboard.get_job_fields(blocker_job_id)
                language = _select_pending_language(current_fields or {})
            language = language or "vi"
            if base_stage in {"final_concat", "publish"}:
                target_stage = (
                    base_stage if language == "vi" else f"{base_stage}:{language}"
                )

            if base_stage == "publish":
                readiness_stage = "publish" if language == "vi" else f"publish:{language}"
                readiness = await check_stage_readiness(
                    blackboard,
                    blocker_job_id,
                    readiness_stage,
                )
                path = (await blackboard.get_job_fields(blocker_job_id)).get(lang_field("final_video_path", language), "")
                if not readiness.ready or not path or not await FFmpegRunner().has_video_stream(path):
                    logger.info(
                        "series doctor: withholding publish job=%s language=%s reason=%s",
                        blocker_job_id,
                        language,
                        readiness.reason,
                    )
                    return False

            payload = build_queue_payload_for_stage(
                target_stage,
                job_id=blocker_job_id,
                language=language,
            )
            if not await allowed(language) or await _is_job_in_queue(redis, base_stage, blocker_job_id, language):
                return False
            fields = await blackboard.get_job_fields(blocker_job_id)
            provider_hold = fields.get("error_code") in _PROVIDER_HOLDS or fields.get("translation_retry_at")
            if provider_hold and base_stage not in {"publish", "final_concat"}:
                return False
            current = await blackboard.get_stage_state(blocker_job_id, target_stage)
            if current == StageState.DONE and base_stage == "publish":
                return False
            if base_stage == "final_concat" and not (await check_stage_readiness(
                blackboard, blocker_job_id, target_stage,
            )).ready:
                return False
            revision_field = f"revision:{base_stage}"
            accepted = await blackboard.schedule_stage_recovery(
                blocker_job_id, target_stage, current, next_state=StageState.PENDING, payload=payload,
                expected_fields={key: fields.get(key, "") for key in (
                    "status", revision_field, "error_code", "translation_retry_at",
                )},
                automatic_parent=True,
                updates={key: fields[key] for key in ("error_code", "error_message") if provider_hold and key in fields},
                clear_fields=("series_stall_detected", "series_blocking_downstream") + (
                    () if provider_hold else ("error_code", "error_message")
                ),
            )
            if not accepted:
                return False
            logger.info("[SERIES DOCTOR] Resuming blocker job=%s at stage=%s: %s", blocker_job_id, target_stage, diagnosis.reason)

            # Update attempts & cooldown
            await redis.setex(cooldown_key, _DOCTOR_COOLDOWN_SECONDS, "1")
            new_attempts = await redis.incr(attempts_key)
            await redis.expire(attempts_key, 86400)

            await blackboard.set_job_fields(
                blocker_job_id,
                {
                    "series_doctor_last_action": "resume",
                    "series_doctor_stage": target_stage,
                    "series_doctor_attempts": str(new_attempts),
                },
            )
            return True

        elif decision in {
            SeriesDoctorDecision.NEEDS_REVIEW,
            SeriesDoctorDecision.CLEAN_RESTART,
            SeriesDoctorDecision.MAX_HEALS_EXCEEDED,
        }:
            await blackboard.set_job_fields(blocker_job_id, {
                "series_doctor_last_action": "needs_review",
                "series_doctor_reason": diagnosis.reason,
            })
            await redis.setex(cooldown_key, _DOCTOR_COOLDOWN_SECONDS, "1")
            return False

        elif decision == SeriesDoctorDecision.UNBLOCK_PRUNE:
            logger.warning(
                "[SERIES DOCTOR] Pruning unrecoverable blocker job=%s from series=%s index. Reason: %s",
                blocker_job_id, series_key, diagnosis.reason,
            )

            zkey = series_episodes_key(series_key)
            await redis.zrem(zkey, blocker_job_id)

            cur_status = await blackboard.get_job_status(blocker_job_id)
            if cur_status not in (JobStatus.CANCELLED, JobStatus.FAILED):
                try:
                    await blackboard.set_job_status(blocker_job_id, cur_status, JobStatus.FAILED)
                except Exception:
                    await redis.hset(job_key(blocker_job_id), "status", JobStatus.FAILED.value)
                await blackboard.set_job_fields(
                    blocker_job_id,
                    {
                        "error_code": "SeriesBlockerPermanentFailure",
                        "error_message": diagnosis.reason,
                    },
                )

            # Unblock downstream waiting job if present
            if diagnosis.waiting_job_id:
                await blackboard.clear_job_fields(
                    diagnosis.waiting_job_id,
                    (
                        "waiting_for_dependency",
                        "waiting_for_reason",
                        "waiting_for_job_id",
                        "waiting_for_episode",
                        "waiting_since",
                    ),
                )
                logger.info(
                    "[SERIES DOCTOR] Cleared waiting_for_dependency on downstream job=%s",
                    diagnosis.waiting_job_id,
                )
            return True

    finally:
        await redis.delete(lock_key)

    return False


async def check_and_heal_series_dependency(
    blackboard: BlackboardClient,
    redis: aioredis.Redis,
    blocker_job_id: str,
    series_key: str,
    waiting_job_id: Optional[str] = None,
) -> SeriesBlockerDiagnosis:
    """Convenience helper: diagnose and immediately execute healing action if appropriate."""
    diagnosis = await diagnose_series_blocker(
        blackboard,
        redis,
        blocker_job_id,
        series_key,
        waiting_job_id=waiting_job_id,
    )
    if diagnosis.decision in {
        SeriesDoctorDecision.RESUME,
        SeriesDoctorDecision.NEEDS_REVIEW,
        SeriesDoctorDecision.CLEAN_RESTART,
        SeriesDoctorDecision.UNBLOCK_PRUNE,
        SeriesDoctorDecision.MAX_HEALS_EXCEEDED,
    }:
        await heal_series_blocker(blackboard, redis, diagnosis)
    return diagnosis
