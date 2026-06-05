from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json
from typing import Any, Dict, List, Optional
from uuid import uuid4

import redis.asyncio as aioredis
from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field

from sever.api.schemas import ApiResponse, ok
from sever.core.watcher_state import WatcherStateClient
from sever.data.db import get_db

async def _get_redis() -> aioredis.Redis:
    from sever.api.app import get_redis
    return await get_redis()

router = APIRouter(prefix="/api/v2", tags=["Short Films"])

class ShortFilmCreateRequest(BaseModel):
    url: str
    name: Optional[str] = None
    render_profile_id: Optional[str] = None
    profile_id: Optional[str] = None
    voice_id: Optional[str] = None
    target_channels: List[str] = Field(default_factory=list)


async def create_short_film_source(
    redis: aioredis.Redis,
    *,
    url: str,
    name: str | None = None,
    render_profile_id: str | None = None,
    voice_id: str | None = None,
    target_channels: list[str] | None = None,
) -> dict[str, Any]:
    source_id = f"sf-{uuid4().hex[:12]}"
    now = datetime.now(timezone.utc).isoformat()
    source_name = name or f"Short Film {source_id}"

    # Run blocking SQLite call in thread to avoid blocking the async event loop.
    def _insert() -> None:
        with get_db() as conn:
            conn.execute(
                """INSERT INTO short_film_sources
                   (id, url, name, render_profile_id, voice_id, target_channels, status, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    source_id,
                    url,
                    source_name,
                    render_profile_id,
                    voice_id,
                    json.dumps(target_channels or []),
                    "pending",
                    now,
                    now,
                ),
            )
            conn.commit()

    await asyncio.to_thread(_insert)

    wsc = WatcherStateClient(redis)
    await wsc.send_command("ADD_SHORT_FILM", source_id)
    return {"id": source_id, "message": "Short film created"}

@router.post("/short-films")
async def create_short_film(
    request: ShortFilmCreateRequest,
    redis: aioredis.Redis = Depends(_get_redis),
) -> ApiResponse[Dict[str, Any]]:
    return ok(await create_short_film_source(
        redis,
        url=request.url,
        name=request.name,
        render_profile_id=request.render_profile_id or request.profile_id,
        voice_id=request.voice_id,
        target_channels=request.target_channels,
    ))

@router.get("/short-films")
async def list_short_films(redis: aioredis.Redis = Depends(_get_redis)) -> ApiResponse[List[Dict[str, Any]]]:
    with get_db() as conn:
        cur = conn.execute("SELECT * FROM short_film_sources ORDER BY created_at DESC")
        items: list[dict[str, Any]] = []
        for row in cur:
            source_id = row["id"]
            jobs = await _short_film_jobs(redis, source_id)
            items.append({
                "id": source_id,
                "url": row["url"],
                "name": row["name"],
                "render_profile_id": row["render_profile_id"],
                "voice_id": row["voice_id"],
                "target_channels": json.loads(row["target_channels"] or "[]"),
                "status": row["status"],
                "full_series_video_path": row["full_series_video_path"],
                "created_at": row["created_at"],
                "updated_at": row["updated_at"],
                "jobs": jobs,
                "progress": _progress_summary(jobs),
            })
    return ok(items)


@router.get("/short-films/{source_id}/jobs")
async def list_short_film_jobs(
    source_id: str,
    redis: aioredis.Redis = Depends(_get_redis),
) -> ApiResponse[Dict[str, Any]]:
    jobs = await _short_film_jobs(redis, source_id)
    return ok({"source_id": source_id, "jobs": jobs, "progress": _progress_summary(jobs)})

@router.delete("/short-films/{source_id}")
async def delete_short_film(source_id: str) -> ApiResponse[Dict[str, Any]]:
    with get_db() as conn:
        conn.execute("DELETE FROM short_film_sources WHERE id = ?", (source_id,))
        conn.commit()
    return ok({"id": source_id, "deleted": True})


async def _short_film_jobs(redis: aioredis.Redis, source_id: str) -> list[dict[str, Any]]:
    jobs: list[dict[str, Any]] = []
    cursor = 0
    while True:
        cursor, keys = await redis.scan(cursor, match="job:*", count=200)
        for raw_key in keys:
            key = raw_key.decode() if isinstance(raw_key, bytes) else str(raw_key)
            if ":chunk:" in key or ":segment:" in key:
                continue
            raw = await redis.hgetall(key)
            data = _decode_hash(raw)
            candidate_source = data.get("source_id") or data.get("series_key") or ""
            if candidate_source != source_id:
                continue
            jobs.append(_job_summary(data))
        if cursor == 0:
            break
    return sorted(jobs, key=lambda item: item.get("episode_number") or 0)


def _decode_hash(raw: dict[Any, Any]) -> dict[str, str]:
    decoded: dict[str, str] = {}
    for key, value in raw.items():
        text_key = key.decode() if isinstance(key, bytes) else str(key)
        text_value = value.decode() if isinstance(value, bytes) else str(value)
        decoded[text_key] = text_value
    return decoded


def _job_summary(data: dict[str, str]) -> dict[str, Any]:
    return {
        "job_id": data.get("job_id", ""),
        "episode_number": _parse_int(data.get("episode_number")),
        "title": data.get("title", ""),
        "translated_title": data.get("translated_title", ""),
        "source_url": data.get("source_url") or data.get("video_url") or "",
        "status": data.get("status", ""),
        "download_state": data.get("download_state", ""),
        "watermark_state": data.get("watermark_state", ""),
        "audio_chunk_state": data.get("audio_chunk_state", ""),
        "stt_state": data.get("stt_state", ""),
        "translate_state": data.get("translate_state", ""),
        "tts_state": data.get("tts_state", ""),
        "overlay_chunk_state": data.get("overlay_chunk_state", ""),
        "final_concat_state": data.get("final_concat_state", ""),
        "publish_state": data.get("publish_state", ""),
        "final_video_path": data.get("final_video_path", ""),
        "full_series_video_path": data.get("full_series_video_path", ""),
        "queued_for_upload": data.get("queued_for_upload", ""),
        "upload_state": data.get("upload_state", ""),
        "upload_error": data.get("upload_error", ""),
        "error_code": data.get("error_code", ""),
        "error_message": data.get("error_message", ""),
        "recovery_terminal_reason": data.get("recovery_terminal_reason", ""),
        "created_at": data.get("created_at", ""),
        "updated_at": data.get("updated_at", ""),
    }


def _progress_summary(jobs: list[dict[str, Any]]) -> dict[str, int]:
    return {
        "total": len(jobs),
        "running": sum(1 for job in jobs if job.get("status") == "running"),
        "failed": sum(1 for job in jobs if job.get("status") == "failed"),
        "interrupted": sum(1 for job in jobs if job.get("status") == "interrupted"),
        "final": sum(1 for job in jobs if job.get("final_video_path")),
        "queued_for_upload": sum(1 for job in jobs if str(job.get("queued_for_upload") or "").lower() == "true"),
        "uploaded": sum(1 for job in jobs if job.get("status") == "uploaded"),
    }


def _parse_int(raw: Any) -> int | None:
    try:
        return int(str(raw))
    except (TypeError, ValueError):
        return None
