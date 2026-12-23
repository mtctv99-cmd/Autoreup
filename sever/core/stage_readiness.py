from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

logger = logging.getLogger(__name__)

from sever.core.blackboard import BlackboardClient
from sever.core.contracts import QUEUE_ITEM_SCHEMAS, QueueItemScope, validate_queue_item
from sever.core.enums import StageState
from sever.core.keys import chunk_key, job_key, lang_field, segment_key

# TODO(Q6): Review remaining upstream checks in check_stage_readiness:
#   - audio_chunk: no check that download (watermark) stage is done.
#   - download: no is_authoritative / jobs:all membership check.


@dataclass(frozen=True)
class StageReadiness:
    ready: bool
    reason: str = ""
    missing: tuple[str, ...] = ()


ResumeScope = Literal["job", "chunk", "segment"]


@dataclass(frozen=True)
class ResumeTarget:
    stage: str
    scope: ResumeScope
    reason: str
    source_stage: str | None = None
    missing_artifacts: tuple[str, ...] = ()


class StageNotReadyError(RuntimeError):
    def __init__(self, stage: str, readiness: StageReadiness) -> None:
        missing = ", ".join(readiness.missing)
        detail = readiness.reason or f"missing: {missing}"
        super().__init__(f"Stage {stage} is not ready: {detail}")
        self.stage = stage
        self.readiness = readiness


def _ready() -> StageReadiness:
    return StageReadiness(True)


def _not_ready(*missing: str, reason: str = "") -> StageReadiness:
    return StageReadiness(False, reason or ", ".join(missing), tuple(missing))


def _has_file(path: str | None) -> bool:
    return bool(path) and Path(str(path)).exists()


def _parse_segments(raw: str | None) -> list:
    if not raw:
        return []
    try:
        value = json.loads(raw)
    except (TypeError, json.JSONDecodeError):
        return []
    return value if isinstance(value, list) else []


def _parse_non_empty_list(raw: str | None) -> list[str]:
    if not raw:
        return []
    try:
        value = json.loads(raw)
    except (TypeError, json.JSONDecodeError):
        return [raw] if str(raw).strip() else []
    if isinstance(value, list):
        return [str(item) for item in value if str(item)]
    return [str(value)] if value else []


def _done(fields: dict[str, str], stage: str, language: str | None = None) -> bool:
    return fields.get(lang_field(f"{stage}_state", language)) == StageState.DONE.value


def _check_publish_readiness(job: dict[str, str], language: str | None = None) -> StageReadiness:
    missing = []
    if not _done(job, "final_concat", language=language):
        missing.append(lang_field("final_concat_state", language))
    path_field = lang_field("final_video_path", language)
    path = job.get(path_field)
    if not path or not Path(path).is_file():
        missing.append(path_field)
    return _not_ready(*missing) if missing else _ready()


def _decode_hash(raw: dict) -> dict[str, str]:
    return {
        (key.decode() if isinstance(key, bytes) else str(key)): (
            value.decode() if isinstance(value, bytes) else str(value)
        )
        for key, value in raw.items()
    }


def _scope_for_stage(stage: str) -> ResumeScope:
    schema = QUEUE_ITEM_SCHEMAS[stage]
    if schema.scope == QueueItemScope.CHUNK:
        return "chunk"
    if schema.scope == QueueItemScope.SEGMENT:
        return "segment"
    return "job"


def _fallback_target(
    stage: str,
    *,
    reason: str,
    missing_artifacts: tuple[str, ...] = (),
) -> ResumeTarget:
    return ResumeTarget(
        stage=stage,
        scope=_scope_for_stage(stage),
        reason=reason,
        source_stage=stage,
        missing_artifacts=missing_artifacts,
    )


