from __future__ import annotations

import asyncio
import json
import logging
import re
from pathlib import Path
import redis.asyncio as aioredis

from sever.core.keys import browser_profiles_all_key, browser_profile_key, tts_voices_all_key
from sever.data.db import BrowserProfilesDB, TTSVoicesDB
from sever.services.upload_schedule import schedule_from_config
from sever.config.runtime_settings import reset_voice_engine_cache

logger = logging.getLogger(__name__)


def _slugify(name: str) -> str:
    s = name.lower().strip()
    s = re.sub(r"[àáạảãâầấậẩẫăằắặẳẵ]", "a", s)
    s = re.sub(r"[èéẹẻẽêềếệểễ]", "e", s)
    s = re.sub(r"[ìíịỉĩ]", "i", s)
    s = re.sub(r"[òóọỏõôồốộổỗơờớợởỡ]", "o", s)
    s = re.sub(r"[ùúụủũưừứựửữ]", "u", s)
    s = re.sub(r"[ỳýỵỷỹ]", "y", s)
    s = re.sub(r"[đ]", "d", s)
    s = re.sub(r"[^a-z0-9_-]", "_", s)
    s = re.sub(r"_+", "_", s)
    s = s.strip("_")
    return s or "voice"

FACEBOOK_PAGE_METADATA_FIELDS = (
    "facebook_role",
    "parent_profile_id",
    "page_id",
    "page_name",
    "page_url",
)

BROWSER_PROFILE_CONFIG_FIELDS = (
    "channel_name",
    "path",
    "profile_path",
    "schedule",
    "upload_window",
    "privacy",
    "tiktok_mode",
    "facebook_mode",
    "page_target",
    "language",
    "voice_id",
    "tts_profile_id",
    "final_speed",
    "final_speed_reference",
    "zoom",
    "remove_sub",
    "remove_watermark",
    "flip",
    "health",
    "has_cookies",
    "cookies_valid",
    "upload_ready",
    "tts_session_ready",
    "auth_source",
    "fanpage_ready",
    "tags",
    "notes",
    "account_email",
    "account_mobile",
    "account_handle",
    "account_contact_checked_at",
    "account_contact_manual",
    "business_asset_id",
    *FACEBOOK_PAGE_METADATA_FIELDS,
)


