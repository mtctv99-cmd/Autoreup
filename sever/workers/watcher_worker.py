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
from typing import Any

import redis.asyncio as aioredis

from sever.core.blackboard import BlackboardClient
from sever.core.watcher_state import WatcherStateClient
from sever.core.worker_runtime import WorkerRuntimeBase
from sever.core.keys import (
    job_key,
    watcher_queue,
    playlist_sources_all,
    playlist_source_key,
    playlist_source_queue_key,
    playlist_source_seen_key,
    watcher_source_jobs_key,
)
from sever.core.contracts import build_job_creation_fields
from sever.services.bilibili_source_service import BilibiliSourceService
from sever.data.db import get_db

logger = logging.getLogger(__name__)

# Cấu hình mặc định
DEFAULT_SCAN_INTERVAL = 1800  # 30 phút quét nguồn 1 lần
DEFAULT_DRIP_INTERVAL = 10800 # 3 tiếng nhả 1 video (nhỏ giọt)


def decode_watcher_video_item(raw_item: Any) -> dict[str, Any]:
    item = raw_item.decode() if isinstance(raw_item, bytes) else str(raw_item)
    try:
        decoded = json.loads(item)
    except json.JSONDecodeError:
        return {"id": item, "job_id": item, "watcher_status": "queued"}
    if not isinstance(decoded, dict):
        return {"id": item, "job_id": item, "watcher_status": "queued"}
    return decoded


def encode_watcher_video_item(item: dict[str, Any]) -> str:
    return json.dumps(item, ensure_ascii=False, separators=(",", ":"))


def watcher_video_item_ids(item: dict[str, Any]) -> set[str]:
    return {
        str(value)
        for value in (
            item.get("identity"),
            item.get("bvid"),
            item.get("job_id"),
            item.get("id"),
        )
        if value
    }


def watcher_video_item_job_id(item: dict[str, Any]) -> str | None:
    job_id = item.get("job_id")
    return str(job_id) if job_id else None


