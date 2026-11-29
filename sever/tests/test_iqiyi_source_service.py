"""iQIYI source service: link forms, 70-episode listing, stable identities.

All protocol traffic is faked; no DNS, no HTTP, no browser, no ffmpeg.
"""
from __future__ import annotations

import importlib
import json
import socket
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

import pytest

ALBUM_ID = "5008422740969301"
TVID = "8938233232180200"
ALBUM_LINK = "https://www.iqiyi.com/a_1d6cdmxhid5.html"
SHORT_LINK = "https://qy.net/0dK4EHK-c0?vfrm=pcw_album_auto"
VIDEO_LINK = "https://www.iqiyi.com/v_2fv8yd50rk4.html"
SHARE_LINK = f"http://www.iqiyi.com/playShare.html?tvid={TVID}&shareUser=&p1=2_22_222"
LINKS = (SHORT_LINK, ALBUM_LINK, VIDEO_LINK, SHARE_LINK)
FINAL_URL = f"http://www.iqiyi.com/playShare.html?tvid={TVID}&p1=2_22_222"


def _base_info_payload() -> dict[str, Any]:
    """Ported base_info shape: 70 ordered episodes plus a duplicate frame."""
    nodes: list[dict[str, Any]] = [{
        "album_order": 7,
        "qipu_id": "9999999999999999",
        "page_url": "https://www.iqiyi.com/v_duplicate.html",
        "title": "duplicate frame",
    }]
    for order in range(1, 71):
        nodes.append({
            "album_order": order,
            "qipu_id": str(int(TVID) + order),
            "page_url": f"https://www.iqiyi.com/v_ep{order:03d}.html",
            "title": f"第{order}集",
        })
    return {
        "data": {
            "base_data": {
                "qipu_id": int(ALBUM_ID),
                "title": "荒岛求生，女总裁开局就倒贴",
                "total_episode": 70,
                "album_page_url": ALBUM_LINK,
                "page_url": VIDEO_LINK,
            },
            "template": {"tabs": [{"blocks": nodes}]},
        }
    }


class _FakeResponse:
    def __init__(self, url: str, body: bytes) -> None:
        self.url = url
        self.status = 200
        self.headers = {"content-type": "application/json"}
        self._body = body

    def read(self, _limit: int = -1) -> bytes:
        return self._body

    def json(self) -> dict[str, Any]:
        return json.loads(self._body)

    def __enter__(self) -> "_FakeResponse":
        return self

    def __exit__(self, *_args: Any) -> bool:
        return False

    async def __aenter__(self) -> "_FakeResponse":
        return self

    async def __aexit__(self, *_args: Any) -> bool:
        return False


