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
@pytest.mark.parametrize("code", [-404, 62002])
async def test_source_html_soft_404_raises_unavailable(monkeypatch: pytest.MonkeyPatch, code: int) -> None:
    import httpx
    from sever.services.bilibili_scraper_service import ScraperUnavailableError

    class _FakeResp:
        text = f'<script>window.__INITIAL_STATE__={{"error":{{"code":404,"trueCode":{code}}}}};</script>'

    class _FakeClient:
        def __init__(self, *a, **kw): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return None
        async def get(self, url): return _FakeResp()

    monkeypatch.setattr(httpx, "AsyncClient", _FakeClient)
    service = BilibiliSourceService()
    service._bili_service = _BilibiliService()
    with pytest.raises(ScraperUnavailableError, match=str(code)):
        await service.get_videos_from_html("https://www.bilibili.com/video/BV11TUuzuEaE")


def test_browser_scraper_propagates_missing_playlist_as_unavailable(monkeypatch):
    from unittest.mock import Mock
    from sever.services.bilibili_scraper_service import BilibiliScraperService, ScraperUnavailableError

    scraper = BilibiliScraperService()
    scraper.page = Mock()
    scraper.page.run_js.return_value = None
    scraper.page.ele.return_value = None
    monkeypatch.setattr(scraper, "_init_browser", lambda: None)
    monkeypatch.setattr("sever.services.bilibili_scraper_service.time.sleep", lambda _: None)
    with pytest.raises(ScraperUnavailableError, match="Playlist container not found"):
        scraper.get_playlist_videos("https://www.bilibili.com/video/BV1234567890")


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
