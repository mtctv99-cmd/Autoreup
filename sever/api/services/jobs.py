from __future__ import annotations

import hashlib
import json
from collections import Counter
from datetime import datetime, timezone
from typing import Callable
from uuid import uuid4

import redis.asyncio as aioredis
from fastapi import HTTPException

from sever.core.blackboard import BlackboardClient
from sever.core.contracts import (
    CHUNK_STAGES,
    JOB_STAGES,
    PIPELINE_STAGES,
    SEGMENT_STAGES,
    seed_language_stage_states,
)
from sever.core.enums import JobStatus, StageState
from sever.core.events import AuditTrailRecord
from sever.core.keys import audit_key, chunk_key, job_key, segment_key
from sever.workers.publish_bridge import get_upload_target


ORPHAN_PRUNE_SETS = ("jobs:active", "jobs:pending", "jobs:completed", "jobs:failed")


STAGES: list[str] = PIPELINE_STAGES


def decode_hash(raw: dict[bytes | str, bytes | str]) -> dict[str, str]:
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
    series_mode: str | None = None,
    render_profile_id: str | None = None,
    voice_id: str | None = None,
    target_channels: list[str] | None = None,
    upload_immediately: bool | None = None,
    series_title_reuse: bool | None = None,
    target_languages: list[str] | None = None,
    intro_trim_seconds: float | None = None,
) -> dict[str, str]:
    fields: dict[str, str] = {
        "status": JobStatus.PENDING.value,
        "source_url": source_url,
        "video_url": source_url,
        "title": title or "",
        "created_at": now,
        "updated_at": now,
        "source_language": "zh",
        "target_languages": json.dumps(target_languages or ["vi"]),
    }
    if download_type is not None:
        fields["download_type"] = download_type
    if series_mode is not None:
        fields["series_mode"] = series_mode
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
    if intro_trim_seconds is not None and float(intro_trim_seconds) > 0:
        fields["intro_trim_seconds"] = str(float(intro_trim_seconds))
    for stage in STAGES:
        fields[f"{stage}_state"] = StageState.PENDING.value
    # Every stage the worker CAS-drives with a language-suffixed item
    # needs its {stage}_state:{lang} seeded PENDING — otherwise the
    # first CAS RUNNING (expected=PENDING on that field) misses and
    # the item is stale-skipped forever.
    seed_language_stage_states(fields, target_languages or ["vi"])
    return fields


async def prepare_iqiyi_job_fields(job_id: str, source_url: str, series_mode: str | None) -> dict[str, str]:
    """Tag the provider; metadata and media work belong to the normal workers."""
    mode = (series_mode or "episode").strip().lower()
    if mode not in {"episode", "merge"}:
        raise HTTPException(status_code=422, detail="Unsupported iQIYI series mode")
    return {
        "source_type": "iqiyi",
        "source_kind": "iqiyi",
        "source_provider": "iqiyi",
        "platform": "iqiyi",
        "series_mode": mode,
    }


def build_job_summary_payload(job_id: str, status: str, created_at: str, title: str | None) -> dict[str, object]:
    return {
        "job_id": job_id,
        "status": status,
        "created_at": created_at,
        "title": title,
    }


# --- Legacy cruft: thin dict(payload) wrappers kept for backwards compat.
#     These will be removed once all callers migrate to direct payload usage.


def job_summary_from_payload(payload: dict[str, object]) -> dict[str, object]:
    return dict(payload)


def job_summary_response_from_payload(payload: dict[str, object], response_model: type) -> object:
    return response_model(**{**job_summary_from_payload(payload), "job_ids": payload.get("job_ids", [payload["job_id"]])})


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
        "stt_state": data.get("stt_state", ""),
        "translate_state": data.get("translate_state", ""),
        "tts_state": data.get("tts_state", ""),
        "overlay_chunk_state": data.get("overlay_chunk_state", ""),
        "final_concat_state": data.get("final_concat_state", ""),
        "render_first_missing": data.get("render_first_missing", ""),
        "final_video_path": data.get("final_video_path", ""),
        "queued_for_upload": data.get("queued_for_upload", ""),
        "published_dirs": _json_list(data.get("published_dirs", "[]")),
    }


_STATE_RANK = {
    "": 0,
    StageState.PENDING.value: 1,
    StageState.RETRY_SCHEDULED.value: 2,
    StageState.RUNNING.value: 3,
    StageState.DONE.value: 4,
    StageState.FAILED.value: 5,
}


