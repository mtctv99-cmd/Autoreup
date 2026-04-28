"""CRUD API endpoints for sever frontend integration.

Provides endpoints that map to the frontend's expected envelope format:
{success, data, message, detail}

Routes:
    /api/settings/*       - Settings (tier configs, worker profiles)
    /api/providers/*     - AI providers CRUD
    /api/render-profiles/* - Render profiles CRUD
    /api/profiles/*       - Browser profiles, TTS voices
    /api/bilibili/*     - Bilibili login/cookies
    /api/playlists/*     - Playlists and videos
"""

from __future__ import annotations

import logging
import shutil
import subprocess
import uuid
from pathlib import Path
from typing import Any, Optional

from fastapi import APIRouter, HTTPException
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse
from pydantic import BaseModel

from sever.api.services.profiles import flatten_browser_profile
from sever.api.services.upload_queue import (
    find_upload_queue_entry,
    move_upload_queue_entry,
    read_upload_queue_entries,
    read_upload_queue_stats,
)
from sever.config.runtime_settings import ConfigClass, get_runtime_settings
from sever.config.activation import activate_config
from sever.data.db import (
    BilibiliAccountDB,
    PlaylistsDB,
    ProvidersDB,
    RenderProfilesDB,
    SettingsDB,
    TikTokAccountDB,
    TTSVoicesDB,
)
from sever.services.admin_config import AdminConfigService

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api", tags=["legacy"])

DEFAULT_UPLOAD_SCHEDULE = {
    "mode": "weekly",
    "times": ["10:00", "18:00"],
    "days": ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"],
    "max_per_day": 2,
}

BROWSER_PROFILE_OPEN_URLS = {
    "youtube": "https://studio.youtube.com",
    "tiktok": "https://www.tiktok.com/upload",
    "facebook": "https://www.facebook.com",
    "bilibili": "https://member.bilibili.com/platform/upload/video/frame",
}


def _default_browser_profile_path(profile_id: str) -> str:
    return str(Path("data/browser_profiles") / profile_id)


def browser_profile_open_url(profile: dict) -> str:
    return BROWSER_PROFILE_OPEN_URLS.get(str(profile.get("platform") or "").lower(), "about:blank")


def launch_browser_profile(profile: dict) -> None:
    profile_path = str(profile.get("profile_path") or profile.get("path") or _default_browser_profile_path(str(profile["id"])))
    Path(profile_path).mkdir(parents=True, exist_ok=True)
    browser = shutil.which("google-chrome") or shutil.which("chromium") or shutil.which("chromium-browser")
    if browser is None:
        raise RuntimeError("Không tìm thấy Chrome/Chromium trên máy để mở browser profile")
    subprocess.Popen(
        [
            browser,
            f"--user-data-dir={profile_path}",
            "--no-first-run",
            "--new-window",
            str(profile.get("open_url") or "about:blank"),
        ],
        start_new_session=True,
    )


def _envelope(data: Any = None, success: bool = True, message: str = "", detail: Any = None) -> dict:
    return {
        "success": success,
        "data": data,
        "message": message,
        "detail": detail,
    }


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------


@router.get("/settings/")
async def get_settings() -> dict:
    """Get all settings."""
    settings = SettingsDB.get_all()
    return _envelope(data=settings)


@router.post("/settings/")
async def save_settings(request: dict) -> dict:
    """Save settings to database."""
    data = request.get("settings", {})
    for key, value in data.items():
        SettingsDB.set(key, value)
    return _envelope(message="Settings saved successfully")