@pytest.fixture
def fake_iqiyi_network(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Serve the signed base_info from a fixture and redirect every link."""
    payload = _base_info_payload()
    calls: list[str] = []

    def _body_for(url: str) -> bytes:
        if "base_info" in url:
            return json.dumps(payload).encode("utf-8")
        return b""

    def fake_urlopen(request: Any, *_args: Any, **_kwargs: Any) -> _FakeResponse:
        url = request if isinstance(request, str) else getattr(request, "full_url", "")
        calls.append(url)
        return _FakeResponse(FINAL_URL if "base_info" not in url else url, _body_for(url))

    class _FakeOpener:
        def open(self, request: Any, *_args: Any, **_kwargs: Any) -> _FakeResponse:
            return fake_urlopen(request)

    monkeypatch.setattr(socket, "getaddrinfo", lambda *_a, **_k: [
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", "93.184.216.34", (93, 184, 216, 34)),
    ])
    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(urllib.request, "build_opener", lambda *_a, **_k: _FakeOpener())

    module = importlib.import_module("sever.services.iqiyi_source_service")
    service_cls = module.IqiyiSourceService

    async def fake_discover_tvid(url: str) -> str:
        calls.append(f"tvid-probe:{url}")
        return TVID

    monkeypatch.setattr(service_cls, "_discover_tvid", staticmethod(fake_discover_tvid))
    return {"payload": payload, "calls": calls}


def _expected_identities() -> set[str]:
    from sever.services.iqiyi_source_service import episode_identity

    return {episode_identity(ALBUM_ID, order) for order in range(1, 71)}


@pytest.mark.asyncio
async def test_all_iqiyi_link_forms_map_to_the_same_album_id(
    fake_iqiyi_network: dict[str, Any],
) -> None:
    from sever.services.iqiyi_source_service import IqiyiSourceService, detect_source_provider

    service = IqiyiSourceService()
    for link in LINKS:
        assert IqiyiSourceService.is_iqiyi_url(link) is True
        assert detect_source_provider(link) == "iqiyi"
        assert await service.resolve_album_id(link) == ALBUM_ID
        series = await service.get_series(link)
        assert series["album_id"] == ALBUM_ID
        assert series["resolved_url"] == FINAL_URL
        assert series["tvid"] == TVID
        assert series["tvid"] not in series["identity"]


@pytest.mark.asyncio
async def test_list_returns_70_unique_episodes_stable_across_link_forms(
    fake_iqiyi_network: dict[str, Any],
) -> None:
    from sever.services.iqiyi_source_service import (
        IqiyiSourceService,
        album_identity,
        episode_identity,
    )

    service = IqiyiSourceService()
    snapshots: list[set[str]] = []
    for link in LINKS:
        videos = await service.discover_videos(link)
        identities = [str(item["identity"]) for item in videos]

        assert len(videos) == 70
        assert len(set(identities)) == 70
        assert set(identities) == _expected_identities()
        assert [item["episode"] for item in videos] == list(range(1, 71))
        assert len({item["tvid"] for item in videos}) == 70
        assert len({item["page_url"] for item in videos}) == 70
        assert all(item["series_identity"] == album_identity(ALBUM_ID) for item in videos)
        assert all(item["source_provider"] == "iqiyi" for item in videos)
        assert all("bvid" not in item for item in videos)
        snapshots.append(set(identities))

    assert all(snapshot == snapshots[0] for snapshot in snapshots)


@pytest.mark.asyncio
async def test_duplicate_episode_frames_are_collapsed_by_album_order(
    fake_iqiyi_network: dict[str, Any],
) -> None:
    from sever.services.iqiyi_source_service import IqiyiSourceService, episode_identity

    series = IqiyiSourceService._parse_series(fake_iqiyi_network["payload"])
    episode_7 = [item for item in series["episodes"] if item["episode"] == 7]

    assert len(series["episodes"]) == 70
    assert len(episode_7) == 1
    assert episode_7[0]["tvid"] == str(int(TVID) + 7)
    assert episode_7[0]["identity"] == episode_identity(ALBUM_ID, 7)


def test_identity_helpers_use_album_and_episode_not_tvid() -> None:
    from sever.services.iqiyi_source_service import album_identity, episode_identity

    assert album_identity(ALBUM_ID) == f"iqiyi:album:{ALBUM_ID}"
    assert episode_identity(ALBUM_ID, 70) == f"iqiyi:album:{ALBUM_ID}:ep:70"
    assert episode_identity(ALBUM_ID, 1) == f"iqiyi:album:{ALBUM_ID}:ep:1"
    assert TVID not in episode_identity(ALBUM_ID, 1)


def test_service_is_ported_into_repo_without_external_prototype() -> None:
    source = (Path(__file__).resolve().parents[1] / "services" / "iqiyi_source_service.py").read_text(
        encoding="utf-8"
    )

    assert "import iqiyi_tool" not in source
    assert "from iqiyi_tool" not in source
    assert "sys.path" not in source
    assert "iqiyi:album:" in source
    assert "iqiyi:album:{album_id}:ep:{episode}" in source
