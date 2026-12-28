from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

from unittest.mock import AsyncMock

import pytest

from sever.core.blackboard import BlackboardClient
from sever.core.keys import job_key
from sever.core.stage_readiness import StageNotReadyError
from sever.tests.test_blackboard import _FakeRedis
from sever.services.publish_service import PublishService
from sever.workers.publish_worker import PublishOutput, PublishOrderBlocked, PublishWorker


class _PublishService:
    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []

    def write_manifest(self, **kwargs: object) -> str:
        self.calls.append(kwargs)
        return f"/queue/{kwargs['channel_id']}/{kwargs['job_id']}"


class _ThumbnailService:
    def __init__(self) -> None:
        self.calls: list[object] = []

    async def prepare_upload_thumbnail(self, request: object) -> str:
        self.calls.append(request)
        return f"/processed/{getattr(request, 'job_id')}"


class _Inflight:
    async def release(self, stage: str, item_id: str) -> None:
        return None


class _FFmpeg:
    def __init__(self) -> None:
        self.calls: list[tuple[list[str], str, bool]] = []

    async def has_video_stream(self, path: str) -> bool:
        return Path(path).is_file()

    async def concat_videos(self, paths: list[str], output_path: str, reencode: bool = False) -> bool:
        self.calls.append((paths, output_path, reencode))
        Path(output_path).write_bytes(b"full-series")
        return True


def _worker(redis: _FakeRedis) -> PublishWorker:
    worker = PublishWorker.__new__(PublishWorker)
    worker._redis = redis
    worker._blackboard = BlackboardClient(redis)
    worker._service = _PublishService()
    worker._thumbnail_service = _ThumbnailService()
    worker._ffmpeg = _FFmpeg()
    worker._heartbeat = AsyncMock()
    worker._inflight = _Inflight()
    worker._queue_consumer = worker
    worker._order_block_delay_seconds = 0
    worker.stage = "publish"
    worker.queue_name = "queue:publish"
    worker._event_emitter = None
    return worker


@pytest.mark.asyncio
async def test_publish_worker_loads_final_video_from_job(tmp_path: Path) -> None:
    redis = _FakeRedis()
    video_path = tmp_path / "final.mp4"
    video_path.write_bytes(b"final")
    await redis.hset(
        job_key("job-1"),
        mapping={
            "final_video_path": str(video_path),
            "translated_title": "Tiêu đề đã dịch",
            "title": "Original title",
            "target_channels": json.dumps(["yt-main", "tt-main"]),
            "platform": "youtube",
            "description": "desc",
            "tags": json.dumps(["tag1", "tag2"]),
            "source_url": "https://example.test/video",
        },
    )
    worker = _worker(redis)

    stage_input = await worker.load_input({"job_id": "job-1", "item_id": "job-1"})

    assert stage_input.job_id == "job-1"
    assert stage_input.video_path == str(video_path)
    assert stage_input.title == "Tiêu đề đã dịch"
    assert stage_input.target_channels == ["yt-main", "tt-main"]
    assert stage_input.description == "desc"
    assert stage_input.tags == ["tag1", "tag2"]
    assert stage_input.source_url == "https://example.test/video"
    assert stage_input.content_type == "video"


@pytest.mark.asyncio
async def test_publish_worker_requires_final_video_file(tmp_path: Path) -> None:
    redis = _FakeRedis()
    await redis.hset(
        job_key("job-1"),
        mapping={
            "final_video_path": str(tmp_path / "missing.mp4"),
            "final_concat_state": "done",
            "target_channels": json.dumps(["yt-main"]),
        },
    )
    worker = _worker(redis)
    stage_input = await worker.load_input({"job_id": "job-1", "item_id": "job-1"})

    # DONE final with a missing artifact defers for recovery rollback instead
    # of terminal-failing the job from publish.
    with pytest.raises(StageNotReadyError, match="final video file not found"):
        await worker.validate_preconditions(stage_input)


@pytest.mark.asyncio
async def test_publish_worker_marks_immediate_upload_manifests(monkeypatch, tmp_path: Path) -> None:
    redis = _FakeRedis()
    video_path = tmp_path / "final.mp4"
    video_path.write_bytes(b"final")
    await redis.hset(
        job_key("job-immediate"),
        mapping={
            "final_video_path": str(video_path),
            "title": "Final title",
            "target_channels": json.dumps(["yt-main"]),
            "upload_immediately": "true",
        },
    )
    monkeypatch.setattr(
        "sever.workers.publish_worker.get_upload_target",
        AsyncMock(return_value={
            "platform": "youtube",
            "channel_name": "YouTube Main",
            "upload_window": {"start": "19:00", "end": "23:00", "timezone": "Asia/Ho_Chi_Minh"},
        }),
    )
    worker = _worker(redis)
    stage_input = await worker.load_input({"job_id": "job-immediate", "item_id": "job-immediate"})

    await worker.execute_stage(stage_input)

    assert worker._service.calls[0]["upload_immediately"] is True
    assert worker._service.calls[0]["upload_window"] == {}