def _rollup_states(states: list[str]) -> str:
    values = [state for state in states if state]
    if not values:
        return ""
    if any(state == StageState.FAILED.value for state in values):
        return StageState.FAILED.value
    if any(state == StageState.RUNNING.value for state in values):
        return StageState.RUNNING.value
    if any(state == StageState.RETRY_SCHEDULED.value for state in values):
        return StageState.RETRY_SCHEDULED.value
    if all(state == StageState.DONE.value for state in values):
        return StageState.DONE.value
    if any(state == StageState.DONE.value for state in values):
        return StageState.RUNNING.value
    return max(values, key=lambda state: _STATE_RANK.get(state, 0))


async def hydrate_scoped_stage_rollups(redis: aioredis.Redis, job_id: str, data: dict[str, str]) -> dict[str, str]:
    result = dict(data)
    total_chunks_raw = result.get("num_chunks") or result.get("total_chunks") or "0"
    try:
        total_chunks = int(total_chunks_raw)
    except ValueError:
        total_chunks = 0

    # Batch-read all chunk hashes and segment hashes via pipeline
    chunk_hashes: list[tuple[int, dict[str, str]]] = []
    segment_keys_collected: list[str] = []

    if total_chunks > 0:
        async with redis.pipeline(transaction=False) as pipe:
            for chunk_index in range(total_chunks):
                pipe.hgetall(chunk_key(job_id, chunk_index))
            chunk_results = await pipe.execute()

        for chunk_index, raw_chunk in enumerate(chunk_results):
            decoded = decode_hash(raw_chunk) if raw_chunk else {}
            chunk_hashes.append((chunk_index, decoded))
            if decoded:
                try:
                    chunk_segments = int(decoded.get("total_segments") or 0)
                except ValueError:
                    chunk_segments = 0
                for segment_index in range(chunk_segments):
                    segment_keys_collected.append(segment_key(job_id, chunk_index, segment_index))
    else:
        chunk_hashes = []

    # Batch-read all segment hashes
    segment_raws: dict[str, dict[str, str]] = {}
    if segment_keys_collected:
        async with redis.pipeline(transaction=False) as pipe:
            for sk in segment_keys_collected:
                pipe.hgetall(sk)
            segment_results = await pipe.execute()
        for sk, raw_seg in zip(segment_keys_collected, segment_results):
            segment_raws[sk] = decode_hash(raw_seg) if raw_seg else {}

    if chunk_hashes:
        result["stt_state"] = _rollup_states([chunk.get("stt_state", StageState.PENDING.value) for _, chunk in chunk_hashes])
        result["translate_state"] = _rollup_states([chunk.get("translate_state", StageState.PENDING.value) for _, chunk in chunk_hashes])
        result["overlay_chunk_state"] = _rollup_states([chunk.get("overlay_chunk_state", StageState.PENDING.value) for _, chunk in chunk_hashes])

    segment_states: list[str] = []
    total_segments = 0
    done_segments = 0
    first_missing = ""
    for chunk_index, chunk in chunk_hashes:
        if not chunk:
            if not first_missing:
                first_missing = f"chunk:{chunk_index}"
            continue
        try:
            chunk_segments = int(chunk.get("total_segments") or 0)
        except ValueError:
            chunk_segments = 0
        total_segments += chunk_segments
        for segment_index in range(chunk_segments):
            sk = segment_key(job_id, chunk_index, segment_index)
            segment = segment_raws.get(sk, {})
            if not segment:
                segment_states.append("")
                if not first_missing:
                    first_missing = f"chunk:{chunk_index}:segment:{segment_index}"
                continue
            state = segment.get("tts_state", "")
            segment_states.append(state)
            if state == StageState.DONE.value:
                done_segments += 1
            elif not first_missing:
                first_missing = f"chunk:{chunk_index}:segment:{segment_index}:tts_state"

    if segment_states:
        result["tts_state"] = _rollup_states(segment_states)
    if total_segments:
        result["render_total_segments"] = str(total_segments)
        result["render_done_segments"] = str(done_segments)
        result["render_missing_count"] = str(max(total_segments - done_segments, 0))
        result["render_progress"] = f"{done_segments / total_segments * 100:.2f}"
        result["render_first_missing"] = first_missing

    return result


