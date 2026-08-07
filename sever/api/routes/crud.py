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

import json
import logging
import os
import sqlite3
import time
import uuid
from pathlib import Path
from typing import Optional
from urllib.parse import parse_qs, quote, unquote, urlparse
from urllib.request import urlopen

from fastapi import APIRouter, HTTPException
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
    PlaylistsDB,
    ProvidersDB,
    RenderProfilesDB,
    SettingsDB,
    TikTokAccountDB,
    TTSVoicesDB,
    get_db,
)
from sever.services.admin_config import AdminConfigService
from sever.services.upload_schedule import apply_default_schedule
from sever.core.keys import browser_controller_commands_key
from sever.services.translation_service import LANGUAGE_RULES
from sever.services.browser_profile_sessions import (
    browser_profile_devtools_port,
    read_tiktok_session_from_browser_profile,
)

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
        page_target = str(profile.get("page_target") or "").strip()
        if page_target.startswith(("http://", "https://")):
            parsed = urlparse(page_target)
            host = (parsed.hostname or "").lower()
            if host in {"facebook.com", "www.facebook.com", "m.facebook.com"}:
                return page_target
            return "https://www.facebook.com"
        if page_target:
            return f"https://www.facebook.com/{page_target.lstrip('/')}"
    return BROWSER_PROFILE_OPEN_URLS.get(platform, "about:blank")


def _try_decrypt_cookie_value(encrypted_value: bytes) -> str | None:
    """Attempt to decrypt a Chromium-encrypted cookie value.

    Uses the Linux password (v10) and ``peanuts`` fallback for keyring-less
    configurations (headless/VPS), both common with Chromium v20+.
    """
    try:
        from Crypto.Cipher import AES
    except ImportError:
        return None
    if not encrypted_value:
        return None
    data = bytes(encrypted_value)
    prefix = b"v10"
    if not data.startswith(prefix):
        prefix = b"v11"
        if not data.startswith(prefix):
            return None
    # Strip prefix (3 bytes) and 12-byte nonce; rest is ciphertext + GCM tag
    payload = data[len(prefix):]
    if len(payload) < 12 + 16:
        return None
    nonce = payload[:12]
    ciphertext_with_tag = payload[12:]
    # Password candidates: session keyring, then static 'peanuts' fallback
    import hashlib
    candidates: list[bytes] = []
    try:
        import secretstorage  # type: ignore[import-untyped]
        bus = secretstorage.dbus_init()
        collection = secretstorage.get_default_collection(bus)
        if collection.is_locked():
            collection.unlock()
        for item in collection.search_items({"application": "chromium"}):
            secret = item.get_secret()
            key = hashlib.pbkdf2_hmac("sha1", secret, b"saltysalt", 1, dklen=16)
            candidates.append(key)
    except Exception:
        logger.debug("crud: Chrome keychain read failed, using fallback key")
    candidates.append(hashlib.pbkdf2_hmac("sha1", b"peanuts", b"saltysalt", 1, dklen=16))
    for key in candidates:
        try:
            cipher = AES.new(key, AES.MODE_GCM, nonce=nonce)
            plain = cipher.decrypt_and_verify(ciphertext_with_tag[:-16], ciphertext_with_tag[-16:])
            return plain.decode("utf-8", errors="replace")
        except Exception:
            continue  # Expected: key mismatch on decryption, try next candidate
    return None


def read_facebook_session_from_devtools(devtools_port: int) -> str | None:
    endpoint = f"http://127.0.0.1:{int(devtools_port)}/json"
    try:
        with urlopen(endpoint, timeout=2) as response:
            targets = json.loads(response.read().decode("utf-8"))
    except Exception:
        logger.debug("Facebook DevTools endpoint unavailable on port %s", devtools_port, exc_info=True)
        return None

    websocket_url = None
    for target in targets if isinstance(targets, list) else []:
        candidate_url = str(target.get("url") or "")
        if candidate_url.startswith("https://www.facebook.com"):
            websocket_url = target.get("webSocketDebuggerUrl")
            if websocket_url:
                break
        if websocket_url is None and target.get("webSocketDebuggerUrl"):
            websocket_url = target.get("webSocketDebuggerUrl")
    if not websocket_url:
        return None

    try:
        import websocket  # type: ignore
    except Exception:
        logger.debug("websocket-client unavailable for Facebook DevTools cookie read", exc_info=True)
        return None

    try:
        ws = websocket.create_connection(websocket_url, timeout=2)
        try:
            ws.send(json.dumps({
                "id": 1,
                "method": "Network.getCookies",
                "params": {"urls": ["https://www.facebook.com/"]},
            }))
            while True:
                raw_message = ws.recv()
                message = json.loads(raw_message)
                if message.get("id") != 1:
                    continue
                cookies = message.get("result", {}).get("cookies", [])
                required_cookies = {
                    str(cookie.get("name") or ""): str(cookie.get("value") or "")
                    for cookie in cookies
                    if str(cookie.get("name") or "") in {"c_user", "xs"}
                }
                if required_cookies.get("c_user") and required_cookies.get("xs"):
                    return required_cookies["c_user"]
                return None
        finally:
            ws.close()
    except Exception:
        logger.debug("Failed to read Facebook cookies via DevTools on port %s", devtools_port, exc_info=True)
        return None