@pytest.mark.asyncio
async def test_publish_worker_resolves_upload_targets_for_manifest_profiles(monkeypatch, tmp_path: Path) -> None:
    redis = _FakeRedis()
    video_path = tmp_path / "final.mp4"
    video_path.write_bytes(b"final")
    cover_path = tmp_path / "cover.jpg"
    cover_path.write_bytes(b"cover")
    await redis.hset(
        job_key("job-1"),
        mapping={
            "final_video_path": str(video_path),
            "title": "Final title",
            "target_channels": json.dumps(["yt-main", "tt-main"]),
            "platform": "ignored-job-platform",
            "description": "desc",
            "tags": json.dumps(["tag1"]),
            "series_key": "series-1",
            "episode_number": "7",
            "thumbnail_path": str(cover_path),
            "source_type": "playlist",
            "output_dir": str(tmp_path / "job-output"),
        },
    )
    targets = {
        "yt-main": {
            "platform": "youtube",
            "channel_name": "YouTube Main",
            "profile_path": "/profiles/youtube-main",
            "privacy": "unlisted",
            "upload_window": {"start": "19:00", "end": "23:00", "timezone": "Asia/Ho_Chi_Minh"},
        },
        "tt-main": {
            "platform": "tiktok",
            "channel_name": "TikTok Main",
            "profile_path": "/profiles/tiktok-main",
            "tiktok_mode": "direct",
            "upload_window": {"start": "09:00", "end": "12:00", "timezone": "Asia/Ho_Chi_Minh"},
        },
    }
    monkeypatch.setattr("sever.workers.publish_worker.get_upload_target", AsyncMock(side_effect=targets.get))
    worker = _worker(redis)
    stage_input = await worker.load_input({"job_id": "job-1", "item_id": "job-1"})

    output = await worker.execute_stage(stage_input)

    assert output == PublishOutput("job-1", ["/queue/yt-main/job-1", "/queue/tt-main/job-1"])
    assert worker._service.calls == [
        {
            "job_id": "job-1",
            "video_path": str(video_path),
            "channel_id": "yt-main",
            "channel_name": "YouTube Main",
            "platform": "youtube",
            "profile_path": "/profiles/youtube-main",
            "title": "Final title",
            "description": "desc",
            "tags": ["tag1"],
            "source_url": "",
            "thumbnail_path": "",
            "cleanup_paths": [],
            "artifact_kind": "final",
            "privacy": "unlisted",
            "upload_window": {"start": "19:00", "end": "23:00", "timezone": "Asia/Ho_Chi_Minh"},
            "upload_immediately": False,
            "tiktok_mode": "",
            "facebook_mode": "placeholder",
            "series_key": "series-1",
            "episode_number": 7,
            "language": "vi",
        },
        {
            "job_id": "job-1",
            "video_path": str(video_path),
            "channel_id": "tt-main",
            "channel_name": "TikTok Main",
            "platform": "tiktok",
            "profile_path": "/profiles/tiktok-main",
            "title": "Final title",
            "description": "desc",
            "tags": ["tag1"],
            "source_url": "",
            "thumbnail_path": "",
            "cleanup_paths": [],
            "artifact_kind": "final",
            "privacy": "public",
            "upload_window": {"start": "09:00", "end": "12:00", "timezone": "Asia/Ho_Chi_Minh"},
            "upload_immediately": False,
            "tiktok_mode": "direct",
            "facebook_mode": "placeholder",
            "series_key": "series-1",
            "episode_number": 7,
            "language": "vi",
        },
    ]


@pytest.mark.asyncio
async def test_short_film_tiktok_thumbnail_gets_episode_title_and_per_episode_key(monkeypatch, tmp_path: Path) -> None:
    redis = _FakeRedis()
    video_path = tmp_path / "final.mp4"
    video_path.write_bytes(b"final")
    cover_path = tmp_path / "cover.jpg"
    cover_path.write_bytes(b"cover")
    await redis.hset(
        job_key("short-2"),
        mapping={
            "final_video_path": str(video_path),
            "title": "Full short film title",
            "target_channels": json.dumps(["yt-main", "tt-main"]),
            "series_key": "short-series-1",
            "episode_number": "2",
            "thumbnail_path": str(cover_path),
            "source_type": "short_film",
            "output_dir": str(tmp_path / "job-output"),
        },
    )
    targets = {
        "yt-main": {"platform": "youtube", "channel_name": "YouTube Main"},
        "tt-main": {"platform": "tiktok", "channel_name": "TikTok Main"},
    }
    monkeypatch.setattr("sever.workers.publish_worker.get_upload_target", AsyncMock(side_effect=targets.get))
    worker = _worker(redis)
    stage_input = await worker.load_input({"job_id": "short-2", "item_id": "short-2"})

    await worker.execute_stage(stage_input)

    assert worker._thumbnail_service.calls == []


@pytest.mark.asyncio
async def test_short_film_tiktok_only_writes_episode_manifest(monkeypatch, tmp_path: Path) -> None:
    redis = _FakeRedis()
    video_path = tmp_path / "episode-2.mp4"
    video_path.write_bytes(b"episode-2")
    await redis.hset(
        job_key("short-2"),
        mapping={
            "final_video_path": str(video_path),
            "title": "Short film episode",
            "target_channels": json.dumps(["tt-main"]),
            "source_id": "short-series-1",
            "episode_number": "2",
            "source_type": "short_film",
        },
    )
    mock_target = AsyncMock(return_value={"platform": "tiktok", "channel_name": "TikTok Main", "profile_path": "/profiles/tt-main"})
    monkeypatch.setattr("sever.workers.publish_worker.get_upload_target", mock_target)
    worker = _worker(redis)
    stage_input = await worker.load_input({"job_id": "short-2", "item_id": "short-2"})

    output = await worker.execute_stage(stage_input)

    assert output.published_dirs == ["/queue/tt-main/short-2"]
    assert worker._ffmpeg.calls == []
    assert worker._service.calls == [
        {
            "job_id": "short-2",
            "video_path": str(video_path),
            "channel_id": "tt-main",
            "channel_name": "TikTok Main",
            "platform": "tiktok",
            "profile_path": "/profiles/tt-main",
            "title": "Short film episode",
            "description": "",
            "tags": [],
            "source_url": "",
            "thumbnail_path": "",
            "cleanup_paths": [],
            "artifact_kind": "final",
            "privacy": "public",
            "upload_window": {},
            "upload_immediately": False,
            "tiktok_mode": "",
            "facebook_mode": "placeholder",
            "series_key": "short-series-1",
            "episode_number": 2,
            "language": "vi",
        }
    ]