def build_job_detail_payload(job_id: str, data: dict[str, str]) -> dict[str, object]:
    status = data.get("status", "")
    status_lower = status.lower()
    return {
        "job_id": job_id,
        "status": status,
        "source_url": data.get("source_url", ""),
        "title": data.get("translated_title") or data.get("title") or None,
        "original_title": data.get("title") or None,
        "translated_title": data.get("translated_title") or None,
        "created_at": data.get("created_at", ""),
        "updated_at": data.get("updated_at", ""),
        "job_stage_states": {f"{stage}_state": data.get(f"{stage}_state", "") for stage in JOB_STAGES},
        "chunk_stage_scopes": list(CHUNK_STAGES),
        "segment_stage_scopes": list(SEGMENT_STAGES),
        "pipeline_meta": build_pipeline_meta(data),
        "recovery": {
            "active": data.get("queue_state", "none"),
            "terminal": data.get("recovery_terminal") == "true",
            "terminal_stage": data.get("recovery_terminal_stage") or None,
            "terminal_reason": data.get("recovery_terminal_reason") or None,
            "deferred": data.get("recovery_deferred") == "true",
            "deferred_stage": data.get("recovery_deferred_stage") or None,
            "deferred_reason": data.get("recovery_deferred_reason") or None,
            "retry_count": int(data.get("retry_count", "0")),
        },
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
    if not isinstance(status_values, list):
        return []
    return status_values or []


def normalize_pagination_limit(limit: int) -> int:
    if not isinstance(limit, int):
        return 100
    return min(limit, 1000)


def normalize_pagination_offset(offset: int) -> int:
    if not isinstance(offset, int):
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
                "title": data.get("translated_title") or data.get("title") or None,
                "original_title": data.get("title") or None,
                "translated_title": data.get("translated_title") or None,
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


async def _resolve_target_languages(redis, target_channels: list[str] | None) -> list[str]:
    if not target_channels:
        return ["vi"]
    languages: set[str] = set()
    for cid in target_channels:
        try:
            target = await get_upload_target(cid)
            if target:
                languages.add(str(target.get("language") or "vi").lower())
        except Exception:
            languages.add("vi")
    return sorted(languages) if languages else ["vi"]


async def _resolve_voice_for_channels(redis, target_channels: list[str] | None) -> str | None:
    """Resolve a voice_id from the first channel profile that has one."""
    if not target_channels:
        return None
    for cid in target_channels:
        try:
            target = await get_upload_target(cid)
            if target and target.get("voice_id"):
                return str(target["voice_id"])
        except Exception:
            continue
    return None


async def _resolve_render_config_for_channels(redis, target_channels: list[str] | None) -> str | None:
    """Resolve a render_profile_id from the first channel profile that has one.

    Render profiles are deprecated; channels (browser_profiles) carry the render
    config directly. Returns None when no channel/profile sets one, so jobs fall
    back to pipeline defaults rather than crashing on a missing table.
    """
    if target_channels:
        for cid in target_channels:
            try:
                target = await get_upload_target(cid)
                if target and target.get("render_profile_id"):
                    return str(target["render_profile_id"])
            except Exception:
                continue
    return None


async def _create_single_job_payload(
    redis: aioredis.Redis,
    *,
    source_url: str,
    title: str | None,
    download_type: str | None = None,
    series_mode: str | None = None,
    render_profile_id: str | None = None,
    voice_id: str | None = None,
    target_channels: list[str] | None = None,
    upload_immediately: bool | None = None,
    series_title_reuse: bool | None = None,
    intro_trim_seconds: float | None = None,
    subtitle_policy: str = "keep",
    job_id: str,
    policy_job_ids: list[str],
    policy_target_channels: list[str],
) -> dict[str, object]:
    """Create or recover one already-reserved manual policy lane."""
    now = datetime.now(tz=timezone.utc).isoformat()
    blackboard = BlackboardClient(redis)
    existing = await blackboard.get_job_fields(job_id)
    if existing:
        if (existing.get("source_url") or existing.get("video_url")) != source_url.strip():
            raise ValueError("Reserved manual job ID belongs to a different source")
        if existing.get("subtitle_policy") != subtitle_policy or set(
            json.loads(existing.get("target_channels") or "[]")
        ) != set(target_channels or []):
            raise ValueError("Reserved manual job has different destinations or subtitle policy")
        if existing.get("api_policy_group_reserved") == "true":
            # Pair identity is metadata only; never rewrite workflow state or
            # configuration on a record that may already have been consumed.
            if existing.get("policy_job_ids") != json.dumps(policy_job_ids):
                await blackboard.set_job_fields(job_id, {"policy_job_ids": json.dumps(policy_job_ids)})
            if existing.get("policy_target_channels") != json.dumps(policy_target_channels):
                await blackboard.set_job_fields(job_id, {
                    "policy_target_channels": json.dumps(policy_target_channels)
                })
            from sever.services.watcher_job_queue import enqueue_job_init_once

            await enqueue_job_init_once(redis, job_id)
        status = existing.get("status") or JobStatus.PENDING.value
        return build_job_summary_payload(job_id, status, now, title)

    target_languages = await _resolve_target_languages(redis, target_channels)
    if not voice_id:
        voice_id = await _resolve_voice_for_channels(redis, target_channels)
    if not render_profile_id:
        render_profile_id = await _resolve_render_config_for_channels(redis, target_channels)

    fields = build_create_job_fields(
        source_url,
        title,
        now,
        download_type=download_type,
        series_mode=series_mode,
        render_profile_id=render_profile_id,
        voice_id=voice_id,
        target_channels=target_channels,
        upload_immediately=upload_immediately,
        series_title_reuse=series_title_reuse,
        target_languages=target_languages,
        intro_trim_seconds=intro_trim_seconds,
    )
    fields.update(
        subtitle_policy=subtitle_policy,
        policy_job_ids=json.dumps(policy_job_ids),
        policy_target_channels=json.dumps(policy_target_channels),
        api_policy_group_reserved="true",
    )
    from sever.services.iqiyi_source_service import IqiyiSourceService

    if IqiyiSourceService.is_iqiyi_url(source_url):
        fields.update(await prepare_iqiyi_job_fields(job_id, source_url, series_mode))

    from sever.config.runtime_settings import get_render_config, snapshot_workflow_mode
    snapshot_workflow_mode(fields, await get_render_config(str(fields.get("render_profile_id") or "0")))
    created = await blackboard.create_job_record(job_id, fields, if_absent=True)
    if not created:
        # Another API request won the hash creation. Read its record and leave
        # every field intact; the next retry path fills only pair metadata.
        return await _create_single_job_payload(
            redis,
            source_url=source_url,
            title=title,
            download_type=download_type,
            series_mode=series_mode,
            render_profile_id=render_profile_id,
            voice_id=voice_id,
            target_channels=target_channels,
            upload_immediately=upload_immediately,
            series_title_reuse=series_title_reuse,
            intro_trim_seconds=intro_trim_seconds,
            subtitle_policy=subtitle_policy,
            job_id=job_id,
            policy_job_ids=policy_job_ids,
            policy_target_channels=policy_target_channels,
        )

    from sever.services.watcher_job_queue import enqueue_job_init_once

    await enqueue_job_init_once(redis, job_id)

    record = AuditTrailRecord(
        job_id=job_id,
        stage="job_init",
        attempt=0,
        decision="created",
        reason=f"Job created via API: source_url={source_url[:100]}",
        actor="api_create",
        ts=now,
    )
    await blackboard.append_audit_record(record)
    return build_job_summary_payload(job_id, JobStatus.PENDING.value, now, title)


async def create_job_payload(redis, *, source_url, title, target_channels=None, **kwargs):
    from sever.services.subtitle_policy import resolve_subtitle_policy_groups
    groups = await resolve_subtitle_policy_groups(redis, target_channels)
    # Refuse a legacy active source before creating either member of a pair.
    url_hash = hashlib.sha256(source_url.strip().encode("utf-8")).hexdigest()[:16]
    legacy_id = await redis.get(f"job:active_source:{url_hash}")
    if legacy_id:
        legacy_id = legacy_id.decode() if isinstance(legacy_id, bytes) else str(legacy_id)
        if await BlackboardClient(redis).job_is_active(legacy_id):
            raise ValueError("An active legacy job already exists for this source")
    groups = sorted(
        ((policy, list(dict.fromkeys(map(str, channels)))) for policy, channels in groups),
        key=lambda item: item[0],
    )
    all_channels = list(dict.fromkeys(map(str, target_channels or [])))
    canonical_policy_targets = json.dumps(sorted(all_channels), separators=(",", ":"))
    source_digest = hashlib.sha256(source_url.strip().encode("utf-8")).hexdigest()[:16]
    reservation_keys = [
        f"job:api_manual_policy_lane:{source_digest}:{policy}" for policy, _ in groups
    ]
    active_alias_keys = [
        f"job:active_source:{source_digest}:{policy}" for policy, _ in groups
    ]
    from sever.services.watcher_job_queue import reserve_policy_lane_ids

    candidate_ids = [str(uuid4()) for _ in groups]
    job_ids = await reserve_policy_lane_ids(
        redis,
        reservation_keys,
        active_alias_keys,
        candidate_ids,
        [canonical_policy_targets] * len(groups),
        ttl_seconds=86400,
        reservation_ttl_seconds=86400,
    )
    results = []
    for (policy, channels), job_id in zip(groups, job_ids):
        results.append(await _create_single_job_payload(
            redis,
            source_url=source_url,
            title=title,
            target_channels=channels,
            subtitle_policy=policy,
            job_id=job_id,
            policy_job_ids=job_ids,
            policy_target_channels=all_channels,
            **kwargs,
        ))
    result = dict(results[0])
    result["job_ids"] = [entry["job_id"] for entry in results]
    return result


async def create_legacy_job_payload(
    redis: aioredis.Redis,
    *,
    source_url: str,
    title: str | None,
) -> dict[str, object]:
    return await create_job_payload(
        redis,
        source_url=source_url,
        title=title,
    )


async def _read_job_roots(redis: aioredis.Redis, *, active_only: bool = False) -> list[tuple[str, dict[str, str]]]:
    from sever.core.keys import active_jobs_key, all_jobs_key

    raw_members = await redis.smembers(active_jobs_key() if active_only else all_jobs_key())

    # Fallback to jobs:active if jobs:all is empty
    if not raw_members:
        raw_members = await redis.smembers(active_jobs_key())

    # If both sets are empty (e.g. unit tests or legacy data), fallback to scan
    if not raw_members:
        job_ids = []
        cursor = 0
        while True:
            cursor, keys = await redis.scan(cursor=cursor, match="job:*", count=200)
            for raw_key in keys:
                key = raw_key.decode() if isinstance(raw_key, bytes) else raw_key
                if is_job_root_key(key):
                    job_ids.append(key.split(":", 1)[1])
            if cursor == 0:
                break
    else:
        job_ids = [m.decode() if isinstance(m, bytes) else str(m) for m in raw_members]

    # Pipeline fetch all job root hashes in a single round-trip
    if job_ids:
        pipe = redis.pipeline()
        for jid in job_ids:
            pipe.hgetall(job_key(jid))
        raw_hashes = await pipe.execute()
        keys_and_hashes = [
            (job_key(jid), decode_hash(raw))
            for jid, raw in zip(job_ids, raw_hashes)
            if raw
        ]
    else:
        keys_and_hashes = []

    return keys_and_hashes


async def build_job_counts_payload(redis: aioredis.Redis) -> dict[str, object]:
    jobs = await _read_job_roots(redis)
    by_status = Counter(data.get("status", "").lower() or "unknown" for _, data in jobs)
    return {"total": len(jobs), "by_status": dict(by_status)}


async def build_job_list_payload(
    redis: aioredis.Redis,
    *,
    status: list[str] | None,
    limit: int,
    offset: int,
) -> dict[str, object]:
    status_filter_set = build_status_filter(status or [])
    active_subset = {"pending", "running", "downloading", "processing"}
    keys_and_hashes = await _read_job_roots(
        redis, active_only=bool(status_filter_set and status_filter_set.issubset(active_subset)),
    )
    items = list_job_summary_payloads(keys_and_hashes, status_filter_set)
    return paginate_job_summary_payloads(items, offset=offset, limit=limit)


async def read_job_detail_payload(redis: aioredis.Redis, job_id: str) -> dict[str, object]:
    raw: dict = await redis.hgetall(job_key(job_id))
    if not raw:
        raise KeyError(job_id)
    data = await hydrate_scoped_stage_rollups(redis, job_id, decode_hash(raw))
    return build_job_detail_payload(job_id, data)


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


def build_audit_record_payload(record: AuditTrailRecord) -> dict[str, object]:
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
    updates: dict[str, object],
) -> dict[str, object]:
    """Update job metadata (title, target_channels, etc.) in Redis."""
    blackboard = BlackboardClient(redis)

    # Check if job exists
    job_data = await blackboard.get_job_fields(job_id)
    if not job_data:
        raise KeyError(job_id)

    # Filter allowed fields to update with type validation
    allowed_fields = {"title", "target_channels", "voice_id"}
    fields_to_set = {}

    for k, v in updates.items():
        if k not in allowed_fields:
            continue
        if k == "title" and not isinstance(v, str):
            raise ValueError(f"Field '{k}' must be a string")
        if k == "target_channels":
            if not isinstance(v, list):
                raise ValueError(f"Field '{k}' must be a list")
            target_langs = await _resolve_target_languages(redis, v)
            fields_to_set["target_languages"] = json.dumps(target_langs)
            fields_to_set[k] = json.dumps(v)
            continue
        if k == "voice_id" and v is not None and not isinstance(v, str):
            raise ValueError(f"Field '{k}' must be a string or null")
        if isinstance(v, (list, dict)):
            fields_to_set[k] = json.dumps(v)
        else:
            fields_to_set[k] = str(v)

    if fields_to_set:
        fields_to_set["updated_at"] = datetime.now(timezone.utc).isoformat()
        await blackboard.set_job_fields(job_id, fields_to_set)

    data = await blackboard.get_job_fields(job_id)
    return build_job_detail_payload(job_id, data)


