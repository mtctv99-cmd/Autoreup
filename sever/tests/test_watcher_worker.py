from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest

from sever.core.contracts import build_job_creation_fields
from sever.core.enums import JobStatus, StageState
from sever.tests.test_blackboard import _FakeRedis
from sever.workers.watcher_worker import WatcherWorker


def _worker(redis: _FakeRedis) -> WatcherWorker:
    worker = WatcherWorker(redis)
    worker._running = False
    return worker


@pytest.fixture(autouse=True)
def _ignore_real_browser_profiles(monkeypatch):
    # Unit tests use synthetic channel ids; do not consult the production DB.
    monkeypatch.setattr(WatcherWorker, "_known_upload_channel_ids", staticmethod(lambda: set()))


def test_watcher_string_command_handlers_are_explicit() -> None:
    assert set(WatcherWorker.string_command_handlers()) == {"SCAN", "DRIP"}


def test_watcher_json_command_handlers_are_explicit() -> None:
    assert set(WatcherWorker.json_command_handlers()) == {"SCAN", "CREATE_JOB", "DRIP"}


def test_watcher_video_item_helpers_parse_json_and_ids() -> None:
    from sever.workers.watcher_worker import (
        decode_watcher_video_item,
        encode_watcher_video_item,
        watcher_video_item_ids,
        watcher_video_item_job_id,
    )

    raw = '{"identity":"BV1:p100","bvid":"BV1","job_id":"job-100","id":"row-100","title":"Tập 100"}'
    item = decode_watcher_video_item(raw)

    assert item["identity"] == "BV1:p100"
    assert watcher_video_item_ids(item) == {"BV1:p100", "BV1", "job-100", "row-100"}
    assert watcher_video_item_job_id(item) == "job-100"
    assert encode_watcher_video_item(item) == raw


def test_watcher_video_item_helpers_preserve_legacy_string_items() -> None:
    from sever.workers.watcher_worker import (
        decode_watcher_video_item,
        encode_watcher_video_item,
        watcher_video_item_ids,
        watcher_video_item_job_id,
    )

    item = decode_watcher_video_item("legacy-job-id")

    assert item == {"id": "legacy-job-id", "job_id": "legacy-job-id", "watcher_status": "queued"}
    assert watcher_video_item_ids(item) == {"legacy-job-id"}
    assert watcher_video_item_job_id(item) == "legacy-job-id"
    assert encode_watcher_video_item(item) == '{"id":"legacy-job-id","job_id":"legacy-job-id","watcher_status":"queued"}'


def test_watcher_create_job_payload_uses_core_contract() -> None:
    fields = build_job_creation_fields(
        source_url="https://example.com/v/1",
        title="Example",
        now="2026-04-24T00:00:00+00:00",
    )

    assert fields["status"] == JobStatus.PENDING.value
    assert fields["source_url"] == "https://example.com/v/1"
    assert fields["video_url"] == "https://example.com/v/1"
    assert fields["title"] == "Example"
    assert fields["created_at"] == "2026-04-24T00:00:00+00:00"
    assert fields["updated_at"] == "2026-04-24T00:00:00+00:00"
    assert fields["metadata_state"] == StageState.PENDING.value
    assert fields["publish_state"] == StageState.PENDING.value


def test_watcher_worker_has_no_legacy_backend_bridge() -> None:
    assert not hasattr(WatcherWorker, "legacy_backend_bridge_boundary")
    assert not hasattr(WatcherWorker, "_legacy_scan_single_source")
    assert not hasattr(WatcherWorker, "_get_watcher_backend")


@pytest.mark.asyncio
async def test_json_scan_command_uses_new_scan_source_not_legacy(monkeypatch) -> None:
    redis = _FakeRedis()
    worker = WatcherWorker(redis)
    calls: list[tuple[str, bool]] = []

    async def fake_scan_source(source_id: str, *, force: bool = False) -> None:
        calls.append((source_id, force))

    monkeypatch.setattr(worker, "_scan_source", fake_scan_source)

    await worker._handle_queue_command(json.dumps({"command": "SCAN", "args": "source-1", "payload": {"force": True}}))

    assert calls == [("source-1", True)]


@pytest.mark.asyncio
async def test_create_job_from_command_carries_series_title_reuse_context() -> None:
    redis = _FakeRedis()
    worker = _worker(redis)

    await worker._create_job_from_command({
        "job_id": "job-1",
        "video_url": "https://example.com/v/1",
        "series_title_reuse": True,
        "series_key": "playlist-1",
    })

    stored = await redis.hgetall("job:job-1")
    assert stored[b"series_title_reuse"] == b"true"
    assert stored[b"series_key"] == b"playlist-1"


@pytest.mark.asyncio
async def test_create_job_from_command_enqueues_job_init_payload() -> None:
    redis = _FakeRedis()
    worker = _worker(redis)

    await worker._create_job_from_command({"job_id": "job-1", "video_url": "https://example.com/v/1"})

    stored = await redis.hgetall("job:job-1")
    queued = [item.decode() for item in await redis.lrange("queue:job_init", 0, -1)]

    assert stored[b"job_id"] == b"job-1"
    assert stored[b"source"] == b"watcher"
    assert stored[b"video_url"] == b"https://example.com/v/1"
    assert stored[b"source_url"] == b"https://example.com/v/1"
    assert stored[b"status"] == JobStatus.PENDING.value.encode()
    assert stored[b"metadata_state"] == StageState.PENDING.value.encode()
    assert stored[b"publish_state"] == StageState.PENDING.value.encode()
    assert stored[b"download_type"] == b"video"
    assert json.loads(queued[0]) == {"job_id": "job-1", "item_id": "job-1"}


@pytest.mark.asyncio
async def test_update_playlist_sends_scan_command_for_existing_source() -> None:
    from sever.services.watcher import WatcherService
    from sever.core.keys import playlist_source_key

    redis = _FakeRedis()
    service = WatcherService(redis)
    await redis.hset(playlist_source_key("playlist-1"), mapping={"id": "playlist-1", "url": "https://example.com/list"})

    updated = await service.update_playlist("playlist-1", {"name": "Updated"})

    commands = [json.loads(item.decode()) for item in await redis.lrange("queue:watcher", 0, -1)]
    assert updated is not None
    assert updated["name"] == "Updated"
    assert commands[-1]["command"] == "SCAN"
    assert commands[-1]["args"] == "playlist-1"


@pytest.mark.asyncio
async def test_add_playlist_defaults_to_first_upload_profile_when_target_channels_empty(monkeypatch) -> None:
    from sever.services.watcher import PlaylistCreateRequest, WatcherService
    from sever.api.services.profiles import ProfileService
    from sever.core.keys import playlist_source_key

    redis = _FakeRedis()
    await ProfileService(redis).save_browser_profile({
        "id": "yt-main",
        "name": "YouTube Main",
        "platform": "youtube",
        "type": "upload",
        "config": {"profile_path": "/profiles/yt-main"},
    })
    service = WatcherService(redis)

    async def fake_resolve_source_context(self, url: str):
        return {"type": "video", "bvid": "BV1s1421o7a1", "is_multi_part": False}

    monkeypatch.setattr(
        "sever.services.bilibili_source_service.BilibiliSourceService.resolve_source_context",
        fake_resolve_source_context,
    )

    source = await service.add_playlist(PlaylistCreateRequest(url="https://www.bilibili.com/video/BV1s1421o7a1/"))

    stored = await redis.hgetall(playlist_source_key(source["id"]))
    assert stored[b"target_channels"] == b'["yt-main"]'


