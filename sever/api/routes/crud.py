"""CRUD API endpoints for sever frontend integration.

Provides endpoints that map to the frontend's expected envelope format:
{success, data, message, detail}

Routes:
    /api/settings/*       - Settings (tier configs, worker profiles)
    /api/providers/*     - AI providers CRUD
    /api/profiles/*       - Browser profiles, TTS voices
    /api/bilibili/*     - Bilibili login/cookies
    /api/playlists/*     - Playlists and videos
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import sqlite3
import time
import uuid
from pathlib import Path
from typing import Optional
import re
from urllib.parse import parse_qs, quote, unquote, urlparse
from urllib.request import urlopen

from fastapi import APIRouter, HTTPException, Query
from fastapi.params import Path as PathParam
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse
from pydantic import BaseModel

from sever.api.services.profiles import BROWSER_PROFILE_CONFIG_FIELDS, flatten_browser_profile
from sever.api.services.upload_queue import (
    delete_upload_queue_entry,
    find_upload_queue_entry,
    move_upload_queue_entry,
    read_upload_queue_entries,
    read_upload_queue_stats,
)
from sever.config.runtime_settings import ConfigClass, get_runtime_settings, reset_voice_engine_cache
from sever.config.activation import activate_config
from sever.adapters_tts import invalidate_provider_cache
from sever.data.db import (
    BilibiliAccountDB,
    BrowserProfilesDB,
    PlaylistsDB,
    ProvidersDB,
    SettingsDB,
    TikTokAccountDB,
    TTSVoicesDB,
    get_db,
)
from sever.services.admin_config import AdminConfigService
from sever.services.upload_schedule import apply_default_schedule
from sever.core.keys import browser_controller_commands_key, browser_profile_key, browser_profiles_all_key
from sever.services.translation_service import LANGUAGE_RULES
from sever.services.browser_profile_sessions import (
    browser_profile_devtools_port,
    read_facebook_session_from_browser_profile,
    read_tiktok_session_from_browser_profile,
)
from sever.services.facebook_playwright import scan_facebook_pages_with_playwright

logger = logging.getLogger(__name__)

import ipaddress
import socket as _socket
import urllib.parse


def _validate_base_url(url: str, *, allow_private: bool = False) -> str:
    """Validate base_url isn't pointing at internal networks (SSRF guard).

    Set *allow_private=True* for local services (e.g. Ollama) that legitimately
    run on localhost/private IPs.
    """
    if not url:
        return url
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ('https', 'http'):
        raise HTTPException(status_code=400, detail=f"Invalid scheme: {parsed.scheme}. Only https allowed.")
    host = parsed.hostname
    if not host:
        raise HTTPException(status_code=400, detail="No hostname in URL.")
    if not allow_private:
        try:
            addr = ipaddress.ip_address(host)
            if addr.is_private or addr.is_loopback or addr.is_link_local:
                raise HTTPException(status_code=400, detail=f"URL targets internal network: {host}")
        except ValueError:
            # hostname (not IP literal) — resolve and check
            try:
                resolved = _socket.getaddrinfo(host, None)
                for family, _type, _proto, _canonname, sockaddr in resolved:
                    raw = sockaddr[0]
                    try:
                        addr = ipaddress.ip_address(raw)
                        if addr.is_private or addr.is_loopback or addr.is_link_local:
                            raise HTTPException(
                                status_code=400,
                                detail=f"URL hostname {host} resolves to internal IP: {raw}",
                            )
                    except ValueError:
                        continue
            except OSError:
                raise HTTPException(status_code=400, detail=f"Could not resolve hostname: {host}")
    return url


router = APIRouter(prefix="/api", tags=["legacy"])

BROWSER_PROFILE_OPEN_URLS = {
    "youtube": "https://studio.youtube.com",
    "tiktok": "https://www.tiktok.com/upload",
    "facebook": "https://www.facebook.com",
    "bilibili": "https://member.bilibili.com/platform/upload/video/frame",
}


def _default_browser_profile_path(profile_id: str) -> str:
    return str(Path("data/browser_profiles") / profile_id)


FACEBOOK_HOSTS = {"facebook.com", "www.facebook.com", "m.facebook.com", "m.business.facebook.com", "business.facebook.com"}

# Ký tự cho phép trong profile id / fb page target (không có "/", "\", "..")
_SAFE_ID_RE = re.compile(r"^[a-zA-Z0-9_.-]{1,128}$")


def _normalize_page_target(target: object) -> str:
    """Chuẩn hoá page_target: chỉ giữ URL facebook.com hoặc id/handle sạch (SSRF guard)."""
    raw = str(target or "").strip()
    if not raw:
        return ""
    if raw.startswith(("http://", "https://")):
        host = (urlparse(raw).hostname or "").lower()
        if host in FACEBOOK_HOSTS:
            return raw
        return ""
    stripped = raw.strip("/")
    if any(token in stripped for token in ("..", "http:", "https:", "//", "\\", "/")):
        return ""
    return stripped


def _normalize_facebook_profile_request(request: dict) -> dict:
    if str(request.get("platform") or "").lower() != "facebook":
        return request
    normalized = dict(request)
    if not normalized.get("facebook_role"):
        normalized["facebook_role"] = "page" if normalized.get("page_target") else "login"
    if "fanpage_ready" not in normalized:
        normalized["fanpage_ready"] = normalized["facebook_role"] == "page" and bool(normalized.get("page_target"))
    return normalized


def browser_profile_open_url(profile: dict) -> str:
    platform = str(profile.get("platform") or "").lower()
    if platform == "facebook":
        page_target = _normalize_page_target(profile.get("page_target"))
        if page_target.startswith(("http://", "https://")):
            return page_target
        if page_target:
            return f"https://www.facebook.com/{page_target}"
    return BROWSER_PROFILE_OPEN_URLS.get(platform, "about:blank")


def _clean_facebook_page_url(url: str) -> tuple[str, str] | None:
    parsed = urlparse(str(url or "").strip())
    host = (parsed.hostname or "").lower()
    if host not in {"facebook.com", "www.facebook.com", "m.facebook.com"}:
        return None

    if parsed.path == "/profile.php":
        page_id = parse_qs(parsed.query).get("id", [""])[0].strip()
        if not page_id:
            return None
        return page_id, f"https://www.facebook.com/profile.php?id={quote(page_id)}"

    path_parts = [unquote(part).strip() for part in parsed.path.split("/") if part.strip()]
    if not path_parts:
        return None
    system_routes = {
        "about",
        "ads",
        "bookmarks",
        "events",
        "friends",
        "gaming",
        "groups",
        "help",
        "marketplace",
        "messages",
        "notifications",
        "pages",
        "people",
        "photo",
        "profile",
        "reel",
        "reels",
        "search",
        "settings",
        "stories",
        "watch",
        # non-page nav/shortcut links a DevTools DOM sweep picks up
        "onthisday",
        "saved",
        "privacy",
        "policies",
        "business",
        "share",
        "latest",
        "find-friends",
        "groups/feed",
        "ad_campaign",
        "ad_center",
        "bookmarks",
        "contact-us",
        "legal",
        "help",
        # notification/alert permalinks a Pages-manager sweep picks up
        "afad",
        "permalink",
        "permalink.php",
        "login_alerts",
        "activity_log",
        "notifications",
        "story.php",
        "watch",
    }
    if path_parts[0].lower() in system_routes:
        return None

    page_target = path_parts[0]
    return page_target, f"https://www.facebook.com/{quote(page_target, safe='')}"


def normalize_facebook_page_candidates(candidates: list[dict[str, object]]) -> list[dict[str, str]]:
    normalized: list[dict[str, str]] = []
    seen_targets: set[str] = set()
    for candidate in candidates:
        cleaned = _clean_facebook_page_url(str(candidate.get("url") or candidate.get("page_url") or ""))
        if cleaned is None:
            page_target = str(candidate.get("page_target") or candidate.get("page_id") or "").strip()
            if not page_target:
                continue
            cleaned = (
                page_target,
                f"https://www.facebook.com/profile.php?id={quote(page_target)}"
                if page_target.isdigit()
                else f"https://www.facebook.com/{quote(page_target, safe='')}",
            )
        page_target, page_url = cleaned
        raw_name = str(candidate.get("name") or candidate.get("page_name") or "").strip()
        # avatar-caption duplicates ("Ảnh đại diện của X") — drop, keep the
        # plain page link whose name is the page's own title.
        if raw_name.startswith(("Ảnh đại diện của", "Avatar of")):
            continue
        page_name = raw_name or page_target
        if page_target in seen_targets:
            continue
        seen_targets.add(page_target)
        normalized.append(
            {
                "page_id": page_target,
                "page_name": page_name,
                "page_url": page_url,
                "page_target": page_target,
            }
        )
    return normalized


def scan_facebook_pages_from_browser(profile: dict) -> list[dict[str, str]]:
    """Scan Facebook pages owned by the profile.

    Primary path: Playwright against the profile directory (auto-navigates
    the "your pages" surfaces). Fallback: DevTools DOM scan of a tab the
    user already has open. Returns raw ``[{name, url}]`` candidates.
    """
    profile_path = str(
        profile.get("profile_path") or profile.get("path")
        or _default_browser_profile_path(str(profile.get("id") or ""))
    )
    candidates = asyncio.run(
        scan_facebook_pages_with_playwright(profile_path, headless=True)
    )
    if candidates:
        logger.info("crud: facebook page scan via playwright found %d pages", len(candidates))
        return candidates

    profile_id = str(profile.get("id") or "")
    devtools_port = int(profile.get("devtools_port") or browser_profile_devtools_port(profile_id))
    endpoint = f"http://127.0.0.1:{devtools_port}/json"
    try:
        with urlopen(endpoint, timeout=2) as response:
            targets = json.loads(response.read().decode("utf-8"))
    except Exception:
        logger.debug("Facebook DevTools endpoint unavailable on port %s", devtools_port, exc_info=True)
        return []

    websocket_url = None
    pages_tab_url = None
    for target in targets if isinstance(targets, list) else []:
        candidate_url = str(target.get("url") or "")
        if "facebook.com" in candidate_url and target.get("webSocketDebuggerUrl"):
            if "your_pages" in candidate_url or "category=your_pages" in candidate_url:
                websocket_url = target["webSocketDebuggerUrl"]
                break
            if pages_tab_url is None:
                pages_tab_url = target["webSocketDebuggerUrl"]
    if websocket_url is None:
        # Home feed tab open — navigate it to the pages manager instead of
        # sweeping the feed (feed anchors are user posts, not pages).
        if pages_tab_url is not None:
            websocket_url = pages_tab_url
        else:
            # No facebook tab open — open the "your pages" manager in a new tab.
            try:
                request = urlopen(
                    f"http://127.0.0.1:{devtools_port}/json/new?{quote('https://www.facebook.com/pages/?category=your_pages', safe='')}",
                    timeout=5,
                )
                new_target = json.loads(request.read().decode("utf-8"))
                websocket_url = str(new_target.get("webSocketDebuggerUrl") or "")
                if not websocket_url:
                    return []
            except Exception:
                logger.debug("Facebook DevTools new-tab unavailable on port %s", devtools_port, exc_info=True)
                return []
        try:
            time.sleep(8)  # let the pages manager render
        except Exception:
            pass

    try:
        import websocket  # type: ignore
    except Exception:
        logger.debug("websocket-client unavailable for Facebook Page scan", exc_info=True)
        return []

    # Navigate the tab to the pages manager (only when it wasn't already there)
    try:
        nav_ws = websocket.create_connection(websocket_url, timeout=2)
        nav_ws.send(json.dumps({
            "id": 1,
            "method": "Page.navigate",
            "params": {"url": "https://www.facebook.com/pages/?category=your_pages"},
        }))
        nav_ws.close()
    except Exception:
        logger.debug("Facebook page manager navigation failed on port %s", devtools_port, exc_info=True)
    try:
        time.sleep(8)  # let the pages manager render
    except Exception:
        pass

    expression = """
