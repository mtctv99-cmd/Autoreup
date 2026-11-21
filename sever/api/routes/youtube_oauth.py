from __future__ import annotations

import base64
import hashlib
import html
import ipaddress
import json
import os
import logging
import re
import secrets

import redis
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from typing import Any

from cryptography.fernet import Fernet
from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import HTMLResponse

from sever.config.static import get_redis_url, get_youtube_oauth_config
from sever.data.db import BrowserProfilesDB, get_db

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/youtube-oauth", tags=["YouTube OAuth"])
_STATE_TTL_SECONDS = 600
# `youtube` (full) is required to delete a video or read its claim/block state
# through the API; upload+readonly alone answer 403 "insufficient scopes".
_SCOPES = (
    "https://www.googleapis.com/auth/youtube "
    "https://www.googleapis.com/auth/youtube.upload "
    "https://www.googleapis.com/auth/youtube.readonly "
    "openid email"
)


def _oauth_config() -> dict[str, str]:
    config = get_youtube_oauth_config()
    if not all(config.values()) or len(config["encryption_key"]) < 32:
        raise HTTPException(status_code=503, detail="YouTube OAuth is not configured on server")
    redirect = urllib.parse.urlsplit(config["redirect_uri"])
    if (redirect.scheme != "https" and not (redirect.scheme == "http" and redirect.hostname in {"localhost", "127.0.0.1", "::1"})) or not redirect.hostname or redirect.username or redirect.password or redirect.path != "/api/youtube-oauth/callback" or redirect.query or redirect.fragment:
        raise HTTPException(status_code=503, detail="YouTube OAuth redirect URI is invalid")
    return config


def _fernet() -> Fernet:
    key = hashlib.sha256(_oauth_config()["encryption_key"].encode()).digest()
    return Fernet(base64.urlsafe_b64encode(key))