@pytest.mark.asyncio
async def test_add_playlist_reuses_series_source_id_for_episode_urls(monkeypatch) -> None:
    from sever.services.watcher import PlaylistCreateRequest, WatcherService
    from sever.core.keys import playlist_sources_all

    redis = _FakeRedis()
    service = WatcherService(redis)

    async def fake_resolve_source_context(self, url: str):
        return {"type": "playlist", "sid": "12345", "bvid": "BV1", "is_multi_part": False}

    monkeypatch.setattr(
        "sever.services.bilibili_source_service.BilibiliSourceService.resolve_source_context",
        fake_resolve_source_context,
    )

    first = await service.add_playlist(PlaylistCreateRequest(url="https://www.bilibili.com/video/BV1?sid=12345&p=1"))
    second = await service.add_playlist(PlaylistCreateRequest(url="https://www.bilibili.com/video/BV1?sid=12345&p=2"))

    source_ids = await redis.smembers(playlist_sources_all())
    watcher_commands = [json.loads(item.decode()) for item in await redis.lrange("queue:watcher", 0, -1)]
    assert first["id"] == second["id"] == "bili-series-12345"
    assert first["source_type"] == second["source_type"] == "short_film"
    assert source_ids == {b"bili-series-12345"}
    assert [command["args"] for command in watcher_commands] == ["bili-series-12345"]


@pytest.mark.asyncio
async def test_add_playlist_uses_series_source_for_direct_bv_with_series_context(monkeypatch) -> None:
    from sever.services.watcher import PlaylistCreateRequest, WatcherService
    from sever.core.keys import playlist_sources_all

    redis = _FakeRedis()
    service = WatcherService(redis)

    async def fake_resolve_source_context(self, url: str):
        return {"type": "playlist", "sid": "12345", "bvid": "BV1s1421o7a1", "is_multi_part": False}

    monkeypatch.setattr(
        "sever.services.bilibili_source_service.BilibiliSourceService.resolve_source_context",
        fake_resolve_source_context,
    )

    source = await service.add_playlist(PlaylistCreateRequest(url="https://www.bilibili.com/video/BV1s1421o7a1/"))

    source_ids = await redis.smembers(playlist_sources_all())
    assert source["id"] == "bili-series-12345"
    assert source["source_type"] == "short_film"
    assert source_ids == {b"bili-series-12345"}


@pytest.mark.asyncio
async def test_add_playlist_keeps_plain_direct_bv_url_as_single_video_source(monkeypatch) -> None:
    from sever.services.watcher import PlaylistCreateRequest, WatcherService
    from sever.core.keys import playlist_sources_all

    redis = _FakeRedis()
    service = WatcherService(redis)

    async def fake_resolve_source_context(self, url: str):
        return {"type": "video", "bvid": "BV1s1421o7a1", "is_multi_part": False}

    monkeypatch.setattr(
        "sever.services.bilibili_source_service.BilibiliSourceService.resolve_source_context",
        fake_resolve_source_context,
    )

    source = await service.add_playlist(PlaylistCreateRequest(url="https://www.bilibili.com/video/BV1s1421o7a1/"))

    source_ids = await redis.smembers(playlist_sources_all())
    assert source["id"] == "bili-video-BV1s1421o7a1"
    assert source["source_type"] == "playlist"
    assert source_ids == {b"bili-video-BV1s1421o7a1"}


@pytest.mark.asyncio
async def test_add_playlist_stores_anchor_and_canonical_source_url(monkeypatch) -> None:
    from sever.services.watcher import PlaylistCreateRequest, WatcherService
    from sever.core.keys import playlist_source_key

    redis = _FakeRedis()

    async def fake_context(self, url: str) -> dict[str, Any]:
        return {
            "sid": "series-42",
            "bvid": "BV100",
            "url": "https://www.bilibili.com/list/series-42",
            "title": "Series 42",
            "is_multi_part": True,
        }

    monkeypatch.setattr(
        "sever.services.bilibili_source_service.BilibiliSourceService.resolve_source_context",
        fake_context,
    )
    monkeypatch.setattr("sever.services.watcher.get_render_config", AsyncMock(return_value={"tts": {"voice_id": "voice-1"}}))
    monkeypatch.setattr("sever.api.services.profiles.ProfileService.list_browser_profiles", AsyncMock(return_value=[{"id": "upload-1"}]))

    service = WatcherService(redis)
    source = await service.add_playlist(PlaylistCreateRequest(url="https://www.bilibili.com/video/BV100?p=100", profile_id="render-1"))
    stored = await redis.hgetall(playlist_source_key(source["id"]))

    assert source["id"] == "bili-series-series-42"
    assert source["anchor_url"] == "https://www.bilibili.com/video/BV100?p=100"
    assert source["anchor_video_id"] == "BV100"
    assert source["source_url"] == "https://www.bilibili.com/list/series-42"
    assert source["url"] == "https://www.bilibili.com/list/series-42"
    assert stored[b"anchor_url"] == b"https://www.bilibili.com/video/BV100?p=100"


@pytest.mark.asyncio
async def test_create_reup_job_carries_playlist_series_title_reuse_context() -> None:
    from sever.services.watcher import WatcherService
    from sever.core.keys import playlist_source_key

    redis = _FakeRedis()
    service = WatcherService(redis)
    await redis.hset(playlist_source_key("playlist-1"), mapping={
        "options": json.dumps({"series_title_reuse": True}),
    })
    await redis.hset("job:video-1", mapping={"title": "Episode 1"})

    assert await service.create_reup_job("playlist-1", "video-1", ["yt-main"])

    stored = await redis.hgetall("job:video-1")
    queued = [item.decode() for item in await redis.lrange("queue:job_init", 0, -1)]
    assert stored[b"series_title_reuse"] == b"true"
    assert stored[b"series_key"] == b"playlist-1:subtitle:boxblur"
    assert stored[b"download_type"] == b"video"
    assert json.loads(queued[0]) == {"job_id": "video-1", "item_id": "video-1"}


@pytest.mark.asyncio
async def test_create_reup_job_carries_short_film_content_type() -> None:
    from sever.services.watcher import WatcherService
    from sever.core.keys import playlist_source_key

    redis = _FakeRedis()
    service = WatcherService(redis)
    await redis.hset(
        playlist_source_key("short-1"),
        mapping={"source_type": "short_film", "short_film_mode": "true"},
    )
    await redis.hset("job:video-1", mapping={"title": "Episode 1"})

    assert await service.create_reup_job("short-1", "video-1", ["tt-main"])

    stored = await redis.hgetall("job:video-1")
    assert stored[b"download_type"] == b"video"
    assert stored[b"content_type"] == b"short_film"
    assert stored[b"source_type"] == b"short_film"
    assert stored[b"series_key"] == b"short-1:subtitle:keep"


@pytest.mark.asyncio
async def test_create_reup_job_carries_playlist_render_profile_context() -> None:
    from sever.services.watcher import WatcherService
    from sever.core.keys import playlist_source_key

    redis = _FakeRedis()
    service = WatcherService(redis)
    await redis.hset(playlist_source_key("playlist-1"), mapping={"profile_id": "8d1c2057"})
    await redis.hset("job:video-1", mapping={"title": "Episode 1"})

    assert await service.create_reup_job("playlist-1", "video-1", ["yt-main"])

    stored = await redis.hgetall("job:video-1")
    assert stored[b"render_profile_id"] == b"8d1c2057"


@pytest.mark.asyncio
async def test_create_reup_job_carries_voice_and_channel_overrides() -> None:
    from sever.services.watcher import WatcherService
    from sever.core.keys import playlist_source_key

    redis = _FakeRedis()
    service = WatcherService(redis)
    await redis.hset(
        playlist_source_key("playlist-1"),
        mapping={"profile_id": "source-profile", "voice_id": "source-voice", "target_channels": json.dumps(["source-channel"])},
    )
    await redis.hset(
        "job:video-1",
        mapping={"title": "Episode 1", "profile_id": "video-profile", "voice_id": "video-voice", "channel_id": "video-channel"},
    )

    assert await service.create_reup_job("playlist-1", "video-1", [])

    stored = await redis.hgetall("job:video-1")
    assert stored[b"render_profile_id"] == b"video-profile"
    assert stored[b"voice_id"] == b"video-voice"
    assert stored[b"target_channels"] == b'["video-channel"]'


