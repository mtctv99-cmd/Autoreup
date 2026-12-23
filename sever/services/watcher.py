from __future__ import annotations

import hashlib
import json
import logging
import re
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import redis.asyncio as aioredis
from pydantic import BaseModel, Field

from sever.api.services.profiles import ProfileService
from sever.config.runtime_settings import get_render_config
from sever.core.blackboard import BlackboardClient
from sever.core.watcher_state import WatcherStateClient
from sever.core.keys import (
    playlist_source_key,
    playlist_sources_all,
    playlist_source_queue_key,
    playlist_source_seen_key,
    watcher_queue,
    watcher_source_jobs_key,
)
from sever.workers.watcher_worker import (
    decode_watcher_video_item,
    encode_watcher_video_item,
    watcher_video_item_ids,
    watcher_video_item_job_id,
)
from sever.services.watcher_job_queue import enqueue_job_init_once, reserve_policy_lane_ids

logger = logging.getLogger(__name__)

_RELEASE_WATCHER_ACTIVATION_LOCK = """
if redis.call('get', KEYS[1]) == ARGV[1] then
    return redis.call('del', KEYS[1])
end
return 0
"""


class PlaylistCreateRequest(BaseModel):
    url: str
    name: Optional[str] = None
    profile_id: str = ""
    target_channels: List[str] = Field(default_factory=list)
    active: bool = True
    scan_interval: int = 1800
    drip_interval: int = 86400
    options: Dict[str, Any] = Field(default_factory=dict)
    source_type: str = ""


class WatcherCommandRequest(BaseModel):
    command: str
    args: Optional[str] = None
    payload: Optional[Dict[str, Any]] = None