def build_queue_payload_for_stage(
    stage: str,
    *,
    job_id: str,
    chunk_index: int | None = None,
    segment_index: int | None = None,
    item_id: str | None = None,
    language: str | None = None,
) -> dict[str, object]:
    """Build a canonical identity from the target scope, ignoring stale item IDs."""
    base_stage, _, stage_language = stage.partition(":")
    schema = QUEUE_ITEM_SCHEMAS[base_stage]
    payload: dict[str, object] = {"job_id": job_id, "item_id": job_id}
    if schema.scope == QueueItemScope.CHUNK:
        if chunk_index is None:
            raise ValueError(f"chunk_index is required for {stage}")
        chunk_index = int(chunk_index)
        payload.update({"item_id": chunk_key(job_id, chunk_index), "chunk_index": chunk_index})
    elif schema.scope == QueueItemScope.SEGMENT:
        if chunk_index is None or segment_index is None:
            raise ValueError(f"chunk_index and segment_index are required for {stage}")
        chunk_index, segment_index = int(chunk_index), int(segment_index)
        payload.update(
            {
                "item_id": segment_key(job_id, chunk_index, segment_index),
                "chunk_index": chunk_index,
                "segment_index": segment_index,
            }
        )
    if base_stage == "translate":
        # Translate owns the job and processes all configured target languages.
        payload.update({"item_id": f"{job_id}:translate", "language": "vi"})
    elif "language" in schema.required_fields:
        language = str(language or stage_language or "vi").strip().lower() or "vi"
        payload["language"] = language
        payload["item_id"] = f"{payload['item_id']}:{language}"
    validate_queue_item(stage, payload)
    return payload


async def cached_audio_chunks_state(
    redis,
    job_id: str,
    job_fields: dict[str, str] | None = None,
) -> tuple[bool, bool]:
    """Return ``(reusable, all_stt_done)`` for an existing audio-chunk cache.

    A legacy cache is reusable when every expected chunk record exists and
    either its audio file is still on disk or STT already persisted segments.
    Callers must reuse this cache and route downstream, never replay
    ``audio_chunk`` over it.
    """
    job = _decode_hash(job_fields) if job_fields is not None else _decode_hash(
        await redis.hgetall(job_key(job_id))
    )
    try:
        num_chunks = int(job.get("num_chunks") or job.get("total_chunks") or 0)
    except (TypeError, ValueError):
        return False, False
    if num_chunks <= 0:
        return False, False

    all_stt_done = True
    for chunk_index in range(num_chunks):
        chunk = _decode_hash(await redis.hgetall(chunk_key(job_id, chunk_index)))
        if not chunk:
            return False, False
        audio_path = chunk.get("audio_segment_path") or chunk.get("audio_path") or ""
        has_audio = bool(audio_path) and Path(audio_path).is_file()
        segments = (chunk.get("segments") or "").strip()
        has_stt = chunk.get("stt_state") == StageState.DONE.value and segments not in {"", "[]"}
        if not (has_audio or has_stt):
            return False, False
        if not has_stt:
            all_stt_done = False
    return True, all_stt_done


