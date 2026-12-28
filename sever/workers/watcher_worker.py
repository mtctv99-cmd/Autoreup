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
import time
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from typing import Any

import redis.asyncio as aioredis

from sever.core.blackboard import BlackboardClient
from sever.core.enums import JobStatus
from sever.core.watcher_state import WatcherStateClient
from sever.services.bilibili_scraper_service import ScraperUnavailableError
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
from sever.core.contracts import build_job_creation_fields, seed_language_stage_states
from sever.services.bilibili_source_service import BilibiliSourceService
from sever.services.iqiyi_source_service import IqiyiSourceService, detect_source_provider
from sever.data.db import get_db
from sever.services.watcher_job_queue import enqueue_job_init_once, reserve_policy_lane_ids
from sever.workers.watcher_command_handler import WatcherCommandHandler

logger = logging.getLogger(__name__)

# Cấu hình mặc định
DEFAULT_SCAN_INTERVAL = 1800  # 30 phút quét nguồn 1 lần
DEFAULT_DRIP_INTERVAL = 86400 # 24 tiếng nhả 1 video (nhỏ giọt)
STALE_RUNNING_MAX_AGE_SECONDS = 24 * 3600  # job hash biến mất quá 1 ngày -> reset item
RECONCILE_INTERVAL_SECONDS = 600  # tự reconcile mỗi 10 phút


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


def watcher_video_item_job_ids(item: dict[str, Any]) -> list[str]:
    values = item.get("job_ids") or [item.get("job_id")]
    if isinstance(values, str):
        try:
            values = json.loads(values)
        except ValueError:
            values = [values]
    return list(dict.fromkeys(str(v) for v in values if v))


def watcher_video_item_job_id(item: dict[str, Any]) -> str | None:
    job_id = item.get("job_id")
    return str(job_id) if job_id else None


def parse_excluded_episodes(raw: Any) -> set[int]:
    """Parse excluded_episodes DB field thành set số tập.

    Cùng semantics với FinalConcatWorker._excluded_episodes: chỉ nhận giá
    trị int/digit-string, bỏ qua giá trị lỗi, lỗi JSON → set rỗng.
    """
    try:
        excluded = json.loads(raw or "[]")
    except Exception:
        return set()
    return {int(x) for x in excluded if str(x).isdigit()}


