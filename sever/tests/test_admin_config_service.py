from __future__ import annotations

import json

import pytest

from sever.api.services import settings as settings_service
from sever.data.db import ProvidersDB, SettingsDB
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
    from sever.data.db import RenderProfilesDB

    render_upserts: list[tuple[str, str, dict, bool]] = []
    settings: dict[str, object] = {}

    monkeypatch.setattr(
        RenderProfilesDB,
        "get",
        staticmethod(lambda profile_id: None),
    )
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


def test_activate_settings_payload_persists_empty_shared_tiers(monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace

    from sever.data.db import RenderProfilesDB

    captured = {}

    def fake_activate_config(config_class, snapshot, *, source, actor, reason):
        return SimpleNamespace(
            version_id="v-clear",
            activated_at="2026-06-13T00:00:00Z",
            config_class=config_class,
            source=source,
            schema_version=1,
            checksum="checksum",
            actor=actor,
            reason=reason,
            snapshot=snapshot,
        )

    def fake_set(key, value):
        captured[key] = value

    monkeypatch.setattr(settings_service, "activate_config", fake_activate_config)
    monkeypatch.setattr(settings_service.SettingsDB, "set", fake_set)
    monkeypatch.setattr(settings_service.SettingsDB, "get", staticmethod(lambda key: None))
    monkeypatch.setattr(settings_service.SettingsDB, "hydrated_shared_tier_configs", staticmethod(lambda: []))
    monkeypatch.setattr(settings_service.ProvidersDB, "list", staticmethod(lambda: []))
    monkeypatch.setattr(RenderProfilesDB, "list", staticmethod(lambda: []))

    payload = settings_service.activate_settings_payload(
        {"workers": {"SHARED_TIER_CONFIGS": []}},
        actor="admin_ui",
        reason="clear shared tier configs",
    )

    assert payload["version"]["version_id"] == "v-clear"
    assert captured["shared_tier_configs"] == []


def test_shared_tiers_hydrate_provider_connection_fields(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        ProvidersDB,
        "get",
        staticmethod(
            lambda provider_id: {
                "id": provider_id,
                "name": "9router",
                "provider_type": "openai_compatible",
                "base_url": "http://localhost:20128/v1",
                "api_key": "secret",
            }
        ),
    )
    monkeypatch.setattr(
        SettingsDB,
        "get",
        staticmethod(
            lambda key: [
                {
                    "name": "tier",
                    "provider": "proxyapi",
                    "provider_id": 1,
                    "model": "cx/gpt-5.5",
                }
            ]
            if key == "shared_tier_configs"
            else None
        ),
    )

    tiers = settings_service.hydrated_shared_tier_configs()

    assert tiers == [
        {
            "name": "tier",
            "provider": "proxyapi",
            "provider_id": 1,
            "provider_name": "9router",
            "model": "cx/gpt-5.5",
            "base_url": "http://localhost:20128/v1",
            "api_key": "secret",
        }
    ]


def test_shared_tiers_replace_masked_connection_fields(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        ProvidersDB,
        "get",
        staticmethod(
            lambda provider_id: {
                "id": provider_id,
                "name": "9router",
                "provider_type": "openai_compatible",
                "base_url": "http://localhost:20128/v1",
                "api_key": "secret",
            }
        ),
    )
    monkeypatch.setattr(
        SettingsDB,
        "get",
        staticmethod(
            lambda key: [
                {
                    "name": "tier",
                    "provider": "proxyapi",
                    "provider_id": 1,
                    "provider_name": "9router",
                    "model": "cx/gpt-5.5",
                    "base_url": "",
                    "api_key": "********",
                }
            ]
            if key == "shared_tier_configs"
            else None
        ),
    )

    tiers = settings_service.hydrated_shared_tier_configs()

    assert tiers[0]["base_url"] == "http://localhost:20128/v1"
    assert tiers[0]["api_key"] == "secret"