def test_seed_language_stage_states_seeds_non_vi_only() -> None:
    from sever.core.contracts import seed_language_stage_states

    fields: dict[str, str] = {}
    seed_language_stage_states(fields, ["vi"])

    assert fields == {}

    seed_language_stage_states(fields, ["vi", "en", "th"])

    assert fields == {
        "translate_state:en": StageState.PENDING.value,
        "final_concat_state:en": StageState.PENDING.value,
        "publish_state:en": StageState.PENDING.value,
        "translate_state:th": StageState.PENDING.value,
        "final_concat_state:th": StageState.PENDING.value,
        "publish_state:th": StageState.PENDING.value,
    }


@pytest.mark.asyncio
async def test_create_reup_job_seeds_language_suffixed_states_for_non_vi_targets() -> None:
    from sever.services.watcher import WatcherService
    from sever.core.keys import playlist_source_key

    redis = _FakeRedis()
    service = WatcherService(redis)
    await redis.hset(playlist_source_key("playlist-1"), mapping={"id": "playlist-1"})
    await redis.hset(
        "job:video-1",
        mapping={"title": "Episode 1", "target_languages": '["vi", "en"]'},
    )

    assert await service.create_reup_job("playlist-1", "video-1", ["yt-main"])

    stored = await redis.hgetall("job:video-1")
    assert stored[b"translate_state:en"] == b"pending"
    assert stored[b"final_concat_state:en"] == b"pending"
    assert stored[b"publish_state:en"] == b"pending"


@pytest.mark.asyncio
async def test_create_reup_job_vi_only_leaves_no_suffixed_states() -> None:
    from sever.services.watcher import WatcherService
    from sever.core.keys import playlist_source_key

    redis = _FakeRedis()
    service = WatcherService(redis)
    await redis.hset(playlist_source_key("playlist-1"), mapping={"id": "playlist-1"})
    await redis.hset(
        "job:video-1",
        mapping={"title": "Episode 1", "target_languages": '["vi"]'},
    )

    assert await service.create_reup_job("playlist-1", "video-1", ["yt-main"])

    stored = await redis.hgetall("job:video-1")
    assert not [key for key in stored if b"_state:" in key]


@pytest.mark.asyncio
async def test_drip_feed_new_job_seeds_language_suffixed_states(monkeypatch) -> None:
    from sever.core.keys import playlist_source_key, playlist_source_queue_key

    redis = _FakeRedis()
    worker = _worker(redis)
    monkeypatch.setattr(worker, "_resolve_target_languages", AsyncMock(return_value=["vi", "en"]))
    await redis.hset(
        playlist_source_key("playlist-1"),
        mapping={"id": "playlist-1", "render_profile_id": "render-1", "target_channels": json.dumps(["tiktok-main"])},
    )
    await redis.rpush(
        playlist_source_queue_key("playlist-1"),
        json.dumps({
            "bvid": "BV1",
            "url": "https://www.bilibili.com/video/BV1?p=1",
            "title": "Episode 1",
            "identity": "BV1:p1",
            "episode": 1,
        }),
    )

    await worker._drip_feed_source("playlist-1")

    queued = [json.loads(item.decode()) for item in await redis.lrange("queue:job_init", 0, -1)]
    stored = await redis.hgetall(f"job:{queued[0]['job_id']}")
    assert stored[b"target_languages"] == b'["vi", "en"]'
    assert stored[b"translate_state:en"] == StageState.PENDING.value.encode()
    assert stored[b"final_concat_state:en"] == StageState.PENDING.value.encode()
    assert stored[b"publish_state:en"] == StageState.PENDING.value.encode()


@pytest.mark.asyncio
async def test_drip_feed_queued_activation_seeds_language_suffixed_states(monkeypatch) -> None:
    from sever.core.keys import playlist_source_key, playlist_source_queue_key

    redis = _FakeRedis()
    worker = _worker(redis)
    monkeypatch.setattr(worker, "_resolve_target_languages", AsyncMock(return_value=["vi", "en"]))
    await redis.hset(
        playlist_source_key("playlist-1"),
        mapping={"id": "playlist-1", "profile_id": "source-profile", "voice_id": "source-voice", "target_channels": json.dumps(["source-channel"])},
    )
    await redis.hset("job:job-1", mapping={"job_id": "job-1", "status": "queued"})
    await redis.rpush(
        playlist_source_queue_key("playlist-1"),
        json.dumps({
            "bvid": "BV1",
            "url": "https://www.bilibili.com/video/BV1?p=1",
            "title": "Episode 1",
            "identity": "BV1:p1",
            "episode": 1,
            "job_id": "job-1",
            "id": "job-1",
            "status": "queued",
        }),
    )

    await worker._drip_feed_source("playlist-1")

    stored = await redis.hgetall("job:job-1")
    assert stored[b"target_languages"] == b'["vi", "en"]'
    assert stored[b"translate_state:en"] == StageState.PENDING.value.encode()
    assert stored[b"final_concat_state:en"] == StageState.PENDING.value.encode()
    assert stored[b"publish_state:en"] == StageState.PENDING.value.encode()


@pytest.mark.asyncio
async def test_delete_playlist_deletes_jobs_referenced_by_json_queue(monkeypatch) -> None:
    from sever.services.watcher import WatcherService
    from sever.core.keys import playlist_source_key, playlist_source_queue_key, playlist_sources_all

    redis = _FakeRedis()
    service = WatcherService(redis)
    source_id = "source-delete"
    deleted: list[str] = []

    await redis.hset(playlist_source_key(source_id), mapping={"id": source_id, "url": "https://example/source"})
    await redis.sadd(playlist_sources_all(), source_id)
    await redis.rpush(
        playlist_source_queue_key(source_id),
        json.dumps({"identity": "BV1", "job_id": "job-1", "watcher_status": "running"}),
    )

    async def fake_delete_job_payload(redis_client, job_id: str) -> dict[str, Any]:
        deleted.append(job_id)
        return {"deleted": True}

    monkeypatch.setattr("sever.api.services.jobs.delete_job_payload", fake_delete_job_payload)

    assert await service.delete_playlist(source_id) is True
    assert deleted == ["job-1"]


@pytest.mark.asyncio
async def test_reorder_videos_preserves_json_items() -> None:
    from sever.services.watcher import WatcherService
    from sever.core.keys import playlist_source_queue_key

    redis = _FakeRedis()
    service = WatcherService(redis)
    source_id = "source-reorder"
    first = {"identity": "BV1", "title": "One", "watcher_status": "queued"}
    second = {"identity": "BV2", "title": "Two", "watcher_status": "queued"}
    await redis.rpush(playlist_source_queue_key(source_id), json.dumps(first), json.dumps(second))

    assert await service.reorder_videos(source_id, ["BV2", "BV1"]) is True

    items = [json.loads(raw) for raw in await redis.lrange(playlist_source_queue_key(source_id), 0, -1)]
    assert [item["identity"] for item in items] == ["BV2", "BV1"]
    assert items[0]["title"] == "Two"
    assert items[1]["title"] == "One"


