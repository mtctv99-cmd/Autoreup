"""Tests for channel display-name auto-discovery (browser_profile_sessions)."""
from __future__ import annotations

import asyncio

import pytest

from sever.services.browser_profile_sessions import (
    _clean_channel_name,
    _parse_tiktok_profile_title,
    _persist_channel_display_name,
)


def test_clean_name_strips_suffixes():
    assert _clean_channel_name("Tutiên Truyện - YouTube") == "Tutiên Truyện"
    assert _clean_channel_name("Maika Studio | TikTok") == "Maika Studio"
    assert _clean_channel_name("Maika Studio ｜ TikTok") == "Maika Studio"
    assert _clean_channel_name("MTC | Facebook") == "MTC"


def test_clean_name_collapses_whitespace_and_rejects_generic():
    assert _clean_channel_name("  A   B  ") == "A B"
    assert _clean_channel_name("") is None
    assert _clean_channel_name(None) is None
    assert _clean_channel_name("YouTube") is None
    assert _clean_channel_name("youtube") is None
    assert _clean_channel_name("TikTok") is None
    assert _clean_channel_name("x" * 101) is None


def test_parse_tiktok_profile_title():
    assert _parse_tiktok_profile_title("Tu Tiên (@maika1) ｜ TikTok") == "Tu Tiên"
    assert _parse_tiktok_profile_title("Tu Tiên (@maika1) | TikTok") == "Tu Tiên"
    assert _parse_tiktok_profile_title("Just browsing | TikTok") is None
    assert _parse_tiktok_profile_title(None) is None


def test_persist_skips_facebook_page_profiles(monkeypatch):
    from sever.data.db import BrowserProfilesDB

    monkeypatch.setattr(
        BrowserProfilesDB,
        "get",
        staticmethod(lambda pid: {"id": pid, "name": "MTC Thuyết Minh.", "config": {"facebook_role": "page", "parent_profile_id": "a554fc34"}}),
    )
    called = {"update": False}

    def fail_update(*a, **kw):
        called["update"] = True

    monkeypatch.setattr(BrowserProfilesDB, "update", staticmethod(fail_update))

    result = asyncio.run(_persist_channel_display_name("61557356608885", "facebook", "Nguyễn Văn A"))
    assert result is False
    assert called["update"] is False


def test_persist_respects_manual_rename(monkeypatch):
    from sever.data.db import BrowserProfilesDB

    monkeypatch.setattr(
        BrowserProfilesDB,
        "get",
        staticmethod(lambda pid: {"id": pid, "name": "Tên tôi tự sửa", "config": {"display_name": "Tên Kênh Gốc"}}),
    )
    monkeypatch.setattr(BrowserProfilesDB, "update", staticmethod(lambda *a, **kw: pytest.fail("update must not fire")))

    result = asyncio.run(_persist_channel_display_name("abc123", "youtube", "Tên Kênh Gốc"))
    assert result is False


def test_persist_renames_profile(monkeypatch):
    from sever.data.db import BrowserProfilesDB

    saved = {}

    monkeypatch.setattr(
        BrowserProfilesDB,
        "get",
        staticmethod(lambda pid: {"id": pid, "name": "tên nhập tay", "config": {"platform": "youtube"}}),
    )

    def fake_update(pid, name=None, config=None):
        saved["pid"] = pid
        saved["name"] = name
        saved["config"] = config

    monkeypatch.setattr(BrowserProfilesDB, "update", staticmethod(fake_update))

    async def fake_projection(profile_id):
        saved["projected"] = profile_id

    import sever.services.browser_profile_sessions as mod

    monkeypatch.setattr(mod, "_sync_browser_profile_projection", fake_projection)

    result = asyncio.run(_persist_channel_display_name("abc123", "youtube", "Tutiên Truyện"))
    assert result is True
    assert saved["pid"] == "abc123"
    assert saved["name"] == "Tutiên Truyện"
    assert saved["config"]["display_name"] == "Tutiên Truyện"
    assert "display_name_updated_at" in saved["config"]
    assert saved["projected"] == "abc123"


def test_persist_noop_when_name_already_correct(monkeypatch):
    """Same name in DB and config → still refreshes config timestamp, no rename log path."""
    from sever.data.db import BrowserProfilesDB

    monkeypatch.setattr(
        BrowserProfilesDB,
        "get",
        staticmethod(lambda pid: {"id": pid, "name": "Kênh", "config": {"display_name": "Kênh"}}),
    )
    saved = {}

    def fake_update(pid, name=None, config=None):
        saved["name"] = name
        saved["config"] = config

    monkeypatch.setattr(BrowserProfilesDB, "update", staticmethod(fake_update))

    async def fake_projection(profile_id):
        saved["projected"] = profile_id

    import sever.services.browser_profile_sessions as mod

    monkeypatch.setattr(mod, "_sync_browser_profile_projection", fake_projection)

    result = asyncio.run(_persist_channel_display_name("abc123", "youtube", "Kênh"))
    assert result is True
    assert saved["name"] == "Kênh"
