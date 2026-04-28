from __future__ import annotations

import json

import pytest

from sever.services.admin_config import (
    BROWSER_PROFILES_ALL_KEY,
    RENDER_PROFILES_ALL_KEY,
    AdminConfigService,
    backfill_sqlite_from_active_settings,
    browser_profile_key,
    render_profile_key,
)
from sever.tests.test_blackboard import _FakeRedis


@pytest.mark.asyncio
async def test_admin_config_service_projects_sqlite_profiles_to_redis(monkeypatch: pytest.MonkeyPatch) -> None:
    from sever.data.db import BrowserProfilesDB, RenderProfilesDB

    monkeypatch.setattr(
        RenderProfilesDB,
        "list",
        staticmethod(lambda: [{"id": "shorts", "name": "Shorts", "enabled": True, "config": {"video": {"zoom": 1.3}}}]),
    )
    monkeypatch.setattr(
        RenderProfilesDB,
        "get",
        staticmethod(lambda profile_id: {"id": profile_id, "name": "Shorts", "enabled": True, "config": {"video": {"zoom": 1.3}}}),
    )
    monkeypatch.setattr(
        BrowserProfilesDB,
        "list",
        staticmethod(
            lambda type_filter=None: [
                {
                    "id": "yt-main",
                    "name": "YouTube Main",
                    "platform": "youtube",
                    "type": "upload",
                    "config": {"profile_path": "/profiles/yt-main"},
                }
            ]
        ),
    )
    monkeypatch.setattr(
        BrowserProfilesDB,
        "get",
        staticmethod(
            lambda profile_id: {
                "id": profile_id,
                "name": "YouTube Main",
                "platform": "youtube",
                "type": "upload",
                "config": {"profile_path": "/profiles/yt-main"},
            }
        ),
    )

    redis = _FakeRedis()
    await AdminConfigService(redis).hydrate_redis_projection()

    render_hash = await redis.hgetall(render_profile_key("shorts"))
    browser_hash = await redis.hgetall(browser_profile_key("yt-main"))

    assert {key.decode(): value.decode() for key, value in render_hash.items()} == {
        "id": "shorts",
        "name": "Shorts",
        "enabled": "true",
        "config": json.dumps({"video": {"zoom": 1.3}}, ensure_ascii=False),
    }
    assert {key.decode(): value.decode() for key, value in browser_hash.items()} == {
        "id": "yt-main",
        "name": "YouTube Main",
        "platform": "youtube",
        "type": "upload",
        "config": json.dumps({"profile_path": "/profiles/yt-main"}, ensure_ascii=False),
    }
    assert await redis.smembers(RENDER_PROFILES_ALL_KEY) == {b"shorts"}
    assert await redis.smembers(BROWSER_PROFILES_ALL_KEY) == {b"yt-main"}


def test_backfill_sqlite_from_active_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    from sever.data.db import RenderProfilesDB, SettingsDB

    render_upserts: list[tuple[str, str, dict, bool]] = []
    settings: dict[str, object] = {}

    monkeypatch.setattr(
        RenderProfilesDB,
        "upsert",
        staticmethod(lambda profile_id, name, config, enabled=True: render_upserts.append((profile_id, name, config, enabled))),
    )
    monkeypatch.setattr(SettingsDB, "set", staticmethod(lambda key, value: settings.__setitem__(key, value)))

    backfill_sqlite_from_active_settings(
        {
            "render_profiles": {
                "shorts": {"name": "Shorts", "enabled": False, "config": {"video": {"zoom": 1.25}}}
            },
            "shared_tier_configs": [{"name": "tier", "provider": "custom", "model": "m1"}],
            "publish": {"channels": {"youtube": {"enabled": True}}},
        }
    )

    assert render_upserts == [("shorts", "Shorts", {"video": {"zoom": 1.25}}, False)]
    assert settings == {
        "shared_tier_configs": [{"name": "tier", "provider": "custom", "model": "m1"}],
        "publish_channels": {"youtube": {"enabled": True}},
    }