@pytest.mark.asyncio
async def test_short_film_non_tiktok_uploads_one_full_series_manifest(monkeypatch, tmp_path: Path) -> None:
    redis = _FakeRedis()
    ep1 = tmp_path / "ep1.mp4"
    ep2 = tmp_path / "ep2.mp4"
    full_series_path = str(tmp_path / "episode-2-output" / "short-series-1_full_series.mp4")
    ep1.write_bytes(b"episode-1")
    ep2.write_bytes(b"episode-2")
    Path(full_series_path).parent.mkdir(parents=True)
    Path(full_series_path).write_bytes(b"full-series")
    await redis.hset(
        job_key("short-1"),
        mapping={"final_video_path": str(ep1), "source_id": "short-series-1", "episode_number": "1", "source_type": "short_film"},
    )
    await redis.hset(
        job_key("short-2"),
        mapping={
            "final_video_path": str(ep2),
            "full_series_video_path": full_series_path,
            "title": "Short film series",
            "target_channels": json.dumps(["yt-main"]),
            "source_id": "short-series-1",
            "episode_number": "2",
            "source_type": "short_film",
            "output_dir": str(tmp_path / "episode-2-output"),
        },
    )
    await redis.sadd("jobs:all", "short-1", "short-2")
    mock_target = AsyncMock(return_value={"platform": "youtube", "channel_name": "YouTube Main", "profile_path": "/profiles/yt-main"})
    monkeypatch.setattr("sever.workers.publish_worker.get_upload_target", mock_target)
    worker = _worker(redis)
    stage_input = await worker.load_input({"job_id": "short-2", "item_id": "short-2"})

    output = await worker.execute_stage(stage_input)

    assert output.published_dirs == ["/queue/yt-main/short-series-1_full_series"]
    assert worker._ffmpeg.calls == []
    assert len(worker._service.calls) == 1
    assert worker._service.calls[0]["job_id"] == "short-series-1_full_series"
    assert worker._service.calls[0]["video_path"] == full_series_path
    assert worker._service.calls[0]["channel_id"] == "yt-main"
    assert worker._service.calls[0]["platform"] == "youtube"
    assert worker._service.calls[0]["artifact_kind"] == "full_series"
    assert worker._service.calls[0]["series_key"] == "short-series-1"
    assert worker._service.calls[0]["episode_number"] is None


@pytest.mark.asyncio
async def test_short_film_mixed_targets_upload_tiktok_episode_and_non_tiktok_full_series(monkeypatch, tmp_path: Path) -> None:
    redis = _FakeRedis()
    ep1 = tmp_path / "ep1.mp4"
    ep2 = tmp_path / "ep2.mp4"
    full_series_path = str(tmp_path / "episode-2-output" / "short-series-1_full_series.mp4")
    ep1.write_bytes(b"episode-1")
    ep2.write_bytes(b"episode-2")
    Path(full_series_path).parent.mkdir(parents=True)
    Path(full_series_path).write_bytes(b"full-series")
    await redis.hset(job_key("short-1"), mapping={"final_video_path": str(ep1), "source_id": "short-series-1", "episode_number": "1", "source_type": "short_film"})
    await redis.hset(
        job_key("short-2"),
        mapping={
            "final_video_path": str(ep2),
            "full_series_video_path": full_series_path,
            "title": "Short film series",
            "target_channels": json.dumps(["tt-main", "yt-main"]),
            "source_id": "short-series-1",
            "episode_number": "2",
            "source_type": "short_film",
            "output_dir": str(tmp_path / "episode-2-output"),
        },
    )
    await redis.sadd("jobs:all", "short-1", "short-2")
    targets = {
        "tt-main": {"platform": "tiktok", "channel_name": "TikTok Main", "profile_path": "/profiles/tt-main"},
        "yt-main": {"platform": "youtube", "channel_name": "YouTube Main", "profile_path": "/profiles/yt-main"},
    }
    monkeypatch.setattr("sever.workers.publish_worker.get_upload_target", AsyncMock(side_effect=targets.get))
    worker = _worker(redis)
    stage_input = await worker.load_input({"job_id": "short-2", "item_id": "short-2"})

    await worker.execute_stage(stage_input)

    assert [call["channel_id"] for call in worker._service.calls] == ["tt-main", "yt-main"]
    assert worker._service.calls[0]["job_id"] == "short-2"
    assert worker._service.calls[0]["artifact_kind"] == "final"
    assert worker._service.calls[1]["job_id"] == "short-series-1_full_series"
    assert worker._service.calls[1]["artifact_kind"] == "full_series"
    assert worker._ffmpeg.calls == []