def flatten_browser_profile(profile: dict[str, object]) -> dict[str, object]:
    config = profile.get("config") if isinstance(profile.get("config"), dict) else {}
    channel_name = profile.get("channel_name") or config.get("channel_name") or profile.get("name") or profile.get("id", "")
    profile_path = profile.get("profile_path") or profile.get("path") or config.get("profile_path") or config.get("path") or ""
    upload_window = schedule_from_config(config)
    flattened = dict(profile)
    flattened.update(
        {
            "channel_name": channel_name,
            "channel_ucid": profile.get("channel_ucid") or config.get("channel_ucid") or "",
            "profile_path": profile_path,
            "path": profile_path,
            "upload_window": upload_window if isinstance(upload_window, dict) else {},
            "schedule": upload_window if isinstance(upload_window, dict) else {},
            "privacy": profile.get("privacy") or config.get("privacy") or "public",
            "tiktok_mode": profile.get("tiktok_mode") or config.get("tiktok_mode") or "",
            "facebook_mode": profile.get("facebook_mode") or config.get("facebook_mode") or "placeholder",
            "page_target": profile.get("page_target") or config.get("page_target"),
            "tts_profile_id": profile.get("tts_profile_id") or config.get("tts_profile_id"),
            "health": profile.get("health") or config.get("health"),
            "has_cookies": profile.get("has_cookies") if "has_cookies" in profile else config.get("has_cookies"),
            "cookies_valid": profile.get("cookies_valid") if "cookies_valid" in profile else config.get("cookies_valid"),
            "login_required": profile.get("login_required") if "login_required" in profile else config.get("login_required", False),
            "last_auth_error": profile.get("last_auth_error") or config.get("last_auth_error") or "",
            "upload_ready": profile.get("upload_ready") if "upload_ready" in profile else config.get("upload_ready"),
            "tts_session_ready": profile.get("tts_session_ready") if "tts_session_ready" in profile else config.get("tts_session_ready"),
            "auth_source": profile.get("auth_source") or config.get("auth_source"),
            "fanpage_ready": profile.get("fanpage_ready") if "fanpage_ready" in profile else config.get("fanpage_ready"),
            "language": profile.get("language") or config.get("language") or "vi",
            "account_email": profile.get("account_email") or config.get("account_email") or "",
            "account_mobile": profile.get("account_mobile") or config.get("account_mobile") or "",
            "account_handle": profile.get("account_handle") or config.get("account_handle") or "",
            "account_contact_checked_at": profile.get("account_contact_checked_at") or config.get("account_contact_checked_at") or "",
            "account_contact_manual": bool(profile.get("account_contact_manual") or config.get("account_contact_manual")),
            "business_asset_id": str(profile.get("business_asset_id") or config.get("business_asset_id") or ""),
        }
    )
    voice_id = profile.get("voice_id") or config.get("voice_id") or ""
    if voice_id:
        flattened["voice_id"] = voice_id
    from sever.config.runtime_settings import normalize_speed_config
    speed_config = normalize_speed_config({
        "final_speed": profile.get("final_speed") if profile.get("final_speed") is not None else config.get("final_speed"),
        "final_speed_reference": profile.get("final_speed_reference") or config.get("final_speed_reference"),
    })
    flattened["final_speed_reference"] = "original"
    if profile.get("final_speed") is not None or config.get("final_speed") is not None:
        try:
            flattened["final_speed"] = float(speed_config["final_speed"])
        except (ValueError, TypeError):
            pass
    if profile.get("zoom") is not None or config.get("zoom") is not None:
        try:
            flattened["zoom"] = float(profile.get("zoom") if profile.get("zoom") is not None else config.get("zoom"))
        except (ValueError, TypeError):
            pass
    if profile.get("remove_sub") is not None or config.get("remove_sub") is not None:
        raw_remove = profile.get("remove_sub") if profile.get("remove_sub") is not None else config.get("remove_sub")
        flattened["remove_sub"] = raw_remove is True or str(raw_remove).lower() in ("true", "1", "yes")
    if profile.get("remove_watermark") is not None or config.get("remove_watermark") is not None:
        raw_wm = profile.get("remove_watermark") if profile.get("remove_watermark") is not None else config.get("remove_watermark")
        flattened["remove_watermark"] = raw_wm is True or str(raw_wm).lower() in ("true", "1", "yes")
    if profile.get("flip") is not None or config.get("flip") is not None:
        raw_flip = profile.get("flip") if profile.get("flip") is not None else config.get("flip")
        flattened["flip"] = raw_flip is True or str(raw_flip).lower() in ("true", "1", "yes")
    for key in FACEBOOK_PAGE_METADATA_FIELDS:
        flattened[key] = profile.get(key) if key in profile else config.get(key)
    raw_tags = profile.get("tags") if "tags" in profile else config.get("tags")
    if isinstance(raw_tags, str):
        try:
            raw_tags = json.loads(raw_tags)
        except json.JSONDecodeError:
            raw_tags = [t.strip() for t in raw_tags.split(",") if t.strip()]
    flattened["tags"] = [str(t) for t in raw_tags] if isinstance(raw_tags, list) else []
    flattened["notes"] = str(profile.get("notes") if profile.get("notes") is not None else config.get("notes") or "")
    return flattened


def upload_target_from_browser_profile(profile: dict[str, object]) -> dict[str, object]:
    flattened = flatten_browser_profile(profile)
    platform = str(flattened.get("platform") or "")
    enabled = flattened.get("enabled", True) is not False
    target = {
        "enabled": enabled,
        "platform": platform,
        "channel_name": str(flattened.get("channel_name") or flattened.get("id") or ""),
        "profile_path": str(flattened.get("profile_path") or ""),
        "upload_window": flattened.get("upload_window") if isinstance(flattened.get("upload_window"), dict) else {},
        "privacy": str(flattened.get("privacy") or "public"),
        "tiktok_mode": str(flattened.get("tiktok_mode") or ""),
        "facebook_mode": str(flattened.get("facebook_mode") or "placeholder"),
        "language": str(flattened.get("language") or "vi"),
        "tags": flattened.get("tags") if isinstance(flattened.get("tags"), list) else [],
        "notes": str(flattened.get("notes") or ""),
    }
    voice_id = flattened.get("voice_id")
    if voice_id:
        target["voice_id"] = str(voice_id)
    if flattened.get("final_speed") is not None:
        target["final_speed"] = flattened["final_speed"]
        target["final_speed_reference"] = "original"
    if flattened.get("zoom") is not None:
        target["zoom"] = flattened["zoom"]
    if flattened.get("remove_sub") is not None:
        target["remove_sub"] = flattened["remove_sub"]
    if flattened.get("remove_watermark") is not None:
        target["remove_watermark"] = flattened["remove_watermark"]
    if flattened.get("flip") is not None:
        target["flip"] = flattened["flip"]
    if flattened.get("channel_ucid"):
        target["channel_ucid"] = str(flattened["channel_ucid"])
    if platform.lower() == "tiktok":
        target["browser_profile_id"] = str(flattened.get("id") or "")
        for key in ("tts_profile_id", "upload_ready", "tts_session_ready", "auth_source", "has_cookies", "cookies_valid"):
            value = flattened.get(key)
            if value is not None:
                target[key] = value
    if platform.lower() == "facebook":
        facebook_role = str(flattened.get("facebook_role") or "")
        target["enabled"] = enabled and facebook_role != "login" and flattened.get("fanpage_ready") is True
        target["browser_profile_id"] = str(flattened.get("id") or "")
        for key in ("page_target", "fanpage_ready", "has_cookies", "cookies_valid", *FACEBOOK_PAGE_METADATA_FIELDS):
            value = flattened.get(key)
            if value is not None:
                target[key] = value
    return target


