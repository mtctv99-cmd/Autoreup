from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from sever.core.blackboard import BlackboardClient
from sever.core.contracts import QUEUE_ITEM_SCHEMAS, QueueItemScope, validate_queue_item
from sever.core.enums import StageState
from sever.core.keys import chunk_key, job_key, segment_key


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


def _done(fields: dict[str, str], stage: str) -> bool:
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
) -> ResumeTarget:
    stage = requested_stage or current_stage
    if not stage:
        raise ValueError("current_stage or requested_stage is required")
    if stage not in QUEUE_ITEM_SCHEMAS:
        raise ValueError(f"Unsupported resume stage: {stage}")

    job = _decode_hash(await redis.hgetall(job_key(job_id)))
    if _has_file(job.get("final_video_path")):
        return ResumeTarget("publish", "job", "final video exists; resuming publish", source_stage=stage)

    video_exists = _has_file(job.get("video_path") or job.get("vocals_path"))
    if video_exists and stage in {"download", "watermark", "audio_chunk", "stt", "translate", "tts", "overlay_chunk", "final_concat"}:
        return ResumeTarget("watermark", "job", "source video exists; resuming from watermark", source_stage=stage)

    if not video_exists and stage in {"watermark", "audio_chunk", "stt", "translate", "tts", "overlay_chunk", "final_concat"}:
        return ResumeTarget("download", "job", "source video missing; restarting from download", source_stage=stage, missing_artifacts=("video_path",))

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

    if stage in {"stt", "translate"}:
        if chunk_index is None:
            return _not_ready("chunk_index")
        chunk = await blackboard.get_chunk_fields(job_id, chunk_index)
        if not chunk:
            return _not_ready("chunk", reason="chunk record missing")
        return _check_chunk_stage(stage, job, chunk)

    if stage == "tts":
        if chunk_index is None or segment_index is None:
            return _not_ready("chunk_index", "segment_index")
        chunk = await blackboard.get_chunk_fields(job_id, chunk_index)
        segment = await blackboard.get_segment_fields(job_id, chunk_index, segment_index)
        if not chunk:
            return _not_ready("chunk", reason="chunk record missing")
        if not segment:
            return _not_ready("segment", reason="segment record missing")
        return await _check_segment_stage(stage, job, chunk, segment)

    if stage == "overlay_chunk":
        if chunk_index is None:
            return _not_ready("chunk_index")
        return await _check_overlay_chunk_readiness(blackboard, job_id, chunk_index)
    if stage == "final_concat":
        return await _check_final_concat_readiness(blackboard, job_id, job)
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
        if not _parse_segments(chunk.get("segments")):
            missing.append("segments")
            return _not_ready("stt_state")
        return _ready()

    return _not_ready("stage", reason=f"unknown chunk stage: {stage}")


async def _check_segment_stage(
    stage: str,
    job: dict[str, str],
    chunk: dict[str, str],
    segment: dict[str, str],
) -> StageReadiness:
    text = (segment.get("translated") or segment.get("text") or "").strip()

    if stage == "tts":
        missing = []
        if not _done(chunk, "translate"):
            missing.append("translate_state")
        if not text:
            missing.append("translated")
        if not job.get("output_dir"):
            missing.append("output_dir")
        return _not_ready(*missing) if missing else _ready()

    return _not_ready("stage", reason=f"unknown segment stage: {stage}")


async def _check_overlay_chunk_readiness(
    blackboard: BlackboardClient,
    job_id: str,
    chunk_index: int,
) -> StageReadiness:
    chunk = await blackboard.get_chunk_fields(job_id, chunk_index)
    if not chunk:
        return _not_ready(f"chunk:{chunk_index}", reason="chunk record missing")
    if not _has_file(chunk.get("video_chunk_path")):
        return _not_ready(f"chunk:{chunk_index}:video_chunk_path")

    total_segments = int(chunk.get("total_segments", 0) or 0)
    if total_segments == 0:
        total_segments = len(_parse_segments(chunk.get("segments")))
    if total_segments == 0:
        if _done(chunk, "translate"):
            return _ready()
        return _not_ready(f"chunk:{chunk_index}:segments")

    for segment_index in range(total_segments):
        segment = await blackboard.get_segment_fields(job_id, chunk_index, segment_index)
        if not segment:
            return _not_ready(f"chunk:{chunk_index}:segment:{segment_index}", reason="segment record missing")
        prefix = f"chunk:{chunk_index}:segment:{segment_index}"
        if not _done(segment, "tts"):
            return _not_ready(f"{prefix}:tts_state")
        if not _has_file(segment.get("audio_path")):
            return _not_ready(f"{prefix}:audio_path")
        try:
            tts_duration = float(segment.get("tts_duration_ms", 0.0))
        except (TypeError, ValueError):
            return _not_ready(f"{prefix}:tts_duration_ms")
        if tts_duration <= 0:
            return _not_ready(f"{prefix}:tts_duration_ms")

    return _ready()


async def _check_final_concat_readiness(
    blackboard: BlackboardClient,
    job_id: str,
    job: dict[str, str],
) -> StageReadiness:
    total_chunks_raw = job.get("num_chunks") or job.get("total_chunks")
    if not total_chunks_raw:
        return _not_ready("num_chunks")
    try:
        total_chunks = int(total_chunks_raw)
    except ValueError:
        return _not_ready("num_chunks")

    for chunk_index in range(total_chunks):
        chunk = await blackboard.get_chunk_fields(job_id, chunk_index)
        if not chunk:
            return _not_ready(f"chunk:{chunk_index}", reason="chunk record missing")
        if not _done(chunk, "overlay_chunk"):
            return _not_ready(f"chunk:{chunk_index}:overlay_chunk_state")
        if not _has_file(chunk.get("overlay_chunk_path")):
            return _not_ready(f"chunk:{chunk_index}:overlay_chunk_path")

    return _ready()