@pytest.mark.asyncio
async def test_playlist_videos_include_dripped_pipeline_jobs_in_episode_order() -> None:
    from sever.services.watcher import WatcherService
    from sever.core.keys import playlist_source_queue_key

    redis = _FakeRedis()
    service = WatcherService(redis)
    await redis.hset("job:job-2", mapping={"job_id": "job-2", "source_id": "playlist-1", "episode_number": "2", "title": "Episode 2"})
    await redis.hset("job:job-1", mapping={"job_id": "job-1", "source_id": "playlist-1", "episode_number": "1", "title": "Episode 1"})
    await redis.rpush(playlist_source_queue_key("playlist-1"), json.dumps({"identity": "pending-3", "episode": 3, "title": "Episode 3"}))

    videos = await service.get_playlist_videos("playlist-1")

    assert [video["title"] for video in videos] == ["Episode 1", "Episode 2", "Episode 3"]


@pytest.mark.asyncio
async def test_playlist_videos_ignore_non_hash_job_keys() -> None:
    from sever.services.watcher import WatcherService

    redis = _FakeRedis()
    service = WatcherService(redis)
    await redis.hset("job:job-1", mapping={"job_id": "job-1", "source_id": "playlist-1", "episode_number": "1", "title": "Episode 1"})
    await redis.rpush("job:job-1:audit", "{}")

    videos = await service.get_playlist_videos("playlist-1")

    assert [video["title"] for video in videos] == ["Episode 1"]


@pytest.mark.asyncio
async def test_scan_source_requeues_stale_seen_identity_without_queue_or_job() -> None:
    from sever.core.keys import playlist_source_key, playlist_source_queue_key, playlist_source_seen_key

    redis = _FakeRedis()
    worker = _worker(redis)
    await redis.hset(playlist_source_key("playlist-1"), mapping={"url": "https://example.com/playlist"})
    await redis.sadd(playlist_source_seen_key("playlist-1"), "BV1")
    worker._source_service.discover_videos = AsyncMock(return_value=[{
        "bvid": "BV1",
        "identity": "BV1",
        "url": "https://example.com/video/BV1",
        "title": "Episode 1",
        "episode": 1,
    }])

    await worker._scan_source("playlist-1")

    queued = [json.loads(item.decode()) for item in await redis.lrange(playlist_source_queue_key("playlist-1"), 0, -1)]
    assert [item["identity"] for item in queued] == ["BV1"]


@pytest.mark.asyncio
async def test_anchor_episode_100_does_not_become_first_drip_job(monkeypatch) -> None:
    from sever.core.keys import playlist_source_key, playlist_source_queue_key, playlist_sources_all

    redis = _FakeRedis()
    worker = _worker(redis)
    source_id = "bili-series-series-42"
    await redis.hset(
        playlist_source_key(source_id),
        mapping={
            "id": source_id,
            "url": "https://www.bilibili.com/list/series-42",
            "source_url": "https://www.bilibili.com/list/series-42",
            "anchor_url": "https://www.bilibili.com/video/BV100?p=100",
            "anchor_video_id": "BV100",
            "render_profile_id": "render-1",
            "voice_id": "voice-1",
            "target_channels": json.dumps(["upload-1"]),
        },
    )
    await redis.sadd(playlist_sources_all(), source_id)

    async def fake_discover(url: str) -> list[dict[str, Any]]:
        assert url == "https://www.bilibili.com/list/series-42"
        return [
            {"identity": "BV100:p100", "bvid": "BV100", "url": "https://example/100", "title": "Tập 100", "episode": 100},
            {"identity": "BV001:p1", "bvid": "BV001", "url": "https://example/1", "title": "Tập 1", "episode": 1},
        ]

    monkeypatch.setattr(worker._source_service, "discover_videos", fake_discover)

    await worker._scan_source(source_id)
    await worker._drip_feed_source(source_id, limit=1)

    job_ids = await redis.smembers("jobs:all")
    assert len(job_ids) == 1
    job_id = next(iter(job_ids))
    job_id = job_id.decode() if isinstance(job_id, bytes) else str(job_id)
    job = await worker._blackboard.get_job_fields(job_id)
    queued_items = [json.loads(item.decode()) for item in await redis.lrange(playlist_source_queue_key(source_id), 0, -1)]

    assert [item["identity"] for item in queued_items] == ["BV001:p1", "BV100:p100"]
    assert job["bvid"] == "BV001"
    assert job["video_identity"] == "BV001:p1"
    assert job["episode_number"] == "1"


@pytest.mark.asyncio
async def test_drip_blocks_video_when_target_channels_empty() -> None:
    from sever.core.keys import playlist_source_key, playlist_source_queue_key

    redis = _FakeRedis()
    worker = _worker(redis)
    source_id = "source-no-upload"
    await redis.hset(
        playlist_source_key(source_id),
        mapping={
            "id": source_id,
            "url": "https://example/source",
            "render_profile_id": "render-1",
            "voice_id": "voice-1",
            "target_channels": json.dumps([]),
        },
    )
    await redis.rpush(
        playlist_source_queue_key(source_id),
        json.dumps({
            "identity": "BV1",
            "bvid": "BV1",
            "url": "https://example/BV1",
            "title": "Video 1",
            "episode": 1,
            "watcher_status": "queued",
        }),
    )

    await worker._drip_feed_source(source_id, limit=1)

    assert await redis.smembers("jobs:all") == set()
    queued = json.loads((await redis.lrange(playlist_source_queue_key(source_id), 0, -1))[0])
    assert queued["watcher_status"] == "blocked"
    assert queued["block_reason"] == "missing target_channels"


@pytest.mark.asyncio
async def test_drip_skips_running_items_and_activates_next_queued() -> None:
    from sever.core.keys import playlist_source_key, playlist_source_queue_key

    redis = _FakeRedis()
    worker = _worker(redis)
    source_id = "source-running"
    await redis.hset(
        playlist_source_key(source_id),
        mapping={
            "id": source_id,
            "url": "https://example/source",
            "render_profile_id": "render-1",
            "voice_id": "voice-1",
            "target_channels": json.dumps(["upload-1"]),
        },
    )
    await redis.rpush(
        playlist_source_queue_key(source_id),
        json.dumps({"identity": "BV1", "bvid": "BV1", "url": "https://example/1", "title": "Running", "episode": 1, "watcher_status": "running", "job_id": "job-existing"}),
        json.dumps({"identity": "BV2", "bvid": "BV2", "url": "https://example/2", "title": "Queued", "episode": 2, "watcher_status": "queued"}),
    )

    await worker._drip_feed_source(source_id, limit=1)

    job_ids = {item.decode() if isinstance(item, bytes) else str(item) for item in await redis.smembers("jobs:all")}
    assert len(job_ids) == 1
    job = await worker._blackboard.get_job_fields(next(iter(job_ids)))
    assert job["bvid"] == "BV2"


@pytest.mark.asyncio
async def test_drip_feed_source_creates_video_execution_job() -> None:
    from sever.core.keys import playlist_source_key, playlist_source_queue_key

    redis = _FakeRedis()
    worker = _worker(redis)
    await redis.hset(
        playlist_source_key("playlist-1"),
        mapping={"id": "playlist-1", "render_profile_id": "render-1", "target_channels": json.dumps(["upload-1"])},
    )
    await redis.rpush(
        playlist_source_queue_key("playlist-1"),
        json.dumps({
            "bvid": "BV1",
            "url": "https://www.bilibili.com/video/BV1?p=1",
            "title": "Episode 1",
            "identity": "BV1:p1",
            "episode": 1,
        }),
    )

    await worker._drip_feed_source("playlist-1")

    queued = [json.loads(item.decode()) for item in await redis.lrange("queue:job_init", 0, -1)]
    job_id = queued[0]["job_id"]
    stored = await redis.hgetall(f"job:{job_id}")
    assert queued == [{"job_id": job_id, "item_id": job_id}]
    assert stored[b"download_type"] == b"video"
    assert stored[b"source_kind"] == b"watcher"
    assert stored[b"episode_number"] == b"1"