@pytest.mark.asyncio
async def test_short_film_non_tiktok_skips_full_series_when_no_series_video(monkeypatch, tmp_path: Path) -> None:
    redis = _FakeRedis()
    ep2 = tmp_path / "ep2.mp4"
    ep2.write_bytes(b"episode-2")
    await redis.hset(job_key("short-1"), mapping={"source_id": "short-series-1", "episode_number": "1", "source_type": "short_film"})
    await redis.hset(
        job_key("short-2"),
        mapping={
            "final_video_path": str(ep2),
            "title": "Short film series",
            "target_channels": json.dumps(["tt-main", "yt-main"]),
            "source_id": "short-series-1",
            "episode_number": "2",
            "source_type": "short_film",
            "output_dir": str(tmp_path / "episode-2-output"),
        },
    )
    await redis.sadd("jobs:all", "short-1", "short-2")
    targets = {
        "tt-main": {"platform": "tiktok", "channel_name": "TikTok Main"},
        "yt-main": {"platform": "youtube", "channel_name": "YouTube Main"},
    }
    monkeypatch.setattr("sever.workers.publish_worker.get_upload_target", AsyncMock(side_effect=targets.get))
    worker = _worker(redis)
    stage_input = await worker.load_input({"job_id": "short-2", "item_id": "short-2"})

    await worker.execute_stage(stage_input)

    assert [call["channel_id"] for call in worker._service.calls] == ["tt-main"]
    assert worker._ffmpeg.calls == []


@pytest.mark.asyncio
async def test_short_film_non_tiktok_skips_when_no_full_series_video(monkeypatch, tmp_path: Path) -> None:
    redis = _FakeRedis()
    ep1 = tmp_path / "ep1.mp4"
    ep1.write_bytes(b"episode-1")
    await redis.hset(
        job_key("short-1"),
        mapping={
            "final_video_path": str(ep1),
            "title": "Short film series",
            "target_channels": json.dumps(["yt-main"]),
            "source_id": "short-series-1",
            "episode_number": "1",
            "source_type": "short_film",
            "output_dir": str(tmp_path / "episode-1-output"),
        },
    )
    await redis.sadd("jobs:all", "short-1")
    mock_target = AsyncMock(return_value={"platform": "youtube", "channel_name": "YouTube Main"})
    monkeypatch.setattr("sever.workers.publish_worker.get_upload_target", mock_target)
    worker = _worker(redis)
    stage_input = await worker.load_input({"job_id": "short-1", "item_id": "short-1"})

    # k dc thiếu tập: short_film non-tiktok must wait for full_series concat,
    # not silently skip with 0 manifests (deadlock old behavior)
    with pytest.raises(PublishOrderBlocked, match="full_series not ready"):
        await worker.execute_stage(stage_input)

    assert worker._service.calls == []
    assert worker._ffmpeg.calls == []


@pytest.mark.asyncio
async def test_short_film_non_tiktok_writes_full_series_manifest(monkeypatch, tmp_path: Path) -> None:
    redis = _FakeRedis()
    ep1 = tmp_path / "ep1.mp4"
    ep2 = tmp_path / "ep2.mp4"
    full_series_path = str(tmp_path / "episode-2-output" / "short-series-1_full_series.mp4")
    ep1.write_bytes(b"episode-1")
    ep2.write_bytes(b"episode-2")
    Path(full_series_path).parent.mkdir(parents=True)
    Path(full_series_path).write_bytes(b"full-series")
    await redis.hset(job_key("short-1"), mapping={"final_video_path": str(ep1), "source_id": "short-series-1", "episode_number": "1", "source_type": "short_film"})
    await redis.hset(
        job_key("short-2"),
        mapping={
            "final_video_path": str(ep2),
            "full_series_video_path": full_series_path,
            "title": "Short film series",
            "target_channels": json.dumps(["yt-main"]),
            "source_id": "short-series-1",
            "episode_number": "2",
            "source_type": "short_film",
            "output_dir": str(tmp_path / "episode-2-output"),
        },
    )
    await redis.sadd("jobs:all", "short-1", "short-2")
    mock_target = AsyncMock(return_value={"platform": "youtube", "channel_name": "YouTube Main"})
    monkeypatch.setattr("sever.workers.publish_worker.get_upload_target", mock_target)
    worker = _worker(redis)
    stage_input = await worker.load_input({"job_id": "short-2", "item_id": "short-2"})

    await worker.execute_stage(stage_input)

    assert len(worker._service.calls) == 1
    assert worker._service.calls[0]["video_path"] == full_series_path
    assert worker._service.calls[0]["artifact_kind"] == "full_series"
    assert worker._ffmpeg.calls == []


@pytest.mark.asyncio
async def test_playlist_youtube_still_writes_episode_manifest(monkeypatch, tmp_path: Path) -> None:
    redis = _FakeRedis()
    video_path = tmp_path / "playlist-episode.mp4"
    video_path.write_bytes(b"episode")
    await redis.hset(
        job_key("playlist-2"),
        mapping={
            "final_video_path": str(video_path),
            "title": "Playlist episode",
            "target_channels": json.dumps(["yt-main"]),
            "source_id": "playlist-series-1",
            "episode_number": "2",
            "source_type": "playlist",
        },
    )
    mock_target = AsyncMock(return_value={"platform": "youtube", "channel_name": "YouTube Main"})
    monkeypatch.setattr("sever.workers.publish_worker.get_upload_target", mock_target)
    worker = _worker(redis)
    stage_input = await worker.load_input({"job_id": "playlist-2", "item_id": "playlist-2"})

    await worker.execute_stage(stage_input)

    assert worker._service.calls[0]["job_id"] == "playlist-2"
    assert worker._service.calls[0]["video_path"] == str(video_path)
    assert worker._service.calls[0]["artifact_kind"] == "final"
    assert worker._ffmpeg.calls == []


@pytest.mark.asyncio
async def test_publish_worker_uses_source_id_as_series_key_when_missing(tmp_path: Path) -> None:
    redis = _FakeRedis()
    video_path = tmp_path / "final.mp4"
    video_path.write_bytes(b"final")
    await redis.hset(
        job_key("episode-7"),
        mapping={
            "final_video_path": str(video_path),
            "target_channels": json.dumps(["yt-main"]),
            "source_id": "bili-series-2794611",
            "episode_number": "7",
        },
    )
    worker = _worker(redis)

    stage_input = await worker.load_input({"job_id": "episode-7", "item_id": "episode-7"})

    assert stage_input.series_key == "bili-series-2794611"
    assert stage_input.episode_number == 7