async def delete_job_payload(
    redis: aioredis.Redis,
    job_id: str,
) -> dict[str, str]:
    """Completely delete a job and all its related records from Redis."""
    blackboard = BlackboardClient(redis)
    await blackboard.delete_job_cascade(job_id)
    return {"job_id": job_id, "status": "deleted"}


def _decode_text(value: bytes | str) -> str:
    return value.decode() if isinstance(value, bytes) else str(value)


async def _scan_keys(redis: aioredis.Redis, pattern: str) -> list[str]:
    keys: list[str] = []
    cursor = 0
    while True:
        cursor, batch = await redis.scan(cursor=cursor, match=pattern, count=200)
        keys.extend(_decode_text(key) for key in batch)
        if cursor == 0:
            break
    return sorted(set(keys))


def _queue_item_belongs_to_job(item: str, job_id: str) -> bool:
    try:
        payload = json.loads(item)
    except json.JSONDecodeError:
        return False
    return isinstance(payload, dict) and str(payload.get("job_id", "")) == job_id


async def _inspect_queue_payloads(redis: aioredis.Redis, job_id: str) -> dict[str, int]:
    queue_payloads: dict[str, int] = {}
    for queue in await _scan_keys(redis, "queue:*"):
        items = [_decode_text(item) for item in await redis.lrange(queue, 0, -1)]
        count = sum(1 for item in items if _queue_item_belongs_to_job(item, job_id))
        if count:
            queue_payloads[queue] = count
    return queue_payloads


