from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import redis.asyncio as aioredis
from pydantic import BaseModel, Field

from sever.core.keys import (
    playlist_source_key,
    playlist_sources_all,
    playlist_source_queue_key,
    playlist_source_seen_key,
    watcher_queue,
)

logger = logging.getLogger(__name__)


class PlaylistCreateRequest(BaseModel):
    url: str
    name: Optional[str] = None
    profile_id: str = "1"
    active: bool = True
    scan_interval: int = 1800
    drip_interval: int = 10800
    options: Dict[str, Any] = Field(default_factory=dict)


class WatcherCommandRequest(BaseModel):
    command: str
    args: Optional[str] = None
    payload: Optional[Dict[str, Any]] = None


class WatcherService:
    def __init__(self, redis: aioredis.Redis) -> None:
        self._redis = redis

    async def list_playlists(self) -> List[Dict[str, Any]]:
        playlist_ids = await self._redis.smembers(playlist_sources_all())
        playlists = []
        for pid_raw in playlist_ids:
            pid = pid_raw.decode() if isinstance(pid_raw, bytes) else str(pid_raw)
            data = await self._redis.hgetall(playlist_source_key(pid))
            if data:
                playlists.append(self._decode_hash(data))
        return playlists

    async def get_playlist_videos(self, playlist_id: str, limit: int = 100) -> List[Dict[str, Any]]:
        queue_key = playlist_source_queue_key(playlist_id)
        video_ids = await self._redis.lrange(queue_key, 0, limit - 1)
        videos = []
        for vid_raw in video_ids:
            vid = vid_raw.decode() if isinstance(vid_raw, bytes) else str(vid_raw)
            data = await self._redis.hgetall(f"job:{vid}")
            if data:
                videos.append(self._decode_hash(data))
        return videos

    async def update_playlist(self, playlist_id: str, updates: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        data = await self._redis.hgetall(playlist_source_key(playlist_id))
        if not data:
            return None

        current = self._decode_hash(data)

        for k, v in updates.items():
            if isinstance(v, bool):
                current[k] = "true" if v else "false"
            elif isinstance(v, (int, float)):
                current[k] = str(v)
            elif isinstance(v, dict):
                current[k] = json.dumps(v)
            else:
                current[k] = str(v)

        await self._redis.hset(playlist_source_key(playlist_id), mapping=current)
        await self.send_command("ADD_PLAYLIST", args=playlist_id)
        return current

    async def update_video_config(self, video_id: str, updates: Dict[str, Any]) -> bool:
        key = f"job:{video_id}"
        exists = await self._redis.exists(key)
        if not exists:
            return False

        allowed_fields = {"profile_id", "channel_id", "voice_id", "target_channels"}
        mapping = {}
        for k, v in updates.items():
            if k in allowed_fields:
                if isinstance(v, list):
                    mapping[k] = json.dumps(v)
                else:
                    mapping[k] = str(v)

        if mapping:
            await self._redis.hset(key, mapping=mapping)
            return True
        return False

    async def reorder_videos(self, playlist_id: str, video_ids: List[str]) -> bool:
        queue_key = playlist_source_queue_key(playlist_id)
        await self._redis.delete(queue_key)
        if video_ids:
            await self._redis.rpush(queue_key, *video_ids)
        return True

    async def remove_video_from_queue(self, playlist_id: str, video_id: str) -> bool:
        queue_key = playlist_source_queue_key(playlist_id)
        await self._redis.lrem(queue_key, 0, video_id)
        return True

    async def create_reup_job(self, playlist_id: str, video_id: str, target_channels: List[str]) -> bool:
        key = f"job:{video_id}"
        data = await self._redis.hgetall(key)
        if not data:
            return False

        now = datetime.now(tz=timezone.utc).isoformat()
        source = self._decode_hash(await self._redis.hgetall(playlist_source_key(playlist_id)))
        source_options = source.get("options") if isinstance(source.get("options"), dict) else {}
        updates = {
            "status": "pending",
            "updated_at": now,
            "target_channels": json.dumps(target_channels),
            "source": f"watcher:{playlist_id}",
            "series_key": playlist_id,
        }
        if source_options.get("series_title_reuse") is True:
            updates["series_title_reuse"] = "true"

        from sever.api.services.jobs import STAGES

        for stage in STAGES:
            updates[f"{stage}_state"] = "pending"

        await self._redis.hset(key, mapping=updates)
        await self._redis.sadd("jobs:all", video_id)
        await self._redis.sadd("jobs:active", video_id)
        await self._redis.rpush("queue:job_init", video_id)
        await self.remove_video_from_queue(playlist_id, video_id)

        logger.info("Watcher: activated reup job %s", video_id)
        return True

    async def add_playlist(self, request: PlaylistCreateRequest) -> Dict[str, Any]:
        playlist_id = self._resolve_id_from_url(request.url)
        name = request.name or f"Playlist {playlist_id}"

        source_type = await self._detect_source_type(request.url)
        logger.info("add_playlist: url=%s detected source_type=%s", request.url, source_type)

        source_data = {
            "id": playlist_id,
            "url": request.url,
            "name": name,
            "profile_id": request.profile_id,
            "active": "true" if request.active else "false",
            "created_at": datetime.now(tz=timezone.utc).isoformat(),
            "scan_interval": str(request.scan_interval),
            "drip_interval": str(request.drip_interval),
            "source_type": source_type,
            "short_film_mode": "true" if source_type == "short_film" else "false",
            "status": "ready",
            "options": json.dumps(request.options),
        }

        await self._redis.hset(playlist_source_key(playlist_id), mapping=source_data)
        await self._redis.sadd(playlist_sources_all(), playlist_id)
        await self.send_command("SCAN", args=playlist_id)
        return source_data

    async def _detect_source_type(self, url: str) -> str:
        try:
            from sever.services.bilibili_source_service import BilibiliSourceService

            ctx = await BilibiliSourceService().resolve_source_context(url)
            if ctx.get("sid") or ctx.get("is_multi_part"):
                return "short_film"
        except Exception as e:
            logger.warning("_detect_source_type failed for %s: %s", url, e)
        return "playlist"

    async def delete_playlist(self, playlist_id: str) -> bool:
        exists = await self._redis.exists(playlist_source_key(playlist_id))
        if not exists:
            return False

        await self._redis.delete(
            playlist_source_key(playlist_id),
            playlist_source_queue_key(playlist_id),
            playlist_source_seen_key(playlist_id),
        )
        await self._redis.srem(playlist_sources_all(), playlist_id)

        logger.info("delete_playlist: wiped all keys for %s", playlist_id)
        return True

    async def send_command(self, command: str, args: Optional[str] = None, payload: Optional[Dict[str, Any]] = None) -> None:
        message = {
            "command": command,
            "args": args,
            "payload": payload or {},
            "ts": datetime.now(tz=timezone.utc).isoformat(),
        }
        await self._redis.rpush(watcher_queue(), json.dumps(message))
        logger.info("Watcher command sent: %s", message)

    def _resolve_id_from_url(self, url: str) -> str:
        import hashlib

        return hashlib.md5(url.encode()).hexdigest()[:12]

    def _decode_hash(self, raw: Dict[Any, Any]) -> Dict[str, Any]:
        result = {}
        for k, v in raw.items():
            key = k.decode() if isinstance(k, bytes) else str(k)
            val = v.decode() if isinstance(v, bytes) else v
            if key in {"active", "short_film_mode"}:
                result[key] = str(val).lower() == "true"
            elif key in {"scan_interval", "drip_interval"}:
                try:
                    result[key] = int(val)
                except Exception:
                    result[key] = val
            elif key == "options":
                try:
                    result[key] = json.loads(val)
                except Exception:
                    result[key] = {}
            else:
                result[key] = val
        return result
