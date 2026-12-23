"""Reconcile TTS/overlay work that was popped or lost across worker restarts.

The normal TTS worker marks a segment DONE only after writing its audio file.
A crash between the file write and the state write leaves ``tts_state`` pending
while ``audio_path`` exists; the recovery scanner intentionally skips segments
with existing audio, so those segments never re-enter ``queue:tts`` and the
chunk never reaches ``queue:overlay_chunk``.

This module heals that state gap idempotently:
- mark pending segments whose audio file + duration already exist as DONE;
- re-emit missing TTS items from persisted translations (reusing the existing
  ``recovery_executor._reemit_missing_tts_segments`` helper);
- enqueue overlay chunks whose per-language readiness is already satisfied.
"""

from __future__ import annotations

import json
import logging
import os
from bisect import bisect_right
from typing import Any, Iterable

import redis.asyncio as aioredis

from sever.core.blackboard import BlackboardClient
from sever.core.enums import StageState
from sever.core.stage_readiness import check_stage_readiness
from sever.recovery import recovery_executor
from sever.recovery.candidate_builder import queue_contains_item

logger = logging.getLogger(__name__)

_RECONCILE_LOCK_PREFIX = "recovery:tts_gap:"
_RECONCILE_LOCK_TTL_SECONDS = 300
_RECONCILE_CURSOR_KEY = "recovery:tts_gap_cursor"


def _target_languages(job: dict[str, str]) -> list[str]:
    try:
        parsed = json.loads(job.get("target_languages") or '["vi"]')
    except (TypeError, ValueError, json.JSONDecodeError):
        return ["vi"]
    if not isinstance(parsed, list) or not parsed:
        return ["vi"]
    return [str(lang) for lang in dict.fromkeys(parsed) if lang]


def _suffix(lang: str, base: str) -> str:
    return base if lang == "vi" else f"{base}:{lang}"


def _chunk_index(key: str) -> int | None:
    parts = key.split(":")
    if len(parts) != 4 or parts[0] != "job" or parts[2] != "chunk":
        return None
    try:
        return int(parts[3])
    except (TypeError, ValueError):
        return None


async def _mark_audio_ready_segments_done(
    blackboard: BlackboardClient,
    job_id: str,
    languages: Iterable[str],
) -> int:
    """Set tts_state=done for pending segments whose audio file already exists."""
    if await recovery_executor._automatic_tts_recovery_job(blackboard, job_id) is None:
        return 0
    marked = 0
    for lang in languages:
        state_field = _suffix(lang, "tts_state")
        audio_field = _suffix(lang, "audio_path")
        duration_field = _suffix(lang, "tts_duration_ms")
        async for key in blackboard.redis_client.scan_iter(
            match=f"job:{job_id}:chunk:*:segment:*", count=1000
        ):
            segment_key = key.decode() if isinstance(key, bytes) else str(key)
            segment = await blackboard.redis_client.hgetall(segment_key)
            if not segment:
                continue
            state = segment.get(state_field)
            if state in (StageState.DONE.value, StageState.RUNNING.value):
                continue
            audio_path = str(segment.get(audio_field) or "")
            if not audio_path or not os.path.exists(audio_path):
                continue
            try:
                duration = float(segment.get(duration_field) or 0.0)
            except (TypeError, ValueError):
                duration = 0.0
            if duration <= 0:
                continue
            parts = segment_key.split(":")
            if len(parts) != 6:
                continue
            try:
                chunk_index, segment_index = int(parts[3]), int(parts[5])
            except (TypeError, ValueError):
                continue
            if await recovery_executor._automatic_tts_recovery_job(blackboard, job_id) is None:
                return marked
            await blackboard.set_segment_fields(
                job_id,
                chunk_index,
                segment_index,
                {
                    state_field: StageState.DONE.value,
                    "queue_state": "none",
                },
            )
            marked += 1
    return marked


async def _enqueue_ready_finals(
    blackboard: BlackboardClient,
    job_id: str,
    languages: Iterable[str],
) -> int:
    """Enqueue final_concat lanes whose overlay work is fully done.

    The overlay worker only emits the final barrier when the last chunk of a
    language finishes. If translate/tts for that language commits afterwards,
    nothing re-checks and the final never gets queued; this closes that gap.
    """
    if await recovery_executor._automatic_tts_recovery_job(blackboard, job_id) is None:
        return 0
    job = await blackboard.get_job_fields(job_id)
    if not job:
        return 0
    queued = await _queued_final_languages(blackboard, job_id)
    pushed = 0
    for lang in languages:
        if lang in queued:
            continue
        state_field = _suffix(lang, "final_concat_state")
        current = str(job.get(state_field) or "")
        if current in (StageState.DONE.value, StageState.RUNNING.value):
            continue
        stage = "final_concat" if lang == "vi" else f"final_concat:{lang}"
        readiness = await check_stage_readiness(
            blackboard, job_id, stage,
        )
        if not readiness.ready:
            continue
        if await recovery_executor._automatic_tts_recovery_job(blackboard, job_id) is None:
            return pushed
        await blackboard.set_job_fields(
            job_id, {state_field: StageState.RETRY_SCHEDULED.value}
        )
        await blackboard.enqueue_stage_item(
            "final_concat",
            {
                "job_id": job_id,
                "item_id": f"{job_id}:{lang}",
                "language": lang,
            },
        )
        queued.add(lang)
        pushed += 1
    return pushed


