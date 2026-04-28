"""WatcherWorker V2 — Monitor Bilibili sources và điều phối jobs.

Sạch, Chuẩn, Không Legacy.
- Quét nguồn (Playlist/Series/ShortFilm) và tìm BVID mới.
- Quản lý hàng chờ nhỏ giọt (Drip-feed).
- Đẩy việc vào queue:job_init để Smart Dispatcher xử lý.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import sever.adapters as adapters_module

import redis.asyncio as aioredis

from sever.core.blackboard import BlackboardClient
from sever.core.worker_runtime import WorkerRuntimeBase
from sever.core.keys import (
    watcher_queue,
    playlist_sources_all,
    playlist_source_key,
    playlist_source_queue_key,
    playlist_source_seen_key,
)
from sever.core.contracts import build_job_creation_fields
from sever.services.bilibili_source_service import BilibiliSourceService

logger = logging.getLogger(__name__)

# Cấu hình mặc định
DEFAULT_SCAN_INTERVAL = 1800  # 30 phút quét nguồn 1 lần
DEFAULT_DRIP_INTERVAL = 10800 # 3 tiếng nhả 1 video (nhỏ giọt)

class WatcherWorker(WorkerRuntimeBase):
    def __init__(self, redis: aioredis.Redis) -> None:
        super().__init__()
        self._redis = redis
        self._blackboard = BlackboardClient(redis)
        self._source_service = BilibiliSourceService()
        self._watcher_backend = None

    @staticmethod
    def string_command_handlers() -> dict[str, str]:
        return {
            "SCAN": "_scan_all_sources",
            "ADD_PLAYLIST": "_register_and_scan",
            "DRIP": "_drip_feed_all",
        }

    @staticmethod
    def json_command_handlers() -> dict[str, str]:
        return {
            "SCAN": "_scan_single_source",
            "CREATE_JOB": "_create_job_from_command",
        }

    @staticmethod
    def legacy_backend_bridge_boundary() -> dict[str, str]:
        return {
            "adapter_builder": "sever.adapters.build_legacy_watcher_adapter",
            "scope": "watcher backend only",
            "limit": "temporary bridge; not target long-term watcher architecture",
        }

    async def _get_watcher_backend(self):
        if self._watcher_backend is None:
            self._watcher_backend = await adapters_module.build_legacy_watcher_adapter(self._redis)
        return self._watcher_backend

    async def _scan_single_source(self, source_id: str, *, force: bool = False) -> bool:
        backend = await self._get_watcher_backend()
        return await backend.scan_single_source(source_id, force=force)

    async def _create_job_from_command(self, payload: dict[str, Any]) -> None:
        job_id = str(payload["job_id"])
        source_url = str(payload.get("source_url") or payload.get("video_url") or "")
        title = payload.get("title")
        now = datetime.now(tz=timezone.utc).isoformat()
        fields = build_job_creation_fields(source_url, title=str(title) if title is not None else None, now=now)
        fields.update({
            "job_id": job_id,
            "source": "watcher",
            "video_url": source_url,
            "source_kind": "watcher",
        })
        if payload.get("series_title_reuse") is not None:
            fields["series_title_reuse"] = str(bool(payload.get("series_title_reuse"))).lower()
        if payload.get("series_key"):
            fields["series_key"] = str(payload["series_key"])
        await self._blackboard.create_job_record(job_id, fields)
        await self._blackboard.enqueue_stage_item("job_init", {"job_id": job_id, "item_id": job_id})

    async def run(self) -> None:
        """Chạy song song vòng lặp lệnh và vòng lặp định kỳ."""
        logger.info("WatcherWorker V2 started")
        
        # Chạy đồng thời: 
        # 1. Consumer: Lắng nghe lệnh từ Redis (SCAN_ALL, SCAN:source_id)
        # 2. Periodic: Tự động quét và nhỏ giọt theo thời gian
        await asyncio.gather(
            self._queue_consumer_loop(),
            self._periodic_loop(),
        )

    async def _queue_consumer_loop(self) -> None:
        """Lắng nghe lệnh thủ công từ hàng chờ watcher."""
        q = watcher_queue()
        logger.info("Watcher: Listening for commands on %s", q)

        while self._running:
            try:
                result = await self._redis.blpop(q, timeout=5)
                if not result: continue

                _, raw = result
                msg = raw.decode() if isinstance(raw, bytes) else raw
                logger.info("Watcher: received command '%s'", msg)
                await self._handle_queue_command(msg)

            except Exception as e:
                logger.error("Watcher queue error: %s", e)
                await asyncio.sleep(1)

    async def _handle_queue_command(self, msg: str) -> None:
        try:
            command = json.loads(msg)
        except json.JSONDecodeError:
            command = None

        if isinstance(command, dict):
            name = str(command.get("command") or "").upper()
            args = command.get("args")
            payload = command.get("payload") or {}
            if name == "SCAN" and args:
                await self._scan_single_source(str(args), force=bool(payload.get("force", False)))
            elif name == "CREATE_JOB":
                await self._create_job_from_command(payload)
            elif name == "DRIP":
                await self._drip_feed_all(force=True)
        elif msg.startswith("SCAN:"):
            source_id = msg.split(":", 1)[1]
            await self._scan_source(source_id)
        elif msg == "SCAN_ALL":
            await self._scan_all_sources()
        elif msg == "DRIP":
            await self._drip_feed_all(force=True)
        elif msg.startswith("ADD_SHORT_FILM:"):
            url = msg.split(":", 1)[1]
            await self._register_and_scan(url, source_type="short_film")

    async def _periodic_loop(self) -> None:
        """Vòng lặp tự động quét nguồn và nhỏ giọt việc."""
        while self._running:
            try:
                # 1. Nhỏ giọt (Drip-feed)
                await self._drip_feed_all()
                
                # 2. Quét tìm video mới cho các nguồn đến hạn
                await self._scan_expired_sources()
                    
            except Exception as e:
                logger.error("Watcher periodic loop error: %s", e)
                
            # Kiểm tra mỗi 1 phút để đảm bảo tính thời gian thực
            await asyncio.sleep(60)

    async def _scan_expired_sources(self) -> None:
        """Quét các nguồn đã quá hạn scan_interval."""
        source_ids = await self._redis.smembers(playlist_sources_all())
        for sid_raw in source_ids:
            sid = sid_raw.decode() if isinstance(sid_raw, bytes) else str(sid_raw)
            
            # Load metadata để check interval
            data = await self._redis.hgetall(playlist_source_key(sid))
            if not data: continue
            
            source = {k.decode(): v.decode() for k, v in data.items()}
            last_scan = source.get("last_scan", "")
            interval = int(source.get("scan_interval", DEFAULT_SCAN_INTERVAL))
            
            should_scan = False
            if not last_scan:
                should_scan = True
            else:
                elapsed = (datetime.now(timezone.utc) - datetime.fromisoformat(last_scan)).total_seconds()
                if elapsed >= interval:
                    should_scan = True
            
            if should_scan:
                await self._scan_source(sid)

    async def _scan_all_sources(self) -> None:
        """Quét tất cả các nguồn lập tức."""
        source_ids = await self._redis.smembers(playlist_sources_all())
        for sid_raw in source_ids:
            sid = sid_raw.decode() if isinstance(sid_raw, bytes) else str(sid_raw)
            await self._scan_source(sid)

    async def _scan_source(self, source_id: str) -> None:
        """Quét một nguồn cụ thể, tìm video mới và đẩy vào queue nội bộ."""
        key = playlist_source_key(source_id)
        data = await self._redis.hgetall(key)
        if not data:
            logger.warning("Watcher: Source %s not found in Redis", source_id)
            return
        
        source = {k.decode(): v.decode() for k, v in data.items()}
        url = source.get("url")
        if not url: return

        logger.info("Watcher: 🔍 Scanning source %s (%s)", source_id, url)
        
        # 1. Khám phá video qua Service (Tier 1 API -> Tier 2 Scraper)
        videos = await self._source_service.discover_videos(url)
        if not videos:
            logger.info("Watcher: No videos found for source %s", source_id)
            # Cập nhật last_scan để tránh loop liên tục
            await self._redis.hset(key, "last_scan", datetime.now(timezone.utc).isoformat())
            return

        # 2. Sắp xếp theo episode (Tập 1 lên đầu)
        videos_sorted = sorted(videos, key=lambda v: v.get("episode", 999999))

        # 3. Lọc qua bộ lọc 'seen' (Redis SET)
        seen_key = playlist_source_seen_key(source_id)
        queue_key = playlist_source_queue_key(source_id)
        new_count = 0
        
        for v in videos_sorted:
            # Identity giúp phân biệt các tập trong cùng 1 BVID
            identity = v.get("identity") or v.get("bvid")
            if not identity: continue
            
            is_new = await self._redis.sadd(seen_key, identity)
            if is_new:
                # Lưu thông tin tập phim vào hàng chờ nội bộ
                # Chúng ta lưu JSON để giữ lại Title và URL chính xác của tập đó
                await self._redis.rpush(queue_key, json.dumps(v))
                new_count += 1
        
        # 4. Cập nhật trạng thái scan
        await self._redis.hset(key, mapping={
            "last_scan": datetime.now(timezone.utc).isoformat(),
            "video_count": str(await self._redis.llen(queue_key) + await self._redis.scard(seen_key)),
            "pending_count": str(await self._redis.llen(queue_key))
        })
        
        logger.info("Watcher: Source %s found %d new videos (Total pending: %s)", 
                    source_id, new_count, await self._redis.llen(queue_key))
        
        # 5. Nếu là Short Film (Batch mode), đẩy hết ngay lập tức
        if source.get("source_type") == "short_film" or source.get("short_film_mode") == "true":
            logger.info("Watcher: 🎬 Short Film mode - flushing all pending videos for %s", source_id)
            await self._drip_feed_source(source_id, limit=999)

    async def _drip_feed_all(self, force: bool = False) -> None:
        """Duyệt qua tất cả nguồn và thực hiện nhỏ giọt nếu đến hạn."""
        source_ids = await self._redis.smembers(playlist_sources_all())
        for sid_raw in source_ids:
            sid = sid_raw.decode() if isinstance(sid_raw, bytes) else str(sid_raw)
            
            data = await self._redis.hgetall(playlist_source_key(sid))
            if not data: continue
            source = {k.decode(): v.decode() for k, v in data.items()}
            
            # Short Film bỏ qua drip-feed interval (vì đã được push lúc scan)
            if source.get("source_type") == "short_film" or source.get("short_film_mode") == "true":
                continue

            last_drip = source.get("last_drip_feed", "")
            interval = int(source.get("drip_interval", DEFAULT_DRIP_INTERVAL))
            
            should_drip = False
            if force or not last_drip:
                should_drip = True
            else:
                elapsed = (datetime.now(timezone.utc) - datetime.fromisoformat(last_drip)).total_seconds()
                if elapsed >= interval:
                    should_drip = True
            
            if should_drip:
                await self._drip_feed_source(sid, limit=1)

    async def _drip_feed_source(self, source_id: str, limit: int = 1) -> None:
        """Lấy video từ hàng chờ nội bộ và tạo Job chính thức."""
        queue_key = playlist_source_queue_key(source_id)
        source_key = playlist_source_key(source_id)
        
        pushed = 0
        for _ in range(limit):
            v_raw = await self._redis.lpop(queue_key)
            if not v_raw: break
            
            video = json.loads(v_raw.decode() if isinstance(v_raw, bytes) else v_raw)
            bvid = video.get("bvid")
            url = video.get("url")
            title = video.get("title")
            
            # Tạo Job ID V2
            job_id = str(uuid.uuid4())
            now = datetime.now(tz=timezone.utc).isoformat()
            
            # Build fields chuẩn V2
            job_fields = build_job_creation_fields(url, title=title, now=now)
            job_fields.update({
                "job_id": job_id,
                "source_id": source_id,
                "bvid": bvid,
                "video_identity": video.get("identity", bvid),
                "episode_number": str(video.get("episode", 0)),
                "source_kind": "watcher"
            })
            
            # Lưu vào blackboard và đẩy vào queue:job_init để pipeline bắt đầu chạy
            await self._blackboard.create_job_record(job_id, job_fields)
            await self._redis.sadd("jobs:all", job_id)
            await self._blackboard.enqueue_stage_item("job_init", {"job_id": job_id, "item_id": job_id})
            pushed += 1
            
        if pushed > 0:
            await self._redis.hset(source_key, mapping={
                "last_drip_feed": datetime.now(timezone.utc).isoformat(),
                "pending_count": str(await self._redis.llen(queue_key))
            })
            logger.info("Watcher: 🚀 Activated %d video(s) for source %s -> Job pipeline", pushed, source_id)

    async def _register_and_scan(self, url: str, source_type: str = "playlist") -> None:
        """Đăng ký nguồn mới và quét ngay lập tức."""
        # Tạo ID dựa trên URL hoặc hash
        source_id = hashlib.md5(url.encode()).hexdigest()[:12]
        key = playlist_source_key(source_id)
        
        await self._redis.hset(key, mapping={
            "id": source_id,
            "url": url,
            "source_type": source_type,
            "short_film_mode": "true" if source_type == "short_film" else "false",
            "active": "true",
            "created_at": datetime.now(timezone.utc).isoformat()
        })
        await self._redis.sadd(playlist_sources_all(), source_id)
        await self._scan_source(source_id)
