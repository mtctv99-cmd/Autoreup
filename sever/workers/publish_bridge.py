from __future__ import annotations

import asyncio
import json
import logging
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sever.api.services.profiles import upload_target_from_browser_profile
from sever.config.runtime_settings import get_runtime_settings
from sever.data.db import BrowserProfilesDB

logger = logging.getLogger(__name__)

TEMPORARY_COMPATIBILITY_EXCEPTIONS: dict[str, dict[str, str]] = {
    "PublishBridgeAdapter": {
        "scope": "legacy/external publish infrastructure",
        "why": "Preserves current manifest + upload-target integration during migration.",
        "limit": "Boundary translation only; no publish policy or config authority.",
    },
}


class PublishBridgeAdapter:
    """Temporary compatibility bridge for legacy/external publish infrastructure.

    This is not the target architecture. Keep it as a narrow translation layer
    only; do not let publish policy or config authority accumulate here.
    """

    async def get_upload_target(self, channel_id: str) -> dict[str, Any] | None:
        try:
            from app.services.account_service import account_service  # type: ignore
        except ImportError:
            account_service = None

        if account_service is not None:
            try:
                target = account_service.resolve_upload_target(channel_id)
                if target:
                    return target
            except Exception as exc:
                logger.warning("sever upload target adapter failed for %s: %s", channel_id, exc)

        target = await _runtime_upload_target(channel_id)
        if target:
            return target

        target = _browser_profile_upload_target(channel_id)
        if target:
            return target
        return None

    def write_publish_manifest(self, *, manifest: dict[str, Any], channel_id: str) -> bool:
        try:
            _write_to_drop_folder(manifest, channel_id)
            return True
        except Exception as exc:
            logger.warning("sever publish adapter failed for %s: %s", channel_id, exc)
            return False

    def create_publish_manifest(self, **kwargs: Any) -> dict[str, Any]:
        return _create_manifest(**kwargs)


def _create_manifest(**kwargs: Any) -> dict[str, Any]:
    manifest = dict(kwargs)
    manifest.setdefault("created_at", datetime.now(tz=timezone.utc).isoformat())
    manifest.setdefault("status", "pending")
    return manifest


def _write_to_drop_folder(manifest: dict[str, Any], channel_id: str) -> str:
    base_dir = Path(str(manifest.get("upload_queue_base") or "data/upload_queue"))
    job_id = str(manifest.get("job_id") or "")
    artifact_kind = str(manifest.get("artifact_kind") or "")
    if not job_id:
        raise ValueError("publish manifest requires job_id")

    source_video = Path(str(manifest.get("video_path") or ""))
    if not source_video.exists():
        raise FileNotFoundError(f"Publish video file not found: {source_video}")

    job_dir_name = f"{job_id}_{artifact_kind}" if artifact_kind else job_id
    job_dir = base_dir / channel_id / "pending" / job_dir_name
    job_dir.mkdir(parents=True, exist_ok=True)

    video_ext = source_video.suffix or ".mp4"
    dest_video = job_dir / f"video{video_ext}"
    shutil.copy2(source_video, dest_video)

    payload = dict(manifest)
    payload["channel_id"] = channel_id
    payload["video_path"] = str(dest_video.absolute())
    payload.setdefault("created_at", datetime.now(tz=timezone.utc).isoformat())
    payload.setdefault("status", "pending")
    payload.pop("upload_queue_base", None)

    with (job_dir / "manifest.json").open("w", encoding="utf-8") as file:
        json.dump(payload, file, ensure_ascii=False, indent=2)
    return str(job_dir)


async def _run_coro_sync(async_func, *args, **kwargs):
    """Run an async function in a dedicated thread with its own event loop."""
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(None, _run_in_new_loop, async_func, args, kwargs)


def _run_in_new_loop(async_func, args, kwargs):
    """Run async function in a brand-new event loop."""
    new_loop = asyncio.new_event_loop()
    asyncio.set_event_loop(new_loop)
    try:
        return new_loop.run_until_complete(async_func(*args, **kwargs))
    finally:
        new_loop.close()


async def _runtime_upload_target(channel_id: str) -> dict[str, Any] | None:
    settings = await _run_coro_sync(get_runtime_settings)
    publish = settings.get("publish", {}) if isinstance(settings, dict) else {}
    channels = publish.get("channels", {}) if isinstance(publish, dict) else {}
    target = channels.get(channel_id) if isinstance(channels, dict) else None
    if not isinstance(target, dict):
        return None
    if target.get("enabled") is False:
        return None
    return dict(target)


def _browser_profile_upload_target(channel_id: str) -> dict[str, Any] | None:
    profile = BrowserProfilesDB.get(channel_id)
    if not profile or profile.get("type") != "upload":
        return None
    target = upload_target_from_browser_profile(profile)
    if not target.get("platform"):
        return None
    return target


_PUBLISH_BRIDGE = PublishBridgeAdapter()


async def get_upload_target(channel_id: str) -> dict[str, Any] | None:
    return await _PUBLISH_BRIDGE.get_upload_target(channel_id)


def write_publish_manifest(*, manifest: dict[str, Any], channel_id: str) -> bool:
    return _PUBLISH_BRIDGE.write_publish_manifest(manifest=manifest, channel_id=channel_id)


def create_publish_manifest(**kwargs: Any) -> dict[str, Any]:
    return _PUBLISH_BRIDGE.create_publish_manifest(**kwargs)


__all__ = [
    "PublishBridgeAdapter",
    "TEMPORARY_COMPATIBILITY_EXCEPTIONS",
    "create_publish_manifest",
    "get_upload_target",
    "write_publish_manifest",
]