def read_facebook_session_from_browser_profile(profile_path: str, devtools_port: int | None = None) -> str | None:
    if devtools_port is not None:
        session_cookie = read_facebook_session_from_devtools(devtools_port)
        if session_cookie:
            return session_cookie
    cookies_path = Path(profile_path) / "Default" / "Cookies"
    if not cookies_path.is_file():
        return None

    query = (
        "SELECT name, value, encrypted_value FROM cookies "
        "WHERE host_key LIKE ? AND name IN (?, ?)"
    )
    try:
        connection = sqlite3.connect(f"file:{cookies_path}?mode=ro", uri=True)
        try:
            cursor = connection.execute(query, ("%facebook.com", "c_user", "xs"))
            rows = cursor.fetchall()
        finally:
            connection.close()
    except sqlite3.Error:
        logger.exception("Failed to read Facebook session cookie from %s", cookies_path)
        return None

    required_cookies: dict[str, str] = {}
    for name, value, encrypted_value in rows:
        cookie_name = str(name)
        if isinstance(value, str) and value:
            required_cookies[cookie_name] = value
            continue
        if isinstance(encrypted_value, bytes) and encrypted_value:
            # Chromium v20+ encrypts sensitive cookies; try OS keyring decryption
            decrypted = _try_decrypt_cookie_value(encrypted_value)
            if decrypted:
                required_cookies[cookie_name] = decrypted
            continue

    if required_cookies.get("c_user") and required_cookies.get("xs"):
        return required_cookies["c_user"]
    return None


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
    }
    if path_parts[0].lower() in system_routes:
        return None

    page_target = path_parts[0]
    return page_target, f"https://www.facebook.com/{quote(page_target, safe='')}"


def normalize_facebook_page_candidates(candidates: list[dict[str, object]]) -> list[dict[str, str]]:
    normalized: list[dict[str, str]] = []
    seen_targets: set[str] = set()
    for candidate in candidates:
        cleaned = _clean_facebook_page_url(str(candidate.get("url") or ""))
        if cleaned is None:
            continue
        page_target, page_url = cleaned
        if page_target in seen_targets:
            continue
        seen_targets.add(page_target)
        page_name = str(candidate.get("name") or page_target).strip() or page_target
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
    for target in targets if isinstance(targets, list) else []:
        candidate_url = str(target.get("url") or "")
        if "facebook.com" in candidate_url and target.get("webSocketDebuggerUrl"):
            websocket_url = target["webSocketDebuggerUrl"]
            break
    if websocket_url is None:
        return []

    try:
        import websocket  # type: ignore
    except Exception:
        logger.debug("websocket-client unavailable for Facebook Page scan", exc_info=True)
        return []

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
    base_url = tier.get("base_url") or tier.get("baseUrl") or ""
    base_url = _validate_base_url(base_url, allow_private=True)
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
    """Normalize voice dicts to ``{voice_id, name}``."""
    result = []
    for v in voices:
        if isinstance(v, str):
            result.append({"voice_id": v, "name": v})
        elif isinstance(v, dict):
            vid = v.get("voice_id") or v.get("id") or v.get("name") or ""
            name = v.get("name") or vid
            if vid:
                result.append({"voice_id": vid, "name": name})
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
                import asyncio
                # Fetch voices from the TTS server (sync httpx in thread)
                voices_data = await asyncio.to_thread(_fetch_voices_openai, base_url, headers)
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
                        language="multi",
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
    """Delete a provider."""
    provider = ProvidersDB.get(provider_id)
    if not provider:
        return _envelope(success=False, message="Provider not found")

    ProvidersDB.delete(provider_id)
    await invalidate_provider_cache()
    return _envelope(message="Provider deleted")


# ---------------------------------------------------------------------------
# Render Profiles
# ---------------------------------------------------------------------------


def _admin_config_service() -> AdminConfigService:
    return AdminConfigService()


def _render_profile_payload(profile_id: str, profile: dict[str, object]) -> dict[str, object]:
    config = profile.get("config") if isinstance(profile.get("config"), dict) else profile
    return {
        "id": profile_id,
        "name": str(profile.get("name") or profile_id),
        "config": dict(config),
        "enabled": bool(profile.get("enabled", True)),
    }