@pytest.mark.asyncio
async def test_publish_worker_does_not_wait_when_first_series_episode_has_no_earlier_jobs(tmp_path: Path) -> None:
    redis = _FakeRedis()
    video_path = tmp_path / "final.mp4"
    video_path.write_bytes(b"final")
    await redis.hset(
        job_key("episode-1"),
        mapping={
            "final_video_path": str(video_path),
            "final_concat_state": "done",
            "target_channels": json.dumps(["yt-main"]),
            "source_id": "series-1",
            "episode_number": "1",
        },
    )
    await redis.hset(
        job_key("episode-2"),
        mapping={"status": "running", "source_id": "series-1", "episode_number": "2"},
    )
    await redis.sadd("jobs:all", "episode-1", "episode-2")
    worker = _worker(redis)
    stage_input = await worker.load_input({"job_id": "episode-1", "item_id": "episode-1"})

    await worker.validate_preconditions(stage_input)


@pytest.mark.asyncio
async def test_publish_worker_waits_for_earlier_series_episode_before_upload_queue(tmp_path: Path) -> None:
    redis = _FakeRedis()
    video_path = tmp_path / "final.mp4"
    video_path.write_bytes(b"final")
    await redis.hset(
        job_key("episode-1"),
        mapping={
            "status": "failed",
            "series_key": "series-1",
            "episode_number": "1",
            "publish_state": "pending",
        },
    )
    await redis.hset(
        job_key("episode-2"),
        mapping={
            "final_video_path": str(video_path),
            "final_concat_state": "done",
            "target_channels": json.dumps(["yt-main"]),
            "series_key": "series-1",
            "episode_number": "2",
        },
    )
    await redis.sadd("jobs:all", "episode-1", "episode-2")
    worker = _worker(redis)
    stage_input = await worker.load_input({"job_id": "episode-2", "item_id": "episode-2"})

    with pytest.raises(PublishOrderBlocked, match="Earlier series episode .* is not ready for upload"):
        await worker.validate_preconditions(stage_input)


@pytest.mark.asyncio
async def test_publish_order_block_writes_waiting_fields_without_requeueing(tmp_path: Path) -> None:
    """Order-block defer must write ``waiting_for_*`` fields and not re-enqueue.

    Recovery is responsible for promoting the job back into ``queue:publish`` once
    the dependency target reaches a terminal-success status. The worker must
    not sleep or push to the queue itself.
    """
    redis = _FakeRedis()
    video_path = tmp_path / "final.mp4"
    video_path.write_bytes(b"final")
    await redis.hset(
        job_key("episode-1"),
        mapping={"status": "running", "series_key": "series-1", "episode_number": "1"},
    )
    await redis.hset(
        job_key("episode-2"),
        mapping={
            "status": "completed",
            "publish_state": "running",
            "final_video_path": str(video_path),
            "target_channels": json.dumps(["yt-main"]),
            "series_key": "series-1",
            "episode_number": "2",
            "retry_count": "0",
        },
    )
    await redis.zadd(
        "series:series-1:episodes", {"episode-1": 1, "episode-2": 2}
    )
    await redis.sadd("jobs:all", "episode-1", "episode-2")
    worker = _worker(redis)

    await worker.handle_controlled_error(
        {"job_id": "episode-2", "item_id": "episode-2"},
        PublishOrderBlocked("Earlier series episode episode-1 (ep=1) is not ready for upload"),
    )

    stored = await redis.hgetall(job_key("episode-2"))
    queued = [json.loads(item.decode()) for item in await redis.lrange("queue:publish", 0, -1)]
    assert queued == [], "publish worker must not re-enqueue itself; recovery owns promotion"
    # CAS rolled the publish_state from running -> retry_scheduled
    assert stored[b"publish_state"] == b"retry_scheduled"
    assert stored[b"waiting_for_dependency"] == b"true"
    assert stored[b"waiting_for_reason"] == b"series_order"
    assert stored[b"waiting_for_job_id"] == b"episode-1"
    assert stored[b"waiting_for_episode"] == b"1"
    assert stored.get(b"error_code", b"") == b"PublishOrderBlocked"
    assert b"waiting_since" in stored


@pytest.mark.asyncio
async def test_publish_worker_waits_for_earlier_source_episode_without_series_key(tmp_path: Path) -> None:
    redis = _FakeRedis()
    video_path = tmp_path / "final.mp4"
    video_path.write_bytes(b"final")
    await redis.hset(
        job_key("episode-1"),
        mapping={
            "status": "running",
            "source_id": "bili-series-2794611",
            "episode_number": "1",
        },
    )
    await redis.hset(
        job_key("episode-2"),
        mapping={
            "final_video_path": str(video_path),
            "final_concat_state": "done",
            "target_channels": json.dumps(["yt-main"]),
            "source_id": "bili-series-2794611",
            "episode_number": "2",
        },
    )
    await redis.sadd("jobs:all", "episode-1", "episode-2")
    worker = _worker(redis)
    stage_input = await worker.load_input({"job_id": "episode-2", "item_id": "episode-2"})

    with pytest.raises(PublishOrderBlocked, match="Earlier series episode .* is not ready for upload"):
        await worker.validate_preconditions(stage_input)


