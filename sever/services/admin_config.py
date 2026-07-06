from __future__ import annotations

import json
from typing import Any

import redis.asyncio as aioredis

from sever.api.services.profiles import flatten_browser_profile
from sever.data.db import BrowserProfilesDB, RenderProfilesDB, SettingsDB
from sever.services.upload_schedule import apply_default_schedule

RENDER_PROFILES_ALL_KEY = "render_profiles:all"
BROWSER_PROFILES_ALL_KEY = "browser_profiles:all"


def render_profile_key(profile_id: str) -> str:
    return f"render_profile:{profile_id}"


def browser_profile_key(profile_id: str) -> str:
    return f"browser_profile:{profile_id}"


class AdminConfigService:
    def __init__(self, redis: aioredis.Redis | None = None):
        self.redis = redis

    def get_setting(self, key: str, default: Any = None) -> Any:
        value = SettingsDB.get(key)
        return default if value is None else value

    def set_setting(self, key: str, value: Any) -> None:
        SettingsDB.set(key, value)

    def list_render_profiles(self) -> list[dict[str, Any]]:
        return RenderProfilesDB.list()

    def get_render_profile_record(self, profile_id: str) -> dict[str, Any] | None:
        return RenderProfilesDB.get(profile_id)

    def save_render_profile(
        self,
        profile_id: str,
        name: str,
        config: dict[str, Any],
        *,
        enabled: bool = True,
    ) -> None:
        RenderProfilesDB.upsert(profile_id, name, config, enabled=enabled)

    def delete_render_profile(self, profile_id: str) -> None:
        RenderProfilesDB.delete(profile_id)

    def list_browser_profiles(self, type_filter: str | None = None) -> list[dict[str, Any]]:
        return [flatten_browser_profile(profile) for profile in BrowserProfilesDB.list(type_filter=type_filter)]

    def get_browser_profile_record(self, profile_id: str) -> dict[str, Any] | None:
        profile = BrowserProfilesDB.get(profile_id)
        return flatten_browser_profile(profile) if profile else None

    def save_browser_profile(self, profile: dict[str, Any]) -> None:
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
            "health",
            "has_cookies",
            "cookies_valid",
            "fanpage_ready",
        ):
            if key in profile and profile[key] is not None:
                config[key] = profile[key]
        BrowserProfilesDB.upsert(
            str(profile["id"]),
            str(profile.get("name") or profile.get("channel_name") or profile["id"]),
            profile.get("platform"),
            profile.get("type") or "upload",
            apply_default_schedule(config) if (profile.get("type") or "upload") == "upload" else config,
        )

    def delete_browser_profile(self, profile_id: str) -> None:
        BrowserProfilesDB.delete(profile_id)

    async def project_render_profile(self, profile_id: str) -> None:
        if self.redis is None:
            return
        profile = RenderProfilesDB.get(profile_id)
        if not profile:
            return
        await self.redis.hset(
            render_profile_key(profile_id),
            mapping={
                "id": profile_id,
                "name": str(profile.get("name") or profile_id),
                "enabled": "true" if profile.get("enabled", True) else "false",
                "config": json.dumps(profile.get("config") or {}, ensure_ascii=False),
            },
        )
        await self.redis.sadd(RENDER_PROFILES_ALL_KEY, profile_id)

    async def project_browser_profile(self, profile_id: str) -> None:
        if self.redis is None:
            return
        profile = BrowserProfilesDB.get(profile_id)
        if not profile:
            return
        flattened = flatten_browser_profile(profile)
        await self.redis.hset(
            browser_profile_key(profile_id),
            mapping={
                "id": profile_id,
                "name": str(flattened.get("name") or profile_id),
                "platform": str(flattened.get("platform") or ""),
                "type": str(flattened.get("type") or "upload"),
                "config": json.dumps(flattened.get("config") or {}, ensure_ascii=False),
            },
        )
        await self.redis.sadd(BROWSER_PROFILES_ALL_KEY, profile_id)

    async def hydrate_redis_projection(self) -> None:
        if self.redis is None:
            return
        for profile in RenderProfilesDB.list():
            await self.project_render_profile(str(profile["id"]))
        for profile in BrowserProfilesDB.list():
            await self.project_browser_profile(str(profile["id"]))


def backfill_sqlite_from_active_settings(snapshot: dict[str, Any]) -> None:
    render_profiles = snapshot.get("render_profiles") if isinstance(snapshot.get("render_profiles"), dict) else {}
    for profile_id, profile in render_profiles.items():
        if not isinstance(profile, dict):
            continue
        if RenderProfilesDB.get(str(profile_id)) is not None:
            continue
        config = profile.get("config") if isinstance(profile.get("config"), dict) else profile
        RenderProfilesDB.upsert(
            str(profile_id),
            str(profile.get("name") or profile_id),
            dict(config),
            enabled=bool(profile.get("enabled", True)),
        )

    if "shared_tier_configs" in snapshot:
        tiers = snapshot.get("shared_tier_configs") or []
        if tiers:
            SettingsDB.set("shared_tier_configs", tiers)
    publish = snapshot.get("publish") if isinstance(snapshot.get("publish"), dict) else None
    if publish and isinstance(publish.get("channels"), dict):
        SettingsDB.set("publish_channels", publish["channels"])
