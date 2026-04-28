from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

from sever.core.enums import JobStatus, StageState


class QueueItemScope(str, Enum):
    JOB = "job"
    CHUNK = "chunk"
    SEGMENT = "segment"


@dataclass(frozen=True)
class QueueItemSchema:
    scope: QueueItemScope
    required_fields: tuple[str, ...]


JOB_STAGE_FIELDS = (
    "job_init_state",
    "metadata_state",
    "download_state",
    "audio_chunk_state",
    "merge_state",
    "publish_state",
)

CHUNK_STAGE_FIELDS = (
    "stt_state",
    "translate_state",
    "video_clip_state",
)

SEGMENT_STAGE_FIELDS = (
    "tts_state",
    "qc_state",
    "segment_render_state",
)

JOB_STAGES = tuple(field.removesuffix("_state") for field in JOB_STAGE_FIELDS)
CHUNK_STAGES = tuple(field.removesuffix("_state") for field in CHUNK_STAGE_FIELDS)
SEGMENT_STAGES = tuple(field.removesuffix("_state") for field in SEGMENT_STAGE_FIELDS)
JOB_CREATION_STAGES = (*JOB_STAGES, *CHUNK_STAGES, *SEGMENT_STAGES)


def build_job_creation_fields(source_url: str, title: str | None, now: str) -> dict[str, str]:
    fields: dict[str, str] = {
        "status": JobStatus.PENDING.value,
        "source_url": source_url,
        "video_url": source_url,
        "title": title or "",
        "created_at": now,
        "updated_at": now,
    }
    for stage in JOB_CREATION_STAGES:
        fields[f"{stage}_state"] = StageState.PENDING.value
    return fields


QUEUE_ITEM_SCHEMAS = {
    "job_init": QueueItemSchema(QueueItemScope.JOB, ("job_id", "item_id")),
    "metadata": QueueItemSchema(QueueItemScope.JOB, ("job_id", "item_id")),
    "download": QueueItemSchema(QueueItemScope.JOB, ("job_id", "item_id")),
    "audio_chunk": QueueItemSchema(QueueItemScope.JOB, ("job_id", "item_id")),
    "stt": QueueItemSchema(QueueItemScope.CHUNK, ("job_id", "chunk_index", "item_id")),
    "translate": QueueItemSchema(QueueItemScope.CHUNK, ("job_id", "chunk_index", "item_id")),
    "video_clip": QueueItemSchema(QueueItemScope.CHUNK, ("job_id", "chunk_index", "item_id")),
    "tts": QueueItemSchema(
        QueueItemScope.SEGMENT,
        ("job_id", "chunk_index", "segment_index", "item_id"),
    ),
    "qc": QueueItemSchema(
        QueueItemScope.SEGMENT,
        ("job_id", "chunk_index", "segment_index", "item_id"),
    ),
    "segment_render": QueueItemSchema(
        QueueItemScope.SEGMENT,
        ("job_id", "chunk_index", "segment_index", "item_id"),
    ),
    "merge": QueueItemSchema(QueueItemScope.JOB, ("job_id", "item_id")),
    "publish": QueueItemSchema(QueueItemScope.JOB, ("job_id", "item_id")),
}


def validate_queue_item(stage: str, item: dict) -> dict:
    schema = QUEUE_ITEM_SCHEMAS[stage]
    missing = [field for field in schema.required_fields if field not in item]
    if missing:
        raise ValueError(
            f"Queue item for {stage} missing required fields: {', '.join(missing)}"
        )
    return item
