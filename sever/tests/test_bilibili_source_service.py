from __future__ import annotations

import pytest

from sever.services.bilibili_source_service import BilibiliSourceService


class _BilibiliService:
    def __init__(self) -> None:
        self.min_tiers: list[str] = []

    async def get_account_for_task(self, min_tier: str = "guest"):
        self.min_tiers.append(min_tier)
        return None


@pytest.mark.asyncio
async def test_source_html_fetch_uses_runtime_bilibili_scan_tier(monkeypatch: pytest.MonkeyPatch) -> None:
    service = BilibiliSourceService()
    service._bili_service = _BilibiliService()
    monkeypatch.setenv(
        "SEVER_SETTINGS_JSON",
        '{"workers":{"BILIBILI_TIER_CONFIG":{"source_scan":"member"}}}',
    )

    videos = await service.get_videos_from_html("https://www.bilibili.com/video/BV1234567890")

    assert videos == []
    assert service._bili_service.min_tiers == ["member"]


@pytest.mark.asyncio
async def test_discover_videos_expands_direct_bv_when_html_has_series_context(monkeypatch: pytest.MonkeyPatch) -> None:
    service = BilibiliSourceService()
    expected = [
        {"bvid": "BV1111111111", "title": "Episode 1", "url": "https://www.bilibili.com/video/BV1111111111", "episode": 1, "identity": "BV1111111111"},
        {"bvid": "BV1s1421o7a1", "title": "Episode 3", "url": "https://www.bilibili.com/video/BV1s1421o7a1", "episode": 3, "identity": "BV1s1421o7a1"},
    ]

    async def fake_get_videos_from_html(url: str):
        return expected

    monkeypatch.setattr(service, "get_videos_from_html", fake_get_videos_from_html)

    videos = await service.discover_videos("https://www.bilibili.com/video/BV1s1421o7a1/")

    assert videos == expected


@pytest.mark.asyncio
async def test_discover_videos_expands_explicit_series_url(monkeypatch: pytest.MonkeyPatch) -> None:
    service = BilibiliSourceService()
    expected = [
        {"bvid": "BV1111111111", "title": "Episode 1", "url": "https://www.bilibili.com/video/BV1111111111", "episode": 1, "identity": "BV1111111111"},
        {"bvid": "BV1s1421o7a1", "title": "Episode 3", "url": "https://www.bilibili.com/video/BV1s1421o7a1", "episode": 3, "identity": "BV1s1421o7a1"},
    ]

    async def fake_get_videos_from_html(url: str):
        return expected

    monkeypatch.setattr(service, "get_videos_from_html", fake_get_videos_from_html)

    videos = await service.discover_videos("https://www.bilibili.com/video/BV1s1421o7a1/?sid=12345")

    assert videos == expected
