from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any, Callable
from uuid import uuid4

import redis.asyncio as aioredis
from fastapi import HTTPException
from fastapi.params import Query as QueryParam

from sever.core.blackboard import BlackboardClient
from sever.core.contracts import CHUNK_STAGES, JOB_STAGES, SEGMENT_STAGES
from sever.core.enums import JobStatus, StageState
from sever.core.events import AuditTrailRecord
from sever.core.keys import audit_key, job_key


STAGES: list[str] = [
    "job_init",
    "metadata",
    "download",
    "audio_chunk",
    "stt",
    "translate",
    "tts",
    "qc",
    "video_clip",
    "segment_render",
    "merge",
    "publish",
]


def decode_hash(raw: dict[Any, Any]) -> dict[str, str]:
    return {
        (k.decode() if isinstance(k, bytes) else k): (v.decode() if isinstance(v, bytes) else v)
        for k, v in raw.items()
    }


def is_job_root_key(key: str) -> bool:
    return key.startswith("job:") and ":chunk:" not in key and not key.endswith(":audit")


def build_create_job_fields(
    source_url: str,
    title: str | None,
    now: str,
    *,
    download_type: str | None = None,
    render_profile_id: str | None = None,
    voice_id: str | None = None,
    target_channels: list[str] | None = None,
    upload_immediately: bool | None = None,
    series_title_reuse: bool | None = None,
) -> dict[str, str]:
    fields: dict[str, str] = {
        "status": JobStatus.PENDING.value,
        "source_url": source_url,
        "video_url": source_url,
        "title": title or "",
        "created_at": now,
        "updated_at": now,
    }
    if download_type is not None:
        fields["download_type"] = download_type
    if render_profile_id is not None:
        fields["render_profile_id"] = render_profile_id
    if voice_id is not None:
        fields["voice_id"] = voice_id
    if target_channels is not None:
        fields["target_channels"] = json.dumps(target_channels)
    if upload_immediately is not None:
        fields["upload_immediately"] = str(upload_immediately).lower()
    if series_title_reuse is not None:
        fields["series_title_reuse"] = str(series_title_reuse).lower()
    for stage in STAGES:
        fields[f"{stage}_state"] = StageState.PENDING.value
    return fields


def build_job_summary_payload(job_id: str, status: str, created_at: str, title: str | None) -> dict[str, object]:
    return {
        "job_id": job_id,
        "status": status,
        "created_at": created_at,
        "title": title,
    }


def job_summary_from_payload(payload: dict[str, object]) -> dict[str, object]:
    return dict(payload)


def job_summary_response_from_payload(payload: dict[str, object], response_model: type) -> object:
    return response_model(**job_summary_from_payload(payload))


def legacy_job_response_from_payload(payload: dict[str, object], response_model: type) -> object:
    return response_model(**payload)


def job_list_from_payload(payload: dict[str, object]) -> dict[str, object]:
    return build_job_list_response_payload(payload)


def job_list_response_from_payload(payload: dict[str, object], response_model: type) -> object:
    return response_model(**job_list_from_payload(payload))


def job_detail_from_payload(payload: dict[str, object]) -> dict[str, object]:
    return build_job_detail_response_payload(payload)


def job_detail_response_from_payload(payload: dict[str, object], response_model: type) -> object:
    return response_model(**job_detail_from_payload(payload))


def audit_record_from_payload(payload: dict[str, object]) -> dict[str, object]:
    return dict(payload)


def job_audit_records_from_payload(payloads: list[dict[str, object]]) -> list[dict[str, object]]:
    return [audit_record_from_payload(payload) for payload in payloads]


def job_audit_response_from_payloads(payloads: list[dict[str, object]], response_model: type) -> list[object]:
    return [response_model(**payload) for payload in job_audit_records_from_payload(payloads)]


def _json_list(raw: str) -> list[object]:
    try:
        value = json.loads(raw)
    except json.JSONDecodeError:
        return []
    return value if isinstance(value, list) else []


def build_pipeline_meta(data: dict[str, str]) -> dict[str, object]:
    return {
        "render_total_segments": data.get("render_total_segments", ""),
        "render_done_segments": data.get("render_done_segments", ""),
        "render_missing_count": data.get("render_missing_count", ""),
        "render_progress": data.get("render_progress", ""),
        "render_ready_for_merge": data.get("render_ready_for_merge", ""),
        "render_first_missing": data.get("render_first_missing", ""),
        "final_video_path": data.get("final_video_path", ""),
        "queued_for_upload": data.get("queued_for_upload", ""),
        "published_dirs": _json_list(data.get("published_dirs", "[]")),
    }