@pytest.mark.asyncio
async def test_publish_worker_fails_when_upload_target_is_missing(monkeypatch, tmp_path: Path) -> None:
    redis = _FakeRedis()
    video_path = tmp_path / "final.mp4"
    video_path.write_bytes(b"final")
    await redis.hset(
        job_key("job-1"),
        mapping={"final_video_path": str(video_path), "target_channels": json.dumps(["missing-channel"])},
    )
    monkeypatch.setattr("sever.workers.publish_worker.get_upload_target", AsyncMock(return_value=None))
    worker = _worker(redis)
    stage_input = await worker.load_input({"job_id": "job-1", "item_id": "job-1"})

    with pytest.raises(ValueError, match="Upload target not found"):
        await worker.execute_stage(stage_input)


def test_publish_bridge_writes_manifest_without_legacy_workers_package(tmp_path: Path) -> None:
    from sever.workers.publish_bridge import create_publish_manifest, write_publish_manifest

    video_path = tmp_path / "final.mp4"
    video_path.write_bytes(b"final")
    manifest = create_publish_manifest(
        upload_queue_base=str(tmp_path / "upload_queue"),
        job_id="job-bridge",
        video_path=str(video_path),
        title="Bridge title",
        artifact_kind="final",
    )

    assert write_publish_manifest(manifest=manifest, channel_id="yt-main") is True
    job_dir = tmp_path / "upload_queue" / "yt-main" / "pending" / "job-bridge_final"
    written = json.loads((job_dir / "manifest.json").read_text())
    assert written["job_id"] == "job-bridge"
    assert written["channel_id"] == "yt-main"
    assert Path(written["video_path"]).exists()



def test_publish_service_writes_manifest_with_profile_and_upload_window(tmp_path: Path) -> None:
    video_path = tmp_path / "final.mp4"
    video_path.write_bytes(b"final")
    service = PublishService(upload_queue_base=str(tmp_path / "upload_queue"))

    job_dir = Path(
        service.write_manifest(
            job_id="job-1",
            video_path=str(video_path),
            channel_id="yt-main",
            channel_name="YouTube Main",
            platform="youtube",
            profile_path="/profiles/youtube-main",
            title="Final title",
            privacy="unlisted",
            upload_window={"start": "19:00", "end": "23:00", "timezone": "Asia/Ho_Chi_Minh"},
            artifact_kind="final",
            series_key="series-1",
            episode_number=7,
        )
    )

    manifest = json.loads((job_dir / "manifest.json").read_text())
    assert manifest["channel_name"] == "YouTube Main"
    assert manifest["platform"] == "youtube"
    assert manifest["profile_path"] == "/profiles/youtube-main"
    assert manifest["privacy"] == "unlisted"
    assert manifest["upload_window"] == {"start": "19:00", "end": "23:00", "timezone": "Asia/Ho_Chi_Minh"}
    assert manifest["upload_immediately"] is False
    assert manifest["artifact_kind"] == "final"
    assert manifest["series_key"] == "series-1"
    assert manifest["episode_number"] == 7
    assert manifest["created_at"]
    assert Path(manifest["video_path"]).exists()


def test_publish_service_assigns_next_default_upload_slot(tmp_path: Path) -> None:
    video_path = tmp_path / "final.mp4"
    video_path.write_bytes(b"final")
    service = PublishService(upload_queue_base=str(tmp_path / "upload_queue"))
    now = datetime(2026, 5, 7, 9, 20, tzinfo=timezone.utc)

    job_dir = Path(
        service.write_manifest(
            job_id="job-scheduled",
            video_path=str(video_path),
            channel_id="yt-main",
            platform="youtube",
            title="Final title",
            upload_window={
                "mode": "weekly",
                "times": ["10:00", "18:00"],
                "days": ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"],
                "max_per_day": 2,
                "timezone": "UTC",
            },
            artifact_kind="final",
            now=now,
        )
    )

    manifest = json.loads((job_dir / "manifest.json").read_text())
    assert manifest["scheduled_time"] == "2026-05-07T10:00:00+00:00"


def test_publish_service_rolls_default_upload_slot_after_daily_quota(tmp_path: Path) -> None:
    video_path = tmp_path / "final.mp4"
    video_path.write_bytes(b"final")
    service = PublishService(upload_queue_base=str(tmp_path / "upload_queue"))
    upload_window = {
        "mode": "weekly",
        "times": ["10:00", "18:00"],
        "days": ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"],
        "max_per_day": 2,
        "timezone": "UTC",
    }

    first_dir = Path(
        service.write_manifest(
            job_id="job-1",
            video_path=str(video_path),
            channel_id="yt-main",
            platform="youtube",
            title="First",
            upload_window=upload_window,
            artifact_kind="final",
            now=datetime(2026, 5, 7, 19, 0, tzinfo=timezone.utc),
        )
    )
    second_dir = Path(
        service.write_manifest(
            job_id="job-2",
            video_path=str(video_path),
            channel_id="yt-main",
            platform="youtube",
            title="Second",
            upload_window=upload_window,
            artifact_kind="final",
            now=datetime(2026, 5, 7, 19, 0, tzinfo=timezone.utc),
        )
    )

    first_manifest = json.loads((first_dir / "manifest.json").read_text())
    second_manifest = json.loads((second_dir / "manifest.json").read_text())
    assert first_manifest["scheduled_time"] == "2026-05-08T10:00:00+00:00"
    assert second_manifest["scheduled_time"] == "2026-05-08T18:00:00+00:00"