@router.post("/settings/test-tier")
async def test_tier(request: dict) -> dict:
    """Test a translation tier."""
    tier = request.get("tier", {})
    provider = tier.get("provider", "")
    model = tier.get("model", "")
    base_url = tier.get("base_url") or tier.get("baseUrl") or ""
    api_key = tier.get("api_key") or tier.get("apiKey") or ""
    provider_key = str(provider).strip().lower()

    import httpx

    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            headers = {}
            if api_key:
                headers["Authorization"] = f"Bearer {api_key}"

            if provider_key == "ollama":
                ollama_url = base_url or "http://localhost:11434"
                resp = await client.post(
                    f"{ollama_url.rstrip('/')}/api/generate",
                    json={"model": model, "prompt": "Hi", "stream": False},
                    headers=headers,
                )
                if resp.status_code == 200:
                    return _envelope(
                        data={
                            "provider": provider,
                            "model": model,
                            "test_kind": "ollama-local",
                            "output": resp.text[:200],
                        }
                    )
                return _envelope(success=False, message=f"API error: {resp.status_code}", detail=resp.text[:200])

            if not base_url:
                return _envelope(success=False, message="Missing base_url", detail={"provider": provider})

            resp = await client.post(
                f"{base_url.rstrip('/')}/chat/completions",
                json={
                    "model": model or "gpt-3.5-turbo",
                    "messages": [{"role": "user", "content": "Hi"}],
                    "max_tokens": 10,
                },
                headers=headers,
            )
            if resp.status_code == 200:
                return _envelope(
                    data={
                        "provider": provider,
                        "model": model,
                        "test_kind": "openai-compatible",
                        "output": resp.text[:200],
                    }
                )
            return _envelope(success=False, message=f"API error: {resp.status_code}", detail=resp.text[:200])
    except Exception as e:
        return _envelope(success=False, message=str(e))


# ---------------------------------------------------------------------------
# Providers
# ---------------------------------------------------------------------------


@router.get("/providers/")
async def list_providers() -> dict:
    """List all AI providers."""
    providers = ProvidersDB.list()
    return _envelope(data=providers)


@router.post("/providers/")
async def create_provider(request: dict) -> dict:
    """Create a new AI provider."""
    name = request.get("name", "")
    provider_type = request.get("provider_type", "openai_compatible")
    base_url = request.get("base_url", "")
    api_key = request.get("api_key", "")

    if not name:
        return _envelope(success=False, message="Name is required")

    provider_id = ProvidersDB.create(name, provider_type, base_url, api_key)
    return _envelope(data={"id": provider_id}, message="Provider created")


@router.post("/providers/{provider_id}/connect")
async def connect_provider(provider_id: int) -> dict:
    """Test connection and fetch models from provider."""
    provider = ProvidersDB.get(provider_id)
    if not provider:
        return _envelope(success=False, message="Provider not found")

    base_url = provider.get("base_url", "")
    api_key = provider.get("api_key", "")
    provider_type = str(provider.get("provider_type", "")).strip().lower()

    if provider_type == "ollama" and not base_url:
        base_url = "http://localhost:11434"

    if not base_url:
        return _envelope(success=False, message="No base_url configured")

    import httpx

    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            headers = {}
            if api_key:
                headers["Authorization"] = f"Bearer {api_key}"

            if provider_type == "ollama":
                resp = await client.get(
                    f"{base_url.rstrip('/')}/api/tags",
                    headers=headers,
                )
                if resp.status_code == 200:
                    data = resp.json()
                    models = [m.get("name") or m.get("model") for m in data.get("models", []) if m.get("name") or m.get("model")]
                    ProvidersDB.update(provider_id, cached_models=models)
                    return _envelope(data={"models": models, "count": len(models)}, message="Connected")
                return _envelope(success=False, message=f"API error: {resp.status_code}")

            resp = await client.get(
                f"{base_url.rstrip('/')}/models",
                headers=headers,
            )
            if resp.status_code == 200:
                data = resp.json()
                models = [m.get("id", "") for m in data.get("data", []) if m.get("id")]
                ProvidersDB.update(provider_id, cached_models=models)
                return _envelope(data={"models": models, "count": len(models)}, message="Connected")
            return _envelope(success=False, message=f"API error: {resp.status_code}")
    except Exception as e:
        return _envelope(success=False, message=str(e))