async def choose_artifact_resume_target(
    redis,
    *,
    job_id: str,
    current_stage: str | None,
    chunk_index: int | None = None,
    segment_index: int | None = None,
    requested_stage: str | None = None,
    enforce_missing_artifacts: bool = False,
    language: str | None = None,
    require_final_done_for_publish: bool = True,
) -> ResumeTarget:
    """Choose a resume stage, requiring the requested lane's DONE final file.

    ``require_final_done_for_publish`` remains accepted for existing callers;
    final completion is always required, including when callers pass False.
    """
    source_stage = requested_stage or current_stage
    if not source_stage:
        raise ValueError("current_stage or requested_stage is required")
    stage, _, stage_language = source_stage.partition(":")
    if stage not in QUEUE_ITEM_SCHEMAS:
        raise ValueError(f"Unsupported resume stage: {source_stage}")
    language = str(language or stage_language or "vi").strip().lower() or "vi"

    job = _decode_hash(await redis.hgetall(job_key(job_id)))
    publish_readiness = _check_publish_readiness(job, language)
    if publish_readiness.ready:
        return ResumeTarget("publish", "job", "final video exists and final DONE; resuming publish", source_stage=source_stage)
    if lang_field("final_video_path", language) not in publish_readiness.missing:
        return ResumeTarget(
            "final_concat", "job", "final video exists without final DONE; resuming final ownership",
            source_stage=source_stage,
        )

    # Only the readiness gate above may select publish. A missing or broken
    # final must resume upstream, even if translation or segment records exist.
    if stage == "publish":
        stage = "final_concat"

    video_exists = _has_file(job.get("video_path")) or _has_file(job.get("vocals_path"))

    if video_exists and stage in {
        "audio_chunk", "stt", "translate", "tts", "overlay_chunk", "final_concat"
    }:
        cached_reusable, _ = await cached_audio_chunks_state(redis, job_id, job)
        if cached_reusable and chunk_index is None:
            return ResumeTarget(
                "job_init",
                "job",
                "cached audio chunks reusable; re-routing via job_init",
                source_stage=source_stage,
            )

    # Granular resume: prefer resuming at or near the interrupted stage
    # instead of always falling back to watermark/download.
    if video_exists:
        translate_done = _done(job, "translate", language)
        stt_done = False
        if chunk_index is not None:
            chunk = _decode_hash(await redis.hgetall(chunk_key(job_id, chunk_index)))
            stt_done = _done(chunk, "stt")

        if stage in {"tts", "overlay_chunk", "final_concat"} and translate_done:
            return ResumeTarget(stage, _scope_for_stage(stage), f"translate done; resuming from {stage}", source_stage=source_stage)

        if stage in {"translate", "tts", "overlay_chunk", "final_concat"} and stt_done:
            return ResumeTarget("translate", "job", "stt done; resuming from translate", source_stage=source_stage)

        if stage in {"stt", "translate", "tts", "overlay_chunk", "final_concat"}:
            if chunk_index is not None:
                return ResumeTarget("stt", "chunk", "video exists, resuming from stt", source_stage=source_stage)
            return ResumeTarget("audio_chunk", "job", "video exists, resuming from audio_chunk", source_stage=source_stage)

        if job.get("watermark_state") == StageState.DONE.value:
            if job.get("audio_chunk_state") == StageState.DONE.value:
                cached_reusable, _ = await cached_audio_chunks_state(redis, job_id, job)
                if cached_reusable and chunk_index is None:
                    return ResumeTarget(
                        "job_init", "job",
                        "watermark & audio_chunk done with reusable cache; re-routing via job_init",
                        source_stage=source_stage,
                    )
                return ResumeTarget(
                    "stt" if chunk_index is not None else "audio_chunk",
                    "chunk" if chunk_index is not None else "job",
                    "watermark & audio_chunk already done; resuming next stage",
                    source_stage=source_stage,
                )
            return ResumeTarget("audio_chunk", "job", "watermark already done; resuming audio_chunk", source_stage=source_stage)

        return ResumeTarget("watermark", "job", "source video exists; resuming from watermark", source_stage=source_stage)

    if stage in {"watermark", "audio_chunk", "stt", "translate", "tts", "overlay_chunk", "final_concat"}:
        return ResumeTarget("download", "job", "source video missing; restarting from download", source_stage=source_stage, missing_artifacts=("video_path", "vocals_path"))

    return _fallback_target(stage, reason=f"keeping requested stage {stage}")