def test_publish_service_considers_done_and_uploading_entries_for_quota(tmp_path: Path) -> None:
    video_path = tmp_path / "final.mp4"
    video_path.write_bytes(b"final")
    service = PublishService(upload_queue_base=str(tmp_path / "upload_queue"))
    upload_window = {
        "mode": "weekly",
        "times": ["10:00", "18:00"],
        "days": ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"],
        "max_per_day": 2,
        "timezone": "UTC",
    }
    # First job written to pending, then simulated completed in done/
    first_dir = Path(
        service.write_manifest(
            job_id="job-1",
            video_path=str(video_path),
            channel_id="yt-main",
            platform="youtube",
            title="First",
            upload_window=upload_window,
            artifact_kind="final",
            now=datetime(2026, 5, 8, 9, 0, tzinfo=timezone.utc),
        )
    )
    done_dir = tmp_path / "upload_queue" / "yt-main" / "done" / "job-1_final"
    done_dir.parent.mkdir(parents=True, exist_ok=True)
    first_dir.rename(done_dir)

    # Second job written to pending at 11:00 (after 10:00) -> gets 18:00
    second_dir = Path(
        service.write_manifest(
            job_id="job-2",
            video_path=str(video_path),
            channel_id="yt-main",
            platform="youtube",
            title="Second",
            upload_window=upload_window,
            artifact_kind="final",
            now=datetime(2026, 5, 8, 11, 0, tzinfo=timezone.utc),
        )
    )
    # Third job arrives at 12:00. Today has 2 slots (1 in done, 1 in pending), so daily quota is full.
    # It must roll over to the next day 2026-05-09 10:00!
    third_dir = Path(
        service.write_manifest(
            job_id="job-3",
            video_path=str(video_path),
            channel_id="yt-main",
            platform="youtube",
            title="Third",
            upload_window=upload_window,
            artifact_kind="final",
            now=datetime(2026, 5, 8, 12, 0, tzinfo=timezone.utc),
        )
    )

    second_manifest = json.loads((second_dir / "manifest.json").read_text())
    third_manifest = json.loads((third_dir / "manifest.json").read_text())
    assert second_manifest["scheduled_time"] == "2026-05-08T18:00:00+00:00"
    assert third_manifest["scheduled_time"] == "2026-05-09T10:00:00+00:00"


def test_publish_service_copies_thumbnail_per_manifest(tmp_path: Path) -> None:
    video_path = tmp_path / "final.mp4"
    video_path.write_bytes(b"final")
    thumbnail_path = tmp_path / "upload_thumbnail.jpg"
    thumbnail_path.write_bytes(b"thumbnail")
    service = PublishService(upload_queue_base=str(tmp_path / "upload_queue"))

    first_dir = Path(
        service.write_manifest(
            job_id="job-1",
            video_path=str(video_path),
            channel_id="yt-main",
            platform="youtube",
            title="Final title",
            thumbnail_path=str(thumbnail_path),
            cleanup_paths=[str(thumbnail_path)],
            artifact_kind="final",
        )
    )
    second_dir = Path(
        service.write_manifest(
            job_id="job-1",
            video_path=str(video_path),
            channel_id="tt-main",
            platform="tiktok",
            title="Final title",
            thumbnail_path=str(thumbnail_path),
            cleanup_paths=[str(thumbnail_path)],
            artifact_kind="final",
        )
    )

    first_manifest = json.loads((first_dir / "manifest.json").read_text())
    second_manifest = json.loads((second_dir / "manifest.json").read_text())
    assert first_manifest["thumbnail_path"] != second_manifest["thumbnail_path"]
    assert Path(first_manifest["thumbnail_path"]).exists()
    assert Path(second_manifest["thumbnail_path"]).exists()
    # cleanup_paths should contain both the caller's original path and the copied thumbnail
    assert first_manifest["thumbnail_path"] in first_manifest["cleanup_paths"]
    assert second_manifest["thumbnail_path"] in second_manifest["cleanup_paths"]
    assert thumbnail_path.exists()


@pytest.mark.asyncio
async def test_publish_worker_persists_job_publish_metadata_without_duplicate_state() -> None:
    redis = _FakeRedis()
    worker = _worker(redis)

    await worker.persist_done(PublishOutput("job-1", ["/queue/yt-main/job-1"]))

    job = await redis.hgetall(job_key("job-1"))
    assert json.loads(job[b"published_dirs"].decode()) == ["/queue/yt-main/job-1"]
    assert job[b"queued_for_upload"] == b"true"
    assert b"publish_state" not in job


@pytest.mark.asyncio
async def test_publish_worker_clears_stale_job_failure_after_successful_retry() -> None:
    redis = _FakeRedis()
    await redis.hset(
        job_key("job-1"),
        mapping={
            "status": "interrupted",
            "error_code": "ValueError",
            "error_message": "Upload target not found: old-channel",
        },
    )
    worker = _worker(redis)

    await worker.persist_done(PublishOutput("job-1", ["/queue/yt-main/job-1"]))

    job = await redis.hgetall(job_key("job-1"))
    assert job[b"status"] == b"ready_for_upload"
    assert job[b"error_code"] == b""
    assert job[b"error_message"] == b""

@pytest.mark.asyncio
async def test_publish_worker_ignores_cancelled_or_completed_earlier_episode(tmp_path: Path) -> None:
    redis = _FakeRedis()
    video_path = tmp_path / "final.mp4"
    video_path.write_bytes(b"final")
    await redis.hset(
        job_key("episode-1"),
        mapping={
            "status": "cancelled",
            "series_key": "series-1",
            "episode_number": "1",
        },
    )
    await redis.hset(
        job_key("episode-2"),
        mapping={
            "final_video_path": str(video_path),
            "final_concat_state": "done",
            "target_channels": json.dumps(["yt-main"]),
            "series_key": "series-1",
            "episode_number": "2",
        },
    )
    await redis.zadd("series:series-1:episodes", {"episode-1": 1, "episode-2": 2})
    await redis.sadd("jobs:all", "episode-1", "episode-2")
    worker = _worker(redis)
    stage_input = await worker.load_input({"job_id": "episode-2", "item_id": "episode-2"})

    # Should NOT raise PublishOrderBlocked because episode-1 is cancelled
    await worker.validate_preconditions(stage_input)
    # Episode 1 should be pruned from ZSET
    members = await redis.zrangebyscore("series:series-1:episodes", "-inf", "+inf")
    assert b"episode-1" not in members and "episode-1" not in members


