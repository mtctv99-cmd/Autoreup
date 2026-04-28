from __future__ import annotations

from types import SimpleNamespace

import pytest

from sever.core.blackboard import BlackboardClient
from sever.core.enums import StageState
from sever.core.keys import job_key
from sever.tests.test_blackboard import _FakeRedis
from sever.workers.download_worker import DownloadWorker
from sever.workers.metadata_worker import MetadataWorker


class _MetadataAdapter:
    async def prepare_metadata(self, stage_input):
        return SimpleNamespace(
            original_title="Original",
            translated_title="Translated",
            output_dir="/tmp/out",
            duration=120,
            thumbnail_path="/tmp/thumb.jpg",
            raw_metadata={},
        )


class _BilibiliService:
    def __init__(self) -> None:
        self.min_tiers: list[str] = []

    async def get_account_for_task(self, min_tier: str = "guest"):
        self.min_tiers.append(min_tier)
        return {"id": 7, "name": "Pool Account"}

    def get_cookie_path(self, account):
        return "/tmp/cookies/acc_7.txt"


class _DownloadAdapter:
    async def resolve_cookie_path(self, platform: str, profile_name: str):
        return None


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
    assert stored[b"cookie_path"] == b"/tmp/cookies/acc_7.txt"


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
            "cookie_path": "/tmp/cookies/acc_7.txt",
            "duration": "120",
        },
    )

    stage_input = await worker.load_input({"job_id": "job-1", "item_id": "job-1"})

    assert stage_input.profile_id == "7"
    assert stage_input.cookie_path == "/tmp/cookies/acc_7.txt"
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