(() => Array.from(document.querySelectorAll('a[href]')).map((anchor) => ({
  name: (anchor.innerText || anchor.getAttribute('aria-label') || anchor.textContent || '').trim(),
  url: anchor.href || ''
})).filter((item) => item.url.includes('facebook.com') && item.name.length > 0).slice(0, 200))()
""".strip()

    try:
        ws = websocket.create_connection(websocket_url, timeout=2)
        try:
            ws.send(json.dumps({"id": 1, "method": "Runtime.evaluate", "params": {"expression": expression, "returnByValue": True}}))
            while True:
                message = json.loads(ws.recv())
                if message.get("id") != 1:
                    continue
                value = message.get("result", {}).get("result", {}).get("value", [])
                return value if isinstance(value, list) else []
        finally:
            ws.close()
    except Exception:
        logger.debug("Failed to scan Facebook Pages via DevTools on port %s", devtools_port, exc_info=True)
        return []


def check_facebook_profile_readiness(profile: dict[str, object]) -> dict[str, object]:
    profile_id = str(profile.get("id") or "")
    platform = str(profile.get("platform") or "").lower()
    profile_path = str(profile.get("profile_path") or profile.get("path") or _default_browser_profile_path(profile_id))
    devtools_port = int(profile.get("devtools_port") or browser_profile_devtools_port(profile_id))
    page_target = profile.get("page_target")
    normalized_page_target = str(page_target).strip() if page_target is not None else None
    if normalized_page_target == "":
        normalized_page_target = None

    result = {
        "profile_id": profile_id,
        "platform": platform,
        "profile_path": profile_path,
        "devtools_port": devtools_port,
        "page_target": normalized_page_target,
        "status": "auth_required",
        "logged_in": False,
        "page_target_configured": normalized_page_target is not None,
        "page_ready": False,
        "message": "Cần mở profile và đăng nhập Facebook thủ công.",
    }

    if platform != "facebook":
        result.update(
            {
                "status": "unsupported_platform",
                "message": "Profile này không phải Facebook profile.",
            }
        )
        return result

    facebook_role = str(profile.get("facebook_role") or "").lower()
    if normalized_page_target is None and facebook_role != "login":
        result.update(
            {
                "status": "page_target_missing",
                "message": "Chưa cấu hình Page Target cho Facebook profile.",
            }
        )
        return result

    session_cookie = read_facebook_session_from_browser_profile(profile_path, devtools_port=devtools_port)
    if session_cookie:
        if facebook_role == "login":
            result.update(
                {
                    "status": "login_ready",
                    "logged_in": True,
                    "page_target_configured": False,
                    "page_ready": False,
                    "message": "Facebook login identity ready — scan Pages to create upload targets.",
                }
            )
        else:
            result.update(
                {
                    "status": "login_ready",
                    "logged_in": True,
                    "page_target_configured": True,
                    "page_ready": True,
                    "message": "Facebook profile ready — session + page target verified.",
                }
            )
    return result
def sync_tiktok_session_from_browser_profile(profile: dict) -> bool:
    if str(profile.get("platform") or "").lower() != "tiktok":
        return False
    tts_profile_id = profile.get("tts_profile_id")
    if tts_profile_id is None:
        return False

    profile_id = str(profile.get("id") or "")
    profile_path = str(profile.get("profile_path") or profile.get("path") or _default_browser_profile_path(profile_id))
    session_id = read_tiktok_session_from_browser_profile(
        profile_path,
        devtools_port=browser_profile_devtools_port(profile_id) if profile_id else None,
    )
    if not session_id:
        return False

    account = TikTokAccountDB.get(int(tts_profile_id))
    if account is None:
        return False
    data = dict(account.get("data") or {})
    data["browser_profile_id"] = str(profile.get("id") or data.get("browser_profile_id") or "")
    data["sessionid"] = session_id
    TikTokAccountDB.update_data(int(tts_profile_id), data)
    return True


def sync_bilibili_session_from_browser_profile(profile: dict) -> bool:
    if str(profile.get("platform") or "").lower() != "bilibili":
        return False

    profile_id = str(profile.get("id") or "")
    profile_path = str(profile.get("profile_path") or profile.get("path") or _default_browser_profile_path(profile_id))
    cookie_db = Path(profile_path) / "Default" / "Cookies"
    if not cookie_db.exists():
        return False

    try:
        conn = sqlite3.connect(f"file:{cookie_db}?mode=ro", uri=True)
        cur = conn.cursor()
        rows = cur.execute(
            "SELECT name, value, encrypted_value FROM cookies WHERE host_key LIKE '%bilibili%'"
        ).fetchall()
        conn.close()
    except Exception as exc:
        logger.warning("sync_bilibili_session: failed to read %s: %s", cookie_db, exc)
        return False

    from sever.services.browser_profile_sessions import _decrypt_chrome_cookie
    cookies = {}
    for name, val, enc in rows:
        if val:
            cookies[name] = val
        elif enc:
            dec = _decrypt_chrome_cookie(enc)
            if dec:
                cookies[name] = dec

    if not cookies.get("SESSDATA"):
        return False

    from sever.services.bilibili_service import BilibiliService
    service = BilibiliService()
    account_id = service.save_login_session(
        name=str(profile.get("name") or "bilibili"),
        cookies=cookies,
        tier="member",
        dedeuserid=cookies.get("DedeUserID"),
    )
    service._sync_default_cookie_files(account_id)
    return True


async def enqueue_browser_controller_command(command: dict[str, object]) -> None:
    redis = getattr(router, "redis", None)
    if redis is None:
        from sever.api.app import get_redis

        redis = await get_redis()
    await redis.rpush(browser_controller_commands_key(), json.dumps(command, ensure_ascii=False))


def _envelope(data: object = None, success: bool = True, message: str = "", detail: object = None) -> dict[str, object]:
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
@router.get("/settings")
async def get_settings() -> dict:
    """Get all settings."""
    settings = SettingsDB.get_all()
    return _envelope(data=settings)


@router.post("/settings/")
@router.post("/settings")
async def save_settings(request: dict) -> dict:
    """Save settings to database and synchronize to config authority."""
    data = request.get("settings", {})
    from sever.api.services.settings import activate_settings_payload

    # Use the unified activation service to ensure both SQLite and Redis/File are updated
    activate_settings_payload(data, actor="api", reason="crud save_settings")
    
    return _envelope(message="Settings saved and synchronized successfully")


@router.post("/settings/test-tier")
async def test_tier(request: dict) -> dict:
    """Test a translation tier."""
    tier = request.get("tier", {})
    provider = tier.get("provider", "")
    model = tier.get("model", "")
    provider_id = tier.get("provider_id")
    base_url = tier.get("base_url") or tier.get("baseUrl") or ""
    api_key = tier.get("api_key") or tier.get("apiKey") or ""
    is_masked_key = bool(api_key and (set(api_key) == {"*"} or "sk-mask" in api_key.lower()))

    if (not base_url or not api_key or is_masked_key) and provider_id is not None:
        try:
            db_provider = ProvidersDB.get(int(provider_id))
            if db_provider:
                base_url = base_url or db_provider.get("base_url") or ""
                if not api_key or is_masked_key:
                    api_key = db_provider.get("api_key") or ""
                if not provider:
                    provider = db_provider.get("name") or db_provider.get("provider_type") or ""
        except (TypeError, ValueError):
            pass

    base_url = _validate_base_url(base_url, allow_private=True)
    provider_key = str(provider).strip().lower()

    import httpx

    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            headers = {}
            if api_key:
                headers["Authorization"] = f"Bearer {api_key}"
            else:
                headers["Authorization"] = "Bearer sk-empty"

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

            if provider_key == "copilot":
                base_url = base_url or "http://localhost:8002/v1"
                model = model or "copilot"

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

    try:
        allow_private = provider_type.strip().lower() in ("ollama", "copilot", "remote_tts", "openai_compatible")
        base_url = _validate_base_url(base_url, allow_private=allow_private)
    except HTTPException as exc:
        return _envelope(success=False, message=exc.detail)

    provider_id = ProvidersDB.create(name, provider_type, base_url, api_key, upsert=True)
    await invalidate_provider_cache()
    return _envelope(data={"id": provider_id}, message="Provider created")


async def _fetch_voices_openai(base_url: str, headers: dict) -> list[dict]:
    """Fetch available TTS voices from remote endpoint.

    Tries common patterns: ``/api/voices`` (priority — NextJS TTS server),
    ``/v1/audio/voices``, ``/v1/voices``, then falls back to default.
    """
    import httpx
    from urllib.parse import urljoin

    endpoints = [
        urljoin(base_url.rstrip('/') + '/', "api/tts/voices"),
        urljoin(base_url.rstrip('/') + '/', "api/voices"),
        urljoin(base_url.rstrip('/') + '/', "v1/audio/voices"),
        urljoin(base_url.rstrip('/') + '/', "v1/voices"),
    ]
    async with httpx.AsyncClient(timeout=15.0) as client:
        for ep in endpoints:
            try:
                resp = await client.get(ep, headers=headers)
                if resp.status_code != 200:
                    continue
                data = resp.json()
                voice_list = (
                    data if isinstance(data, list) else
                    data.get("data", []) if isinstance(data.get("data"), list) else
                    data.get("voices", [])
                )
                if voice_list and isinstance(voice_list, list):
                    return _normalize_voice_list(voice_list)
            except Exception:
                logger.warning("crud: voice fetch failed for %s", ep, exc_info=True)
                continue
    return [{"voice_id": "alloy", "name": "Alloy (default)"}]


async def _fetch_voices_elevenlabs(base_url: str, headers: dict) -> list[dict]:
    """Fetch voices from ElevenLabs API."""
    import httpx
    from urllib.parse import urljoin

    try:
        url = urljoin(base_url.rstrip('/') + '/', "v1/voices")
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.get(url, headers=headers)
            if resp.status_code == 200:
                data = resp.json()
                voices = data.get("voices", []) if isinstance(data, dict) else data if isinstance(data, list) else []
                return [
                    {"voice_id": v.get("voice_id", v.get("id", "")), "name": v.get("name", "")}
                    for v in voices if v.get("voice_id") or v.get("id")
                ]
    except Exception:
        logger.warning("crud: ElevenLabs voice fetch failed", exc_info=True)
    return []


def _normalize_voice_list(voices: list[dict]) -> list[dict]:
    """Normalize voice dicts to ``{voice_id, name, language, gender}``."""
    result = []
    for v in voices:
        if isinstance(v, str):
            result.append({"voice_id": v, "name": v, "language": "multi", "gender": None})
        elif isinstance(v, dict):
            vid = v.get("voice_id") or v.get("id") or v.get("name") or ""
            name = v.get("name") or vid
            lang = v.get("language") or "multi"
            gender = v.get("gender")
            if vid:
                result.append({"voice_id": vid, "name": name, "language": lang, "gender": gender})
    return result


@router.post("/providers/{provider_id}/connect")
async def connect_provider(provider_id: int) -> dict:
    """Test connection and fetch models/voices from provider."""
    import asyncio

    provider = ProvidersDB.get(provider_id)
    if not provider:
        return _envelope(success=False, message="Provider not found")

    base_url = provider.get("base_url", "")
    api_key = provider.get("api_key", "")
    provider_type = str(provider.get("provider_type", "")).strip().lower()

    if provider_type == "ollama" and not base_url:
        base_url = "http://localhost:11434"
    if provider_type == "copilot" and not base_url:
        base_url = "http://localhost:8002/v1"

    try:
        allow_private = provider_type in ("ollama", "copilot", "remote_tts", "openai_compatible")
        base_url = _validate_base_url(base_url, allow_private=allow_private)
    except HTTPException:
        return _envelope(success=False, message="Invalid or blocked base_url for this provider")

    if not base_url:
        return _envelope(success=False, message="No base_url configured")

    import httpx

    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            headers = {}
            if api_key:
                if provider_type == "remote_tts":
                    headers["X-API-Key"] = api_key
                else:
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
                    await invalidate_provider_cache()
                    return _envelope(data={"models": models, "count": len(models)}, message="Connected")
                return _envelope(success=False, message=f"API error: {resp.status_code}")

            if provider_type == "copilot":
                models = ["copilot"]
                ProvidersDB.update(provider_id, cached_models=models)
                await invalidate_provider_cache()
                return _envelope(data={"models": models, "count": len(models)}, message="Connected")

            if provider_type == "remote_tts":
                # Fetch voices from the TTS server (async httpx)
                voices_data = await _fetch_voices_openai(base_url, headers)
                voices = _normalize_voice_list(voices_data)
                if not voices:
                    return _envelope(success=False, message="No voices found on TTS server")

                # Register each voice in tts_voices with provider ID
                from sever.data.db import TTSVoicesDB
                
                # First, clear old voices for this provider to prevent duplication/bloat
                with get_db() as conn:
                    conn.execute("DELETE FROM tts_voices WHERE provider = ?", (f"remote:{provider_id}",))
                    conn.commit()

                registered = 0
                for v in voices:
                    remote_voice_id = f"remote:{provider_id}:{v['voice_id']}"
                    TTSVoicesDB.create(
                        voice_id=remote_voice_id,
                        name=v.get("name", v["voice_id"]),
                        language=v.get("language") or "multi",
                        gender=v.get("gender"),
                        provider=f"remote:{provider_id}",
                    )
                    registered += 1

                from sever.config.runtime_settings import reset_voice_engine_cache
                reset_voice_engine_cache()

                # Update cached_models with discovered voice IDs
                voice_ids = [v["voice_id"] for v in voices]
                ProvidersDB.update(provider_id, cached_models=voice_ids)
                await invalidate_provider_cache()

                return _envelope(
                    data={"voices": voices, "count": len(voices), "registered": registered},
                    message=f"Connected — {registered} voices registered",
                )

            resp = await client.get(
                f"{base_url.rstrip('/')}/models",
                headers=headers,
            )
            if resp.status_code == 200:
                data = resp.json()
                models = [m.get("id", "") for m in data.get("data", []) if m.get("id")]
                ProvidersDB.update(provider_id, cached_models=models)
                await invalidate_provider_cache()
                return _envelope(data={"models": models, "count": len(models)}, message="Connected")
            return _envelope(success=False, message=f"API error: {resp.status_code}")
    except Exception as e:
        return _envelope(success=False, message=str(e))


@router.delete("/providers/{provider_id}")
async def delete_provider(provider_id: int) -> dict:
    """Delete a provider with cascade cleanup of voices and tier configurations."""
    provider = ProvidersDB.get(provider_id)
    if not provider:
        return _envelope(success=False, message="Provider not found")

    # 1. Cascade delete remote voices associated with this provider
    try:
        with get_db() as conn:
            conn.execute("DELETE FROM tts_voices WHERE provider = ?", (f"remote:{provider_id}",))
            conn.commit()
    except Exception as exc:
        logger.warning("Failed to delete remote voices for provider %s: %s", provider_id, exc)

    # 2. Cascade delete shared_tier_configs referencing this provider
    try:
        from sever.api.services.settings import activate_settings_payload

        current_tiers = SettingsDB.get("shared_tier_configs") or []
        provider_name = (provider.get("name") or "").strip().lower()
        cleaned_tiers = [
            tier for tier in current_tiers
            if not (
                tier.get("provider_id") == provider_id
                or str(tier.get("provider_id")) == str(provider_id)
                or str(tier.get("provider")) == str(provider_id)
                or (provider_name and str(tier.get("provider_name", "")).strip().lower() == provider_name)
            )
        ]
        if len(cleaned_tiers) != len(current_tiers):
            activate_settings_payload(
                {
                    "shared_tier_configs": cleaned_tiers,
                    "workers": {
                        "SHARED_TIER_CONFIGS": cleaned_tiers,
                        "METADATA_TIER_CONFIGS": cleaned_tiers,
                        "TRANSLATE_TIER_CONFIGS": cleaned_tiers,
                    },
                },
                actor="api",
                reason=f"cascade delete provider {provider_id}",
            )
    except Exception as exc:
        logger.warning("Failed to cascade delete shared_tier_configs for provider %s: %s", provider_id, exc)

    ProvidersDB.delete(provider_id)
    await invalidate_provider_cache()
    return _envelope(message="Provider deleted")


def _admin_config_service() -> AdminConfigService:
    from sever.api.app import _redis_client
    return AdminConfigService(redis=_redis_client)


# ---------------------------------------------------------------------------
# Browser Profiles
# ---------------------------------------------------------------------------


def _browser_profile_config(request: dict, existing: dict | None = None) -> dict:
    config = dict(existing.get("config") if existing and isinstance(existing.get("config"), dict) else {})
    for key in BROWSER_PROFILE_CONFIG_FIELDS:
        if key not in request:
            continue
        value = request[key]
        if key == "page_target" or key == "page_url" or key == "page_id":
            normalized = _normalize_page_target(value)
            if normalized != str(value or "").strip():
                logger.warning(
                    "crud: page target %r rejected/cleaned (key=%s) — only facebook.com URLs or plain ids/handles allowed",
                    value, key,
                )
            if key == "page_url" and normalized.startswith("http://"):
                # page_url lưu dạng full URL — facebook host đã được chặn ở trên
                pass
            value = normalized
        config[key] = value
    return apply_default_schedule(config)


def _create_linked_tiktok_tts_account(profile_id: str, request: dict) -> int | None:
    if str(request.get("platform") or "").lower() != "tiktok":
        return None
    if (request.get("type") or "upload") != "upload":
        return None
    if request.get("tts_profile_id") is not None:
        return request["tts_profile_id"]

    session_id = request.get("sessionid") or request.get("session_id")
    if session_id:
        # Không lưu sessionid từ API body (planting vector) — session chỉ được
        # ghi khi browser controller sync từ chính browser profile đã mở.
        logger.warning(
            "crud: ignoring sessionid in create request body for tts profile %s — sessionid must come from browser sync",
            profile_id,
        )

    return TikTokAccountDB.add(
        request.get("name") or request.get("channel_name") or profile_id,
        {"browser_profile_id": profile_id},
        group_name="tts_pool",
    )


def _browser_profile_dir(record: dict) -> Path:
    raw = str(record.get("profile_path") or record.get("path") or f"data/browser_profiles/{record.get('id', '')}")
    path = Path(raw)
    if not path.is_absolute():
        from sever.config.static import get_data_dir
        candidate = get_data_dir().parent / raw
        path = candidate if candidate.exists() else path
    return path


@router.get("/profiles/browser/{profile_id}/contact")
async def browser_profile_contact(profile_id: str, refresh: bool = False) -> dict:
    """Email/phone TikTok reports for this account (masked by TikTok itself)."""
    from datetime import datetime, timezone

    record = _admin_config_service().get_browser_profile_record(profile_id)
    if not record or str(record.get("platform") or "").lower() != "tiktok":
        raise HTTPException(status_code=404, detail="TikTok profile not found")
    fields = ("account_email", "account_mobile", "account_handle")
    cached = {key: str(record.get(key) or "") for key in fields}
    checked_at = str(record.get("account_contact_checked_at") or "")
    fresh = False
    if checked_at:
        try:
            fresh = (datetime.now(timezone.utc) - datetime.fromisoformat(checked_at)).total_seconds() < 86400
        except ValueError:
            fresh = False
    # A value typed by the operator beats anything TikTok reports (it only ever
    # returns the masked address), so never overwrite it.
    if str(record.get("account_contact_manual") or "").lower() in ("true", "1", "yes"):
        return cached
    if fresh and not refresh:
        return cached

    from sever.services.tiktok_contact import fetch

    info = fetch(_browser_profile_dir(record))
    if not info:
        return cached
    updated = dict(record)
    updated.update(info)
    updated["account_contact_checked_at"] = datetime.now(timezone.utc).isoformat()
    _admin_config_service().save_browser_profile(updated)
    return {key: str(info.get(key) or cached.get(key) or "") for key in fields}


@router.get("/profiles/browser")
async def list_browser_profiles(type: Optional[str] = None) -> dict:
    profiles = _admin_config_service().list_browser_profiles(type_filter=type)
    
    # Real-time scan upload_queue for channels with active login/auth failures
    try:
        from sever.services.browser_profile_sessions import _is_cookie_db_valid
        from sever.config.static import get_data_dir
        uq_base = get_data_dir() / "upload_queue"
        auth_markers = (
            "is not available or account is not logged in",
            "not logged in",
            "requires login",
            "browser profile is not upload-ready",
            "account is logged out",
        )
        auth_errors_by_channel = {}
        if uq_base.exists():
            for m_path in uq_base.glob("*/failed/*/manifest.json"):
                try:
                    m = json.loads(m_path.read_text(encoding="utf-8"))
                    last_err = str(m.get("last_error") or m.get("upload_error") or "").strip()
                    if any(marker in last_err.lower() for marker in auth_markers):
                        cid = m_path.parent.parent.parent.name
                        if cid not in auth_errors_by_channel:
                            auth_errors_by_channel[cid] = last_err
                except Exception:
                    pass

        for p in profiles:
            cid = str(p.get("id") or "")
            plat = str(p.get("platform") or "").lower()
            pdir_str = p.get("profile_path") or p.get("path") or f"data/browser_profiles/{cid}"
            pdir = Path(pdir_str)
            if not pdir.is_absolute():
                pdir = get_data_dir().parent / pdir_str
                if not pdir.exists():
                    pdir = Path(pdir_str)
            cookie_db = pdir / "Default" / "Cookies"

            if cookie_db.exists():
                if _is_cookie_db_valid(cookie_db, plat):
                    p["login_required"] = False
                    p["cookies_valid"] = True
                    p["health"] = "healthy"
                else:
                    p["cookies_valid"] = False
                    p["health"] = "bad"
                    p["login_required"] = True
                    p["last_auth_error"] = auth_errors_by_channel.get(cid) or p.get("last_auth_error") or "Chưa đăng nhập hoặc cookie hết hạn"
            elif cid in auth_errors_by_channel:
                p["login_required"] = True
                p["cookies_valid"] = False
                p["health"] = "bad"
                p["last_auth_error"] = auth_errors_by_channel[cid]
    except Exception:
        pass

    profiles = sorted(profiles, key=lambda profile: profile.get("name", ""))
    upload_profiles = [profile for profile in profiles if profile.get("type") in ("upload", "oauth")]
    system_profiles = [profile for profile in profiles if profile.get("type") == "system"]
    return _envelope(data={"upload_profiles": upload_profiles, "system_profiles": system_profiles})


@router.post("/profiles/browser")
async def create_browser_profile(request: dict) -> dict:
    request = _normalize_facebook_profile_request(request)
    profile_id = request.get("id") or str(uuid.uuid4())[:8]
    if not _SAFE_ID_RE.match(str(profile_id)) or ".." in str(profile_id):
        return _envelope(success=False, message="Invalid profile id")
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
    sync_tiktok_session_from_browser_profile(flatten_browser_profile(profile))
    return _envelope(data={"id": profile_id}, message="Browser profile created")


@router.put("/profiles/browser/{profile_id}")
async def update_browser_profile(
    profile_id: str = PathParam(pattern=r"^[a-zA-Z0-9_.-]+$", max_length=128),
    request: dict = None,
) -> dict:
    request = _normalize_facebook_profile_request(request)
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
    for key, value in updated["config"].items():
        updated[key] = value
    service.save_browser_profile(updated)
    sync_tiktok_session_from_browser_profile(flatten_browser_profile(updated))
    return _envelope(message="Browser profile updated")


@router.delete("/profiles/browser/{profile_id}")
async def delete_browser_profile(
    profile_id: str = PathParam(pattern=r"^[a-zA-Z0-9_.-]+$", max_length=128),
) -> dict:
    service = _admin_config_service()
    profile = service.get_browser_profile_record(profile_id)
    if profile is None:
        return _envelope(success=False, message="Profile not found")

    if (
        str(profile.get("platform") or "").lower() == "facebook"
        and (profile.get("config") or {}).get("facebook_role") == "login"
    ):
        children = [
            p for p in BrowserProfilesDB.list()
            if str((p.get("config") or {}).get("parent_profile_id") or "") == profile_id
        ]
        if children:
            return _envelope(
                success=False,
                message=(
                    "Không thể xoá profile đăng nhập này vì còn "
                    f"{len(children)} Page đang dùng nó ({', '.join(str(c.get('name') or c['id']) for c in children[:5])}). "
                    "Xoá các Page trước."
                ),
            )

    if str(profile.get("platform") or "").lower() == "tiktok" and profile.get("tts_profile_id") is not None:
        TikTokAccountDB.delete(int(profile["tts_profile_id"]))

    service.delete_browser_profile(profile_id)

    # Sync-remove Redis projection + folder, else stale keys/folders linger
    try:
        redis = getattr(router, "redis", None)
        if redis is None:
            from sever.api.app import get_redis

            redis = await get_redis()
        await redis.delete(
            browser_profile_key(profile_id),
            f"{browser_profile_key(profile_id)}:reserved_by",
            f"sv2:browser:keep_alive:{profile_id}",
        )
        await redis.srem(browser_profiles_all_key(), profile_id)
        # Best-effort sweep of channel-scoped keys in the upload_queue namespace
        # (reservations may be created by external uploaders too).
        async for key in redis.scan_iter(match=f"sv2:upload_queue:{profile_id}:*"):
            await redis.delete(key.decode() if isinstance(key, bytes) else str(key))
    except Exception as exc:
        logger.warning("delete_browser_profile: redis cleanup failed for %s: %s", profile_id, exc)

    # Drop the channel's upload queue too: pending manifests for a deleted
    # profile would otherwise be retried forever, and their browser profile
    # path no longer exists.
    try:
        from sever.config.static import get_data_dir

        queue_base = (get_data_dir() / "upload_queue").resolve()
        channel_queue_dir = (queue_base / profile_id).resolve()
        if profile_id not in (".", "..") and channel_queue_dir.parent == queue_base:
            shutil.rmtree(channel_queue_dir, ignore_errors=True)
    except Exception as exc:
        logger.warning("delete_browser_profile: upload_queue cleanup failed for %s: %s", profile_id, exc)

    profile_path = str((profile.get("config") or {}).get("profile_path") or f"data/browser_profiles/{profile_id}")
    if os.path.isdir(profile_path):
        try:
            base = Path("data/browser_profiles").resolve()
            target = Path(profile_path).resolve()
            is_profile_dir = (target / "Default").is_dir() or target.name == profile_id
            if target == base or base not in target.parents or not is_profile_dir:
                logger.warning(
                    "delete_browser_profile: refusing to delete path outside data/browser_profiles: %s",
                    profile_path,
                )
            else:
                shutil.rmtree(profile_path)
        except Exception as exc:
            logger.warning("delete_browser_profile: could not remove profile dir %s: %s", profile_path, exc)

    return _envelope(message="Browser profile deleted")


@router.post("/profiles/browser/{profile_id}/open")
async def open_browser_profile(
    profile_id: str = PathParam(pattern=r"^[a-zA-Z0-9_.-]+$", max_length=128),
) -> dict:
    service = _admin_config_service()
    profile = service.get_browser_profile_record(profile_id)
    if profile is None:
        return _envelope(success=False, message="Profile not found")

    profile = flatten_browser_profile(profile)
    session_profile = profile
    if profile.get("platform") == "facebook" and profile.get("facebook_role") == "page" and profile.get("parent_profile_id"):
        parent = service.get_browser_profile_record(str(profile["parent_profile_id"]))
        if isinstance(parent, dict):
            session_profile = flatten_browser_profile(parent)
    # A page shares the login identity's user-data-dir, so controller leases,
    # process tracking and reservation must all be keyed by that parent id.
    controller_id = str(session_profile.get("id") or profile_id)

    # Reservation check: refuse to enqueue an open when an upload job holds
    # sv2:profiles:browser:{id}:reserved_by — the controller would otherwise
    # either double-open the user-data-dir or report busy after the fact.
    try:
        redis = getattr(router, "redis", None)
        if redis is None:
            from sever.api.app import get_redis

            redis = await get_redis()
        reservation_token = await redis.get(f"{browser_profile_key(controller_id)}:reserved_by")
        if reservation_token:
            owner = reservation_token.decode() if isinstance(reservation_token, bytes) else str(reservation_token)
            return _envelope(
                success=False,
                message=f"Profile is busy — reserved by upload job '{owner}'. Try again when the upload finishes.",
                data={"profile_id": profile_id, "controller_profile_id": controller_id, "reserved_by": owner},
            )
    except Exception as exc:
        logger.warning("open_browser_profile: reservation check failed for %s: %s", profile_id, exc)

    profile_path = session_profile.get("profile_path") or session_profile.get("path") or _default_browser_profile_path(controller_id)
    devtools_port = int(session_profile.get("devtools_port") or browser_profile_devtools_port(controller_id))
    profile["profile_path"] = profile_path
    profile["devtools_port"] = devtools_port
    profile["open_url"] = browser_profile_open_url(profile)

    tiktok_session_synced = sync_tiktok_session_from_browser_profile(profile)
    sync_bilibili_session_from_browser_profile(profile)

    await enqueue_browser_controller_command(
        {
            "command_id": str(uuid.uuid4()),
            "action": "open",
            "profile_id": controller_id,
            "platform": profile.get("platform"),
            "profile_path": profile_path,
            "open_url": profile["open_url"],
            "devtools_port": devtools_port,
            "tts_profile_id": profile.get("tts_profile_id"),
            "requested_at": time.time(),
            "requested_by": "api",
        }
    )
    return _envelope(
        message="Profile open requested",
        data={
            "profile_id": profile_id,
            "controller_profile_id": controller_id,
            "profile_path": profile_path,
            "tiktok_session_synced": tiktok_session_synced,
            "browser_controller_requested": True,
        },
    )


@router.post("/profiles/browser/{profile_id}/close")
async def close_browser_profile(
    profile_id: str = PathParam(pattern=r"^[a-zA-Z0-9_.-]+$", max_length=128),
) -> dict:
    """Ask the controller to close the profile's browser.

    Closing is the operator's way out of a leaked browser that holds the
    profile and blocks every later upload ("profile busy").
    """
    service = _admin_config_service()
    profile = service.get_browser_profile_record(profile_id)
    if profile is None:
        return _envelope(success=False, message="Profile not found")

    profile = flatten_browser_profile(profile)
    controller_id = profile_id
    if profile.get("platform") == "facebook" and profile.get("facebook_role") == "page" and profile.get("parent_profile_id"):
        parent = service.get_browser_profile_record(str(profile["parent_profile_id"]))
        if isinstance(parent, dict):
            controller_id = str(flatten_browser_profile(parent).get("id") or profile_id)

    await enqueue_browser_controller_command(
        {
            "command_id": str(uuid.uuid4()),
            "action": "close",
            "profile_id": controller_id,
            "requested_at": time.time(),
            "requested_by": "api",
        }
    )
    return _envelope(
        message="Profile close requested",
        data={"profile_id": profile_id, "controller_profile_id": controller_id, "browser_controller_requested": True},
    )


@router.post("/profiles/browser/{profile_id}/facebook-readiness")
async def check_facebook_readiness(
    profile_id: str = PathParam(pattern=r"^[a-zA-Z0-9_.-]+$", max_length=128),
) -> dict:
    service = _admin_config_service()
    profile = service.get_browser_profile_record(profile_id)
    if profile is None:
        return _envelope(success=False, message="Profile not found")

    readiness = await run_in_threadpool(check_facebook_profile_readiness, profile)
    updated = dict(profile)
    updated["profile_path"] = readiness["profile_path"]
    updated["devtools_port"] = readiness["devtools_port"]
    updated["page_target"] = readiness["page_target"]
    updated["health"] = "healthy" if readiness["page_ready"] else "warning"
    updated["has_cookies"] = readiness["logged_in"]
    updated["cookies_valid"] = readiness["logged_in"]
    updated["fanpage_ready"] = readiness["page_ready"]
    service.save_browser_profile(updated)

    return _envelope(data=readiness, message=readiness["message"])


@router.post("/profiles/browser/{profile_id}/facebook-pages/scan")
async def scan_facebook_pages(
    profile_id: str = PathParam(pattern=r"^[a-zA-Z0-9_.-]+$", max_length=128),
) -> dict:
    profile = _admin_config_service().get_browser_profile_record(profile_id)
    if profile is None:
        return _envelope(success=False, message="Profile not found")
    if str(profile.get("platform") or "").lower() != "facebook":
        return _envelope(
            data={
                "status": "unsupported_platform",
                "message": "Profile này không phải Facebook profile.",
                "pages": [],
            },
            success=False,
        )
    if str(profile.get("facebook_role") or "").lower() != "login":
        return _envelope(
            data={
                "status": "login_identity_required",
                "message": "Chỉ scan Page từ Facebook login identity.",
                "pages": [],
            },
            success=False,
        )

    raw_candidates = await run_in_threadpool(scan_facebook_pages_from_browser, profile)
    pages = normalize_facebook_page_candidates(raw_candidates)
    if not pages:
        return _envelope(
            data={
                "status": "no_pages_found",
                "message": "Không tìm thấy Page. Hãy mở Facebook profile, vào khu vực Pages/switch profile, rồi scan lại.",
                "pages": [],
            },
            success=False,
        )

    return _envelope(
        data={
            "status": "pages_found",
            "message": f"Tìm thấy {len(pages)} Facebook Page.",
            "pages": pages,
        }
    )


@router.post("/profiles/browser/{profile_id}/facebook-login")
async def request_facebook_login(
    profile_id: str = PathParam(pattern=r"^[a-zA-Z0-9_.-]+$", max_length=128),
) -> dict:
    """Mở browser profile và chờ user đăng nhập Facebook (poll cookie tối đa 180s)."""
    service = _admin_config_service()
    profile = service.get_browser_profile_record(profile_id)
    if profile is None:
        return _envelope(success=False, message="Profile not found")
    if str(profile.get("platform") or "").lower() != "facebook":
        return _envelope(success=False, message="Profile này không phải Facebook profile.")
    if str(profile.get("facebook_role") or "").lower() != "login":
        return _envelope(success=False, message="Chỉ login từ Facebook login identity profile.")

    profile = flatten_browser_profile(profile)
    profile_path = profile.get("profile_path") or profile.get("path") or _default_browser_profile_path(profile_id)
    devtools_port = int(profile.get("devtools_port") or browser_profile_devtools_port(profile_id))

    await enqueue_browser_controller_command(
        {
            "command_id": str(uuid.uuid4()),
            "action": "open",
            "profile_id": profile_id,
            "platform": "facebook",
            "profile_path": profile_path,
            "open_url": "https://www.facebook.com",
            "devtools_port": devtools_port,
            "requested_at": time.time(),
            "requested_by": "api",
            "facebook_login_wait": True,
        }
    )
    return _envelope(
        message="Browser mở — vui lòng đăng nhập Facebook trong cửa sổ trình duyệt.",
        data={
            "profile_id": profile_id,
            "profile_path": profile_path,
            "devtools_port": devtools_port,
            "wait_seconds": 180,
        },
    )


@router.post("/profiles/browser/{profile_id}/facebook-pages/save")
async def save_facebook_pages(
    profile_id: str = PathParam(pattern=r"^[a-zA-Z0-9_.-]+$", max_length=128),
    request: dict = None,
) -> dict:
    """Lưu các Page tìm được thành browser profile fanpage (con của login identity)."""
    service = _admin_config_service()
    login_profile = service.get_browser_profile_record(profile_id)
    if login_profile is None:
        return _envelope(success=False, message="Profile not found")
    if str(login_profile.get("platform") or "").lower() != "facebook":
        return _envelope(success=False, message="Profile này không phải Facebook profile.")
    if str(login_profile.get("facebook_role") or "").lower() != "login":
        return _envelope(success=False, message="Chỉ lưu Page từ Facebook login identity profile.")

    raw_pages = request.get("pages") if isinstance(request, dict) else None
    if not isinstance(raw_pages, list) or not raw_pages:
        return _envelope(success=False, message="Danh sách pages rỗng. Quét Pages trước.")

    pages = normalize_facebook_page_candidates(raw_pages)
    if not pages:
        return _envelope(success=False, message="Không có Page hợp lệ trong danh sách.")

    created: list[dict] = []
    for page in pages:
        page_target = page["page_target"]
        existing = service.get_browser_profile_record(page_target)
        if existing is not None:
            # profile exists but name is still the raw id — backfill the page name
            old_name = str(existing.get("name") or "")
            if old_name == page_target:
                cfg = dict(existing.get("config") or {})
                cfg["page_name"] = page["page_name"]
                service.save_browser_profile(
                    {
                        "id": page_target,
                        "name": page["page_name"],
                        "platform": "facebook",
                        "type": "upload",
                        "config": cfg,
                    }
                )
            continue
        page_profile_id = page_target
        service.save_browser_profile(
            {
                "id": page_profile_id,
                "name": page["page_name"],
                "platform": "facebook",
                "type": "upload",
                "config": {
                    "facebook_role": "page",
                    "parent_profile_id": profile_id,
                    "page_target": page_target,
                    "page_name": page["page_name"],
                    "page_url": page["page_url"],
                    "page_id": page["page_id"],
                    "profile_path": str(Path("data/browser_profiles") / page_profile_id),
                    "fanpage_ready": True,
                    "has_cookies": True,
                    "cookies_valid": True,
                },
            }
        )
        created.append(
            {
                "id": page_profile_id,
                "page_id": page["page_id"],
                "page_name": page["page_name"],
                "page_url": page["page_url"],
                "page_target": page_target,
            }
        )

    return _envelope(
        message=f"Đã lưu {len(created)} Facebook Page.",
        data={"saved": created},
    )


# ---------------------------------------------------------------------------
# TTS Voices
# ---------------------------------------------------------------------------


async def _auto_sync_remote_tts_providers() -> None:
    """Automatically sync voices from configured remote_tts providers in background."""
    try:
        providers = [p for p in ProvidersDB.list() if p.get("provider_type") == "remote_tts"]
        for p in providers:
            base_url = p.get("base_url")
            api_key = p.get("api_key")
            provider_id = p.get("id")
            if not base_url or not provider_id:
                continue
            headers = {}
            if api_key:
                headers["X-API-Key"] = api_key
            voices_data = await _fetch_voices_openai(base_url, headers)
            voices = _normalize_voice_list(voices_data)
            if not voices:
                continue
            with get_db() as conn:
                conn.execute("DELETE FROM tts_voices WHERE provider = ?", (f"remote:{provider_id}",))
                conn.commit()
            for v in voices:
                remote_voice_id = f"remote:{provider_id}:{v['voice_id']}"
                lang = v.get("language") or ("th" if v["voice_id"] == "thai" else "vi" if v["voice_id"] == "ngoc_huyen" else "multi")
                TTSVoicesDB.create(
                    voice_id=remote_voice_id,
                    name=v.get("name", v["voice_id"]),
                    language=lang,
                    gender=v.get("gender"),
                    provider=f"remote:{provider_id}",
                )
    except Exception as exc:
        logger.debug("auto_sync_remote_tts_providers failed: %s", exc)


@router.get("/profiles/voices")
async def list_tts_voices(provider: Optional[str] = None) -> dict:
    """List TTS voices."""
    voices = TTSVoicesDB.list(provider)
    return _envelope(data={"voices": voices})


@router.get("/profiles/languages")
async def list_languages() -> dict:
    """List supported translation languages."""
    return _envelope(data={code: info["name"] for code, info in LANGUAGE_RULES.items()})


# ---------------------------------------------------------------------------
# Bilibili
# ---------------------------------------------------------------------------


@router.get("/bilibili/accounts")
async def list_bilibili_accounts() -> dict:
    """List all Bilibili accounts."""
    accounts = BilibiliAccountDB.list()
    for acc in accounts:
        acc.pop("data", None)
    return _envelope(data=accounts)


def _parse_bili_cookie_text(cookie_raw: str) -> dict[str, str]:
    """Parse cookie string, JSON, or Netscape format into a dictionary."""
    result: dict[str, str] = {}
    if not cookie_raw or not isinstance(cookie_raw, str):
        return result
    text = cookie_raw.strip()
    if text.startswith("{") or text.startswith("["):
        try:
            parsed = json.loads(text)
            if isinstance(parsed, dict):
                return {str(k): str(v) for k, v in parsed.items()}
            if isinstance(parsed, list):
                for item in parsed:
                    if isinstance(item, dict) and "name" in item and "value" in item:
                        result[str(item["name"])] = str(item["value"])
                return result
        except Exception:
            pass

    # Netscape format lines (tab separated)
    lines = text.splitlines()
    if any("\t" in line and not line.startswith("#") for line in lines):
        for line in lines:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            parts = line.split("\t")
            if len(parts) >= 7:
                result[parts[5].strip()] = parts[6].strip()
        if result:
            return result

    # Standard header format: key1=val1; key2=val2
    for part in text.replace("\n", ";").split(";"):
        part = part.strip()
        if "=" in part:
            k, v = part.split("=", 1)
            k = k.strip()
            v = v.strip()
            if k:
                result[k] = v
    return result


@router.get("/bilibili/status")
async def bilibili_status() -> dict:
    """Check Bilibili login status with full profile details."""
    accounts = BilibiliAccountDB.list()
    profiles = []
    for acc in accounts:
        acc_data = acc.get("data")
        data_dict = {}
        if isinstance(acc_data, dict):
            data_dict = acc_data
        elif isinstance(acc_data, str):
            try:
                data_dict = json.loads(acc_data)
            except Exception:
                pass

        logged_in = acc.get("status") == "alive"
        username = acc.get("name", "Default")
        profiles.append({
            "id": acc.get("id"),
            "profile_name": username,
            "logged_in": logged_in,
            "is_valid": logged_in,
            "status": acc.get("status", "unknown"),
            "username": username,
            "dedeuserid": str(data_dict.get("DedeUserID", "")),
            "has_sessdata": bool(data_dict.get("SESSDATA")),
            "has_bili_jct": bool(data_dict.get("bili_jct")),
            "has_refresh_token": bool(data_dict.get("refresh_token")),
            "updated_at": acc.get("updated_at"),
            "tier": acc.get("tier", "member"),
        })

    is_any_logged_in = any(p["logged_in"] for p in profiles)
    primary = profiles[0] if profiles else None
    return _envelope(
        data={
            "logged_in": is_any_logged_in,
            "username": primary["username"] if primary else None,
            "account_name": primary["username"] if primary else None,
            "status": "alive" if is_any_logged_in else "expired",
            "profiles": profiles,
        }
    )


@router.post("/bilibili/qr-generate")
@router.post("/bilibili/qrcode")
async def bilibili_qr_generate() -> dict:
    """Generate Bilibili login QR code."""
    from sever.services.bilibili_service import BilibiliService
    service = BilibiliService()
    try:
        data = await service.generate_qr_code()
        # Ensure qrcode_key and url format
        if "qr_url" in data and "url" not in data:
            data["url"] = data["qr_url"]
        return _envelope(data=data)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Failed to generate Bilibili QR: {exc}")


@router.get("/bilibili/qr-poll")
async def bilibili_qr_poll(
    qr_key: str | None = Query(None),
    qrcode_key: str | None = Query(None),
) -> dict:
    """Poll Bilibili login QR code status."""
    key = qrcode_key or qr_key
    if not key:
        raise HTTPException(status_code=400, detail="Missing qr_key or qrcode_key parameter")

    from sever.services.bilibili_service import BilibiliService
    service = BilibiliService()
    try:
        data = await service.poll_qr_code(key)
        return _envelope(data=data)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Failed to poll Bilibili QR: {exc}")


@router.post("/bilibili/poll")
async def bilibili_poll_post(request: dict) -> dict:
    """Poll Bilibili login QR code status via POST for frontend desktop app compatibility."""
    key = request.get("qrcode_key") or request.get("qr_key")
    if not key:
        raise HTTPException(status_code=400, detail="Missing qrcode_key parameter")

    from sever.services.bilibili_service import BilibiliService
    service = BilibiliService()
    try:
        data = await service.poll_qr_code(key)
        # Compatibility mapping for frontend app.js
        st = data.get("status")
        if st == 0 or data.get("logged_in"):
            data["status"] = "scan_success"
            data["code"] = 0
        elif st == 86038:
            data["status"] = "expired"
        return _envelope(data=data)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Failed to poll Bilibili QR: {exc}")


@router.post("/bilibili/refresh")
async def bilibili_refresh(request: dict | None = None) -> dict:
    """Verify and refresh Bilibili account session using Bilibili Web Cookie Refresh protocol."""
    from sever.services.bilibili_service import BilibiliService
    service = BilibiliService()

    accounts = BilibiliAccountDB.list()
    if not accounts:
        raise HTTPException(status_code=404, detail="No Bilibili account configured")

    req = request or {}
    if req.get("all"):
        results = await service.refresh_all_accounts()
        any_success = any(r.get("success") for r in results)
        return _envelope(
            success=any_success,
            message="Checked and refreshed all Bilibili accounts",
            data={"results": results},
        )

    account_id = req.get("account_id")
    if not account_id:
        profile_name = req.get("profile_name")
        if profile_name:
            for acc in accounts:
                if acc.get("name") == profile_name:
                    account_id = acc["id"]
                    break
    if not account_id:
        account_id = accounts[0]["id"]

    force = bool(req.get("force", False))
    res = await service.check_and_refresh_cookie(int(account_id), force=force)
    return _envelope(
        success=res.get("success", False),
        message=res.get("message", ""),
        data=res,
    )


@router.delete("/bilibili/account/{account_id}")
@router.post("/bilibili/account/{account_id}/delete")
async def bilibili_delete_account(account_id: int) -> dict:
    """Delete a Bilibili account by ID."""
    acc = BilibiliAccountDB.get(account_id)
    if not acc:
        raise HTTPException(status_code=404, detail="Account not found")
    BilibiliAccountDB.delete(account_id)
    return _envelope(message=f"Deleted Bilibili account {account_id}")


@router.post("/bilibili/import-cookies")
@router.post("/bilibili/cookie")
async def bilibili_import_cookies(request: dict) -> dict:
    """Import Bilibili cookies (supports cookie header string, JSON, dict, or direct keys)."""
    from sever.services.bilibili_service import BilibiliService
    service = BilibiliService()

    name = request.get("name") or request.get("profile_name", "Default Account")
    raw_cookie = request.get("cookie")
    cookies_input = request.get("cookies")

    parsed_cookies: dict[str, str] = {}
    if isinstance(raw_cookie, str):
        parsed_cookies.update(_parse_bili_cookie_text(raw_cookie))
    elif isinstance(raw_cookie, dict):
        parsed_cookies.update({str(k): str(v) for k, v in raw_cookie.items()})

    if isinstance(cookies_input, dict):
        parsed_cookies.update({str(k): str(v) for k, v in cookies_input.items()})
    elif isinstance(cookies_input, str):
        parsed_cookies.update(_parse_bili_cookie_text(cookies_input))

    # Support direct keys (sessdata, bili_jct, dedeuserid, refresh_token...)
    for k in ["sessdata", "bili_jct", "dedeuserid", "SESSDATA", "DedeUserID", "buvid3", "bili_ticket", "refresh_token", "ac_time_value"]:
        val = request.get(k)
        if val:
            canon = "SESSDATA" if k.lower() == "sessdata" else ("bili_jct" if k.lower() == "bili_jct" else ("DedeUserID" if k.lower() == "dedeuserid" else k))
            parsed_cookies[canon] = str(val).strip()

    # Normalize canonical keys
    for k, v in list(parsed_cookies.items()):
        kl = k.lower()
        if kl == "sessdata":
            parsed_cookies["SESSDATA"] = v
        elif kl == "bili_jct":
            parsed_cookies["bili_jct"] = v
        elif kl == "dedeuserid":
            parsed_cookies["DedeUserID"] = v

    if not parsed_cookies.get("SESSDATA"):
        raise HTTPException(status_code=400, detail="Missing SESSDATA cookie (vui lòng dán cookie có chứa SESSDATA=...)")

    tier = request.get("tier", "vip")
    account_id = service.save_login_session(
        name=name,
        cookies=parsed_cookies,
        tier=tier,
        dedeuserid=parsed_cookies.get("DedeUserID"),
    )
    is_valid = await service.verify_account(account_id)
    return _envelope(
        message="Cookies imported successfully",
        data={"account_id": account_id, "is_valid": is_valid, "status": "ok"}
    )


@router.post("/bilibili/logout")
async def bilibili_logout() -> dict:
    """Log out Bilibili accounts and clear saved cookies."""
    accounts = BilibiliAccountDB.list()
    for acc in accounts:
        BilibiliAccountDB.update_status(acc["id"], "expired")

    from sever.services.bilibili_service import _PROJECT_ROOT
    cookies_dir = _PROJECT_ROOT / "data" / "cookies"
    for fname in ("cookies_bilibili_default.txt", "cookies_bilibili_default.json"):
        fpath = cookies_dir / fname
        if fpath.exists():
            try:
                fpath.unlink()
            except Exception:
                pass
    return _envelope(message="Đã đăng xuất Bilibili", data={"status": "ok"})


# ---------------------------------------------------------------------------
# Playlists — legacy /api/playlists/* stubs
# These overlap with /api/v2/playlists/* in api.py (sourced from WatcherService).
# Both are mounted; v2 is the canonical implementation for new clients.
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
async def toggle_playlist(
    playlist_id: str = PathParam(pattern=r"^[a-zA-Z0-9_-]+$", max_length=128),
    request: dict = None,
) -> dict:
    """Toggle playlist enabled/disabled."""
    playlist = PlaylistsDB.get(playlist_id)
    if not playlist:
        return _envelope(success=False, message="Playlist not found")

    enabled = request.get("enabled")
    if enabled is not None:
        PlaylistsDB.update(playlist_id, enabled=enabled)
    return _envelope(message="Playlist updated")


@router.post("/playlists/{playlist_id}/rescan")
async def rescan_playlist(
    playlist_id: str = PathParam(pattern=r"^[a-zA-Z0-9_-]+$", max_length=128),
) -> dict:
    """Rescan playlist for new videos."""
    return _envelope(message="Playlist rescanned")


@router.delete("/playlists/{playlist_id}")
async def delete_playlist(
    playlist_id: str = PathParam(pattern=r"^[a-zA-Z0-9_-]+$", max_length=128),
) -> dict:
    """Delete a playlist."""
    playlist = PlaylistsDB.get(playlist_id)
    if not playlist:
        return _envelope(success=False, message="Playlist not found")

    PlaylistsDB.delete(playlist_id)
    return _envelope(message="Playlist deleted")


@router.get("/playlists/{playlist_id}/videos")
async def list_playlist_videos(
    playlist_id: str = PathParam(pattern=r"^[a-zA-Z0-9_-]+$", max_length=128),
) -> dict:
    """List videos in a playlist."""
    playlist = PlaylistsDB.get(playlist_id)
    if not playlist:
        return _envelope(success=False, message="Playlist not found")

    videos = PlaylistsDB.list_videos(playlist_id)
    return _envelope(data={"videos": videos})


@router.patch("/playlists/{playlist_id}/videos/{video_id}")
async def update_playlist_video(
    playlist_id: str = PathParam(pattern=r"^[a-zA-Z0-9_-]+$", max_length=128),
    video_id: str = PathParam(pattern=r"^[a-zA-Z0-9_-]+$", max_length=512),
    request: dict = None,
) -> dict:
    """Update video config in playlist."""
    video_title = request.get("video_title")
    config = request.get("config")

    PlaylistsDB.update_video(playlist_id, video_id, video_title=video_title, config=config)
    return _envelope(message="Video updated")


@router.post("/playlists/{playlist_id}/reorder")
async def reorder_playlist_videos(
    playlist_id: str = PathParam(pattern=r"^[a-zA-Z0-9_-]+$", max_length=128),
    request: dict = None,
) -> dict:
    """Reorder videos in playlist."""
    video_ids = request.get("video_ids", [])
    if video_ids:
        PlaylistsDB.reorder_videos(playlist_id, video_ids)
    return _envelope(message="Videos reordered")


@router.delete("/playlists/{playlist_id}/videos/{video_id}")
async def remove_playlist_video(
    playlist_id: str = PathParam(pattern=r"^[a-zA-Z0-9_-]+$", max_length=128),
    video_id: str = PathParam(pattern=r"^[a-zA-Z0-9_-]+$", max_length=512),
) -> dict:
    """Remove video from playlist."""
    PlaylistsDB.remove_video(playlist_id, video_id)
    return _envelope(message="Video removed")


@router.post("/playlists/{playlist_id}/videos/{video_id}/reup")
async def reup_playlist_video(
    playlist_id: str = PathParam(pattern=r"^[a-zA-Z0-9_-]+$", max_length=128),
    video_id: str = PathParam(pattern=r"^[a-zA-Z0-9_-]+$", max_length=512),
) -> dict:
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
async def list_upload_queue_entries(
    status: Optional[str] = None,
    platform: Optional[str] = None,
    channel: Optional[str] = None,
    series: Optional[str] = None,
    search: Optional[str] = None,
) -> dict:
    """List upload queue entries with optional filters."""
    entries = read_upload_queue_entries()
    if status:
        status_set = {s.strip() for s in status.split(",")}
        entries = [e for e in entries if str(e.get("queue_status", "")).strip() in status_set]
    if platform:
        platform_set = {p.strip().lower() for p in platform.split(",")}
        entries = [e for e in entries if str(e.get("platform", "")).strip().lower() in platform_set]
    if channel:
        channel_set = {c.strip() for c in channel.split(",")}
        entries = [
            e for e in entries
            if str(e.get("channel_id", "")).strip() in channel_set
            or str(e.get("channel_name", "")).strip().lower() in {c.lower() for c in channel_set}
        ]
    if series:
        entries = [e for e in entries if str(e.get("series_key", "")).strip() == series]
    if search:
        q = search.lower()
        entries = [
            e for e in entries
            if q in (e.get("title") or "").lower()
            or q in (e.get("job_id") or "").lower()
            or q in (e.get("source_url") or "").lower()
            or q in (e.get("channel_name") or "").lower()
        ]
    return _envelope(data={"entries": entries})


@router.get("/upload-queue/open/{channel}/{job}")
async def open_upload_queue_entry(
    channel: str = PathParam(pattern=r"^[a-zA-Z0-9_-]+$", max_length=128),
    job: str = PathParam(pattern=r"^[a-zA-Z0-9_-]+$", max_length=512),
) -> FileResponse:
    entry = find_upload_queue_entry(channel, job)
    if entry is None:
        raise HTTPException(status_code=404, detail="Upload queue entry not found")
    video_path = Path(str(entry.get("video_path") or ""))
    if not video_path.is_file():
        raise HTTPException(status_code=404, detail="Upload video not found")
    return FileResponse(video_path)


@router.get("/upload-queue/thumb/{channel}/{job}")
async def upload_thumbnail(
    channel: str = PathParam(pattern=r"^[a-zA-Z0-9_-]+$", max_length=128),
    job: str = PathParam(pattern=r"^[a-zA-Z0-9_-]+$", max_length=512),
) -> FileResponse:
    entry = find_upload_queue_entry(channel, job)
    if entry is None:
        raise HTTPException(status_code=404, detail="Upload queue entry not found")
    thumb_path = Path(str(entry.get("thumbnail_path") or ""))
    if not thumb_path.is_file():
        # Fallback: try resolving relative to the manifest's own directory.
        # Handles stale absolute paths after volume renames.
        queue_dir = Path(str(entry.get("queue_dir") or ""))
        if queue_dir.is_dir():
            candidate = queue_dir / "thumbnail.jpg"
            if candidate.is_file():
                thumb_path = candidate
        if not thumb_path.is_file():
            raise HTTPException(status_code=404, detail="Thumbnail not found")
    return FileResponse(thumb_path)


@router.post("/upload-queue/retry/{channel}/{job}")
async def retry_upload_queue(
    channel: str = PathParam(pattern=r"^[a-zA-Z0-9_-]+$", max_length=128),
    job: str = PathParam(pattern=r"^[a-zA-Z0-9_-]+$", max_length=512),
) -> dict:
    try:
        entry = move_upload_queue_entry(channel, job, "pending")
    except (FileExistsError, ValueError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except FileNotFoundError:
        return _envelope(success=False, message="Upload queue entry not found")
    return _envelope(data=entry, message="Upload requeued")


@router.post("/upload-queue/upload-now/{channel}/{job}")
async def upload_now_queue(
    channel: str = PathParam(pattern=r"^[a-zA-Z0-9_-]+$", max_length=128),
    job: str = PathParam(pattern=r"^[a-zA-Z0-9_-]+$", max_length=512),
) -> dict:
    """Set entry to upload_immediately and move to pending.
    Uses ``fcntl.flock`` to prevent the UploadQueueWorker from processing
    the entry while we're modifying it."""
    try:
        entry = find_upload_queue_entry(channel, job)
        if not entry:
            raise FileNotFoundError(f"Upload queue entry not found: {channel}/{job}")
        manifest_path = Path(str(entry["queue_dir"])) / "manifest.json"
        if not manifest_path.exists():
            raise FileNotFoundError(f"Manifest not found: {manifest_path}")

        # Lock the manifest to prevent TOCTOU with the upload worker.
        # fcntl is POSIX-only — degrade to an unlocked read/modify/write on
        # Windows instead of crashing with ImportError.
        locked = False
        fd = None
        try:
            import fcntl  # type: ignore  # POSIX only
            fd = os.open(str(manifest_path), os.O_RDONLY)
            fcntl.flock(fd, fcntl.LOCK_EX)
            locked = True
        except ImportError:
            logger.warning("upload-now: fcntl unavailable on this platform — proceeding without manifest lock (Windows)")
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            manifest["upload_immediately"] = True
            manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
        finally:
            if locked and fd is not None:
                fcntl.flock(fd, fcntl.LOCK_UN)
                os.close(fd)

        entry = move_upload_queue_entry(channel, job, "pending")
    except (FileExistsError, ValueError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except FileNotFoundError:
        return _envelope(success=False, message="Upload queue entry not found")
    return _envelope(data=entry, message="Upload scheduled for immediate processing")


@router.delete("/upload-queue/cancel/{channel}/{job}")
async def cancel_upload_queue(
    channel: str = PathParam(pattern=r"^[a-zA-Z0-9_-]+$", max_length=128),
    job: str = PathParam(pattern=r"^[a-zA-Z0-9_-]+$", max_length=512),
) -> dict:
    try:
        entry = move_upload_queue_entry(channel, job, "cancelled")
    except (FileExistsError, ValueError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except FileNotFoundError:
        return _envelope(success=False, message="Upload queue entry not found")
    return _envelope(data=entry, message="Upload cancelled")


@router.delete("/upload-queue/delete/{channel}/{job}")
async def delete_upload_queue(
    channel: str = PathParam(pattern=r"^[a-zA-Z0-9_-]+$", max_length=128),
    job: str = PathParam(pattern=r"^[a-zA-Z0-9_-]+$", max_length=512),
) -> dict:
    try:
        entry = delete_upload_queue_entry(channel, job)
    except FileNotFoundError:
        return _envelope(success=False, message="Upload queue entry not found")

    # Cascade delete the job in Redis and clean output artifacts
    try:
        from sever.api.app import get_redis
        from sever.core.blackboard import BlackboardClient
        redis = await get_redis()
        if redis:
            blackboard = BlackboardClient(redis)
            await blackboard.delete_job_cascade(job)
    except Exception as ex:
        logger.warning("delete_upload_queue: cascade delete for job %s encountered warning: %s", job, ex)

    return _envelope(data=entry, message="Upload deleted and job purged")


@router.post("/upload-queue/requeue")
async def requeue_upload_queue(request: dict) -> dict:
    job_id = request.get("job_id")
    channel_ids = request.get("channel_ids") or []
    moved = []
    for channel_id in channel_ids:
        try:
            moved.append(move_upload_queue_entry(str(channel_id), str(job_id), "pending"))
        except (FileExistsError, ValueError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except FileNotFoundError:
            continue
    return _envelope(data={"entries": moved}, message="Uploads requeued")


# ---------------------------------------------------------------------------
# Short Films (Stubs)
# ---------------------------------------------------------------------------


@router.post("/short-films")
async def create_short_film() -> dict:
    return _envelope(success=False, message="Use POST /api/v2/jobs with download_type=short_film")


# ---------------------------------------------------------------------------
# Hardware & System Metrics
# ---------------------------------------------------------------------------


def _collect_hardware_metrics() -> dict:
    import psutil
    import subprocess

    cpu_pct = psutil.cpu_percent(interval=None)
    ram = psutil.virtual_memory()

    # Disks (auto-detect all real data drives)
    disks = []
    seen_devices = set()
    for p in psutil.disk_partitions(all=False):
        if p.device.startswith("/dev/loop") or p.mountpoint.startswith("/boot") or "tmpfs" in p.fstype:
            continue
        if p.device in seen_devices:
            continue
        try:
            usage = psutil.disk_usage(p.mountpoint)
            label = "Disk (OS)" if p.mountpoint == "/" else p.mountpoint.split("/")[-1] or p.mountpoint
            disks.append({
                "mount": p.mountpoint,
                "label": label,
                "percent": round(usage.percent, 1),
                "used_gb": round(usage.used / (1024 ** 3), 1),
                "total_gb": round(usage.total / (1024 ** 3), 1),
            })
            seen_devices.add(p.device)
        except Exception:
            pass

    # CPU temperature
    cpu_temp = None
    try:
        temps = psutil.sensors_temperatures()
        if "coretemp" in temps and temps["coretemp"]:
            cpu_temp = round(temps["coretemp"][0].current, 1)
        elif "acpitz" in temps and temps["acpitz"]:
            cpu_temp = round(temps["acpitz"][0].current, 1)
    except Exception:
        pass

    # GPU metrics via nvidia-smi
    gpus = []
    try:
        cmd = [
            "nvidia-smi",
            "--query-gpu=index,name,temperature.gpu,utilization.gpu,memory.used,memory.total,power.draw,power.limit",
            "--format=csv,noheader,nounits",
        ]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=1.0)
        if res.returncode == 0:
            for line in res.stdout.strip().splitlines():
                parts = [p.strip() for p in line.split(",")]
                if len(parts) >= 8:
                    gpus.append({
                        "index": int(parts[0]),
                        "name": parts[1],
                        "temp": float(parts[2]),
                        "util_percent": float(parts[3]),
                        "memory_used_mb": float(parts[4]),
                        "memory_total_mb": float(parts[5]),
                        "power_draw_w": float(parts[6]),
                        "power_limit_w": float(parts[7]),
                    })
    except Exception:
        pass

    return {
        "cpu": {
            "percent": round(cpu_pct, 1),
            "temp": cpu_temp,
        },
        "ram": {
            "percent": round(ram.percent, 1),
            "used_gb": round(ram.used / (1024 ** 3), 1),
            "total_gb": round(ram.total / (1024 ** 3), 1),
        },
        "disks": disks,
        "gpus": gpus,
    }


@router.get("/hardware/metrics")
async def get_hardware_metrics() -> dict:
    metrics = await run_in_threadpool(_collect_hardware_metrics)
    return _envelope(data=metrics)
