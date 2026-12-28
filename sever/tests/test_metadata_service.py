from __future__ import annotations

import pytest

from sever.services.metadata_service import (
    BilibiliContentBlockedError,
    _extract_bvid,
    _try_bilibili_api,
    _try_bilibili_html,
    _validate_bilibili_info,
)


def test_extract_bvid_from_bilibili_url() -> None:
    assert _extract_bvid("https://www.bilibili.com/video/BV1s1421o7a1/?x=1") == "BV1s1421o7a1"


@pytest.mark.asyncio
async def test_try_bilibili_api_uses_public_view_endpoint(monkeypatch) -> None:
    requested_urls: list[str] = []

    class FakeResponse:
        status = 200

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return None

        async def json(self, content_type=None):
            return {
                "code": 0,
                "data": {
                    "title": "测试标题",
                    "duration": 12,
                    "desc": "desc",
                    "owner": {"name": "owner"},
                    "pic": "https://example.test/cover.jpg",
                },
            }

    class FakeSession:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return None

        def get(self, url, timeout):
            requested_urls.append(url)
            return FakeResponse()

    monkeypatch.setattr("aiohttp.ClientSession", FakeSession)

    result = await _try_bilibili_api("https://www.bilibili.com/video/BV1s1421o7a1/")

    assert result is not None
    assert result.title == "测试标题"
    assert result.video_id == "BV1s1421o7a1"
    assert requested_urls == ["https://api.bilibili.com/x/web-interface/view?bvid=BV1s1421o7a1"]


@pytest.mark.asyncio
async def test_resolve_bilibili_url_follows_b23_short_link(monkeypatch) -> None:
    from types import SimpleNamespace
    from sever.services.metadata_service import resolve_bilibili_url

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return None

        async def head(self, url):
            return SimpleNamespace(url="https://www.bilibili.com/video/BV1HPyczvEpP/?p=2")

    monkeypatch.setattr("httpx.AsyncClient", FakeClient)

    assert await resolve_bilibili_url("https://b23.tv/abc123") == "https://www.bilibili.com/video/BV1HPyczvEpP/?p=2"
    assert await resolve_bilibili_url("https://www.bilibili.com/video/BV1s1421o7a1/") == "https://www.bilibili.com/video/BV1s1421o7a1/"


@pytest.mark.asyncio
async def test_bilibili_html_returns_none_for_unavailable_video(monkeypatch) -> None:
    from types import SimpleNamespace
    from sever.services.metadata_service import _try_bilibili_html

    html = 'window.__INITIAL_STATE__ = {"error":{"code":404,"trueCode":62002,"message":"稿件不可见"},"videoData":{}};'

    class FakeResponse:
        status_code = 200
        text = html

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return None

        async def get(self, url):
            return FakeResponse()

    monkeypatch.setattr("httpx.AsyncClient", FakeClient)

    assert await _try_bilibili_html("https://www.bilibili.com/video/BV149u36MEUP") is None


@pytest.mark.asyncio
async def test_try_bilibili_api_rejects_upower_preview(monkeypatch) -> None:
    class FakeResponse:
        status = 200

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return None

        async def json(self, content_type=None):
            return {
                "code": 0,
                "data": {
                    "title": "预览视频",
                    "duration": 9835,
                    "pages": [{"page": 1, "duration": 9835}],
                    "rights": {"pay": 0},
                    "is_upower_exclusive": True,
                    "is_upower_preview": True,
                },
            }

    class FakeSession:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return None

        def get(self, url, timeout):
            return FakeResponse()

    monkeypatch.setattr("aiohttp.ClientSession", FakeSession)

    with pytest.raises(BilibiliContentBlockedError, match="upower exclusive/preview"):
        await _try_bilibili_api("https://www.bilibili.com/video/BV1CxCXz7Enf")


@pytest.mark.asyncio
async def test_try_bilibili_api_requires_explicit_page_for_multipart(monkeypatch) -> None:
    class FakeResponse:
        status = 200

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return None

        async def json(self, content_type=None):
            return {
                "code": 0,
                "data": {
                    "title": "多P合集",
                    "duration": 14386,
                    "pages": [{"page": 1, "duration": 896}, {"page": 2, "duration": 896}],
                    "rights": {"pay": 0},
                },
            }

    class FakeSession:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return None

        def get(self, url, timeout):
            return FakeResponse()

    monkeypatch.setattr("aiohttp.ClientSession", FakeSession)

    with pytest.raises(BilibiliContentBlockedError, match="multi-part URL requires explicit"):
        await _try_bilibili_api("https://www.bilibili.com/video/BV1KzC7zQEQe")

    result = await _try_bilibili_api("https://www.bilibili.com/video/BV1KzC7zQEQe?p=2")
    assert result is not None
    assert result.duration == 896


def test_validate_bilibili_info_checks_page_range_and_paid_rights() -> None:
    info = {
        "duration": 1000,
        "pages": [{"page": 1, "duration": 500}, {"page": 2, "duration": 500}],
        "rights": {"pay": 0},
    }
    with pytest.raises(BilibiliContentBlockedError, match="out of range"):
        _validate_bilibili_info(info, "https://www.bilibili.com/video/BV1KzC7zQEQe?p=3", "BV1KzC7zQEQe")
    info["rights"] = {"pay": 1}
    with pytest.raises(BilibiliContentBlockedError, match="paid/restricted"):
        _validate_bilibili_info(info, "https://www.bilibili.com/video/BV1KzC7zQEQe?p=1", "BV1KzC7zQEQe")


@pytest.mark.asyncio
async def test_bilibili_html_rejects_upower_preview(monkeypatch) -> None:
    html = (
        'window.__INITIAL_STATE__ = {"videoData":{"title":"预览","duration":9835,'
        '"pages":[{"page":1,"duration":9835}],"rights":{"pay":0},'
        '"is_upower_exclusive":true,"is_upower_preview":true}};'
    )

    class FakeResponse:
        status_code = 200
        text = html

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return None

        async def get(self, url):
            return FakeResponse()

    monkeypatch.setattr("httpx.AsyncClient", FakeClient)

    with pytest.raises(BilibiliContentBlockedError, match="upower exclusive/preview"):
        await _try_bilibili_html("https://www.bilibili.com/video/BV1CxCXz7Enf")
