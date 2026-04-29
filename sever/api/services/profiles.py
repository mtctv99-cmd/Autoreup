from __future__ import annotations

import json
from typing import Any, Dict, List, Optional

import redis.asyncio as aioredis

from sever.core.keys import browser_profiles_all_key, browser_profile_key, tts_voices_all_key
from sever.data.db import BrowserProfilesDB, TTSVoicesDB

def flatten_browser_profile(profile: Dict[str, Any]) -> Dict[str, Any]:
    config = profile.get("config") if isinstance(profile.get("config"), dict) else {}
    channel_name = profile.get("channel_name") or config.get("channel_name") or profile.get("name") or profile.get("id", "")
    profile_path = profile.get("profile_path") or profile.get("path") or config.get("profile_path") or config.get("path") or ""
    upload_window = profile.get("upload_window") or profile.get("schedule") or config.get("upload_window") or config.get("schedule") or {}
    flattened = dict(profile)
    flattened.update(
        {
            "channel_name": channel_name,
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
            "fanpage_ready": profile.get("fanpage_ready") if "fanpage_ready" in profile else config.get("fanpage_ready"),
        }
    )
    return flattened


def upload_target_from_browser_profile(profile: Dict[str, Any]) -> Dict[str, Any]:
    flattened = flatten_browser_profile(profile)
    return {
        "enabled": flattened.get("enabled", True) is not False,
        "platform": str(flattened.get("platform") or ""),
        "channel_name": str(flattened.get("channel_name") or flattened.get("id") or ""),
        "profile_path": str(flattened.get("profile_path") or ""),
        "upload_window": flattened.get("upload_window") if isinstance(flattened.get("upload_window"), dict) else {},
        "privacy": str(flattened.get("privacy") or "public"),
        "tiktok_mode": str(flattened.get("tiktok_mode") or ""),
        "facebook_mode": str(flattened.get("facebook_mode") or "placeholder"),
    }


class ProfileService:
    """Service for managing Browser Profiles and TTS Voices."""

    def __init__(self, redis: aioredis.Redis):
        self.redis = redis

    async def list_browser_profiles(self, type_filter: Optional[str] = None) -> List[Dict[str, Any]]:
        """List browser profiles from Redis, falling back to SQLite if empty."""
        all_ids = await self.redis.smembers(browser_profiles_all_key())
        
        if not all_ids:
            # Migration/Fallback: Load from SQLite
            legacy_profiles = BrowserProfilesDB.list(type_filter=type_filter)
            for p in legacy_profiles:
                await self.save_browser_profile(p)
            return legacy_profiles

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

        return sorted(profiles, key=lambda x: x.get("name", ""))

    async def save_browser_profile(self, profile: Dict[str, Any]):
        """Save a browser profile to Redis."""
        pid = profile["id"]
        key = browser_profile_key(pid)
        
        config = dict(profile.get("config", {}) if isinstance(profile.get("config"), dict) else {})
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
            "health",
            "has_cookies",
            "cookies_valid",
            "fanpage_ready",
        ):
            if key in profile and profile[key] is not None:
                config[key] = profile[key]

        data = {
            "id": pid,
            "name": profile.get("name", ""),
            "platform": profile.get("platform", ""),
            "type": profile.get("type", ""),
            "config": json.dumps(config)
        }
        
        await self.redis.hset(key, mapping=data)
        await self.redis.sadd(browser_profiles_all_key(), pid)

    async def list_voices(self) -> List[Dict[str, Any]]:
        """List available TTS voices."""
        # For now, we can keep using SQLite for voices as they are static,
        # but we provide a V2 service interface.
        return TTSVoicesDB.list()
