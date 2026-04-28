from __future__ import annotations

import json
from pathlib import Path

import pytest

from sever.core.blackboard import BlackboardClient
from sever.core.keys import job_key
from sever.tests.test_blackboard import _FakeRedis
from sever.services.publish_service import PublishService
from sever.workers.publish_worker import PublishOutput, PublishWorker


class _PublishService:
    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []

    def write_manifest(self, **kwargs: object) -> str:
        self.calls.append(kwargs)
        return f"/queue/{kwargs['channel_id']}/{kwargs['job_id']}"


def _worker(redis: _FakeRedis) -> PublishWorker:
    worker = PublishWorker.__new__(PublishWorker)
    worker._blackboard = BlackboardClient(redis)
    worker._service = _PublishService()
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


@pytest.mark.asyncio
async def test_publish_worker_requires_final_video_file(tmp_path: Path) -> None:
    redis = _FakeRedis()
    await redis.hset(
        job_key("job-1"),
        mapping={"final_video_path": str(tmp_path / "missing.mp4"), "target_channels": json.dumps(["yt-main"])},
    )
    worker = _worker(redis)
    stage_input = await worker.load_input({"job_id": "job-1", "item_id": "job-1"})

    with pytest.raises(FileNotFoundError, match="Final video file not found"):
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
        lambda channel_id: {
            "platform": "youtube",
            "channel_name": "YouTube Main",
            "upload_window": {"start": "19:00", "end": "23:00", "timezone": "Asia/Ho_Chi_Minh"},
        },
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
    await redis.hset(
        job_key("job-1"),
        mapping={
            "final_video_path": str(video_path),
            "title": "Final title",
            "target_channels": json.dumps(["yt-main", "tt-main"]),
            "platform": "ignored-job-platform",
            "description": "desc",
            "tags": json.dumps(["tag1"]),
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
    monkeypatch.setattr("sever.workers.publish_worker.get_upload_target", targets.get)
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
            "artifact_kind": "final",
            "privacy": "unlisted",
            "upload_window": {"start": "19:00", "end": "23:00", "timezone": "Asia/Ho_Chi_Minh"},
            "upload_immediately": False,
            "tiktok_mode": "",
            "facebook_mode": "placeholder",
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
            "artifact_kind": "final",
            "privacy": "public",
            "upload_window": {"start": "09:00", "end": "12:00", "timezone": "Asia/Ho_Chi_Minh"},
            "upload_immediately": False,
            "tiktok_mode": "direct",
            "facebook_mode": "placeholder",
        },
    ]


@pytest.mark.asyncio
async def test_publish_worker_fails_when_upload_target_is_missing(monkeypatch, tmp_path: Path) -> None:
    redis = _FakeRedis()
    video_path = tmp_path / "final.mp4"
    video_path.write_bytes(b"final")
    await redis.hset(
        job_key("job-1"),
        mapping={"final_video_path": str(video_path), "target_channels": json.dumps(["missing-channel"])},
    )
    monkeypatch.setattr("sever.workers.publish_worker.get_upload_target", lambda channel_id: None)
    worker = _worker(redis)
    stage_input = await worker.load_input({"job_id": "job-1", "item_id": "job-1"})

    with pytest.raises(ValueError, match="Upload target not found"):
        await worker.execute_stage(stage_input)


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
    assert Path(manifest["video_path"]).exists()


@pytest.mark.asyncio
async def test_publish_worker_persists_job_publish_metadata_without_duplicate_state() -> None:
    redis = _FakeRedis()
    worker = _worker(redis)

    await worker.persist_done(PublishOutput("job-1", ["/queue/yt-main/job-1"]))

    job = await redis.hgetall(job_key("job-1"))
    assert json.loads(job[b"published_dirs"].decode()) == ["/queue/yt-main/job-1"]
    assert job[b"queued_for_upload"] == b"true"
    assert b"publish_state" not in job