@pytest.mark.asyncio
async def test_short_film_drip_propagates_content_type_and_series_key(monkeypatch) -> None:
    monkeypatch.setattr("sever.config.runtime_settings.get_render_config", AsyncMock(return_value={"workflow": {"mode": "original_vocals"}}))
    from sever.core.keys import playlist_source_key, playlist_source_queue_key

    redis = _FakeRedis()
    worker = _worker(redis)
    await redis.hset(
        playlist_source_key("short-1"),
        mapping={
            "id": "short-1",
            "source_type": "short_film",
            "short_film_mode": "true",
            "render_profile_id": "render-1",
            "target_channels": json.dumps(["upload-1"]),
        },
    )
    await redis.rpush(
        playlist_source_queue_key("short-1"),
        json.dumps({
            "bvid": "BV1",
            "url": "https://www.bilibili.com/video/BV1?p=1",
            "title": "Episode 1",
            "identity": "BV1:p1",
            "episode": 1,
        }),
    )

    await worker._drip_feed_source("short-1")

    queued = [json.loads(item.decode()) for item in await redis.lrange("queue:job_init", 0, -1)]
    job_id = queued[0]["job_id"]
    stored = await redis.hgetall(f"job:{job_id}")
    assert stored[b"download_type"] == b"video"
    assert stored[b"content_type"] == b"short_film"
    assert stored[b"source_type"] == b"short_film"
    assert stored[b"series_key"] == b"short-1:subtitle:keep"
    assert stored[b"workflow_mode"] == b"original_vocals"




@pytest.mark.asyncio
async def test_scan_source_does_not_flush_short_film_queue_all_at_once() -> None:
    from sever.core.keys import playlist_source_key, playlist_source_queue_key, playlist_source_seen_key

    redis = _FakeRedis()
    worker = _worker(redis)
    await redis.hset(
        playlist_source_key("playlist-1"),
        mapping={
            "id": "playlist-1",
            "url": "https://www.bilibili.com/video/BV1?sid=12345",
            "source_type": "short_film",
            "short_film_mode": "true",
        },
    )
    worker._source_service.discover_videos = AsyncMock(return_value=[
        {
            "bvid": "BV1",
            "url": "https://www.bilibili.com/video/BV1?p=1",
            "title": "Episode 1",
            "identity": "BV1:p1",
            "episode": 1,
        },
        {
            "bvid": "BV2",
            "url": "https://www.bilibili.com/video/BV2?p=2",
            "title": "Episode 2",
            "identity": "BV2:p2",
            "episode": 2,
        },
    ])

    await worker._scan_source("playlist-1")

    job_init_items = await redis.lrange("queue:job_init", 0, -1)
    queue_items = [json.loads(item.decode()) for item in await redis.lrange(playlist_source_queue_key("playlist-1"), 0, -1)]
    seen = await redis.smembers(playlist_source_seen_key("playlist-1"))
    assert job_init_items == []
    assert [item["identity"] for item in queue_items] == ["BV1:p1", "BV2:p2"]
    assert seen == {b"BV1:p1", b"BV2:p2"}


@pytest.mark.asyncio
async def test_forced_drip_feed_all_still_limits_playlist_sources_to_one_video() -> None:
    from sever.core.keys import playlist_source_key, playlist_source_queue_key, playlist_sources_all

    redis = _FakeRedis()
    worker = _worker(redis)
    await redis.sadd(playlist_sources_all(), "playlist-1")
    await redis.hset(
        playlist_source_key("playlist-1"),
        mapping={
            "id": "playlist-1",
            "source_type": "playlist",
            "drip_interval": "10800",
            "render_profile_id": "render-1",
            "target_channels": json.dumps(["upload-1"]),
        },
    )
    for episode in range(1, 4):
        await redis.rpush(
            playlist_source_queue_key("playlist-1"),
            json.dumps({
                "bvid": f"BV{episode}",
                "url": f"https://www.bilibili.com/video/BV{episode}?p={episode}",
                "title": f"Episode {episode}",
                "identity": f"BV{episode}:p{episode}",
                "episode": episode,
            }),
        )

    await worker._drip_feed_all(force=True)

    queued = [json.loads(item.decode()) for item in await redis.lrange("queue:job_init", 0, -1)]
    queue_items = [json.loads(item.decode()) for item in await redis.lrange(playlist_source_queue_key("playlist-1"), 0, -1)]
    assert len(queued) == 1
    assert [item.get("watcher_status", "queued") for item in queue_items] == ["running", "queued", "queued"]


@pytest.mark.asyncio
async def test_drip_feed_all_does_not_skip_short_film_sources_when_due() -> None:
    from sever.core.keys import playlist_source_key, playlist_source_queue_key, playlist_sources_all

    redis = _FakeRedis()
    worker = _worker(redis)
    old_drip = (datetime.now(timezone.utc) - timedelta(hours=4)).isoformat()
    await redis.sadd(playlist_sources_all(), "playlist-1")
    await redis.hset(
        playlist_source_key("playlist-1"),
        mapping={
            "id": "playlist-1",
            "source_type": "short_film",
            "short_film_mode": "true",
            "drip_interval": "10800",
            "last_drip_feed": old_drip,
            "render_profile_id": "render-1",
            "target_channels": json.dumps(["upload-1"]),
        },
    )
    await redis.rpush(
        playlist_source_queue_key("playlist-1"),
        json.dumps({
            "bvid": "BV1",
            "url": "https://www.bilibili.com/video/BV1?p=1",
            "title": "Episode 1",
            "identity": "BV1:p1",
            "episode": 1,
        }),
    )

    await worker._drip_feed_all()

    queued = [json.loads(item.decode()) for item in await redis.lrange("queue:job_init", 0, -1)]
    job_id = queued[0]["job_id"]
    stored = await redis.hgetall(f"job:{job_id}")
    assert queued == [{"job_id": job_id, "item_id": job_id}]
    assert stored[b"source_id"] == b"playlist-1"


@pytest.mark.asyncio
async def test_scan_expired_sources_skips_disabled_playlist() -> None:
    from unittest.mock import AsyncMock
    from sever.core.keys import playlist_source_key, playlist_sources_all

    redis = _FakeRedis()
    worker = _worker(redis)
    worker._scan_source = AsyncMock()
    await redis.sadd(playlist_sources_all(), "disabled-src", "ready-src")
    await redis.hset(playlist_source_key("disabled-src"), mapping={"status": "disabled", "url": "https://bilibili.com/video/BV1"})
    await redis.hset(playlist_source_key("ready-src"), mapping={"status": "ready", "url": "https://bilibili.com/video/BV2"})

    await worker._scan_expired_sources()

    worker._scan_source.assert_awaited_once_with("ready-src")


@pytest.mark.asyncio
async def test_drip_feed_source_activates_existing_queued_job_item() -> None:
    from sever.core.keys import playlist_source_key, playlist_source_queue_key

    redis = _FakeRedis()
    worker = _worker(redis)
    await redis.hset(
        playlist_source_key("playlist-1"),
        mapping={"id": "playlist-1", "render_profile_id": "render-1", "target_channels": json.dumps(["upload-1"])},
    )
    await redis.hset("job:job-1", mapping={"job_id": "job-1", "status": "queued"})
    await redis.rpush(
        playlist_source_queue_key("playlist-1"),
        json.dumps({
            "bvid": "BV1",
            "url": "https://www.bilibili.com/video/BV1?p=1",
            "title": "Episode 1",
            "identity": "BV1:p1",
            "episode": 1,
            "job_id": "job-1",
            "id": "job-1",
            "status": "queued",
        }),
    )

    await worker._drip_feed_source("playlist-1")

    queued = [json.loads(item.decode()) for item in await redis.lrange("queue:job_init", 0, -1)]
    stored = await redis.hgetall("job:job-1")
    queue_items = [json.loads(item.decode()) for item in await redis.lrange(playlist_source_queue_key("playlist-1"), 0, -1)]
    assert queued == [{"job_id": "job-1", "item_id": "job-1"}]
    assert stored[b"status"] == b"pending"
    assert queue_items[0]["status"] == "running"


