"""Series Dependency Doctor & Reconciler.

Proactively diagnoses and unblocks earlier episodes in a series (playlist / shortfilm)
when downstream episodes are finished or waiting.

Cross-references dependent jobs, checks physical artifacts on disk, and makes
intelligent, controlled recovery decisions:
  1. RESUME (giữ những gì đã có): Video & artifacts are valid; resume from the furthest safe stage.
  2. CLEAN_RESTART (làm sạch & tải lại mới từ link): Video is missing/corrupted or repeated failures;
     clean corrupt artifacts & chunk keys, re-download from source_url.
  3. UNBLOCK_PRUNE: Target job is cancelled, deleted, or ghost in ZSET; prune from series ZSET.
"""

from __future__ import annotations

import json
import logging
import os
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
)
from sever.core.enums import (
    JobStatus,
    StageState,
)
from sever.core.keys import (
    chunk_key,
    job_key,
    queue_key,
    segment_key,
    series_episodes_key,
)
from sever.recovery.models import QueueState
from sever.recovery.parent_hold import automatic_recovery_allowed
from sever.core.stage_readiness import (
    build_queue_payload_for_stage,
    choose_artifact_resume_target,
)

logger = logging.getLogger(__name__)

_DOCTOR_COOLDOWN_SECONDS = 60
_MAX_DOCTOR_HEAL_ATTEMPTS = 5
_MIN_VALID_VIDEO_SIZE_BYTES = 100 * 1024  # 100 KB minimum for a valid video file
_MAX_STALL_INACTIVE_SECONDS = 900  # 15 phut khong progress -> 80% treo


class SeriesDoctorDecision(str, Enum):
    WAIT_ACTIVE = "wait_active"
    IN_QUEUE = "in_queue"
    RESUME = "resume"
    CLEAN_RESTART = "clean_restart"
    UNBLOCK_PRUNE = "unblock_prune"
    ALREADY_DONE = "already_done"
    COOLDOWN = "cooldown"
    MAX_HEALS_EXCEEDED = "max_heals_exceeded"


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


async def _has_active_inflight(redis: aioredis.Redis, job_id: str) -> tuple[bool, str]:
    """Check if any worker currently holds an active inflight claim for job_id."""
    cursor = 0
    pattern = f"inflight:*:{job_id}*"
    while True:
        cursor, keys = await redis.scan(cursor=cursor, match=pattern, count=20)
        for raw_k in keys:
            k = raw_k.decode() if isinstance(raw_k, bytes) else str(raw_k)
            ttl = await redis.ttl(k)
            if ttl > 0:
                parts = k.split(":")
                stage_name = parts[1] if len(parts) > 1 else "unknown"
                return True, stage_name
        if cursor == 0:
            break
    return False, ""


