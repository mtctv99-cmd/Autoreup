from __future__ import annotations

import asyncio
import os
import inspect
import json
import logging
import random
import re
import shutil
import socket
import time
import uuid
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlparse
from typing import Any

import redis.asyncio as aioredis

from sever.config.static import get_max_concurrent_uploads, get_max_concurrent_api_uploads, get_max_concurrent_browser_uploads, get_observer_cleanup_enabled
from sever.core.blackboard import BlackboardClient
from sever.core.enums import JobStatus
from sever.core.keys import active_jobs_key, browser_controller_commands_key, browser_profile_key, pipeline_active_jobs_key
from sever.core.worker_runtime import WorkerRuntimeBase
from sever.data.db import SettingsDB
from sever.services.browser_profile_sessions import browser_profile_devtools_port, tiktok_browser_profile_has_session
from sever.services.upload_schedule import (
    DEFAULT_RESERVED_DAILY_SLOTS,
    PLATFORM_MAX_DAILY_QUOTA,
    _allowed_weekdays,
    _schedule_timezone,
    _slot_times,
    calculate_daily_quota,
    compact_channel_pending,
    next_free_slot_after,
)
from sever.telemetry.client import track
from sever.upload_queue import quota_budget
from sever.upload_queue.facebook_uploader import FACEBOOK_SCHEDULE_VERIFY_FAILED, FacebookManifestUploader
from sever.upload_queue.tiktok_uploader import TikTokManifestUploader
from sever.upload_queue.youtube_api_uploader import YouTubeApiUploader

logger = logging.getLogger(__name__)

STALE_UPLOADING_TIMEOUT_SECONDS = 2 * 60 * 60
SERIES_BLOCK_WARN_SECONDS = 6 * 60 * 60
# Warn when a series episode stays blocked by an earlier episode longer than
# this. The block itself is intentional (order must never break), but an
# auth-paused or long-failing earlier episode stalls the whole series, and the
# operator wants to know instead of discovering it days later.
# Upload failures are worker-side (browser/popup/network), not video errors,
# so retries are UNLIMITED — no video is ever dropped for failing. There is no
# max retry count: `upload_retry_count` only counts for observability, and
# `retry_exhausted` is a MANUAL operator flag (set by hand to shelve an entry).
_DONE_ENTRY_MAX_AGE_SECONDS = 7 * 86400    # 7 days
_MIN_FREE_DISK_PERCENT = 2
_MIN_FREE_DISK_GB = 5.0
# Base TTL for the SETNX browser-profile reservation. Uploads can take
# 10-30 min (FB waits 10 min, YT 30 min, TikTok 20 min), so 5 min is not
# enough: the key could expire mid-upload and a second worker would grab
# the same profile. A background task re-expires it every 60s while the
# upload runs, so this value is only a safety net for a crashed worker.
PROFILE_RESERVATION_TTL_SECONDS = 30 * 60
_RESERVATION_REFRESH_SECONDS = 60
# login_required is a pause for an operator to log back in. Default 24h:
# after TTL the flag is cleared and auth-failed entries may retry once, so a
# missed login never wedges a channel forever. Set env to 0 to restore the
# old "park until operator unlocks" behaviour.
LOGIN_REQUIRED_TTL_SECONDS = float(os.environ.get("SEVER_UPLOAD_LOGIN_TTL_SECONDS", str(24 * 3600)))
# A post click may already have published even when no clear signal exists.
# These errors must be parked, never auto-retried (duplicate-post risk).
_AMBIGUOUS_UPLOAD_ERROR_MARKERS = (
    "post button could not be clicked or confirmed",
    "publish button already clicked",
    "post outcome unconfirmed",
    "ai verification did not confirm publication",
    "ai verify is_done false",
    "is_done=false",
    "is_done = false",
    "status=unknown",
    "status unknown",
    "scheduled publish completion could not be verified",
    "facebook publish completion could not be verified",
    "could not verify uploaded video and channel",
)
_RECONCILE_HINT = "reconcile manually"


def _is_ambiguous_upload_error(text: str) -> bool:
    lowered = (text or "").lower()
    return any(marker in lowered for marker in _AMBIGUOUS_UPLOAD_ERROR_MARKERS)
# A profile held by an orphan Chrome clears only when that browser is reaped;
# retrying every scan cycle just spams the log and the browser. 60s doubling to
# 15 minutes keeps an entry actionable inside the operator's patience window.
PROFILE_BUSY_BASE_DELAY_SECONDS = 60
PROFILE_BUSY_MAX_DELAY_SECONDS = 15 * 60
# An operator "Upload now" still honours a backoff, but never waits more than
# this — long enough to stop the hot loop, short enough to feel immediate.
PROFILE_BUSY_IMMEDIATE_DELAY_SECONDS = 60
# Operator-controlled drain: setting the Redis request key makes the worker stop
# claiming/recovering new work so existing uploads can finish; the ack key is
# refreshed only once nothing is in flight. Removing the request key resumes
# normal claiming. Ack TTL is short so a dead worker's ack expires quickly.
_DRAIN_REQUEST_KEY = "sv2:upload-queue:drain"
_DRAIN_ACK_KEY = "sv2:upload-queue:drain-ack"
_DRAIN_ACK_TTL_SECONDS = 60

UploadCallable = Callable[[dict[str, Any]], dict[str, Any] | Awaitable[dict[str, Any]]]
UploaderClass = type[TikTokManifestUploader] | type[YouTubeApiUploader] | type[FacebookManifestUploader]

UPLOADERS: dict[str, UploaderClass] = {
    "tiktok": TikTokManifestUploader,
    "youtube": YouTubeApiUploader,
    "facebook": FacebookManifestUploader,
}


def _load_upload_holds() -> tuple[set[str], set[str]] | None:
    """Read durable SettingsDB ``upload_holds``; None holds all new work.

    Operator shape: {"platforms": ["facebook"], "channels": ["channel-id"]}.
    Missing settings preserve normal operation. Read the settings mapping so an
    existing malformed/null JSON value cannot look like an absent setting via
    SettingsDB.get(). Never log settings values (other keys may contain secrets).
    """
    try:
        holds = SettingsDB.get_all().get("upload_holds", {})
        if not isinstance(holds, dict) or set(holds) - {"platforms", "channels"}:
            raise ValueError("upload_holds must contain only platforms/channels lists")
        normalized: list[set[str]] = []
        for key in ("platforms", "channels"):
            values = holds.get(key, [])
            if not isinstance(values, list) or any(not isinstance(v, str) or not v.strip() for v in values):
                raise ValueError("upload_holds entries must be nonempty strings")
            normalized.append({v.strip().lower() if key == "platforms" else v.strip() for v in values})
        if normalized[0] - UPLOADERS.keys():
            raise ValueError("upload_holds contains an unsupported platform")
        return normalized[0], normalized[1]
    except Exception:
        logger.error("upload_queue: upload hold settings unavailable or invalid; holding new work")
        return None


def _is_short_film_or_playlist_manifest(manifest: dict[str, Any]) -> bool:
    """Chỉ cho phép tự retry 24h khi uploadLimitExceeded đối với short film hoặc playlist/series."""
    content_type = str(manifest.get("content_type") or "").strip().lower()
    if content_type in {"short_film", "playlist", "series"}:
        return True
    series_key = str(manifest.get("series_key") or "").strip().lower()
    return series_key.startswith((
        "sf-",
        "playlist-",
        "series-",
        "bili-series-",
        "bili-playlist-",
        "bili-fav-",
        "bili-video-",
        "iqiyi:",
    ))


def _manifest_flag_true(manifest: dict[str, Any], key: str) -> bool:
    return str(manifest.get(key) or "").strip().lower() in {"1", "true", "yes"}


def _manifest_upload_held(
    manifest: dict[str, Any], holds: tuple[set[str], set[str]] | None, channel_id: str = ""
) -> bool:
    """A hold prevents claims/recovery without rewriting the entry or backoff."""
    if any(_manifest_flag_true(manifest, key)
           for key in ("no_auto_retry", "retry_exhausted")):
        return True
    if holds is None:
        return True
    platforms, channels = holds
    return (str(manifest.get("platform") or "").strip().lower() in platforms
            or str(manifest.get("channel_id") or channel_id).strip() in channels)


def _artifact_cleanup_enabled() -> bool:
    """Share the operator cleanup/keep policy; unreadable settings preserve files."""
    try:
        if not get_observer_cleanup_enabled():
            return False
        output = SettingsDB.get("pipeline_output")
        if output is not None and not isinstance(output, dict):
            return False
        return not bool((output or {}).get("keep_job_output_artifacts", False))
    except Exception:
        logger.debug("upload cleanup: policy unavailable; retaining artifacts", exc_info=True)
        return False


def _cleanup_parent_allowed(fields: dict[str, str], *, require_uploaded: bool = True) -> bool:
    statuses = {"uploaded", "completed"} if require_uploaded else {"uploaded", "completed", "ready_for_upload", "uploading"}
    return isinstance(fields, dict) and bool(fields) and (
        str(fields.get("status", "")).lower() in statuses
        and str(fields.get("recovery_terminal", "")).strip().lower() != "true"
        and str(fields.get("keep_job_output_artifacts", "")).lower() not in {"1", "true", "yes"}
    )


class BrowserStartTimeout(RuntimeError):
    """A profile's devtools port never opened (B3) — abort instead of uploading."""


def _resolve_facebook_parent_id(manifest: dict[str, Any]) -> str:
    """Return the login parent profile id for a Facebook page upload, or empty string."""
    parent_id = str(manifest.get("parent_profile_id") or "").strip()
    if parent_id:
        return parent_id
    profile_id = str(manifest.get("browser_profile_id") or "").strip()
    if not profile_id:
        profile_path = str(manifest.get("profile_path") or "")
        profile_id = Path(profile_path).name if profile_path else ""
    if not profile_id:
        return ""
    try:
        from sever.data.db import BrowserProfilesDB
        page_profile = BrowserProfilesDB.get(profile_id)
        if page_profile is None:
            logger.warning("upload_queue: facebook parent profile %s not found in DB", profile_id)
            return ""
        parent_id = (page_profile.get("config", {}) or {}).get("parent_profile_id", "")
    except Exception:
        pass
    return str(parent_id).strip() if isinstance(parent_id, str) else ""


async def _tiktok_duration_exceeded(manifest: dict[str, Any]) -> tuple[bool, float]:
    """Return (exceeded, duration_s) for a TikTok manifest.

    Duration comes from manifest metadata when present; otherwise it is probed
    once from the video file. An unreadable file is treated as "not exceeded"
    so normal upload error handling still reports the real problem.
    """
    from sever.config.static import get_tiktok_max_video_seconds, get_tiktok_min_video_seconds

    limit = get_tiktok_max_video_seconds()
    raw = manifest.get("duration_sec") or manifest.get("duration")
    duration: float | None = None
    try:
        if raw is not None:
            duration = float(raw)
    except (TypeError, ValueError):
        duration = None
    if duration is None:
        video_path = str(manifest.get("video_path") or "")
        if not video_path:
            return False, 0.0
        try:
            video = Path(video_path)
            # Tiny/placeholder files (unit-test fixtures, failed renders) cannot
            # be probed; let the uploader surface the real error instead.
            if not video.exists() or video.stat().st_size < 1024 * 1024:
                return False, 0.0
            from sever.core.ffmpeg import FFmpegRunner

            duration = await FFmpegRunner().get_duration(video_path)
        except Exception:
            return False, 0.0
    return duration > limit, duration


def _resolve_facebook_profile_path(parent_id: str) -> str:
    """Return the browser profile directory for a Facebook login identity (parent)."""
    try:
        from sever.data.db import BrowserProfilesDB
        parent = BrowserProfilesDB.get(parent_id)
        if parent:
            config = parent.get("config", {}) or {}
            stored = str(config.get("profile_path") or config.get("path") or "")
            if stored.strip():
                return stored.strip()
    except Exception:
        pass
    return str(Path("data/browser_profiles") / parent_id)


async def default_upload_manifest(manifest: dict[str, Any]) -> dict[str, Any]:
    platform = str(manifest.get("platform") or "").lower()
    if platform == "tiktok":
        from sever.config.static import get_tiktok_max_video_seconds, get_tiktok_min_video_seconds

        exceeded, duration = await _tiktok_duration_exceeded(manifest)
        if exceeded:
            reason = (
                f"skipped: video duration {duration:.0f}s exceeds TikTok limit "
                f"{get_tiktok_max_video_seconds():.0f}s"
            )
            logger.warning("upload_queue: %s for job %s", reason, manifest.get("job_id"))
            return {"ok": True, "skipped": True, "platform": "tiktok", "reason": reason}
        minimum = get_tiktok_min_video_seconds()
        if 0 < duration < minimum:
            reason = (
                f"skipped: video duration {duration:.0f}s below TikTok minimum "
                f"{minimum:.0f}s"
            )
            logger.warning("upload_queue: %s for job %s", reason, manifest.get("job_id"))
            return {"ok": True, "skipped": True, "platform": "tiktok", "reason": reason}
    uploader_class = UPLOADERS.get(platform)
    if uploader_class is None:
        return {"ok": False, "platform": platform, "error": f"Unsupported platform: {platform}"}
    profile_path = str(manifest.get("profile_path") or "")
    devtools_port = None
    if platform == "tiktok":
        browser_profile_id = str(manifest.get("browser_profile_id") or "").strip()
        if not browser_profile_id:
            browser_profile_id = Path(profile_path).name if profile_path else ""
        devtools_port = browser_profile_devtools_port(browser_profile_id) if browser_profile_id else None
        if not tiktok_browser_profile_has_session(profile_path, devtools_port=devtools_port):
            return {
                "ok": False,
                "platform": "tiktok",
                "error": f"TikTok browser profile is not upload-ready: {browser_profile_id or profile_path}",
            }
    job_id = str(manifest.get("job_id") or manifest.get("id") or "").strip()
    kwargs: dict[str, Any] = {}
    if job_id:
        kwargs["job_id"] = job_id
        if platform == "tiktok":
            # Wire a sync redis client so the uploader's profile preparation
            # honours sv2:profiles:browser:{id}:reserved_by (owner = this
            # job). Built lazily per upload; a failure leaves it unwired and
            # the uploader falls back to liveness-only guards.
            # YouTube no longer opens a browser (Data API upload).
            try:
                import redis as _sync_redis
                from sever.config.static import get_redis_url

                kwargs["redis_client"] = _sync_redis.Redis.from_url(
                    get_redis_url(), socket_connect_timeout=2, socket_timeout=2
                )
            except Exception:
                logger.debug(
                    "upload_queue: sync redis client unavailable — reservation check not wired for %s", job_id
                )
    if platform == "facebook":
        parent_id = _resolve_facebook_parent_id(manifest)
        if parent_id:
            profile_path = _resolve_facebook_profile_path(parent_id)
            devtools_port = browser_profile_devtools_port(parent_id)
        logger.info("upload_queue: facebook uploader profile_path=%s devtools_port=%s parent_id=%s", profile_path, devtools_port, parent_id)
        if devtools_port:
            kwargs["devtools_port"] = devtools_port
    try:
        uploader = uploader_class(profile_path, logger, **kwargs)
    except TypeError:
        uploader = uploader_class(profile_path, logger)
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(None, uploader.upload, str(manifest.get("video_path") or ""), _manifest_metadata(manifest))


def _manifest_metadata(manifest: dict[str, Any]) -> dict[str, Any]:
    page_name = str(manifest.get("page_name") or manifest.get("channel_name") or "").strip()
    channel_id = str(manifest.get("channel_id") or manifest.get("browser_profile_id") or "").strip()
    channel_ucid = str(manifest.get("channel_ucid") or "").strip()
    if channel_id and not (page_name and channel_ucid):
        try:
            from sever.data.db import BrowserProfilesDB
            prof = BrowserProfilesDB.get(channel_id)
            if prof:
                cfg = prof.get("config") or {}
                if not page_name:
                    page_name = str(prof.get("name") or cfg.get("page_name") or "").strip()
                if not channel_ucid:
                    channel_ucid = str(cfg.get("channel_ucid") or "").strip()
        except Exception:
            pass
    return {
        "title": manifest.get("title", ""),
        "description": manifest.get("description", ""),
        "tags": manifest.get("tags") or [],
        "privacy": "schedule" if (manifest.get("scheduled_time") and not manifest.get("upload_immediately")) else manifest.get("privacy", "public"),
        "scheduled_time": manifest.get("scheduled_time"),
        "thumbnail_path": manifest.get("thumbnail_path"),
        "caption": manifest.get("caption") or manifest.get("title", ""),
        "hashtags": manifest.get("hashtags") or [],
        "facebook_mode": manifest.get("facebook_mode"),
        "page_target": manifest.get("page_target"),
        "page_url": manifest.get("page_url"),
        "page_name": page_name,
        "channel_name": manifest.get("channel_name", "") or page_name,
        "channel_id": channel_id,
        "channel_ucid": channel_ucid,
        "browser_profile_id": manifest.get("browser_profile_id") or manifest.get("profile_id") or "",
        "page_id": manifest.get("page_id", ""),
        "tiktok_mode": manifest.get("tiktok_mode"),
    }


