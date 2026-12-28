from __future__ import annotations

from pathlib import Path
import asyncio
import os
import shutil
from types import SimpleNamespace

import pytest

from sever.core.blackboard import BlackboardClient
from sever.core.enums import StageState
from sever.core.keys import job_key
from sever.adapters_download import DownloadAdapter
from sever.services.bilibili_service import BilibiliService
from sever.tests.test_blackboard import _FakeRedis
from sever.workers.download_worker import DownloadInput, DownloadWorker
from sever.workers.downloader.strategies.bbdown import BBDownStrategy
from sever.workers.metadata_worker import MetadataWorker


class _MetadataAdapter:
    def __init__(self, output_dir: str = "/tmp/out", translated_title: str = "Translated") -> None:
        self.output_dir = output_dir
        self.translated_title = translated_title

    async def prepare_metadata(self, stage_input):
        return SimpleNamespace(
            original_title="Original",
            translated_title=self.translated_title,
            output_dir=self.output_dir,
            duration=120,
            thumbnail_path="/tmp/thumb.jpg",
            raw_metadata={},
            source_language="zh",
        )


class _BilibiliService:
    def __init__(self) -> None:
        self.min_tiers: list[str] = []

    async def get_account_for_task(self, min_tier: str = "guest"):
        self.min_tiers.append(min_tier)
        return {"id": 7, "name": "Pool Account"}

    def get_cookie_path(self, account, format: str = "text"):
        suffix = "_netscape" if format == "netscape" else ""
        return f"/tmp/cookies/acc_7{suffix}.txt"


class _DownloadAdapter:
    async def resolve_cookie_path(self, platform: str, profile_name: str):
        return None

    async def download_and_validate(self, **kwargs):
        output_dir = Path(kwargs["output_dir"])
        video_path = output_dir / "video.mp4"
        video_path.parent.mkdir(parents=True, exist_ok=True)
        video_path.write_bytes(b"video")
        return SimpleNamespace(video_path=str(video_path), duration=100.0)


class _FFmpeg:
    def __init__(self) -> None:
        self.speed_calls: list[tuple[str, float, str]] = []

    async def apply_speed(self, input_path: str, speed: float, output_path: str, start_time: float = 0.0) -> bool:
        self.speed_calls.append((input_path, speed, output_path))
        Path(output_path).write_bytes(b"sped")
        return True

    async def get_duration(self, path: str) -> float:
        return 111.0

    async def has_video_stream(self, path: str) -> bool:
        return True



def _metadata_worker(redis: _FakeRedis) -> MetadataWorker:
    worker = MetadataWorker.__new__(MetadataWorker)
    worker._blackboard = BlackboardClient(redis)
    worker._metadata = _MetadataAdapter()
    worker._bili_service = _BilibiliService()
    return worker


def _download_worker(redis: _FakeRedis) -> DownloadWorker:
    worker = DownloadWorker.__new__(DownloadWorker)
    worker._blackboard = BlackboardClient(redis)
    worker._downloader = _DownloadAdapter()
    worker._bili_service = _BilibiliService()
    worker._ffmpeg = _FFmpeg()
    return worker


@pytest.mark.asyncio
async def test_metadata_persists_selected_bilibili_account_for_download() -> None:
    redis = _FakeRedis()
    worker = _metadata_worker(redis)
    await redis.hset(
        job_key("job-1"),
        mapping={
            "video_url": "https://www.bilibili.com/video/BV1234567890",
            "platform": "bilibili",
            "metadata_state": StageState.RUNNING.value,
        },
    )

    stage_input = await worker.load_input({"job_id": "job-1", "item_id": "job-1"})
    output = await worker.execute_stage(stage_input)
    await worker.persist_done(output)

    stored = await redis.hgetall(job_key("job-1"))
    assert stored[b"profile_id"] == b"7"
    assert stored[b"cookie_path"] == b"/tmp/cookies/acc_7_netscape.txt"


@pytest.mark.asyncio
async def test_metadata_renames_output_dir_to_final_reused_series_title(tmp_path: Path) -> None:
    redis = _FakeRedis()
    worker = _metadata_worker(redis)
    original_dir = tmp_path / "output" / "Episode title"
    original_dir.mkdir(parents=True)
    (original_dir / "cover.jpg").write_bytes(b"cover")
    worker._metadata = _MetadataAdapter(str(original_dir), "Episode title")
    await redis.hset("series_title:series-1", mapping={"translated_title": "Series title"})
    await redis.hset(
        job_key("job-1"),
        mapping={
            "video_url": "https://www.bilibili.com/video/BV1234567890",
            "platform": "bilibili",
            "series_title_reuse": "true",
            "series_key": "series-1",
        },
    )

    stage_input = await worker.load_input({"job_id": "job-1", "item_id": "job-1"})
    output = await worker.execute_stage(stage_input)
    await worker.persist_done(output)

    expected_dir = tmp_path / "output" / "job-1_Series title"
    stored = await redis.hgetall(job_key("job-1"))
    assert output.translated_title == "Series title"
    assert output.output_dir == str(expected_dir)
    assert stored[b"output_dir"] == str(expected_dir).encode()
    assert (expected_dir / "cover.jpg").exists()
    assert not original_dir.exists()