class WatcherService:
    def __init__(self, redis: aioredis.Redis) -> None:
        self._redis = redis
        self._watcher_state = WatcherStateClient(redis)
        self._blackboard = BlackboardClient(redis)

    async def list_playlists(self) -> List[Dict[str, Any]]:
        playlist_ids = await self._watcher_state.list_all_sources()
        playlists = []
        for pid in playlist_ids:
            data = await self._watcher_state.get_source_metadata(pid)
            if data:
                # Check for cached translated title if series_title_reuse or translated
                cached_title = await self._blackboard.get_series_title(pid)
                if cached_title and not data.get("title"):
                    data["title"] = cached_title
                playlists.append(data)
        return playlists

    async def get_playlist_videos(self, playlist_id: str, limit: int = 100) -> List[Dict[str, Any]]:
        videos: list[dict[str, Any]] = []
        seen_ids: set[str] = set()

        async for key in self._scan_keys("job:*"):
            if await self._redis.type(key) != b"hash":
                continue
            data = await self._blackboard.get_job_fields(key.split(":", 1)[1])
            if data.get("source_id") != playlist_id and data.get("series_key") != playlist_id:
                continue
            video_id = str(data.get("job_id") or key.split(":", 1)[1])
            data.setdefault("id", video_id)
            data.setdefault("job_id", video_id)
            videos.append(data)
            seen_ids.add(video_id)

        queued_items = await self._watcher_state.get_source_queue_items(playlist_id, end=max(limit - 1, 0))
        for raw_item in queued_items:
            try:
                queued = json.loads(raw_item)
            except json.JSONDecodeError:
                queued_id = raw_item.strip()
                if queued_id in seen_ids:
                    continue
                data = await self._blackboard.get_job_fields(queued_id)
                if data:
                    data.setdefault("id", queued_id)
                    data.setdefault("job_id", queued_id)
                    videos.append(data)
                continue

            queued_id = str(queued.get("job_id") or queued.get("id") or queued.get("identity") or queued.get("bvid") or "")
            if queued_id and queued_id in seen_ids:
                continue
            queued.setdefault("id", queued_id)
            queued.setdefault("job_id", queued_id)
            queued.setdefault("status", "queued")
            queued.setdefault("source_id", playlist_id)
            # Normalize both spellings so job hashes and queued records agree.
            duration = queued.get("duration_seconds") or queued.get("duration")
            if duration is not None:
                queued["duration"] = duration
                queued["duration_seconds"] = duration
            videos.append(queued)

        videos.sort(key=self._playlist_video_sort_key)
        return videos[:limit]


    async def update_playlist(self, playlist_id: str, updates: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        current = await self._watcher_state.get_source_metadata(playlist_id)
        if not current:
            return None

        for k, v in updates.items():
            if isinstance(v, bool):
                current[k] = "true" if v else "false"
            elif isinstance(v, (int, float)):
                current[k] = str(v)
            elif isinstance(v, dict):
                current[k] = json.dumps(v)
            else:
                current[k] = str(v)

        await self._watcher_state.update_source_metadata(playlist_id, current)
        await self.send_command("SCAN", args=playlist_id)
        return current

    async def update_video_config(self, playlist_id: str, video_id: str, updates: Dict[str, Any]) -> bool:
        mapping = self._video_config_mapping(updates)
        if not mapping:
            return False

        key = f"job:{video_id}"
        if await self._redis.exists(key):
            await self._blackboard.set_job_fields(video_id, mapping)
            return True

        return await self._update_queued_video_config(playlist_id, video_id, mapping)

    def _video_config_mapping(self, updates: Dict[str, Any]) -> dict[str, str]:
        allowed_fields = {"profile_id", "channel_id", "voice_id", "target_channels"}
        mapping: dict[str, str] = {}
        for key, value in updates.items():
            if key not in allowed_fields:
                continue
            if isinstance(value, list):
                mapping[key] = json.dumps(value)
            else:
                mapping[key] = str(value)
        return mapping

    async def _update_queued_video_config(self, playlist_id: str, video_id: str, mapping: dict[str, str]) -> bool:
        queue_key = playlist_source_queue_key(playlist_id)
        queued_items = await self._redis.lrange(queue_key, 0, -1)
        rewritten_items: list[str] = []
        updated = False

        for raw_item in queued_items:
            queued = decode_watcher_video_item(raw_item)
            if video_id in watcher_video_item_ids(queued):
                queued.update(mapping)
                updated = True
            rewritten_items.append(encode_watcher_video_item(queued))

        if updated:
            await self._watcher_state.rewrite_source_queue(playlist_id, rewritten_items)
        return updated

    async def reorder_videos(self, playlist_id: str, video_ids: List[str]) -> bool:
        queue_key = playlist_source_queue_key(playlist_id)
        raw_items = await self._redis.lrange(queue_key, 0, -1)
        items = [decode_watcher_video_item(raw_item) for raw_item in raw_items]
        by_id: dict[str, dict[str, Any]] = {}
        for item in items:
            for item_id in watcher_video_item_ids(item):
                by_id[item_id] = item

        reordered: list[dict[str, Any]] = []
        used: set[int] = set()
        for video_id in video_ids:
            item = by_id.get(str(video_id))
            if item is None:
                continue
            marker = id(item)
            if marker in used:
                continue
            reordered.append(item)
            used.add(marker)

        for item in items:
            marker = id(item)
            if marker not in used:
                reordered.append(item)

        await self._watcher_state.rewrite_source_queue(
            playlist_id,
            [encode_watcher_video_item(item) for item in reordered],
        )
        return True

    async def remove_video_from_queue(self, playlist_id: str, video_id: str) -> bool:
        queue_key = playlist_source_queue_key(playlist_id)
        seen_key = playlist_source_seen_key(playlist_id)
        queued_items = await self._redis.lrange(queue_key, 0, -1)
        identities = {video_id}
        rewritten_items: list[str] = []

        for raw_item in queued_items:
            queued = decode_watcher_video_item(raw_item)
            item_ids = watcher_video_item_ids(queued)
            if video_id in item_ids:
                identities.update(item_ids)
                continue
            rewritten_items.append(encode_watcher_video_item(queued))

        await self._watcher_state.rewrite_source_queue(playlist_id, rewritten_items)
        await self._redis.srem(seen_key, *identities)
        return True

    async def create_reup_job(self, playlist_id: str, video_id: str, target_channels: List[str]) -> bool:
        """Serialize activation of one queued item, then reserve/enqueue its lanes."""
        lock_key = f"job:watcher_activation_lock:{video_id}"
        lock_token = uuid.uuid4().hex
        claimed = await self._redis.set(lock_key, lock_token, nx=True, ex=300)
        if not claimed:
            raise ValueError("This queued item is already being activated; retry after it completes")
        try:
            return await self._create_reup_job_locked(playlist_id, video_id, target_channels)
        finally:
            await self._redis.eval(_RELEASE_WATCHER_ACTIVATION_LOCK, 1, lock_key, lock_token)

    async def _create_reup_job_locked(self, playlist_id: str, video_id: str, target_channels: List[str]) -> bool:
        """Activate a queued item, splitting mixed destinations before enqueue."""
        data = await self._blackboard.get_job_fields(video_id)
        if not data:
            return False
        source = await self._watcher_state.get_source_metadata(playlist_id)
        raw_options = source.get("options", "{}")
        source_options = json.loads(raw_options) if isinstance(raw_options, str) else (raw_options or {})
        stored_targets = self._parse_target_channels(data.get("policy_target_channels")) if data.get("policy_target_channels") else []
        effective = stored_targets or self._effective_target_channels(data, target_channels, source)
        if stored_targets and target_channels and set(stored_targets) != set(target_channels):
            raise ValueError("This queued source already reserved a different destination group")
        from sever.services.subtitle_policy import resolve_subtitle_policy_groups, policy_series_key
        groups = sorted(
            await resolve_subtitle_policy_groups(self._redis, effective),
            key=lambda group: (0 if group[0] == "boxblur" else 1, group[0]),
        )
        now = datetime.now(tz=timezone.utc).isoformat()
        render_config_id = data.get("render_profile_id") or data.get("profile_id") or source.get("profile_id")
        voice_id = data.get("voice_id") or source.get("voice_id")
        try:
            target_languages = json.loads(data.get("target_languages") or '["vi"]')
        except (TypeError, ValueError):
            target_languages = ["vi"]
        from sever.api.services.jobs import STAGES
        from sever.core.contracts import seed_language_stage_states
        common = {
            "status": "pending", "updated_at": now, "source": f"watcher:{playlist_id}",
            "source_id": playlist_id, "download_type": "video",
        }
        if str(source.get("short_film_mode", "false")).lower() == "true" or str(source.get("source_type", "")).lower() == "short_film":
            common.update(content_type="short_film", source_type="short_film")
        if render_config_id: common["render_profile_id"] = str(render_config_id)
        if voice_id: common["voice_id"] = str(voice_id)
        if source_options.get("series_title_reuse") is True: common["series_title_reuse"] = "true"
        for stage in STAGES: common[f"{stage}_state"] = "pending"
        try:
            reserved_ids = json.loads(data.get("policy_job_ids") or "[]")
        except (TypeError, ValueError):
            reserved_ids = []
        if reserved_ids:
            ids = [str(jid) for jid in reserved_ids]
            if len(ids) != len(groups) or ids[0] != video_id:
                raise ValueError("Queued source has an incomplete subtitle-policy reservation")
        else:
            ids = [video_id] + [str(uuid.uuid4()) for _ in groups[1:]]
        reservation_digest = hashlib.sha256(video_id.encode("utf-8")).hexdigest()[:16]
        reservation_keys = [
            f"job:watcher_activation_policy_group:{reservation_digest}:{policy}"
            for policy, _ in groups
        ]
        alias_keys = [
            f"job:watcher_activation_policy_alias:{reservation_digest}:{policy}"
            for policy, _ in groups
        ]
        canonical_targets = [
            json.dumps(sorted(set(map(str, channels))), separators=(",", ":"))
            for _, channels in groups
        ]
        reserved_ids = await reserve_policy_lane_ids(
            self._redis, reservation_keys, alias_keys, ids, canonical_targets,
        )
        if reserved_ids[0] != video_id or (data.get("policy_job_ids") and reserved_ids != ids):
            raise ValueError("Queued source conflicts with its persisted subtitle-policy reservation")
        ids = reserved_ids
        enqueue_ids: list[str] = []
        for jid, (policy, channels) in zip(ids, groups):
            existing = await self._blackboard.get_job_fields(jid) if jid != video_id else data
            is_resume = existing.get("watcher_policy_group_reserved") == "true"
            if is_resume:
                fields = dict(existing)
                fields.update({
                    key: value for key, value in common.items()
                    if key not in {"status", *(f"{stage}_state" for stage in STAGES)}
                })
                fields.update(
                    job_id=jid,
                    subtitle_policy=policy,
                    target_channels=json.dumps(channels),
                    policy_target_channels=json.dumps(effective),
                    policy_job_ids=json.dumps(ids),
                    watcher_policy_group_reserved="true",
                    series_key=policy_series_key(playlist_id, policy),
                )
            else:
                fields = dict(data)
                fields.update(common, job_id=jid, subtitle_policy=policy,
                              target_channels=json.dumps(channels),
                              policy_target_channels=json.dumps(effective),
                              policy_job_ids=json.dumps(ids),
                              watcher_policy_group_reserved="true",
                              series_key=policy_series_key(playlist_id, policy))
                seed_language_stage_states(fields, target_languages)
            updates = {key: value for key, value in fields.items() if key != "status"} if is_resume else fields
            if jid == video_id or existing:
                await self._blackboard.set_job_fields(jid, updates)
            else:
                await self._blackboard.create_job_record(jid, fields, if_absent=True)
            await self._redis.sadd("jobs:all", jid)
            await self._redis.sadd("jobs:active", jid)
            await self._redis.sadd(watcher_source_jobs_key(playlist_id), jid)
            if not existing or is_resume or jid == video_id:
                enqueue_ids.append(jid)
        # The complete lane ID set and all lane hashes exist before the first
        # atomic push, so a retry can fill missing queue entries by ID.
        for jid in enqueue_ids:
            await enqueue_job_init_once(self._redis, jid)
        await self.remove_video_from_queue(playlist_id, video_id)
        logger.info("Watcher: activated policy jobs %s for %s", ids, video_id)
        return True

    def _effective_target_channels(self, job: dict[str, Any], target_channels: list[str], source: dict[str, Any]) -> list[str]:
        if job.get("channel_id"):
            return [str(job["channel_id"])]
        raw_job_channels = job.get("target_channels")
        if raw_job_channels:
            return self._parse_target_channels(raw_job_channels)
        if target_channels:
            return target_channels
        raw_source_channels = source.get("target_channels")
        if raw_source_channels:
            return self._parse_target_channels(raw_source_channels)
        return []

    def _parse_target_channels(self, value: Any) -> list[str]:
        if isinstance(value, list):
            return [str(item) for item in value]
        if isinstance(value, str):
            try:
                parsed = json.loads(value)
            except json.JSONDecodeError:
                return [value]
            if isinstance(parsed, list):
                return [str(item) for item in parsed]
            return [str(parsed)]
        return [str(value)]

    async def add_playlist(self, request: PlaylistCreateRequest) -> Dict[str, Any]:
        ctx = await self._resolve_source_context(request.url)
        playlist_id = self._resolve_id_from_context(request.url, ctx)
        name = request.name or f"Playlist {playlist_id}"

        source_type = self._resolve_source_type(request.source_type, "", request.url, ctx)
        logger.info("add_playlist: url=%s detected source_type=%s", request.url, source_type)

        target_channels = request.target_channels or await self._default_target_channels()
        render_config_id = await self._resolve_render_config_id(request.profile_id, target_channels)
        voice_id = str(request.options.get("voice_id") or "").strip() or await self._default_voice_id_for_channels_or_render_config(target_channels, render_config_id)
        existing = await self._watcher_state.get_source_metadata(playlist_id)
        now = datetime.now(tz=timezone.utc).isoformat()
        anchor_url = request.url
        canonical_source_url = str(ctx.get("source_url") or ctx.get("url") or request.url)
        anchor_video_id = str(ctx.get("bvid") or "")
        source_data = {
            "id": playlist_id,
            "url": canonical_source_url,
            "source_url": canonical_source_url,
            "anchor_url": anchor_url,
            "anchor_video_id": anchor_video_id,
            "name": name,
            "profile_id": render_config_id,
            "render_profile_id": render_config_id,
            "voice_id": voice_id,
            "target_channels": json.dumps(target_channels),
            "active": "true" if request.active else "false",
            "created_at": now,
            "scan_interval": str(request.scan_interval),
            "drip_interval": str(request.drip_interval),
            "source_type": source_type,
            "short_film_mode": "true" if source_type == "short_film" else "false",
            "status": "ready",
            "options": json.dumps(request.options),
        }

        await self._watcher_state.register_source(playlist_id, source_data)
        if not existing:
            await self.send_command("SCAN", args=playlist_id)
        return source_data

    async def _resolve_source_context(self, url: str) -> dict[str, Any]:
        from sever.services.iqiyi_source_service import IqiyiSourceService, album_identity

        if IqiyiSourceService.is_iqiyi_url(url):
            series = await IqiyiSourceService().get_series(url)
            return {
                "source": "iqiyi",
                "source_type": "iqiyi",
                "type": "series",
                "album_id": str(series["album_id"]),
                "series_identity": album_identity(str(series["album_id"])),
                "title": series.get("title", ""),
                "bvid": None,
                "url": series.get("resolved_url") or url,
            }
        try:
            from sever.services.bilibili_source_service import BilibiliSourceService

            return await BilibiliSourceService().resolve_source_context(url)
        except Exception as e:
            logger.warning("_resolve_source_context failed for %s: %s", url, e)
            return {}

    async def _default_target_channels(self) -> list[str]:
        profiles = await ProfileService(self._redis).list_browser_profiles(type_filter="upload")
        if profiles:
            channel_id = str(profiles[0]["id"])
            logger.warning("No target_channels specified; auto-selected first upload profile id=%s", channel_id)
            return [channel_id]
        return []

    async def _resolve_render_config_id(self, profile_id: str | None, target_channels: list[str] | None = None) -> str:
        requested = str(profile_id or "").strip()
        if requested:
            return requested
        # Auto-resolve from target_channels profile config if not explicitly requested
        if target_channels:
            from sever.workers.publish_bridge import get_upload_target
            for cid in target_channels:
                try:
                    target = await get_upload_target(cid)
                    if target and target.get("render_profile_id"):
                        return str(target["render_profile_id"])
                except Exception:
                    continue
        return "0"

    async def _default_voice_id_for_channels_or_render_config(
        self, target_channels: list[str] | None, render_config_id: str
    ) -> str:
        if target_channels:
            from sever.workers.publish_bridge import get_upload_target
            for cid in target_channels:
                try:
                    target = await get_upload_target(cid)
                    if target and target.get("voice_id"):
                        return str(target["voice_id"])
                except Exception:
                    continue
        return await self._default_voice_id_for_render_config(render_config_id)

    async def _default_voice_id_for_render_config(self, render_config_id: str) -> str:
        render_config = await get_render_config(render_config_id)
        tts_cfg = render_config.get("tts", {}) if isinstance(render_config.get("tts"), dict) else {}
        voice_id = str(tts_cfg.get("voice_id") or "").strip()
        return "" if voice_id == "auto" else voice_id

    def _source_type_from_context(self, url: str, ctx: dict[str, Any]) -> str:
        if ctx.get("sid") or ctx.get("is_multi_part"):
            return "short_film"
        return "playlist"

    @staticmethod
    def _resolve_source_type(request_source_type: str, download_type: str, url: str, ctx: dict[str, Any]) -> str:
        """User choice wins, except iQIYI links which must keep album identity."""
        if ctx.get("series_identity") or ctx.get("source_type") == "iqiyi":
            return "iqiyi"
        if request_source_type:
            return request_source_type
        if download_type in ("playlist", "short_film"):
            return download_type
        if ctx.get("sid") or ctx.get("is_multi_part"):
            return "short_film"
        return "playlist"

    def _resolve_id_from_context(self, url: str, ctx: dict[str, Any]) -> str:
        if ctx.get("series_identity"):
            return str(ctx["series_identity"])
        if ctx.get("sid"):
            return f"bili-series-{ctx['sid']}"
        if ctx.get("bvid"):
            return f"bili-video-{ctx['bvid']}"
        return self._resolve_id_from_url(url)

    def _url_requests_series(self, url: str) -> bool:
        return bool(re.search(r"(?:[?&]sid=|/lists/|/series/)", url))

    async def delete_playlist(self, playlist_id: str) -> bool:
        existing_data = await self._watcher_state.get_source_metadata(playlist_id)
        if not existing_data:
            return False

        raw_items = await self._watcher_state.get_source_queue_items(playlist_id)
        job_ids: list[str] = []
        for raw_item in raw_items:
            job_id = watcher_video_item_job_id(decode_watcher_video_item(raw_item))
            if job_id:
                job_ids.append(job_id)

        async for key in self._scan_keys("job:*"):
            if await self._redis.type(key) != b"hash":
                continue
            data = await self._blackboard.get_job_fields(key.split(":", 1)[1])
            if data.get("source_id") == playlist_id or data.get("series_key") == playlist_id:
                job_id = str(data.get("job_id") or key.split(":", 1)[1])
                if job_id not in job_ids:
                    job_ids.append(job_id)

        if job_ids:
            from sever.api.services.jobs import delete_job_payload

            for job_id in job_ids:
                await delete_job_payload(self._redis, job_id)
            await self._redis.srem("jobs:all", *job_ids)
            await self._redis.srem("jobs:active", *job_ids)

        await self._watcher_state.delete_source(playlist_id)

        logger.info("delete_playlist: wiped all keys for %s", playlist_id)
        return True

    async def _scan_keys(self, pattern: str):
        cursor = 0
        while True:
            cursor, keys = await self._redis.scan(cursor, match=pattern, count=100)
            for raw_key in keys:
                yield raw_key.decode() if isinstance(raw_key, bytes) else str(raw_key)
            if cursor == 0:
                break

    def _playlist_video_sort_key(self, video: dict[str, Any]) -> tuple[int, str]:
        raw_episode = video.get("episode_number") or video.get("episode") or video.get("playlist_index") or video.get("order_index")
        try:
            episode = int(raw_episode)
        except (TypeError, ValueError):
            episode = 999999
        return episode, str(video.get("created_at") or video.get("title") or video.get("id") or "")

    async def send_command(self, command: str, args: Optional[str] = None, payload: Optional[Dict[str, Any]] = None) -> None:
        await self._watcher_state.send_command(command, args, payload)

    def _resolve_id_from_url(self, url: str) -> str:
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