def build_job_detail_payload(job_id: str, data: dict[str, str]) -> dict[str, object]:
    status = data.get("status", "")
    status_lower = status.lower()
    return {
        "job_id": job_id,
        "status": status,
        "source_url": data.get("source_url", ""),
        "title": data.get("title") or None,
        "created_at": data.get("created_at", ""),
        "updated_at": data.get("updated_at", ""),
        "job_stage_states": {f"{stage}_state": data.get(f"{stage}_state", "") for stage in JOB_STAGES},
        "chunk_stage_scopes": list(CHUNK_STAGES),
        "segment_stage_scopes": list(SEGMENT_STAGES),
        "pipeline_meta": build_pipeline_meta(data),
        "capabilities": {
            "retry": status_lower not in {
                JobStatus.COMPLETED.value,
                JobStatus.CANCELLED.value,
            },
            "cancel": status_lower not in {
                JobStatus.COMPLETED.value,
                JobStatus.FAILED.value,
                JobStatus.CANCELLED.value,
            },
            "view_artifacts": False,
        },
    }


def normalize_status_filters(status_values: list[str] | None) -> list[str]:
    if isinstance(status_values, QueryParam):
        return []
    return status_values or []


def normalize_pagination_limit(limit: int) -> int:
    if isinstance(limit, QueryParam):
        return 100
    return limit


def normalize_pagination_offset(offset: int) -> int:
    if isinstance(offset, QueryParam):
        return 0
    return offset


def build_status_filter(status_values: list[str]) -> set[str]:
    return {value.strip().lower() for value in status_values if value.strip()}


def list_job_summary_payloads(
    keys_and_hashes: list[tuple[str, dict[str, str]]],
    status_filter: set[str],
) -> list[dict[str, object]]:
    items: list[dict[str, object]] = []
    for key, data in keys_and_hashes:
        job_status = data.get("status", "").lower()
        if status_filter and job_status not in status_filter:
            continue
        items.append(
            {
                "job_id": key.split(":", 1)[1],
                "status": data.get("status", ""),
                "created_at": data.get("created_at", ""),
                "title": data.get("title") or None,
            }
        )
    items.sort(key=lambda item: item["created_at"], reverse=True)
    return items


def paginate_job_summary_payloads(
    payloads: list[dict[str, object]],
    *,
    offset: int,
    limit: int,
) -> dict[str, object]:
    total = len(payloads)
    return {
        "items": payloads[offset : offset + limit],
        "total": total,
        "offset": offset,
        "limit": limit,
    }


async def create_job_payload(
    redis: aioredis.Redis,
    *,
    source_url: str,
    title: str | None,
    download_type: str | None = None,
    render_profile_id: str | None = None,
    voice_id: str | None = None,
    target_channels: list[str] | None = None,
    upload_immediately: bool | None = None,
    series_title_reuse: bool | None = None,
) -> dict[str, object]:
    """Create a new job record on the Blackboard."""
    job_id = str(uuid4())
    now = datetime.now(tz=timezone.utc).isoformat()

    blackboard = BlackboardClient(redis)
    await blackboard.create_job_record(
        job_id,
        build_create_job_fields(
            source_url,
            title,
            now,
            download_type=download_type,
            render_profile_id=render_profile_id,
            voice_id=voice_id,
            target_channels=target_channels,
            upload_immediately=upload_immediately,
            series_title_reuse=series_title_reuse,
        ),
    )
    await blackboard.enqueue_stage_item("job_init", {"job_id": job_id, "item_id": job_id})
    return build_job_summary_payload(job_id, JobStatus.PENDING.value, now, title)


async def create_legacy_job_payload(
    redis: aioredis.Redis,
    *,
    source_url: str,
    title: str | None,
) -> dict[str, object]:
    return await create_job_payload(redis, source_url=source_url, title=title)


async def build_job_list_payload(
    redis: aioredis.Redis,
    *,
    status: list[str] | None,
    limit: int,
    offset: int,
) -> dict[str, object]:
    keys_and_hashes: list[tuple[str, dict[str, str]]] = []
    cursor = 0
    while True:
        cursor, keys = await redis.scan(cursor=cursor, match="job:*", count=200)
        for raw_key in keys:
            key = raw_key.decode() if isinstance(raw_key, bytes) else raw_key
            if not is_job_root_key(key):
                continue
            raw = await redis.hgetall(key)
            if not raw:
                continue
            keys_and_hashes.append((key, decode_hash(raw)))
        if cursor == 0:
            break

    items = list_job_summary_payloads(keys_and_hashes, build_status_filter(status or []))
    return paginate_job_summary_payloads(items, offset=offset, limit=limit)


async def read_job_detail_payload(redis: aioredis.Redis, job_id: str) -> dict[str, object]:
    raw: dict = await redis.hgetall(job_key(job_id))
    if not raw:
        raise KeyError(job_id)
    return build_job_detail_payload(job_id, decode_hash(raw))


async def read_job_detail_payload_or_error(redis: aioredis.Redis, job_id: str) -> dict[str, object]:
    try:
        return await read_job_detail_payload(redis, job_id)
    except KeyError:
        raise build_missing_job_error(job_id) from None


async def cancel_job_or_error(redis: aioredis.Redis, job_id: str) -> dict[str, str]:
    from sever.api.services.actions import cancel_job

    try:
        return await cancel_job(redis, job_id=job_id)
    except KeyError:
        raise build_missing_job_error(job_id) from None