@pytest.mark.asyncio
async def test_drip_feed_source_applies_config_when_activating_existing_queued_job_item() -> None:
    from sever.core.keys import playlist_source_key, playlist_source_queue_key

    redis = _FakeRedis()
    worker = _worker(redis)
    await redis.hset(
        playlist_source_key("playlist-1"),
        mapping={"id": "playlist-1", "profile_id": "source-profile", "voice_id": "source-voice", "target_channels": json.dumps(["source-channel"])},
    )
    await redis.hset("job:job-1", mapping={"job_id": "job-1", "status": "queued"})
    await redis.rpush(
        playlist_source_queue_key("playlist-1"),
        json.dumps({
            "bvid": "BV1",
            "url": "https://www.bilibili.com/video/BV1?p=1",
            "title": "Episode 1",
            "identity": "BV1:p1",
            "episode": 1,
            "job_id": "job-1",
            "id": "job-1",
            "status": "queued",
            "profile_id": "video-profile",
            "voice_id": "video-voice",
            "channel_id": "video-channel",
        }),
    )

    await worker._drip_feed_source("playlist-1")

    stored = await redis.hgetall("job:job-1")
    assert stored[b"render_profile_id"] == b"video-profile"
    assert stored[b"voice_id"] == b"video-voice"
    assert stored[b"target_channels"] == b'["video-channel"]'


@pytest.mark.asyncio
async def test_drip_activates_video_without_render_profile_id() -> None:
    """A video source with target_channels but NO render_profile_id must NOT be blocked.

    Per-channel migration: render_profile_id is optional; channels carry the
    zoom/remove_sub/speed/voice config. The gate only requires target_channels.
    """
    from sever.core.keys import playlist_source_key, playlist_source_queue_key

    redis = _FakeRedis()
    worker = _worker(redis)
    source_id = "source-no-rp"
    await redis.hset(
        playlist_source_key(source_id),
        mapping={
            "id": source_id,
            "url": "https://example/source",
            "target_channels": json.dumps(["upload-1"]),
        },
    )
    await redis.rpush(
        playlist_source_queue_key(source_id),
        json.dumps({"identity": "BV1", "bvid": "BV1", "url": "https://example/BV1", "title": "Video 1", "episode": 1, "watcher_status": "queued"}),
    )

    await worker._drip_feed_source(source_id, limit=1)

    queued = [json.loads(item.decode()) for item in await redis.lrange("queue:job_init", 0, -1)]
    assert len(queued) == 1
    job_id = queued[0]["job_id"]
    stored = await redis.hgetall(f"job:{job_id}")
    assert stored[b"target_channels"] == b'["upload-1"]'
    assert stored.get(b"render_profile_id", b"") == b""
    item = json.loads((await redis.lrange(playlist_source_queue_key(source_id), 0, -1))[0])
    assert item["watcher_status"] == "running"


@pytest.mark.asyncio
async def test_drip_feed_source_copies_source_target_channels() -> None:
    from sever.core.keys import playlist_source_key, playlist_source_queue_key

    redis = _FakeRedis()
    worker = _worker(redis)
    await redis.hset(
        playlist_source_key("playlist-1"),
        mapping={"id": "playlist-1", "render_profile_id": "render-1", "target_channels": json.dumps(["tiktok-main"])},
    )
    await redis.rpush(
        playlist_source_queue_key("playlist-1"),
        json.dumps({
            "bvid": "BV1",
            "url": "https://www.bilibili.com/video/BV1?p=1",
            "title": "Episode 1",
            "identity": "BV1:p1",
            "episode": 1,
        }),
    )

    await worker._drip_feed_source("playlist-1")

    queued = [json.loads(item.decode()) for item in await redis.lrange("queue:job_init", 0, -1)]
    stored = await redis.hgetall(f"job:{queued[0]['job_id']}")
    assert stored[b"target_channels"] == b'["tiktok-main"]'


@pytest.mark.asyncio
async def test_drip_feed_source_copies_source_render_profile_and_voice() -> None:
    from sever.core.keys import playlist_source_key, playlist_source_queue_key

    redis = _FakeRedis()
    worker = _worker(redis)
    await redis.hset(
        playlist_source_key("playlist-1"),
        mapping={"id": "playlist-1", "profile_id": "shorts", "voice_id": "gtts:vi", "target_channels": json.dumps(["upload-1"])},
    )
    await redis.rpush(
        playlist_source_queue_key("playlist-1"),
        json.dumps({
            "bvid": "BV1",
            "url": "https://www.bilibili.com/video/BV1?p=1",
            "title": "Episode 1",
            "identity": "BV1:p1",
            "episode": 1,
        }),
    )

    await worker._drip_feed_source("playlist-1")

    queued = [json.loads(item.decode()) for item in await redis.lrange("queue:job_init", 0, -1)]
    stored = await redis.hgetall(f"job:{queued[0]['job_id']}")
    assert stored[b"render_profile_id"] == b"shorts"
    assert stored[b"voice_id"] == b"gtts:vi"


@pytest.mark.asyncio
async def test_short_film_drip_without_render_profile_uses_defaults() -> None:
    """DB short-film source with target_channels but no render_profile_id must still create a job.

    Per-channel migration: render_profile_id is optional; base config falls back to
    the default render profile so video_config/render_config stay well-formed.
    """
    redis = _FakeRedis()
    worker = _worker(redis)
    queue_key = "source:shortfilm:short-film-1:queue"

    class _FakeState:
        async def mark_watcher_job(self, source_id: str, job_id: str) -> None:
            return None

        async def rewrite_queue(self, key: str, items: list[str]) -> None:
            await redis.delete(key)
            for it in items:
                await redis.rpush(key, it)

    async def _fake_source(source_id: str) -> dict:
        return {
            "id": "short-film-1",
            "url": "https://example/sf",
            "name": "SF",
            "render_profile_id": None,
            "voice_id": None,
            "target_channels": json.dumps(["upload-1"]),
            "status": "queued",
        }

    await redis.rpush(
        queue_key,
        json.dumps({"identity": "BV1:p1", "bvid": "BV1", "url": "https://example/BV1", "title": "E1", "episode": 1, "watcher_status": "queued"}),
    )
    worker._short_film_source = _fake_source
    worker._watcher_state = _FakeState()
    worker._update_short_film_status = AsyncMock()

    await worker._drip_short_film_source("short-film-1", limit=None)

    queued = [json.loads(item.decode()) for item in await redis.lrange("queue:job_init", 0, -1)]
    assert len(queued) == 1
    job_id = queued[0]["job_id"]
    stored = await redis.hgetall(f"job:{job_id}")
    assert stored[b"content_type"] == b"short_film"
    assert stored[b"target_channels"] == b'["upload-1"]'
    assert stored.get(b"render_profile_id", b"") == b""