async def check_stage_readiness(
    blackboard: BlackboardClient,
    job_id: str,
    stage: str,
    *,
    chunk_index: int | None = None,
    segment_index: int | None = None,
) -> StageReadiness:
    job = await blackboard.get_job_fields(job_id)
    if not job:
        return _not_ready("job", reason="job record missing")

    if stage == "job_init":
        return _ready()
    if stage == "metadata":
        if job.get("video_url") or job.get("source_url"):
            return _ready()
        return _not_ready("video_url")
    if stage == "download":
        missing = []
        if not (job.get("video_url") or job.get("source_url")):
            missing.append("video_url")
        if not job.get("output_dir"):
            missing.append("output_dir")
        return _not_ready(*missing) if missing else _ready()
    if stage == "watermark":
        missing = []
        if not (job.get("video_path") or job.get("vocals_path")):
            missing.append("video_path")
        if not _done(job, "download"):
            missing.append("download_state")
        return _not_ready(*missing) if missing else _ready()

    if stage == "audio_chunk":
        if job.get("output_dir") and (job.get("video_path") or job.get("vocals_path")):
            return _ready()
        missing = []
        if not job.get("output_dir"):
            missing.append("output_dir")
        if not (job.get("video_path") or job.get("vocals_path")):
            missing.append("audio_source")
        return _not_ready(*missing)

    if stage == "stt":
        if chunk_index is None:
            return _not_ready("chunk_index")
        chunk = await blackboard.get_chunk_fields(job_id, chunk_index)
        if not chunk:
            return _not_ready("chunk", reason="chunk record missing")
        return _check_chunk_stage(stage, job, chunk)

    if stage == "translate" or stage.startswith("translate:"):
        if chunk_index is not None:
            chunk = await blackboard.get_chunk_fields(job_id, chunk_index)
            if not chunk:
                return _not_ready(f"chunk:{chunk_index}", reason="chunk record missing")
            return _check_chunk_stage("translate", job, chunk)

        num_chunks_raw = job.get("num_chunks") or job.get("total_chunks")
        if num_chunks_raw is None:
            return _not_ready("num_chunks")
        total_chunks = int(num_chunks_raw)
        for i in range(total_chunks):
            c = await blackboard.get_chunk_fields(job_id, i)
            if not c:
                return _not_ready(f"chunk:{i}", reason="chunk record missing")
            if not _done(c, "stt"):
                return _not_ready(f"chunk:{i}:stt_state")
            if not c.get("segments"):
                return _not_ready(f"chunk:{i}:segments")
        return _ready()

    if stage == "tts" or stage.startswith("tts:"):
        language = stage.split(":", 1)[1] if ":" in stage else None
        if chunk_index is None or segment_index is None:
            return _not_ready("chunk_index", "segment_index")
        chunk = await blackboard.get_chunk_fields(job_id, chunk_index)
        segment = await blackboard.get_segment_fields(job_id, chunk_index, segment_index)
        if not chunk:
            return _not_ready("chunk", reason="chunk record missing")
        if not segment:
            return _not_ready("segment", reason="segment record missing")
        return await _check_segment_stage(stage, job, chunk, segment, language=language)

    if stage.startswith("final_concat:"):
        language = stage.split(":", 1)[1]
        return await _check_final_concat_readiness(blackboard, job_id, job, language=language)
    if stage == "final_concat":
        return await _check_final_concat_readiness(blackboard, job_id, job)
    if stage == "overlay_chunk":
        if chunk_index is None:
            return _not_ready("chunk_index")
        return await _check_overlay_chunk_readiness(blackboard, job_id, chunk_index)
    if stage.startswith("overlay_chunk:"):
        language = stage.split(":", 1)[1]
        if chunk_index is None:
            return _not_ready("chunk_index")
        return await _check_overlay_chunk_readiness(blackboard, job_id, chunk_index, language=language)
    if stage == "publish" or stage.startswith("publish:"):
        language = stage.partition(":")[2].strip().lower() or "vi"
        return _check_publish_readiness(job, language)

    return _not_ready("stage", reason=f"unknown stage: {stage}")


def _check_chunk_stage(stage: str, job: dict[str, str], chunk: dict[str, str]) -> StageReadiness:
    if stage == "stt":
        audio_path = chunk.get("audio_segment_path") or chunk.get("audio_path")
        return _ready() if _has_file(audio_path) else _not_ready("audio_segment_path")

    if stage == "translate":
        missing = []
        if not _done(chunk, "stt"):
            missing.append("stt_state")
        if not chunk.get("segments"):
            missing.append("segments")
        return _not_ready(*missing) if missing else _ready()

    return _not_ready("stage", reason=f"unknown chunk stage: {stage}")


async def _check_segment_stage(
    stage: str,
    job: dict[str, str],
    chunk: dict[str, str],
    segment: dict[str, str],
    language: str | None = None,
) -> StageReadiness:
    translated_field = f"translated_{language}" if language and language != "vi" else "translated"
    text = (segment.get(translated_field) or "").strip()

    if stage == "tts" or stage.startswith("tts:"):
        missing = []
        # Do NOT gate on the job-level ``translate_state`` here: the
        # job-scoped translate worker emits translated segments incrementally
        # (on_partial) long before the whole job is marked translate done. If
        # we required translate_state==done, every TTS segment emitted during
        # an in-progress translate run would look "missing its prerequisite"
        # and recovery would roll the SEGMENT back to the JOB-scoped translate
        # stage — resetting and re-enqueueing the entire job. The segment's
        # own translated text is the true per-segment prerequisite for TTS.
        if not text:
            missing.append(translated_field)
        if not job.get("output_dir"):
            missing.append("output_dir")
        return _not_ready(*missing) if missing else _ready()

    return _not_ready("stage", reason=f"unknown segment stage: {stage}")


