"""Watcher integration: reconcile is preserved, provider and identity are stable."""
from __future__ import annotations

import inspect
import socket
import urllib.request
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from sever.tests.test_blackboard import _FakeRedis
from sever.tests.test_iqiyi_source_service import (
    ALBUM_ID,
    ALBUM_LINK,
    LINKS,
    SHORT_LINK,
    VIDEO_LINK,
)
from sever.workers.watcher_worker import (
    WatcherWorker,
    decode_watcher_video_item,
    encode_watcher_video_item,
)
from sever.core.keys import (
    playlist_source_key,
    playlist_source_queue_key,
    playlist_sources_all,
)

SERIES_ID = f"iqiyi:album:{ALBUM_ID}"
EP_ONE = f"iqiyi:album:{ALBUM_ID}:ep:1"
EP_TWO = f"iqiyi:album:{ALBUM_ID}:ep:2"


@pytest.fixture
def stub_iqiyi_discovery(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Answer album discovery from fixtures; reject any real network access."""
    from sever.services.iqiyi_source_service import IqiyiSourceService, episode_identity

    calls: list[str] = []

    async def fake_resolve_album_id(_url: str) -> str:
        calls.append("resolve_album_id")
        return ALBUM_ID

    async def fake_get_series(_url: str) -> dict[str, Any]:
        calls.append("get_series")
        return {
            "title": "fixture series",
            "album_id": ALBUM_ID,
            "identity": SERIES_ID,
            "episodes": [{
                "episode": 1,
                "identity": EP_ONE,
                "tvid": "8938233232180200",
                "page_url": VIDEO_LINK,
            }],
        }

    monkeypatch.setattr(IqiyiSourceService, "resolve_album_id", fake_resolve_album_id)
    monkeypatch.setattr(IqiyiSourceService, "get_series", staticmethod(fake_get_series))
    monkeypatch.setattr(socket, "getaddrinfo", lambda *_a, **_k: pytest.fail("real DNS call"))
    monkeypatch.setattr(urllib.request, "build_opener", lambda *_a, **_k: pytest.fail("real HTTP call"))
    assert episode_identity(ALBUM_ID, 1) == EP_ONE
    return calls


@pytest.mark.asyncio
async def test_watcher_reconcile_still_resets_stale_running_items(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    redis = _FakeRedis()
    await redis.sadd(playlist_sources_all(), SERIES_ID)
    old = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat()
    stale = {
        "identity": EP_ONE, "job_id": "missing-job", "watcher_status": "running",
        "started_at": old,
    }
    live = {
        "identity": EP_TWO, "job_id": "live-job", "watcher_status": "running",
        "started_at": old,
    }
    queued = {"identity": f"{SERIES_ID}:ep:3", "watcher_status": "queued"}
    key = playlist_source_queue_key(SERIES_ID)
    await redis.rpush(key, *[
        encode_watcher_video_item(item) for item in (stale, live, queued)
    ])

    worker = WatcherWorker(redis)

    async def fake_get_job_fields(job_id: str) -> dict[str, str]:
        return {"job_id": job_id} if job_id == "live-job" else {}

    monkeypatch.setattr(worker._blackboard, "get_job_fields", fake_get_job_fields)
    await worker._reconcile_stale_running_items()

    items = [decode_watcher_video_item(raw) for raw in await redis.lrange(key, 0, -1)]
    assert items[0]["watcher_status"] == "queued"
    assert items[0]["identity"] == EP_ONE
    assert "job_id" not in items[0] and "started_at" not in items[0]
    assert items[1]["watcher_status"] == "running"
    assert items[2]["watcher_status"] == "queued"


def test_watcher_reconcile_constants_and_body_survive_provider_factory() -> None:
    from sever.workers import watcher_worker as module

    assert module.STALE_RUNNING_MAX_AGE_SECONDS == 24 * 3600
    assert module.RECONCILE_INTERVAL_SECONDS == 600
    body = inspect.getsource(WatcherWorker._reconcile_stale_running_items)
    assert "RECONCILE_INTERVAL_SECONDS" in body
    assert "STALE_RUNNING_MAX_AGE_SECONDS" in body
    assert "rewrite_source_queue" in body
    assert "watch_status" not in body  # status field name stays watcher_status


def test_watcher_factory_selects_iqiyi_provider_by_link() -> None:
    from sever.services.iqiyi_source_service import IqiyiSourceService

    worker = WatcherWorker(_FakeRedis())
    assert isinstance(worker._source_service_for(SHORT_LINK), IqiyiSourceService)
    assert isinstance(worker._source_service_for(ALBUM_LINK), IqiyiSourceService)
    assert worker._source_service_for("https://www.bilibili.com/video/BV1234567890") is worker._source_service


@pytest.mark.asyncio
async def test_watcher_scan_preserves_iqiyi_episode_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    redis = _FakeRedis()
    await redis.sadd(playlist_sources_all(), SERIES_ID)
    await redis.hset(playlist_source_key(SERIES_ID), mapping={
        "id": SERIES_ID,
        "source_url": ALBUM_LINK,
        "source_type": "iqiyi",
    })
    worker = WatcherWorker(redis)
    calls: list[str] = []

    class _FakeProvider:
        async def discover_videos(self, url: str) -> list[dict[str, Any]]:
            calls.append(url)
            return [
                {"episode": 1, "identity": EP_ONE, "page_url": VIDEO_LINK,
                 "tvid": "8938233232180200", "series_title": "fixture"},
                {"episode": 2, "identity": EP_TWO, "page_url": "https://www.iqiyi.com/v_ep2.html",
                 "tvid": "8938233232180201", "series_title": "fixture"},
            ]

    monkeypatch.setattr(worker, "_source_service_for", lambda _url: _FakeProvider())
    await worker._scan_source(SERIES_ID)

    items = [decode_watcher_video_item(raw) for raw in
             await redis.lrange(playlist_source_queue_key(SERIES_ID), 0, -1)]
    assert calls == [ALBUM_LINK]
    assert [item["identity"] for item in items] == [EP_ONE, EP_TWO]
    assert all("bvid" not in item for item in items)


@pytest.mark.asyncio
async def test_iqiyi_links_resolve_to_one_album_identity_in_watcher(
    stub_iqiyi_discovery: list[str],
) -> None:
    from sever.services.watcher import PlaylistCreateRequest, WatcherService

    service = WatcherService(_FakeRedis())
    ids: set[str] = set()
    for link in LINKS:
        ctx = await service._resolve_source_context(link)
        assert str(ctx.get("album_id")) == ALBUM_ID
        assert service._resolve_id_from_context(link, ctx) == SERIES_ID
        source = await service.add_playlist(PlaylistCreateRequest(
            url=link,
            name="iqiyi fixture",
            profile_id="0",
            target_channels=["yt-main"],
            options={"voice_id": "vi_female_1"},
        ))
        ids.add(source["id"])

    assert ids == {SERIES_ID}
    assert all("8938233232180200" not in item for item in ids)


@pytest.fixture(autouse=True)
def _synthetic_policy_targets(monkeypatch):
    from sever.services import subtitle_policy
    async def lookup(channel):
        return {"platform": "youtube" if str(channel).startswith("yt") else "tiktok"}
    monkeypatch.setattr(subtitle_policy, "get_upload_target", lookup)