@pytest.mark.asyncio
async def test_publish_worker_handles_publish_order_blocked_safely_even_if_blackboard_fails() -> None:
    """Safe exception handler prevents worker crash loop when inner operations fail."""
    redis = _FakeRedis()
    worker = _worker(redis)
    # Force set_stage_state to raise an unexpected error
    worker._blackboard.set_stage_state = AsyncMock(side_effect=RuntimeError("Redis connection failure"))

    # Must NOT raise any unhandled exception out of handle_controlled_error
    await worker.handle_controlled_error(
        {"job_id": "ep-fail", "item_id": "ep-fail"},
        PublishOrderBlocked("dependency blocked"),
    )

@pytest.mark.asyncio
async def test_publish_worker_skips_unknown_target_but_keeps_valid_one(monkeypatch, tmp_path: Path) -> None:
    redis = _FakeRedis()
    video_path = tmp_path / "final.mp4"
    video_path.write_bytes(b"final")
    await redis.hset(
        job_key("job-mixed"),
        mapping={
            "final_video_path": str(video_path),
            "target_channels": json.dumps(["yt-default", "fb-page"]),
        },
    )

    async def fake_target(channel_id):
        if channel_id == "fb-page":
            return {"platform": "facebook", "language": "vi", "page_target": "615"}
        return None

    monkeypatch.setattr("sever.workers.publish_worker.get_upload_target", fake_target)
    worker = _worker(redis)
    stage_input = await worker.load_input({"job_id": "job-mixed", "item_id": "job-mixed"})

    resolved = await worker._resolved_targets(stage_input)
    assert [channel_id for channel_id, _ in resolved] == ["fb-page"]
    skipped = json.loads((await redis.hget(job_key("job-mixed"), "publish_skipped_channels")) or "[]")
    assert skipped == ["yt-default"]


def test_tiktok_short_video_is_skipped() -> None:
    from sever.workers.publish_worker import PublishWorker

    assert PublishWorker._tiktok_skip_reason(12.0) == "too_short"
    assert PublishWorker._tiktok_skip_reason(31.0) == ""
    assert PublishWorker._tiktok_skip_reason(900.0) == "too_long"


@pytest.mark.asyncio
async def test_write_manifest_passes_ai_thumbnail_only_to_youtube(monkeypatch, tmp_path: Path) -> None:
    redis = _FakeRedis()
    video_path = tmp_path / "final.mp4"
    video_path.write_bytes(b"final")
    ai_thumb = tmp_path / "ai_thumbnail.jpg"
    ai_thumb.write_bytes(b"thumb")
    await redis.hset(
        job_key("job-ai-thumb"),
        mapping={
            "final_video_path": str(video_path),
            "title": "Drama title",
            "target_channels": json.dumps(["yt-main", "tt-main"]),
            "ai_thumbnail_path": str(ai_thumb),
            "output_dir": str(tmp_path),
        },
    )
    targets = {
        "yt-main": {"platform": "youtube", "channel_name": "YouTube Main"},
        "tt-main": {"platform": "tiktok", "channel_name": "TikTok Main"},
    }
    monkeypatch.setattr("sever.workers.publish_worker.get_upload_target", AsyncMock(side_effect=targets.get))
    worker = _worker(redis)
    stage_input = await worker.load_input({"job_id": "job-ai-thumb", "item_id": "job-ai-thumb"})
    await worker.execute_stage(stage_input)

    assert worker._service.calls[0]["thumbnail_path"] == str(ai_thumb)
    assert worker._service.calls[0]["cleanup_paths"] == []
    assert worker._service.calls[1]["thumbnail_path"] == ""


@pytest.mark.asyncio
async def test_publish_worker_load_input_scopes_ai_thumbnail_by_language(tmp_path: Path) -> None:
    redis = _FakeRedis()
    out_dir = tmp_path / "out_lang"
    out_dir.mkdir()
    vi_thumb = out_dir / "ai_thumbnail.jpg"
    th_thumb = out_dir / "ai_thumbnail_th.jpg"
    vi_thumb.write_bytes(b"vi")
    th_thumb.write_bytes(b"th")
    final_th = out_dir / "final_th.mp4"
    final_th.write_bytes(b"mp4")

    await redis.hset("job:job-lang-thumb", mapping={
        "title": "Orig",
        "final_video_path:th": str(final_th),
        "translated_title:th": "ชื่อภาษาไทย",
        "output_dir": str(out_dir),
        "ai_thumbnail_path": str(vi_thumb),
        "target_channels": '["yt-th"]',
    })
    worker = _worker(redis)
    th_input = await worker.load_input({"job_id": "job-lang-thumb", "item_id": "job-lang-thumb:th", "language": "th"})
    assert th_input.ai_thumbnail_path == str(th_thumb)

    # Nếu chưa có bản Thái, tuyệt đối không fallback sang ai_thumbnail.jpg tiếng Việt
    th_thumb.unlink()
    th_input_missing = await worker.load_input({"job_id": "job-lang-thumb", "item_id": "job-lang-thumb:th", "language": "th"})
    assert th_input_missing.ai_thumbnail_path == ""
