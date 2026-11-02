from __future__ import annotations

import json
from typing import Any

import redis.asyncio as aioredis

from sever.api.services.profiles import BROWSER_PROFILE_CONFIG_FIELDS, flatten_browser_profile
from sever.core.keys import browser_profile_key as sv2_browser_profile_key
from sever.core.keys import browser_profiles_all_key as sv2_browser_profiles_all_key
from sever.data.db import BrowserProfilesDB, SettingsDB
from sever.services.upload_schedule import apply_default_schedule

BROWSER_PROFILES_ALL_KEY = "browser_profiles:all"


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

    def list_browser_profiles(self, type_filter: str | None = None) -> list[dict[str, Any]]:
        return [flatten_browser_profile(profile) for profile in BrowserProfilesDB.list(type_filter=type_filter)]

    def get_browser_profile_record(self, profile_id: str) -> dict[str, Any] | None:
        profile = BrowserProfilesDB.get(profile_id)
        return flatten_browser_profile(profile) if profile else None

    def save_browser_profile(self, profile: dict[str, Any]) -> None:
        config = dict(profile.get("config", {}) if isinstance(profile.get("config"), dict) else {})
        for key in BROWSER_PROFILE_CONFIG_FIELDS:
            if key in profile and profile[key] is not None:
                config[key] = profile[key]
        BrowserProfilesDB.upsert(
            str(profile["id"]),
            str(profile.get("name") or profile.get("channel_name") or profile["id"]),
            profile.get("platform"),
            profile.get("type") or "upload",
            apply_default_schedule(config) if (profile.get("type") or "upload") == "upload" else config,
        )
        # Keep Redis projection in sync — otherwise rename 3 lần vẫn thấy tên cũ
        # ở worker/browser_controller vì chúng đọc sv2:profiles:browser:*.
        if self.redis is not None:
            try:
                import asyncio

                # Fire-and-forget when called from sync context (crud routes are async
                # but this method is sync); schedule projection if loop running.
                try:
                    loop = asyncio.get_running_loop()
                    loop.create_task(self.project_browser_profile(str(profile["id"])))
                except RuntimeError:
                    # No running loop (tests/sync scripts) — run directly
                    asyncio.run(self.project_browser_profile(str(profile["id"])))
            except Exception:
                pass

    def delete_browser_profile(self, profile_id: str) -> None:
        BrowserProfilesDB.delete(profile_id)
        if self.redis is not None:
            try:
                import asyncio
                async def _cleanup():
                    await self.redis.delete(browser_profile_key(profile_id))
                    await self.redis.srem(BROWSER_PROFILES_ALL_KEY, profile_id)
                    await self.redis.delete(sv2_browser_profile_key(profile_id))
                    await self.redis.srem(sv2_browser_profiles_all_key(), profile_id)
                try:
                    loop = asyncio.get_running_loop()
                    loop.create_task(_cleanup())
                except RuntimeError:
                    asyncio.run(_cleanup())
            except Exception:
                pass

    async def project_browser_profile(self, profile_id: str) -> None:
        if self.redis is None:
            return
        profile = BrowserProfilesDB.get(profile_id)
        if not profile:
            return
        flattened = flatten_browser_profile(profile)
        mapping = {
            "id": profile_id,
            "name": str(flattened.get("name") or profile_id),
            "platform": str(flattened.get("platform") or ""),
            "type": str(flattened.get("type") or "upload"),
            "config": json.dumps(flattened.get("config") or {}, ensure_ascii=False),
        }
        # Legacy key + sv2 projection — workers đọc sv2, web fallback đọc legacy
        await self.redis.hset(browser_profile_key(profile_id), mapping=mapping)
        await self.redis.sadd(BROWSER_PROFILES_ALL_KEY, profile_id)
        await self.redis.hset(sv2_browser_profile_key(profile_id), mapping=mapping)
        await self.redis.sadd(sv2_browser_profiles_all_key(), profile_id)

    async def hydrate_redis_projection(self) -> None:
        if self.redis is None:
            return
        for profile in BrowserProfilesDB.list():
            await self.project_browser_profile(str(profile["id"]))


def backfill_sqlite_from_active_settings(snapshot: dict[str, Any]) -> None:
    if "shared_tier_configs" in snapshot:
        tiers = snapshot.get("shared_tier_configs") or []
        if tiers:
            SettingsDB.set("shared_tier_configs", tiers)