@pytest.mark.asyncio
async def test_queued_video_config_overrides_source_defaults_when_dripped() -> None:
    from sever.core.keys import playlist_source_key, playlist_source_queue_key
    from sever.services.watcher import WatcherService

    redis = _FakeRedis()
    worker = _worker(redis)
    service = WatcherService(redis)
    await redis.hset(
        playlist_source_key("playlist-1"),
        mapping={
            "id": "playlist-1",
            "profile_id": "source-profile",
            "voice_id": "source-voice",
            "target_channels": json.dumps(["source-channel"]),
        },
    )
    await redis.rpush(
        playlist_source_queue_key("playlist-1"),
        json.dumps({
            "bvid": "BV1",
            "url": "https://www.bilibili.com/video/BV1?p=1",
            "title": "Episode 1",
            "identity": "BV1:p1",
            "episode": 1,
        }),
    )

    assert await service.update_video_config(
        "playlist-1",
        "BV1:p1",
        {"profile_id": "video-profile", "voice_id": "video-voice", "channel_id": "video-channel"},
    )
    queued_items = [json.loads(item.decode()) for item in await redis.lrange(playlist_source_queue_key("playlist-1"), 0, -1)]
    assert queued_items[0]["profile_id"] == "video-profile"
    assert queued_items[0]["voice_id"] == "video-voice"
    assert queued_items[0]["channel_id"] == "video-channel"

    await worker._drip_feed_source("playlist-1")

    queued = [json.loads(item.decode()) for item in await redis.lrange("queue:job_init", 0, -1)]
    stored = await redis.hgetall(f"job:{queued[0]['job_id']}")
    assert stored[b"render_profile_id"] == b"video-profile"
    assert stored[b"voice_id"] == b"video-voice"
    assert stored[b"target_channels"] == b'["video-channel"]'


@pytest.mark.asyncio
async def test_drip_feed_source_keeps_playlist_display_list_stable() -> None:
    from sever.core.keys import playlist_source_key, playlist_source_queue_key

    redis = _FakeRedis()
    worker = _worker(redis)
    await redis.hset(playlist_source_key("playlist-1"), mapping={"id": "playlist-1"})
    await redis.rpush(
        playlist_source_queue_key("playlist-1"),
        json.dumps({
            "bvid": "BV1",
            "url": "https://www.bilibili.com/video/BV1?p=1",
            "title": "Episode 1",
            "identity": "BV1:p1",
            "episode": 1,
        }),
    )

    await worker._drip_feed_source("playlist-1")

    from sever.services.watcher import WatcherService

    videos = await WatcherService(redis).get_playlist_videos("playlist-1")

    assert [video["title"] for video in videos] == ["Episode 1"]
    assert await redis.llen(playlist_source_queue_key("playlist-1")) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("video_id", ["BV1:p1", "BV1"])
async def test_remove_video_from_queue_clears_seen_identity(video_id: str) -> None:
    from sever.core.keys import playlist_source_queue_key, playlist_source_seen_key
    from sever.services.watcher import WatcherService

    redis = _FakeRedis()
    service = WatcherService(redis)
    await redis.rpush(
        playlist_source_queue_key("playlist-1"),
        json.dumps({"identity": "BV1:p1", "bvid": "BV1", "title": "Episode 1"}),
    )
    await redis.sadd(playlist_source_seen_key("playlist-1"), "BV1:p1", "BV1")

    await service.remove_video_from_queue("playlist-1", video_id)

    assert await redis.lrange(playlist_source_queue_key("playlist-1"), 0, -1) == []
    assert await redis.smembers(playlist_source_seen_key("playlist-1")) == set()


@pytest.mark.asyncio
async def test_delete_playlist_removes_scanned_video_jobs() -> None:
    from sever.services.watcher import WatcherService
    from sever.core.keys import playlist_source_key, playlist_source_queue_key, playlist_source_seen_key, playlist_sources_all

    redis = _FakeRedis()
    service = WatcherService(redis)
    await redis.hset(playlist_source_key("playlist-1"), mapping={"name": "Playlist 1"})
    await redis.sadd(playlist_sources_all(), "playlist-1")
    await redis.rpush(playlist_source_queue_key("playlist-1"), "video-1")
    await redis.sadd(playlist_source_seen_key("playlist-1"), "https://example.com/v/1")
    await redis.hset("job:video-1", mapping={"source": "watcher:playlist-1", "video_url": "https://example.com/v/1"})
    await redis.hset("job:video-1:chunk:0", mapping={"status": "done"})
    await redis.rpush("job:video-1:audit", "{}")
    await redis.sadd("jobs:all", "video-1")
    await redis.sadd("jobs:active", "video-1")

    assert await service.delete_playlist("playlist-1")

    assert await redis.hgetall("job:video-1") == {}
    assert await redis.hgetall("job:video-1:chunk:0") == {}
    assert await redis.lrange("job:video-1:audit", 0, -1) == []
    assert await redis.smembers("jobs:all") == set()
    assert await redis.smembers("jobs:active") == set()


@pytest.mark.asyncio
async def test_queue_consumer_dispatches_json_scan_command(monkeypatch) -> None:
    redis = _FakeRedis()
    worker = _worker(redis)
    calls: list[tuple[str, bool]] = []

    async def fake_scan_source(source_id: str, *, force: bool = False) -> None:
        calls.append((source_id, force))

    monkeypatch.setattr(worker, "_scan_source", fake_scan_source)
    await worker._handle_queue_command(json.dumps({"command": "SCAN", "args": "source-1", "payload": {}}))

    assert calls == [("source-1", False)]


@pytest.fixture
def short_film_test_db(tmp_path, monkeypatch):
    from sever.data import db

    monkeypatch.setattr(db, "_DB_PATH", tmp_path / "test.db")
    monkeypatch.setattr(db, "_db_initialized", False)
    monkeypatch.setattr("sever.api.routes.api._validate_source_url", AsyncMock())
    monkeypatch.setattr("sever.config.runtime_settings.get_default_render_config", AsyncMock(return_value={}))
    return db


@pytest.mark.asyncio
async def test_manual_short_film_uses_only_entered_parts_in_order(short_film_test_db):
    import asyncio

    from sever.api.routes.short_films import ShortFilmCreateRequest, create_short_film
    from sever.core.keys import watcher_queue
    from sever.tests.test_publish_worker import _worker as _publish_worker

    redis = _FakeRedis()
    worker = _worker(redis)
    worker._source_service.discover_videos = AsyncMock(side_effect=AssertionError("manual source was scanned"))
    urls = [
        "https://www.bilibili.com/video/BV1yhCezwEBg?p=3",
        "https://www.bilibili.com/video/BV1yhCezwEBg?p=1",
        "https://www.bilibili.com/video/BV1yhCezwEBg?p=2",
    ]
    request = ShortFilmCreateRequest(urls=urls, target_channels=["upload-1"], intro_trim_seconds=3)
    response = await create_short_film(request, redis)
    source_id = response.data["id"]
    assert source_id.startswith("sf-")
    with short_film_test_db.get_db() as conn:
        assert conn.execute("SELECT id FROM short_film_sources").fetchone()["id"] == source_id

    command, = await redis.lrange(watcher_queue(), 0, -1)
    # Periodic drip and command delivery may overlap without duplicating jobs.
    await worker._scan_short_films_all()
    await asyncio.gather(worker._drip_short_films_all(), worker._handle_queue_command(command.decode()))
    await worker._scan_short_film_source(source_id, force=True)
    await worker._drip_short_films_all()
    worker._source_service.discover_videos.assert_not_awaited()

    job_ids = [json.loads(item)["job_id"] for item in await redis.lrange("queue:job_init", 0, -1)]
    jobs = [await worker._blackboard.get_job_fields(jid) for jid in job_ids]
    assert [job["source_url"] for job in jobs] == urls
    assert [job["episode_number"] for job in jobs] == ["1", "2", "3"]
    assert {job["source_id"] for job in jobs} == {source_id}
    assert {job["series_key"] for job in jobs} == {f"{source_id}:subtitle:keep"}
    assert {job["content_type"] for job in jobs} == {"playlist"}  # Publish episodes separately.
    assert {job["download_type"] for job in jobs} == {"video"}
    assert [json.loads(job["target_channels"]) for job in jobs] == [["upload-1"]] * 3
    assert {float(job["intro_trim_seconds"]) for job in jobs} == {3.0}
    assert await redis.zrangebyscore(f"series:{source_id}:subtitle:keep:episodes", "-inf", 2) == [
        jid.encode() for jid in job_ids[:2]
    ]

    publisher = _publish_worker(redis)
    third = await publisher.load_input({"job_id": job_ids[2]})
    assert await publisher._find_unready_earlier_series_episode(third) == (job_ids[0], 1)
    await worker._blackboard.set_job_fields(job_ids[0], {"queued_for_upload": "true"})
    assert await publisher._find_unready_earlier_series_episode(third) == (job_ids[1], 2)

    second_source_id = (await create_short_film(request, redis)).data["id"]
    await worker._drip_short_films_all()
    combined_ids = [json.loads(item)["job_id"] for item in await redis.lrange("queue:job_init", 0, -1)]
    assert len(combined_ids) == len(set(combined_ids)) == 6
    second_jobs = [await worker._blackboard.get_job_fields(jid) for jid in combined_ids[3:]]
    assert {job["source_id"] for job in second_jobs} == {second_source_id}


