"""Recovery candidate building — scans Redis state for items needing recovery.

Extracted from recovery_worker.py.  Provides ``CandidateBuilder`` plus
module-level constants and shared queue helpers used by ``RecoveryExecutor``.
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

from sever.core.contracts import queue_item_identity, stage_item_aliases
from sever.core.blackboard import BlackboardClient
from sever.core.contracts import (
    CHUNK_STAGES,
    JOB_STAGES,
    QUEUE_ITEM_SCHEMAS,
    SEGMENT_STAGES,
)
from sever.core.enums import TERMINAL_JOB_STATUSES, JobStatus, StageState
from sever.core.ffmpeg import FFmpegRunner
from sever.core.keys import chunk_key, job_key, queue_key, stage_queue_keys
from sever.core.stage_readiness import check_stage_readiness
from sever.recovery.models import QueueState, RecoveryCandidate, RuntimeState
from sever.recovery.parent_hold import automatic_recovery_allowed

logger = logging.getLogger(__name__)

# Stages whose state fields carry a language suffix ("{stage}_state:{lang}").
# Used by queue-gap detection to treat a MISSING non-vi field as pending.
LANGUAGE_CAPABLE_STAGES = frozenset(
    {"translate", "tts", "overlay_chunk", "final_concat", "publish"}
)

# Uploading one language must not strand its job-scoped render/publish siblings.
# Keep earlier pipeline stages blocked even though stage workers permit some
# additional downstream work during uploads.
_UPLOADING_RECOVERY_STAGES = frozenset({"final_concat", "publish"})

# ---------------------------------------------------------------------------
# Pipeline stage order and rollback floor
# ---------------------------------------------------------------------------

from sever.core.contracts import PIPELINE_STAGES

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

_RECOVERY_LOCK_TTL = 30
_QUEUE_GAP_RECOVERY_COOLDOWN_SECONDS = 60
_MAX_STT_SAME_STAGE_RECOVERY_ATTEMPTS = 3
_MAX_TRANSLATE_RECOVERY_ATTEMPTS = 3


# ---------------------------------------------------------------------------
# Shared queue helpers (used by both CandidateBuilder and RecoveryExecutor)
# ---------------------------------------------------------------------------


async def queue_contains_item(redis, stage: str, item_id: str) -> bool:
    base_stage = stage.split(":", 1)[0] if ":" in stage else stage

    def matches(queued_id: str) -> bool:
        # Strip the language-lane suffix chunk/segment items carry
        # (``job:x:chunk:41:vi``) so the unsuffixed candidate id matches.
        head, _, tail = queued_id.rpartition(":")
        normalized = head if head and tail and not tail.isdigit() else queued_id
        return queued_id in item_ids if base_stage in {"final_concat", "publish"} else normalized in item_ids

    # Scan every physical lane for the stage — priority stages (metadata)
    # keep a queue:{stage}:priority sibling invisible to queue_key() alone.
    for queue_name in stage_queue_keys(base_stage):
        item_ids = stage_item_aliases(stage, item_id)
        raw_items = await redis.lrange(queue_name, 0, -1)
        for raw_item in raw_items:
            item = raw_item.decode() if isinstance(raw_item, bytes) else raw_item
            try:
                payload = json.loads(item)
            except json.JSONDecodeError:
                if matches(item):
                    return True
                continue
            p_item_id = queue_item_identity(base_stage, payload)
            p_job_id = str(payload.get("job_id") or "")
            if matches(p_item_id):
                return True
            if base_stage not in {"final_concat", "publish"} and p_job_id in item_ids:
                return True
    return False




async def remove_queue_item(redis, stage: str, item_id: str) -> int:
    base_stage = stage.split(":", 1)[0] if ":" in stage else stage
    item_ids = stage_item_aliases(stage, item_id)
    removed = 0
    # Purge from every physical lane (base + priority sibling).
    for queue_name in stage_queue_keys(base_stage):
        raw_items = await redis.lrange(queue_name, 0, -1)
        for raw_item in raw_items:
            item = raw_item.decode() if isinstance(raw_item, bytes) else raw_item
            try:
                payload = json.loads(item)
            except json.JSONDecodeError:
                if item not in item_ids:
                    continue
            else:
                if queue_item_identity(base_stage, payload) not in item_ids:
                    continue
            removed += await redis.lrem(queue_name, 0, item)
    return removed


async def clear_queued_state_for_key(
    blackboard, job_id, chunk_index, segment_index
) -> None:
    fields = {"queue_state": QueueState.NONE.value}
    if segment_index is not None and chunk_index is not None:
        await blackboard.set_segment_fields(
            job_id, chunk_index, segment_index, fields
        )
        return
    if chunk_index is not None:
        await blackboard.set_chunk_fields(job_id, chunk_index, fields)
        return
    await blackboard.set_job_fields(job_id, fields)


# ---------------------------------------------------------------------------
# CandidateBuilder
# ---------------------------------------------------------------------------


class CandidateBuilder:
    """Builds ``RecoveryCandidate`` objects from Redis hashes during scan.

    Owns the artifact-existence checks, queue-gap detection, and candidate
    field parsing.  Used by ``RecoveryWorker.scan_blackboard()``.
    """

    def __init__(
        self,
        redis: aioredis.Redis,
        blackboard: BlackboardClient,
        ffmpeg: FFmpegRunner,
    ) -> None:
        self._redis = redis
        self._blackboard = blackboard
        self._ffmpeg = ffmpeg
        # Optional per-scan-cycle queue membership hook (set by
        # RecoveryWorker). When absent, fall back to the O(N) live check —
        # used by tests and direct builder usage.
        self.queue_lookup = None
        self._terminal_cache: dict[str, JobStatus | None] = {}

    async def _queue_contains(self, stage: str, item_id: str) -> bool:
        """Queue membership through the per-cycle snapshot when installed."""
        lookup = getattr(self, "queue_lookup", None)
        if lookup is not None:
            return await lookup(stage, item_id)
        return await queue_contains_item(self._redis, stage, item_id)

    async def _job_active(self, job_id: str) -> bool:
        """jobs:active membership through the per-cycle snapshot when installed."""
        hook = getattr(self, "job_is_active", None)
        if hook is not None:
            result = hook(job_id)
            return await result if asyncio.iscoroutine(result) else result
        return await self._blackboard.job_is_active(job_id)

    async def _job_authoritative(self, job_id: str) -> bool:
        hook = getattr(self, "job_is_authoritative", None)
        if hook is not None:
            result = hook(job_id)
            return await result if asyncio.iscoroutine(result) else result
        return await self._blackboard.job_is_authoritative(job_id)

    # ------------------------------------------------------------------
    # Terminal status helpers
    # ------------------------------------------------------------------

    async def _job_status(self, job_id: str) -> JobStatus | None:
        cache = getattr(self, "_terminal_cache", None)
        if cache is not None and job_id in cache:
            return cache[job_id]
        fields = await self._blackboard.get_job_fields(job_id)
        raw_status = fields.get("status")
        if raw_status is None or raw_status == "":
            status = None
        else:
            try:
                status = JobStatus(raw_status)
            except ValueError:
                status = await self._blackboard.heal_corrupt_job_status(
                    job_id, fields
                )
        if cache is not None:
            cache[job_id] = status
        return status

    async def _job_is_terminal(self, job_id: str, stage: str | None = None) -> bool:
        status = await self._job_status(job_id)
        if status == JobStatus.UPLOADING:
            # No stage means discovery only (RecoveryWorker's job pre-filter).
            # build_candidate restricts scope/stages before inspecting recovery.
            return (
                stage is not None
                and stage.split(":", 1)[0] not in _UPLOADING_RECOVERY_STAGES
            )
        return status in TERMINAL_JOB_STATUSES

    # ------------------------------------------------------------------
    # Artifact helpers
    # ------------------------------------------------------------------

    def _first_existing_path(
        self, fields: dict[str, str], names: tuple[str, ...]
    ) -> str:
        for name in names:
            path = fields.get(name)
            if path and Path(path).exists():
                return path
        return ""

    def _first_declared_path(
        self, fields: dict[str, str], names: tuple[str, ...]
    ) -> str:
        for name in names:
            path = fields.get(name)
            if path:
                return path
        return ""

    async def _has_video_artifact(self, path: str) -> bool:
        try:
            p = Path(path)
            if not p.exists():
                return False
            st = p.stat()
            if st.st_size == 0:
                return False
            # Valid video files in pipeline are at least 100KB; avoid spawning ffprobe repeatedly
            if st.st_size >= 100 * 1024:
                return True
        except Exception:
            return False
        ffmpeg = getattr(self, "_ffmpeg", None) or FFmpegRunner()
        return await ffmpeg.has_video_stream(path)

    async def _has_audio_artifact(self, path: str) -> bool:
        try:
            p = Path(path)
            if not p.exists():
                return False
            st = p.stat()
            if st.st_size == 0:
                return False
            # Valid audio segments are at least 1KB; avoid spawning ffprobe repeatedly
            if st.st_size >= 1024:
                return True
        except Exception:
            return False
        ffmpeg = getattr(self, "_ffmpeg", None) or FFmpegRunner()
        return await ffmpeg.has_audio_stream(path)

    async def _done_missing_artifact_stage(
        self,
        job_id: str,
        fields: dict[str, str],
        *,
        is_job: bool,
        is_chunk: bool,
        is_segment: bool,
    ) -> tuple[str, str]:
        if is_job:
            from sever.core.contracts import normalize_target_languages

            for language in normalize_target_languages(fields):
                suffix = "" if language == "vi" else f":{language}"
                if fields.get(f"publish_state{suffix}") == StageState.DONE.value:
                    continue  # Upload owns the published lane; recovery must not reopen it.
                state_field = "final_concat_state" + suffix
                if fields.get(state_field) != StageState.DONE.value:
                    continue
                path_field = "final_video_path" + suffix
                final_path = fields.get(path_field, "")
                if not final_path or not Path(final_path).is_file():
                    return "final_concat" + suffix, f"{state_field}=done but {path_field} missing: {final_path}"
                if not await (getattr(self, "_ffmpeg", None) or FFmpegRunner()).has_video_stream(final_path):
                    return "final_concat" + suffix, f"{state_field}=done but {path_field} has no video stream: {final_path}"
            if fields.get("download_state") == StageState.DONE.value:
                source_path = self._first_existing_path(fields, ("video_path", "vocals_path"))
                video_path = fields.get("video_path", "")
                if not source_path or (video_path == source_path and not await self._has_video_artifact(video_path)):
                    from sever.core.stage_readiness import check_stage_readiness

                    # A download rollback resets all descendants. A ready or
                    # published lane prevents that job-wide reset, but does not
                    # make its sibling lanes ready.
                    for language in normalize_target_languages(fields):
                        suffix = "" if language == "vi" else f":{language}"
                        if fields.get(f"publish_state{suffix}") == StageState.DONE.value:
                            return "", ""
                        for stage in ("publish", "final_concat"):
                            if (await check_stage_readiness(self._blackboard, job_id, stage + suffix)).ready:
                                return "", ""
                    if not source_path:
                        declared = self._first_declared_path(fields, ("video_path", "vocals_path"))
                        return "download", f"download_state=done but source artifact missing: {declared}"
                    return "download", f"download_state=done but video_path has no video stream: {video_path}"

        if is_chunk:
            for state_field, state in fields.items():
                if (state_field != "overlay_chunk_state" and not state_field.startswith("overlay_chunk_state:")) or state != StageState.DONE.value:
                    continue
                suffix = state_field[len("overlay_chunk_state"):]
                path_field = "overlay_chunk_path" + suffix
                overlay_path = fields.get(path_field, "")
                if not overlay_path or not Path(overlay_path).is_file():
                    return "overlay_chunk" + suffix, f"{state_field}=done but {path_field} missing: {overlay_path}"
                if not await self._has_video_artifact(overlay_path):
                    return "overlay_chunk" + suffix, f"{state_field}=done but {path_field} has no video stream: {overlay_path}"
            if fields.get("stt_state") == StageState.DONE.value and not (
                fields.get("segments") or ""
            ).strip():
                return ("stt", "stt_state=done but segments are missing")

        if is_segment:
            for state_field, state in fields.items():
                if (state_field != "tts_state" and not state_field.startswith("tts_state:")) or state != StageState.DONE.value:
                    continue
                suffix = state_field[len("tts_state"):]
                audio_field = "audio_path" + suffix
                audio_path = fields.get(audio_field, "")
                if not audio_path or not Path(audio_path).is_file():
                    return "tts" + suffix, f"{state_field}=done but {audio_field} missing: {audio_path}"
                if not await self._has_audio_artifact(audio_path):
                    return "tts" + suffix, f"{state_field}=done but {audio_field} has no audio stream: {audio_path}"

        return "", ""

    def _failed_with_existing_artifact_stage(
        self,
        fields: dict[str, str],
        *,
        is_job: bool,
        is_segment: bool,
    ) -> tuple[str, str]:
        if is_job:
            if fields.get("final_concat_state") == StageState.FAILED.value and self._first_existing_path(
                fields, ("final_video_path",)
            ):
                return (
                    "final_concat",
                    "final_concat_state=failed but final_video_path exists — redoing final_concat for worker verification",
                )
            if fields.get("download_state") == StageState.FAILED.value and (
                self._first_existing_path(fields, ("video_path", "vocals_path"))
            ):
                return (
                    "download",
                    "download_state=failed but source artifact exists — redoing download for worker verification",
                )

        if is_segment:
            if fields.get("tts_state") == StageState.FAILED.value and self._first_existing_path(
                fields, ("audio_path",)
            ):
                return (
                    "tts",
                    "tts_state=failed but audio_path exists — redoing tts for worker verification",
                )

        return "", ""

    # ------------------------------------------------------------------
    # Queue gap detection
    # ------------------------------------------------------------------

    def _queue_gap_cooldown_active(self, fields: dict[str, str]) -> bool:
        # The cooldown gates on the timestamp alone. Previously it also
        # required queue_state=queued — but a worker pops the item (clearing
        # queue_state) and the recovery pass right after re-enqueued it while
        # the worker was still processing, since the item looked "missing".
        # A stale timestamp only delays a genuine worker hang by up to 60s
        # (heartbeat expiry still detects it); that cost is far lower than
        # the requeue storm caused by the old gate.
        try:
            recovered_at = float(
                fields.get("queue_gap_recovered_at", "0") or 0
            )
        except ValueError:
            return False
        return (
            time.time() - recovered_at
            < _QUEUE_GAP_RECOVERY_COOLDOWN_SECONDS
        )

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
        target_langs = ["vi"]
        raw_langs = fields.get("target_languages")
        if (
            not raw_langs
            and (chunk_index is not None or segment_index is not None)
        ):
            # Chunk/segment hashes don't carry target_languages — the job
            # hash does. Without this lookup a non-vi lane pending on a
            # chunk is invisible to gap detection (defaults to ["vi"]).
            job_fields = await self._blackboard.get_job_fields(job_id)
            raw_langs = (job_fields or {}).get("target_languages")
        if raw_langs:
            try:
                parsed = json.loads(raw_langs)
                if isinstance(parsed, list) and parsed:
                    target_langs = list(dict.fromkeys(parsed))
            except Exception:
                pass

        from sever.core.keys import read_stage_retry_at

        now_ts = time.time()
        pending = []
        for candidate_stage in reversed(stages):
            stage_langs = target_langs if candidate_stage in LANGUAGE_CAPABLE_STAGES else ["vi"]
            for lang in stage_langs:
                st_key = f"{candidate_stage}_state" if lang == "vi" else f"{candidate_stage}_state:{lang}"
                st_val = fields.get(st_key)
                if st_val == StageState.PENDING.value or (
                    lang != "vi" and candidate_stage in LANGUAGE_CAPABLE_STAGES and st_key not in fields
                ) or (
                    st_val == StageState.RETRY_SCHEDULED.value
                    and read_stage_retry_at(fields, candidate_stage, lang) <= now_ts
                ):
                    pending.append((candidate_stage, lang))

        for candidate_stage, pending_lang in pending:
            if segment_index is not None:
                aud_key = "audio_path" if pending_lang == "vi" else f"audio_path:{pending_lang}"
                if fields.get(aud_key):
                    continue
            # Language lanes must be probed (and reported) as suffixed
            # stages — plain-stage readiness would demand the vi lane's
            # artifacts and permanently hide a non-vi queue gap.
            probe_stage = (
                candidate_stage
                if pending_lang == "vi"
                else f"{candidate_stage}:{pending_lang}"
            )
            item_id = self._target_item_id_from_candidate(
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
                    language=pending_lang,
                ),
                candidate_stage,
            )
            if await self._queue_contains(probe_stage, item_id) or await self._blackboard.is_inflight_valid(probe_stage, item_id):
                continue
            readiness = await check_stage_readiness(
                self._blackboard,
                job_id,
                probe_stage,
                chunk_index=chunk_index,
                segment_index=segment_index,
            )
            if readiness.ready:
                return probe_stage
        return ""

    def _target_item_id_from_candidate(
        self, candidate: RecoveryCandidate, stage: str
    ) -> str:
        base_stage = stage.split(":", 1)[0] if ":" in stage else stage
        schema = QUEUE_ITEM_SCHEMAS.get(base_stage) or QUEUE_ITEM_SCHEMAS.get(stage)
        if schema is None:
            return candidate.item_id
        if schema.scope.value == "job":
            return candidate.job_id
        if schema.scope.value == "chunk":
            if candidate.chunk_index is None:
                raise ValueError(
                    f"chunk_index required for stage {stage}"
                )
            return f"job:{candidate.job_id}:chunk:{candidate.chunk_index}"
        if schema.scope.value == "segment":
            if (
                candidate.chunk_index is None
                or candidate.segment_index is None
            ):
                raise ValueError(
                    f"chunk_index and segment_index required for stage {stage}"
                )
            lang_suffix = f":{candidate.language}" if candidate.language else ""
            return f"job:{candidate.job_id}:chunk:{candidate.chunk_index}:segment:{candidate.segment_index}{lang_suffix}"
        return candidate.item_id

    # ------------------------------------------------------------------
    # Stage-level missing detection
    # ------------------------------------------------------------------

    def _missing_segment_stage(self, fields: dict[str, str]) -> str:
        if fields.get("tts_state") == StageState.DONE.value:
            return ""
        if not (fields.get("translated") or fields.get("text") or "").strip():
            return "translate"
        return ""

    def _missing_chunk_stage(self, fields: dict[str, str]) -> str:
        if fields.get("stt_state") in {
            StageState.DONE.value,
            StageState.RUNNING.value,
        }:
            return ""
        audio_path = fields.get("audio_segment_path") or fields.get(
            "audio_path"
        )
        if not audio_path or Path(audio_path).exists():
            return ""
        return "audio_chunk"

    # ------------------------------------------------------------------
    # Candidate building (core)
    # ------------------------------------------------------------------

    async def build_candidate(
        self,
        key: str,
        *,
        stages: tuple[str, ...],
    ) -> Optional[RecoveryCandidate]:
        """Parse a scoped key and its Redis hash into a ``RecoveryCandidate``.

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

        # A parent hold covers every ownership scope, not only the parent hash.
        # Check before orphan cleanup/status healing can mutate anything.
        if not await automatic_recovery_allowed(
            self._blackboard, job_id, require_parent=chunk_index is not None,
            publish_dependency_stage="publish" if chunk_index is None else None,
        ):
            return None

        # Fast gate: check if job is active / authoritative / terminal first
        if not await self._job_active(job_id):
            if not await self._job_authoritative(job_id):
                logger.debug(
                    "scan_blackboard: skipping orphan job key=%s job_id=%s",
                    key,
                    job_id,
                )
                return None
            if await self._job_is_terminal(job_id):
                return None
            logger.debug(
                "scan_blackboard: including non-terminal job missing from jobs:active key=%s job_id=%s",
                key,
                job_id,
            )

        if await self._job_status(job_id) == JobStatus.UPLOADING:
            # These siblings are job-scoped. Do not inspect or mutate upstream
            # chunk/segment state while a platform upload is in progress.
            if chunk_index is not None or segment_index is not None:
                return None
            stages = tuple(
                stage for stage in stages if stage in _UPLOADING_RECOVERY_STAGES
            )
            if not stages:
                return None

        # Clean up true orphan chunks and segments
        if segment_index is not None:
            if not await self._redis.exists(chunk_key(job_id, chunk_index)):
                if (
                    not await self._redis.exists(job_key(job_id))
                    and not await self._job_authoritative(job_id)
                ):
                    await self._redis.unlink(key)
                    return None
        elif chunk_index is not None:
            if (
                not await self._redis.exists(job_key(job_id))
                and not await self._job_authoritative(job_id)
            ):
                await self._redis.unlink(key)
                return None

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

        def _language_state(fields: dict, base: str) -> str | None:
            val = fields.get(base)
            if val:
                return val
            prefix = f"{base}:"
            for field_name, val in fields.items():
                if field_name.startswith(prefix) and val in {
                    StageState.FAILED.value,
                    StageState.RETRY_SCHEDULED.value,
                    StageState.RUNNING.value,
                }:
                    return val
            return None

        stage = fields.get("current_stage", fields.get("stage", ""))
        if not stage:
            detected_stage = ""
            if fields.get("waiting_for_dependency") == "true":
                detected_stage = "publish"
                for field_name, val in fields.items():
                    if field_name.startswith("publish_state:") and val in {
                        StageState.FAILED.value,
                        StageState.RETRY_SCHEDULED.value,
                        StageState.RUNNING.value,
                    }:
                        detected_stage = f"publish:{field_name[len('publish_state:'):]}"
                        break
            if not detected_stage:
                for candidate_stage in stages:
                    val = fields.get(f"{candidate_stage}_state")
                    if val in {StageState.FAILED.value, StageState.RETRY_SCHEDULED.value, StageState.RUNNING.value}:
                        detected_stage = candidate_stage
                        break
                    prefix = f"{candidate_stage}_state:"
                    found_lang = None
                    for field_name, val in fields.items():
                        if field_name.startswith(prefix) and val in {
                            StageState.FAILED.value,
                            StageState.RETRY_SCHEDULED.value,
                            StageState.RUNNING.value,
                        }:
                            found_lang = field_name[len(prefix):]
                            break
                    if found_lang:
                        detected_stage = f"{candidate_stage}:{found_lang}"
                        break
            if detected_stage:
                stage = detected_stage
            elif fields.get("series_stall_detected"):
                for candidate_stage in stages:
                    if fields.get(f"{candidate_stage}_state") != StageState.DONE.value:
                        stage = candidate_stage
                        break

        is_job = chunk_index is None and segment_index is None
        is_chunk = chunk_index is not None and segment_index is None
        is_segment = chunk_index is not None and segment_index is not None

        artifact_stage = ""
        artifact_error_code = ""
        artifact_error_message = ""

        (
            failed_artifact_stage,
            failed_artifact_message,
        ) = self._failed_with_existing_artifact_stage(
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
            (
                done_missing_stage,
                done_missing_message,
            ) = await self._done_missing_artifact_stage(
                job_id, fields,
                is_job=is_job,
                is_chunk=is_chunk,
                is_segment=is_segment,
            )
            if done_missing_stage:
                artifact_stage = done_missing_stage
                artifact_error_code = "ArtifactMissing"
                artifact_error_message = done_missing_message
                stage = artifact_stage

        # Discovery's job-scope exception must resolve to publish, not an
        # unrelated failed stage on the same parent.
        if not await automatic_recovery_allowed(
            self._blackboard, job_id, require_parent=chunk_index is not None,
            publish_dependency_stage=stage if chunk_index is None else None,
        ):
            return None

        terminal_stage = fields.get("recovery_terminal_stage")
        if stage and await self._job_is_terminal(job_id, stage):
            return None
        if (
            fields.get("recovery_terminal") == "true"
            and terminal_stage
            and await self._job_is_terminal(job_id, terminal_stage)
        ):
            return None
        if (
            fields.get("recovery_terminal") == "true"
            and terminal_stage
            # A publish job waiting on a series-order dependency carries a
            # cascade terminal marker from when its target was failed. Once the
            # target recovers, recovery must promote the job — the stale marker
            # must not swallow the candidate before the dependency branch.
            # Language-lane markers store the suffixed stage ("publish:th"),
            # so compare on the base stage.
            and not (
                terminal_stage.split(":", 1)[0] == "publish"
                and fields.get("waiting_for_dependency") == "true"
            )
        ):
            await remove_queue_item(self._redis, terminal_stage, key)
            await clear_queued_state_for_key(
                self._blackboard, job_id, chunk_index, segment_index
            )
            return None

        missing_artifact_stage = ""
        if chunk_index is not None and segment_index is None:
            missing_artifact_stage = self._missing_chunk_stage(fields)
            if (
                missing_artifact_stage == "audio_chunk"
                and stage in {"", "stt"}
            ):
                await remove_queue_item(self._redis, "stt", key)
                await clear_queued_state_for_key(
                    self._blackboard, job_id, chunk_index, None
                )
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
                chunk_fields = await self._blackboard.get_chunk_fields(
                    job_id, chunk_index
                )
                if (
                    chunk_fields.get(f"{stage}_state")
                    != StageState.FAILED.value
                ):
                    return None
                segment_index = None
                key = f"job:{job_id}:chunk:{chunk_index}"
                fields = chunk_fields
            elif stage in JOB_STAGES:
                job_fields = await self._blackboard.get_job_fields(job_id)
                if (
                    job_fields.get(f"{stage}_state")
                    != StageState.FAILED.value
                ):
                    return None
                segment_index = None
                chunk_index = None
                key = f"job:{job_id}"
                fields = job_fields

        queue_gap_stage = ""
        had_stale_queued_state = False
        queue_state_raw = fields.get("queue_state", QueueState.NONE.value)
        if queue_state_raw == QueueState.QUEUED.value:
            stale_item_id = (
                job_id
                if chunk_index is None and segment_index is None
                else key
            )
            probe_stage = stage or stages[-1]
            if not await self._queue_contains(probe_stage, stale_item_id):
                from sever.recovery.snapshot import RecoverySnapshotBuilder

                live_queue_cache = {}
                if not stage:
                    queue_gap_stage = await self._queue_gap_stage(job_id, fields, stages,
                                                                  chunk_index=chunk_index, segment_index=segment_index)
                if queue_gap_stage or not await self._blackboard.clear_missing_queue_state(
                    job_id, queue_gap_stage or probe_stage, stale_item_id, key, fields,
                    lambda tx, lane, revision: RecoverySnapshotBuilder(tx, self._blackboard, live_queue_cache).queue_contains_item(
                        lane, stale_item_id, revision,
                    ),
                ):
                    queue_gap_stage = queue_gap_stage or await self._queue_gap_stage(
                        job_id, fields, stages, chunk_index=chunk_index, segment_index=segment_index,
                    )
                    if not queue_gap_stage:
                        return None
                    stage = queue_gap_stage  # executor must prove absence again under CAS
                else:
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

        if await self._job_is_terminal(job_id, stage):
            return None

        inferred_runtime_state = RuntimeState.IDLE.value
        # Language-lane stages arrive as "stage:lang" (e.g. "publish:th");
        # their state field is "{base}_state:{lang}", not "{stage}_state".
        base_stage, _, stage_lang = stage.partition(":")
        stage_state_key = (
            f"{base_stage}_state:{stage_lang}" if stage_lang else f"{stage}_state"
        )
        stage_state = fields.get(stage_state_key)
        if stage_state is None and stage_lang:
            stage_state = fields.get(f"{base_stage}_state")
        if stage_state == StageState.RUNNING.value:
            inferred_runtime_state = RuntimeState.PROCESSING.value
        elif stage_state in {
            StageState.FAILED.value,
            StageState.RETRY_SCHEDULED.value,
        }:
            inferred_runtime_state = RuntimeState.FAILED.value
        elif (
            stage == missing_artifact_stage or stage == queue_gap_stage
        ):
            inferred_runtime_state = RuntimeState.FAILED.value
        elif stage == artifact_stage:
            inferred_runtime_state = RuntimeState.FAILED.value
        elif fields.get("series_stall_detected"):
            inferred_runtime_state = RuntimeState.FAILED.value

        queue_state_raw = fields.get("queue_state", QueueState.NONE.value)
        runtime_state_raw = fields.get(
            "runtime_state", inferred_runtime_state
        )
        # A stage marked failed/retry_scheduled must stay visible to recovery
        # even when the job hash still carries a stale runtime_state=idle left
        # by the last completed worker item. Otherwise build_candidate drops it
        # below and exhausted stages sit at status=running forever.
        if (
            runtime_state_raw == RuntimeState.IDLE.value
            and inferred_runtime_state == RuntimeState.FAILED.value
        ):
            runtime_state_raw = inferred_runtime_state
        elif (
            runtime_state_raw == RuntimeState.IDLE.value
            and inferred_runtime_state == RuntimeState.PROCESSING.value
            and stage_state == StageState.RUNNING.value
        ):
            # runtime_state=idle is the normal residue left by the enqueue Lua
            # (it is never written by StageWorkerBase), so it proves nothing on
            # its own. Only a missing inflight lease means the running item is
            # actually abandoned; with a live lease the item is still owned by
            # a worker and must not be requeued under it.
            inflight_item_id = (
                job_id
                if chunk_index is None and segment_index is None
                else key
            )
            if not await self._blackboard.is_inflight_valid(stage, inflight_item_id):
                runtime_state_raw = RuntimeState.PROCESSING.value
        if runtime_state_raw == "running":
            runtime_state_raw = RuntimeState.PROCESSING.value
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

        retry_count = int(
            fields.get(
                "retry_count",
                fields.get("retry_count_current_stage", "0"),
            )
        )
        recovery_level = int(fields.get("recovery_level", "0"))
        last_success_stage = fields.get("last_success_stage") or None
        error_message = fields.get("error_message")
        if stage == "stt" and stage == missing_artifact_stage:
            audio_path = (
                fields.get("audio_segment_path")
                or fields.get("audio_path")
                or ""
            )
            error_message = f"Audio file not found: {audio_path}"

        if (
            fields.get("recovery_terminal") == "true"
            and fields.get("recovery_terminal_stage") == stage
            # Same exemption as the pre-stage gate: a publish job in a
            # series-order dependency wait must survive its stale cascade
            # terminal marker so recovery can promote it. Language-lane
            # markers store the suffixed stage ("publish:th"), so compare
            # on the base stage.
            and not (
                stage.split(":", 1)[0] == "publish"
                and fields.get("waiting_for_dependency") == "true"
            )
        ):
            await remove_queue_item(self._redis, stage, key)
            await clear_queued_state_for_key(
                self._blackboard, job_id, chunk_index, segment_index
            )
            return None

        item_id = (
            job_id
            if chunk_index is None and segment_index is None
            else key
        )

        if queue_state == QueueState.QUEUED:
            if await self._queue_contains(stage, item_id):
                await self._mark_interrupted_job_running(job_id)
                return None
            queue_state = QueueState.NONE

        # Skip items actively being processed with a valid inflight key.
        if runtime_state == RuntimeState.PROCESSING:
            inflight_valid = await self._blackboard.is_inflight_valid(
                stage, item_id
            )
            if inflight_valid:
                return None

        # Include failed items and stale processing items (inflight expired).
        if runtime_state not in (
            RuntimeState.FAILED,
            RuntimeState.PROCESSING,
        ):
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
            error_code=artifact_error_code
            or (
                "QueueGap"
                if stage == queue_gap_stage
                else ("SeriesStallError" if fields.get("series_stall_detected") else fields.get("error_code"))
            ),
            error_message=artifact_error_message
            or (
                "pending ready item missing from queue"
                if stage == queue_gap_stage
                else ("earlier series episode stalled across upload window" if fields.get("series_stall_detected") else error_message)
            ),
            language=stage.split(":", 1)[1] if ":" in stage else "vi",
        )

    async def _mark_interrupted_job_running(self, job_id: str) -> None:
        current_status = await self._blackboard.get_job_status(job_id)
        if current_status is JobStatus.INTERRUPTED:
            await self._blackboard.set_job_status(
                job_id, current_status, JobStatus.RUNNING
            )