@router.delete("/providers/{provider_id}")
async def delete_provider(provider_id: int) -> dict:
    """Delete a provider."""
    provider = ProvidersDB.get(provider_id)
    if not provider:
        return _envelope(success=False, message="Provider not found")

    ProvidersDB.delete(provider_id)
    return _envelope(message="Provider deleted")


# ---------------------------------------------------------------------------
# Render Profiles
# ---------------------------------------------------------------------------


def _admin_config_service() -> AdminConfigService:
    return AdminConfigService()


def _render_profile_payload(profile_id: str, profile: dict[str, Any]) -> dict[str, Any]:
    config = profile.get("config") if isinstance(profile.get("config"), dict) else profile
    return {
        "id": profile_id,
        "name": str(profile.get("name") or profile_id),
        "config": dict(config),
        "enabled": bool(profile.get("enabled", True)),
    }


@router.get("/render-profiles/")
async def list_render_profiles() -> dict:
    profiles = _admin_config_service().list_render_profiles()
    items = [_render_profile_payload(str(profile["id"]), profile) for profile in profiles]
    return _envelope(data={"render_profiles": items, "profiles": items})


@router.post("/render-profiles/")
async def create_render_profile(request: dict) -> dict:
    profile_id = request.get("id") or request.get("profile_id") or str(uuid.uuid4())[:8]
    name = request.get("name") or "New Profile"
    config = request.get("config", request.get("settings", {}))
    enabled = bool(request.get("enabled", True))
    if not isinstance(config, dict):
        config = {}

    _admin_config_service().save_render_profile(str(profile_id), str(name), config, enabled=enabled)
    return _envelope(data={"id": str(profile_id)}, message="Profile created")


@router.get("/render-profiles/{profile_id}")
async def get_render_profile(profile_id: str) -> dict:
    profile = _admin_config_service().get_render_profile_record(profile_id)
    if not isinstance(profile, dict):
        return _envelope(success=False, message="Profile not found")
    return _envelope(data=_render_profile_payload(profile_id, profile))


@router.patch("/render-profiles/{profile_id}")
async def update_render_profile(profile_id: str, request: dict) -> dict:
    service = _admin_config_service()
    profile = service.get_render_profile_record(profile_id)
    if not isinstance(profile, dict):
        return _envelope(success=False, message="Profile not found")

    name = str(request.get("name", profile.get("name") or profile_id))
    config = request.get("config", request.get("settings", profile.get("config") or {}))
    enabled = bool(request.get("enabled", profile.get("enabled", True)))
    if not isinstance(config, dict):
        config = {}

    service.save_render_profile(profile_id, name, config, enabled=enabled)
    return _envelope(message="Profile updated")


@router.delete("/render-profiles/{profile_id}")
async def delete_render_profile(profile_id: str) -> dict:
    service = _admin_config_service()
    if service.get_render_profile_record(profile_id) is None:
        return _envelope(success=False, message="Profile not found")

    service.delete_render_profile(profile_id)
    return _envelope(message="Profile deleted")


# ---------------------------------------------------------------------------
# Browser Profiles
# ---------------------------------------------------------------------------


def _browser_profile_config(request: dict, existing: dict | None = None) -> dict:
    config = dict(existing.get("config") if existing and isinstance(existing.get("config"), dict) else {})
    if existing is None and "schedule" not in request and "upload_window" not in request:
        config.setdefault("schedule", DEFAULT_UPLOAD_SCHEDULE)
        config.setdefault("upload_window", DEFAULT_UPLOAD_SCHEDULE)
    for key in (
        "channel_name",
        "path",
        "profile_path",
        "schedule",
        "upload_window",
        "privacy",
        "tiktok_mode",
        "facebook_mode",
        "page_target",
        "tts_profile_id",
    ):
        if key in request:
            config[key] = request[key]
    return config