async def _is_job_in_queue(redis: aioredis.Redis, stage: str, job_id: str) -> bool:
    """Check if job_id or its chunks/segments are already present in queue:<stage>."""
    base_stage = stage.split(":", 1)[0] if ":" in stage else stage
    q_key = queue_key(base_stage)
    items = await redis.lrange(q_key, 0, 500)
    for raw_item in items:
        try:
            item_str = raw_item.decode() if isinstance(raw_item, bytes) else raw_item
            payload = json.loads(item_str)
            if payload.get("job_id") == job_id:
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
    """Inspect the earlier episode blocker and decide whether to RESUME or CLEAN_RESTART."""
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
        or job.get("publish_state") == StageState.DONE.value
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

    # 2. Inspect physical files on disk
    final_video_path = job.get("final_video_path")
    final_size = _get_file_size(final_video_path)
    final_video_valid = final_size >= _MIN_VALID_VIDEO_SIZE_BYTES

    if final_video_valid:
        # Final video is already rendered on disk!
        # Just needs to be published or transitioned.
        return SeriesBlockerDiagnosis(
            blocker_job_id=blocker_job_id,
            series_key=series_key,
            episode_number=episode_number,
            waiting_job_id=waiting_job_id,
            decision=SeriesDoctorDecision.RESUME,
            target_stage="publish",
            reason=f"final video already rendered on disk ({final_size} bytes); resuming publish",
            video_path=final_video_path,
            video_valid=True,
            video_size=final_size,
            final_video_valid=True,
            attempts=attempts,
        )

    video_path = job.get("video_path")
    video_size = _get_file_size(video_path)
    video_valid = video_size >= _MIN_VALID_VIDEO_SIZE_BYTES
    source_url = job.get("source_url")

    # 3. Check attempt limit / circuit breaker
    if attempts >= _MAX_DOCTOR_HEAL_ATTEMPTS:
        # If we repeatedly failed to resume despite valid video, escalate to clean restart
        has_tried_clean = job.get("series_doctor_tried_clean") == "true"
        if not has_tried_clean and source_url:
            return SeriesBlockerDiagnosis(
                blocker_job_id=blocker_job_id,
                series_key=series_key,
                episode_number=episode_number,
                waiting_job_id=waiting_job_id,
                decision=SeriesDoctorDecision.CLEAN_RESTART,
                target_stage="download",
                reason=(
                    f"blocker exceeded {attempts} resume attempts; "
                    "escalating to CLEAN_RESTART from source URL"
                ),
                video_path=video_path,
                video_valid=video_valid,
                video_size=video_size,
                source_url=source_url,
                attempts=attempts,
            )
        return SeriesBlockerDiagnosis(
            blocker_job_id=blocker_job_id,
            series_key=series_key,
            episode_number=episode_number,
            waiting_job_id=waiting_job_id,
            decision=SeriesDoctorDecision.MAX_HEALS_EXCEEDED,
            target_stage=None,
            reason=f"maximum automatic heal attempts ({_MAX_DOCTOR_HEAL_ATTEMPTS}) exceeded",
            video_path=video_path,
            video_valid=video_valid,
            video_size=video_size,
            source_url=source_url,
            attempts=attempts,
        )

    # 4. If source video is MISSING or CORRUPTED (< 100KB)
    if not video_valid:
        if source_url:
            return SeriesBlockerDiagnosis(
                blocker_job_id=blocker_job_id,
                series_key=series_key,
                episode_number=episode_number,
                waiting_job_id=waiting_job_id,
                decision=SeriesDoctorDecision.CLEAN_RESTART,
                target_stage="download",
                reason=(
                    f"source video missing or corrupted ({video_size} bytes); "
                    f"clean restart from link {source_url}"
                ),
                video_path=video_path,
                video_valid=False,
                video_size=video_size,
                source_url=source_url,
                attempts=attempts,
            )
        return SeriesBlockerDiagnosis(
            blocker_job_id=blocker_job_id,
            series_key=series_key,
            episode_number=episode_number,
            waiting_job_id=waiting_job_id,
            decision=SeriesDoctorDecision.UNBLOCK_PRUNE,
            target_stage=None,
            reason="source video missing and job has no source_url to re-download",
            video_path=video_path,
            video_valid=False,
            video_size=video_size,
            attempts=attempts,
        )

    # 5. Source video EXISTS and is VALID: Find furthest safe stage to RESUME
    # Determine the earliest non-done stage
    stuck_stage = "download"
    for st in PIPELINE_STAGES:
        st_val = job.get(f"{st}_state")
        if st_val != StageState.DONE.value:
            stuck_stage = st
            break

    # If ANY non-done stage item is already sitting in Redis queue, don't double-enqueue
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

    for st in PIPELINE_STAGES:
        st_val = job.get(f"{st}_state")
        if st_val != StageState.DONE.value:
            if not is_stale_in_queue and await _is_job_in_queue(redis, st, blocker_job_id):
                return SeriesBlockerDiagnosis(
                    blocker_job_id=blocker_job_id,
                    series_key=series_key,
                    episode_number=episode_number,
                    waiting_job_id=waiting_job_id,
                    decision=SeriesDoctorDecision.IN_QUEUE,
                    target_stage=st,
                    reason=f"job item already queued in queue:{st}",
                    video_path=video_path,
                    video_valid=True,
                    video_size=video_size,
                    attempts=attempts,
                )

    # Use stage readiness artifact resolution
    try:
        resume_target = await choose_artifact_resume_target(
            redis,
            job_id=blocker_job_id,
            current_stage=stuck_stage,
            requested_stage=stuck_stage,
        )
        target_stage = resume_target.stage
    except Exception as exc:
        logger.debug("choose_artifact_resume_target fallback for %s: %s", blocker_job_id, exc)
        target_stage = stuck_stage

    if target_stage in CHUNK_STAGES or target_stage in SEGMENT_STAGES:
        target_stage = "audio_chunk"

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

    async def allowed() -> bool:
        # Ghost pruning remains possible, but an unreadable or held record is
        # never authority for a reset, child unlink, queue cleanup or restart.
        if not await automatic_recovery_allowed(
            blackboard, blocker_job_id,
            require_parent=decision != SeriesDoctorDecision.UNBLOCK_PRUNE,
        ):
            return False
        return not diagnosis.waiting_job_id or await automatic_recovery_allowed(
            blackboard, diagnosis.waiting_job_id, require_parent=False,
            publish_dependency_stage="publish",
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
        cooldown_key = f"series:doctor:cooldown:{blocker_job_id}"
        attempts_key = f"series:doctor:attempts:{blocker_job_id}"

        if decision == SeriesDoctorDecision.RESUME:
            target_stage = diagnosis.target_stage or "audio_chunk"
            if target_stage in CHUNK_STAGES or target_stage in SEGMENT_STAGES:
                target_stage = "audio_chunk"
            from sever.recovery.candidate_builder import remove_queue_item
            for st in PIPELINE_STAGES:
                await remove_queue_item(redis, st, blocker_job_id)

            logger.info(
                "[SERIES DOCTOR] Resuming blocker job=%s (series=%s ep=%s) at stage=%s. Reason: %s",
                blocker_job_id, series_key, diagnosis.episode_number, target_stage, diagnosis.reason,
            )

            # Clear error flags & stall markers
            await blackboard.clear_job_fields(
                blocker_job_id,
                (
                    "error_code",
                    "error_message",
                    "series_stall_detected",
                    "series_blocking_downstream",
                ),
            )

            # Reset the target stage state
            await blackboard.reset_stage_state_for_recovery(
                blocker_job_id, target_stage, next_state=StageState.PENDING
            )

            # Re-enqueue item to target stage
            payload = build_queue_payload_for_stage(target_stage, job_id=blocker_job_id)
            base_stage = target_stage.split(":", 1)[0] if ":" in target_stage else target_stage
            await blackboard.enqueue_stage_item(base_stage, payload)

            # Ensure job status is running (bypass FSM for terminal states)
            cur_status = await blackboard.get_job_status(blocker_job_id)
            if cur_status not in (JobStatus.RUNNING, JobStatus.PENDING):
                try:
                    await blackboard.set_job_status(blocker_job_id, cur_status, JobStatus.RUNNING)
                except Exception:
                    # FSM doesn't allow failed→running; force-write via raw hset
                    await redis.hset(job_key(blocker_job_id), "status", JobStatus.RUNNING.value)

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

        elif decision == SeriesDoctorDecision.CLEAN_RESTART:
            logger.warning(
                "[SERIES DOCTOR] Clean restarting blocker job=%s (series=%s ep=%s) from link. Reason: %s",
                blocker_job_id, series_key, diagnosis.episode_number, diagnosis.reason,
            )

            # Clean corrupt/partial artifacts on disk
            job_data = await blackboard.get_job_fields(blocker_job_id)
            out_dir = job_data.get("output_dir")
            if out_dir and Path(out_dir).is_dir():
                try:
                    for item in Path(out_dir).iterdir():
                        if item.suffix in {".mp4", ".wav", ".mp3", ".jsonl", ".ass", ".srt"}:
                            item.unlink(missing_ok=True)
                except OSError as exc:
                    logger.debug("Failed removing partial files in %s: %s", out_dir, exc)

            # Clean Redis chunk & segment keys for this job
            cursor = 0
            while True:
                cursor, chunk_keys = await redis.scan(
                    cursor=cursor, match=f"job:{blocker_job_id}:chunk:*", count=100
                )
                if chunk_keys:
                    str_keys = [k.decode() if isinstance(k, bytes) else str(k) for k in chunk_keys]
                    unlink_fn = getattr(redis, "unlink", redis.delete)
                    await unlink_fn(*str_keys)
                if cursor == 0:
                    break

            # Reset all stage states to pending
            reset_fields: dict[str, str] = {
                "retry_count": "0",
                "retry_count_current_stage": "0",
                "series_doctor_tried_clean": "true",
            }
            for st in PIPELINE_STAGES:
                reset_fields[f"{st}_state"] = StageState.PENDING.value
            await blackboard.set_job_fields(blocker_job_id, reset_fields)

            # Clear artifact paths
            await blackboard.clear_job_fields(
                blocker_job_id,
                (
                    "video_path",
                    "vocals_path",
                    "final_video_path",
                    "segments_manifest",
                    "error_code",
                    "error_message",
                    "series_stall_detected",
                    "series_blocking_downstream",
                ),
            )

            from sever.recovery.candidate_builder import remove_queue_item
            for st in PIPELINE_STAGES:
                await remove_queue_item(redis, st, blocker_job_id)

            # Enqueue to download stage
            payload = build_queue_payload_for_stage("download", job_id=blocker_job_id)
            await blackboard.enqueue_stage_item("download", payload)

            cur_status = await blackboard.get_job_status(blocker_job_id)
            if cur_status not in (JobStatus.RUNNING, JobStatus.PENDING):
                try:
                    await blackboard.set_job_status(blocker_job_id, cur_status, JobStatus.RUNNING)
                except Exception:
                    await redis.hset(job_key(blocker_job_id), "status", JobStatus.RUNNING.value)

            await redis.setex(cooldown_key, _DOCTOR_COOLDOWN_SECONDS, "1")
            new_attempts = await redis.incr(attempts_key)
            await redis.expire(attempts_key, 86400)

            await blackboard.set_job_fields(
                blocker_job_id,
                {
                    "series_doctor_last_action": "clean_restart",
                    "series_doctor_stage": "download",
                    "series_doctor_attempts": str(new_attempts),
                },
            )
            return True

        elif decision in {SeriesDoctorDecision.UNBLOCK_PRUNE, SeriesDoctorDecision.MAX_HEALS_EXCEEDED}:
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
        SeriesDoctorDecision.CLEAN_RESTART,
        SeriesDoctorDecision.UNBLOCK_PRUNE,
        SeriesDoctorDecision.MAX_HEALS_EXCEEDED,
    }:
        await heal_series_blocker(blackboard, redis, diagnosis)
    return diagnosis