async def _remove_queue_payloads(redis: aioredis.Redis, job_id: str) -> dict[str, int]:
    removed: dict[str, int] = {}
    for queue in await _scan_keys(redis, "queue:*"):
        items = [_decode_text(item) for item in await redis.lrange(queue, 0, -1)]
        stale_items = [item for item in items if _queue_item_belongs_to_job(item, job_id)]
        for item in stale_items:
            await redis.lrem(queue, 0, item)
        if stale_items:
            removed[queue] = len(stale_items)
    return removed


async def inspect_orphan_job_payload(redis: aioredis.Redis, job_id: str) -> dict[str, object]:
    blackboard = BlackboardClient(redis)
    if await blackboard.job_is_authoritative(job_id):
        raise HTTPException(status_code=409, detail=f"Job {job_id!r} is still authoritative")

    root_keys = [key for key in (job_key(job_id), audit_key(job_id)) if await redis.exists(key)]
    keys = sorted(
        set(
            root_keys
            + await _scan_keys(redis, f"job:{job_id}:*")
            + await _scan_keys(redis, f"inflight:*{job_id}*")
            + await _scan_keys(redis, f"recovery_lock:*{job_id}*")
        )
    )
    queue_payloads = await _inspect_queue_payloads(redis, job_id)
    return {
        "job_id": job_id,
        "dry_run": True,
        "blocked": False,
        "keys": keys,
        "key_count": len(keys),
        "queue_payloads": queue_payloads,
        "queue_payload_count": sum(queue_payloads.values()),
    }


