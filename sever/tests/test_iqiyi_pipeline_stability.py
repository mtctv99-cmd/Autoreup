from __future__ import annotations

import asyncio
import json
from unittest.mock import AsyncMock

import pytest

from sever.adapters_download import DownloadAdapter
from sever.core.blackboard import BlackboardClient
from sever.core.keys import playlist_source_key, playlist_sources_all
from sever.services.iqiyi_source_service import IqiyiSourceService
from sever.tests.test_blackboard import _FakeRedis
from sever.workers.watcher_worker import WatcherWorker


EPISODES = [
    {"episode": n, "identity": f"iqiyi:album:album:ep:{n}", "tvid": f"tv{n}",
     "page_url": f"https://www.iqiyi.com/v_ep{n}.html", "title": f"Episode {n}", "duration": 10}
    for n in (1, 2)
]


@pytest.mark.asyncio
@pytest.mark.parametrize("url,tvid", [
    ("https://www.iqiyi.com/playShare.html?tvid=tv2", "tv1"),
    ("https://qy.net/short", "tv2"),
])
async def test_metadata_keeps_selected_episode(monkeypatch, url, tvid):
    service = IqiyiSourceService()
    monkeypatch.setattr(service, "get_series", AsyncMock(return_value={
        "album_id": "album", "identity": "iqiyi:album:album", "title": "Series",
        "episodes": EPISODES, "tvid": tvid,
    }))
    info = await service.get_metadata(url)
    assert info["identity"] == EPISODES[1]["identity"]
    assert info["episode"] == 2


@pytest.mark.asyncio
async def test_explicit_missing_identity_never_downloads_first_episode():
    service = IqiyiSourceService()
    service.discover_videos = AsyncMock(return_value=EPISODES)
    with pytest.raises(RuntimeError, match="episode not found"):
        await DownloadAdapter()._iqiyi_episode(service, "https://qy.net/short", "missing")


@pytest.mark.asyncio
async def test_watcher_iqiyi_persists_pending_job_without_download(monkeypatch):
    redis = _FakeRedis()
    worker = WatcherWorker(redis)
    worker._watcher_state.get_source_metadata = AsyncMock(return_value={"source_type": "iqiyi"})
    worker._watcher_state.get_source_queue_items = AsyncMock(return_value=[json.dumps({
        **EPISODES[1], "url": EPISODES[1]["page_url"], "watcher_status": "queued",
    })])
    worker._watcher_state.rewrite_source_queue = AsyncMock()
    worker._watcher_state.update_source_metadata = AsyncMock()
    monkeypatch.setattr(worker, "_effective_video_config", lambda *_args: {})
    monkeypatch.setattr(worker, "_video_config_block_reason", lambda *_args: None)
    monkeypatch.setattr(IqiyiSourceService, "download_episode", AsyncMock(side_effect=AssertionError("watcher must not download")))
    await worker._drip_feed_source("iqiyi:album:album")
    payload = json.loads((await redis.lrange("queue:job_init", 0, -1))[0])
    fields = await BlackboardClient(redis).get_job_fields(payload["job_id"])
    assert fields["video_identity"] == EPISODES[1]["identity"]
    assert fields["episode_number"] == "2"
    assert fields["metadata_state"] == fields["download_state"] == "pending"
    assert fields["platform"] == "iqiyi"


@pytest.mark.asyncio
async def test_one_broken_source_does_not_block_other_sources(monkeypatch):
    redis = _FakeRedis()
    for sid in ("broken", "healthy"):
        await redis.sadd(playlist_sources_all(), sid)
        await redis.hset(playlist_source_key(sid), mapping={"source_type": "playlist"})
    worker = WatcherWorker(redis)
    visited = []

    async def drip(sid, limit):
        visited.append(sid)
        if sid == "broken":
            raise RuntimeError("source error")

    monkeypatch.setattr(worker, "_drip_feed_source", drip)
    await worker._drip_feed_all(force=True)
    assert set(visited) == {"broken", "healthy"}


@pytest.mark.asyncio
async def test_cancelled_download_kills_and_reaps_child(monkeypatch, tmp_path):
    started = asyncio.Event()

    class Process:
        returncode = None
        stdout = stderr = None
        killed = False
        reaped = False

        async def read(self, _size):
            await asyncio.Event().wait()

        async def wait(self):
            started.set()
            if not self.killed:
                await asyncio.Event().wait()
            self.reaped = True
            return -9

        def kill(self):
            self.killed = True
            self.returncode = -9

    child = Process()
    child.stdout = child.stderr = child
    monkeypatch.setattr(asyncio, "create_subprocess_exec", AsyncMock(return_value=child))
    adapter = DownloadAdapter()
    task = asyncio.create_task(adapter._run_ytdlp_with_monitoring(["yt-dlp"], str(tmp_path), 60, 60))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert child.killed and child.reaped