@pytest.mark.asyncio
async def test_metadata_uses_runtime_bilibili_tier_config(monkeypatch: pytest.MonkeyPatch) -> None:
    redis = _FakeRedis()
    worker = _metadata_worker(redis)
    monkeypatch.setenv(
        "SEVER_SETTINGS_JSON",
        '{"workers":{"BILIBILI_TIER_CONFIG":{"metadata":"member"}}}',
    )
    await redis.hset(
        job_key("job-1"),
        mapping={
            "video_url": "https://www.bilibili.com/video/BV1234567890",
            "platform": "bilibili",
        },
    )

    await worker.load_input({"job_id": "job-1", "item_id": "job-1"})

    assert worker._bili_service.min_tiers == ["member"]


@pytest.mark.asyncio
async def test_download_reuses_existing_bilibili_profile_without_reselecting_account() -> None:
    redis = _FakeRedis()
    worker = _download_worker(redis)
    await redis.hset(
        job_key("job-1"),
        mapping={
            "video_url": "https://www.bilibili.com/video/BV1234567890",
            "output_dir": "/tmp/out",
            "platform": "bilibili",
            "profile_id": "7",
            "cookie_path": "/tmp/cookies/acc_7_netscape.txt",
            "duration": "120",
        },
    )

    stage_input = await worker.load_input({"job_id": "job-1", "item_id": "job-1"})

    assert stage_input.profile_id == "7"
    assert stage_input.cookie_path == "/tmp/cookies/acc_7_netscape.txt"
    assert worker._bili_service.min_tiers == []


@pytest.mark.asyncio
async def test_download_regenerates_netscape_cookie_for_existing_bilibili_profile(monkeypatch: pytest.MonkeyPatch) -> None:
    redis = _FakeRedis()
    worker = _download_worker(redis)
    await redis.hset(
        job_key("job-1"),
        mapping={
            "video_url": "https://www.bilibili.com/video/BV1234567890",
            "output_dir": "/tmp/out",
            "platform": "bilibili",
            "profile_id": "7",
            "cookie_path": "/tmp/cookies/acc_7.txt",
            "duration": "120",
        },
    )

    monkeypatch.setattr(
        "sever.data.db.BilibiliAccountDB.get",
        lambda account_id: {"id": account_id, "name": "Pool Account", "data": {"SESSDATA": "sess"}},
    )

    stage_input = await worker.load_input({"job_id": "job-1", "item_id": "job-1"})

    assert stage_input.profile_id == "7"
    assert stage_input.cookie_path == "/tmp/cookies/acc_7_netscape.txt"
    assert worker._bili_service.min_tiers == []


@pytest.mark.asyncio
async def test_download_uses_runtime_bilibili_tier_config(monkeypatch: pytest.MonkeyPatch) -> None:
    redis = _FakeRedis()
    worker = _download_worker(redis)
    monkeypatch.setenv(
        "SEVER_SETTINGS_JSON",
        '{"workers":{"BILIBILI_TIER_CONFIG":{"download":"master"}}}',
    )
    await redis.hset(
        job_key("job-1"),
        mapping={
            "video_url": "https://www.bilibili.com/video/BV1234567890",
            "output_dir": "/tmp/out",
            "platform": "bilibili",
            "duration": "120",
        },
    )

    await worker.load_input({"job_id": "job-1", "item_id": "job-1"})

    assert worker._bili_service.min_tiers == ["master"]


