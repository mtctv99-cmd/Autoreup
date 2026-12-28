from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json
import re
from typing import Any, Dict, List, Optional
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import redis.asyncio as aioredis
from fastapi import APIRouter, Depends, HTTPException, Path
from pydantic import AnyUrl, BaseModel, Field

from sever.api.schemas import ApiResponse, ok
from sever.core.keys import watcher_source_jobs_key
from sever.core.watcher_state import WatcherStateClient
from sever.data.db import get_db

async def _get_redis() -> aioredis.Redis:
    from sever.api.app import get_redis
    return await get_redis()

router = APIRouter(prefix="/api/v2", tags=["Short Films"])

class ShortFilmCreateRequest(BaseModel):
    url: AnyUrl | None = None
    urls: list[str] | None = Field(default=None, min_length=1, max_length=1000)
    name: Optional[str] = None
    profile_id: Optional[str] = None
    voice_id: Optional[str] = None
    target_channels: List[str] = Field(default_factory=list)
    excluded_episodes: List[int] = Field(default_factory=list, description="Danh sách số tập muốn bỏ (ví dụ [4] để bỏ Tập 4 quảng cáo)")
    intro_trim_seconds: float = Field(default=0.0, ge=0, allow_inf_nan=False, description="Số giây đầu video cần cắt bỏ (ví dụ 35s để cắt intro)")


def _manual_episode_items(urls: list[str]) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    seen: dict[str, int] = {}
    for line, value in enumerate(urls, 1):
        url = value.strip()
        if not url:
            continue
        try:
            parsed = urlsplit(url)
            video = re.fullmatch(r"/video/(BV[A-Za-z0-9]{10})/?", parsed.path)
            query = parse_qs(parsed.query, keep_blank_values=True)
            pages = query.get("p", []) + query.get("page", [])
            if (
                len(url) > 4096 or any(ch.isspace() or ord(ch) < 32 for ch in url)
                or parsed.scheme not in {"http", "https"}
                or parsed.netloc.lower() not in {"bilibili.com", "www.bilibili.com", "m.bilibili.com"}
                or not video
                or (pages and (len(pages) != 1 or not re.fullmatch(r"[0-9]{1,9}", pages[0])))
            ):
                raise ValueError
            page = int(pages[0]) if pages else 1
            if page < 1:
                raise ValueError
        except ValueError:
            raise HTTPException(status_code=422, detail=f"Dòng {line}: link video Bilibili không hợp lệ (cần link /video/BV…).") from None
        bvid = video[1]
        identity = f"{bvid}:p{page}"
        if identity in seen:
            raise HTTPException(status_code=422, detail=f"Dòng {line}: trùng dòng {seen[identity]}.")
        seen[identity] = line
        items.append({
            "url": f"https://www.bilibili.com/video/{bvid}" + (f"?p={page}" if pages else ""),
            "bvid": bvid,
            "identity": identity,
            "episode": len(items) + 1,
            "order_index": len(items),
            "watcher_status": "queued",
        })
    if not items:
        raise HTTPException(status_code=422, detail="Nhập ít nhất một link video Bilibili.")
    return items