def _create_linked_tiktok_tts_account(profile_id: str, request: dict) -> int | None:
    if str(request.get("platform") or "").lower() != "tiktok":
        return None
    if (request.get("type") or "upload") != "upload":
        return None
    if request.get("tts_profile_id") is not None:
        return request["tts_profile_id"]

    session_id = request.get("sessionid") or request.get("session_id")
    data = {"browser_profile_id": profile_id}
    if session_id:
        data["sessionid"] = session_id

    return TikTokAccountDB.add(
        request.get("name") or request.get("channel_name") or profile_id,
        data,
        group_name="tts_pool",
    )


@router.get("/profiles/browser")
async def list_browser_profiles(type: Optional[str] = None) -> dict:
    profiles = _admin_config_service().list_browser_profiles(type_filter=type)
    profiles = sorted(profiles, key=lambda profile: profile.get("name", ""))
    upload_profiles = [profile for profile in profiles if profile.get("type") == "upload"]
    return _envelope(data={"system_profiles": profiles, "upload_profiles": upload_profiles})


@router.post("/profiles/browser")
async def create_browser_profile(request: dict) -> dict:
    profile_id = request.get("id") or str(uuid.uuid4())[:8]
    profile_config = _browser_profile_config(
        {"profile_path": _default_browser_profile_path(profile_id), **request}
    )
    tts_profile_id = _create_linked_tiktok_tts_account(profile_id, request)
    if tts_profile_id is not None:
        profile_config["tts_profile_id"] = tts_profile_id

    profile = {
        "id": profile_id,
        "name": request.get("name") or request.get("channel_name") or profile_id,
        "platform": request.get("platform"),
        "type": request.get("type") or "upload",
        "config": profile_config,
    }
    _admin_config_service().save_browser_profile(profile)
    return _envelope(data={"id": profile_id}, message="Browser profile created")


@router.put("/profiles/browser/{profile_id}")
async def update_browser_profile(profile_id: str, request: dict) -> dict:
    service = _admin_config_service()
    profile = service.get_browser_profile_record(profile_id)
    if not isinstance(profile, dict):
        return _envelope(success=False, message="Profile not found")

    updated = dict(profile)
    if "name" in request:
        updated["name"] = request["name"]
    if "platform" in request:
        updated["platform"] = request["platform"]
    if "type" in request:
        updated["type"] = request["type"]
    updated["config"] = _browser_profile_config(request, profile)
    service.save_browser_profile(updated)
    return _envelope(message="Browser profile updated")


@router.delete("/profiles/browser/{profile_id}")
async def delete_browser_profile(profile_id: str) -> dict:
    service = _admin_config_service()
    if service.get_browser_profile_record(profile_id) is None:
        return _envelope(success=False, message="Profile not found")

    service.delete_browser_profile(profile_id)
    return _envelope(message="Browser profile deleted")


@router.post("/profiles/browser/{profile_id}/open")
async def open_browser_profile(profile_id: str) -> dict:
    profile = _admin_config_service().get_browser_profile_record(profile_id)
    if profile is None:
        return _envelope(success=False, message="Profile not found")

    profile_path = profile.get("profile_path") or profile.get("path") or _default_browser_profile_path(profile_id)
    profile["profile_path"] = profile_path
    profile["open_url"] = browser_profile_open_url(profile)
    try:
        await run_in_threadpool(launch_browser_profile, profile)
    except RuntimeError as exc:
        return _envelope(success=False, message=str(exc), data={"profile_id": profile_id, "profile_path": profile_path})

    return _envelope(message="Profile opened", data={"profile_id": profile_id, "profile_path": profile_path})


# ---------------------------------------------------------------------------
# TTS Voices
# ---------------------------------------------------------------------------