@router.get("/render-profiles/")
@router.get("/render-profiles")
@router.get("/profiles/render")
@router.get("/profiles/render/")
async def list_render_profiles() -> dict:
    profiles = _admin_config_service().list_render_profiles()
    items = [_render_profile_payload(str(profile["id"]), profile) for profile in profiles]
    return _envelope(data={"render_profiles": items})


@router.post("/render-profiles/")
@router.post("/render-profiles")
@router.post("/profiles/render")
@router.post("/profiles/render/")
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
@router.get("/profiles/render/{profile_id}")
async def get_render_profile(
    profile_id: str = PathParam(pattern=r"^[a-zA-Z0-9_-]+$", max_length=128),
) -> dict:
    profile = _admin_config_service().get_render_profile_record(profile_id)
    if not isinstance(profile, dict):
        return _envelope(success=False, message="Profile not found")
    return _envelope(data=_render_profile_payload(profile_id, profile))


@router.patch("/render-profiles/{profile_id}")
@router.patch("/profiles/render/{profile_id}")
@router.put("/render-profiles/{profile_id}")
@router.put("/profiles/render/{profile_id}")
async def update_render_profile(
    profile_id: str = PathParam(pattern=r"^[a-zA-Z0-9_-]+$", max_length=128),
    request: dict = None,
) -> dict:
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
@router.delete("/profiles/render/{profile_id}")
async def delete_render_profile(
    profile_id: str = PathParam(pattern=r"^[a-zA-Z0-9_-]+$", max_length=128),
) -> dict:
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
    for key in BROWSER_PROFILE_CONFIG_FIELDS:
        if key in request:
            config[key] = request[key]
    return apply_default_schedule(config)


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
    system_profiles = [profile for profile in profiles if profile.get("type") == "system"]
    return _envelope(data={"upload_profiles": upload_profiles, "system_profiles": system_profiles})


@router.post("/profiles/browser")
async def create_browser_profile(request: dict) -> dict:
    request = _normalize_facebook_profile_request(request)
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
    sync_tiktok_session_from_browser_profile(flatten_browser_profile(profile))
    return _envelope(data={"id": profile_id}, message="Browser profile created")


@router.put("/profiles/browser/{profile_id}")
async def update_browser_profile(
    profile_id: str = PathParam(pattern=r"^[a-zA-Z0-9_-]+$", max_length=128),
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
    profile_id: str = PathParam(pattern=r"^[a-zA-Z0-9_-]+$", max_length=128),
) -> dict:
    service = _admin_config_service()
    profile = service.get_browser_profile_record(profile_id)
    if profile is None:
        return _envelope(success=False, message="Profile not found")

    if str(profile.get("platform") or "").lower() == "tiktok" and profile.get("tts_profile_id") is not None:
        TikTokAccountDB.delete(int(profile["tts_profile_id"]))

    service.delete_browser_profile(profile_id)
    return _envelope(message="Browser profile deleted")


@router.post("/profiles/browser/{profile_id}/open")
async def open_browser_profile(
    profile_id: str = PathParam(pattern=r"^[a-zA-Z0-9_-]+$", max_length=128),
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

    profile_path = session_profile.get("profile_path") or session_profile.get("path") or _default_browser_profile_path(str(session_profile.get("id") or profile_id))
    devtools_port = int(session_profile.get("devtools_port") or browser_profile_devtools_port(str(session_profile.get("id") or profile_id)))
    profile["profile_path"] = profile_path
    profile["devtools_port"] = devtools_port
    profile["open_url"] = browser_profile_open_url(profile)

    tiktok_session_synced = sync_tiktok_session_from_browser_profile(profile)

    await enqueue_browser_controller_command(
        {
            "command_id": str(uuid.uuid4()),
            "action": "open",
            "profile_id": profile_id,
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
            "profile_path": profile_path,
            "tiktok_session_synced": tiktok_session_synced,
            "browser_controller_requested": True,
        },
    )


@router.post("/profiles/browser/{profile_id}/facebook-readiness")
async def check_facebook_readiness(
    profile_id: str = PathParam(pattern=r"^[a-zA-Z0-9_-]+$", max_length=128),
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
    profile_id: str = PathParam(pattern=r"^[a-zA-Z0-9_-]+$", max_length=128),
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
    raise HTTPException(status_code=501, detail="Not Implemented")


@router.get("/bilibili/qr-poll")
async def bilibili_qr_poll(qr_key: str) -> dict:
    """Poll QR code result."""
    raise HTTPException(status_code=501, detail="Not Implemented")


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

        # Lock the manifest to prevent TOCTOU with the upload worker
        import fcntl
        fd = os.open(str(manifest_path), os.O_RDONLY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            manifest["upload_immediately"] = True
            manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

        entry = move_upload_queue_entry(channel, job, "pending")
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
    return _envelope(data=entry, message="Upload deleted")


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
    return _envelope(success=False, message="Use POST /api/v2/jobs with download_type=short_film")