def _facebook_keep_alive_ping_sync(devtools_port: int) -> None:
    """Visit facebook.com via CDP websocket to keep the FB session alive.

    Blocking websocket work — call via ``asyncio.to_thread`` from async code.
    """
    import urllib.request
    import websocket
    ws_url = f"http://127.0.0.1:{devtools_port}/json"
    with urllib.request.urlopen(ws_url, timeout=15) as resp:
        pages = json.loads(resp.read().decode("utf-8"))
    fb_page = next((p for p in pages if "facebook.com" in p.get("url", "")), None)
    if not fb_page:
        return
    ws = websocket.create_connection(fb_page["webSocketDebuggerUrl"], timeout=15)
    try:
        ws.send(json.dumps({"id": 1, "method": "Page.navigate", "params": {"url": "https://www.facebook.com"}}))
        ws.recv()
    finally:
        ws.close()


def _verify_facebook_login_sync(profile_id: str, devtools_port: int) -> bool:
    """Check the browser has a valid Facebook session by looking for c_user cookie.

    Blocking CDP websocket work — call via ``asyncio.to_thread`` from async code.
    """
    import urllib.request
    import websocket as _ws
    try:
        ws_url = f"http://127.0.0.1:{devtools_port}/json"
        pages: list[dict[str, Any]] = []
        for _ in range(3):
            try:
                with urllib.request.urlopen(ws_url, timeout=15) as resp:
                    pages = json.loads(resp.read().decode("utf-8"))
                if any("facebook.com" in p.get("url", "") for p in pages):
                    break
            except Exception:
                pass
            time.sleep(1.0)
        # Find a facebook page tab and verify c_user cookie exists
        for p in pages:
            url = p.get("url", "")
            if "facebook.com" not in url or "/login" in url.lower() or "login.php" in url.lower() or "/checkpoint/" in url.lower():
                continue
            # Verify c_user cookie via CDP Network.getCookies
            ws_debug_url = p.get("webSocketDebuggerUrl")
            if ws_debug_url:
                ws = _ws.create_connection(ws_debug_url, timeout=15)
                ws.send(json.dumps({"id": 1, "method": "Network.getCookies", "params": {}}))
                resp_raw = ws.recv()
                ws.close()
                resp_json = json.loads(resp_raw)
                cookies = resp_json.get("result", {}).get("cookies", [])
                from sever.services.browser_profile_sessions import facebook_cookies_authenticated

                if facebook_cookies_authenticated(cookies):
                    return True
        return False
    except Exception:
        logger.warning("upload_queue: fb login check failed (network)", exc_info=True)
        return False