@pytest.mark.asyncio
async def test_manual_short_film_without_channels_keeps_all_episodes_blocked(short_film_test_db):
    from sever.api.routes.short_films import ShortFilmCreateRequest, create_short_film

    redis = _FakeRedis()
    worker = _worker(redis)
    request = ShortFilmCreateRequest(urls=[
        "https://www.bilibili.com/video/BV1yhCezwEBg?p=2",
        "https://www.bilibili.com/video/BV1yhCezwEBg?p=1",
    ])
    source_id = (await create_short_film(request, redis)).data["id"]
    await worker._drip_short_film_source(source_id, limit=None)
    rows = await redis.lrange(f"source:shortfilm:{source_id}:queue", 0, -1)
    assert [json.loads(row)["watcher_status"] for row in rows] == ["blocked", "blocked"]
    assert await redis.lrange("queue:job_init", 0, -1) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_url, message", [
    ("https://bilibili.com.evil.test/video/BV1yhCezwEBg?p=1", "không hợp lệ"),
    ("https://www.bilibili.com/video/BV1yhCezwEBg?p=0", "không hợp lệ"),
    ("https://www.bilibili.com/video/BV1yhCezwEBg?share_source=copy", "trùng dòng 1"),
])
async def test_manual_short_film_rejects_bad_line_before_creating_source(short_film_test_db, bad_url, message):
    from fastapi import HTTPException
    from sever.api.routes.short_films import ShortFilmCreateRequest, create_short_film
    from sever.core.keys import watcher_queue

    redis = _FakeRedis()
    request = ShortFilmCreateRequest(urls=["https://www.bilibili.com/video/BV1yhCezwEBg?p=1", "", bad_url])
    with pytest.raises(HTTPException) as exc:
        await create_short_film(request, redis)
    assert exc.value.status_code == 422
    assert "Dòng 3" in exc.value.detail and message in exc.value.detail
    with short_film_test_db.get_db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM short_film_sources").fetchone()[0] == 0
    assert await redis.lrange(watcher_queue(), 0, -1) == []


@pytest.mark.asyncio
async def test_short_film_scan_backs_off_bad_source_without_blocking_other_source():
    from sever.services.bilibili_scraper_service import ScraperUnavailableError

    redis = _FakeRedis()
    worker = _worker(redis)
    sources = [{"id": "bad", "url": "https://example.test/bad"}, {"id": "good", "url": "https://example.test/good"}]
    worker._short_film_sources = AsyncMock(return_value=sources)
    worker._short_film_source = AsyncMock(side_effect=lambda sid: next(row for row in sources if row["id"] == sid))
    worker._update_short_film_status = AsyncMock()

    async def discover(url):
        if url.endswith("/bad"):
            raise ScraperUnavailableError("Playlist container not found")
        return []

    worker._source_service.discover_videos = AsyncMock(side_effect=discover)
    await worker._scan_short_films_all()
    await worker._scan_short_films_all()
    assert worker._source_service.discover_videos.await_count == 2
    worker._update_short_film_status.assert_awaited_once_with("good", "empty")


@pytest.mark.asyncio
async def test_scan_source_surfaces_scraper_unavailable() -> None:
    """A broken playlist page must not be recorded as an empty source.

    logs_worker_watcher_1.log:3178 showed 'Could not find playlist container'
    for 99/99 scans, while the watcher still updated last_scan and reported
    'No videos found'.
    """
    from sever.core.keys import playlist_source_key, playlist_source_queue_key
    from sever.services.bilibili_scraper_service import ScraperUnavailableError

    redis = _FakeRedis()
    worker = _worker(redis)
    await redis.hset(playlist_source_key("playlist-1"), mapping={"url": "https://example.com/playlist"})
    worker._source_service.discover_videos = AsyncMock(
        side_effect=ScraperUnavailableError("Playlist container not found")
    )

    await worker._scan_source("playlist-1")

    stored = await redis.hgetall(playlist_source_key("playlist-1"))
    assert stored[b"health"] == b"error"
    assert b"Playlist container not found" in stored[b"last_error"]
    assert b"last_error_at" in stored
    # last_scan must stay untouched so the next cycle retries.
    assert b"last_scan" not in stored
    assert await redis.lrange(playlist_source_queue_key("playlist-1"), 0, -1) == []


@pytest.mark.asyncio
async def test_reconcile_stale_running_item_without_job_hash() -> None:
    from sever.core.keys import playlist_sources_all, playlist_source_key, playlist_source_queue_key

    redis = _FakeRedis()
    worker = _worker(redis)
    source_id = "playlist-stale"
    await redis.sadd(playlist_sources_all(), source_id)
    old = (datetime.now(timezone.utc) - timedelta(hours=25)).isoformat()
    await redis.hset(playlist_source_key(source_id), mapping={"id": source_id})
    await redis.rpush(
        playlist_source_queue_key(source_id),
        json.dumps({"identity": "BVOLD", "bvid": "BVOLD", "title": "Old",
                    "watcher_status": "running", "job_id": "gone-job", "started_at": old}),
        json.dumps({"identity": "BVFRESH", "bvid": "BVFRESH", "title": "Fresh",
                    "watcher_status": "running", "job_id": "live-job", "started_at": datetime.now(timezone.utc).isoformat()}),
    )
    # The fresh item still has a job hash, so it must survive untouched.
    await worker._blackboard.create_job_record("live-job", {"status": "running"})

    await worker._reconcile_stale_running_items()

    raw_items = list(redis._lists[playlist_source_queue_key(source_id)])
    items = [json.loads(raw.decode() if isinstance(raw, bytes) else raw) for raw in raw_items]
    assert len(items) == 2
    assert items[0]["watcher_status"] == "queued" and "job_id" not in items[0]
    assert items[1]["watcher_status"] == "running" and items[1]["job_id"] == "live-job"


@pytest.mark.asyncio
@pytest.mark.parametrize("profile_id", [None, "render-1"])
async def test_command_snapshots_original_voice_default(monkeypatch, profile_id):
    monkeypatch.setattr("sever.config.runtime_settings.get_render_config", AsyncMock(return_value={"workflow": {"mode": "original_vocals"}}))
    redis = _FakeRedis()
    worker = _worker(redis)
    payload = {"job_id": "vocals-job", "video_url": "https://example.com/video"}
    if profile_id:
        payload["render_profile_id"] = profile_id
    await worker._create_job_from_command(payload)
    stored = await redis.hgetall("job:vocals-job")
    assert stored[b"workflow_mode"] == b"original_vocals"


@pytest.fixture(autouse=True)
def _synthetic_policy_targets(monkeypatch):
    from sever.services import subtitle_policy
    async def lookup(channel):
        return {"platform": "youtube" if str(channel).startswith("yt") else "tiktok"}
    monkeypatch.setattr(subtitle_policy, "get_upload_target", lookup)