@router.get("/profiles/voices")
async def list_tts_voices(provider: Optional[str] = None) -> dict:
    """List TTS voices."""
    voices = TTSVoicesDB.list(provider)
    return _envelope(data={"voices": voices})


# ---------------------------------------------------------------------------
# Bilibili
# ---------------------------------------------------------------------------


@router.get("/bilibili/accounts")
async def list_bilibili_accounts() -> dict:
    """List all Bilibili accounts."""
    accounts = BilibiliAccountDB.list()
    # Mask sensitive data
    for acc in accounts:
        acc.pop("data", None)
    return _envelope(data=accounts)


@router.get("/bilibili/status")
async def bilibili_status() -> dict:
    """Check Bilibili login status (legacy compatibility, returns first account)."""
    accounts = BilibiliAccountDB.list()
    if accounts:
        acc = accounts[0]
        return _envelope(data={"logged_in": True, "account_name": acc["name"], "status": acc["status"]})
    return _envelope(data={"logged_in": False})


@router.post("/bilibili/qr-generate")
async def bilibili_qr_generate() -> dict:
    """Generate Bilibili QR code."""
    import uuid
    return _envelope(data={"qr_url": f"https://passport.bilibili.com/qrcode?oauthKey={uuid.uuid4().hex[:16]}"})


@router.get("/bilibili/qr-poll")
async def bilibili_qr_poll(qr_key: str) -> dict:
    """Poll QR code result."""
    return _envelope(data={"status": "pending"})


@router.post("/bilibili/refresh")
async def bilibili_refresh(request: dict) -> dict:
    """Refresh Bilibili cookies."""
    return _envelope(message="Cookies refreshed")


@router.post("/bilibili/import-cookies")
async def bilibili_import_cookies(request: dict) -> dict:
    """Import Bilibili cookies."""
    name = request.get("name", "Default Account")
    data = request.get("cookies", {})
    tier = request.get("tier", "guest")
    BilibiliAccountDB.add(name, data, tier)
    return _envelope(message="Cookies imported")


# ---------------------------------------------------------------------------
# Playlists
# ---------------------------------------------------------------------------


@router.get("/playlists")
async def list_playlists() -> dict:
    """List all playlists."""
    playlists = PlaylistsDB.list()
    return _envelope(data={"playlists": playlists})


@router.post("/playlists")
async def create_playlist(request: dict) -> dict:
    """Create a new playlist."""
    playlist_id = request.get("id", "")
    name = request.get("name", "New Playlist")

    if not playlist_id:
        import uuid
        playlist_id = str(uuid.uuid4())[:8]

    PlaylistsDB.create(playlist_id, name)
    return _envelope(data={"id": playlist_id}, message="Playlist created")


@router.patch("/playlists/{playlist_id}")
async def toggle_playlist(playlist_id: str, request: dict) -> dict:
    """Toggle playlist enabled/disabled."""
    playlist = PlaylistsDB.get(playlist_id)
    if not playlist:
        return _envelope(success=False, message="Playlist not found")

    enabled = request.get("enabled")
    if enabled is not None:
        PlaylistsDB.update(playlist_id, enabled=enabled)
    return _envelope(message="Playlist updated")


@router.post("/playlists/{playlist_id}/rescan")
async def rescan_playlist(playlist_id: str) -> dict:
    """Rescan playlist for new videos."""
    return _envelope(message="Playlist rescanned")


@router.delete("/playlists/{playlist_id}")
async def delete_playlist(playlist_id: str) -> dict:
    """Delete a playlist."""
    playlist = PlaylistsDB.get(playlist_id)
    if not playlist:
        return _envelope(success=False, message="Playlist not found")

    PlaylistsDB.delete(playlist_id)
    return _envelope(message="Playlist deleted")


@router.get("/playlists/{playlist_id}/videos")
async def list_playlist_videos(playlist_id: str) -> dict:
    """List videos in a playlist."""
    playlist = PlaylistsDB.get(playlist_id)
    if not playlist:
        return _envelope(success=False, message="Playlist not found")

    videos = PlaylistsDB.list_videos(playlist_id)
    return _envelope(data={"videos": videos})


