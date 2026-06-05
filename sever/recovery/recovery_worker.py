"""RecoveryWorker — periodic blackboard scanner and retry/rollback orchestrator.

Scans Redis for failed or stale job, chunk, and segment items, decides the
correct recovery action per the retry matrix, and requeues items with
deduplication locking.

Usage::

    import redis.asyncio as aioredis
    from sever.core.blackboard import BlackboardClient
    from sever.core.event_emitter import EventEmitter
    from sever.recovery.recovery_worker import RecoveryWorker

    redis_client = aioredis.from_url("redis://localhost:6379")
    bb = BlackboardClient(redis_client)
    emitter = EventEmitter(redis_client)
    worker = RecoveryWorker(redis=redis_client, blackboard=bb, event_emitter=emitter)
    await worker.start()
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from pathlib import Path
from typing import List, Optional

import redis.asyncio as aioredis

from sever.core.blackboard import BlackboardClient
from sever.core.contracts import (
    CHUNK_STAGES,
    JOB_STAGES,
    QUEUE_ITEM_SCHEMAS,
    SEGMENT_STAGES,
    QueueItemScope,
    validate_queue_item,
)
from sever.core.enums import TERMINAL_JOB_STATUSES, JobStatus, StageState
from sever.core.event_emitter import EventEmitter
from sever.core.ffmpeg import FFmpegRunner
from sever.core.keys import queue_key, recovery_lock_key
from sever.core.stage_readiness import check_stage_readiness, choose_artifact_resume_target
from sever.core.worker_runtime import WorkerRuntimeBase
from sever.recovery.audit import write_audit_trail
from sever.recovery.classifier import (
    ClassifierDecision,
    ClassifierDecisionType,
    ClassifierInput,
    classify,
)
from sever.recovery.models import QueueState, RecoveryAction, RecoveryCandidate, RuntimeState
from sever.recovery.snapshot import RecoverySnapshotBuilder
from sever.telemetry.client import track

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Pipeline stage order and rollback floor
# ---------------------------------------------------------------------------

PIPELINE_STAGES: List[str] = [
    "job_init",
    "metadata",
    "download",
    "watermark",
    "audio_chunk",
    "stt",
    "translate",
    "tts",
    "overlay_chunk",
    "final_concat",
    "publish",
]

# Cannot rollback past this stage (inclusive lower bound).
ROLLBACK_FLOOR = "audio_chunk"

# Regex patterns for ownership scopes.
_JOB_KEY_RE = re.compile(r"^job:(?P<job_id>[^:]+)$")
_CHUNK_KEY_RE = re.compile(r"^job:(?P<job_id>[^:]+):chunk:(?P<chunk_index>\d+)$")
_SEGMENT_KEY_RE = re.compile(
    r"^job:(?P<job_id>[^:]+):chunk:(?P<chunk_index>\d+):segment:(?P<segment_index>\d+)$"
)
_GAP_KEY_RE = re.compile(
    r"^job:(?P<job_id>[^:]+):chunk:(?P<chunk_index>\d+):gap:(?P<segment_index>\d+)$"
)

_RECOVERY_LOCK_TTL = 30  # seconds
_QUEUE_GAP_RECOVERY_COOLDOWN_SECONDS = 60
_MAX_STT_SAME_STAGE_RECOVERY_ATTEMPTS = 3
_MAX_TRANSLATE_RECOVERY_ATTEMPTS = 3


class RecoveryWorker(WorkerRuntimeBase):
    """Periodic blackboard scanner that detects and recovers failed/stale items.

    Inherits lifecycle management (start/stop/graceful_shutdown) from
    :class:`~sever.core.worker_runtime.WorkerRuntimeBase`.

    Args:
        redis: An already-connected ``redis.asyncio.Redis`` instance.
        blackboard: A :class:`~sever.core.blackboard.BlackboardClient` instance.
        event_emitter: Optional :class:`~sever.core.event_emitter.EventEmitter`
            for emitting recovery events.  May be ``None`` to disable event emission.
        scan_interval: Seconds to sleep between scan cycles.  Defaults to 30.
    """

    def __init__(
        self,
        redis: aioredis.Redis,
        blackboard: BlackboardClient,
        event_emitter: Optional[EventEmitter],
        scan_interval: int = 30,
    ) -> None:
        super().__init__()
        self._redis = redis
        self._blackboard = blackboard
        self._event_emitter = event_emitter
        self._scan_interval = scan_interval
        self._ffmpeg = FFmpegRunner()

    # ------------------------------------------------------------------
    # Main loop
    # ------------------------------------------------------------------

    async def run(self) -> None:
        """Main recovery loop.

        Runs while ``self._running`` is ``True``.  Each cycle:
        1. Calls :meth:`scan_blackboard` to find candidates.
        2. For each candidate: builds classifier input → classifies → executes.
        3. Sleeps ``scan_interval`` seconds before the next cycle.

        Scan errors are caught and logged without crashing the loop.
        """
        logger.info("RecoveryWorker started (scan_interval=%ds)", self._scan_interval)
        while self._running:
            try:
                candidates = await self.scan_blackboard()
                logger.debug("RecoveryWorker scan found %d candidates", len(candidates))

                cycle_counts: dict[str, int] = {
                    "scanned": len(candidates),
                    "skipped": 0,
                    "requeue_same_stage": 0,
                    "rollback_to_stage": 0,
                    "defer": 0,
                    "terminal_failure": 0,
                    "cleanup_stale_queue": 0,
                    "errors": 0,
                }

                for candidate in candidates:
                    try:
                        clf_input = await self._build_classifier_input(candidate)
                        decision = classify(clf_input)
                        self._bump_decision_counter(decision.decision_type, cycle_counts)
                        await self._execute_decision(decision, candidate)
                    except Exception as exc:  # noqa: BLE001
                        cycle_counts["errors"] += 1
                        logger.error(
                            "RecoveryWorker: error processing candidate item_id=%s: %s",
                            candidate.item_id,
                            exc,
                            exc_info=True,
                        )

                cycle_has_activity = (
                    cycle_counts["scanned"] > 0
                    or cycle_counts["errors"] > 0
                )
                log_cycle = logger.info if cycle_has_activity else logger.debug
                log_cycle(
                    "RecoveryWorker cycle: scanned=%d skipped=%d requeue=%d rollback=%d "
                    "defer=%d terminal=%d cleanup=%d errors=%d",
                    cycle_counts["scanned"],
                    cycle_counts["skipped"],
                    cycle_counts["requeue_same_stage"],
                    cycle_counts["rollback_to_stage"],
                    cycle_counts["defer"],
                    cycle_counts["terminal_failure"],
                    cycle_counts["cleanup_stale_queue"],
                    cycle_counts["errors"],
                )
            except Exception as exc:  # noqa: BLE001
                logger.error(
                    "RecoveryWorker: scan cycle error — %s", exc, exc_info=True
                )

            await asyncio.sleep(self._scan_interval)

        logger.info("RecoveryWorker stopped")

    @staticmethod
    def _bump_decision_counter(decision_type: ClassifierDecisionType, counters: dict[str, int]) -> None:
        """Increment the appropriate cycle counter for a classifier decision."""
        if decision_type == ClassifierDecisionType.SKIP:
            counters["skipped"] += 1
        elif decision_type == ClassifierDecisionType.REQUEUE_SAME_STAGE:
            counters["requeue_same_stage"] += 1
        elif decision_type == ClassifierDecisionType.ROLLBACK_TO_STAGE:
            counters["rollback_to_stage"] += 1
        elif decision_type == ClassifierDecisionType.DEFER_WAITING_PREREQUISITE:
            counters["defer"] += 1
        elif decision_type == ClassifierDecisionType.TERMINAL_FAILURE:
            counters["terminal_failure"] += 1
        elif decision_type == ClassifierDecisionType.CLEANUP_STALE_QUEUE_STATE:
            counters["cleanup_stale_queue"] += 1

    # ------------------------------------------------------------------
    # Blackboard scanning
    # ------------------------------------------------------------------

    async def scan_blackboard(self) -> List[RecoveryCandidate]:
        """Scan Redis for items at any ownership scope that may need recovery.

        Uses ``SCAN`` across job, chunk, and segment key patterns. For each
        matching hash, reads the current state and applies inclusion/exclusion
        rules.

        Inclusion rules:
        - ``runtime_state == "failed"`` → always include.
        - ``runtime_state == "processing"`` AND inflight key expired → include.

        Exclusion rules:
        - ``queue_state == "queued"`` → skip (already in a queue).
        - ``runtime_state == "processing"`` AND inflight key valid → skip.

        Returns:
            List of :class:`RecoveryCandidate` objects.
        """
        candidates: List[RecoveryCandidate] = []

        for pattern, stages, matcher in (
            ("job:*", JOB_STAGES, _JOB_KEY_RE),
            ("job:*:chunk:*", CHUNK_STAGES, _CHUNK_KEY_RE),
            ("job:*:chunk:*:segment:*", SEGMENT_STAGES, _SEGMENT_KEY_RE),
            ("job:*:chunk:*:gap:*", SEGMENT_STAGES, _GAP_KEY_RE),
        ):
            cursor = 0
            while True:
                cursor, keys = await self._redis.scan(cursor=cursor, match=pattern, count=100)
                for raw_key in keys:
                    key = raw_key.decode() if isinstance(raw_key, bytes) else raw_key
                    if matcher.match(key) is None:
                        continue
                    try:
                        candidate = await self._build_candidate(key, stages=stages)
                        if candidate is not None:
                            candidates.append(candidate)
                    except Exception as exc:  # noqa: BLE001
                        logger.warning(
                            "scan_blackboard: error reading key %s — %s", key, exc
                        )
                if cursor == 0:
                    break

        deduped: dict[tuple[str, str], RecoveryCandidate] = {}
        for candidate in candidates:
            deduped[(candidate.stage, candidate.item_id)] = candidate
        return self._filter_shadowed_candidates(list(deduped.values()))

    def _filter_shadowed_candidates(
        self,
        candidates: list[RecoveryCandidate],
    ) -> list[RecoveryCandidate]:
        """Drop downstream recovery candidates blocked by an upstream redo.

        A single scan can see both the real upstream artifact break and many
        downstream artifacts derived from it. The upstream stage must repair
        first so recovery does not enqueue contradictory work in one cycle.
        """
        upstream_job_stage: dict[str, int] = {}
        upstream_chunk_stage: dict[tuple[str, int], int] = {}

        for candidate in candidates:
            stage_index = self._stage_index(candidate.stage)
            if stage_index < 0:
                continue
            if candidate.error_code not in {"ArtifactMissing", "ArtifactPresentOnFailed"}:
                continue
            if candidate.chunk_index is None and candidate.segment_index is None:
                if candidate.stage in {"final_concat", "publish"}:
                    continue
                current = upstream_job_stage.get(candidate.job_id)
                if current is None or stage_index < current:
                    upstream_job_stage[candidate.job_id] = stage_index
                continue
            if candidate.chunk_index is not None and candidate.segment_index is None:
                current = upstream_chunk_stage.get((candidate.job_id, candidate.chunk_index))
                if current is None or stage_index < current:
                    upstream_chunk_stage[(candidate.job_id, candidate.chunk_index)] = stage_index

        filtered: list[RecoveryCandidate] = []
        for candidate in candidates:
            stage_index = self._stage_index(candidate.stage)
            job_blocker = upstream_job_stage.get(candidate.job_id)
            if (
                job_blocker is not None
                and stage_index > job_blocker
                and not (
                    candidate.chunk_index is None
                    and candidate.segment_index is None
                    and stage_index == job_blocker
                )
            ):
                logger.debug(
                    "scan_blackboard: suppressing downstream candidate item=%s stage=%s "
                    "because job has upstream artifact recovery at %s",
                    candidate.item_id,
                    candidate.stage,
                    PIPELINE_STAGES[job_blocker],
                )
                continue

            if candidate.chunk_index is not None and candidate.segment_index is not None:
                chunk_blocker = upstream_chunk_stage.get((candidate.job_id, candidate.chunk_index))
                if chunk_blocker is not None and stage_index > chunk_blocker:
                    logger.debug(
                        "scan_blackboard: suppressing downstream segment candidate item=%s stage=%s "
                        "because chunk has upstream artifact recovery at %s",
                        candidate.item_id,
                        candidate.stage,
                        PIPELINE_STAGES[chunk_blocker],
                    )
                    continue
            filtered.append(candidate)
        return filtered

    @staticmethod
    def _stage_index(stage: str) -> int:
        try:
            return PIPELINE_STAGES.index(stage)
        except ValueError:
            return -1

    async def _job_is_terminal(self, job_id: str) -> bool:
        fields = await self._blackboard.get_job_fields(job_id)
        raw_status = fields.get("status")
        if raw_status is None or raw_status == "":
            return False
        try:
            status = JobStatus(raw_status)
        except ValueError:
            # Corrupt status (e.g. a StageState value like "done" leaked into
            # the job status field). get_job_status would return None, leaving
            # the job permanently non-terminal and feeding an infinite publish
            # requeue loop. Heal the status to its correct terminal value and
            # report terminal so the scan stops resurrecting the job.
            healed = await self._blackboard.heal_corrupt_job_status(job_id, fields)
            return healed in TERMINAL_JOB_STATUSES
        return status in TERMINAL_JOB_STATUSES

    def _missing_segment_stage(self, fields: dict[str, str]) -> str:
        if fields.get("tts_state") == StageState.DONE.value:
            return ""
        if not (fields.get("translated") or fields.get("text") or "").strip():
            return "translate"
        return ""

    def _missing_chunk_stage(self, fields: dict[str, str]) -> str:
        if fields.get("stt_state") in {StageState.DONE.value, StageState.RUNNING.value}:
            return ""
        audio_path = fields.get("audio_segment_path") or fields.get("audio_path")
        if not audio_path or Path(audio_path).exists():
            return ""
        return "audio_chunk"

    def _first_existing_path(self, fields: dict[str, str], names: tuple[str, ...]) -> str:
        for name in names:
            path = fields.get(name)
            if path and Path(path).exists():
                return path
        return ""

    def _first_declared_path(self, fields: dict[str, str], names: tuple[str, ...]) -> str:
        for name in names:
            path = fields.get(name)
            if path:
                return path
        return ""

    async def _has_video_artifact(self, path: str) -> bool:
        ffmpeg = getattr(self, "_ffmpeg", None) or FFmpegRunner()
        return await ffmpeg.has_video_stream(path)

    async def _has_audio_artifact(self, path: str) -> bool:
        ffmpeg = getattr(self, "_ffmpeg", None) or FFmpegRunner()
        return await ffmpeg.has_audio_stream(path)

    async def _done_missing_artifact_stage(
        self,
        fields: dict[str, str],
        *,
        is_job: bool,
        is_chunk: bool,
        is_segment: bool,
    ) -> tuple[str, str]:
        if is_job:
            if fields.get("final_concat_state") == StageState.DONE.value:
                final_path = fields.get("final_video_path", "")
                if not final_path or not Path(final_path).exists():
                    return "final_concat", f"final_concat_state=done but final_video_path missing: {final_path}"
                if not await self._has_video_artifact(final_path):
                    return "final_concat", f"final_concat_state=done but final_video_path has no video stream: {final_path}"
            if fields.get("download_state") == StageState.DONE.value:
                source_path = self._first_existing_path(fields, ("video_path", "vocals_path"))
                if not source_path:
                    declared = self._first_declared_path(fields, ("video_path", "vocals_path"))
                    return "download", f"download_state=done but source artifact missing: {declared}"
                if fields.get("video_path") and Path(fields["video_path"]).exists():
                    if not await self._has_video_artifact(fields["video_path"]):
                        return "download", f"download_state=done but video_path has no video stream: {fields['video_path']}"

        if is_chunk:
            if fields.get("overlay_chunk_state") == StageState.DONE.value:
                overlay_path = fields.get("overlay_chunk_path", "")
                if not overlay_path or not Path(overlay_path).exists():
                    return "overlay_chunk", f"overlay_chunk_state=done but overlay_chunk_path missing: {overlay_path}"
                if not await self._has_video_artifact(overlay_path):
                    return "overlay_chunk", f"overlay_chunk_state=done but overlay_chunk_path has no video stream: {overlay_path}"
            if fields.get("stt_state") == StageState.DONE.value and not (fields.get("segments") or "").strip():
                return "stt", "stt_state=done but segments are missing"

        if is_segment:
            if fields.get("tts_state") == StageState.DONE.value:
                audio_path = fields.get("audio_path", "")
                if not audio_path or not Path(audio_path).exists():
                    return "tts", f"tts_state=done but audio_path missing: {audio_path}"
                if not await self._has_audio_artifact(audio_path):
                    return "tts", f"tts_state=done but audio_path has no audio stream: {audio_path}"


        return "", ""

    def _failed_with_existing_artifact_stage(
        self,
        fields: dict[str, str],
        *,
        is_job: bool,
        is_segment: bool,
    ) -> tuple[str, str]:
        if is_job:
            if fields.get("final_concat_state") == StageState.FAILED.value and self._first_existing_path(fields, ("final_video_path",)):
                return "final_concat", "final_concat_state=failed but final_video_path exists — redoing final_concat for worker verification"
            if fields.get("download_state") == StageState.FAILED.value and (
                self._first_existing_path(fields, ("video_path", "vocals_path"))
            ):
                return "download", "download_state=failed but source artifact exists — redoing download for worker verification"

        if is_segment:
            if fields.get("tts_state") == StageState.FAILED.value and self._first_existing_path(fields, ("audio_path",)):
                return "tts", "tts_state=failed but audio_path exists — redoing tts for worker verification"


        return "", ""

    def _queue_gap_cooldown_active(self, fields: dict[str, str]) -> bool:
        try:
            recovered_at = float(fields.get("queue_gap_recovered_at", "0") or 0)
        except ValueError:
            return False
        return time.time() - recovered_at < _QUEUE_GAP_RECOVERY_COOLDOWN_SECONDS

    async def _queue_gap_stage(
        self,
        job_id: str,
        fields: dict[str, str],
        stages: tuple[str, ...],
        *,
        chunk_index: int | None,
        segment_index: int | None,
    ) -> str:
        if self._queue_gap_cooldown_active(fields):
            return ""
        for candidate_stage in reversed(stages):
            if fields.get(f"{candidate_stage}_state") != StageState.PENDING.value:
                continue
            item_id = self._target_item_id(
                RecoveryCandidate(
                    job_id=job_id,
                    item_id=job_id,
                    stage=candidate_stage,
                    queue_state=QueueState.NONE,
                    runtime_state=RuntimeState.FAILED,
                    retry_count=0,
                    recovery_level=0,
                    last_success_stage=None,
                    chunk_index=chunk_index,
                    segment_index=segment_index,
                ),
                candidate_stage,
            )
            if await self._blackboard.is_inflight_valid(candidate_stage, item_id):
                continue
            readiness = await check_stage_readiness(
                self._blackboard,
                job_id,
                candidate_stage,
                chunk_index=chunk_index,
                segment_index=segment_index,
            )
            if readiness.ready:
                return candidate_stage
        return ""

    async def _queue_contains_item(self, stage: str, item_id: str) -> bool:
        queue_name = queue_key(stage)
        raw_items = await self._redis.lrange(queue_name, 0, -1)
        for raw_item in raw_items:
            item = raw_item.decode() if isinstance(raw_item, bytes) else raw_item
            try:
                payload = json.loads(item)
            except json.JSONDecodeError:
                if item == item_id:
                    return True
                continue
            if payload.get("item_id") == item_id:
                return True
        return False

    async def _remove_queue_item(self, stage: str, item_id: str) -> int:
        queue_name = queue_key(stage)
        item_ids = {item_id}
        if item_id.startswith("job:"):
            item_ids.add(item_id.removeprefix("job:"))
        removed = 0
        raw_items = await self._redis.lrange(queue_name, 0, -1)
        for raw_item in raw_items:
            item = raw_item.decode() if isinstance(raw_item, bytes) else raw_item
            try:
                payload = json.loads(item)
            except json.JSONDecodeError:
                if item not in item_ids:
                    continue
            else:
                if payload.get("item_id") not in item_ids:
                    continue
            removed += await self._redis.lrem(queue_name, 0, item)
        return removed

    async def _clear_queued_state_for_key(
        self,
        job_id: str,
        chunk_index: int | None,
        segment_index: int | None,
    ) -> None:
        fields = {"queue_state": QueueState.NONE.value}
        if segment_index is not None and chunk_index is not None:
            await self._blackboard.set_segment_fields(job_id, chunk_index, segment_index, fields)
            return
        if chunk_index is not None:
            await self._blackboard.set_chunk_fields(job_id, chunk_index, fields)
            return
        await self._blackboard.set_job_fields(job_id, fields)

    async def _build_candidate(
        self,
        key: str,
        *,
        stages: tuple[str, ...],
    ) -> Optional[RecoveryCandidate]:
        """Parse a scoped key and its Redis hash into a RecoveryCandidate.

        Returns ``None`` when the item should be skipped.
        """
        job_id: Optional[str] = None
        chunk_index: Optional[int] = None
        segment_index: Optional[int] = None

        if match := _SEGMENT_KEY_RE.match(key):
            job_id = match.group("job_id")
            chunk_index = int(match.group("chunk_index"))
            segment_index = int(match.group("segment_index"))
        elif match := _CHUNK_KEY_RE.match(key):
            job_id = match.group("job_id")
            chunk_index = int(match.group("chunk_index"))
        elif match := _JOB_KEY_RE.match(key):
            job_id = match.group("job_id")
        else:
            return None

        if not await self._blackboard.job_is_active(job_id):
            if not await self._blackboard.job_is_authoritative(job_id):
                logger.debug("scan_blackboard: skipping orphan job key=%s job_id=%s", key, job_id)
                return None
            if await self._job_is_terminal(job_id):
                return None
            logger.debug(
                "scan_blackboard: including non-terminal job missing from jobs:active key=%s job_id=%s",
                key,
                job_id,
            )

        raw: dict = await self._redis.hgetall(key)
        if not raw:
            return None

        if await self._job_is_terminal(job_id):
            return None

        fields: dict[str, str] = {
            (k.decode() if isinstance(k, bytes) else k): (
                v.decode() if isinstance(v, bytes) else v
            )
            for k, v in raw.items()
        }

        stage = fields.get("current_stage", fields.get("stage", ""))
        if not stage:
            stage = next(
                (
                    candidate_stage
                    for candidate_stage in stages
                    if fields.get(f"{candidate_stage}_state") in {StageState.FAILED.value, StageState.RETRY_SCHEDULED.value}
                ),
                "",
            )
        if not stage:
            stage = next(
                (
                    candidate_stage
                    for candidate_stage in stages
                    if fields.get(f"{candidate_stage}_state") == StageState.RUNNING.value
                ),
                "",
            )
        is_job = chunk_index is None and segment_index is None
        is_chunk = chunk_index is not None and segment_index is None
        is_segment = chunk_index is not None and segment_index is not None
        artifact_stage = ""
        artifact_error_code = ""
        artifact_error_message = ""
        failed_artifact_stage, failed_artifact_message = self._failed_with_existing_artifact_stage(
            fields,
            is_job=is_job,
            is_segment=is_segment,
        )
        if failed_artifact_stage:
            artifact_stage = failed_artifact_stage
            artifact_error_code = "ArtifactPresentOnFailed"
            artifact_error_message = failed_artifact_message
            stage = artifact_stage
        else:
            done_missing_stage, done_missing_message = await self._done_missing_artifact_stage(
                fields,
                is_job=is_job,
                is_chunk=is_chunk,
                is_segment=is_segment,
            )
            if done_missing_stage:
                artifact_stage = done_missing_stage
                artifact_error_code = "ArtifactMissing"
                artifact_error_message = done_missing_message
                stage = artifact_stage
        terminal_stage = fields.get("recovery_terminal_stage")
        if fields.get("recovery_terminal") == "true" and terminal_stage:
            await self._remove_queue_item(terminal_stage, key)
            await self._clear_queued_state_for_key(job_id, chunk_index, segment_index)
            return None
        missing_artifact_stage = ""
        if chunk_index is not None and segment_index is None:
            missing_artifact_stage = self._missing_chunk_stage(fields)
            if missing_artifact_stage == "audio_chunk" and stage in {"", "stt"}:
                await self._remove_queue_item("stt", key)
                await self._clear_queued_state_for_key(job_id, chunk_index, None)
                stage = missing_artifact_stage
                chunk_index = None
                key = f"job:{job_id}"
                fields = await self._blackboard.get_job_fields(job_id)
            elif not stage:
                stage = missing_artifact_stage
        if not stage and segment_index is not None:
            missing_artifact_stage = self._missing_segment_stage(fields)
            stage = missing_artifact_stage
            if stage in CHUNK_STAGES:
                chunk_fields = await self._blackboard.get_chunk_fields(job_id, chunk_index)
                if chunk_fields.get(f"{stage}_state") != StageState.FAILED.value:
                    return None
                segment_index = None
                key = f"job:{job_id}:chunk:{chunk_index}"
                fields = chunk_fields
        queue_gap_stage = ""
        had_stale_queued_state = False
        queue_state_raw = fields.get("queue_state", QueueState.NONE.value)
        if queue_state_raw == QueueState.QUEUED.value:
            stale_item_id = fields.get("item_id", job_id) if chunk_index is None and segment_index is None else key
            if not await self._queue_contains_item(stage or stages[-1], stale_item_id):
                await self._clear_queued_state_for_key(job_id, chunk_index, segment_index)
                fields["queue_state"] = QueueState.NONE.value
                had_stale_queued_state = True

        if not stage:
            if had_stale_queued_state:
                return None
            queue_gap_stage = await self._queue_gap_stage(
                job_id,
                fields,
                stages,
                chunk_index=chunk_index,
                segment_index=segment_index,
            )
            stage = queue_gap_stage
        if not stage:
            return None
        inferred_runtime_state = RuntimeState.IDLE.value
        stage_state = fields.get(f"{stage}_state")
        if stage_state == StageState.RUNNING.value:
            inferred_runtime_state = RuntimeState.PROCESSING.value
        elif stage_state in {StageState.FAILED.value, StageState.RETRY_SCHEDULED.value}:
            inferred_runtime_state = RuntimeState.FAILED.value
        elif stage == missing_artifact_stage or stage == queue_gap_stage:
            inferred_runtime_state = RuntimeState.FAILED.value
        elif stage == artifact_stage:
            inferred_runtime_state = RuntimeState.FAILED.value

        queue_state_raw = fields.get("queue_state", QueueState.NONE.value)
        runtime_state_raw = fields.get("runtime_state", inferred_runtime_state)
        try:
            queue_state = QueueState(queue_state_raw)
            runtime_state = RuntimeState(runtime_state_raw)
        except ValueError:
            logger.error(
                "scan_blackboard: invalid recovery state key=%s queue_state=%r runtime_state=%r",
                key,
                queue_state_raw,
                runtime_state_raw,
            )
            return None

        retry_count = int(fields.get("retry_count", fields.get("retry_count_current_stage", "0")))
        recovery_level = int(fields.get("recovery_level", "0"))
        last_success_stage = fields.get("last_success_stage") or None
        error_message = fields.get("error_message")
        if stage == "stt" and stage == missing_artifact_stage:
            audio_path = fields.get("audio_segment_path") or fields.get("audio_path") or ""
            error_message = f"Audio file not found: {audio_path}"

        if fields.get("recovery_terminal") == "true" and fields.get("recovery_terminal_stage") == stage:
            await self._remove_queue_item(stage, key)
            await self._clear_queued_state_for_key(job_id, chunk_index, segment_index)
            return None

        item_id = fields.get("item_id", job_id) if chunk_index is None and segment_index is None else key

        if queue_state == QueueState.QUEUED:
            if await self._queue_contains_item(stage, item_id):
                await self._mark_interrupted_job_running(job_id)
                return None
            queue_state = QueueState.NONE

        # Skip items actively being processed with a valid inflight key.
        if runtime_state == RuntimeState.PROCESSING:
            inflight_valid = await self._blackboard.is_inflight_valid(stage, item_id)
            if inflight_valid:
                return None

        # Include failed items and stale processing items (inflight expired).
        if runtime_state not in (RuntimeState.FAILED, RuntimeState.PROCESSING):
            return None

        return RecoveryCandidate(
            job_id=job_id,
            item_id=item_id,
            stage=stage,
            queue_state=queue_state,
            runtime_state=runtime_state,
            retry_count=retry_count,
            recovery_level=recovery_level,
            last_success_stage=last_success_stage,
            chunk_index=chunk_index,
            segment_index=segment_index,
            error_code=artifact_error_code or ("QueueGap" if stage == queue_gap_stage else fields.get("error_code")),
            error_message=artifact_error_message or ("pending ready item missing from queue" if stage == queue_gap_stage else error_message),
        )

    # ------------------------------------------------------------------
    # Eligibility check
    # ------------------------------------------------------------------

    async def _build_classifier_input(self, candidate: RecoveryCandidate) -> ClassifierInput:
        """Assemble a :class:`ClassifierInput` from a :class:`RecoveryCandidate`.

        Enriches the candidate through a unified read-only recovery snapshot.
        """
        snapshot = await RecoverySnapshotBuilder(self._redis, self._blackboard).build_for_candidate(candidate)

        logger.debug(
            "classifier snapshot: item=%s stage=%s scope=%s status=%s active=%s state=%s "
            "queue=%s/%s inflight=%s retry=%d ready=%s missing=%s warnings=%s",
            snapshot.item_id,
            snapshot.stage,
            snapshot.scope,
            snapshot.job_status,
            snapshot.job_is_active,
            snapshot.stage_state,
            snapshot.queue_state,
            snapshot.queue_contains_item,
            snapshot.inflight_valid,
            snapshot.retry_count,
            snapshot.readiness.ready,
            snapshot.readiness.missing,
            snapshot.warnings,
        )

        return snapshot.to_classifier_input()

    async def _execute_decision(
        self,
        decision: ClassifierDecision,
        candidate: RecoveryCandidate,
    ) -> None:
        """Dispatch a :class:`ClassifierDecision` to the appropriate execution path.

        Recovery may requeue, rollback, defer, or terminal-fail work.
        It MUST NOT mark business stages as ``done`` — that is owned by workers.
        """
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
            return

        if decision.decision_type == ClassifierDecisionType.CLEANUP_STALE_QUEUE_STATE:
            logger.info(
                "classifier cleanup_stale_queue_state item_id=%s stage=%s reason=%s",
                candidate.item_id,
                candidate.stage,
                decision.reason,
            )
            await self._remove_queue_item(candidate.stage, candidate.item_id)
            await self._clear_candidate_fields(
                self._target_candidate(candidate, candidate.stage),
                ("queue_state",),
            )
            await self._set_candidate_fields(
                self._target_candidate(candidate, candidate.stage),
                {"queue_state": QueueState.NONE.value},
            )
            return

        if decision.decision_type == ClassifierDecisionType.DEFER_WAITING_PREREQUISITE:
            logger.info(
                "classifier defer item_id=%s stage=%s reason=%s",
                candidate.item_id,
                candidate.stage,
                decision.reason,
            )
            target_candidate = self._target_candidate(candidate, candidate.stage)
            # Remove stale queue item so worker won't pick it up while deferred.
            await self._remove_queue_item(candidate.stage, candidate.item_id)
            await self._mark_candidate_deferred(
                target_candidate,
                candidate.stage,
                decision.reason,
            )
            audit_action = RecoveryAction(
                candidate=candidate,
                action_type="defer",
                target_stage=candidate.stage,
                reason=decision.reason,
            )
            await write_audit_trail(self._redis, audit_action)
            return

        if decision.decision_type == ClassifierDecisionType.TERMINAL_FAILURE:
            logger.warning(
                "classifier terminal_failure item_id=%s stage=%s reason=%s",
                candidate.item_id,
                candidate.stage,
                decision.reason,
            )
            await self._mark_candidate_terminal_failure(candidate, decision.reason)
            # When escalation count exceeds max, mark the whole job as FAILED.
            # The source video may be corrupted and requires re-download.
            if (
                "escalation" in decision.reason
                or "job_retry_count" in decision.reason
                or "terminal dependency" in decision.reason
            ):
                job_status = await self._blackboard.get_job_status(candidate.job_id)
                if job_status is not None and job_status not in TERMINAL_JOB_STATUSES:
                    await self._blackboard.set_job_status(
                        candidate.job_id, job_status, JobStatus.FAILED
                    )
                    logger.warning(
                        "terminal escalation: marked job %s as FAILED",
                        candidate.job_id,
                    )
            audit_action = RecoveryAction(
                candidate=candidate,
                action_type="terminal_failure",
                target_stage=candidate.stage,
                reason=decision.reason,
            )
            await write_audit_trail(self._redis, audit_action)
            return

        if decision.decision_type == ClassifierDecisionType.REQUEUE_SAME_STAGE:
            action = RecoveryAction(
                candidate=candidate,
                action_type="retry_same_stage",
                target_stage=decision.stage,
                reason=decision.reason,
            )
            action = await self.refine_action_with_artifacts(action)
            await self.execute_recovery(action)
            return

        if decision.decision_type == ClassifierDecisionType.ROLLBACK_TO_STAGE:
            rollback_stage = decision.rollback_target or decision.stage
            action = RecoveryAction(
                candidate=candidate,
                action_type="rollback",
                target_stage=rollback_stage,
                reason=decision.reason,
            )
            action = await self.refine_action_with_artifacts(action)
            await self.execute_recovery(action)
            return

        if decision.decision_type == ClassifierDecisionType.PROMOTE_FROM_DEPENDENCY:
            await self._promote_from_dependency(candidate, decision)
            return

        logger.warning(
            "classifier unknown decision type %s for item_id=%s",
            decision.decision_type,
            candidate.item_id,
        )

    async def _promote_from_dependency(
        self,
        candidate: RecoveryCandidate,
        decision: ClassifierDecision,
    ) -> None:
        """Re-enqueue a publish candidate whose dependency just resolved.

        Steps:
            1. Clear ``waiting_for_*`` fields on the job hash.
            2. Verify ``publish_state`` is still ``retry_scheduled``; if not,
               skip silently (recovery never crowbars an inconsistent state).
            3. Push a fresh queue payload to ``queue:publish``. The worker
               performs the only valid CAS out of ``retry_scheduled``
               (``retry_scheduled → running``) on dequeue.
            4. Audit the action.
        """
        await self._blackboard.clear_job_fields(
            candidate.job_id,
            (
                "waiting_for_dependency",
                "waiting_for_reason",
                "waiting_for_job_id",
                "waiting_for_episode",
                "waiting_since",
            ),
        )
        # Verify the stage is still in retry_scheduled (the state the publish
        # worker left it in when it deferred). If something else moved the
        # state, skip silently — recovery never crowbars an inconsistent state.
        current_state = await self._blackboard.get_stage_state(
            candidate.job_id, candidate.stage,
        )
        if current_state != StageState.RETRY_SCHEDULED:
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
            await write_audit_trail(self._redis, audit_action)
            return
        # Leave publish_state at retry_scheduled. The worker will CAS
        # retry_scheduled → running on dequeue, which is the only valid
        # transition out of retry_scheduled per the stage matrix.
        payload = self._build_queue_payload(candidate, candidate.stage)
        await self._blackboard.enqueue_stage_item(candidate.stage, payload)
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
        await write_audit_trail(self._redis, audit_action)

    # ------------------------------------------------------------------
    # Recovery decision (retry matrix)
    # ------------------------------------------------------------------

    def decide_recovery_action(self, candidate: RecoveryCandidate) -> RecoveryAction:
        """Apply the retry matrix to produce a :class:`RecoveryAction`.

        Retry matrix rules:
        - ``retry_count == 0`` → retry same stage (first attempt).
        - ``retry_count > 0`` → rollback to previous stage (with floor enforcement).
        - Special: ``tts`` with ``retry_count > 1`` → rollback to ``translate``.
        - Rollback past floor → terminal failure.

        Args:
            candidate: The :class:`RecoveryCandidate` to decide for.

        Returns:
            A :class:`RecoveryAction` with the chosen ``action_type`` and ``target_stage``.
        """
        stage = candidate.stage
        retry_count = candidate.retry_count

        # --- Bilibili Profile Expired / Blocked ---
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

        # --- Special case: tts — retry same stage on first failure (retry_count <= 1),
        #     rollback to translate on subsequent failures (retry_count > 1).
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
            rollback_target = self._rollback_target(stage)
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
            rollback_target = self._rollback_target(stage)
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

        # --- First attempt: retry same stage ---
        if retry_count == 0:
            return RecoveryAction(
                candidate=candidate,
                action_type="retry_same_stage",
                target_stage=stage,
                reason=f"first recovery attempt at stage {stage} — retrying same stage",
            )

        # --- Stages at or below the rollback floor always retry same stage ---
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

        # --- Subsequent attempts: rollback to previous stage ---
        rollback_target = self._rollback_target(stage)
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

    async def refine_action_with_artifacts(self, action: RecoveryAction) -> RecoveryAction:
        if action.action_type == "terminal_failure":
            return action
        if action.action_type == "retry_same_stage" and action.target_stage not in {"download", "audio_chunk"}:
            return action
        if action.action_type == "rollback" and action.target_stage not in {"download", "audio_chunk"}:
            return action

        candidate = action.candidate
        target = await choose_artifact_resume_target(
            self._redis,
            job_id=candidate.job_id,
            current_stage=candidate.stage,
            chunk_index=candidate.chunk_index,
            segment_index=candidate.segment_index,
            requested_stage=action.target_stage,
            enforce_missing_artifacts=action.action_type == "rollback",
        )
        if target.stage == action.target_stage:
            return action
        return RecoveryAction(
            candidate=candidate,
            action_type="retry_same_stage",
            target_stage=target.stage,
            reason=f"{action.reason}; artifact-aware target {target.stage}: {target.reason}",
        )

    def _rollback_target(self, stage: str) -> Optional[str]:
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

    # ------------------------------------------------------------------
    # Recovery execution
    # ------------------------------------------------------------------

    async def execute_recovery(self, action: RecoveryAction) -> None:
        """Execute a recovery action: acquire dedup lock, requeue, update state, audit.

        Uses Redis ``SET NX`` to acquire a per-item recovery lock (TTL 30s) so
        that concurrent RecoveryWorker instances cannot double-recover the same item.

        Steps:
        1. Acquire ``recovery_lock:{item_id}`` via SET NX.
        2. If lock not acquired → skip (already being recovered).
        3. Push a queue-contract payload to ``queue:{target_stage}`` via RPUSH.
        4. Set the item's `queue_state=queued`.
        5. Write audit trail.

        Args:
            action: The :class:`RecoveryAction` to execute.
        """
        candidate = action.candidate

        # Acquire dedup lock.
        lock_key = recovery_lock_key(candidate.item_id)
        acquired = await self._redis.set(lock_key, "1", nx=True, ex=_RECOVERY_LOCK_TTL)
        if not acquired:
            logger.debug(
                "execute_recovery: lock not acquired for item_id=%s — skipping",
                candidate.item_id,
            )
            return

        try:
            try:
                if action.action_type == "terminal_failure":
                    logger.warning(
                        "execute_recovery: terminal_failure item_id=%s stage=%s reason=%s",
                        candidate.item_id,
                        candidate.stage,
                        action.reason,
                    )
                    await self._mark_candidate_terminal_failure(candidate, action.reason)
                    await write_audit_trail(self._redis, action)
                    return

                if candidate.error_code == "BilibiliProfileExpiredError":
                    await self._handle_profile_swap(candidate)

                target_stage = self._compatible_target_stage(candidate, action.target_stage)
                target_candidate = self._target_candidate(candidate, target_stage)
                if action.action_type == "rollback":
                    await self._cleanup_after_rollback(target_candidate, target_stage)
                await self._clear_candidate_error_fields(target_candidate)

                readiness = await check_stage_readiness(
                    self._blackboard,
                    target_candidate.job_id,
                    target_stage,
                    chunk_index=target_candidate.chunk_index,
                    segment_index=target_candidate.segment_index,
                )
                if not readiness.ready:
                    logger.info(
                        "execute_recovery: target stage not ready item_id=%s target_stage=%s reason=%s",
                        target_candidate.item_id,
                        target_stage,
                        readiness.reason,
                    )
                    await self._mark_candidate_deferred(target_candidate, target_stage, readiness.reason)
                    await write_audit_trail(self._redis, action)
                    return

                await self._clear_candidate_deferred_fields(target_candidate)
                if (
                    action.action_type != "rollback"
                    and candidate.stage == target_stage
                    and candidate.chunk_index == target_candidate.chunk_index
                    and candidate.segment_index == target_candidate.segment_index
                    and await self._skip_stale_done_candidate(target_candidate, target_stage)
                ):
                    await write_audit_trail(self._redis, action)
                    return
                if action.action_type == "rollback":
                    await self._reset_target_stage_for_requeue(target_candidate, target_stage)
                elif target_candidate.chunk_index is None and target_stage in {"download", "audio_chunk"}:
                    await self._reset_job_resume_target_for_requeue(target_candidate, target_stage)
                await self._mark_candidate_retry_scheduled(target_candidate)
                payload = self._build_queue_payload(target_candidate, target_stage)
                await self._blackboard.enqueue_stage_item(target_stage, payload)
                logger.info(
                    "execute_recovery: requeued item_id=%s to stage=%s action=%s",
                    candidate.item_id,
                    target_stage,
                    action.action_type,
                )

                await self._mark_interrupted_job_running(target_candidate.job_id)
                await self._increment_candidate_retry_count(target_candidate)
                await self._mark_candidate_queued(target_candidate)

                # Write audit trail.
                await write_audit_trail(self._redis, action)

            except Exception as exc:
                logger.error(
                    "execute_recovery: failed for item_id=%s — %s",
                    candidate.item_id,
                    exc,
                    exc_info=True,
                )
                raise
        finally:
            # Release the dedup lock so the next cycle can re-evaluate the
            # item if needed. The TTL kept it from leaking forever, but
            # explicit release shortens the window where a transient
            # follow-up failure would be silently skipped for up to 30s.
            try:
                await self._redis.delete(lock_key)
            except Exception:
                logger.debug(
                    "execute_recovery: failed to release lock for item_id=%s",
                    candidate.item_id,
                    exc_info=True,
                )

    def _compatible_target_stage(self, candidate: RecoveryCandidate, stage: str) -> str:
        schema = QUEUE_ITEM_SCHEMAS.get(stage)
        if schema is None or schema.scope != QueueItemScope.SEGMENT:
            return stage
        if candidate.chunk_index is not None and candidate.segment_index is not None:
            return stage
        if candidate.chunk_index is not None:
            logger.warning(
                "execute_recovery: downgrading segment target %s to translate for chunk-scoped item_id=%s",
                stage,
                candidate.item_id,
            )
            return "translate"
        logger.warning(
            "execute_recovery: downgrading segment target %s to audio_chunk for job-scoped item_id=%s",
            stage,
            candidate.item_id,
        )
        return "audio_chunk"

    def _target_candidate(self, candidate: RecoveryCandidate, stage: str) -> RecoveryCandidate:
        schema = QUEUE_ITEM_SCHEMAS.get(stage)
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
        )

    def _build_queue_payload(self, candidate: RecoveryCandidate, stage: str) -> dict[str, object]:
        payload: dict[str, object] = {
            "job_id": candidate.job_id,
            "item_id": self._target_item_id(candidate, stage),
        }

        schema = QUEUE_ITEM_SCHEMAS.get(stage)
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
            validate_queue_item(stage, payload)

        return payload

    def _target_item_id(self, candidate: RecoveryCandidate, stage: str) -> str:
        schema = QUEUE_ITEM_SCHEMAS.get(stage)
        if schema is None:
            return candidate.item_id
        if schema.scope.value == "job":
            return candidate.job_id
        if schema.scope.value == "chunk":
            if candidate.chunk_index is None:
                raise ValueError(
                    f"chunk_index is required to build chunk item_id for stage {stage}"
                )
            return f"job:{candidate.job_id}:chunk:{candidate.chunk_index}"
        if schema.scope.value == "segment":
            if candidate.chunk_index is None or candidate.segment_index is None:
                raise ValueError(
                    f"chunk_index and segment_index are required to build segment item_id for stage {stage}"
                )
            return (
                f"job:{candidate.job_id}:chunk:{candidate.chunk_index}:segment:{candidate.segment_index}"
            )
        return candidate.item_id

    async def _skip_stale_done_candidate(self, candidate: RecoveryCandidate, stage: str) -> bool:
        current = await self._blackboard.get_stage_state(
            candidate.job_id,
            stage,
            chunk_index=candidate.chunk_index,
            segment_index=candidate.segment_index,
        )
        if current is not StageState.DONE:
            return False
        await self._remove_queue_item(stage, candidate.item_id)
        await self._set_candidate_fields(candidate, {"queue_state": QueueState.NONE.value})
        await self._clear_candidate_fields(
            candidate,
            (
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
            "execute_recovery: skipped stale done candidate item_id=%s target_stage=%s",
            candidate.item_id,
            stage,
        )
        return True

    async def _mark_candidate_retry_scheduled(self, candidate: RecoveryCandidate) -> None:
        """Atomically set stage to RETRY_SCHEDULED using CAS.

        Uses compare-and-swap to prevent TOCTOU race conditions where a
        worker could set DONE between our read and write, causing us to
        revert a completed stage back to RETRY_SCHEDULED.
        """
        current = await self._blackboard.get_stage_state(
            candidate.job_id,
            candidate.stage,
            chunk_index=candidate.chunk_index,
            segment_index=candidate.segment_index,
        )
        if current == StageState.DONE:
            # Race condition: item finished while we were processing recovery.
            # This is fine, nothing more to do.
            return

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
        if current in {StageState.PENDING, StageState.RETRY_SCHEDULED}:
            return
        # Atomic CAS: only transition if state still matches our read.
        # If a worker set DONE between our read and this write, CAS returns
        # False and we skip — preventing revert of a completed stage.
        applied = await self._blackboard.set_job_stage_state_cas(
            candidate.job_id,
            candidate.stage,
            current,
            StageState.RETRY_SCHEDULED,
            chunk_index=candidate.chunk_index,
            segment_index=candidate.segment_index,
        )
        if not applied:
            logger.info(
                "_mark_candidate_retry_scheduled: CAS failed for item_id=%s stage=%s "
                "— state diverged (likely DONE), skipping",
                candidate.item_id,
                candidate.stage,
            )

    async def _reset_target_stage_for_requeue(self, candidate: RecoveryCandidate, stage: str) -> None:
        updates = {f"{stage}_state": StageState.PENDING.value}
        schema = QUEUE_ITEM_SCHEMAS.get(stage)
        scope = schema.scope if schema else None
        if scope == QueueItemScope.SEGMENT:
            if candidate.chunk_index is None or candidate.segment_index is None:
                raise ValueError(f"segment rollback target {stage} requires segment identity")
            await self._blackboard.set_segment_fields(
                candidate.job_id,
                candidate.chunk_index,
                candidate.segment_index,
                updates,
            )
            return
        if scope == QueueItemScope.CHUNK:
            if candidate.chunk_index is None:
                raise ValueError(f"chunk rollback target {stage} requires chunk identity")
            await self._blackboard.set_chunk_fields(candidate.job_id, candidate.chunk_index, updates)
            return
        await self._blackboard.set_job_fields(candidate.job_id, updates)

    async def _mark_interrupted_job_running(self, job_id: str) -> None:
        current_status = await self._blackboard.get_job_status(job_id)
        if current_status is JobStatus.INTERRUPTED:
            await self._blackboard.set_job_status(job_id, current_status, JobStatus.RUNNING)

    async def _reset_job_resume_target_for_requeue(self, candidate: RecoveryCandidate, stage: str) -> None:
        updates = {f"{stage}_state": StageState.PENDING.value}
        if stage == "download":
            updates.update(
                {
                    "watermark_state": StageState.PENDING.value,
                    "audio_chunk_state": StageState.PENDING.value,
                    "final_concat_state": StageState.PENDING.value,
                    "publish_state": StageState.PENDING.value,
                }
            )
        elif stage == "watermark":
            updates.update(
                {
                    "audio_chunk_state": StageState.PENDING.value,
                    "final_concat_state": StageState.PENDING.value,
                    "publish_state": StageState.PENDING.value,
                }
            )
        elif stage == "audio_chunk":
            updates.update(
                {
                    "final_concat_state": StageState.PENDING.value,
                    "publish_state": StageState.PENDING.value,
                }
            )
        await self._blackboard.set_job_fields(candidate.job_id, updates)

    async def _increment_candidate_retry_count(self, candidate: RecoveryCandidate) -> None:
        updates = {
            "retry_count": str(candidate.retry_count + 1),
            "retry_count_current_stage": str(candidate.retry_count + 1),
        }
        if candidate.segment_index is not None and candidate.chunk_index is not None:
            await self._blackboard.set_segment_fields(
                candidate.job_id,
                candidate.chunk_index,
                candidate.segment_index,
                updates,
            )
            # Also increment job-level retry_count for global escalation tracking.
            # This counter never resets on rollback and detects permanent failures.
            job_fields = await self._blackboard.get_job_fields(candidate.job_id)
            old_job_retry = int(job_fields.get("retry_count", "0"))
            await self._blackboard.set_job_fields(
                candidate.job_id,
                {"retry_count": str(old_job_retry + 1)},
            )
            return
        if candidate.chunk_index is not None:
            await self._blackboard.set_chunk_fields(
                candidate.job_id,
                candidate.chunk_index,
                updates,
            )
            return
        await self._blackboard.set_job_fields(candidate.job_id, updates)

    async def _clear_candidate_error_fields(self, candidate: RecoveryCandidate) -> None:
        await self._clear_candidate_fields(candidate, ("error_code", "error_message"))

    async def _mark_candidate_deferred(
        self,
        candidate: RecoveryCandidate,
        target_stage: str,
        reason: str,
    ) -> None:
        await self._set_candidate_fields(
            candidate,
            {
                "queue_state": QueueState.NONE.value,
                "recovery_deferred": "true",
                "recovery_deferred_stage": target_stage,
                "recovery_deferred_reason": reason,
            },
        )

    async def _clear_candidate_deferred_fields(self, candidate: RecoveryCandidate) -> None:
        await self._clear_candidate_fields(
            candidate,
            (
                "recovery_deferred",
                "recovery_deferred_stage",
                "recovery_deferred_reason",
            ),
        )

    async def _set_candidate_fields(self, candidate: RecoveryCandidate, fields: dict[str, str]) -> None:
        if candidate.segment_index is not None and candidate.chunk_index is not None:
            await self._blackboard.set_segment_fields(
                candidate.job_id, candidate.chunk_index, candidate.segment_index, fields
            )
            return
        if candidate.chunk_index is not None:
            await self._blackboard.set_chunk_fields(candidate.job_id, candidate.chunk_index, fields)
            return
        await self._blackboard.set_job_fields(candidate.job_id, fields)

    async def _clear_candidate_fields(self, candidate: RecoveryCandidate, fields: tuple[str, ...]) -> None:
        if candidate.segment_index is not None and candidate.chunk_index is not None:
            await self._blackboard.clear_segment_fields(
                candidate.job_id, candidate.chunk_index, candidate.segment_index, fields
            )
            return
        if candidate.chunk_index is not None:
            await self._blackboard.clear_chunk_fields(candidate.job_id, candidate.chunk_index, fields)
            return
        await self._blackboard.clear_job_fields(candidate.job_id, fields)

    async def _cleanup_after_rollback(self, candidate: RecoveryCandidate, target_stage: str) -> None:
        if candidate.segment_index is not None and candidate.chunk_index is not None:
            await self._cleanup_segment_rollback(candidate, target_stage)
            return
        if candidate.chunk_index is not None:
            await self._cleanup_chunk_rollback(candidate, target_stage)
            return
        await self._cleanup_job_rollback(candidate, target_stage)

    async def _cleanup_job_rollback(self, candidate: RecoveryCandidate, target_stage: str) -> None:
        job_id = candidate.job_id
        # Reset the retry count when rolling back a job-level stage
        await self._blackboard.set_job_fields(job_id, {"retry_count": "0", "retry_count_current_stage": "0"})
        
        if target_stage == "audio_chunk":
            await self._blackboard.clear_job_fields(
                job_id,
                ("final_video_path",)
            )
            for stage in ("watermark", "audio_chunk", "final_concat", "publish"):
                await self._blackboard.reset_stage_state_for_recovery(job_id, stage)
            # Also reset chunk/segment states so downstream workers don't
            # skip with stale DONE states from the previous run.
            await self._rollback_chunk_segment_states(job_id)
            return

        if target_stage == "watermark":
            await self._blackboard.clear_job_fields(
                job_id,
                ("final_video_path",)
            )
            for stage in ("watermark", "audio_chunk", "final_concat", "publish"):
                await self._blackboard.reset_stage_state_for_recovery(job_id, stage)
            await self._blackboard.clear_job_fields(job_id, ("watermark_blur_regions",))
            await self._rollback_chunk_segment_states(job_id)
            return

        if target_stage == "download":
            await self._blackboard.clear_job_fields(
                job_id,
                ("video_path", "vocals_path"),
            )
            await self._blackboard.reset_stage_state_for_recovery(job_id, "download")
            for stage in ("watermark", "audio_chunk", "final_concat", "publish"):
                await self._blackboard.reset_stage_state_for_recovery(job_id, stage)
            return

        if target_stage == "final_concat":
            await self._blackboard.clear_job_fields(
                job_id,
                ("final_video_path",),
            )
            await self._blackboard.reset_stage_state_for_recovery(job_id, "final_concat")

    async def _cleanup_segment_rollback(self, candidate: RecoveryCandidate, target_stage: str) -> None:
        assert candidate.chunk_index is not None
        assert candidate.segment_index is not None
        job_id = candidate.job_id
        chunk_index = candidate.chunk_index
        segment_index = candidate.segment_index

        # Reset retry counter for this segment
        await self._blackboard.set_segment_fields(
            job_id, chunk_index, segment_index, {"retry_count": "0", "retry_count_current_stage": "0"}
        )

        if target_stage == "translate":
            await self._blackboard.clear_segment_fields(
                job_id,
                chunk_index,
                segment_index,
                ("translated", "tier", "audio_path", "tts_audio_check_mode", "tts_trimmed", "qc_mode", "qc_trimmed", "render_path"),
            )
            await self._blackboard.reset_stage_state_for_recovery(
                job_id, "tts", chunk_index=chunk_index, segment_index=segment_index
            )
            return

        if target_stage == "tts":
            await self._blackboard.clear_segment_fields(
                job_id,
                chunk_index,
                segment_index,
                ("audio_path", "tts_audio_check_mode", "tts_trimmed", "qc_mode", "qc_trimmed", "render_path"),
            )
            await self._blackboard.reset_stage_state_for_recovery(
                job_id, "tts", chunk_index=chunk_index, segment_index=segment_index
            )
            return


    async def _rollback_chunk_segment_states(self, job_id: str) -> None:
        """Reset chunk-level stt/translate states and segment-level tts states.

        Called during job-level rollback (e.g. rollback to ``audio_chunk`` or
        ``watermark``) so that downstream workers don't skip processing with
        stale ``DONE`` states from the previous run.
        """
        cursor = 0
        chunk_pattern = f"job:{job_id}:chunk:*"
        while True:
            cursor, keys = await self._redis.scan(cursor=cursor, match=chunk_pattern, count=100)
            for raw_key in keys:
                key = raw_key.decode() if isinstance(raw_key, bytes) else raw_key
                match = _CHUNK_KEY_RE.match(key)
                if match is None:
                    continue
                ci = int(match.group("chunk_index"))
                # Reset chunk-scoped stages
                await self._blackboard.set_chunk_fields(
                    job_id, ci,
                    {
                        "stt_state": StageState.PENDING.value,
                        "translate_state": StageState.PENDING.value,
                    },
                )
                # Reset segment-scoped tts_state for each segment in this chunk
                seg_cursor = 0
                seg_pattern = f"job:{job_id}:chunk:{ci}:segment:*"
                while True:
                    seg_cursor, seg_keys = await self._redis.scan(
                        cursor=seg_cursor, match=seg_pattern, count=100
                    )
                    for raw_seg_key in seg_keys:
                        seg_key = raw_seg_key.decode() if isinstance(raw_seg_key, bytes) else raw_seg_key
                        seg_match = _SEGMENT_KEY_RE.match(seg_key)
                        if seg_match is None:
                            continue
                        si = int(seg_match.group("segment_index"))
                        await self._blackboard.set_segment_fields(
                            job_id, ci, si,
                            {"tts_state": StageState.PENDING.value},
                        )
                    if seg_cursor == 0:
                        break
            if cursor == 0:
                break

    async def _cleanup_chunk_rollback(self, candidate: RecoveryCandidate, target_stage: str) -> None:
        assert candidate.chunk_index is not None
        job_id = candidate.job_id
        chunk_index = candidate.chunk_index

        # Reset retry counter for this chunk
        await self._blackboard.set_chunk_fields(
            job_id, chunk_index, {"retry_count": "0", "retry_count_current_stage": "0"}
        )
        if target_stage == "translate":
            await self._blackboard.clear_chunk_fields(
                candidate.job_id,
                candidate.chunk_index,
                ("translated_segments", "translated_segments_count"),
            )
            await self._blackboard.reset_stage_state_for_recovery(
                candidate.job_id, "translate", chunk_index=candidate.chunk_index
            )
            return
        if target_stage == "stt":
            await self._blackboard.clear_chunk_fields(
                candidate.job_id,
                candidate.chunk_index,
                ("segments", "stt_segments_count", "total_segments", "translated_segments", "translated_segments_count"),
            )
            for stage in ("stt", "translate"):
                await self._blackboard.reset_stage_state_for_recovery(
                    candidate.job_id, stage, chunk_index=candidate.chunk_index
                )
            return

    async def _mark_candidate_terminal_failure(self, candidate: RecoveryCandidate, reason: str) -> None:
        await self._remove_queue_item(candidate.stage, candidate.item_id)
        updates = {
            "queue_state": QueueState.NONE.value,
            "runtime_state": RuntimeState.FAILED.value,
            "recovery_terminal": "true",
            "recovery_terminal_stage": candidate.stage,
            "recovery_terminal_reason": reason,
        }
        if candidate.segment_index is not None and candidate.chunk_index is not None:
            await self._blackboard.set_segment_fields(
                candidate.job_id,
                candidate.chunk_index,
                candidate.segment_index,
                updates,
            )
            return
        if candidate.chunk_index is not None:
            await self._blackboard.set_chunk_fields(
                candidate.job_id,
                candidate.chunk_index,
                updates,
            )
            return
        await self._blackboard.set_job_fields(candidate.job_id, updates)

        # Track job.failed event (only for job-level failures)
        await track("job.failed", {
            "job_id": candidate.job_id,
            "failed_stage": candidate.stage,
            "error_code": reason,
        })

    async def _handle_profile_swap(self, candidate: RecoveryCandidate) -> None:
        """Mark old profile as expired and assign a new one from the pool."""
        from sever.services.bilibili_service import BilibiliService

        job_data = await self._redis.hgetall(f"job:{candidate.job_id}")
        old_profile_id = job_data.get(b"profile_id", b"").decode()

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
            raise RuntimeError(message)

        new_profile_id = str(new_account["id"])
        await self._blackboard.set_job_fields(candidate.job_id, {"profile_id": new_profile_id})
        logger.info(
            "recovery: job_id=%s assigned NEW profile_id=%s",
            candidate.job_id,
            new_profile_id,
        )

    async def _mark_candidate_queued(self, candidate: RecoveryCandidate) -> None:
        updates = {
            "queue_state": QueueState.QUEUED.value,
            "queue_gap_recovered_at": str(time.time()),
        }
        if candidate.segment_index is not None and candidate.chunk_index is not None:
            await self._blackboard.set_segment_fields(
                candidate.job_id,
                candidate.chunk_index,
                candidate.segment_index,
                updates,
            )
            return
        if candidate.chunk_index is not None:
            await self._blackboard.set_chunk_fields(
                candidate.job_id,
                candidate.chunk_index,
                updates,
            )
            return
        await self._blackboard.set_job_fields(candidate.job_id, updates)