def _post_form(url: str, data: dict[str, str]) -> dict[str, Any]:
    request = urllib.request.Request(
        url,
        data=urllib.parse.urlencode(data).encode(),
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            return json.loads(response.read())
    except Exception as exc:
        logger.warning("YouTube OAuth request failed: %s", type(exc).__name__)
        raise HTTPException(status_code=502, detail="Google OAuth request failed") from exc


def _account_email(access_token: str) -> str:
    """Email of the Google account that granted consent (shown in the channel list)."""
    request = urllib.request.Request(
        "https://openidconnect.googleapis.com/v1/userinfo",
        headers={"Authorization": f"Bearer {access_token}"},
    )
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            return str(json.loads(response.read()).get("email") or "")
    except Exception as exc:
        logger.warning("Google userinfo lookup failed: %s", type(exc).__name__)
        return ""

_CALLBACK_PATH = "/api/youtube-oauth/callback"


def _local_origin(origin: str) -> urllib.parse.SplitResult | None:
    """Origin this server may talk to: loopback or a private LAN address."""
    parts = urllib.parse.urlsplit(origin)
    if parts.scheme not in {"http", "https"} or not parts.hostname or parts.username or parts.password:
        return None
    if parts.query or parts.fragment or parts.path not in {"", "/"}:
        return None
    host = parts.hostname
    if host in {"localhost", "127.0.0.1", "::1"}:
        return parts
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return None
    if not (address.is_private or address.is_loopback):
        return None
    return parts


def _redirect_uri(request: Request, config: dict[str, str]) -> str:
    """Callback URL sent to Google; it must be one the OAuth client registers.

    Google only accepts the registered value, so ``http://localhost:18001``
    stays the default and the desktop keeps that port forwarded to this server
    (see the Windows startup tunnel). ``SEVER_YT_OAUTH_PUBLIC_CALLBACK`` is the
    escape hatch for a public host once it is registered too.
    """
    public_callback = os.environ.get("SEVER_YT_OAUTH_PUBLIC_CALLBACK", "").strip()
    return public_callback or config["redirect_uri"]


@router.post("/start/{profile_id}")
def start_oauth(profile_id: str, request: Request):
    # The frontend proxy is the only caller; it always arrives from loopback.
    if request.client is None or request.client.host not in {"127.0.0.1", "::1"}:
        raise HTTPException(status_code=403, detail="YouTube OAuth setup is available only on the server desktop")
    if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/json":
        raise HTTPException(status_code=403, detail="Invalid OAuth request content type")
    if _local_origin(request.headers.get("origin", "")) is None:
        raise HTTPException(status_code=403, detail="Invalid OAuth request origin")
    config = _oauth_config()
    profile = BrowserProfilesDB.get(profile_id)
    if not profile or str(profile.get("platform") or "").lower() != "youtube":
        raise HTTPException(status_code=404, detail="YouTube profile not found")
    # channel_ucid is optional: a new profile adopts the channel Google reports.

    redirect_uri = _redirect_uri(request, config)
    state = secrets.token_urlsafe(32)
    with get_db() as conn:
        conn.execute("DELETE FROM youtube_oauth_states WHERE expires_at < ?", (int(time.time()),))
        conn.execute(
            "INSERT INTO youtube_oauth_states (state, profile_id, expires_at, redirect_uri) VALUES (?, ?, ?, ?)",
            (state, profile_id, int(time.time()) + _STATE_TTL_SECONDS, redirect_uri),
        )
        conn.commit()

    params = {
        "client_id": config["client_id"],
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": _SCOPES,
        "access_type": "offline",
        "prompt": "consent",
        "include_granted_scopes": "true",
        "state": state,
    }
    return {"authorization_url": "https://accounts.google.com/o/oauth2/v2/auth?" + urllib.parse.urlencode(params)}


@router.post("/start-channel")
async def start_channel_oauth(request: Request):
    """Connect a YouTube channel by Google OAuth, without a browser profile."""
    if request.client is None or request.client.host not in {"127.0.0.1", "::1"}:
        raise HTTPException(status_code=403, detail="YouTube OAuth setup is available only on the server desktop")
    if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/json":
        raise HTTPException(status_code=403, detail="Invalid OAuth request content type")
    if _local_origin(request.headers.get("origin", "")) is None:
        raise HTTPException(status_code=403, detail="Invalid OAuth request origin")
    config = _oauth_config()
    try:
        body = await request.json()
    except Exception:
        body = {}
    channel_id = str((body or {}).get("channel_id") or "").strip()
    if channel_id and not re.fullmatch(r"UC[\w-]{20,}", channel_id):
        raise HTTPException(status_code=400, detail="Invalid YouTube channel ID (expected UC...)")

    redirect_uri = _redirect_uri(request, config)
    state = secrets.token_urlsafe(32)
    # The state row doubles as the channel-only marker; the callback creates the
    # channel record once Google tells us which channel the account owns.
    marker = "yt:oauth:" + state + ("|" + channel_id if channel_id else "")
    with get_db() as conn:
        conn.execute("DELETE FROM youtube_oauth_states WHERE expires_at < ?", (int(time.time()),))
        conn.execute(
            "INSERT INTO youtube_oauth_states (state, profile_id, expires_at, redirect_uri) VALUES (?, ?, ?, ?)",
            (state, marker, int(time.time()) + _STATE_TTL_SECONDS, redirect_uri),
        )
        conn.commit()

    params = {
        "client_id": config["client_id"],
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": _SCOPES,
        "access_type": "offline",
        "prompt": "consent",
        "include_granted_scopes": "true",
        "state": state,
    }
    return {"authorization_url": "https://accounts.google.com/o/oauth2/v2/auth?" + urllib.parse.urlencode(params)}


@router.get("/callback", response_class=HTMLResponse)
def oauth_callback(code: str = Query(default=""), state: str = Query(default=""), error: str = Query(default="")):
    if not state or len(state) > 256 or (not code and not error):
        raise HTTPException(status_code=400, detail="Invalid OAuth callback")

    now = int(time.time())
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT profile_id, redirect_uri FROM youtube_oauth_states WHERE state = ? AND expires_at >= ?",
            (state, now),
        ).fetchone()
        conn.execute("DELETE FROM youtube_oauth_states WHERE state = ?", (state,))
        conn.commit()
    if row is None:
        raise HTTPException(status_code=400, detail="OAuth state is invalid or expired")
    if error:
        return HTMLResponse("<p>YouTube authorization was not completed. Return to Settings and try again.</p>", status_code=400)

    config = _oauth_config()
    used_redirect = str(row["redirect_uri"] or "") or config["redirect_uri"]
    tokens = _post_form("https://oauth2.googleapis.com/token", {
        "code": code,
        "client_id": config["client_id"],
        "client_secret": config["client_secret"],
        "redirect_uri": used_redirect,
        "grant_type": "authorization_code",
    })
    refresh_token = tokens.get("refresh_token")
    access_token = tokens.get("access_token")
    if not access_token:
        raise HTTPException(status_code=502, detail="Google did not return an access token")

    channel_request = urllib.request.Request(
        "https://www.googleapis.com/youtube/v3/channels?part=id,snippet&mine=true",
        headers={"Authorization": f"Bearer {access_token}"},
    )
    try:
        with urllib.request.urlopen(channel_request, timeout=20) as response:
            channel_data = json.loads(response.read())
    except urllib.error.HTTPError as exc:
        body = exc.read()[:400].decode("utf-8", "replace")
        logger.warning("YouTube channel verification failed: HTTP %s %s", exc.code, body)
        raise HTTPException(status_code=502, detail="YouTube channel verification failed") from exc
    except Exception as exc:
        logger.warning("YouTube channel verification failed: %s", type(exc).__name__)
        raise HTTPException(status_code=502, detail="YouTube channel verification failed") from exc
    items = [item for item in (channel_data.get("items") or []) if item.get("id")]
    if not items:
        raise HTTPException(status_code=403, detail="Google account has no accessible YouTube channel")
    state_profile = str(row["profile_id"] or "")
    if state_profile.startswith("yt:oauth:"):
        parts = state_profile.split("|", 1)
        wanted = parts[1] if len(parts) > 1 else ""
        if wanted:
            channel = next((item for item in items if item["id"] == wanted), None)
            if channel is None:
                seen = ", ".join(f"{item['id']} ({(item.get('snippet') or {}).get('title', '')})" for item in items)
                raise HTTPException(
                    status_code=403,
                    detail=f"This account reaches {seen}; none is the requested channel {wanted}",
                )
        elif len(items) == 1:
            channel = items[0]
        else:
            # Let the operator pick a channel in the browser instead of typing
            # a UC id by hand. Keep the just-exchanged token briefly in Redis.
            pending_key = f"youtube_oauth:pending:{state}"
            pending = {
                "refresh_token": refresh_token,
                "access_token": access_token,
                "email": _account_email(access_token),
                "channels": [
                    {"id": item["id"], "title": (item.get("snippet") or {}).get("title", "")}
                    for item in items
                ],
            }
            cache = redis.from_url(get_redis_url(), decode_responses=True)
            cache.set(pending_key, json.dumps(pending, ensure_ascii=False), ex=_STATE_TTL_SECONDS)
            buttons = "".join(
                f'<li><a href="/api/youtube-oauth/select?state={urllib.parse.quote(state)}'
                f'&channel_id={urllib.parse.quote(c["id"])}">'
                f'{html.escape(c["title"] or c["id"])} <small>({html.escape(c["id"])})</small></a></li>'
                for c in pending["channels"]
            )
            return HTMLResponse(
                "<!doctype html><meta charset='utf-8'><title>Chọn kênh YouTube</title>"
                "<style>body{font-family:sans-serif;max-width:640px;margin:3rem auto;padding:0 1rem}"
                "li{margin:.6rem 0}a{display:block;padding:.7rem 1rem;border:1px solid #ddd;border-radius:8px;text-decoration:none}"
                "a:hover{background:#f2f6ff}small{color:#666}</style>"
                "<h2>Chọn kênh YouTube để kết nối</h2>"
                "<p>Tài khoản Google này quản lý nhiều kênh. Bấm vào kênh bạn muốn thêm:</p>"
                f"<ul>{buttons}</ul>"
            )
        profile_id = "yt-" + channel["id"]
        display_name = (channel.get("snippet") or {}).get("title") or channel["id"]
        BrowserProfilesDB.upsert(profile_id, display_name, "youtube", "oauth", {
            "channel_ucid": channel["id"],
            "channel_name": display_name,
            "language": "vi",
        })
        cache = redis.from_url(get_redis_url(), decode_responses=True)
        projection = {
            "id": profile_id,
            "name": display_name,
            "platform": "youtube",
            "type": "oauth",
            "config": json.dumps({
                "channel_ucid": channel["id"],
                "channel_name": display_name,
                "language": "vi",
            }, ensure_ascii=False),
        }
        cache.hset(f"sv2:profiles:browser:{profile_id}", mapping=projection)
        cache.sadd("sv2:profiles:browser:all", profile_id)
        cache.hset(f"browser_profile:{profile_id}", mapping=projection)
        cache.sadd("browser_profiles:all", profile_id)
        channel_email = _account_email(access_token)
        with get_db() as conn:
            existing = conn.execute(
                "SELECT refresh_token FROM youtube_oauth_tokens WHERE profile_id = ?", (profile_id,)
            ).fetchone()
            token = refresh_token or (existing["refresh_token"] if existing else None)
            if not token:
                raise HTTPException(status_code=400, detail="Google did not return a refresh token; revoke app access and reconnect")
            encrypted = _fernet().encrypt(token.encode()).decode() if refresh_token else token
            conn.execute(
                "INSERT INTO youtube_oauth_tokens (profile_id, channel_id, channel_name, account_email, refresh_token, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(profile_id) DO UPDATE SET "
                "channel_id = excluded.channel_id, channel_name = excluded.channel_name, "
                "account_email = excluded.account_email, "
                "refresh_token = excluded.refresh_token, updated_at = excluded.updated_at",
                (profile_id, channel["id"], display_name, channel_email, encrypted,
                 datetime.now(timezone.utc).isoformat()),
            )
            conn.commit()
        return HTMLResponse(
            f"<p>YouTube channel {display_name} connected. You can close this window.</p>"
            "<script>window.close()</script>"
        )

    profile_id = row["profile_id"]
    profile = BrowserProfilesDB.get(profile_id)
    if profile is None:
        raise HTTPException(status_code=404, detail="YouTube profile no longer exists")
    expected_channel = str((profile.get("config") or {}).get("channel_ucid") or "").strip()
    if not expected_channel:
        # A freshly added profile has no channel yet: adopt it when unambiguous.
        if len(items) != 1:
            seen = ", ".join(f"{item['id']} ({(item.get('snippet') or {}).get('title', '')})" for item in items)
            raise HTTPException(
                status_code=403,
                detail=f"This account reaches {seen}; set the channel ID on the profile and connect again",
            )
        channel = items[0]
        config_data = dict(profile.get("config") or {})
        config_data["channel_ucid"] = channel["id"]
        config_data["channel_name"] = config_data.get("channel_name") or (channel.get("snippet") or {}).get("title", "")
        BrowserProfilesDB.upsert(
            profile_id,
            str(profile.get("name") or profile_id),
            profile.get("platform"),
            profile.get("type") or "upload",
            config_data,
        )
        logger.info("YouTube OAuth adopted channel %s for profile %s", channel["id"], profile_id)
        expected_channel = channel["id"]

    # One Google account can reach several channels (own + brand accounts); the
    # profile decides which one this consent is for.
    channel = next((item for item in items if item["id"] == expected_channel), None)
    if channel is None:
        seen = ", ".join(f"{item['id']} ({(item.get('snippet') or {}).get('title', '')})" for item in items)
        raise HTTPException(
            status_code=403,
            detail=f"This account reaches {seen}; none is the profile channel {expected_channel}",
        )

    email = _account_email(access_token)
    with get_db() as conn:
        existing = conn.execute(
            "SELECT refresh_token, channel_id, account_email FROM youtube_oauth_tokens WHERE profile_id = ?", (profile_id,)
        ).fetchone()
        encrypted = refresh_token or (existing["refresh_token"] if existing and existing["channel_id"] == channel["id"] else None)
        if not encrypted:
            raise HTTPException(status_code=400, detail="Google did not return a refresh token; revoke app access and reconnect")
        if refresh_token:
            encrypted = _fernet().encrypt(refresh_token.encode()).decode()
        stored_email = email or (existing["account_email"] if existing else "") or ""
        conn.execute(
            "INSERT INTO youtube_oauth_tokens (profile_id, channel_id, channel_name, account_email, refresh_token, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(profile_id) DO UPDATE SET "
            "channel_id = excluded.channel_id, channel_name = excluded.channel_name, "
            "account_email = excluded.account_email, "
            "refresh_token = excluded.refresh_token, updated_at = excluded.updated_at",
            (profile_id, channel["id"], (channel.get("snippet") or {}).get("title", ""), stored_email, encrypted, datetime.now(timezone.utc).isoformat()),
        )
        conn.commit()

    return HTMLResponse(
        "<p>YouTube channel connected. You can close this window and return to Settings.</p>"
        "<script>window.close()</script>"
    )