class ProfileService:
    """Service for managing Browser Profiles and TTS Voices."""

    def __init__(self, redis: aioredis.Redis):
        self.redis = redis

    async def seed_browser_profiles(self) -> int:
        """Seed Redis browser profiles from SQLite (startup migration). No-op if Redis already has profiles."""
        all_ids = await self.redis.smembers(browser_profiles_all_key())
        if all_ids:
            return 0
        legacy_profiles = BrowserProfilesDB.list()
        for p in legacy_profiles:
            await self.save_browser_profile(p)
        logger.info("Seeded %d browser profiles from SQLite into Redis", len(legacy_profiles))
        return len(legacy_profiles)

    async def list_browser_profiles(self, type_filter: Optional[str] = None) -> list[dict[str, object]]:
        """List browser profiles from Redis. Returns empty list if none seeded yet."""
        all_ids = await self.redis.smembers(browser_profiles_all_key())

        profiles = []
        for pid in all_ids:
            pid_str = pid.decode() if isinstance(pid, bytes) else pid
            raw = await self.redis.hgetall(browser_profile_key(pid_str))
            if not raw:
                continue
            
            profile = {
                (k.decode() if isinstance(k, bytes) else k): (
                    v.decode() if isinstance(v, bytes) else v
                )
                for k, v in raw.items()
            }

            if "config" in profile:
                try:
                    profile["config"] = json.loads(profile["config"])
                except json.JSONDecodeError:
                    profile["config"] = {}

            profile = flatten_browser_profile(profile)

            if type_filter and profile.get("type") != type_filter:
                continue

            profiles.append(profile)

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

        return sorted(profiles, key=lambda x: x.get("name", ""))

    async def save_browser_profile(self, profile: dict[str, object]) -> None:
        """Save a browser profile to Redis."""
        pid = profile["id"]
        key = browser_profile_key(pid)

        config = dict(profile.get("config", {}) if isinstance(profile.get("config"), dict) else {})
        for config_key in BROWSER_PROFILE_CONFIG_FIELDS:
            if config_key in profile and profile[config_key] is not None:
                config[config_key] = profile[config_key]

        data = {
            "id": pid,
            "name": profile.get("name", ""),
            "platform": profile.get("platform", ""),
            "type": profile.get("type", ""),
            "config": json.dumps(config)
        }

        await self.redis.hset(key, mapping=data)
        await self.redis.sadd(browser_profiles_all_key(), pid)

    async def list_voices(self) -> list[dict[str, object]]:
        """List available TTS voices."""
        return TTSVoicesDB.list()

    async def create_voice(
        self, name: str, audio_data: bytes, text: Optional[str] = None, engine: str = "f5", language: Optional[str] = None
    ) -> dict[str, object]:
        """Create a new voice clone from uploaded audio + optional transcript."""
        engine = (engine or "f5").strip().lower()
        voice_id = _slugify(name)
        
        # Seed into SQLite
        existing = TTSVoicesDB.list()
        if not any(v["voice_id"] == voice_id for v in existing):
            TTSVoicesDB.create(
                voice_id=voice_id,
                name=name,
                language=language or "multi",
                provider=engine,
            )

        logger.info("Created voice clone: %s (voice_id=%s, engine=%s)", name, voice_id, engine)
        reset_voice_engine_cache()
        return {"voice_id": voice_id, "name": name, "provider": engine, "language": language or ""}

    async def delete_voice(self, voice_id: str) -> bool:
        """Delete a voice clone by voice_id."""
        # Remove from SQLite
        voices = TTSVoicesDB.list()
        row_id = None
        for v in voices:
            if v["voice_id"] == voice_id:
                row_id = v["id"]
                break
        if row_id is not None:
            TTSVoicesDB.delete(row_id)

        logger.info("Deleted voice clone: %s", voice_id)
        reset_voice_engine_cache()
        return True
