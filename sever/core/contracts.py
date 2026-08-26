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
    "watermark_state",
    "audio_chunk_state",
    "translate_state",
    "final_concat_state",
    "publish_state",
)

CHUNK_STAGE_FIELDS = (
    "stt_state",
    "overlay_chunk_state",
)

SEGMENT_STAGE_FIELDS = (
    "tts_state",
)

JOB_STAGES = tuple(field.removesuffix("_state") for field in JOB_STAGE_FIELDS)
CHUNK_STAGES = tuple(field.removesuffix("_state") for field in CHUNK_STAGE_FIELDS)
SEGMENT_STAGES = tuple(field.removesuffix("_state") for field in SEGMENT_STAGE_FIELDS)
JOB_CREATION_STAGES = (*JOB_STAGES, *CHUNK_STAGES, *SEGMENT_STAGES)


PIPELINE_STAGES: list[str] = [
    "job_init", "metadata", "download", "watermark", "audio_chunk",
    "stt", "translate", "tts", "overlay_chunk", "final_concat", "publish",
]

# Stage queues that also drain a ``queue:{stage}:priority`` sibling first.
# Keep in sync with control/factory.py dequeue_queues.
PRIORITY_QUEUE_STAGES: tuple[str, ...] = ("metadata",)


def priority_queue_name(stage: str) -> str:
    """Return the priority sibling queue name for *stage*."""
    return f"queue:{stage}:priority"


def dequeue_queue_names(stage: str) -> list[str]:
    """Return BLPOP queue names for *stage* in priority order."""
    if stage in PRIORITY_QUEUE_STAGES:
        return [priority_queue_name(stage), f"queue:{stage}"]
    return [f"queue:{stage}"]


def build_job_creation_fields(source_url: str, title: str | None, now: str) -> dict[str, str]:
    fields: dict[str, str] = {
        "status": JobStatus.PENDING.value,
        "source_url": source_url,
        "video_url": source_url,  # DEPRECATED: alias for source_url; readers exist, do not remove
        "title": title or "",
        "created_at": now,
        "updated_at": now,
        "source_language": "zh",
        "target_languages": '["vi"]',
    }
    for stage in JOB_CREATION_STAGES:
        fields[f"{stage}_state"] = StageState.PENDING.value
    return fields


LANGUAGE_STATE_STAGES = ("translate", "final_concat", "publish")


def seed_language_stage_states(fields: dict[str, str], target_languages: list[str]) -> None:
    """Seed ``{stage}_state:{lang}`` PENDING for every non-vi target language.

    Workers CAS-drive these fields with a language suffix; when the field is
    missing the first RUNNING transition (expected=PENDING) misses and the
    item stale-skips forever. Callers must re-seed whenever they reset or
    overwrite ``target_languages`` on an existing job.
    """
    for language in target_languages:
        if language == "vi":
            continue
        for stage in LANGUAGE_STATE_STAGES:
            fields[f"{stage}_state:{language}"] = StageState.PENDING.value


QUEUE_ITEM_SCHEMAS = {
    "watcher": QueueItemSchema(QueueItemScope.JOB, ("source_id", "item_id")),
    "job_init": QueueItemSchema(QueueItemScope.JOB, ("job_id", "item_id")),
    "metadata": QueueItemSchema(QueueItemScope.JOB, ("job_id", "item_id")),
    "download": QueueItemSchema(QueueItemScope.JOB, ("job_id", "item_id")),
    "watermark": QueueItemSchema(QueueItemScope.JOB, ("job_id", "item_id")),
    "audio_chunk": QueueItemSchema(QueueItemScope.JOB, ("job_id", "item_id")),
    "stt": QueueItemSchema(QueueItemScope.CHUNK, ("job_id", "chunk_index", "item_id")),
    "translate": QueueItemSchema(QueueItemScope.JOB, ("job_id", "item_id")),
    "tts": QueueItemSchema(
        QueueItemScope.SEGMENT,
        ("job_id", "chunk_index", "segment_index", "item_id", "language"),
    ),
    "overlay_chunk": QueueItemSchema(QueueItemScope.CHUNK, ("job_id", "chunk_index", "item_id", "language")),
    "final_concat": QueueItemSchema(QueueItemScope.JOB, ("job_id", "item_id", "language")),
    "publish": QueueItemSchema(QueueItemScope.JOB, ("job_id", "item_id", "language")),
}


def validate_queue_item(stage: str, item: dict) -> dict:
    base_stage = stage.split(":", 1)[0]
    schema = QUEUE_ITEM_SCHEMAS.get(base_stage) or QUEUE_ITEM_SCHEMAS[stage]
    missing = [field for field in schema.required_fields if field not in item]
    if missing:
        raise ValueError(
            f"Queue item for {stage} missing required fields: {', '.join(missing)}"
        )
    for int_field in ("chunk_index", "segment_index"):
        if int_field in item:
            try:
                int(item[int_field])
            except (TypeError, ValueError):
                raise ValueError(
                    f"Queue item for {stage}: {int_field}={item[int_field]!r} must be coercible to int"
                )
    return item