def build_legacy_job_detail_payload(payload: dict[str, object]) -> dict[str, object]:
    return {
        "job_id": payload["job_id"],
        "status": payload["status"],
        "source_url": payload["source_url"],
        "title": payload["title"],
        "created_at": payload["created_at"],
        "updated_at": payload["updated_at"],
        "job_stage_states": payload["job_stage_states"],
        "chunk_stage_scopes": payload["chunk_stage_scopes"],
        "segment_stage_scopes": payload["segment_stage_scopes"],
    }


async def read_legacy_job_detail_payload(redis: aioredis.Redis, job_id: str) -> dict[str, object]:
    return build_legacy_job_detail_payload(await read_job_detail_payload(redis, job_id))


def legacy_job_detail_response_from_payload(payload: dict[str, object], response_model: type) -> object:
    return response_model(**payload)


def build_job_list_response_payload(payload: dict[str, object]) -> dict[str, object]:
    return {
        "items": [dict(item) for item in payload["items"]],
        "total": int(payload["total"]),
        "offset": int(payload["offset"]),
        "limit": int(payload["limit"]),
    }


def build_job_detail_response_payload(payload: dict[str, object]) -> dict[str, object]:
    return dict(payload)


def build_audit_response_payload(payloads: list[dict[str, object]]) -> list[dict[str, object]]:
    return [dict(payload) for payload in payloads]


async def read_job_audit_response_payloads(
    redis: aioredis.Redis,
    job_id: str,
    *,
    on_parse_error: Callable[[str], None] | None = None,
) -> list[dict[str, object]]:
    return build_audit_response_payload(
        await read_job_audit_payloads(redis, job_id, on_parse_error=on_parse_error)
    )


def build_missing_job_detail(job_id: str) -> str:
    return f"Job {job_id!r} not found"


def build_missing_job_error(job_id: str) -> HTTPException:
    return HTTPException(status_code=404, detail=build_missing_job_detail(job_id))


def build_audit_record_payload(record: Any) -> dict[str, object]:
    return {
        "job_id": record.job_id,
        "stage": record.stage,
        "attempt": record.attempt,
        "decision": record.decision,
        "reason": record.reason,
        "actor": record.actor,
        "ts": record.ts,
        "chunk_index": record.chunk_index,
        "segment_index": record.segment_index,
    }


async def read_job_audit_payloads(
    redis: aioredis.Redis,
    job_id: str,
    *,
    on_parse_error: Callable[[str], None] | None = None,
) -> list[dict[str, object]]:
    raw_entries: list[bytes] = await redis.lrange(audit_key(job_id), 0, -1)
    records: list[dict[str, object]] = []
    for entry in raw_entries:
        text = entry.decode() if isinstance(entry, bytes) else entry
        try:
            rec = AuditTrailRecord.from_json(text)
            records.append(build_audit_record_payload(rec))
        except Exception:
            if on_parse_error is not None:
                on_parse_error(job_id)
    return records


def build_legacy_audit_record_payload(payload: dict[str, object]) -> dict[str, object]:
    return dict(payload)


async def read_legacy_job_audit_payloads(
    redis: aioredis.Redis,
    job_id: str,
    *,
    on_parse_error: Callable[[str], None] | None = None,
) -> list[dict[str, object]]:
    return [
        build_legacy_audit_record_payload(payload)
        for payload in await read_job_audit_payloads(redis, job_id, on_parse_error=on_parse_error)
    ]


def legacy_job_audit_response_from_payloads(payloads: list[dict[str, object]], response_model: type) -> list[object]:
    return [response_model(**payload) for payload in payloads]


async def update_job_payload(
    redis: aioredis.Redis,
    job_id: str,
    updates: dict[str, Any],
) -> dict[str, object]:
    """Update job metadata (title, target_channels, etc.) in Redis."""
    key = job_key(job_id)
    if not await redis.exists(key):
        raise KeyError(job_id)

    # Filter allowed fields to update
    allowed_fields = {"title", "target_channels", "voice_id", "render_profile_id"}
    fields_to_set = {}
    
    for k, v in updates.items():
        if k in allowed_fields:
            if isinstance(v, (list, dict)):
                fields_to_set[k] = json.dumps(v)
            else:
                fields_to_set[k] = str(v)
                
    if fields_to_set:
        fields_to_set["updated_at"] = datetime.now(timezone.utc).isoformat()
        await redis.hset(key, mapping=fields_to_set)
        
    data = await redis.hgetall(key)
    return build_job_detail_payload(job_id, decode_hash(data))


async def delete_job_payload(
    redis: aioredis.Redis,
    job_id: str,
) -> dict[str, str]:
    """Completely delete a job and all its related records from Redis."""
    # 1. Get all related keys (chunks, segments, audit)
    keys_to_delete = [
        job_key(job_id),
        audit_key(job_id),
    ]
    
    # Use scan to find chunks and segments
    cursor = 0
    while True:
        cursor, keys = await redis.scan(cursor=cursor, match=f"job:{job_id}:*", count=100)
        for k in keys:
            keys_to_delete.append(k.decode() if isinstance(k, bytes) else k)
        if cursor == 0:
            break
            
    if keys_to_delete:
        await redis.delete(*keys_to_delete)
        
    return {"job_id": job_id, "status": "deleted"}