@pytest.mark.asyncio
async def test_download_applies_default_speed_after_fetch(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr("sever.workers.download_worker.get_download_speed", lambda: 0.9)
    redis = _FakeRedis()
    worker = _download_worker(redis)
    stage_input = DownloadInput(
        job_id="job-1",
        video_url="https://www.bilibili.com/video/BV1234567890",
        output_dir=str(tmp_path),
        download_type="video",
        cookie_path=None,
        profile_id=None,
        platform="bilibili",
        profile_name="default",
        estimated_duration=None,
    )

    output = await worker.execute_stage(stage_input)

    assert output.video_path == str(tmp_path / "video.speed0.9.mp4")
    assert output.duration == 111.0
    assert output.source_duration == 100.0
    assert worker._ffmpeg.speed_calls == [(str(tmp_path / "video.mp4"), 0.9, str(tmp_path / "video.speed0.9.mp4"))]


@pytest.mark.asyncio
async def _run_bbdown_command_for_url(
    video_url: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> list[str]:
    commands: list[list[str]] = []

    class _Process:
        returncode = 0

    async def fake_create_subprocess_exec(*cmd, **kwargs):
        commands.append(list(cmd))
        video_dir = tmp_path / "bbdown-out"
        video_dir.mkdir(exist_ok=True)
        (video_dir / "video.mp4").write_bytes(b"video")
        return _Process()

    async def fake_monitor_process(process, stall_timeout, total_timeout, log_prefix, **kwargs):
        return 0, []

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_create_subprocess_exec)
    monkeypatch.setattr("sever.workers.downloader.strategies.bbdown.monitor_process", fake_monitor_process)
    monkeypatch.setattr("sever.workers.downloader.strategies.bbdown.tempfile.mkdtemp", lambda prefix: str(tmp_path / "bbdown-out"))
    monkeypatch.setattr(shutil, "rmtree", lambda path: None)

    strategy = BBDownStrategy(
        project_root=str(tmp_path),
        share_dir=str(tmp_path),
        bbdown_path="BBDown",
    )
    cookie_path = tmp_path / "cookies.txt"
    cookie_path.write_text(".bilibili.com\tTRUE\t/\tFALSE\t0\tSESSDATA\tsess\n")

    await strategy.download(video_url, str(tmp_path / "out"), cookie_path=str(cookie_path))
    return commands[0]


@pytest.mark.asyncio
async def test_bbdown_direct_bv_selects_first_page_by_default(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    command = await _run_bbdown_command_for_url(
        "https://www.bilibili.com/video/BV1nN4y1U7k4/",
        tmp_path,
        monkeypatch,
    )

    assert "--select-page" in command
    assert command[command.index("--select-page") + 1] == "1"


@pytest.mark.asyncio
async def test_bbdown_direct_bv_respects_explicit_page(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    command = await _run_bbdown_command_for_url(
        "https://www.bilibili.com/video/BV1nN4y1U7k4/?p=15",
        tmp_path,
        monkeypatch,
    )

    assert "--select-page" in command
    assert command[command.index("--select-page") + 1] == "15"


@pytest.mark.parametrize("duration", [0.1, 3.0])
def test_download_duration_validation_rejects_videos_under_40_seconds(duration: float) -> None:
    with pytest.raises(RuntimeError, match="Downloaded video too short"):
        DownloadAdapter()._validate_duration("job-1", duration, None)


@pytest.mark.parametrize(("actual", "estimated"), [(920, 9835), (960, 2825), (895, 14386), (1570, 3637)])
def test_download_duration_validation_rejects_partial_preview(actual: float, estimated: float) -> None:
    with pytest.raises(RuntimeError, match="Downloaded video too short"):
        DownloadAdapter()._validate_duration("job-1", actual, estimated)


def test_download_duration_validation_accepts_resolved_page_duration() -> None:
    DownloadAdapter()._validate_duration("job-1", 895, 896)
    DownloadAdapter()._validate_duration("job-1", 600, 600)


def test_metadata_worker_treats_bilibili_source_blocks_as_permanent() -> None:
    from sever.workers.metadata_worker import MetadataWorker

    error = RuntimeError("Bilibili multi-part URL requires explicit ?p=N (1-5): BV1KzC7zQEQe")
    assert MetadataWorker._PERMANENT_ERROR_MARKERS
    assert any(marker in str(error) for marker in MetadataWorker._PERMANENT_ERROR_MARKERS)



def test_bilibili_service_writes_netscape_cookie_file_from_dict_data(tmp_path: Path) -> None:
    service = BilibiliService(cookie_dir=str(tmp_path))

    cookie_path = service.get_cookie_path(
        {
            "id": 7,
            "data": {
                "SESSDATA": "sess-value",
                "DedeUserID": "user-value",
                "bili_jct": "csrf-value",
            },
        },
        format="netscape",
    )

    lines = Path(cookie_path).read_text().splitlines()
    assert lines[0] == "# Netscape HTTP Cookie File"
    assert any(line.endswith("\tSESSDATA\tsess-value") for line in lines)
    assert any(line.endswith("\tDedeUserID\tuser-value") for line in lines)
    assert any(line.endswith("\tbili_jct\tcsrf-value") for line in lines)
    assert all("; " not in line for line in lines[1:])