class WatcherWorker(WorkerRuntimeBase):
    def __init__(self, redis: aioredis.Redis) -> None:
        super().__init__()
        self._redis = redis
        self._blackboard = BlackboardClient(redis)
        self._watcher_state = WatcherStateClient(redis)  # State authority cho Watcher
        self._source_service = BilibiliSourceService()
        self._cmd_handler = WatcherCommandHandler(self)
        self._last_reconcile_at = 0.0

    @staticmethod
    def string_command_handlers() -> dict[str, str]:
        return WatcherCommandHandler.string_command_handlers()

    @staticmethod
    def json_command_handlers() -> dict[str, str]:
        return WatcherCommandHandler.json_command_handlers()

    async def _create_policy_jobs(self, fields: dict[str, Any], preferred_job_id: str | None = None) -> list[str]:
        """Create homogeneous destinations once, preserving watcher metadata."""
        from sever.services.subtitle_policy import resolve_subtitle_policy_groups, policy_series_key
        channels = self._parse_target_channels(fields.get("target_channels"))
        groups = sorted(
            await resolve_subtitle_policy_groups(self._redis, channels),
            key=lambda group: (0 if group[0] == "boxblur" else 1, group[0]),
        )
        url = str(fields.get("source_url") or fields.get("video_url") or "").strip()
        source_id = str(fields.get("source_id") or fields.get("series_key") or "")
        identity = url or str(
            preferred_job_id or fields.get("video_identity") or fields.get("identity")
            or fields.get("bvid") or ""
        ).strip()
        if not identity:
            raise ValueError("Watcher policy jobs require a stable source URL or video identity")
        manual = fields.get("manual_short_film") == "true"
        if manual:
            identity = f"{source_id}:{fields['video_identity']}"
        digest = hashlib.sha256(identity.encode()).hexdigest()[:16]
        base_key = f"job:active_source:{digest}"
        legacy = await self._redis.get(base_key) if url and not manual else None
        if legacy:
            legacy = legacy.decode() if isinstance(legacy, bytes) else str(legacy)
            old = await self._blackboard.get_job_fields(legacy)
            if old and await self._blackboard.job_is_active(legacy):
                old_channels = self._parse_target_channels(old.get("target_channels"))
                if not old_channels or set(old_channels).intersection(channels):
                    raise ValueError("Active legacy source job conflicts with subtitle policy; finish it before resubmitting")
        # Validate existing destinations before reserving or enqueueing any lane.
        for policy, targets in groups:
            existing = await self._redis.get(f"{base_key}:{policy}") if url else None
            if existing:
                existing = existing.decode() if isinstance(existing, bytes) else str(existing)
                old = await self._blackboard.get_job_fields(existing)
                if old and set(self._parse_target_channels(old.get("target_channels"))) != set(targets):
                    raise ValueError("Existing policy job has different destinations")
        reservation_keys = [f"job:watcher_policy_group:{digest}:{policy}" for policy, _ in groups]
        active_alias_keys = [f"{base_key}:{policy}" for policy, _ in groups]
        persisted_ids: list[str] = []
        if preferred_job_id:
            primary = await self._blackboard.get_job_fields(preferred_job_id)
            if primary.get("watcher_policy_group_reserved") == "true":
                try:
                    persisted_ids = [str(jid) for jid in json.loads(primary.get("policy_job_ids") or "[]")]
                except (TypeError, ValueError):
                    persisted_ids = []
                if persisted_ids and (len(persisted_ids) != len(groups) or persisted_ids[0] != preferred_job_id):
                    raise ValueError("Existing watcher policy group has an incomplete lane-ID reservation")
                prior_targets = self._parse_target_channels(primary.get("policy_target_channels"))
                if prior_targets and set(prior_targets) != set(channels):
                    raise ValueError("Existing watcher policy group has different destinations")
        candidates = persisted_ids or [
            str(preferred_job_id) if index == 0 and preferred_job_id else str(uuid.uuid4())
            for index in range(len(groups))
        ]
        # Reserve every lane ID atomically before creating hashes or pushing any
        # queue item. A concurrent delivery therefore observes the same group.
        canonical_targets = [json.dumps(sorted(set(map(str, targets))), separators=(",", ":")) for _, targets in groups]
        job_ids = await reserve_policy_lane_ids(
            self._redis, reservation_keys, active_alias_keys, candidates, canonical_targets,
        )
        if persisted_ids and job_ids != persisted_ids:
            raise ValueError("Watcher lane reservation conflicts with the persisted policy job IDs")
        result: list[str] = []
        enqueue_ids: list[str] = []
        for index, (policy, targets) in enumerate(groups):
            jid = job_ids[index]
            old = await self._blackboard.get_job_fields(jid)
            if old and set(self._parse_target_channels(old.get("target_channels"))) != set(targets):
                raise ValueError("Existing policy job has different destinations")
            lane = dict(fields)
            lane.update(job_id=jid, subtitle_policy=policy, target_channels=json.dumps(targets))
            lane["policy_target_channels"] = json.dumps(channels)
            lane["watcher_policy_group_reserved"] = "true"
            languages = await self._resolve_target_languages(targets)
            lane["target_languages"] = json.dumps(languages)
            seed_language_stage_states(lane, languages)
            if targets and lane.get("series_key"):
                lane["series_key"] = policy_series_key(lane["series_key"], policy)
            if old:
                if old.get("watcher_policy_group_reserved") == "true":
                    # Preserve live workflow status if the previous queue push
                    # succeeded but its response was lost.
                    await self._blackboard.set_job_fields(jid, {
                        "policy_job_ids": json.dumps(job_ids),
                        "policy_target_channels": json.dumps(channels),
                    })
                    enqueue_ids.append(jid)
            else:
                await self._blackboard.create_job_record(jid, lane, if_absent=True)
                enqueue_ids.append(jid)
            result.append(jid)
        for jid in result:
            await self._blackboard.set_job_fields(jid, {"policy_job_ids": json.dumps(result)})
            if source_id:
                await self._redis.sadd(watcher_source_jobs_key(source_id), jid)
        # All hashes and the full ID list are durable before the first push.
        for jid in enqueue_ids:
            await enqueue_job_init_once(self._redis, jid)
        return result

    async def _refresh_policy_item(self, video: dict[str, Any]) -> bool:
        """Tracked sibling failures never recreate already uploaded destinations."""
        if not video.get("job_ids"):
            return False
        jobs = [await self._blackboard.get_job_fields(jid) for jid in watcher_video_item_job_ids(video)]
        if any(not job for job in jobs):
            video.update(watcher_status="blocked", block_reason="missing subtitle-policy sibling; reconcile manually")
        elif all(str(job.get("status")) in {"uploaded", "completed"} for job in jobs):
            video.update(watcher_status="completed", status="completed")
            video.pop("block_reason", None)
        elif any(
            job.get("recovery_terminal") == "true"
            or str(job.get("status")) in {
                "failed",
                "cancelled",
                JobStatus.UPLOAD_FAILED.value,
            }
            for job in jobs
        ):
            video.update(watcher_status="blocked", block_reason="subtitle-policy sibling failed; retry that job explicitly")
        else:
            video.update(watcher_status="running", status="running")
        return True

    async def _create_job_from_command(self, payload: dict[str, Any]) -> None:
        """Create a pipeline job from a command payload — delegates to handler."""
        await self._cmd_handler._create_job_from_command(payload)

    async def run(self) -> None:
        """Chạy song song vòng lặp lệnh và vòng lặp định kỳ."""
        logger.info("WatcherWorker V2 started")

        # Chạy đồng thời:
        # 1. Consumer: Lắng nghe lệnh từ Redis (SCAN_ALL, SCAN:source_id)
        # 2. Periodic: Tự động quét và nhỏ giọt theo thời gian
        await asyncio.gather(
            self._queue_consumer_loop(),
            self._periodic_loop(),
            return_exceptions=True,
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
        """Parse and dispatch a queued command — delegates to command handler."""
        await self._cmd_handler.handle_queue_command(msg)

    async def _periodic_loop(self) -> None:
        """Vòng lặp tự động quét nguồn và nhỏ giọt việc."""
        while self._running:
            try:
                # 1. Nhỏ giọt (Drip-feed)
                await self._drip_feed_all()
                await self._drip_short_films_all()
                await self._reconcile_stale_running_items()

                # 2. Quét tìm video mới cho các nguồn đến hạn
                await self._scan_expired_sources()
                await self._scan_short_films_all()

            except Exception as e:
                logger.error("Watcher periodic loop error: %s", e)

            # Kiểm tra mỗi 1 phút để đảm bảo tính thời gian thực
            await asyncio.sleep(60)

    async def _reconcile_stale_running_items(self) -> None:
        """Reset queue items whose job hash was pruned but status stayed running.

        Chỉ xử lý item `running` có job_id mà Redis không còn job hash. Job còn
        hash (kể cả failed/uploaded) không bị đụng vào để tránh upload trùng.
        """
        now_mono = time.monotonic()
        if now_mono - self._last_reconcile_at < RECONCILE_INTERVAL_SECONDS:
            return
        self._last_reconcile_at = now_mono

        now_wall = datetime.now(timezone.utc)
        for sid_raw in await self._redis.smembers(playlist_sources_all()):
            sid = sid_raw.decode() if isinstance(sid_raw, bytes) else str(sid_raw)
            key = playlist_source_queue_key(sid)
            raw_items = await self._redis.lrange(key, 0, -1)
            if not raw_items:
                continue

            rewritten: list[str] = []
            reset = 0
            for raw in raw_items:
                original = raw.decode() if isinstance(raw, bytes) else str(raw)
                item = decode_watcher_video_item(raw)
                status = str(item.get("watcher_status") or item.get("status") or "queued").strip().lower()
                if await self._refresh_policy_item(item):
                    rewritten.append(encode_watcher_video_item(item))
                    reset += 1
                    continue
                jid = str(item.get("job_id") or "").strip()
                if status != "running" or not jid:
                    rewritten.append(original)
                    continue
                if await self._blackboard.get_job_fields(jid):
                    rewritten.append(original)
                    continue

                started = str(item.get("started_at") or "")
                stale = True
                if started:
                    try:
                        started_at = datetime.fromisoformat(started.replace("Z", "+00:00"))
                        if started_at.tzinfo is None:
                            started_at = started_at.replace(tzinfo=timezone.utc)
                        stale = (now_wall - started_at).total_seconds() > STALE_RUNNING_MAX_AGE_SECONDS
                    except ValueError:
                        stale = True
                if not stale:
                    rewritten.append(original)
                    continue

                item["watcher_status"] = "queued"
                item["status"] = "queued"
                for field in ("job_id", "id", "started_at", "block_reason", "last_error"):
                    item.pop(field, None)
                rewritten.append(encode_watcher_video_item(item))
                reset += 1

            if reset:
                await self._watcher_state.rewrite_source_queue(sid, rewritten)
                logger.warning("Watcher: reset %d stale running item(s) for %s", reset, sid)

    def _source_service_for(self, url: str):
        """Factory chọn provider theo link; mặc định giữ nguyên service Bilibili."""
        if detect_source_provider(url) == "iqiyi":
            return IqiyiSourceService()
        return self._source_service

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

            # Skip disabled/paused/archived sources and short film sources.
            if source.get("status", "").strip().lower() in {"disabled", "paused", "archived"}:
                continue
            if self._is_short_film_source(source):
                continue

            if self._source_scan_due(source):
                await self._scan_source(sid)

    @staticmethod
    def _source_scan_interval(source: dict) -> int:
        try:
            return max(60, int(source.get("scan_interval") or DEFAULT_SCAN_INTERVAL))
        except (TypeError, ValueError):
            return DEFAULT_SCAN_INTERVAL

    def _source_scan_due(self, source: dict) -> bool:
        raw = source.get("next_scan_at") or source.get("last_scan")
        if not raw:
            return True
        try:
            due = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            if not due.tzinfo:
                due = due.replace(tzinfo=timezone.utc)
            if not source.get("next_scan_at"):
                due += timedelta(seconds=self._source_scan_interval(source))
            return datetime.now(timezone.utc) >= due
        except (AttributeError, ValueError):
            return True

    @asynccontextmanager
    async def _scan_with_status(self, key: str, source: dict, url: str, force: bool):
        if not force and not self._source_scan_due(source):
            yield None
            return
        token = uuid.uuid4().hex
        lock = f"{key}:scan_lock"
        if not await self._blackboard.acquire_lock("watcher_scan", lock, token, 150):
            yield None
            return
        try:
            latest = await self._redis.hgetall(key)
            metadata = {
                k.decode() if isinstance(k, bytes) else k: v.decode() if isinstance(v, bytes) else v
                for k, v in latest.items()
            }
            metadata = {**source, **metadata}
            if not force and not self._source_scan_due(metadata):
                yield None
                return
            try:
                videos = await asyncio.wait_for(self._source_service_for(url).discover_videos(url), timeout=90)
            except Exception as exc:
                try:
                    failures = max(0, int(metadata.get("scan_failures") or 0)) + 1
                except (ValueError, TypeError):
                    failures = 1
                delay = min(300 * (2 ** min(failures - 1, 4)), 3600)
                now = datetime.now(timezone.utc)
                reason = str(exc)[:160] if isinstance(exc, ScraperUnavailableError) else type(exc).__name__
                logger.warning("Watcher: source %s unavailable (%s); retry in %ds", key, reason, delay)
                await self._watcher_state.update_scan_metadata(key, {
                    "health": "error", "last_error": reason, "last_error_at": now.isoformat(),
                    "scan_failures": str(failures), "next_scan_at": (now + timedelta(seconds=delay)).isoformat(),
                })
                yield None
                return
            yield videos
            now = datetime.now(timezone.utc)
            await self._watcher_state.update_scan_metadata(key, {
                "health": "ok" if videos else "empty", "last_error": "", "scan_failures": "0",
                "last_scan": now.isoformat(),
                "next_scan_at": (now + timedelta(seconds=self._source_scan_interval(metadata))).isoformat(),
            })
        finally:
            await self._blackboard.release_lock("watcher_scan", lock, token)

    async def _scan_all_sources(self) -> None:
        """Quét tất cả các nguồn lập tức."""
        source_ids = await self._redis.smembers(playlist_sources_all())
        for sid_raw in source_ids:
            sid = sid_raw.decode() if isinstance(sid_raw, bytes) else str(sid_raw)
            await self._scan_source(sid, force=True)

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

        async with self._scan_with_status(key, source, url, force) as videos:
            if not videos:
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
                "pending_count": str(queue_len),
                "health": "ok",
                "last_error": "",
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
        # Lazy backfill: if index is empty, only attempt backfill if sentinel key indicates never backfilled
        backfilled_key = f"watcher:source:{source_id}:backfilled"
        if not job_ids_raw and not await self._redis.exists(backfilled_key):
            await self._backfill_source_job_index(source_id, jobs_key)
            await self._redis.set(backfilled_key, "1")
            job_ids_raw = await self._redis.smembers(jobs_key)
        for raw_job_id in job_ids_raw:
            raw_str = raw_job_id.decode() if isinstance(raw_job_id, bytes) else str(raw_job_id)
            job_id = raw_str.removeprefix("job:")
            data = await self._blackboard.get_job_fields(job_id)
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
                    clean_id = raw.removeprefix("job:")
                    await self._redis.sadd(jobs_key, clean_id)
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
            try:

                data = await self._redis.hgetall(playlist_source_key(sid))
                if not data: continue
                source = {k.decode(): v.decode() for k, v in data.items()}

                is_short_film = self._is_short_film_source(source)

                # Cap concurrent active pipeline jobs per source to prevent I/O storm
                if is_short_film:
                    active_count = 0
                    jobs_key = watcher_source_jobs_key(sid)
                    for raw_job_id in await self._redis.smembers(jobs_key):
                        jid = (raw_job_id.decode() if isinstance(raw_job_id, bytes) else str(raw_job_id)).removeprefix("job:")
                        st = await self._blackboard.get_job_status(jid)
                        if st and st.value in {"pending", "running"}:
                            active_count += 1
                    max_short_film_active = 2
                    allowed = max(0, max_short_film_active - active_count)
                    if allowed > 0:
                        await self._drip_feed_source(sid, limit=allowed)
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
            except Exception:
                logger.exception("Watcher: drip feed failed for source %s; continuing other sources", sid)

    async def _resolve_target_languages(self, target_channels: list[str]) -> list[str]:
        if not target_channels:
            return ["vi"]
        languages: set[str] = set()
        for cid in target_channels:
            try:
                from sever.workers.publish_bridge import get_upload_target
                target = await get_upload_target(cid)
                if target:
                    languages.add(str(target.get("language") or "vi").lower())
            except Exception:
                languages.add("vi")
        return sorted(languages) if languages else ["vi"]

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
        intro_trim = job_data.get("intro_trim_seconds") or video.get("intro_trim_seconds") or source_data.get("intro_trim_seconds")
        if intro_trim:
            try:
                val = float(intro_trim)
                if val > 0:
                    config["intro_trim_seconds"] = str(val)
            except (ValueError, TypeError):
                pass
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
        if not self._parse_target_channels(config.get("target_channels")):
            return "missing target_channels"
        return ""

    @staticmethod
    def _known_upload_channel_ids() -> set[str]:
        try:
            from sever.data.db import BrowserProfilesDB

            profiles = BrowserProfilesDB.list(type_filter="upload") + BrowserProfilesDB.list(type_filter="oauth")
            return {str(p["id"]) for p in profiles}
        except Exception:
            return set()

    def _effective_target_channels(self, source_data: dict[str, Any], video: dict[str, Any], job_data: dict[str, Any]) -> list[str]:
        resolved: list[str] = []
        for data in (job_data, video, source_data):
            if data.get("channel_id"):
                resolved = [str(data["channel_id"])]
                break
            parsed = self._parse_target_channels(data.get("target_channels"))
            if parsed:
                resolved = parsed
                break
        if not resolved:
            return []
        known = self._known_upload_channel_ids()
        if not known:
            return resolved
        valid = [cid for cid in resolved if cid in known]
        dropped = [cid for cid in resolved if cid not in known]
        if dropped:
            # A channel deleted in the UI still lives in hunter history and
            # source configs; carrying it into new jobs made publish fail the
            # whole job ("Upload target not found: yt-default").
            logger.warning("watcher: dropping channels missing from browser_profiles: %s", dropped)
            try:
                from sever.notify.webhook import notify_soon

                notify_soon(
                    f"watcher: bỏ target không còn tồn tại {dropped}",
                    title="Stale upload target",
                )
            except Exception:
                pass
        return valid

    async def _resolve_short_film_defaults(self) -> tuple[str, list[str]]:
        """Fallback resolution: first upload profile for target_channels.

        Render profiles are no longer a source of truth; per-channel config is.
        Returns an empty render-profile id plus the first upload channel for
        target_channels (so a source with no channels can still be dripped).
        """
        rp = ""
        tc: list[str] = []
        try:
            from sever.data.db import BrowserProfilesDB
            ups = BrowserProfilesDB.list(type_filter="upload")
            if ups:
                tc = [str(ups[0]["id"])]
        except Exception:
            pass
        return rp, tc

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
            if await self._refresh_policy_item(video):
                rewritten_items.append(encode_watcher_video_item(video))
                continue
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
                if job_data.get("recovery_terminal") == "true":
                    rewritten_items.append(raw_item)
                    continue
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
                    target_langs = await self._resolve_target_languages(
                        self._parse_target_channels(config.get("target_channels"))
                    )
                    config["target_languages"] = json.dumps(target_langs)
                    updates.update(config)
                    seed_language_stage_states(updates, target_langs)
                    if source_options.get("series_title_reuse") is True:
                        updates["series_title_reuse"] = "true"
                    if (await self._blackboard.get_job_fields(str(existing_job_id))).get("recovery_terminal") == "true":
                        rewritten_items.append(raw_item)
                        continue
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

            bvid = str(video.get("bvid") or "")
            url = video.get("url")
            if not bvid and not url:
                logger.warning("Watcher: playlist item has no bvid or url, skipping")
                continue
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
            target_langs = await self._resolve_target_languages(
                self._parse_target_channels(config.get("target_channels"))
            )
            config["target_languages"] = json.dumps(target_langs)
            job_fields = build_job_creation_fields(url or "", title=title, now=now)
            job_fields.update({
                "job_id": job_id,
                "source_id": source_id,
                "bvid": bvid,
                "video_identity": video.get("identity", bvid),
                "episode_number": str(video.get("episode", 0)),
                "source_kind": "watcher",
                "download_type": "video",
            })
            if detect_source_provider(str(url or ""), source_data.get("source_type")) == "iqiyi":
                # Same lifecycle as Bilibili: persist the job before any media I/O.
                job_fields.update({
                    "platform": "iqiyi",
                    "series_key": source_id,
                    "source_provider": "iqiyi",
                    "series_mode": "episode",
                    "album_id": str(video.get("album_id") or source_data.get("album_id") or ""),
                })
            if self._is_short_film_source(source_data):
                job_fields["content_type"] = "short_film"
                job_fields["source_type"] = "short_film"
                job_fields["series_key"] = source_id
            job_fields.update(config)
            seed_language_stage_states(job_fields, target_langs)
            if source_options.get("series_title_reuse") is True:
                job_fields["series_title_reuse"] = "true"

            from sever.config.runtime_settings import get_render_config, snapshot_workflow_mode
            snapshot_workflow_mode(job_fields, await get_render_config(
                str(job_fields.get("render_profile_id") or job_fields.get("profile_id") or "0")
            ))
            job_ids = await self._create_policy_jobs(job_fields, job_id)
            job_id = job_ids[0]
            video["job_ids"] = job_ids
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
        def _query():
            with get_db() as conn:
                row = conn.execute(
                    "SELECT id, url, name, voice_id, target_channels, excluded_episodes, intro_trim_seconds, manual_episodes, status "
                    "FROM short_film_sources WHERE id = ?",
                    (source_id,),
                ).fetchone()
                if row is None:
                    return None
                return {
                    "id": row["id"],
                    "url": row["url"],
                    "name": row["name"],
                    "voice_id": row["voice_id"],
                    "target_channels": row["target_channels"] or "[]",
                    "excluded_episodes": row["excluded_episodes"] or "[]",
                    "manual_episodes": row["manual_episodes"],
                    "intro_trim_seconds": float(row["intro_trim_seconds"] or 0.0) if "intro_trim_seconds" in row.keys() else 0.0,
                    "status": row["status"],
                }
        return await asyncio.to_thread(_query)

    async def _short_film_sources(self) -> list[dict[str, Any]]:
        def _query():
            with get_db() as conn:
                rows = conn.execute(
                    "SELECT id, url, name, voice_id, target_channels, intro_trim_seconds, status "
                    "FROM short_film_sources ORDER BY created_at"
                ).fetchall()
                return [
                    {
                        "id": row["id"],
                        "url": row["url"],
                        "name": row["name"],
                        "voice_id": row["voice_id"],
                        "target_channels": row["target_channels"] or "[]",
                        "intro_trim_seconds": float(row["intro_trim_seconds"] or 0.0) if "intro_trim_seconds" in row.keys() else 0.0,
                        "status": row["status"],
                    }
                    for row in rows
                ]
        return await asyncio.to_thread(_query)

    async def _update_short_film_status(self, source_id: str, status: str) -> None:
        def _update():
            with get_db() as conn:
                conn.execute(
                    "UPDATE short_film_sources SET status = ?, updated_at = ? WHERE id = ?",
                    (status, datetime.now(timezone.utc).isoformat(), source_id),
                )
                conn.commit()
        await asyncio.to_thread(_update)

    async def _scan_short_films_all(self) -> None:
        for source in await self._short_film_sources():
            await self._scan_short_film_source(str(source["id"]))

    async def _scan_short_film_source(self, source_id: str, *, force: bool = False) -> None:
        source = await self._short_film_source(source_id)
        if not source:
            logger.warning("Watcher: Short film source %s not found", source_id)
            return
        if source.get("manual_episodes") is not None:
            return
        url = str(source.get("url") or "")
        if not url:
            return
        logger.info("Watcher: 🎬 Scanning short film %s (%s)", source_id, url)
        async with self._scan_with_status(f"watcher:short_film:{source_id}:scan", source, url, force) as videos:
            if videos is None:
                return
            if not videos:
                await self._update_short_film_status(source_id, "empty")
                return
            queue_key = self._short_film_queue_key(source_id)
            seen_key = self._short_film_seen_key(source_id)
            queued_raw = await self._redis.lrange(queue_key, 0, -1)
            tracked = set()
            for raw in queued_raw:
                item = decode_watcher_video_item(raw)
                tracked.update(watcher_video_item_ids(item))
            # Filter quảng cáo / tập lẻ không phải series theo excluded_episodes
            # (cùng parser với FinalConcatWorker._excluded_episodes)
            excluded_set = parse_excluded_episodes(source.get("excluded_episodes"))
            # Also auto-skip quảng cáo title chứa "评论区置顶" / "免费看全集" nếu không có config rõ
            new_count = 0
            for order_index, video in enumerate(sorted(videos, key=lambda v: v.get("episode", 999999))):
                ep_num = int(video.get("episode") or 0)
                if ep_num in excluded_set:
                    logger.info("Watcher: Short film %s skip excluded episode %s (%s)", source_id, ep_num, video.get("title","")[:40])
                    continue
                # Auto-filter quảng cáo nếu title chứa marker quảng cáo
                title = str(video.get("title") or "")
                if "评论区置顶" in title or "免费看全集" in title:
                    if ep_num not in excluded_set:
                        # Log nhưng vẫn cho phép nếu user không exclude — để user tự quyết
                        logger.debug("Watcher: Short film %s episode %s looks like ad: %s", source_id, ep_num, title[:30])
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
            await self._update_short_film_status(source_id, "queued")
            logger.info("Watcher: Short film %s found %d new videos (excluded %s)", source_id, new_count, sorted(excluded_set) if excluded_set else "none")

    async def _drip_short_films_all(self) -> None:
        for source in await self._short_film_sources():
            sid = str(source["id"])
            # Short film: process ALL queued episodes at once, no drip interval.
            # Episodes are discovered by a single scan; non-TikTok targets later
            # concat episodes into one video, TikTok uploads each individually.
            try:
                await self._drip_short_film_source(sid, limit=None)
            except Exception:
                logger.exception("Watcher: short film drip failed for %s; continuing other sources", sid)

    async def _drip_short_film_source(self, source_id: str, limit: int | None = 1) -> None:
        source = await self._short_film_source(source_id)
        if not source:
            return
        if source.get("manual_episodes") is None:
            await self._drip_short_film_queue(source, limit)
            return
        # Command and periodic loops can both activate this source.
        token = uuid.uuid4().hex
        if not await self._blackboard.acquire_lock("shortfilm_drip", source_id, token, ttl=600):
            return
        try:
            source = await self._short_film_source(source_id)
            if source:
                await self._drip_short_film_queue(source, limit)
        finally:
            await self._blackboard.release_lock("shortfilm_drip", source_id, token)

    async def _drip_short_film_queue(self, source: dict[str, Any], limit: int | None) -> None:
        source_id = str(source["id"])
        queue_key = self._short_film_queue_key(source_id)
        queued_items = await self._redis.lrange(queue_key, 0, -1)
        manual_episodes = source.get("manual_episodes")
        if manual_episodes is not None and source.get("status") == "pending":
            if not queued_items:
                excluded = parse_excluded_episodes(source.get("excluded_episodes"))
                queued_items = [
                    encode_watcher_video_item(item)
                    for item in json.loads(manual_episodes) if item["episode"] not in excluded
                ]
                await self._watcher_state.push_queue_items(queue_key, queued_items)
            await self._update_short_film_status(source_id, "queued" if queued_items else "empty")
        rewritten: list[str] = []
        pushed = 0
        target_channels = self._parse_target_channels(source.get("target_channels"))
        render_profile_id = str(source.get("render_profile_id") or "")
        voice_id = str(source.get("voice_id") or "")
        # Auto-resolve missing target_channels from first available upload profile.
        if not target_channels:
            _, target_channels = await self._resolve_short_film_defaults()
            if manual_episodes is not None and target_channels and queued_items:
                def _save_targets() -> None:
                    with get_db() as conn:
                        conn.execute("UPDATE short_film_sources SET target_channels = ? WHERE id = ?",
                                     (json.dumps(target_channels), source_id))
                        conn.commit()
                await asyncio.to_thread(_save_targets)
        from sever.config.runtime_settings import get_default_render_config, get_render_config
        if render_profile_id:
            profile_config = await get_render_config(render_profile_id)
        else:
            profile_config = await get_default_render_config()
        for raw_item in queued_items:
            video = decode_watcher_video_item(raw_item)
            if await self._refresh_policy_item(video):
                rewritten.append(encode_watcher_video_item(video))
                continue
            status = str(video.get("watcher_status") or video.get("status") or "queued").lower()
            if status not in {"queued", "blocked"}:
                rewritten.append(encode_watcher_video_item(video))
                continue
            if limit is not None and pushed >= limit:
                rewritten.append(encode_watcher_video_item(video))
                continue
            if not target_channels:
                reason = "missing target_channels"
                if status != "blocked" and not rewritten:
                    logger.warning("Watcher: short film %s items blocked — %s", source_id, reason)
                video["watcher_status"] = "blocked"
                video["block_reason"] = reason
                rewritten.append(encode_watcher_video_item(video))
                continue
            bvid = video.get("bvid")
            url = video.get("url")
            if not bvid and not url:
                logger.warning("Watcher: short film item has no bvid or url, skipping")
                continue
            title = video.get("title")
            job_id = str(uuid.uuid4())
            now = datetime.now(tz=timezone.utc).isoformat()
            target_langs = await self._resolve_target_languages(target_channels)
            fields = build_job_creation_fields(url or "", title=title, now=now)
            fields.update({
                "job_id": job_id,
                "source_id": source_id,
                "series_key": source_id,
                "bvid": bvid,
                "video_identity": video.get("identity", bvid),
                "episode_number": str(video.get("episode", 0)),
                "source_kind": "short_film",
                "download_type": "video",
                # Manual series publish each episode like playlists, without full-series concat.
                "content_type": "playlist" if manual_episodes is not None else "short_film",
                "source_type": "short_film",
                "render_profile_id": render_profile_id,
                "target_channels": json.dumps(target_channels),
                "target_languages": json.dumps(target_langs),
            })
            if manual_episodes is not None:
                fields["manual_short_film"] = "true"
            if profile_config:
                if profile_config.get("video"):
                    fields["video_config"] = json.dumps(profile_config["video"])
                fields["render_config"] = json.dumps(profile_config)
            if voice_id:
                fields["voice_id"] = voice_id
            intro_trim_seconds = float(source.get("intro_trim_seconds") or 0.0)
            if intro_trim_seconds > 0:
                fields["intro_trim_seconds"] = str(intro_trim_seconds)
            seed_language_stage_states(fields, target_langs)
            from sever.config.runtime_settings import snapshot_workflow_mode
            snapshot_workflow_mode(fields, profile_config or {})
            job_ids = await self._create_policy_jobs(fields, job_id)
            job_id = job_ids[0]
            video["job_ids"] = job_ids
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
            await self._update_short_film_status(source_id, "running")
            logger.info("Watcher: 🚀 Activated %d short film episode(s) for %s", pushed, source_id)

    def _is_short_film_source(self, source: dict[str, Any]) -> bool:
        return (
            str(source.get("short_film_mode", "false")).lower() == "true"
            or str(source.get("source_type", "")).lower() == "short_film"
        )