class UploadQueueWorker(WorkerRuntimeBase):
    def __init__(
        self,
        *,
        redis: aioredis.Redis,
        blackboard: BlackboardClient | None = None,
        upload_queue_base: str | Path = "data/upload_queue",
        uploader: UploadCallable = default_upload_manifest,
        scan_interval_seconds: float = 10,
        external_only: bool = False,
    ) -> None:
        super().__init__()
        self._redis = redis
        self._blackboard = blackboard or BlackboardClient(redis)
        self._base = Path(upload_queue_base)
        self._external_only = external_only
        self._uploader = uploader
        self._scan_interval_seconds = scan_interval_seconds
        self._active_reservation_tokens: dict[str, str] = {}
        self._max_concurrent_uploads = get_max_concurrent_uploads()
        self._upload_semaphore: asyncio.Semaphore | None = None
        self._api_upload_semaphore: asyncio.Semaphore | None = None
        self._active_upload_tasks: dict[Path, tuple[str, asyncio.Task]] = {}
        # Series-block watch: key -> first cycle the block was seen. Warns once
        # per key when the block outlives SERIES_BLOCK_WARN_SECONDS; keys are
        # forgotten as soon as the entry is no longer blocked.
        self._series_block_first_seen: dict[tuple[str, str, str], datetime] = {}
        self._series_block_warned: set[tuple[str, str, str]] = set()
        # Channels already reported as missing a YouTube API token: one warning
        # per channel per process instead of one per scan cycle.
        self._youtube_oauth_warned: set[str] = set()
        # (channel, reason) pairs already reported, so a held entry does not
        # log on every scan cycle.
        self._youtube_quota_warned: set[tuple[str, str]] = set()
        self._youtube_channels_cache: tuple[int, datetime] | None = None

    def _youtube_ready(self, manifest: dict[str, Any]) -> bool:
        if not getattr(self, "_external_only", False):
            return _youtube_token_ready(manifest)
        if str(manifest.get("platform") or "").lower() != "youtube":
            return False
        from sever.upload_queue.oauth_tokens import upload_token_ready

        profile = str(manifest.get("browser_profile_id") or manifest.get("channel_id") or "").strip()
        return upload_token_ready(profile, _youtube_channel_ucid(manifest))

    async def run(self) -> None:
        self._running = True
        while self._running:
            drain = False if self._external_only else await self._drain_requested()
            await self.process_once(claim_new=not drain, wait_for_uploads=False)
            if not self._external_only:
                await self._update_drain_ack(drain)
            await asyncio.sleep(self._scan_interval_seconds)
        if self._active_upload_tasks:
            await asyncio.gather(*(task for _, task in self._active_upload_tasks.values()), return_exceptions=True)

    async def _drain_requested(self) -> bool:
        """Return True while the operator-requested drain key exists.

        Fails open on Redis errors: a control-plane outage must not silently
        stop uploads; the drain is an operator convenience, not a safety latch.
        """
        try:
            return bool(await self._redis.exists(_DRAIN_REQUEST_KEY))
        except Exception:
            logger.warning("upload_queue: drain check failed; continuing normal operation", exc_info=True)
            return False

    def _has_inflight_uploads(self) -> bool:
        if any(not task.done() for _, task in getattr(self, "_active_upload_tasks", {}).values()):
            return True
        if self._active_reservation_tokens:
            return True
        try:
            return any(entry_dir.parent.name == "uploading" for entry_dir in self._active_entry_dirs())
        except Exception:
            # Fail closed: never report idle when state cannot be read.
            return True

    async def _update_drain_ack(self, drain: bool) -> None:
        """Refresh the drain-ack key only while draining and fully idle."""
        try:
            if not drain:
                await self._redis.delete(_DRAIN_ACK_KEY)
                return
            if self._has_inflight_uploads():
                await self._redis.delete(_DRAIN_ACK_KEY)
                logger.info("upload_queue: drain active — upload(s) still in flight")
                return
            await self._redis.set(
                _DRAIN_ACK_KEY,
                json.dumps({"pid": os.getpid(), "time": time.time()}),
                ex=_DRAIN_ACK_TTL_SECONDS,
            )
        except Exception:
            logger.warning("upload_queue: drain ack update failed", exc_info=True)

    async def process_once(self, *, claim_new: bool = True, wait_for_uploads: bool = True) -> int:
        processed = 0
        for path, (_, task) in list(self._active_upload_tasks.items()):
            if task.done():
                del self._active_upload_tasks[path]
                try:
                    processed += bool(task.result())
                except asyncio.CancelledError:
                    logger.warning("upload_queue: interrupted upload retained for reconciliation: %s", path)
                except Exception:
                    logger.exception("upload_queue: background upload failed for %s", path)

        holds = _load_upload_holds()
        # Auto-compact pending schedules per channel so slots stay continuous without gaps.
        # Compaction writes manifests: leave the whole channel's schedule alone
        # if any pending entry is held, including manual-only pending entries.
        base = getattr(self, "_base", None)
        if base and base.exists() and not getattr(self, "_external_only", False):
            for p_dir in base.glob("*/pending"):
                if p_dir.is_dir() and not any(path.parent.parent.name == p_dir.parent.name for path in self._active_upload_tasks):
                    try:
                        if any(_manifest_upload_held(self._read_manifest(p), holds, p_dir.parent.name)
                               for p in p_dir.iterdir() if (p / "manifest.json").is_file()):
                            continue
                        compact_channel_pending(base, p_dir.parent.name)
                    except Exception as exc:
                        logger.debug("upload_queue: auto-compact failed for %s: %s", p_dir.parent.name, exc)

        entry_dirs = self._active_entry_dirs()

        # Track which channels are already busy with an upload in this cycle.
        # We only want at most one active upload per channel to avoid
        # browser profile / session contention.
        busy_channels = {path.parent.parent.name for path in self._active_upload_tasks}

        manifests = []
        for entry_dir in entry_dirs:
            try:
                manifest = self._read_manifest(entry_dir)
                if getattr(self, "_external_only", False) and (
                    manifest.get("job_id") != entry_dir.name or manifest.get("channel_id") != entry_dir.parent.parent.name
                ):
                    continue
                manifests.append((entry_dir, manifest))
            except Exception:
                logger.warning("upload_queue: failed to read manifest in %s", entry_dir)
                continue

        if not claim_new:
            # Drain mode: finish in-flight uploads only. Do not recover failed
            # entries, recover stale uploads, or claim new pending work — the
            # operator is preparing a safe restart/deploy window.
            in_flight = 0
            for entry_dir, manifest in manifests:
                if entry_dir.parent.name == "uploading":
                    in_flight += 1
                    busy_channels.add(str(manifest.get("channel_id") or entry_dir.parent.parent.name))
            if in_flight:
                logger.info("upload_queue: drain active — %d upload(s) in flight; not claiming new work", in_flight)
            return 0

        # Phase 1: Recovery and Busy detection
        # retry_taken tracks deferred slots assigned to recovered entries this
        # cycle, per channel, so two failed siblings never land on one hour.
        retry_taken: dict[str, set[str]] = {}
        for entry_dir, manifest in manifests:
            channel_id = str(manifest.get("channel_id") or entry_dir.parent.parent.name)

            if entry_dir.parent.name == "uploading":
                if _manifest_upload_held(manifest, holds, channel_id):
                    busy_channels.add(channel_id)
                    continue
                if any(path.parent.parent.name == entry_dir.parent.parent.name
                       for path in self._active_upload_tasks):
                    busy_channels.add(channel_id)
                    continue
                # If it's stale, recover it. If not, it marks the channel as busy.
                if self._recover_stale_uploading_entry(entry_dir, manifest):
                    processed += 1
                else:
                    busy_channels.add(channel_id)
                continue

            if entry_dir.parent.name == "failed":
                if getattr(self, "_external_only", False) and not self._verified_external_failure(manifest):
                    if not _manifest_flag_true(manifest, "no_auto_retry"):
                        self._park_ambiguous_failed_entry(entry_dir, manifest, "unverified external upload outcome")
                    continue
                if _manifest_upload_held(manifest, holds, channel_id):
                    continue
                if str(manifest.get("retry_exhausted") or "").lower() == "true":
                    # Manual park flag set by an operator — leave shelved.
                    continue

                channel_id = str(manifest.get("channel_id") or entry_dir.parent.parent.name)
                if channel_id == "0e171cb6":
                    # Exclude sinh tồn channel from auto-retry
                    continue

                last_error_raw = str(manifest.get("last_error") or manifest.get("upload_error") or "")
                last_error = last_error_raw.lower()
                if str(manifest.get("no_auto_retry") or "").lower() == "true":
                    # Operator or uploader parked this entry — never auto-retry.
                    continue
                if _is_ambiguous_upload_error(last_error_raw) or _RECONCILE_HINT in last_error:
                    # Post click may have succeeded; retrying risks a duplicate.
                    # Flag legacy entries too so operators see why it is parked.
                    self._park_ambiguous_failed_entry(entry_dir, manifest, last_error_raw)
                    continue
                if "refused the video file" in last_error:
                    # Facebook named the reason; the same file will be refused
                    # again, so park it instead of cycling every backoff window.
                    if str(manifest.get("no_auto_retry") or "").lower() != "true":
                        manifest["no_auto_retry"] = "true"
                        try:
                            (entry_dir / "manifest.json").write_text(
                                json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
                            )
                        except (OSError, ValueError):
                            pass
                        logger.info(
                            "upload_queue: parked entry whose file Facebook refused — %s",
                            entry_dir.name,
                        )
                    continue
                auth_markers = (
                    "is not available or account is not logged in",
                    "not logged in",
                    "requires login",
                    "browser profile is not upload-ready",
                    "account is logged out",
                    "youtube_oauth_missing",
                    "oauth token refresh failed",
                )
                if (self._external_only and str(manifest.get("platform")).lower() == "youtube"
                        and not self._youtube_ready(manifest)):
                    continue
                if any(marker in last_error for marker in auth_markers) and not self._youtube_ready(manifest) and not await self._channel_login_ready(channel_id):
                    # Auth failures remain failed and visible until operator logs in.
                    continue

                if not self._next_attempt_due(manifest):
                    # Profile-busy backoff (5-60 min) still running.
                    continue

                if str(manifest.get("platform") or "").lower() == "youtube":
                    allowed, _why = await quota_budget.can_upload(
                        self._redis, channel_id, self._youtube_channel_count()
                    )
                    if not allowed:
                        # Out of today's API budget: keep the entry visible but
                        # do not spend attempts retrying into a 403.
                        continue

                taken = retry_taken.setdefault(channel_id or "default", set())
                if self._recover_failed_entry(entry_dir, manifest, taken):
                    processed += 1
                continue

        # Phase 2: Process Pending — collect one eligible entry per channel,
        # sorted strictly by scheduled_time ASC (earliest first), then episode_number ASC.
        # This guarantees upload order NEVER leapfrogs (không nhảy cóc) schedule or episodes.
        # Phase 2 intentionally works from the start-of-cycle snapshot so entries
        # recovered in Phase 1 are attempted on the next cycle, not the same one.
        from collections import defaultdict

        channel_pending: dict[str, list[tuple[Path, dict[str, Any]]]] = defaultdict(list)
        for entry_dir, manifest in manifests:
            if entry_dir in self._active_upload_tasks:
                continue
            if entry_dir.parent.name != "pending":
                continue
            if _manifest_upload_held(manifest, holds, entry_dir.parent.parent.name):
                continue
            channel_id = str(manifest.get("channel_id") or entry_dir.parent.parent.name)
            if channel_id in busy_channels:
                continue
            channel_pending[channel_id].append((entry_dir, manifest))

        def _pending_sort_key(item: tuple[Path, dict[str, Any]]) -> tuple[datetime, int, datetime]:
            d, m = item
            sched_val = m.get("scheduled_time")
            sched_dt = _parse_datetime(sched_val) if sched_val else None
            if sched_dt is None or m.get("upload_immediately") is True:
                sched_dt = datetime.min.replace(tzinfo=timezone.utc)
            elif sched_dt.tzinfo is None:
                sched_dt = sched_dt.replace(tzinfo=timezone.utc)

            ep_num = _parse_episode_number(m.get("episode_number"))
            if ep_num is None or ep_num == 0:
                from sever.services.upload_schedule import extract_episode_from_title
                ep_num = extract_episode_from_title(m.get("title") or "")
            ep_val = ep_num if ep_num is not None else 0

            created_val = m.get("created_at")
            created_dt = _parse_datetime(created_val) if created_val else None
            if created_dt is None:
                created_dt = datetime.max.replace(tzinfo=timezone.utc)
            elif created_dt.tzinfo is None:
                created_dt = created_dt.replace(tzinfo=timezone.utc)

            return (sched_dt, ep_val, created_dt)

        pending_dirs: list[Path] = []
        blocked_keys: set[tuple[str, str, str]] = set()
        blocked_series: set[tuple[str, str]] = set()
        youtube_block_checked: set[str] = set()
        youtube_blocked_channels: set[str] = set()
        for channel_id, entries in channel_pending.items():
            entries.sort(key=_pending_sort_key)
            for entry_dir, manifest in entries:
                if str(manifest.get("platform") or "").lower() == "youtube":
                    if channel_id not in youtube_block_checked:
                        youtube_block_checked.add(channel_id)
                        if await self._channel_upload_blocked(channel_id, "youtube"):
                            youtube_blocked_channels.add(channel_id)
                    if channel_id in youtube_blocked_channels:
                        logger.warning("upload_queue: YouTube target %s is quarantined after a hard account/channel block", channel_id)
                        continue
                if str(manifest.get("move_conflict") or "").lower() == "true":
                    continue
                series_key = str(manifest.get("series_key") or "")
                if (channel_id, series_key) in blocked_series:
                    # An earlier episode of this series is backing off; letting a
                    # later one through would upload out of order (nhảy cóc).
                    continue
                if not self._next_attempt_due(manifest):
                    # Profile-busy backoff still running for THIS entry. Hold the
                    # whole series behind it, and let other series on the same
                    # channel continue.
                    blocked_series.add((channel_id, series_key))
                    logger.debug(
                        "upload_queue: entry %s backing off until %s (profile busy)",
                        entry_dir.name,
                        manifest.get("next_attempt_at"),
                    )
                    continue
                if not self._is_due(manifest):
                    continue

                if str(manifest.get("platform") or "").lower() == "youtube":
                    if not self._youtube_ready(manifest):
                        # No API credential: uploading is impossible and a retry
                        # loop would only spam failures. Operator connects the
                        # channel with the "+" button, then the entry resumes.
                        if channel_id not in self._youtube_oauth_warned:
                            self._youtube_oauth_warned.add(channel_id)
                            logger.warning(
                                "upload_queue: youtube entry %s held — profile %s is not connected to the YouTube API",
                                entry_dir.name,
                                channel_id,
                            )
                        continue
                    allowed, why = await quota_budget.can_upload(
                        self._redis, channel_id, self._youtube_channel_count()
                    )
                    if not allowed:
                        # Fair share per channel: one channel must not spend the
                        # whole project budget and starve the rest.
                        marker = (channel_id, why)
                        if marker not in self._youtube_quota_warned:
                            self._youtube_quota_warned.add(marker)
                            logger.warning(
                                "upload_queue: youtube entry %s held — %s (channel %s)",
                                entry_dir.name,
                                why,
                                channel_id,
                            )
                        continue

                if await self._has_unready_earlier_manifest(manifest, entry_dirs):
                    ep_raw = manifest.get("episode_number")
                    key = (channel_id, series_key, str(ep_raw))
                    blocked_keys.add(key)
                    self._watch_series_block(key)
                    logger.debug(
                        "upload_queue: blocked by earlier episode — chan=%s series=%s ep=%s",
                        channel_id,
                        manifest.get("series_key", "?"),
                        manifest.get("episode_number", "?"),
                    )
                    continue

                pending_dirs.append(entry_dir)
                busy_channels.add(channel_id)
                break
        self._prune_series_block_watch(blocked_keys)

        if self._upload_semaphore is None:
            self._upload_semaphore = asyncio.Semaphore(get_max_concurrent_browser_uploads())
        if self._api_upload_semaphore is None:
            self._api_upload_semaphore = asyncio.Semaphore(get_max_concurrent_api_uploads())

        async def _run_guarded(d: Path) -> bool:
            assert self._upload_semaphore is not None
            manifest = self._read_manifest(d)
            semaphore = self._api_upload_semaphore if str(manifest.get("platform") or "").lower() == "youtube" else self._upload_semaphore
            async with semaphore:
                return await self._process_entry(d)

        if wait_for_uploads:
            results = await asyncio.gather(*(_run_guarded(d) for d in pending_dirs))
            processed += sum(1 for r in results if r)
        else:
            # Refill independent API/browser pools every scan; never wait for the
            # slowest browser before discovering the next API upload.
            limits = {"api": get_max_concurrent_api_uploads(), "browser": get_max_concurrent_browser_uploads()}
            used = {pool: sum(p == pool for p, _ in self._active_upload_tasks.values()) for pool in limits}
            for path in pending_dirs:
                pool = "api" if str(self._read_manifest(path).get("platform") or "").lower() == "youtube" else "browser"
                if used[pool] >= limits[pool]:
                    continue
                used[pool] += 1
                self._active_upload_tasks[path] = (pool, asyncio.create_task(_run_guarded(path)))

        # Cleanup old upload logs (>7 days)
        try:
            from sever.upload_queue.base_agent import BaseAgentUploader
            if not getattr(self, "_external_only", False):
                BaseAgentUploader.cleanup_old_logs(max_age_days=7)
        except Exception:
            pass

        # Cleanup old done/failed entries
        try:
            if not getattr(self, "_external_only", False):
                await self._cleanup_old_entries()
        except Exception:
            pass

        # Check disk space
        if not self._check_disk_space():
            logger.warning("upload_queue: skipping next cycle due to low disk space")

        return processed

    def _active_entry_dirs(self) -> list[Path]:
        if not self._base.exists():
            return []
        entry_dirs = []
        for status in ("uploading", "pending", "failed", "done"):
            for entry_dir in self._base.glob(f"*/{status}/*"):
                if getattr(self, "_external_only", False) and (
                    not re.fullmatch(r"ext_[a-f0-9]{12}", entry_dir.name)
                    or any(path.is_symlink() for path in (entry_dir.parent.parent, entry_dir.parent,
                                                          entry_dir, entry_dir / "manifest.json"))
                ):
                    continue
                if entry_dir.is_dir() and (entry_dir / "manifest.json").is_file():
                    entry_dirs.append(entry_dir)
        return sorted(entry_dirs)

    async def _cleanup_old_entries(self) -> None:
        """Retain evidence unless age, policy and fresh aggregate guards all allow removal."""
        if not self._base.exists() or not _artifact_cleanup_enabled():
            return
        now = time.time()
        for entry_dir in self._base.glob("*/done/*"):
            if entry_dir.is_symlink() or not entry_dir.is_dir():
                continue
            try:
                if now - entry_dir.stat().st_mtime <= _DONE_ENTRY_MAX_AGE_SECONDS:
                    continue
                manifest_path = entry_dir / "manifest.json"
                raw_manifest = manifest_path.read_bytes()
                manifest = json.loads(raw_manifest)
                if manifest.get("status") not in {"done", "uploaded"}:
                    continue
                if any(str(manifest.get(key, "")).lower() in {"1", "true", "yes"}
                       for key in ("keep_job_output_artifacts", "no_auto_retry", "retry_exhausted")):
                    continue
                job_id = str(manifest.get("job_id") or "")
                if not await self._safe_to_cleanup_job(job_id):
                    continue
                # No await between these final checks and the directory deletion.
                if not _artifact_cleanup_enabled() or manifest_path.read_bytes() != raw_manifest:
                    continue
                age = time.time() - entry_dir.stat().st_mtime
                if age > _DONE_ENTRY_MAX_AGE_SECONDS:
                    shutil.rmtree(entry_dir)
                    logger.info("upload_queue: pruned old done entry %s (age %.0fs)", entry_dir.name, age)
            except Exception:
                logger.debug("upload retention: guard unavailable; retaining %s", entry_dir.name, exc_info=True)

    def _check_disk_space(self) -> bool:
        """Log warning and return False if disk space is critically low."""
        try:
            usage = shutil.disk_usage(self._base)
            free_pct = usage.free / usage.total * 100
            free_gb = usage.free / (1024 ** 3)
            if free_gb < _MIN_FREE_DISK_GB or free_pct < _MIN_FREE_DISK_PERCENT:
                logger.warning("upload_queue: LOW DISK SPACE %.1f%% free (%.1f GB)",
                               free_pct, free_gb)
                return False
        except OSError:
            pass
        return True

    def _read_manifest(self, entry_dir: Path) -> dict[str, Any]:
        return json.loads((entry_dir / "manifest.json").read_text(encoding="utf-8"))

    def _count_channel_uploads_today(self, channel_id: str, tz: timezone, today_date: Any) -> int:
        channel_dir = self._base / channel_id
        if not channel_dir.exists():
            return 0
        count = 0
        for status in ("done", "uploading"):
            for entry_dir in channel_dir.glob(f"{status}/*"):
                if not entry_dir.is_dir():
                    continue
                try:
                    manifest = json.loads((entry_dir / "manifest.json").read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    continue
                timestamp = (
                    manifest.get("uploaded_at")
                    or manifest.get("uploading_started_at")
                    or manifest.get("scheduled_time")
                )
                if not timestamp:
                    continue
                try:
                    dt = datetime.fromisoformat(str(timestamp).replace("Z", "+00:00"))
                except ValueError:
                    continue
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                if dt.astimezone(tz).date() == today_date:
                    count += 1
        return count

    def _next_attempt_due(self, manifest: dict[str, Any], now_utc: datetime | None = None) -> bool:
        """False while a profile-busy backoff is still running (see A2).

        ``upload_immediately`` shortens the wait when the backoff is stamped
        (see :meth:`_mark_profile_busy_backoff`); it does not bypass this check,
        otherwise every scan cycle would retry and the hot loop is back.
        """
        raw = manifest.get("next_attempt_at")
        if not raw:
            return True
        due_at = _parse_datetime(raw)
        if due_at is None:
            return True
        return due_at <= (now_utc or datetime.now(tz=timezone.utc))

    def _mark_profile_busy_backoff(self, manifest: dict[str, Any]) -> None:
        """Stamp next_attempt_at with 60s * 2^n, capped at 15 minutes."""
        try:
            n = int(manifest.get("profile_busy_count", 0) or 0)
        except (TypeError, ValueError):
            n = 0
        delay = min(
            PROFILE_BUSY_BASE_DELAY_SECONDS * (2 ** min(n, 10)),
            PROFILE_BUSY_MAX_DELAY_SECONDS,
        )
        if manifest.get("upload_immediately") is True:
            # Operator asked for this one now: still back off (no hot loop),
            # but for the short fixed delay instead of the exponential one.
            delay = PROFILE_BUSY_IMMEDIATE_DELAY_SECONDS
        # Jitter: several channels unblocked by one supervisor restart must not
        # stampede the same profile in the same second.
        delay = min(int(delay * random.uniform(0.9, 1.1)), PROFILE_BUSY_MAX_DELAY_SECONDS)
        manifest["profile_busy_count"] = str(n + 1)
        manifest["next_attempt_at"] = (
            datetime.now(tz=timezone.utc) + timedelta(seconds=delay)
        ).isoformat()
        logger.info(
            "upload_queue: browser profile busy for %s — entry %s backs off until %s",
            manifest.get("browser_profile_id") or "?",
            manifest.get("job_id") or "?",
            manifest["next_attempt_at"],
        )

    def _is_due(self, manifest: dict[str, Any], now_utc: datetime | None = None) -> bool:
        now = now_utc or datetime.now(tz=timezone.utc)
        if manifest.get("upload_immediately") is True:
            try:
                retry_count = int(manifest.get("upload_retry_count", 0) or 0)
            except (TypeError, ValueError):
                retry_count = 0
            if retry_count <= 0:
                return True
            scheduled_time = manifest.get("scheduled_time")
            if not scheduled_time:
                return True
            try:
                due_at = datetime.fromisoformat(str(scheduled_time).replace("Z", "+00:00"))
                if due_at.tzinfo is None:
                    due_at = due_at.replace(tzinfo=timezone.utc)
                return now >= due_at
            except ValueError:
                return True
        scheduled_time = manifest.get("scheduled_time")
        if not scheduled_time:
            return True
        try:
            due_at = datetime.fromisoformat(str(scheduled_time).replace("Z", "+00:00"))
        except ValueError:
            return True
        if due_at.tzinfo is None:
            due_at = due_at.replace(tzinfo=timezone.utc)

        platform = str(manifest.get("platform") or "").lower()
        use_cloud_schedule = manifest.get("cloud_schedule", True) if platform in ("youtube", "facebook", "tiktok") else bool(manifest.get("cloud_schedule", False))

        if not use_cloud_schedule and due_at > now:
            return False

        # TikTok web scheduler only allows dates up to 10 days in advance
        if platform == "tiktok" and due_at > now + timedelta(days=9):
            return False

        upload_window = manifest.get("upload_window") or manifest.get("schedule")
        if not upload_window or not isinstance(upload_window, dict):
            return True

        tz = _schedule_timezone(upload_window)
        local_now = now.astimezone(tz)
        slot_times = _slot_times(upload_window)
        if not slot_times:
            return True

        max_per_day = calculate_daily_quota(upload_window, platform=platform)
        allowed = _allowed_weekdays(upload_window)

        if not use_cloud_schedule and local_now.date().weekday() not in allowed:
            return False

        channel_id = str(manifest.get("channel_id") or "")
        if not channel_id:
            return True

        uploads_today = self._count_channel_uploads_today(channel_id, tz, local_now.date())

        if use_cloud_schedule:
            platform_ceiling = PLATFORM_MAX_DAILY_QUOTA.get(platform, 10)
            reserved = DEFAULT_RESERVED_DAILY_SLOTS
            if isinstance(upload_window, dict):
                try:
                    raw_res = upload_window.get("reserved_slots")
                    if raw_res is not None:
                        reserved = max(0, int(raw_res))
                except (TypeError, ValueError):
                    pass
            effective_limit = max(1, platform_ceiling - reserved)
            if uploads_today >= effective_limit:
                return False
            return True

        if uploads_today >= max_per_day:
            return False

        passed_slots = sum(
            1 for slot in slot_times
            if datetime.combine(local_now.date(), slot, tzinfo=tz) <= local_now
        )
        passed_slots = min(passed_slots, max_per_day)

        if uploads_today >= passed_slots:
            return False

        return True

    def _park_ambiguous_failed_entry(self, entry_dir: Path, manifest: dict[str, Any], error: str) -> None:
        """Flag a failed entry as manual-only so Phase 1 never auto-retries it."""
        manifest["no_auto_retry"] = "true"
        manifest["status"] = "failed"
        if _RECONCILE_HINT not in (error or "").lower():
            manifest["last_error"] = f"{error} — {_RECONCILE_HINT} before retry"
        try:
            (entry_dir / "manifest.json").write_text(
                json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
            )
        except (OSError, ValueError):
            pass
        logger.info("upload_queue: parked ambiguous post outcome — %s", entry_dir.name)

    def _recover_stale_uploading_entry(self, entry_dir: Path, manifest: dict[str, Any]) -> bool:
        """Park a >2h uploading entry in failed/ instead of requeueing it.

        A dead worker may have published the post already; a blind retry risks
        a duplicate. Keep the manifest visible with no_auto_retry so an
        operator reconciles manually.
        """
        started_at = _parse_datetime(manifest.get("uploading_started_at"))
        if started_at is None:
            try:
                mtime = (entry_dir / "manifest.json").stat().st_mtime
            except OSError:
                return False
            started_at = datetime.fromtimestamp(mtime, tz=timezone.utc)
        if datetime.now(tz=timezone.utc) - started_at < timedelta(seconds=STALE_UPLOADING_TIMEOUT_SECONDS):
            return False
        reason = (
            f"stale uploading (>{STALE_UPLOADING_TIMEOUT_SECONDS // 3600}h); "
            f"post outcome unknown — {_RECONCILE_HINT} before retry"
        )
        manifest["no_auto_retry"] = "true"
        manifest["status"] = "failed"
        manifest["last_error"] = reason
        manifest.pop("uploading_started_at", None)
        failed_dir = self._move_or_rename_conflict(entry_dir, "failed")
        if failed_dir is None:
            return False
        try:
            parked = self._resolve_entry_manifest_video_path(failed_dir, self._read_manifest(failed_dir))
        except (json.JSONDecodeError, OSError):
            logger.warning("upload_queue: failed manifest corrupted after stale park for %s", failed_dir.name)
            return False
        parked["no_auto_retry"] = "true"
        parked["status"] = "failed"
        parked["last_error"] = reason
        try:
            (failed_dir / "manifest.json").write_text(
                json.dumps(parked, ensure_ascii=False, indent=2), encoding="utf-8"
            )
        except (OSError, ValueError):
            pass
        logger.info("upload_queue: parked stale uploading entry — %s", failed_dir.name)
        return True

    def _defer_recovered_entry(
        self,
        pending_dir: Path,
        manifest: dict[str, Any],
        taken_slots: set[str] | None,
    ) -> None:
        """Schedule recovered entry consistently, then preserve sibling order."""
        last_err = str(manifest.get("last_error") or manifest.get("upload_error") or "").lower()
        auth_markers = (
            "is not available or account is not logged in",
            "not logged in",
            "requires login",
            "browser profile is not upload-ready",
            "account is logged out",
            "session logged out",
            "not authenticated",
        )
        is_auth_err = any(marker in last_err for marker in auth_markers)
        channel_id = str(manifest.get("channel_id") or "")
        cookies_valid: bool | None = None
        if is_auth_err:
            try:
                from sever.services.browser_profile_sessions import _is_cookie_db_valid

                profile_path = str(manifest.get("profile_path") or "")
                platform = str(manifest.get("platform") or "").lower()
                if profile_path and platform:
                    cookies_valid = _is_cookie_db_valid(
                        Path(profile_path) / "Default" / "Cookies", platform
                    )
            except Exception:
                cookies_valid = None
        if is_auth_err and cookies_valid:
            # The manifest is an old failed entry; re-marking the profile on
            # every worker start kept a freshly logged-in channel blocked.
            logger.info(
                "upload_queue: stale auth error for %s ignored — Cookies DB is valid",
                channel_id,
            )
            is_auth_err = False
        elif is_auth_err and channel_id and self._redis:
            try:
                coro = self._redis.hset(
                    f"sv2:profiles:browser:{channel_id}",
                    mapping={
                        "login_required": "1",
                        "login_required_at": datetime.now(tz=timezone.utc).isoformat(),
                        "cookies_valid": "0",
                        "health": "bad",
                        "last_auth_error": last_err[:500],
                    },
                )
                if inspect.isawaitable(coro):
                    try:
                        task = asyncio.get_running_loop().create_task(coro)
                        task.add_done_callback(lambda completed: completed.exception() if not completed.cancelled() else None)
                    except RuntimeError:
                        asyncio.run(coro)
            except Exception:
                logger.debug("upload_queue: failed marking auth-required profile %s", channel_id, exc_info=True)
            from sever.notify.webhook import notify_soon

            notify_soon(
                f"profile {channel_id} cần đăng nhập lại: {last_err[:120]}",
                title="Login required",
            )

        now_dt = datetime.now(tz=timezone.utc)
        try:
            retry_count = max(1, int(manifest.get("upload_retry_count", 0)))
        except (TypeError, ValueError):
            retry_count = 1
        delay_sec = min(180 * retry_count, 1800)
        if is_auth_err:
            delay_sec = max(delay_sec, 1800)
        manifest["next_attempt_at"] = (now_dt + timedelta(seconds=delay_sec)).isoformat()

        slot_shifted = False
        if manifest.get("upload_immediately") is True:
            manifest["scheduled_time"] = (now_dt + timedelta(seconds=delay_sec)).isoformat()
        elif manifest.get("upload_window") or manifest.get("schedule"):
            current_sched = manifest.get("scheduled_time")
            sched_dt = _parse_datetime(current_sched) if current_sched else None
            # Only pick a new slot if scheduled_time is missing or already expired/near (< 30m)
            if sched_dt is None or sched_dt <= now_dt + timedelta(minutes=30):
                search_after = now_dt + (timedelta(minutes=30) if is_auth_err else timedelta())
                next_slot = next_free_slot_after(
                    manifest.get("upload_window") or manifest.get("schedule"),
                    search_after,
                    self._channel_held_slots(channel_id, taken_slots, exclude_dir_name=pending_dir.name),
                )
                if next_slot:
                    manifest["scheduled_time"] = next_slot
                    slot_shifted = True
                    if taken_slots is not None:
                        taken_slots.add(next_slot)

        (pending_dir / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
        if slot_shifted:
            self._shift_same_channel_pending(
                channel_id,
                exclude_dir_name=pending_dir.name,
                anchor=manifest.get("scheduled_time"),
                window=manifest.get("upload_window") or manifest.get("schedule"),
            )

    def _youtube_channel_count(self) -> int:
        """Distinct channels holding an OAuth token = the fair-share divisor."""
        cached = self._youtube_channels_cache
        if cached is not None and (datetime.now(tz=timezone.utc) - cached[1]).total_seconds() < 600:
            return cached[0]
        count = 1
        try:
            from sever.data.db import get_db

            with get_db() as conn:
                row = conn.execute("SELECT COUNT(DISTINCT channel_id) FROM youtube_oauth_tokens").fetchone()
            count = max(1, int(row[0] or 1))
        except Exception:
            logger.debug("upload_queue: youtube channel count unavailable", exc_info=True)
        self._youtube_channels_cache = (count, datetime.now(tz=timezone.utc))
        return count

    async def _channel_upload_blocked(self, channel_id: str, platform: str = "youtube") -> bool:
        if not channel_id or str(platform).lower() != "youtube":
            return False
        if self._redis:
            try:
                fields = await self._redis.hgetall(f"sv2:profiles:browser:{channel_id}")
            except Exception:
                fields = {}
            normalized = {(k.decode() if isinstance(k, bytes) else str(k)): (v.decode() if isinstance(v, bytes) else str(v)) for k, v in (fields or {}).items()}
            if any(normalized.get(f, "").lower() in {"1", "true", "yes"} for f in ("youtube_upload_blocked", "upload_blocked")):
                return True
        failed_root = self._base / channel_id / "failed"
        try:
            entries = list(failed_root.iterdir()) if failed_root.is_dir() else []
        except OSError:
            entries = []
        for entry_dir in entries:
            try:
                manifest = self._read_manifest(entry_dir)
            except (OSError, ValueError, json.JSONDecodeError):
                continue
            result = manifest.get("upload_result")
            error_code = result.get("error_code") if isinstance(result, dict) else ""
            if str(manifest.get("platform") or "").lower() == "youtube" and (str(manifest.get("youtube_upload_blocked") or "").lower() == "true" or error_code == "YOUTUBE_TARGET_BLOCKED"):
                return True
        return False

    async def _channel_login_ready(self, channel_id: str) -> bool:
        if not channel_id or not self._redis:
            return False
        key = f"sv2:profiles:browser:{channel_id}"
        try:
            fields = await self._redis.hgetall(key)
        except Exception:
            return False
        normalized = {
            (key.decode() if isinstance(key, bytes) else str(key)): (value.decode() if isinstance(value, bytes) else str(value))
            for key, value in (fields or {}).items()
        }
        login_required = normalized.get("login_required", "").lower() in {"1", "true", "yes"}
        cookies_valid = normalized.get("cookies_valid", "").lower() in {"1", "true", "yes"}
        if not login_required:
            return cookies_valid
        now = datetime.now(tz=timezone.utc)
        set_at = _parse_datetime(normalized.get("login_required_at"))
        if set_at is None:
            # Legacy / corrupt timestamp: start the clock now instead of
            # unlocking every channel at once on the first cycle after deploy.
            try:
                await self._redis.hset(key, mapping={"login_required_at": now.isoformat()})
            except Exception:
                logger.debug("upload_queue: could not stamp login_required_at for %s", channel_id)
            return False
        if LOGIN_REQUIRED_TTL_SECONDS > 0 and (now - set_at >= timedelta(seconds=LOGIN_REQUIRED_TTL_SECONDS)):
            logger.info(
                "upload_queue: login_required flag for %s expired (%s) — allowing retry",
                channel_id,
                normalized.get("login_required_at"),
            )
            try:
                await self._redis.hdel(key, "login_required", "login_required_at")
            except Exception:
                logger.debug("upload_queue: could not clear expired login flag for %s", channel_id)
            return True
        return False

    async def _mark_channel_login_ok(self, channel_id: str) -> None:
        """Clear a stale login_required flag once an upload proves the session works."""
        if not channel_id or not self._redis:
            return
        try:
            await self._redis.hset(
                f"sv2:profiles:browser:{channel_id}",
                mapping={"login_required": "0", "cookies_valid": "1", "health": "ok", "last_auth_error": ""},
            )
        except Exception as exc:
            logger.debug("upload_queue: could not clear login flag for %s: %s", channel_id, exc)

    def _channel_held_slots(
        self,
        channel_id: str,
        extra: set[str] | None = None,
        exclude_dir_name: str | None = None,
    ) -> set[str]:
        """Collect scheduled_time slots held by same-channel pending/uploading entries.

        ``extra`` (slots assigned to siblings earlier in this cycle) is merged
        in. ``exclude_dir_name`` skips one entry dir (the entry being recovered
        itself — its stale slot must not block its own deferral). Returned as
        ISO strings; comparison/normalization happens inside
        :func:`next_free_slot_after`.
        """
        taken: set[str] = set(extra or ())
        if not channel_id or not self._base.exists():
            return taken
        now_utc = datetime.now(tz=timezone.utc)
        for status in ("pending", "uploading"):
            for manifest_path in self._base.glob(f"{channel_id}/{status}/*/manifest.json"):
                if exclude_dir_name and manifest_path.parent.name == exclude_dir_name:
                    continue
                try:
                    other = json.loads(manifest_path.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    continue
                slot = other.get("scheduled_time")
                if slot:
                    taken.add(str(slot))
        # done/ entries with FUTURE slots still occupy that hour on the
        # platform (cloud schedule uploads now, publishes later) — a retry
        # must not double-book it. Past done/ slots are history, skip them.
        for manifest_path in self._base.glob(f"{channel_id}/done/*/manifest.json"):
            try:
                other = json.loads(manifest_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            slot = other.get("scheduled_time")
            if not slot:
                continue
            instant = _parse_datetime(slot)
            if instant is not None and instant >= now_utc:
                taken.add(str(slot))
        return taken

    @staticmethod
    def _verified_external_failure(manifest: dict[str, Any]) -> bool:
        # A move to failed/ alone cannot prove the remote post was rejected.
        result = manifest.get("upload_result")
        return bool(
            manifest.get("status") == "failed" and manifest.get("failed_at")
            and isinstance(result, dict) and not result.get("no_auto_retry") and not _result_is_success(result)
            and manifest.get("platform") == "youtube"
            and result.get("error_code") in ("YOUTUBE_QUOTA_HOLD", "YOUTUBE_OAUTH_MISSING")
        )

    def _recover_failed_entry(
        self,
        entry_dir: Path,
        manifest: dict[str, Any],
        taken_slots: set[str] | None = None,
    ) -> bool:
        """Move a failed entry back to pending with its retry slot deferred.

        ``taken_slots`` holds ISO slot strings already assigned to sibling
        entries recovered earlier in the same cycle — the deferred slot avoids
        those plus every slot held by same-channel pending/uploading entries,
        so retries never double-book an hour another video already holds.
        The chosen slot is added back into ``taken_slots`` for the next sibling.
        """
        if _manifest_upload_held(manifest, _load_upload_holds(), entry_dir.parent.parent.name):
            return False
        try:
            retry_count = int(manifest.get("upload_retry_count", 0))
        except (TypeError, ValueError):
            retry_count = 0
        upload_result = manifest.get("upload_result")
        schedule_failure = (
            str(manifest.get("platform") or "").lower() == "facebook"
            and isinstance(upload_result, dict)
            and upload_result.get("error_code") == FACEBOOK_SCHEDULE_VERIFY_FAILED
        )
        if schedule_failure:
            if _manifest_flag_true(manifest, "no_auto_retry") or upload_result.get("no_auto_retry"):
                return False
            try:
                attempts = int(manifest.get("facebook_schedule_failures") or 1)
            except (TypeError, ValueError):
                attempts = 3
            now = datetime.now(tz=timezone.utc)
            retry_at = now + timedelta(seconds=180 * min(attempts, 2))
            slot = _parse_datetime(manifest.get("scheduled_time"))
            if attempts >= 3 or slot is None or slot <= retry_at + timedelta(minutes=25):
                manifest.update(no_auto_retry="true", upload_review_reason=FACEBOOK_SCHEDULE_VERIFY_FAILED)
                (entry_dir / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
                return False
        manifest["last_error"] = manifest.get("last_error", "auto-retry from failed")
        pending_dir = self._move_or_rename_conflict(entry_dir, "pending")
        if pending_dir is None:
            return False
        manifest = self._resolve_entry_manifest_video_path(pending_dir, self._read_manifest(pending_dir))
        manifest["status"] = "pending"
        manifest["upload_retry_count"] = str(retry_count + 1)
        if schedule_failure:
            manifest["next_attempt_at"] = retry_at.isoformat()
            (pending_dir / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
        else:
            self._defer_recovered_entry(pending_dir, manifest, taken_slots)
        return True

    def _shift_same_channel_pending(
        self,
        channel_id: str,
        *,
        exclude_dir_name: str | None = None,
        anchor: Any = None,
        window: Any = None,
    ) -> int:
        """Push same-channel pending entries behind a recovered retry.

        A failed upload keeps its slot intent when it recovers, so siblings
        still queued ahead of the retry would upload out of order or collide
        on the same hour. Entries with ``scheduled_time`` at or before the
        retry anchor move to the next free slot after it, chained in order.
        Returns the number of entries shifted.
        """
        if not channel_id or not self._base.exists():
            return 0
        anchor_dt = _parse_datetime(anchor) if anchor else None
        if anchor_dt is None:
            anchor_dt = datetime.now(tz=timezone.utc)
        cursor = anchor_dt
        taken = self._channel_held_slots(channel_id, None, exclude_dir_name=None)
        shifted = 0
        pending_paths = sorted(self._base.glob(f"{channel_id}/pending/*/manifest.json"))
        holds = _load_upload_holds()
        for manifest_path in pending_paths:
            if exclude_dir_name and manifest_path.parent.name == exclude_dir_name:
                continue
            try:
                other = json.loads(manifest_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if _manifest_upload_held(other, holds, channel_id):
                continue
            if other.get("upload_immediately") is True:
                continue
            slot_dt = _parse_datetime(other.get("scheduled_time"))
            if slot_dt is None or slot_dt > anchor_dt:
                continue
            win = other.get("upload_window") or other.get("schedule") or window
            # ponytail: sibling chain uses the recovered entry's window as
            # fallback; per-entry windows already win. Upgrade path is an
            # explicit per-channel default window when manifests lack one.
            next_slot = next_free_slot_after(win, cursor, taken)
            if not next_slot:
                continue
            other["scheduled_time"] = next_slot
            try:
                manifest_path.write_text(json.dumps(other, ensure_ascii=False, indent=2), encoding="utf-8")
            except (OSError, ValueError):
                continue
            taken.add(next_slot)
            slot_dt = _parse_datetime(next_slot)
            if slot_dt is not None:
                cursor = slot_dt
            shifted += 1
        if shifted:
            logger.info("upload_queue: shifted %d pending entries behind retry — chan=%s", shifted, channel_id)
        return shifted

    def _series_block_state(self) -> tuple[dict[tuple[str, str, str], datetime], set[tuple[str, str, str]]]:
        """Lazy block-watch state (tolerates __new__-constructed workers in tests)."""
        first_seen = getattr(self, "_series_block_first_seen", None)
        if first_seen is None:
            first_seen = {}
            self._series_block_first_seen = first_seen
        warned = getattr(self, "_series_block_warned", None)
        if warned is None:
            warned = set()
            self._series_block_warned = warned
        return first_seen, warned

    def _watch_series_block(self, key: tuple[str, str, str]) -> None:
        """Warn once when a series episode stays blocked past the threshold."""
        first_seen, warned = self._series_block_state()
        now = datetime.now(tz=timezone.utc)
        if key not in first_seen:
            first_seen[key] = now
            return
        if key in warned:
            return
        if (now - first_seen[key]).total_seconds() >= SERIES_BLOCK_WARN_SECONDS:
            warned.add(key)
            logger.warning(
                "upload_queue: series episode blocked by earlier episode for %dh — "
                "chan=%s series=%s ep=%s. Earlier episode may be auth-paused or "
                "failing; park it (retry_exhausted) to release ordering, or fix "
                "the worker issue.",
                SERIES_BLOCK_WARN_SECONDS // 3600, key[0], key[1], key[2],
            )

    def _prune_series_block_watch(self, still_blocked: set[tuple[str, str, str]]) -> None:
        """Forget block tracking for entries that are no longer blocked."""
        first_seen, warned = self._series_block_state()
        for key in list(first_seen):
            if key not in still_blocked:
                first_seen.pop(key, None)
                warned.discard(key)

    async def _has_unready_earlier_manifest(
        self,
        manifest: dict[str, Any],
        entry_dirs: list[Path],
    ) -> bool:
        """Check if an earlier episode exists (same channel+series) that hasn't
        reached ``done/`` yet. Scans filesystem entry directories fresh from
        disk — callers must pass a current *entry_dirs* list, not a cached one.

        Also consults the Redis ZSET to catch episodes that have jobs but no
        filesystem manifest yet (e.g. publish crashed before writing files).
        """
        series_key = str(manifest.get("series_key") or "")
        episode_number = _parse_episode_number(manifest.get("episode_number"))
        if episode_number is None or episode_number == 0:
            from sever.services.upload_schedule import extract_episode_from_title
            episode_number = extract_episode_from_title(manifest.get("title") or "")
        channel_id = str(manifest.get("channel_id") or "")
        if not series_key or episode_number is None:
            return False

        manual_series = False
        job_fields = {}
        if not getattr(self, "_external_only", False) and series_key.startswith("sf-") and manifest.get("job_id"):
            job_fields = await self._blackboard.get_job_fields(str(manifest["job_id"]))
            manual_series = job_fields.get("manual_short_film") == "true"

        # Build current manifest dicts fresh from disk (not stale snapshot).
        current_dirs = self._active_entry_dirs()
        manifests = [(d, self._read_manifest(d)) for d in current_dirs if (d / "manifest.json").is_file()]

        # 1. Check filesystem manifests for earlier episodes not yet done.
        # This applies universally: if Ep 1 and Ep 2 are both in the queue for the same
        # channel & series, Ep 2 MUST NOT upload before Ep 1 reaches done/.
        for other_dir, other in manifests:
            if str(other.get("channel_id") or "") != channel_id:
                continue
            if str(other.get("series_key") or "") != series_key:
                continue
            other_episode = _parse_episode_number(other.get("episode_number"))
            if other_episode is None or other_episode == 0:
                from sever.services.upload_schedule import extract_episode_from_title
                other_episode = extract_episode_from_title(other.get("title") or "")
            if other_episode is None or other_episode >= episode_number:
                continue
            if other_dir.parent.name != "done":
                if not manual_series and other_dir.parent.name == "failed" and _manifest_flag_true(other, "retry_exhausted"):
                    continue
                return True

        if getattr(self, "_external_only", False):
            return False  # External jobs have no pipeline or shared series ZSET.

        # 2. Check Redis ZSET for earlier series episodes in pipeline.
        # Only enforce pipeline-level series ordering if this is an actual series or short film,
        # or has an explicit series_key (not a loose source_id fallback like a playlist collection).
        content_type = str(manifest.get("content_type") or "").lower()
        if not content_type and manifest.get("job_id"):
            job_fields = job_fields or await self._blackboard.get_job_fields(str(manifest["job_id"]))
            if job_fields:
                content_type = str(job_fields.get("content_type") or "").lower()
        is_known_series_prefix = series_key.startswith(
            ("series-", "sf-", "bili-series-", "bili-video-", "bili-fav-", "bili-playlist-")
        )
        has_valid_episode = episode_number is not None and episode_number > 0
        if content_type not in ("series", "short_film") and not (is_known_series_prefix and has_valid_episode):
            return False

        # Check Redis ZSET for earlier series episodes that have no
        #    filesystem manifest at all (e.g. publish crashed before writing
        #    the manifest). Without this check, episode 3 could upload before
        #    episode 1 if episode 1's manifest never arrived.
        try:
            zkey = f"series:{series_key}:episodes"
            earlier = await self._redis.zrangebyscore(
                zkey, "-inf", episode_number - 1, withscores=False,
            )
            if earlier:
                for raw_job_id in earlier:
                    job_id = raw_job_id.decode() if isinstance(raw_job_id, bytes) else str(raw_job_id)
                    job_data = await self._blackboard.get_job_fields(job_id)
                    if manual_series:
                        if any(
                            path.parent.name == "done"
                            and str(other.get("job_id") or "") == job_id
                            and str(other.get("channel_id") or "") == channel_id
                            for path, other in manifests
                        ):
                            continue
                        channel_field = re.sub(r"[^a-zA-Z0-9_-]", "_", channel_id)
                        if job_data.get(f"upload_state:{channel_field}") in {"done", "uploaded"}:
                            continue
                        return True
                    if not job_data:
                        await self._redis.zrem(zkey, job_id)
                        logger.warning(
                            "upload_queue: pruned ghost episode from ordering ZSET — chan=%s series=%s job=%s reason=missing_job",
                            channel_id, series_key, job_id,
                        )
                        continue
                    # Skip episodes belonging to a different channel — ZSET is
                    # shared across all channels for the same series but the
                    # ordering constraint is channel-local.
                    job_channel = str(job_data.get("channel_id") or "")
                    if job_channel and job_channel != channel_id:
                        continue
                    upload_state = str(job_data.get("upload_state") or "")
                    status = str(job_data.get("status") or "")
                    if upload_state in ("done", "uploaded") or status in ("uploaded", "completed"):
                        continue
                    # Channel-scoping gap: if the ZSET entry belongs to ANOTHER
                    # channel, a manifest on disk for this (series, episode)
                    # must NOT satisfy ``has_manifest`` for the checking
                    # channel — otherwise channel A's manifest unblocks channel
                    # B's ghost forever. Only treat a same-channel manifest as
                    # present; a cross-channel one is not enough, so skip the
                    # entry entirely (its own channel's check will see it).
                    same_channel_manifest = any(
                        str(other.get("channel_id") or "") == channel_id
                        for _, other in manifests
                        if str(other.get("series_key") or "") == series_key
                        and _parse_episode_number(other.get("episode_number")) == _parse_episode_number(job_data.get("episode_number"))
                    )
                    if job_channel and not same_channel_manifest and job_channel != channel_id:
                        continue

                    # Stale UPLOADING ghost: the upload worker crashed after
                    # setting the job to UPLOADING (status+upload_state both
                    # "uploading") but the manifest never landed (or the entry
                    # dir was deleted). Treat it as terminal once older than
                    # the stale window, like the failed/cancelled branch —
                    # otherwise the ZSET blocks the channel forever. Keep
                    # blocking while the upload is fresh (a live upload is
                    # legitimately earlier).
                    if upload_state == "uploading":
                        timestamp = job_data.get("uploaded_at") or job_data.get("updated_at")
                        started_at = _parse_datetime(timestamp)
                        if started_at is not None and datetime.now(tz=timezone.utc) - started_at > timedelta(
                            seconds=STALE_UPLOADING_TIMEOUT_SECONDS
                        ):
                            await self._redis.zrem(zkey, job_id)
                            logger.info(
                                "upload_queue: pruned stale uploading ghost from ZSET — chan=%s series=%s ep=%s job=%s",
                                channel_id, series_key, job_data.get("episode_number", "?"), job_id
                            )
                            continue
                        # Fresh uploading job: legitimately in progress, block earlier
                        return True

                    # This earlier episode is not yet uploaded — check whether
                    # it has any filesystem manifest at all. If not, block.
                    has_manifest = any(
                        str(other.get("series_key") or "") == series_key
                        and _parse_episode_number(other.get("episode_number")) == _parse_episode_number(job_data.get("episode_number"))
                        and str(other.get("channel_id") or "") == channel_id
                        for _, other in manifests
                    )
                    if not has_manifest:
                        # GHOST EPISODE: Job is in ZSET and not DONE/UPLOADED, but
                        # has no manifest on disk.
                        if status in ("failed", "cancelled", "upload_failed"):
                            await self._redis.zrem(zkey, job_id)
                            logger.info(
                                "upload_queue: auto-pruned terminal failure ghost from ZSET — chan=%s series=%s ep=%s job=%s status=%s",
                                channel_id, series_key, job_data.get("episode_number", "?"), job_id, status
                            )
                            continue

                        # If the job is active in pipeline (pending/running), do NOT prune it.
                        # It is still processing upstream stages and will produce a manifest later.
                        if status in ("pending", "running", JobStatus.PENDING.value, JobStatus.RUNNING.value):
                            now_utc = datetime.now(tz=timezone.utc)
                            from sever.recovery.series_doctor import check_and_heal_series_dependency, _has_active_inflight
                            has_inflight, inflight_stage = await _has_active_inflight(self._redis, job_id)

                            updated_str = job_data.get("updated_at") or job_data.get("created_at")
                            is_inactive = False
                            if updated_str:
                                try:
                                    up_dt = datetime.fromisoformat(str(updated_str).replace("Z", "+00:00"))
                                    if up_dt.tzinfo is None:
                                        up_dt = up_dt.replace(tzinfo=timezone.utc)
                                    if (now_utc - up_dt).total_seconds() > 900:  # > 15 phut
                                        is_inactive = True
                                except Exception:
                                    pass

                            scheduled_time_str = manifest.get("scheduled_time")
                            is_schedule_stalled = False
                            if scheduled_time_str:
                                try:
                                    sched_dt = datetime.fromisoformat(str(scheduled_time_str).replace("Z", "+00:00"))
                                    if sched_dt.tzinfo is None:
                                        sched_dt = sched_dt.replace(tzinfo=timezone.utc)
                                    # If current time is past scheduled time + 2 hours (or missed window)
                                    if now_utc - sched_dt > timedelta(hours=2):
                                        is_schedule_stalled = True
                                except Exception:
                                    pass

                            # 80% Rule: khong co worker lease inflight va (inactive > 15p hoac tre schedule)
                            is_stalled = (not has_inflight and is_inactive) or is_schedule_stalled

                            if is_stalled:
                                logger.warning(
                                    "upload_queue: earlier episode stalled — chan=%s series=%s ep=%s job=%s status=%s. Invoking Series Doctor.",
                                    channel_id, series_key, job_data.get("episode_number", "?"), job_id, status
                                )
                                await self._blackboard.set_job_fields(job_id, {
                                    "series_stall_detected": now_utc.isoformat(),
                                    "series_blocking_downstream": str(manifest.get("job_id") or ""),
                                })
                                try:
                                    await check_and_heal_series_dependency(
                                        self._blackboard, self._redis, job_id, series_key,
                                        waiting_job_id=str(manifest.get("job_id") or "")
                                    )
                                except Exception as exc:
                                    logger.warning("upload_queue: Series Doctor call failed for %s: %s", job_id, exc)

                            logger.warning(
                                "upload_queue: earlier episode active in pipeline — chan=%s series=%s ep=%s job=%s status=%s. BLOCKING.",
                                channel_id, series_key, job_data.get("episode_number", "?"), job_id, status
                            )
                            return True

                        # If the job never even reached publish stage (upload_state
                        # empty and status not ready_for_upload), it's a ghost that
                        # will never produce a manifest. Prune it to prevent deadlock.
                        if not upload_state and status not in ("ready_for_upload", "queued_for_upload", "uploading"):
                            await self._redis.zrem(zkey, job_id)
                            logger.info(
                                "upload_queue: auto-pruned pre-publish ghost from ZSET — chan=%s series=%s ep=%s job=%s status=%s",
                                channel_id, series_key, job_data.get("episode_number", "?"), job_id, status
                            )
                            continue

                        # Check if the output directory and final video actually exist on disk
                        od = str(job_data.get("output_dir") or "").strip()
                        has_video_file = False
                        if od and Path(od).is_dir():
                            has_video_file = any(
                                p.suffix == ".mp4" and not p.name.startswith(".")
                                for p in Path(od).iterdir()
                            )

                        if not has_video_file:
                            # Job has no valid video on disk — mark failed and prune to prevent permanent deadlock
                            await self._redis.zrem(zkey, job_id)
                            await self._blackboard.set_job_fields(job_id, {"status": "upload_failed", "upload_state": "failed"})
                            logger.warning(
                                "upload_queue: auto-pruned missing-media ghost from ZSET — chan=%s series=%s ep=%s job=%s (output_dir has no final mp4). UNBLOCKING.",
                                channel_id, series_key, job_data.get("episode_number", "?"), job_id
                            )
                            continue

                        logger.warning(
                            "upload_queue: ghost episode waiting for publish manifest — chan=%s series=%s ep=%s job=%s. BLOCKING.",
                            channel_id, series_key, job_data.get("episode_number", "?"), job_id
                        )
                        return True
        except Exception:
            logger.debug("_has_unready_earlier_manifest: ZSET check failed", exc_info=True)
            return manual_series

        return False

    async def _process_entry(self, pending_dir: Path) -> bool:
        pre_manifest_path = pending_dir / "manifest.json"
        if not pre_manifest_path.is_file():
            return False
        pre_manifest = self._read_manifest(pending_dir)
        # Fresh settings/flags after waiting for a semaphore: an operator may
        # have held this target since discovery. Do this before reservations,
        # timestamp writes, queue moves, or job-status changes.
        if _manifest_upload_held(pre_manifest, _load_upload_holds(), pending_dir.parent.parent.name):
            return False

        # Reserve the browser profile BEFORE moving to uploading/. A busy
        # profile must leave the entry untouched in pending/ so it retries next
        # cycle without consuming a retry. Crash after reserve is harmless: the
        # SETNX reservation key self-expires (TTL 300s) and the entry stays in
        # pending/ — no orphan in uploading/ can occur.
        # YouTube uploads through the Data API: it never opens a browser, so a
        # Chrome session holding the profile must not block it.
        profile_id = _manifest_browser_profile_id(pre_manifest)
        if profile_id and str(pre_manifest.get("platform") or "").lower() != "youtube":
            try:
                reserved = await self._reserve_browser_profile(profile_id, pre_manifest)
            except Exception:
                logger.warning("upload_queue: profile reservation check failed for %s", profile_id, exc_info=True)
                reserved = False
            # Reservation awaits Redis, allowing an operator hold or manual
            # manifest fence to arrive while it is in flight. Re-read both
            # before even writing profile-busy backoff or moving the entry.
            try:
                pre_manifest = self._read_manifest(pending_dir)
                held = _manifest_upload_held(
                    pre_manifest, _load_upload_holds(), pending_dir.parent.parent.name
                )
            except Exception:
                await self._close_browser_profile(profile_id, keep_alive=True)
                raise
            if held:
                await self._close_browser_profile(profile_id, keep_alive=True)
                return False
            if not reserved:
                # Profile busy — entry stays pending, retried next cycle when
                # the profile frees, WITHOUT consuming an upload retry.
                pre_manifest.pop("uploading_started_at", None)
                pre_manifest["last_error"] = "profile busy, waiting"
                self._mark_profile_busy_backoff(pre_manifest)
                try:
                    pre_manifest_path.write_text(
                        json.dumps(pre_manifest, ensure_ascii=False, indent=2), encoding="utf-8"
                    )
                except OSError:
                    pass
                logger.info(
                    "upload_queue: browser profile %s busy — entry %s stays pending",
                    profile_id, pending_dir.name,
                )
                return False

        now_iso = datetime.now(tz=timezone.utc).isoformat()
        was_backing_off = pre_manifest.pop("next_attempt_at", None)
        pre_manifest.pop("profile_busy_count", None)
        if getattr(self, "_external_only", False):
            # Invalidate the previous outcome before starting another remote attempt.
            pre_manifest.pop("upload_result", None)
            pre_manifest.pop("failed_at", None)
            pre_manifest["status"] = "uploading"
            pre_manifest["uploading_started_at"] = now_iso
            pre_manifest_path.write_text(json.dumps(pre_manifest, ensure_ascii=False, indent=2), encoding="utf-8")
        already_marked = pre_manifest.get("uploading_started_at")
        if already_marked and not was_backing_off:
            now_iso = already_marked
        else:
            pre_manifest["uploading_started_at"] = already_marked or now_iso
            pre_manifest_path.write_text(json.dumps(pre_manifest, ensure_ascii=False, indent=2), encoding="utf-8")

        uploading_dir = self._move_entry(pending_dir, "uploading")
        if uploading_dir is None:
            # Move failed — release the profile reservation so other uploads
            # on this profile are not blocked for the full 30min TTL.
            if profile_id and str(pre_manifest.get("platform") or "").lower() != "youtube":
                await self._close_browser_profile(profile_id, keep_alive=True)
            return False

        manifest_path = uploading_dir / "manifest.json"
        manifest = self._resolve_entry_manifest_video_path(uploading_dir, self._read_manifest(uploading_dir))
        manifest["status"] = "uploading"
        manifest["uploading_started_at"] = datetime.now(tz=timezone.utc).isoformat()
        manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")

        # Track upload.started
        await track("upload.started", {
            "job_id": str(manifest.get("job_id") or ""),
            "platform": str(manifest.get("platform") or ""),
            "channel_id": str(manifest.get("channel_id") or ""),
        })

        result: dict[str, Any] | None = None
        profile_id = _manifest_browser_profile_id(manifest)
        try:
            await self._set_job_upload_state(manifest, "uploading")

            # Per-platform browser lifecycle (see _close_browser_profile):
            # Facebook keeps its login browser alive for the next upload;
            # TikTok self-launches its own browser per upload, so a
            # controller-managed browser must be closed after the upload.
            # YouTube uploads through the Data API and never touches a browser.
            # Only close browsers we actually started: one pre-opened by the
            # API/session-sync (already listening before our upload) is not
            # ours to kill — just release the reservation.
            platform = str(manifest.get("platform") or "").lower()
            browser_was_running = (
                await self._browser_was_running_before(profile_id) if platform != "youtube" else False
            )
            keep_alive = platform == "facebook" or browser_was_running
            refresh_task: asyncio.Task | None = None
            try:
                if profile_id and platform == "facebook":
                    parent_id = _resolve_facebook_parent_id(manifest)
                    if parent_id:
                        profile_path = _resolve_facebook_profile_path(parent_id)
                        devtools_port = browser_profile_devtools_port(parent_id)
                        open_url = "https://www.facebook.com"
                        page_target = str(manifest.get("page_target") or "").strip()
                        if page_target:
                            if page_target.startswith(("http://", "https://")):
                                parsed_host = (urlparse(page_target).hostname or "").lower()
                                if parsed_host in {
                                    "facebook.com",
                                    "www.facebook.com",
                                    "m.facebook.com",
                                    "m.business.facebook.com",
                                    "business.facebook.com",
                                }:
                                    open_url = page_target
                            elif ".." not in page_target and "//" not in page_target:
                                open_url = f"https://www.facebook.com/{page_target.lstrip('/')}"
                        await self._ensure_browser_open(
                            parent_id, profile_path, devtools_port, open_url, platform="facebook"
                        )

                # Hold the reservation for the whole upload: refresh the
                # SETNX key every minute so a long upload (10-30 min) can
                # never expire it and let a second worker reserve the same
                # profile mid-upload. YouTube reserves nothing (no browser).
                if profile_id and platform != "youtube":
                    refresh_task = asyncio.create_task(self._keep_reservation_alive(profile_id))

                quota_reserved = False
                if platform == "youtube":
                    # Charge the insert before the network call so two channels
                    # cannot spend the last of the project budget at once.
                    quota_reserved = await quota_budget.reserve(
                        self._redis, str(manifest.get("channel_id") or ""), self._youtube_channel_count()
                    )
                    if not quota_reserved:
                        _allowed, hold_reason = await quota_budget.can_upload(
                            self._redis, str(manifest.get("channel_id") or ""), self._youtube_channel_count()
                        )
                        result = {
                            "ok": False,
                            "platform": "youtube",
                            "status": "failed",
                            "error": "youtube quota hold: " + (hold_reason or "allowance reached"),
                        }
                if result is None:
                    raw_result = self._uploader(manifest)
                    result = await raw_result if inspect.isawaitable(raw_result) else raw_result
                    if quota_reserved and not _result_is_success(result):
                        await quota_budget.release(self._redis, str(manifest.get("channel_id") or ""))
            finally:
                if refresh_task is not None:
                    refresh_task.cancel()
                    try:
                        await refresh_task
                    except asyncio.CancelledError:
                        pass
                if profile_id and platform != "youtube":
                    # A failed Facebook upload must not leave its browser
                    # holding the profile: liveness then reports "busy" and
                    # every later attempt of that channel is refused.
                    keep = browser_was_running or (
                        keep_alive and result is not None and _result_is_success(result)
                    )
                    try:
                        await self._close_browser_profile(profile_id, keep_alive=keep)
                    except Exception:
                        logger.warning("upload_queue: failed to close browser profile %s after upload", profile_id, exc_info=True)
        except Exception as exc:
            if result is None or not _result_is_success(result):
                result = {"ok": False, "platform": manifest.get("platform"), "error": str(exc)}

        success = _result_is_success(result)
        if success:
            final_dir = self._move_entry(uploading_dir, "done")
            if final_dir is None:
                logger.info("upload queue entry disappeared during processing: %s", uploading_dir)
                return False
            self._write_result(final_dir, result)
            # Reload manifest after move — video_path now points to done/
            done_manifest = self._read_manifest(final_dir)
            await self._set_job_upload_state(done_manifest, "done", result)
            await self._mark_channel_login_ok(str(done_manifest.get("channel_id") or ""))
            job_id = str(done_manifest.get("job_id") or "")
            if not self._external_only:
                job_fields = await self._blackboard.get_job_fields(job_id) if job_id else {}
                # cleanup_paths (thumbnails/temp files) and the done/ queue video
                # are safe to remove immediately; source/output artifacts are not.
                await self._cleanup_after_upload(done_manifest, job_fields)
                if await self._safe_to_cleanup_job(job_id):
                    await self._cleanup_job_artifacts_async(job_id)
                else:
                    logger.info(
                        "upload cleanup: job %s kept (other channels/languages still pending)", job_id
                    )
            await track("upload.succeeded", {
                "job_id": str(manifest.get("job_id") or ""),
                "platform": str(manifest.get("platform") or ""),
                "channel_id": str(manifest.get("channel_id") or ""),
            })
            return True

        final_dir = self._move_entry(uploading_dir, "failed")
        if final_dir is None:
            logger.info("upload queue entry disappeared during processing: %s", uploading_dir)
            return False
        self._write_result(final_dir, result)
        await self._set_job_upload_state(manifest, "failed", result)
        err_msg = str(result.get("error") or result.get("message") or "").lower()
        error_code = str(result.get("error_code") or "")
        platform = str(manifest.get("platform") or "").lower()
        if platform == "youtube" and error_code == "YOUTUBE_TARGET_BLOCKED":
            failed_manifest = self._read_manifest(final_dir)
            failed_manifest["no_auto_retry"] = "true"
            failed_manifest["youtube_upload_blocked"] = "true"
            failed_manifest["youtube_upload_blocked_at"] = datetime.now(tz=timezone.utc).isoformat()
            failed_manifest["upload_error_code"] = error_code
            (final_dir / "manifest.json").write_text(json.dumps(failed_manifest, ensure_ascii=False, indent=2), encoding="utf-8")
            if self._redis:
                try:
                    cid_key = manifest.get("channel_id") or ""
                    await self._redis.hset(f"sv2:profiles:browser:{cid_key}", mapping={"youtube_upload_blocked": "1", "youtube_upload_blocked_at": failed_manifest["youtube_upload_blocked_at"], "youtube_upload_blocked_reason": str(result.get("error") or "")[:500], "youtube_upload_blocked_error_code": error_code})
                except Exception:
                    logger.warning("upload_queue: failed to persist YouTube quarantine in Redis for %s", manifest.get("channel_id"), exc_info=True)
            logger.error("upload_queue: quarantined YouTube target %s after explicit hard block (%s)", manifest.get("channel_id"), error_code)
        elif platform == "youtube" and (error_code == "YOUTUBE_QUOTA_HOLD" or "quotaexceeded" in err_msg or "uploadlimitexceeded" in err_msg or "quota hold" in err_msg):
            # Structured code wins: quota holds are retryable after the quota
            # window resets, for every content type. The old uploadLimitExceeded
            # branch parked ordinary videos forever with no_auto_retry=true.
            is_upload_limit = (
                error_code == "YOUTUBE_QUOTA_HOLD"
                or "uploadlimitexceeded" in err_msg
                or "upload limit exceeded" in err_msg
            )
            is_quota_exceeded = any(
                m in err_msg for m in ("quotaexceeded", "quota exceeded", "resource_exhausted")
            )
            if is_quota_exceeded and not is_upload_limit:
                await quota_budget.mark_exhausted(self._redis)
                retry_manifest = self._read_manifest(final_dir)
                retry_manifest["next_attempt_at"] = (
                    datetime.now(tz=timezone.utc)
                    + timedelta(seconds=quota_budget.seconds_to_reset())
                ).isoformat()
                retry_manifest["quota_hold_code"] = error_code or "YOUTUBE_QUOTA_HOLD"
                (final_dir / "manifest.json").write_text(
                    json.dumps(retry_manifest, ensure_ascii=False, indent=2), encoding="utf-8"
                )
            elif is_upload_limit:
                retry_manifest = self._read_manifest(final_dir)
                retry_manifest.pop("no_auto_retry", None)
                if _is_short_film_or_playlist_manifest(retry_manifest):
                    retry_manifest["next_attempt_at"] = (datetime.now(tz=timezone.utc) + timedelta(seconds=24 * 60 * 60)).isoformat()
                else:
                    retry_manifest["next_attempt_at"] = (
                        datetime.now(tz=timezone.utc)
                        + timedelta(seconds=quota_budget.seconds_to_reset())
                    ).isoformat()
                retry_manifest["quota_hold_code"] = error_code or "YOUTUBE_QUOTA_HOLD"
                (final_dir / "manifest.json").write_text(json.dumps(retry_manifest, ensure_ascii=False, indent=2), encoding="utf-8")
            else:
                retry_manifest = self._read_manifest(final_dir)
                retry_manifest["next_attempt_at"] = (datetime.now(tz=timezone.utc) + timedelta(seconds=30 * 60)).isoformat()
                retry_manifest["quota_hold_code"] = error_code or "YOUTUBE_QUOTA_HOLD"
                (final_dir / "manifest.json").write_text(json.dumps(retry_manifest, ensure_ascii=False, indent=2), encoding="utf-8")
        elif "quotaexceeded" in err_msg:
            await quota_budget.mark_exhausted(self._redis)
            retry_manifest = self._read_manifest(final_dir)
            retry_manifest["next_attempt_at"] = (datetime.now(tz=timezone.utc) + timedelta(seconds=quota_budget.seconds_to_reset())).isoformat()
            (final_dir / "manifest.json").write_text(json.dumps(retry_manifest, ensure_ascii=False, indent=2), encoding="utf-8")
        elif "quota hold" in err_msg:
            retry_manifest = self._read_manifest(final_dir)
            retry_manifest["next_attempt_at"] = (datetime.now(tz=timezone.utc) + timedelta(minutes=30)).isoformat()
            (final_dir / "manifest.json").write_text(json.dumps(retry_manifest, ensure_ascii=False, indent=2), encoding="utf-8")
        if "profile busy" in err_msg or "did not start on port" in err_msg:
            # Orphan Chrome holds the profile dir; back off (5-60 min) instead
            # of letting Phase 1 recover the entry on the very next cycle.
            failed_manifest = self._read_manifest(final_dir)
            self._mark_profile_busy_backoff(failed_manifest)
            (final_dir / "manifest.json").write_text(
                json.dumps(failed_manifest, ensure_ascii=False, indent=2), encoding="utf-8"
            )
        auth_markers = (
            "is not available or account is not logged in",
            "not logged in",
            "requires login",
            "browser profile is not upload-ready",
            "account is logged out",
            "session logged out",
            "not authenticated",
            "youtube_oauth_missing",
            "oauth token refresh failed",
            "youtube api token belongs to channel",
        )
        if any(m in err_msg for m in auth_markers) and not self._youtube_ready(manifest):
            cid = str(manifest.get("channel_id") or "")
            if cid and self._redis:
                try:
                    await self._redis.hset(
                        f"sv2:profiles:browser:{cid}",
                        mapping={
                            "login_required": "1",
                            "login_required_at": datetime.now(tz=timezone.utc).isoformat(),
                            "cookies_valid": "0",
                            "health": "bad",
                            "last_auth_error": err_msg[:500],
                        },
                    )
                except Exception as exc:
                    logger.debug("Failed setting login_required in redis: %s", exc)
                from sever.notify.webhook import notify_soon

                notify_soon(
                    f"profile {cid} cần đăng nhập lại: {err_msg[:120]}",
                    title="Login required",
                )
        failed_manifest = self._read_manifest(final_dir)
        failed_error = str(failed_manifest.get("last_error") or "")
        if result.get("no_auto_retry") or _is_ambiguous_upload_error(failed_error):
            # Uploader signalled an unconfirmed post (or the worker recognised
            # an ambiguous error): persist the manual-only flag on the entry.
            self._park_ambiguous_failed_entry(final_dir, failed_manifest, failed_error)
        await track("upload.failed", {
            "job_id": str(manifest.get("job_id") or ""),
            "platform": str(manifest.get("platform") or ""),
            "channel_id": str(manifest.get("channel_id") or ""),
            "error_message": str(result.get("error") or result.get("message") or "Upload failed")[:500],
        })
        return True

    def _move_entry(self, source_dir: Path, target_status: str) -> Path | None:
        if not source_dir.exists():
            return None
        channel_dir = source_dir.parents[1]
        target_dir = channel_dir / target_status / source_dir.name
        if getattr(self, "_external_only", False) and (target_dir.parent.is_symlink() or target_dir.is_symlink()):
            raise ValueError("invalid external queue destination")
        target_dir.parent.mkdir(parents=True, exist_ok=True)
        if target_dir.exists():
            if target_status == "done":
                timestamp_name = f"{source_dir.name}_{int(time.time())}"
                target_dir = channel_dir / target_status / timestamp_name
            if target_dir.exists():
                self._mark_move_conflict(source_dir, target_dir)
                return None
        shutil.move(str(source_dir), str(target_dir))
        return target_dir

    def _move_or_rename_conflict(self, source_dir: Path, target_status: str) -> Path | None:
        """Move *source_dir* into *target_status*, resolving slot collisions.

        First attempt goes to the plain slot; if a fresh entry already occupies
        it (e.g. re-publish raced the retry), rename the stale source with a
        timestamp suffix and retry once. Without this the failed entry would
        sit behind ``move_conflict`` forever while the fresh pending/{name}
        uploads, and the retry budget never burns for the stale copy.
        """
        target_dir = self._move_entry(source_dir, target_status)
        if target_dir is not None:
            return target_dir
        timestamp_name = f"{source_dir.name}_{int(time.time())}"
        renamed = source_dir.rename(source_dir.parent / timestamp_name)
        try:
            return self._move_entry(renamed, target_status)
        except Exception:
            logger.warning(
                "upload_queue: rename-retry move failed for %s -> %s", renamed, target_status
            )
            return None

    def _mark_move_conflict(self, source_dir: Path, target_dir: Path) -> None:
        """Mark a pending entry whose target slot is already occupied.

        Without a marker the worker re-attempts the move every cycle and spams
        ``upload queue move skipped because target exists``. Tagging the source
        manifest lets ``process_once`` skip it silently and surfaces the
        conflict to operators via the manifest itself.
        """
        manifest_path = source_dir / "manifest.json"
        try:
            manifest = self._read_manifest(source_dir)
        except (FileNotFoundError, json.JSONDecodeError):
            return
        already_marked = str(manifest.get("move_conflict") or "").lower() == "true"
        if not already_marked:
            logger.warning(
                "upload queue move skipped because target exists: %s", target_dir
            )
            manifest["move_conflict"] = "true"
            manifest["move_conflict_target"] = str(target_dir)
            manifest["last_error"] = manifest.get(
                "last_error",
                f"target slot already occupied: {target_dir.name}",
            )
            manifest_path.write_text(
                json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
            )

    def _resolve_entry_manifest_video_path(self, entry_dir: Path, manifest: dict[str, Any]) -> dict[str, Any]:
        current_video_path = _entry_video_path(entry_dir, manifest)
        if current_video_path is not None:
            manifest["video_path"] = str(current_video_path.absolute())
            (entry_dir / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
        return manifest

    def _write_result(self, entry_dir: Path, result: dict[str, Any]) -> None:
        (entry_dir / "upload_result.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        manifest_path = entry_dir / "manifest.json"
        manifest = self._resolve_entry_manifest_video_path(entry_dir, self._read_manifest(entry_dir))
        manifest["status"] = entry_dir.parent.name
        manifest["upload_result"] = result
        manifest["uploaded_at" if _result_is_success(result) else "failed_at"] = datetime.now(tz=timezone.utc).isoformat()
        if not _result_is_success(result):
            manifest["last_error"] = str(result.get("error") or result.get("message") or "Upload failed")
        if result.get("error_code") == FACEBOOK_SCHEDULE_VERIFY_FAILED:
            try:
                attempts = int(manifest.get("facebook_schedule_failures") or 0) + 1
            except (TypeError, ValueError):
                attempts = 3
            manifest["facebook_schedule_failures"] = attempts
            if attempts >= 3:
                manifest.update(no_auto_retry="true", upload_review_reason=FACEBOOK_SCHEDULE_VERIFY_FAILED)
        manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")

    def _job_manifest_upload_summary(
        self, job_id: str, job_fields: dict[str, str]
    ) -> dict[str, Any]:
        manifests: dict[str, str] = {}
        if job_id and self._base.exists():
            for status in ("pending", "uploading", "failed", "done"):
                for path in self._base.glob(f"*/{status}/*/manifest.json"):
                    try:
                        manifest = json.loads(path.read_text(encoding="utf-8"))
                    except (OSError, json.JSONDecodeError):
                        continue
                    if str(manifest.get("job_id") or "") == job_id:
                        manifests[str(manifest.get("channel_id") or path.parents[2].name)] = status
        return self._summarize_manifest_statuses(job_id, manifests, job_fields)

    def _summarize_manifest_statuses(
        self, job_id: str, manifests: dict[str, str], job_fields: dict[str, str]
    ) -> dict[str, Any]:
        try:
            configured = json.loads(job_fields.get("target_channels") or "[]")
        except (TypeError, json.JSONDecodeError):
            configured = []
        expected = {str(channel) for channel in configured if str(channel)} if isinstance(configured, list) else set()
        # Channels the publish stage intentionally skipped (e.g. TikTok over its
        # duration limit) never get a manifest; counting them keeps the job in
        # "partial" forever.
        try:
            skipped = set(json.loads(job_fields.get("publish_skipped_channels") or "[]"))
        except (TypeError, json.JSONDecodeError):
            skipped = set()
        expected -= {str(channel) for channel in skipped}
        expected.update(manifests)
        done = sum(manifests.get(channel) == "done" for channel in expected)
        uploading = sum(manifests.get(channel) == "uploading" for channel in expected)
        failed_exhausted = {
            channel for channel in expected
            if manifests.get(channel) == "failed" and self._manifest_retry_exhausted(channel, job_id)
        }
        in_progress = any(manifests.get(channel) in {None, "pending", "uploading"} for channel in expected)
        active = in_progress or any(
            manifests.get(channel) == "failed" and channel not in failed_exhausted
            for channel in expected
        )
        failed = sum(manifests.get(channel) == "failed" for channel in expected)
        return {
            "total": len(expected), "done": done, "uploading": uploading,
            "active": active, "in_progress": in_progress, "failed": failed,
        }

    async def _job_manifest_upload_summary_async(self, job_id: str) -> dict[str, Any]:
        return self._job_manifest_upload_summary(job_id, await self._blackboard.get_job_fields(job_id))

    def _manifest_retry_exhausted(self, channel_id: str, job_id: str) -> bool:
        for path in self._base.glob(f"{channel_id}/failed/*/manifest.json"):
            try:
                manifest = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if str(manifest.get("job_id") or "") == job_id:
                return _manifest_flag_true(manifest, "retry_exhausted")
        return False

    async def _cleanup_after_upload(
        self, manifest: dict[str, Any], job_fields: dict[str, str] | None = None
    ) -> None:
        if not _artifact_cleanup_enabled():
            return
        if any(str(manifest.get(key, "")).lower() in {"1", "true", "yes"}
               for key in ("keep_job_output_artifacts", "no_auto_retry", "retry_exhausted")):
            return
        job_id = str(manifest.get("job_id") or "")
        if not job_id or not getattr(self, "_blackboard", None):
            return
        try:
            job_fields = await self._blackboard.get_job_fields(job_id)
        except Exception:
            return
        if not _artifact_cleanup_enabled() or not _cleanup_parent_allowed(job_fields, require_uploaded=False):
            return
        protected_paths: set[Path] = set()
        if job_id and self._base.exists():
            for status in ("pending", "uploading", "failed"):
                for manifest_path in self._base.glob(f"*/{status}/*/manifest.json"):
                    try:
                        sibling = json.loads(manifest_path.read_text(encoding="utf-8"))
                    except (OSError, json.JSONDecodeError):
                        continue
                    if str(sibling.get("job_id") or "") != job_id:
                        continue
                    for key in ("video_path", "source_video_path"):
                        raw = sibling.get(key)
                        if raw:
                            try:
                                protected_paths.add(Path(str(raw)).resolve())
                            except OSError:
                                pass
                    for raw in sibling.get("cleanup_paths") or []:
                        try:
                            protected_paths.add(Path(str(raw)).resolve())
                        except OSError:
                            pass

        for raw_path in manifest.get("cleanup_paths") or []:
            path = Path(str(raw_path))
            try:
                protected = path.resolve() in protected_paths
            except OSError:
                protected = False
            if not protected and path.exists() and path.is_file():
                try:
                    path.unlink()
                except OSError as exc:
                    logger.debug("upload cleanup skipped %s: %s", path, exc)

        # Remove video file in done folder after successful upload to free space.
        # Giữ video_path trong output_dir: chỉ xóa file video nếu nó nằm trong upload_queue (done/)
        video_path = manifest.get("video_path")
        if video_path and not manifest.get("keep_job_output_artifacts", False):
            vp = Path(str(video_path))
            try:
                is_inside_queue = vp.resolve().is_relative_to(self._base.resolve())
            except Exception:
                is_inside_queue = False
            try:
                protected_video = vp.resolve() in protected_paths
            except OSError:
                protected_video = False
            if is_inside_queue and not protected_video and vp.exists() and vp.is_file():
                try:
                    vp.unlink()
                    logger.info("upload cleanup: removed queue video %s after upload", vp)
                except OSError as exc:
                    logger.debug("upload cleanup: failed to remove queue video %s: %s", vp, exc)

        # Do not delete source/output artifacts until every channel entry is done.
        job_id = str(manifest.get("job_id") or "")
        keep_artifacts = bool(manifest.get("keep_job_output_artifacts", False))
        if not keep_artifacts and job_id:
            try:
                manifests: dict[str, str] = {}
                for status in ("pending", "uploading", "failed", "done"):
                    for path in self._base.glob(f"*/{status}/*/manifest.json"):
                        try:
                            other = json.loads(path.read_text(encoding="utf-8"))
                        except (OSError, json.JSONDecodeError):
                            continue
                        if str(other.get("job_id") or "") == job_id:
                            manifests[str(other.get("channel_id") or path.parents[2].name)] = status
                summary = self._summarize_manifest_statuses(job_id, manifests, job_fields or {})
                has_other_pending = bool(summary["active"] or summary["done"] < summary["total"])
            except Exception as exc:
                logger.debug("upload cleanup: check other pending failed: %s", exc)
                has_other_pending = True

            # Channel completion alone cannot prove every target language was
            # published. Reuse the aggregate guard before deleting shared media.
            if not has_other_pending and await self._safe_to_cleanup_job(job_id):
                # 1. Clean up original source video path in output
                source_video = manifest.get("source_video_path")
                if source_video:
                    svp = Path(str(source_video))
                    if svp.exists() and svp.is_file():
                        try:
                            svp.unlink()
                            logger.info("upload cleanup: removed source video %s for job %s", svp, job_id)
                        except OSError as exc:
                            logger.debug("upload cleanup: failed to remove source video %s: %s", svp, exc)

                # 2. Clean up job output directory
                output_dir = manifest.get("output_dir")
                if output_dir:
                    from sever.workers.final_concat_worker import cleanup_job_artifacts
                    try:
                        cleanup_job_artifacts(output_dir)
                        logger.info("upload cleanup: cleaned artifacts in output_dir %s for job %s", output_dir, job_id)
                    except Exception as exc:
                        logger.debug("upload cleanup: failed to clean output_dir %s: %s", output_dir, exc)

                # 3. Clean up any leftover temporary files in scratch dir matching this job
                try:
                    from sever.config.static import get_scratch_dir
                    scratch = get_scratch_dir()
                    for pattern in (f"*{job_id}*", f"sever-concat-*{job_id}*", f"sever-tts-mix-*{job_id}*"):
                        for tmp_f in scratch.glob(pattern):
                            try:
                                if tmp_f.is_file():
                                    tmp_f.unlink()
                                elif tmp_f.is_dir():
                                    shutil.rmtree(tmp_f, ignore_errors=True)
                            except OSError:
                                pass
                except Exception:
                    pass

    async def _safe_to_cleanup_job(self, job_id: str) -> bool:
        """Guard shared by both artifact-cleanup paths.

        Cleanup is only safe when every target language has been published and
        every channel manifest is done. Keep artifacts for any non-terminal
        aggregate, any active/pending/failed manifest, or an explicit keep flag.
        """
        if not job_id or not getattr(self, "_blackboard", None) or not _artifact_cleanup_enabled():
            return False
        try:
            fields = await self._blackboard.get_job_fields(job_id)
        except Exception:
            logger.debug("upload cleanup: parent unavailable; retaining artifacts", exc_info=True)
            return False
        if not _cleanup_parent_allowed(fields):
            return False
        try:
            from sever.core.contracts import missing_publish_languages
            if missing_publish_languages(fields):
                return False
        except Exception:
            logger.debug("upload cleanup: publish-language check failed", exc_info=True)
            return False
        try:
            summary = await self._job_manifest_upload_summary_async(job_id)
        except Exception:
            logger.debug("upload cleanup: manifest summary failed for %s", job_id, exc_info=True)
            return False
        if summary["total"] <= 0 or summary["active"] or summary["done"] != summary["total"]:
            return False
        try:
            fresh = await self._blackboard.get_job_fields(job_id)
        except Exception:
            return False
        return _artifact_cleanup_enabled() and _cleanup_parent_allowed(fresh)

    @staticmethod
    def _unpublished_languages(job_fields: dict[str, str]) -> list[str]:
        try:
            languages = json.loads(job_fields.get("target_languages") or '["vi"]')
        except (TypeError, json.JSONDecodeError):
            languages = ["vi"]
        if not isinstance(languages, list):
            languages = ["vi"]
        return [
            str(lang)
            for lang in languages
            if str(job_fields.get(f"publish_state:{lang}" if str(lang) != "vi" else "publish_state") or "").lower()
            != "done"
        ]

    async def _cleanup_job_artifacts_async(self, job_id: str) -> None:
        if not job_id or not getattr(self, "_blackboard", None):
            return
        try:
            job_fields = await self._blackboard.get_job_fields(job_id)
            # Single authority for both cleanup paths: no deleting while any
            # language/channel is unfinished, regardless of aggregate status.
            if not await self._safe_to_cleanup_job(job_id):
                logger.info(
                    "upload cleanup: job %s not fully uploaded/published yet, preserving output_dir",
                    job_id,
                )
                return

            # Preserve media while any sibling manifest may still reference it,
            # including failed manifests kept for operator retry/evidence.
            has_other_active = False
            if self._base.exists():
                for st in ("pending", "uploading", "failed"):
                    for p in self._base.glob(f"*/{st}/*/manifest.json"):
                        try:
                            m = json.loads(p.read_text(encoding="utf-8"))
                            if str(m.get("job_id") or "") == job_id:
                                has_other_active = True
                                break
                        except Exception:
                            continue
                    if has_other_active:
                        break
            if has_other_active:
                logger.info("upload cleanup: job %s has active uploads remaining, preserving output_dir", job_id)
                return

            # Channel manifests can all be done while another target language was
            # never published (the old terminal-UPLOADING bug). Deleting
            # output_dir here removed overlay chunks the remaining language's
            # final_concat still needed, producing "Missing overlay chunk".
            unpublished = self._unpublished_languages(job_fields)
            if unpublished:
                logger.info(
                    "upload cleanup: job %s still has unpublished languages %s, preserving output_dir",
                    job_id, unpublished,
                )
                return

            output_dir = job_fields.get("output_dir", "")
            final_video = job_fields.get("final_video_path", "")
            if final_video and Path(final_video).exists():
                try:
                    Path(final_video).unlink()
                    logger.info("upload cleanup: removed final_video_path %s for job %s", final_video, job_id)
                except OSError as exc:
                    logger.debug("upload cleanup: failed to remove final video %s: %s", final_video, exc)
            if output_dir:
                from sever.workers.final_concat_worker import cleanup_job_artifacts
                cleanup_job_artifacts(output_dir)
                logger.info("upload cleanup: cleaned artifacts in output_dir %s for job %s", output_dir, job_id)
        except Exception as exc:
            logger.debug("upload cleanup: async output_dir cleanup failed: %s", exc)

    async def _ensure_browser_open(
        self, profile_id: str, profile_path: str, devtools_port: int, open_url: str, *, platform: str = ""
    ) -> None:
        """Ensure a login browser is running for the given profile before upload."""
        keep_alive_key = f"sv2:browser:keep_alive:{profile_id}"
        if await asyncio.to_thread(_check_port, devtools_port):
            logger.info("upload_queue: browser %s already running on port %d", profile_id, devtools_port)
            # Stale browser detection: the deterministic per-profile port may
            # still be listening from an orphaned Chrome (controller crashed,
            # or the process outlived its session). A stale browser's FB
            # session is expired, so uploading into it would fail. When the
            # port is already listening, verify the login FIRST — only fall
            # through to the open path after the port has been freed.
            stale = platform == "facebook" and await self._browser_stale_on_port(profile_id, devtools_port)
            if stale:
                logger.warning(
                    "upload_queue: browser %s on port %d is stale (no valid FB session) — closing and reopening",
                    profile_id, devtools_port,
                )
                await self._close_browser_on_port(profile_id, devtools_port)
                # Continue to the open path below; the port is free (or will
                # be within 15s) so the pending open command starts fresh.
            else:
                if platform == "facebook":
                    logger.info("upload_queue: fb-main Facebook login verified")
                # Periodic session keep-alive: visit FB every 30 min to prevent
                # server-side expiry. Only for a live, valid browser.
                now = time.time()
                last_keep_alive_raw = await self._redis.get(keep_alive_key)
                last_keep_alive = float(last_keep_alive_raw) if last_keep_alive_raw else 0
                if platform == "facebook" and (now - last_keep_alive) > 1800:  # 30 min
                    logger.info("upload_queue: refreshing FB session keep-alive for %s", profile_id)
                    try:
                        # Blocking CDP websocket ping — run in a worker thread.
                        await asyncio.to_thread(_facebook_keep_alive_ping_sync, devtools_port)
                        await self._redis.set(keep_alive_key, str(now))
                        logger.info("upload_queue: FB session keep-alive refreshed for %s", profile_id)
                    except Exception as exc:
                        logger.warning("upload_queue: FB keep-alive ping failed: %s", exc)
                return

        await self._redis.rpush(
            browser_controller_commands_key(),
            json.dumps({
                "command_id": f"upload_queue:{profile_id}:{int(time.time())}",
                "action": "open",
                "profile_id": profile_id,
                "platform": platform,
                "profile_path": profile_path,
                "open_url": open_url,
                "devtools_port": devtools_port,
                "requested_at": time.time(),
                "requested_by": "upload_queue",
            }, ensure_ascii=False),
        )

        # Wait up to 45s for browser to start
        deadline = time.time() + 45
        while time.time() < deadline:
            if await asyncio.to_thread(_check_port, devtools_port):
                logger.info("upload_queue: browser %s started on port %d", profile_id, devtools_port)
                break
            await asyncio.sleep(0.5)
        else:
            logger.error(
                "upload_queue: browser %s did not start on port %d within 45s — aborting upload",
                profile_id, devtools_port,
            )
            # B3: never fall through into a second Chrome on the same profile.
            # Reap/clean FIRST while we still hold the reservation, so no other
            # job can grab the profile between the kill and the release.
            try:
                from sever.upload_queue.base_agent import cleanup_browser_profile_locks, reap_profile_owner

                path = Path(profile_path)
                await asyncio.to_thread(reap_profile_owner, path, logger)
                await asyncio.to_thread(cleanup_browser_profile_locks, path)
            except Exception:
                logger.debug("upload_queue: profile cleanup after start timeout failed", exc_info=True)
            await self._close_browser_profile(profile_id, keep_alive=False)
            # Deliberately NOT worded as "profile busy": an unstartable browser
            # (controller/display/Chrome crash) must stay diagnosable and must
            # not be counted as a profile-busy incident.
            raise BrowserStartTimeout(
                f"browser {profile_id} did not start on port {devtools_port} within 45s"
            )

        # Verify Facebook login session is valid for FB platforms
        if platform == "facebook":
            if not await self._verify_facebook_login(profile_id, devtools_port):
                logger.warning("upload_queue: fb-main browser started but not logged in to Facebook")
            else:
                logger.info("upload_queue: fb-main Facebook login verified")

    async def _verify_facebook_login(self, profile_id: str, devtools_port: int) -> bool:
        """Check the browser has a valid Facebook session by looking for c_user cookie.

        The CDP websocket calls are blocking — run in a worker thread so the
        event loop is not stalled for the upload duration.
        """
        return await asyncio.to_thread(_verify_facebook_login_sync, profile_id, devtools_port)

    async def _reserve_browser_profile(
        self, profile_id: str, manifest: dict[str, Any], *, ttl_seconds: int = PROFILE_RESERVATION_TTL_SECONDS
    ) -> bool:
        """Atomically reserve a browser profile using SETNX (prevents TOCTOU race).

        Uses a dedicated Redis key ``sv2:profiles:browser:{id}:reserved_by`` with
        TTL so stale reservations auto-expire without needing reclamation logic.
        The base TTL (30 min) only covers a crashed worker: while an upload
        runs, ``_keep_reservation_alive`` re-expires the key every 60s.
        """
        reservation_key = f"{browser_profile_key(profile_id)}:reserved_by"
        instance_id = f"{manifest.get('job_id', 'upload_queue')}:{uuid.uuid4().hex[:8]}"
        acquired = await self._redis.set(reservation_key, instance_id, nx=True, ex=ttl_seconds)
        if not acquired:
            logger.debug("upload_queue: profile %s already reserved by another worker", profile_id)
            return False

        self._active_reservation_tokens[profile_id] = instance_id
        now = datetime.now(tz=timezone.utc).isoformat()
        await self._redis.hset(
            browser_profile_key(profile_id),
            mapping={
                "browser_state": "reserved",
                "browser_reserved_by": str(manifest.get("job_id") or "upload_queue"),
                "browser_reserved_at": now,
                "browser_last_seen_at": now,
                "profile_path": str(manifest.get("profile_path") or ""),
            },
        )
        return True

    async def _keep_reservation_alive(self, profile_id: str) -> None:
        """Re-expire the reservation key while the upload runs.

        Refreshes every ``_RESERVATION_REFRESH_SECONDS`` but only when we still
        own the key (Lua ownership check), so a crashed worker's reservation
        still expires naturally and never gets resurrected by a stale loop.
        """
        reservation_key = f"{browser_profile_key(profile_id)}:reserved_by"
        lua = """
        if redis.call('get', KEYS[1]) == ARGV[1] then
            redis.call('expire', KEYS[1], ARGV[2])
            return 1
        end
        return 0
        """
        token = self._active_reservation_tokens.get(profile_id)
        if not token:
            return
        while True:
            await asyncio.sleep(_RESERVATION_REFRESH_SECONDS)
            try:
                await self._redis.eval(lua, 1, reservation_key, token, PROFILE_RESERVATION_TTL_SECONDS)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.debug("upload_queue: reservation refresh failed for profile %s", profile_id, exc_info=True)

    async def _close_browser_profile(self, profile_id: str, *, keep_alive: bool = False) -> None:
        """Release the profile reservation; close the browser unless kept alive.

        Per-platform lifecycle: Facebook keeps its login browser running so the
        session persists across uploads (``keep_alive=True``, current behavior
        — reservation deleted, browser untouched). TikTok/YouTube self-launch
        their own browser per upload with the same user-data-dir, so a
        controller-managed browser left running on the profile's deterministic
        devtools port would make the next launch fail with a "profile in use"
        singleton conflict — those profiles must be closed after the upload.
        """
        token = self._active_reservation_tokens.pop(profile_id, None)
        if not token:
            return
        reservation_key = f"{browser_profile_key(profile_id)}:reserved_by"
        lua = """
        if redis.call('get', KEYS[1]) == ARGV[1] then
            redis.call('del', KEYS[1])
            return 1
        end
        return 0
        """
        try:
            await self._redis.eval(lua, 1, reservation_key, token)
        except Exception:
            pass
        if keep_alive:
            await self._redis.hset(
                browser_profile_key(profile_id),
                mapping={
                    "browser_state": "running",
                    "browser_reserved_by": "",
                    "browser_reserved_at": "",
                    "browser_last_seen_at": datetime.now(tz=timezone.utc).isoformat(),
                },
            )
            return
        await self._redis.rpush(
            browser_controller_commands_key(),
            json.dumps({
                "action": "close",
                "profile_id": profile_id,
                "requested_by": "upload_queue",
            }, ensure_ascii=False),
        )
        # Browser controller sets browser_state=closed on close; also clear the
        # reservation fields here in case the controller is not running.
        await self._redis.hset(
            browser_profile_key(profile_id),
            mapping={
                "browser_state": "closed",
                "browser_reserved_by": "",
                "browser_reserved_at": "",
                "browser_last_seen_at": datetime.now(tz=timezone.utc).isoformat(),
            },
        )

    async def _browser_was_running_before(self, profile_id: str) -> bool:
        """True when a browser for this profile was already listening before our upload.

        The deterministic per-profile devtools port may be occupied by a
        browser the API/session-sync opened (user-driven). We only close
        browsers we started ourselves — a pre-opened one is not ours to kill.
        """
        if not profile_id:
            return False
        try:
            port = browser_profile_devtools_port(profile_id)
        except Exception:
            return False
        return await asyncio.to_thread(_check_port, port)

    async def _browser_stale_on_port(self, profile_id: str, devtools_port: int) -> bool:
        """True when the browser on the port has no valid Facebook login.

        A port still listening with a dead session means an orphaned/stale
        browser (controller crashed, Chrome outlived its session) — uploading
        into it would fail. Reopening the profile dir is only safe after the
        stale process has been closed.
        """
        return not await self._verify_facebook_login(profile_id, devtools_port)

    async def _close_browser_on_port(self, profile_id: str, devtools_port: int) -> None:
        """Close the browser occupying the port and wait until it frees it."""
        await self._redis.rpush(
            browser_controller_commands_key(),
            json.dumps({
                "action": "close",
                "profile_id": profile_id,
                "requested_by": "upload_queue",
            }, ensure_ascii=False),
        )
        deadline = time.time() + 15
        while time.time() < deadline:
            if not await asyncio.to_thread(_check_port, devtools_port):
                logger.info("upload_queue: stale browser %s closed, port %d freed", profile_id, devtools_port)
                return
            await asyncio.sleep(0.5)
        logger.warning(
            "upload_queue: stale browser %s still holds port %d after 15s — continuing anyway",
            profile_id, devtools_port,
        )

    async def _set_job_upload_state(
        self,
        manifest: dict[str, Any],
        state: str,
        result: dict[str, Any] | None = None,
    ) -> None:
        if getattr(self, "_external_only", False):
            return
        job_id = str(manifest.get("job_id") or "")
        if not job_id:
            return
        now = datetime.now(tz=timezone.utc).isoformat()
        channel_id = str(manifest.get("channel_id") or "unknown")
        channel_field = re.sub(r"[^a-zA-Z0-9_-]", "_", channel_id)
        mapping: dict[str, str] = {
            f"upload_state:{channel_field}": state,
            "updated_at": now,
        }
        if state == "uploading":
            mapping[f"upload_started_at:{channel_field}"] = now
        elif state == "done":
            mapping[f"uploaded_at:{channel_field}"] = now
            mapping[f"upload_result:{channel_field}"] = json.dumps(result or {}, ensure_ascii=False)[:4000]
        elif state == "failed":
            error = str((result or {}).get("error") or (result or {}).get("message") or "Upload failed")
            mapping[f"upload_error:{channel_field}"] = error[:1000]
            mapping[f"upload_result:{channel_field}"] = json.dumps(result or {}, ensure_ascii=False)[:4000]

        # Aggregate per-channel manifests. One successful channel must not make
        # the whole job terminal while sibling channel uploads remain pending.
        summary = await self._job_manifest_upload_summary_async(job_id)
        if summary["in_progress"]:
            overall_state = "uploading" if summary["uploading"] else ("partial" if summary["done"] else "queued")
            mapping["upload_state"] = overall_state
            target_status: JobStatus | None = None
        elif summary["active"] and summary["done"]:
            mapping["upload_state"] = "partial_failed"
            mapping["upload_error"] = str((result or {}).get("error") or (result or {}).get("message") or "One or more channel uploads failed")[:1000]
            target_status = None
        elif summary["total"] > 0 and summary["done"] == summary["total"]:
            mapping["upload_state"] = "done"
            mapping["uploaded_at"] = now
            mapping["upload_result"] = json.dumps(result or {}, ensure_ascii=False)[:4000]
            target_status = JobStatus.UPLOADED
        elif summary["total"] > 0:
            mapping["upload_state"] = "partial_failed" if summary["done"] else "failed_pending_retry"
            mapping["upload_error"] = str((result or {}).get("error") or (result or {}).get("message") or "One or more channel uploads failed")[:1000]
            target_status = JobStatus.UPLOAD_FAILED if summary["failed"] == summary["total"] else None
        else:
            mapping["upload_state"] = state
            target_status = None

        current_status = await self._blackboard.get_job_status(job_id)
        if target_status is None:
            if current_status == JobStatus.RUNNING:
                try:
                    await self._blackboard.set_job_status(job_id, JobStatus.RUNNING, JobStatus.READY_FOR_UPLOAD)
                    current_status = JobStatus.READY_FOR_UPLOAD
                except Exception as bridge_exc:
                    logger.debug("upload_queue: could not bridge RUNNING -> READY_FOR_UPLOAD for %s: %s", job_id, bridge_exc)
                    current_status = await self._blackboard.get_job_status(job_id) or current_status
            if current_status == JobStatus.READY_FOR_UPLOAD:
                try:
                    await self._blackboard.set_job_status(job_id, JobStatus.READY_FOR_UPLOAD, JobStatus.UPLOADING)
                    current_status = JobStatus.UPLOADING
                except Exception as bridge_exc:
                    logger.debug("upload_queue: could not bridge READY_FOR_UPLOAD -> UPLOADING for %s: %s", job_id, bridge_exc)
                    current_status = await self._blackboard.get_job_status(job_id) or current_status
            if current_status != JobStatus.UPLOADING:
                mapping.pop("status", None)
            await self._blackboard.set_job_fields(job_id, mapping)
            logger.info(
                "upload_queue: job %s aggregate remains %s (%d/%d manifests done)",
                job_id, mapping["upload_state"], summary["done"], summary["total"],
            )
            return
        # Proper state transition via BlackboardClient, not raw hset.
        if target_status is not None and current_status is None:
            # Legacy/corrupt job hashes can be missing `status` (e.g. a prior
            # recovery/import lost it). The transition matrix has no state to
            # move from, but leaving the job statusless makes it invisible to
            # cleanup/terminal logic forever once all manifests finish.
            logger.warning(
                "upload_queue: job %s missing status — healing to %s from aggregate upload_state=%s",
                job_id, target_status.value, mapping.get("upload_state"),
            )
            mapping["status"] = target_status.value
            try:
                await self._blackboard.redis_client.srem(active_jobs_key(), job_id)
                await self._blackboard.redis_client.srem(pipeline_active_jobs_key(), job_id)
            except Exception as exc:
                logger.debug("upload_queue: active-set cleanup failed for %s: %s", job_id, exc)
        elif target_status is not None and current_status is not None:
            # Skip transitions that are no-ops (already at target) or that would
            # leave a terminal status (uploaded / upload_failed). Re-picking up
            # an already-uploaded job — for example after an operator unstucks
            # a duplicate manifest — must not crash on the transition matrix.
            if current_status == target_status:
                logger.debug(
                    "upload_queue: status already %s for job %s — skipping transition",
                    target_status.value, job_id,
                )
            elif current_status in {JobStatus.UPLOADED, JobStatus.CANCELLED}:
                logger.warning(
                    "upload_queue: refusing to transition terminal status %s -> %s for job %s",
                    current_status.value, target_status.value, job_id,
                )
                return
            else:
                # Chuyển trạng thái trung gian nếu job vẫn ở RUNNING hoặc READY_FOR_UPLOAD
                if current_status == JobStatus.RUNNING:
                    try:
                        await self._blackboard.set_job_status(job_id, JobStatus.RUNNING, JobStatus.READY_FOR_UPLOAD)
                        current_status = JobStatus.READY_FOR_UPLOAD
                    except Exception as bridge_exc:
                        logger.debug("upload_queue: could not bridge RUNNING -> READY_FOR_UPLOAD for %s: %s", job_id, bridge_exc)
                        current_status = await self._blackboard.get_job_status(job_id) or current_status

                if current_status == JobStatus.READY_FOR_UPLOAD and target_status in {JobStatus.UPLOADED, JobStatus.UPLOAD_FAILED}:
                    try:
                        await self._blackboard.set_job_status(job_id, JobStatus.READY_FOR_UPLOAD, JobStatus.UPLOADING)
                        current_status = JobStatus.UPLOADING
                    except Exception as bridge_exc:
                        logger.debug("upload_queue: could not bridge READY_FOR_UPLOAD -> UPLOADING for %s: %s", job_id, bridge_exc)
                        current_status = await self._blackboard.get_job_status(job_id) or current_status

                if current_status != target_status:
                    try:
                        await self._blackboard.set_job_status(job_id, current_status, target_status)
                    except Exception as exc:
                        logger.warning(
                            "upload_queue: status transition %s -> %s failed for job %s: %s",
                            current_status.value, target_status.value, job_id, exc,
                        )
                        # CAS divergence: the expected current status did not match Redis.
                        # Common when another process raced the same transition.  Fall
                        # back to a direct hset so the job status *does* get set even
                        # when the CAS misses — leaving it at PENDING would strand the
                        # job when a subsequent call tries PENDING -> UPLOADED (invalid
                        # transition).  The fallback is gated on the target status being
                        # a valid next step from where we think we are: if not we bail.
                        from sever.core.transitions import validate_job_transition
                        try:
                            validate_job_transition(current_status, target_status)
                            mapping["status"] = target_status.value
                        except Exception:
                            logger.warning(
                                "upload_queue: cannot fallback-set status for job %s: "
                                "%s -> %s is not a valid transition",
                                job_id, current_status.value, target_status.value,
                            )
        await self._blackboard.set_job_fields(job_id, mapping)


def _manifest_browser_profile_id(manifest: dict[str, Any]) -> str:
    platform = str(manifest.get("platform") or "").lower()
    if platform == "facebook":
        # Facebook page uploads use the login parent as the browser profile
        parent_id = _resolve_facebook_parent_id(manifest)
        if parent_id:
            return parent_id
        explicit = str(manifest.get("browser_profile_id") or "").strip()
        if explicit:
            return explicit
    explicit = str(manifest.get("browser_profile_id") or manifest.get("profile_id") or "").strip()
    if explicit:
        return explicit
    profile_path = str(manifest.get("profile_path") or "").strip()
    return Path(profile_path).name if profile_path else ""


def _youtube_channel_ucid(manifest: dict[str, Any]) -> str:
    """Channel UCID for a manifest, falling back to the profile config."""
    ucid = str(manifest.get("channel_ucid") or "").strip()
    if ucid:
        return ucid
    profile_id = str(manifest.get("channel_id") or manifest.get("browser_profile_id") or "").strip()
    if not profile_id:
        return ""
    try:
        from sever.data.db import BrowserProfilesDB

        profile = BrowserProfilesDB.get(profile_id)
        if profile:
            return str((profile.get("config") or {}).get("channel_ucid") or "").strip()
    except Exception:
        logger.debug("upload_queue: channel_ucid lookup failed for %s", profile_id, exc_info=True)
    return ""


def _youtube_token_ready(manifest: dict[str, Any]) -> bool:
    """True when the manifest's channel can upload through the Data API.

    Older failed entries still carry Chrome-era auth errors ("Studio is not
    available or account is not logged in"). Once an OAuth token exists for the
    channel, that history must not keep the entry parked.
    """
    if str(manifest.get("platform") or "").lower() != "youtube":
        return False
    profile_id = str(manifest.get("channel_id") or manifest.get("browser_profile_id") or "").strip()
    from sever.upload_queue.oauth_tokens import has_token

    return has_token(profile_id, _youtube_channel_ucid(manifest))


def _check_port(port: int, host: str = "127.0.0.1") -> bool:
    """Return True if a TCP port is listening on the given host."""
    try:
        sock = socket.create_connection((host, port), timeout=0.3)
        sock.close()
        return True
    except Exception:
        return False


def _decode_redis_value(value: Any) -> str:
    return value.decode() if isinstance(value, bytes) else str(value or "")


VIDEO_FILE_SUFFIXES = {".mp4", ".mov", ".mkv", ".avi", ".webm", ".m4v"}


def _is_video_file(path: Path) -> bool:
    return path.is_file() and path.suffix.lower() in VIDEO_FILE_SUFFIXES


def _entry_video_path(entry_dir: Path, manifest: dict[str, Any]) -> Path | None:
    original_path = Path(str(manifest.get("video_path") or ""))
    if original_path.name:
        candidate = entry_dir / original_path.name
        if _is_video_file(candidate):
            return candidate
        if _is_video_file(original_path):
            return original_path
    candidates = sorted(path for path in entry_dir.iterdir() if _is_video_file(path))
    return candidates[0] if candidates else None


def _parse_episode_number(value: Any) -> int | None:
    try:
        val_str = str(value).strip()
        if "." in val_str:
            return int(float(val_str))
        return int(val_str)
    except (TypeError, ValueError):
        return None


def _parse_datetime(value: Any) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed


def _result_is_success(result: dict[str, Any]) -> bool:
    if result.get("ok") is True:
        return True
    status = str(result.get("status") or "").lower()
    return status in {"success", "uploaded", "published", "done", "scheduled"}