async def prune_orphan_job_payload(redis: aioredis.Redis, job_id: str, *, dry_run: bool = True) -> dict[str, object]:
    report = await inspect_orphan_job_payload(redis, job_id)
    report["dry_run"] = dry_run
    if dry_run:
        return report

    keys = [str(key) for key in report["keys"]]
    deleted_keys = await redis.delete(*keys) if keys else 0
    removed_queue_payloads = await _remove_queue_payloads(redis, job_id)
    removed_sets: dict[str, int] = {}
    for set_key in ORPHAN_PRUNE_SETS:
        removed = await redis.srem(set_key, job_id)
        if removed:
            removed_sets[set_key] = int(removed)

    return {
        **report,
        "dry_run": False,
        "deleted_key_count": int(deleted_keys),
        "removed_queue_payloads": removed_queue_payloads,
        "removed_queue_payload_count": sum(removed_queue_payloads.values()),
        "removed_sets": removed_sets,
    }


async def edit_segment_payload(redis, job_id: str, chunk_index: int, segment_index: int, body: dict) -> dict:
    """Apply optimistic operator edit, retaining old values and all artifacts."""
    from sever.core.blackboard import BlackboardClient
    from sever.core.contracts import normalize_target_languages
    bb = BlackboardClient(redis)
    language = str(body.get("language", "vi"))
    fields = body.get("fields")
    revision = body.get("expected_revision")
    if not isinstance(fields, dict) or not isinstance(revision, int) or revision < 0:
        raise HTTPException(status_code=422, detail="fields and nonnegative expected_revision are required")
    for name, value in fields.items():
        if name in {"text", "src_text", "translated"} and not isinstance(value, str):
            raise HTTPException(status_code=422, detail="text edits must be strings")
        if name in {"start_ms", "end_ms"}:
            import math
            try:
                valid = math.isfinite(float(value)) and float(value) >= 0
            except (ValueError, TypeError):
                valid = False
            if not valid:
                raise HTTPException(status_code=422, detail="timing must be finite and nonnegative")
    job = await bb.get_job_fields(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="job not found")
    languages = normalize_target_languages(job)
    if language not in languages:
        raise HTTPException(status_code=422, detail="language is not a target of this job")
    if not await bb.get_segment_fields(job_id, chunk_index, segment_index):
        raise HTTPException(status_code=404, detail="segment not found")
    existing = await bb.get_segment_fields(job_id, chunk_index, segment_index)
    if set(fields) & {"start_ms", "end_ms"}:
        start = float(fields.get("start_ms", existing.get("start_ms", float(existing.get("start", 0)) * 1000)))
        end = float(fields.get("end_ms", existing.get("end_ms", float(existing.get("end", 0)) * 1000)))
        if end <= start:
            raise HTTPException(status_code=422, detail="segment end must be after start")
    try:
        new_revision = await bb.edit_segment(job_id, chunk_index, segment_index, fields,
                                             expected_revision=revision, language=language)
    except ValueError as exc:
        raise HTTPException(status_code=409 if "revision conflict" in str(exc) else 422, detail=str(exc)) from exc
    # Durable pending states above also let recovery resume if admission fails.
    source = bool(set(fields) & {"text", "src_text"})
    if source:
        await bb.enqueue_stage_item("translate", {"job_id": job_id, "item_id": f"{job_id}:translate", "language": "vi"})
    else:
        for ci in range(int(job.get("num_chunks") or 1)):
            chunk = await bb.get_chunk_fields(job_id, ci)
            for lang in languages:
                if "translated" in fields:
                    for si in range(int(chunk.get("total_segments") or 0)):
                        await bb.enqueue_stage_item("tts", {"job_id": job_id, "chunk_index": ci, "segment_index": si,
                            "language": lang, "item_id": f"{job_id}:chunk:{ci}:segment:{si}:{lang}"})
                else:
                    await bb.enqueue_stage_item("overlay_chunk", {"job_id": job_id, "chunk_index": ci,
                        "language": lang, "item_id": f"{job_id}:chunk:{ci}:{lang}"})
    return {"job_id": job_id, "edit_revision": new_revision}
