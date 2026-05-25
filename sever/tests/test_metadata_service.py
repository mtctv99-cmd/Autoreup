from __future__ import annotations

import pytest

from sever.services.metadata_service import _extract_bvid, _try_bilibili_api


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
