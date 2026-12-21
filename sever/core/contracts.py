from __future__ import annotations

import json
import re
from collections.abc import Iterable
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any

from sever.core.enums import JobStatus, StageState
from sever.core.keys import lang_field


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


def normalize_target_languages(job_fields: dict[str, Any]) -> list[str]:
    """Return the job's non-empty target language list, defaulting to vi."""
    raw = job_fields.get("target_languages")
    if isinstance(raw, (list, tuple)):
        parsed: Any = list(raw)
    else:
        try:
            parsed = json.loads(raw) if raw else ["vi"]
        except (TypeError, ValueError):
            parsed = ["vi"]
    if not isinstance(parsed, list):
        parsed = [parsed] if parsed else ["vi"]
    languages = [str(language) for language in parsed if str(language)]
    return languages or ["vi"]


_TRANSLATE_LANGUAGE_RE = re.compile(r"[a-z]{2,3}(?:[-_][A-Za-z0-9]{2,8})*")
_LEGACY_TRANSLATE_LANGUAGES = ("vi", "en", "km", "th")


def _translate_item_parts(item_id: str) -> tuple[str, str] | None:
    """Parse job-owned translate IDs without collapsing chunk/segment IDs."""
    job_id, separator, suffix = item_id.removeprefix("job:").partition(":")
    if not job_id:
        return None
    if not separator or suffix == "translate":
        return job_id, ""
    language = suffix.removeprefix("translate:")
    if _TRANSLATE_LANGUAGE_RE.fullmatch(language) and language not in PIPELINE_STAGES:
        return job_id, language
    return None


def recovery_item_identity(stage: str, item_id: str) -> str:
    """Canonicalize job-owned translate accounting; preserve other retry IDs."""
    if stage.partition(":")[0] == "translate":
        parts = _translate_item_parts(item_id)
        if parts is not None:
            return f"{parts[0]}:translate"
    return item_id


def recovery_item_aliases(
    stage: str,
    item_id: str,
    *,
    languages: Iterable[str] = (),
) -> tuple[str, ...]:
    """Return canonical-first accounting IDs for reads or atomic migration.

    Translate includes bare/prefixed job IDs and historical language suffixes.
    Pass configured languages to include lanes beyond the legacy defaults.
    Coexisting attempt counters represent overlapping histories: preserve their
    maximum rather than summing aliases. Non-translate accounting stays exact.
    """
    base, _, stage_language = stage.partition(":")
    parts = _translate_item_parts(item_id) if base == "translate" else None
    if parts is None:
        return (item_id,)
    job_id, item_language = parts
    aliases = [f"{job_id}:translate", f"job:{job_id}:translate", job_id, f"job:{job_id}"]
    for language in (*_LEGACY_TRANSLATE_LANGUAGES, stage_language, item_language, *languages):
        if not _TRANSLATE_LANGUAGE_RE.fullmatch(language) or language in PIPELINE_STAGES:
            continue
        for identity in (f"{job_id}:{language}", f"{job_id}:translate:{language}"):
            aliases.extend((identity, f"job:{identity}"))
    return tuple(dict.fromkeys(aliases))


def queue_item_identity(stage: str, payload: dict[str, Any]) -> str:
    """Recover translate ownership and legacy final payload language identity."""
    item_id = str(payload.get("item_id") or "")
    if stage.partition(":")[0] == "translate":
        return recovery_item_identity(stage, item_id)
    if stage.partition(":")[0] in {"final_concat", "publish"}:
        item_id = item_id or str(payload.get("job_id") or "")
        if item_id:
            language = str(payload.get("language") or "vi")
            if not item_id.endswith(f":{language}"):
                item_id = f"{item_id}:{language}"
    return item_id


def stage_item_aliases(stage: str, item_id: str) -> set[str]:
    """Queue/lease aliases, preserving the exact final language lane."""
    base, _, language = stage.partition(":")
    if base == "translate" and _translate_item_parts(item_id) is not None:
        return set(recovery_item_aliases(stage, item_id))
    if base in {"final_concat", "publish"}:
        # Runtime callers may provide a bare stage with an already suffixed
        # queue identity. Job IDs themselves contain no colon.
        identity = item_id.removeprefix("job:")
        if not language and ":" in identity:
            language = identity.rsplit(":", 1)[1]
        language = language or "vi"
        root = item_id.removesuffix(f":{language}")
        roots = {root, root.removeprefix("job:")} if root.startswith("job:") else {root, f"job:{root}"}
        aliases = {f"{value}:{language}" for value in roots}
        if language == "vi":
            aliases.update(roots)  # pre-language queue/lease compatibility
        return aliases
    roots = {item_id, item_id.removeprefix("job:")} if item_id.startswith("job:") else {item_id, f"job:{item_id}"}
    if base in {"tts", "overlay_chunk"}:
        language = language or "vi"
        roots.update(f"{value}:{language}" for value in list(roots) if not value.endswith(f":{language}"))
    return roots


def missing_final_concat_languages(
    job_fields: dict[str, Any],
    *,
    require_files: bool = True,
) -> list[str]:
    """Return target languages whose final_concat is not complete.

    ``final_concat_state`` and ``final_video_path`` are language-suffixed for
    non-vi languages.  A language is complete only when its state is DONE and,
    when ``require_files`` is true, its final video exists on disk.
    """
    missing: list[str] = []
    for language in normalize_target_languages(job_fields):
        state_field = lang_field("final_concat_state", language)
        if job_fields.get(state_field) != StageState.DONE.value:
            missing.append(language)
            continue
        if require_files:
            path_field = lang_field("final_video_path", language)
            raw_path = job_fields.get(path_field)
            if not raw_path or not Path(str(raw_path)).exists():
                missing.append(language)
    return missing


def all_target_languages_final_concat_done(
    job_fields: dict[str, Any],
    *,
    require_files: bool = True,
) -> bool:
    return not missing_final_concat_languages(job_fields, require_files=require_files)


def missing_publish_languages(job_fields: dict[str, Any]) -> list[str]:
    return [
        language
        for language in normalize_target_languages(job_fields)
        if job_fields.get(lang_field("publish_state", language)) != StageState.DONE.value
    ]


def all_target_languages_published(job_fields: dict[str, Any]) -> bool:
    return not missing_publish_languages(job_fields)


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


def normalize_audio_job_item(item: dict) -> dict:
    validate_queue_item("audio_chunk", item)
    if not isinstance(item["job_id"], str) or not item["job_id"] or not isinstance(item["item_id"], str):
        raise ValueError("audio_chunk needs string job and item identifiers")
    return {**{k: v for k, v in item.items() if k not in {
        "chunk_index", "segment_index", "gap_index", "no_transcript_index", "language",
        "_audio_queue_row", "_source_queue", "retry_count",
    }}, "item_id": item["job_id"]}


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
            except (TypeError, ValueError, OverflowError):
                raise ValueError(
                    f"Queue item for {stage}: {int_field}={item[int_field]!r} must be coercible to int"
                )
    return item