async def create_short_film_source(
    redis: aioredis.Redis,
    *,
    url: str,
    name: str | None = None,
    voice_id: str | None = None,
    target_channels: list[str] | None = None,
    excluded_episodes: list[int] | None = None,
    intro_trim_seconds: float = 0.0,
    manual_episodes: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    source_id = f"sf-{uuid4().hex[:12]}"
    now = datetime.now(timezone.utc).isoformat()
    raw_name = re.sub(r"<[^>]+>", "", name).strip() if name else ""
    source_name = raw_name or f"Short Film {source_id}"

    # Run blocking SQLite call in thread to avoid blocking the async event loop.
    def _insert() -> None:
        with get_db() as conn:
            conn.execute(
                """INSERT INTO short_film_sources
                   (id, url, name, voice_id, target_channels, excluded_episodes, intro_trim_seconds, manual_episodes, status, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    source_id,
                    str(url),
                    source_name,
                    voice_id,
                    json.dumps(target_channels or []),
                    json.dumps(excluded_episodes or []),
                    float(intro_trim_seconds or 0.0),
                    json.dumps(manual_episodes) if manual_episodes is not None else None,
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
    from sever.api.routes.api import _validate_source_url

    if (request.url is None) == (request.urls is None):
        raise HTTPException(status_code=422, detail="Chọn một chế độ: quét nguồn hoặc nhập danh sách tập.")
    manual_episodes = _manual_episode_items(request.urls) if request.urls is not None else None
    url = manual_episodes[0]["url"] if manual_episodes else str(request.url)
    await _validate_source_url(url)
    return ok(await create_short_film_source(
        redis,
        url=url,
        manual_episodes=manual_episodes,
        name=request.name,
        voice_id=request.voice_id,
        target_channels=request.target_channels,
        excluded_episodes=request.excluded_episodes,
        intro_trim_seconds=request.intro_trim_seconds,
    ))

@router.get("/short-films")
async def list_short_films(redis: aioredis.Redis = Depends(_get_redis)) -> ApiResponse[List[Dict[str, Any]]]:
    def _query():
        with get_db() as conn:
            cur = conn.execute("SELECT * FROM short_film_sources ORDER BY created_at DESC")
            return [dict(row) for row in cur]
    rows = await asyncio.to_thread(_query)
    items: list[dict[str, Any]] = []
    for row in rows:
        source_id = row["id"]
        jobs = await _short_film_jobs(redis, source_id)
        items.append({
            "id": source_id,
            "url": row["url"],
            "name": row["name"],
            "voice_id": row["voice_id"],
            "target_channels": json.loads(row["target_channels"] or "[]"),
            "intro_trim_seconds": float(row.get("intro_trim_seconds") or 0.0) if "intro_trim_seconds" in row.keys() else 0.0,
            "status": row["status"],
            "full_series_video_paths": json.loads(row["full_series_video_path"]) if row.get("full_series_video_path") and row["full_series_video_path"].startswith("{") else {"vi": row["full_series_video_path"]} if row.get("full_series_video_path") else {},
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "jobs": jobs,
            "progress": _progress_summary(jobs),
        })
    return ok(items)


@router.get("/short-films/{source_id}/jobs")
async def list_short_film_jobs(
    source_id: str = Path(pattern=r"^[a-zA-Z0-9_-]+$", max_length=128),
    redis: aioredis.Redis = Depends(_get_redis),
) -> ApiResponse[Dict[str, Any]]:
    jobs = await _short_film_jobs(redis, source_id)
    return ok({"source_id": source_id, "jobs": jobs, "progress": _progress_summary(jobs)})

@router.delete("/short-films/{source_id}")
async def delete_short_film(
    source_id: str = Path(pattern=r"^[a-zA-Z0-9_-]+$", max_length=128),
) -> ApiResponse[Dict[str, Any]]:
    def _delete():
        with get_db() as conn:
            conn.execute("DELETE FROM short_film_sources WHERE id = ?", (source_id,))
            conn.commit()
    await asyncio.to_thread(_delete)
    return ok({"id": source_id, "deleted": True})


@router.delete("/short-films/{source_id}/queue/{episode}")
async def delete_short_film_episode(
    source_id: str = Path(pattern=r"^[a-zA-Z0-9_-]+$", max_length=128),
    episode: int = Path(ge=1, le=1000),
    redis: aioredis.Redis = Depends(_get_redis),
) -> ApiResponse[Dict[str, Any]]:
    """Xóa 1 tập lẻ trong queue (ví dụ bỏ Tập 4 quảng cáo) trước khi drip."""
    def _is_manual() -> bool:
        with get_db() as conn:
            row = conn.execute("SELECT manual_episodes FROM short_film_sources WHERE id = ?", (source_id,)).fetchone()
            return row is not None and row["manual_episodes"] is not None

    if await asyncio.to_thread(_is_manual):
        raise HTTPException(status_code=409, detail="Không thể đổi danh sách tập đã tạo bằng link nhập tay.")
    from sever.workers.watcher_worker import decode_watcher_video_item, encode_watcher_video_item
    queue_key = f"source:shortfilm:{source_id}:queue"
    seen_key = f"source:shortfilm:{source_id}:seen"
    raw_items = await redis.lrange(queue_key, 0, -1)
    kept: list[str] = []
    removed = 0
    for raw in raw_items:
        item = decode_watcher_video_item(raw)
        ep = int(item.get("episode") or 0)
        if ep == episode:
            removed += 1
            # also remove from seen to allow re-scan if needed
            ident = str(item.get("identity") or item.get("bvid") or "")
            if ident:
                await redis.srem(seen_key, ident)
            continue
        kept.append(raw.decode() if isinstance(raw, bytes) else str(raw))
    if removed == 0:
        return ok({"id": source_id, "episode": episode, "removed": 0, "message": "Episode not found in queue"})
    from sever.core.watcher_state import WatcherStateClient
    wsc = WatcherStateClient(redis)
    await wsc.rewrite_queue(queue_key, kept)
    # Persist excluded_episodes to DB for future scans
    def _update_excluded():
        with get_db() as conn:
            row = conn.execute("SELECT excluded_episodes FROM short_film_sources WHERE id=?", (source_id,)).fetchone()
            excluded = []
            if row and row["excluded_episodes"]:
                try:
                    excluded = json.loads(row["excluded_episodes"])
                except Exception:
                    excluded = []
            if episode not in excluded:
                excluded.append(episode)
                conn.execute("UPDATE short_film_sources SET excluded_episodes=?, updated_at=? WHERE id=?",
                             (json.dumps(sorted(excluded)), datetime.now(timezone.utc).isoformat(), source_id))
                conn.commit()
    await asyncio.to_thread(_update_excluded)
    return ok({"id": source_id, "episode": episode, "removed": removed})


async def _short_film_jobs(redis: aioredis.Redis, source_id: str) -> list[dict[str, Any]]:
    jobs: list[dict[str, Any]] = []
    jobs_key = watcher_source_jobs_key(source_id)
    job_ids_raw = await redis.smembers(jobs_key)

    # Lazy backfill if index missing
    if not job_ids_raw:
        await _backfill_source_job_index(redis, source_id, jobs_key)
        job_ids_raw = await redis.smembers(jobs_key)

    for raw_job_id in job_ids_raw:
        job_id = raw_job_id.decode() if isinstance(raw_job_id, bytes) else str(raw_job_id)
        raw = await redis.hgetall(f"job:{job_id}")
        if not raw:
            # Stale index entry — clean up
            await redis.srem(jobs_key, job_id)
            continue
        data = _decode_hash(raw)
        candidate_source = data.get("source_id") or data.get("series_key") or ""
        if candidate_source != source_id:
            continue
        jobs.append(_job_summary(data))
    return sorted(jobs, key=lambda item: item.get("episode_number") or 0)


async def _backfill_source_job_index(redis: aioredis.Redis, source_id: str, jobs_key: str) -> None:
    """One-time backfill: scan job:* for this source and seed the secondary index.
    Stores bare job IDs (without 'job:' prefix) to match convention used by watcher_worker."""
    cursor = 0
    while True:
        cursor, keys = await redis.scan(cursor, match="job:*", count=100)
        for raw_key in keys:
            raw = raw_key.decode() if isinstance(raw_key, bytes) else str(raw_key)
            if ":" in raw[4:] or await redis.type(raw) != b"hash":
                continue
            data = await redis.hgetall(raw)
            job = {
                (k.decode() if isinstance(k, bytes) else k): (v.decode() if isinstance(v, bytes) else v)
                for k, v in data.items()
            }
            job_source = job.get("source_id") or job.get("series_key") or ""
            if job_source == source_id:
                bare_job_id = raw[4:]  # Strip "job:" prefix
                await redis.sadd(jobs_key, bare_job_id)
        if cursor == 0:
            break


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
        "final": sum(1 for job in jobs if job.get("status") == "completed"),
        "queued_for_upload": sum(1 for job in jobs if job.get("status") == "ready_for_upload"),
        "uploaded": sum(1 for job in jobs if job.get("status") == "uploaded"),
    }


def _parse_int(raw: Any) -> int | None:
    try:
        return int(str(raw))
    except (TypeError, ValueError):
        return None