async def _queued_final_languages(
    blackboard: BlackboardClient, job_id: str,
) -> set[str]:
    """Languages of this job already waiting in queue:final_concat."""
    langs: set[str] = set()
    try:
        raw_items = await blackboard.redis_client.lrange("queue:final_concat", 0, -1)
    except Exception:
        return langs
    for raw in raw_items or []:
        text = raw.decode() if isinstance(raw, bytes) else str(raw)
        if job_id not in text:
            continue
        try:
            payload = json.loads(text)
        except (TypeError, ValueError, json.JSONDecodeError):
            continue
        if isinstance(payload, dict) and payload.get("job_id") == job_id:
            langs.add(str(payload.get("language") or "vi"))
    return langs


async def _enqueue_ready_overlay_chunks(
    blackboard: BlackboardClient,
    job_id: str,
    languages: Iterable[str],
) -> int:
    """Enqueue chunks whose per-language overlay readiness already passes."""
    if await recovery_executor._automatic_tts_recovery_job(blackboard, job_id) is None:
        return 0
    # Các item overlay đã nằm sẵn trong queue -> không đẩy trùng, không reset state.
    queued_ids = await _queued_overlay_item_ids(blackboard, job_id)
    pushed = 0
    for lang in languages:
        overlay_stage = "overlay_chunk" if lang == "vi" else f"overlay_chunk:{lang}"
        state_field = _suffix(lang, "overlay_chunk_state")
        async for raw_key in blackboard.redis_client.scan_iter(
            match=f"job:{job_id}:chunk:*", count=1000
        ):
            key = raw_key.decode() if isinstance(raw_key, bytes) else str(raw_key)
            chunk_index = _chunk_index(key)
            if chunk_index is None:
                continue
            chunk = await blackboard.get_chunk_fields(job_id, chunk_index)
            if not chunk:
                continue
            current_state = str(chunk.get(state_field) or "")
            if current_state == StageState.DONE.value:
                continue
            # Chunk đang render: tuyệt đối không reset sang retry_scheduled, nếu không
            # worker render xong sẽ dính StageCasConflict và phải render lại từ đầu.
            if current_state == StageState.RUNNING.value:
                continue
            item_id = f"job:{job_id}:chunk:{chunk_index}:{lang}"
            if item_id in queued_ids:
                continue
            readiness = await check_stage_readiness(
                blackboard, job_id, overlay_stage, chunk_index=chunk_index
            )
            if not readiness.ready:
                continue
            if await recovery_executor._automatic_tts_recovery_job(blackboard, job_id) is None:
                return pushed
            await blackboard.set_chunk_fields(
                job_id,
                chunk_index,
                {state_field: StageState.RETRY_SCHEDULED.value},
            )
            if await recovery_executor._automatic_tts_recovery_job(blackboard, job_id) is None:
                return pushed
            await blackboard.enqueue_stage_item(
                "overlay_chunk",
                {
                    "job_id": job_id,
                    "chunk_index": chunk_index,
                    "item_id": item_id,
                    "language": lang,
                },
            )
            queued_ids.add(item_id)
            pushed += 1
    return pushed


async def _queued_overlay_item_ids(blackboard: BlackboardClient, job_id: str) -> set[str]:
    """Lấy tập item_id overlay của job đang chờ trong queue:overlay_chunk (đúng theo ngôn ngữ)."""
    ids: set[str] = set()
    try:
        raw_items = await blackboard.redis_client.lrange("queue:overlay_chunk", 0, -1)
    except Exception:
        return ids
    prefix = f"job:{job_id}:chunk:"
    for raw in raw_items or []:
        text = raw.decode() if isinstance(raw, bytes) else str(raw)
        if job_id not in text:
            continue
        try:
            payload = json.loads(text)
        except (TypeError, ValueError, json.JSONDecodeError):
            continue
        if not isinstance(payload, dict):
            continue
        item_id = str(payload.get("item_id") or "")
        if not item_id and payload.get("chunk_index") is not None:
            item_id = f"{prefix}{payload.get('chunk_index')}:{payload.get('language') or 'vi'}"
        if item_id.startswith(prefix):
            ids.add(item_id)
    return ids


