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

# TODO(Q6): Missing upstream checks throughout check_stage_readiness:
#   - audio_chunk: no check that download (watermark) stage is done.
#   - overlay_chunk: no check that all prior chunk-level stages
#     (audio_chunk, stt, translate, tts) are DONE before proceeding.
#   - final_concat: no check that each chunk's overlay_chunk is DONE
#     (currently only checks overlay_chunk_path file presence, not state).
#   - publish: no check that final_concat state is DONE (only checks file).
#   - download: no is_authoritative / jobs:all membership check.
#   These gaps mean readiness can pass when upstream stages are incomplete
#   but their side-effect artifacts happen to exist. Add explicit state
#   checks for each upstream stage before declaring readiness.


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
    if language:
        return fields.get(f"{stage}_state:{language}") == StageState.DONE.value
    return fields.get(f"{stage}_state") == StageState.DONE.value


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
    schema = QUEUE_ITEM_SCHEMAS[stage]
    payload: dict[str, object] = {"job_id": job_id, "item_id": item_id or job_id}
    if schema.scope == QueueItemScope.CHUNK:
        if chunk_index is None:
            raise ValueError(f"chunk_index is required for {stage}")
        payload.update({"item_id": item_id or chunk_key(job_id, chunk_index), "chunk_index": chunk_index})
    elif schema.scope == QueueItemScope.SEGMENT:
        if chunk_index is None or segment_index is None:
            raise ValueError(f"chunk_index and segment_index are required for {stage}")
        payload.update(
            {
                "item_id": item_id or segment_key(job_id, chunk_index, segment_index),
                "chunk_index": chunk_index,
                "segment_index": segment_index,
            }
        )
    if "language" in schema.required_fields:
        payload["language"] = language or "vi"
        if language and language != "vi":
            payload["item_id"] = f"{payload['item_id']}:{language}"
    validate_queue_item(stage, payload)
    return payload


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
    require_final_done_for_publish: bool = False,
) -> ResumeTarget:
    stage = requested_stage or current_stage
    if not stage:
        raise ValueError("current_stage or requested_stage is required")
    if stage not in QUEUE_ITEM_SCHEMAS:
        raise ValueError(f"Unsupported resume stage: {stage}")

    job = _decode_hash(await redis.hgetall(job_key(job_id)))
    if _has_file(job.get(lang_field("final_video_path", language))):
        final_done = job.get(lang_field("final_concat_state", language)) == StageState.DONE.value
        if require_final_done_for_publish and not final_done:
            return ResumeTarget(
                "final_concat", "job", "final video exists without final DONE; resuming final ownership",
                source_stage=stage,
            )
        return ResumeTarget("publish", "job", "final video exists; resuming publish", source_stage=stage)

    video_exists = _has_file(job.get("video_path")) or _has_file(job.get("vocals_path"))

    # Granular resume: prefer resuming at or near the interrupted stage
    # instead of always falling back to watermark/download.
    if video_exists:
        # Check if later-stage artifacts exist for closer resume
        translate_done = job.get(lang_field("translate_state", language)) == StageState.DONE.value
        stt_done = False
        if chunk_index is not None:
            chunk = _decode_hash(await redis.hgetall(chunk_key(job_id, chunk_index)))
            stt_done = chunk.get("stt_state") == StageState.DONE.value if chunk else False

        if stage in {"tts", "overlay_chunk", "final_concat", "publish"} and translate_done:
            if segment_index is not None and chunk_index is not None:
                seg = _decode_hash(await redis.hgetall(segment_key(job_id, chunk_index, segment_index)))
                if seg:
                    return ResumeTarget(stage, "segment", f"segment-level artifacts exist; resuming from {stage}", source_stage=stage)
            return ResumeTarget(stage, _scope_for_stage(stage), f"translate done; resuming from {stage}", source_stage=stage)

        if stage in {"translate", "tts", "overlay_chunk", "final_concat", "publish"} and stt_done:
            return ResumeTarget("translate", "job" if chunk_index is None else "chunk", "stt done; resuming from translate", source_stage=stage)

        if stage in {"stt", "translate", "tts", "overlay_chunk", "final_concat", "publish"}:
            if chunk_index is not None:
                return ResumeTarget("stt", "chunk", "video exists, resuming from stt", source_stage=stage)
            return ResumeTarget("audio_chunk", "job", "video exists, resuming from audio_chunk", source_stage=stage)

        if job.get("watermark_state") == StageState.DONE.value:
            if job.get("audio_chunk_state") == StageState.DONE.value:
                return ResumeTarget(
                    "stt" if chunk_index is not None else "audio_chunk",
                    "chunk" if chunk_index is not None else "job",
                    "watermark & audio_chunk already done; resuming next stage",
                    source_stage=stage,
                )
            return ResumeTarget("audio_chunk", "job", "watermark already done; resuming audio_chunk", source_stage=stage)

        return ResumeTarget("watermark", "job", "source video exists; resuming from watermark", source_stage=stage)

    if not video_exists and stage in {"watermark", "audio_chunk", "stt", "translate", "tts", "overlay_chunk", "final_concat"}:
        return ResumeTarget("download", "job", "source video missing; restarting from download", source_stage=stage, missing_artifacts=("video_path", "vocals_path"))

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
    if stage.startswith("publish:"):
        language = stage.split(":", 1)[1]
        missing = []
        if not _done(job, "final_concat", language=language):
            missing.append(f"final_concat_state:{language}")
        path_field = f"final_video_path:{language}" if language else "final_video_path"
        if not _has_file(job.get(path_field)):
            missing.append(path_field)
        return _not_ready(*missing) if missing else _ready()
    if stage == "publish":
        missing = []
        if not _done(job, "final_concat"):
            missing.append("final_concat_state")
        if not _has_file(job.get("final_video_path")):
            missing.append("final_video_path")
        return _not_ready(*missing) if missing else _ready()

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
    if not _has_file(chunk.get("video_chunk_path")):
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

    audio_path_field = f"audio_path:{language}" if language else "audio_path"
    duration_field = f"tts_duration_ms:{language}" if language else "tts_duration_ms"

    for segment_index in range(total_segments):
        segment = await blackboard.get_segment_fields(job_id, chunk_index, segment_index)
        if not segment:
            return _not_ready(f"chunk:{chunk_index}:segment:{segment_index}", reason="segment record missing")
        prefix = f"chunk:{chunk_index}:segment:{segment_index}"
        if language:
            if not _done(segment, "tts", language=language):
                state = f"tts_state:{language}"
                return _not_ready(f"{prefix}:{state}")
        elif not _done(segment, "tts"):
            return _not_ready(f"{prefix}:tts_state")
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

    path_field = f"overlay_chunk_path:{language}" if language else "overlay_chunk_path"

    for chunk_index in range(total_chunks):
        chunk = await blackboard.get_chunk_fields(job_id, chunk_index)
        if not chunk:
            return _not_ready(f"chunk:{chunk_index}", reason="chunk record missing")
        if not _done(chunk, "overlay_chunk", language=language):
            state_field = f"overlay_chunk_state:{language}" if language else "overlay_chunk_state"
            return _not_ready(f"chunk:{chunk_index}:{state_field}")
        if not _has_file(chunk.get(path_field)):
            return _not_ready(f"chunk:{chunk_index}:{path_field}")

    return _ready()