async def _check_overlay_chunk_readiness(
    blackboard: BlackboardClient,
    job_id: str,
    chunk_index: int,
    language: str | None = None,
) -> StageReadiness:
    job = await blackboard.get_job_fields(job_id)
    chunk = await blackboard.get_chunk_fields(job_id, chunk_index)
    if not chunk:
        return _not_ready(f"chunk:{chunk_index}", reason="chunk record missing")
    if not _done(job, "watermark"):
        return _not_ready("watermark_state")
    if not _has_file(chunk.get("video_chunk_path")) and not _has_file(job.get("video_path")):
        return _not_ready(f"chunk:{chunk_index}:video_chunk_path")

    from sever.config.runtime_settings import resolve_job_workflow_mode
    mode = await resolve_job_workflow_mode(blackboard, job_id, job)
    if mode == "original_vocals":
        if not _has_file(chunk.get("original_vocals_path")):
            return _not_ready(f"chunk:{chunk_index}:original_vocals_path")
        translate_language = language if language and language != "vi" else None
        if not _done(chunk, "translate", language=translate_language):
            return _not_ready(f"chunk:{chunk_index}:translate_state")
        return _ready()

    total_segments_raw = chunk.get("total_segments")
    total_segments = int(total_segments_raw) if total_segments_raw is not None else 0
    if total_segments == 0:
        total_segments = len(_parse_segments(chunk.get("segments")))
    if total_segments == 0:
        if _done(chunk, "translate", language=language):
            return _ready()
        return _not_ready(f"chunk:{chunk_index}:segments")
    # total_segments > 0 at this point — proceed to per-segment checks.

    audio_path_field = lang_field("audio_path", language)
    duration_field = lang_field("tts_duration_ms", language)

    for segment_index in range(total_segments):
        segment = await blackboard.get_segment_fields(job_id, chunk_index, segment_index)
        if not segment:
            return _not_ready(f"chunk:{chunk_index}:segment:{segment_index}", reason="segment record missing")
        prefix = f"chunk:{chunk_index}:segment:{segment_index}"
        if not _done(segment, "tts", language=language):
            return _not_ready(f"{prefix}:{lang_field('tts_state', language)}")
        audio_path = segment.get(audio_path_field)
        if audio_path and not Path(audio_path).exists():
            logger.warning(
                "Overlay chunk readiness: TTS audio missing on disk for %s segment %s (lang=%s, path=%s). "
                "Worker handles missing TTS gracefully, proceeding.",
                job_id, segment_index, language, audio_path,
            )
        elif not _has_file(audio_path):
            return _not_ready(f"{prefix}:{audio_path_field}")
        try:
            tts_duration = float(segment.get(duration_field, 0.0))
        except (TypeError, ValueError):
            return _not_ready(f"{prefix}:{duration_field}")
        if tts_duration <= 0:
            return _not_ready(f"{prefix}:{duration_field}")

    return _ready()


async def _check_final_concat_readiness(
    blackboard: BlackboardClient,
    job_id: str,
    job: dict[str, str],
    language: str | None = None,
) -> StageReadiness:
    total_chunks_raw = job.get("num_chunks") or job.get("total_chunks")
    if not total_chunks_raw:
        return _not_ready("num_chunks")
    try:
        total_chunks = int(total_chunks_raw)
    except ValueError:
        return _not_ready("num_chunks")

    path_field = lang_field("overlay_chunk_path", language)

    for chunk_index in range(total_chunks):
        chunk = await blackboard.get_chunk_fields(job_id, chunk_index)
        if not chunk:
            return _not_ready(f"chunk:{chunk_index}", reason="chunk record missing")
        if not _done(chunk, "overlay_chunk", language=language):
            state_field = lang_field("overlay_chunk_state", language)
            return _not_ready(f"chunk:{chunk_index}:{state_field}")
        if not _has_file(chunk.get(path_field)):
            return _not_ready(f"chunk:{chunk_index}:{path_field}")

    return _ready()