async def _enqueue_ready_watermark(
    blackboard: BlackboardClient,
    job_id: str,
    job: dict[str, str],
) -> int:
    """Requeue watermark when its state was lost but its inputs are ready."""
    if await recovery_executor._automatic_tts_recovery_job(blackboard, job_id) is None:
        return 0
    if job.get("watermark_state") == StageState.DONE.value:
        return 0
    if job.get("watermark_state") == StageState.RUNNING.value:
        return 0
    if await queue_contains_item(blackboard.redis_client, "watermark", job_id):
        return 0
    if await blackboard.is_inflight_valid("watermark", job_id):
        return 0
    readiness = await check_stage_readiness(blackboard, job_id, "watermark")
    if not readiness.ready:
        return 0
    if await recovery_executor._automatic_tts_recovery_job(blackboard, job_id) is None:
        return 0
    await blackboard.set_job_fields(
        job_id, {"watermark_state": StageState.RETRY_SCHEDULED.value}
    )
    if await recovery_executor._automatic_tts_recovery_job(blackboard, job_id) is None:
        return 0
    await blackboard.enqueue_stage_item(
        "watermark", {"job_id": job_id, "item_id": job_id}
    )
    return 1


async def reconcile_job(
    blackboard: BlackboardClient,
    job_id: str,
) -> dict[str, int]:
    job = await recovery_executor._automatic_tts_recovery_job(blackboard, job_id)
    if job is None:
        return {"marked": 0, "tts_emitted": 0, "overlay_pushed": 0, "watermark_pushed": 0}
    languages = _target_languages(job)
    watermark_pushed = await _enqueue_ready_watermark(blackboard, job_id, job)
    marked = await _mark_audio_ready_segments_done(blackboard, job_id, languages)
    emitted = await recovery_executor._reemit_missing_tts_segments(
        blackboard.redis_client, blackboard, job_id
    )
    pushed = await _enqueue_ready_overlay_chunks(blackboard, job_id, languages)
    pushed += await _enqueue_ready_finals(blackboard, job_id, languages)
    if marked or emitted or pushed or watermark_pushed:
        logger.info(
            "tts gap reconcile job=%s marked_audio_done=%d tts_emitted=%d overlay_pushed=%d watermark_pushed=%d",
            job_id, marked, emitted, pushed, watermark_pushed,
        )
    return {
        "marked": marked,
        "tts_emitted": emitted,
        "overlay_pushed": pushed,
        "watermark_pushed": watermark_pushed,
    }


async def reconcile_active_jobs(
    redis: aioredis.Redis,
    blackboard: BlackboardClient,
    *,
    max_jobs: int = 2,
) -> dict[str, int]:
    """Run one bounded reconciliation pass over active jobs.

    A five-minute per-job lock prevents the recovery loop from rescanning a job
    every 30 seconds while its thousands of TTS items are still being consumed.
    The persisted cursor rotates the bounded batch so expired locks on earlier
    IDs cannot starve later jobs, including across recovery-worker restarts.
    """
    totals = {
        "jobs": 0,
        "marked": 0,
        "tts_emitted": 0,
        "overlay_pushed": 0,
        "watermark_pushed": 0,
    }
    if max_jobs <= 0:
        return totals
    active = sorted({
        value.decode() if isinstance(value, bytes) else str(value)
        for value in await blackboard.get_active_job_ids()
    })
    if not active:
        return totals
    raw_cursor = await redis.get(_RECONCILE_CURSOR_KEY)
    cursor = raw_cursor.decode() if isinstance(raw_cursor, bytes) else str(raw_cursor or "")
    start = bisect_right(active, cursor)
    ordered = active[start:] + active[:start]
    for job_id in ordered:
        if totals["jobs"] >= max_jobs:
            break
        lock_key = _RECONCILE_LOCK_PREFIX + job_id
        acquired = await redis.set(
            lock_key, "1", nx=True, ex=_RECONCILE_LOCK_TTL_SECONDS
        )
        if not acquired:
            continue
        job = await recovery_executor._automatic_tts_recovery_job(blackboard, job_id)
        if job is None:
            continue
        # Only jobs with unfinished TTS/overlay work are candidates. Terminal
        # jobs are left to the normal history/cleanup path.
        if str(job.get("status") or "").lower() in {
            "uploaded", "completed", "failed", "cancelled", "ready_for_upload"
        }:
            continue
        tts_state = str(job.get("tts_state") or "").lower()
        overlay_state = str(job.get("overlay_chunk_state") or "").lower()
        if tts_state not in {"pending", "running", "retry_scheduled", "none", ""} and overlay_state not in {"pending", "running", "retry_scheduled", "none", ""}:
            continue
        # Commit progress before expensive work: cancellation or a failed job
        # must not make the next cycle/restarted worker retry the same prefix.
        await redis.set(_RECONCILE_CURSOR_KEY, job_id)
        result = await reconcile_job(blackboard, job_id)
        totals["jobs"] += 1
        for key in ("marked", "tts_emitted", "overlay_pushed", "watermark_pushed"):
            totals[key] += result[key]
    return totals