@router.get("/select", response_class=HTMLResponse)
def select_oauth_channel(state: str = Query(default=""), channel_id: str = Query(default="")):
    """Finish an OAuth flow after the operator picked one of several channels."""
    if not state or len(state) > 256 or not re.fullmatch(r"UC[\w-]{20,}", channel_id):
        raise HTTPException(status_code=400, detail="Invalid channel selection")
    pending_key = f"youtube_oauth:pending:{state}"
    cache = redis.from_url(get_redis_url(), decode_responses=True)
    raw = cache.get(pending_key)
    if not raw:
        raise HTTPException(status_code=400, detail="Channel selection expired; please connect again")
    try:
        pending = json.loads(raw)
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid pending selection")
    channel = next((c for c in pending.get("channels", []) if c.get("id") == channel_id), None)
    if channel is None:
        raise HTTPException(status_code=400, detail="Channel not available for this selection")

    profile_id = "yt-" + channel_id
    display_name = channel.get("title") or channel_id
    BrowserProfilesDB.upsert(profile_id, display_name, "youtube", "oauth", {
        "channel_ucid": channel_id,
        "channel_name": display_name,
        "language": "vi",
    })
    projection = {
        "id": profile_id,
        "name": display_name,
        "platform": "youtube",
        "type": "oauth",
        "config": json.dumps({
            "channel_ucid": channel_id,
            "channel_name": display_name,
            "language": "vi",
        }, ensure_ascii=False),
    }
    cache.hset(f"sv2:profiles:browser:{profile_id}", mapping=projection)
    cache.sadd("sv2:profiles:browser:all", profile_id)
    cache.hset(f"browser_profile:{profile_id}", mapping=projection)
    cache.sadd("browser_profiles:all", profile_id)

    refresh_token = pending.get("refresh_token")
    if not refresh_token:
        raise HTTPException(status_code=400, detail="Google did not return a refresh token; revoke app access and reconnect")
    encrypted = _fernet().encrypt(refresh_token.encode()).decode()
    with get_db() as conn:
        conn.execute(
            "INSERT INTO youtube_oauth_tokens (profile_id, channel_id, channel_name, account_email, refresh_token, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(profile_id) DO UPDATE SET "
            "channel_id = excluded.channel_id, channel_name = excluded.channel_name, "
            "account_email = excluded.account_email, "
            "refresh_token = excluded.refresh_token, updated_at = excluded.updated_at",
            (profile_id, channel_id, display_name, pending.get("email") or "",
             encrypted, datetime.now(timezone.utc).isoformat()),
        )
        conn.commit()
    cache.delete(pending_key)
    return HTMLResponse(
        f"<p>YouTube channel {html.escape(display_name)} connected. You can close this window.</p>"
        "<script>window.close()</script>"
    )


@router.get("/status/{profile_id}")
def oauth_status(profile_id: str):
    profile = BrowserProfilesDB.get(profile_id)
    if not profile or str(profile.get("platform") or "").lower() != "youtube":
        raise HTTPException(status_code=404, detail="YouTube profile not found")
    with get_db() as conn:
        row = conn.execute(
            "SELECT channel_id, channel_name, account_email, updated_at FROM youtube_oauth_tokens WHERE profile_id = ?",
            (profile_id,),
        ).fetchone()
    if row is None:
        return {"connected": False}
    return {
        "connected": True,
        "channel_id": row["channel_id"],
        "channel_name": row["channel_name"],
        "account_email": row["account_email"],
        "updated_at": row["updated_at"],
    }