class WatcherWorker(WorkerRuntimeBase):
    def __init__(self, redis: aioredis.Redis) -> None:
        super().__init__()
        self._redis = redis
        self._blackboard = BlackboardClient(redis)
        self._watcher_state = WatcherStateClient(redis)  # State authority cho Watcher
        self._source_service = BilibiliSourceService()

    @staticmethod
    def string_command_handlers() -> dict[str, str]:
        return {
            "SCAN": "_scan_all_sources",
            "DRIP": "_drip_feed_all",
        }

    @staticmethod
    def json_command_handlers() -> dict[str, str]:
        return {
            "SCAN": "_scan_source",
            "CREATE_JOB": "_create_job_from_command",
            "DRIP": "_drip_feed_all",
        }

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
            "download_type": "video",
        })
        if payload.get("series_title_reuse") is not None:
            fields["series_title_reuse"] = str(bool(payload.get("series_title_reuse"))).lower()
        if payload.get("series_key"):
            fields["series_key"] = str(payload["series_key"])
        await self._blackboard.create_job_record(job_id, fields)
        await self._blackboard.enqueue_stage_item("job_init", {"job_id": job_id, "item_id": job_id})
        src_id = str(fields.get("source_id") or fields.get("series_key") or "")
        if src_id:
            await self._redis.sadd(watcher_source_jobs_key(src_id), job_id)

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
                await self._scan_source(str(args), force=bool(payload.get("force", False)))
            elif name == "ADD_SHORT_FILM" and args:
                await self._scan_short_film_source(str(args), force=True)
                await self._drip_short_film_source(str(args))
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
                await self._drip_short_films_all()

                # 2. Quét tìm video mới cho các nguồn đến hạn
                await self._scan_expired_sources()
                await self._scan_short_films_all()

            except Exception as e:
                logger.error("Watcher periodic loop error: %s", e)

            # Kiểm tra mỗi 1 phút để đảm bảo tính thời gian thực
            await asyncio.sleep(60)

    async def _scan_expired_sources(self) -> None:
        """Quét các nguồn đã quá hạn scan_interval.

        Skips short film sources — they have their own dedicated scan path
        (``_scan_short_films_all``) to avoid double-scanning / duplicate jobs.
        """
        source_ids = await self._redis.smembers(playlist_sources_all())
        for sid_raw in source_ids:
            sid = sid_raw.decode() if isinstance(sid_raw, bytes) else str(sid_raw)

            # Load metadata để check interval
            data = await self._redis.hgetall(playlist_source_key(sid))
            if not data: continue

            source = {k.decode(): v.decode() for k, v in data.items()}

            # Skip short film sources — they are handled by _scan_short_films_all
            if self._is_short_film_source(source):
                continue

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

    async def _scan_source(self, source_id: str, *, force: bool = False) -> None:
        """Quét một nguồn cụ thể, tìm video mới và đẩy vào queue nội bộ."""
        key = playlist_source_key(source_id)
        data = await self._redis.hgetall(key)
        if not data:
            logger.warning("Watcher: Source %s not found in Redis", source_id)
            return

        source = {k.decode(): v.decode() for k, v in data.items()}
        url = source.get("source_url") or source.get("url")
        if not url: return

        logger.info("Watcher: 🔍 Scanning source %s (%s)", source_id, url)

        # 1. Khám phá video qua Service (Tier 1 API -> Tier 2 Scraper)
        videos = await self._source_service.discover_videos(url)
        if not videos:
            logger.info("Watcher: No videos found for source %s", source_id)
            # Cập nhật last_scan để tránh loop liên tục
            await self._watcher_state.update_source_scan_time(source_id, datetime.now(timezone.utc).isoformat())
            return

        # 2. Sắp xếp theo episode (Tập 1 lên đầu)
        videos_sorted = sorted(videos, key=lambda v: v.get("episode", 999999))

        # 3. Lọc qua bộ lọc 'seen' (Redis SET)
        seen_key = playlist_source_seen_key(source_id)
        queue_key = playlist_source_queue_key(source_id)
        tracked_identities = await self._tracked_source_identities(source_id, queue_key)
        new_count = 0

        for order_index, video in enumerate(videos_sorted):
            v = dict(video)
            v.setdefault("order_index", order_index)
            v.setdefault("watcher_status", "queued")
            # Identity giúp phân biệt các tập trong cùng 1 BVID
            identity = v.get("identity") or v.get("bvid")
            if not identity: continue
            identity = str(identity)

            is_new = await self._watcher_state.mark_as_seen(source_id, identity)
            if is_new or identity not in tracked_identities:
                await self._watcher_state.push_to_source_queue(source_id, [encode_watcher_video_item(v)])
                tracked_identities.add(identity)
                new_count += 1

        # 4. Cập nhật trạng thái scan
        queue_len = await self._watcher_state.get_source_queue_length(source_id)
        seen_count = await self._watcher_state.get_seen_count(source_id)
        await self._watcher_state.update_source_metadata(source_id, {
            "last_scan": datetime.now(timezone.utc).isoformat(),
            "video_count": str(queue_len + seen_count),
            "pending_count": str(queue_len)
        })

        logger.info("Watcher: Source %s found %d new videos (Total pending: %d)",
                    source_id, new_count, queue_len)

    async def _tracked_source_identities(self, source_id: str, queue_key: str) -> set[str]:
        identities: set[str] = set()
        for raw_item in await self._redis.lrange(queue_key, 0, -1):
            item = raw_item.decode() if isinstance(raw_item, bytes) else str(raw_item)
            try:
                queued = json.loads(item)
            except json.JSONDecodeError:
                identities.add(item)
                continue
            for value in (queued.get("identity"), queued.get("bvid"), queued.get("job_id"), queued.get("id")):
                if value:
                    identities.add(str(value))

        # Use secondary index (O(1) per source) instead of scanning entire job:* keyspace.
        jobs_key = watcher_source_jobs_key(source_id)
        job_ids_raw = await self._redis.smembers(jobs_key)
        # Lazy backfill: if index is empty, scan job:* once to populate it for this source.
        if not job_ids_raw:
            await self._backfill_source_job_index(source_id, jobs_key)
            job_ids_raw = await self._redis.smembers(jobs_key)
        for raw_job_id in job_ids_raw:
            job_id = raw_job_id.decode() if isinstance(raw_job_id, bytes) else str(raw_job_id)
            data = await self._redis.hgetall(job_key(job_id))
            if not data:
                # Stale index entry — job hash no longer exists; clean up.
                await self._redis.srem(jobs_key, job_id)
                continue
            job = {
                (key.decode() if isinstance(key, bytes) else key): (
                    value.decode() if isinstance(value, bytes) else value
                )
                for key, value in data.items()
            }
            if job.get("source_id") != source_id and job.get("series_key") != source_id:
                continue
            for value in (job.get("video_identity"), job.get("bvid"), job.get("job_id")):
                if value:
                    identities.add(str(value))
        return identities

    async def _backfill_source_job_index(self, source_id: str, jobs_key: str) -> None:
        """One-time backfill: scan job:* for this source and seed the secondary index."""
        cursor = 0
        while True:
            cursor, keys = await self._redis.scan(cursor, match="job:*", count=100)
            for raw_key in keys:
                raw = raw_key.decode() if isinstance(raw_key, bytes) else str(raw_key)
                if ":" in raw[4:] or await self._redis.type(raw) != b"hash":
                    continue
                data = await self._redis.hgetall(raw)
                job = {
                    (k.decode() if isinstance(k, bytes) else k): (v.decode() if isinstance(v, bytes) else v)
                    for k, v in data.items()
                }
                job_source = job.get("source_id") or job.get("series_key") or ""
                if job_source == source_id:
                    await self._redis.sadd(jobs_key, raw)
            if cursor == 0:
                break

    async def _drip_feed_all(self, force: bool = False) -> None:
        """Duyệt qua tất cả nguồn và thực hiện nhỏ giọt nếu đến hạn.

        - Short film (short_film_mode=true):  immediate_all — đẩy hết cùng lúc
        - Playlist:                           drip-feed — 1 video mỗi khoảng
        """
        source_ids = await self._redis.smembers(playlist_sources_all())
        for sid_raw in source_ids:
            sid = sid_raw.decode() if isinstance(sid_raw, bytes) else str(sid_raw)

            data = await self._redis.hgetall(playlist_source_key(sid))
            if not data: continue
            source = {k.decode(): v.decode() for k, v in data.items()}

            is_short_film = self._is_short_film_source(source)

            if is_short_film:
                await self._drip_feed_source(sid, limit=None)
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

    def _effective_video_config(self, source_data: dict[str, Any], video: dict[str, Any], job_data: dict[str, Any] | None = None) -> dict[str, str]:
        job_data = job_data or {}
        render_profile_id = job_data.get("render_profile_id") or video.get("render_profile_id") or source_data.get("render_profile_id") or video.get("profile_id") or source_data.get("profile_id")
        voice_id = job_data.get("voice_id") or video.get("voice_id") or source_data.get("voice_id")
        target_channels = self._effective_target_channels(source_data, video, job_data)
        config: dict[str, str] = {}
        if render_profile_id:
            config["render_profile_id"] = str(render_profile_id)
        if voice_id:
            config["voice_id"] = str(voice_id)
        if target_channels:
            config["target_channels"] = json.dumps(target_channels) if isinstance(target_channels, list) else str(target_channels)
        if self._is_short_film_source(source_data):
            config["content_type"] = "short_film"
            config["source_type"] = "short_film"
            config["series_key"] = str(source_data.get("id") or video.get("source_id") or "")
        return config

    def _parse_target_channels(self, value: Any) -> list[str]:
        if isinstance(value, list):
            return [str(item) for item in value if str(item)]
        if isinstance(value, str):
            try:
                parsed = json.loads(value)
            except json.JSONDecodeError:
                return [value] if value else []
            if isinstance(parsed, list):
                return [str(item) for item in parsed if str(item)]
            return [str(parsed)] if parsed else []
        return [str(value)] if value else []

    def _video_config_block_reason(self, config: dict[str, str]) -> str:
        if not config.get("render_profile_id"):
            return "missing render_profile_id"
        if not self._parse_target_channels(config.get("target_channels")):
            return "missing target_channels"
        return ""

    def _effective_target_channels(self, source_data: dict[str, Any], video: dict[str, Any], job_data: dict[str, Any]) -> list[str]:
        for data in (job_data, video, source_data):
            if data.get("channel_id"):
                return [str(data["channel_id"])]
            parsed = self._parse_target_channels(data.get("target_channels"))
            if parsed:
                return parsed
        return []

    async def _drip_feed_source(self, source_id: str, limit: int | None = 1) -> None:
        """Lấy video từ hàng chờ nội bộ và tạo Job chính thức."""

        source_data = await self._watcher_state.get_source_metadata(source_id)
        queued_items = await self._watcher_state.get_source_queue_items(source_id)

        # Parse source options (JSON string inside Redis hash)
        raw_opts = source_data.get("options", "{}")
        source_options = raw_opts if isinstance(raw_opts, dict) else (
            json.loads(raw_opts) if isinstance(raw_opts, str) and raw_opts.strip().startswith("{") else {}
        )

        rewritten_items: list[str] = []
        pushed = 0
        pending_count = 0

        for raw_item in queued_items:
            video = decode_watcher_video_item(raw_item)
            watcher_status = str(video.get("watcher_status") or video.get("status") or "queued").strip().lower()
            if watcher_status not in {"queued", "blocked"}:
                rewritten_items.append(encode_watcher_video_item(video))
                continue

            if limit is not None and pushed >= limit:
                pending_count += 1
                rewritten_items.append(encode_watcher_video_item(video))
                continue

            existing_job_id = video.get("job_id")
            if existing_job_id:
                job_data = await self._blackboard.get_job_fields(str(existing_job_id))
                status = str(job_data.get("status") or video.get("status") or "").strip().lower()
                if status == "queued":
                    now = datetime.now(tz=timezone.utc).isoformat()
                    updates = {"status": "pending", "updated_at": now}
                    config = self._effective_video_config(source_data, video, job_data)
                    block_reason = self._video_config_block_reason(config)
                    if block_reason:
                        video["watcher_status"] = "blocked"
                        video["block_reason"] = block_reason
                        rewritten_items.append(encode_watcher_video_item(video))
                        continue
                    updates.update(config)
                    if source_options.get("series_title_reuse") is True:
                        updates["series_title_reuse"] = "true"
                    await self._blackboard.set_job_fields(str(existing_job_id), updates)
                    await self._blackboard.add_job_to_active(str(existing_job_id))
                    await self._blackboard.enqueue_stage_item(
                        "job_init",
                        {"job_id": str(existing_job_id), "item_id": str(existing_job_id)},
                    )
                    video["watcher_status"] = "running"
                    video["status"] = "running"
                    video["started_at"] = now
                    rewritten_items.append(encode_watcher_video_item(video))
                    pushed += 1
                    continue

                rewritten_items.append(encode_watcher_video_item(video))
                continue

            bvid = video.get("bvid")
            url = video.get("url")
            title = video.get("title")
            job_id = str(uuid.uuid4())
            now = datetime.now(tz=timezone.utc).isoformat()
            config = self._effective_video_config(source_data, video)
            block_reason = self._video_config_block_reason(config)
            if block_reason:
                video["watcher_status"] = "blocked"
                video["block_reason"] = block_reason
                rewritten_items.append(encode_watcher_video_item(video))
                continue
            job_fields = build_job_creation_fields(url, title=title, now=now)
            job_fields.update({
                "job_id": job_id,
                "source_id": source_id,
                "bvid": bvid,
                "video_identity": video.get("identity", bvid),
                "episode_number": str(video.get("episode", 0)),
                "source_kind": "watcher",
                "download_type": "video",
            })
            if self._is_short_film_source(source_data):
                job_fields["content_type"] = "short_film"
                job_fields["source_type"] = "short_film"
                job_fields["series_key"] = source_id
            job_fields.update(config)
            if source_options.get("series_title_reuse") is True:
                job_fields["series_title_reuse"] = "true"

            await self._blackboard.create_job_record(job_id, job_fields)
            await self._blackboard.enqueue_stage_item("job_init", {"job_id": job_id, "item_id": job_id})
            src_id = str(job_fields.get("source_id") or job_fields.get("series_key") or "")
            if src_id:
                await self._redis.sadd(watcher_source_jobs_key(src_id), job_id)
            video["job_id"] = job_id
            video["id"] = job_id
            video["watcher_status"] = "running"
            video["status"] = "running"
            video["started_at"] = now
            rewritten_items.append(encode_watcher_video_item(video))
            pushed += 1

        pending_count = sum(
            1
            for raw in rewritten_items
            if str(decode_watcher_video_item(raw).get("watcher_status") or "queued") == "queued"
        )
        if pushed > 0 or rewritten_items != queued_items:
            await self._watcher_state.rewrite_source_queue(source_id, rewritten_items)
            await self._watcher_state.update_source_metadata(source_id, {
                "last_drip_feed": datetime.now(timezone.utc).isoformat(),
                "pending_count": str(pending_count)
            })
            if pushed > 0:
                logger.info("Watcher: 🚀 Activated %d video(s) for source %s -> Job pipeline", pushed, source_id)


    def _short_film_queue_key(self, source_id: str) -> str:
        return f"source:shortfilm:{source_id}:queue"

    def _short_film_seen_key(self, source_id: str) -> str:
        return f"source:shortfilm:{source_id}:seen"

    async def _short_film_source(self, source_id: str) -> dict[str, Any] | None:
        with get_db() as conn:
            row = conn.execute("SELECT * FROM short_film_sources WHERE id = ?", (source_id,)).fetchone()
            if row is None:
                return None
            return {
                "id": row["id"],
                "url": row["url"],
                "name": row["name"],
                "render_profile_id": row["render_profile_id"],
                "voice_id": row["voice_id"],
                "target_channels": row["target_channels"] or "[]",
                "status": row["status"],
            }

    async def _short_film_sources(self) -> list[dict[str, Any]]:
        with get_db() as conn:
            rows = conn.execute("SELECT * FROM short_film_sources ORDER BY created_at").fetchall()
            return [
                {
                    "id": row["id"],
                    "url": row["url"],
                    "name": row["name"],
                    "render_profile_id": row["render_profile_id"],
                    "voice_id": row["voice_id"],
                    "target_channels": row["target_channels"] or "[]",
                    "status": row["status"],
                }
                for row in rows
            ]

    def _update_short_film_status(self, source_id: str, status: str) -> None:
        with get_db() as conn:
            conn.execute(
                "UPDATE short_film_sources SET status = ?, updated_at = ? WHERE id = ?",
                (status, datetime.now(timezone.utc).isoformat(), source_id),
            )
            conn.commit()

    async def _scan_short_films_all(self) -> None:
        for source in await self._short_film_sources():
            await self._scan_short_film_source(str(source["id"]))

    async def _scan_short_film_source(self, source_id: str, *, force: bool = False) -> None:
        source = await self._short_film_source(source_id)
        if not source:
            logger.warning("Watcher: Short film source %s not found", source_id)
            return
        url = str(source.get("url") or "")
        if not url:
            return
        logger.info("Watcher: 🎬 Scanning short film %s (%s)", source_id, url)
        videos = await self._source_service.discover_videos(url)
        if not videos:
            self._update_short_film_status(source_id, "empty")
            return
        queue_key = self._short_film_queue_key(source_id)
        seen_key = self._short_film_seen_key(source_id)
        queued_raw = await self._redis.lrange(queue_key, 0, -1)
        tracked = set()
        for raw in queued_raw:
            item = decode_watcher_video_item(raw)
            tracked.update(watcher_video_item_ids(item))
        new_count = 0
        for order_index, video in enumerate(sorted(videos, key=lambda v: v.get("episode", 999999))):
            item = dict(video)
            item.setdefault("order_index", order_index)
            item.setdefault("watcher_status", "queued")
            identity = str(item.get("identity") or item.get("bvid") or "")
            if not identity:
                continue
            is_new = await self._watcher_state.add_to_seen_set(seen_key, identity)
            if is_new or identity not in tracked:
                await self._watcher_state.push_queue_items(queue_key, [encode_watcher_video_item(item)])
                tracked.add(identity)
                new_count += 1
        self._update_short_film_status(source_id, "queued")
        logger.info("Watcher: Short film %s found %d new videos", source_id, new_count)

    async def _drip_short_films_all(self) -> None:
        for source in await self._short_film_sources():
            # Apply drip-feed interval (default 3 hours)
            sid = str(source["id"])
            last_drip = source.get("updated_at", "") # using updated_at as proxy for last activation
            interval = DEFAULT_DRIP_INTERVAL

            should_drip = False
            if not last_drip:
                should_drip = True
            else:
                try:
                    elapsed = (datetime.now(timezone.utc) - datetime.fromisoformat(last_drip)).total_seconds()
                    if elapsed >= interval:
                        should_drip = True
                except Exception:
                    should_drip = True

            if should_drip:
                await self._drip_short_film_source(sid)

    async def _drip_short_film_source(self, source_id: str, limit: int | None = 1) -> None:
        source = await self._short_film_source(source_id)
        if not source:
            return
        queue_key = self._short_film_queue_key(source_id)
        queued_items = await self._redis.lrange(queue_key, 0, -1)
        rewritten: list[str] = []
        pushed = 0
        target_channels = self._parse_target_channels(source.get("target_channels"))
        render_profile_id = str(source.get("render_profile_id") or "")
        voice_id = str(source.get("voice_id") or "")
        for raw_item in queued_items:
            video = decode_watcher_video_item(raw_item)
            status = str(video.get("watcher_status") or video.get("status") or "queued").lower()
            if status != "queued":
                rewritten.append(encode_watcher_video_item(video))
                continue
            if limit is not None and pushed >= limit:
                rewritten.append(encode_watcher_video_item(video))
                continue
            if not render_profile_id or not target_channels:
                video["watcher_status"] = "blocked"
                video["block_reason"] = "missing render_profile_id or target_channels"
                rewritten.append(encode_watcher_video_item(video))
                continue
            bvid = video.get("bvid")
            url = video.get("url")
            title = video.get("title")
            job_id = str(uuid.uuid4())
            now = datetime.now(tz=timezone.utc).isoformat()
            fields = build_job_creation_fields(url, title=title, now=now)
            fields.update({
                "job_id": job_id,
                "source_id": source_id,
                "series_key": source_id,
                "bvid": bvid,
                "video_identity": video.get("identity", bvid),
                "episode_number": str(video.get("episode", 0)),
                "source_kind": "short_film",
                "download_type": "video",
                "content_type": "short_film",
                "source_type": "short_film",
                "render_profile_id": render_profile_id,
                "target_channels": json.dumps(target_channels),
            })
            if voice_id:
                fields["voice_id"] = voice_id
            await self._blackboard.create_job_record(job_id, fields)
            await self._blackboard.enqueue_stage_item("job_init", {"job_id": job_id, "item_id": job_id})
            await self._watcher_state.mark_watcher_job(source_id, job_id)
            video["job_id"] = job_id
            video["id"] = job_id
            video["watcher_status"] = "running"
            video["status"] = "running"
            video["started_at"] = now
            rewritten.append(encode_watcher_video_item(video))
            pushed += 1
        if rewritten != [item.decode() if isinstance(item, bytes) else str(item) for item in queued_items]:
            await self._watcher_state.rewrite_queue(queue_key, rewritten)
        if pushed:
            self._update_short_film_status(source_id, "running")
            logger.info("Watcher: 🚀 Activated %d short film episode(s) for %s", pushed, source_id)

    async def _register_and_scan(self, url: str, source_type: str = "playlist") -> None:
        """Đăng ký nguồn mới và quét ngay lập tức."""
        # Tạo ID dựa trên URL hoặc hash
        source_id = hashlib.md5(url.encode()).hexdigest()[:12]
        await self._watcher_state.register_source(source_id, {
            "id": source_id,
            "url": url,
            "source_type": source_type,
            "short_film_mode": "true" if source_type == "short_film" else "false",
            "active": "true",
            "created_at": datetime.now(timezone.utc).isoformat()
        })
        await self._scan_source(source_id)


    def _is_short_film_source(self, source: dict[str, Any]) -> bool:
        return (
            str(source.get("short_film_mode", "false")).lower() == "true"
            or str(source.get("source_type", "")).lower() == "short_film"
        )