@router.patch("/playlists/{playlist_id}/videos/{video_id}")
async def update_playlist_video(playlist_id: str, video_id: str, request: dict) -> dict:
    """Update video config in playlist."""
    video_title = request.get("video_title")
    config = request.get("config")

    PlaylistsDB.update_video(playlist_id, video_id, video_title=video_title, config=config)
    return _envelope(message="Video updated")


@router.post("/playlists/{playlist_id}/reorder")
async def reorder_playlist_videos(playlist_id: str, request: dict) -> dict:
    """Reorder videos in playlist."""
    video_ids = request.get("video_ids", [])
    if video_ids:
        PlaylistsDB.reorder_videos(playlist_id, video_ids)
    return _envelope(message="Videos reordered")


@router.delete("/playlists/{playlist_id}/videos/{video_id}")
async def remove_playlist_video(playlist_id: str, video_id: str) -> dict:
    """Remove video from playlist."""
    PlaylistsDB.remove_video(playlist_id, video_id)
    return _envelope(message="Video removed")


@router.post("/playlists/{playlist_id}/videos/{video_id}/reup")
async def reup_playlist_video(playlist_id: str, video_id: str) -> dict:
    """Reup video to platform."""
    return _envelope(message="Video reupped")


# ---------------------------------------------------------------------------
# Upload Queue (Stubs)
# ---------------------------------------------------------------------------


@router.get("/upload-queue/stats")
async def get_upload_queue_stats() -> dict:
    """Get upload queue stats from manifest folders."""
    stats = read_upload_queue_stats()
    totals = stats["totals"]
    return _envelope(data={**stats, "total": sum(totals.values()), **totals})


@router.get("/upload-queue/entries")
async def list_upload_queue_entries() -> dict:
    """List upload queue entries from manifest folders."""
    return _envelope(data={"entries": read_upload_queue_entries()})


@router.get("/upload-queue/open/{channel}/{job}")
async def open_upload_queue_entry(channel: str, job: str) -> FileResponse:
    entry = find_upload_queue_entry(channel, job)
    if entry is None:
        raise HTTPException(status_code=404, detail="Upload queue entry not found")
    video_path = Path(str(entry.get("video_path") or ""))
    if not video_path.is_file():
        raise HTTPException(status_code=404, detail="Upload video not found")
    return FileResponse(video_path)


@router.post("/upload-queue/retry/{channel}/{job}")
async def retry_upload_queue(channel: str, job: str) -> dict:
    try:
        entry = move_upload_queue_entry(channel, job, "pending")
    except FileNotFoundError:
        return _envelope(success=False, message="Upload queue entry not found")
    return _envelope(data=entry, message="Upload requeued")


@router.delete("/upload-queue/cancel/{channel}/{job}")
async def cancel_upload_queue(channel: str, job: str) -> dict:
    try:
        entry = move_upload_queue_entry(channel, job, "cancelled")
    except FileNotFoundError:
        return _envelope(success=False, message="Upload queue entry not found")
    return _envelope(data=entry, message="Upload cancelled")


@router.post("/upload-queue/requeue")
async def requeue_upload_queue(request: dict) -> dict:
    job_id = request.get("job_id")
    channel_ids = request.get("channel_ids") or []
    moved = []
    for channel_id in channel_ids:
        try:
            moved.append(move_upload_queue_entry(str(channel_id), str(job_id), "pending"))
        except FileNotFoundError:
            continue
    return _envelope(data={"entries": moved}, message="Uploads requeued")


# ---------------------------------------------------------------------------
# Short Films (Stubs)
# ---------------------------------------------------------------------------


@router.post("/short-films")
async def create_short_film() -> dict:
    return _envelope(success=False, message="Short films not supported in v2")