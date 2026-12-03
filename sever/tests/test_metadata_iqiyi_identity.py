from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from sever.core.blackboard import BlackboardClient
from sever.core.keys import job_key
from sever.tests.test_blackboard import _FakeRedis
from sever.workers.metadata_worker import MetadataOutput, MetadataWorker


@pytest.mark.asyncio
@pytest.mark.parametrize("mode,identity,episode", [
    ("episode", "iqiyi:album:123:ep:4", "4"),
    ("merge", "iqiyi:album:123", "0"),
])
async def test_iqiyi_metadata_persists_episode_or_album_identity(tmp_path, monkeypatch, mode, identity, episode):
    redis = _FakeRedis()
    worker = MetadataWorker.__new__(MetadataWorker)
    worker._blackboard = BlackboardClient(redis)
    translate = AsyncMock(side_effect=AssertionError("identity persistence must not call provider"))
    monkeypatch.setattr("sever.workers.metadata_worker.translate_title", translate)
    await redis.hset(job_key("iqiyi-job"), mapping={"series_mode": mode, "target_languages": '["vi"]'})
    output = MetadataOutput(
        job_id="iqiyi-job", original_title="Episode four", translated_title="Tap bon",
        output_dir=str(tmp_path), duration=45, thumbnail_path=None,
        raw_metadata={"source_provider": "iqiyi", "series_identity": "iqiyi:album:123",
                      "uploader": "123", "id": "iqiyi:album:123:ep:4", "episode_number": 4},
        cookie_path=None, profile_id=None, source_language="zh",
    )
    await worker.persist_done(output)
    fields = await worker._blackboard.get_job_fields("iqiyi-job")
    assert fields["platform"] == fields["source_provider"] == "iqiyi"
    assert fields["series_key"] == "iqiyi:album:123"
    assert fields["album_id"] == "123"
    assert fields["video_identity"] == identity
    assert fields["episode_number"] == episode
    assert fields["series_mode"] == mode
    translate.assert_not_awaited()


@pytest.mark.asyncio
async def test_iqiyi_metadata_detects_url_before_bilibili_pool(monkeypatch):
    redis = _FakeRedis()
    worker = MetadataWorker.__new__(MetadataWorker)
    worker._blackboard = BlackboardClient(redis)
    worker._bili_service = type("Bili", (), {"get_account_for_task": AsyncMock(side_effect=AssertionError("iQIYI must bypass Bili accounts"))})()
    monkeypatch.setattr("sever.workers.metadata_worker.get_worker_bilibili_profile_override", AsyncMock(return_value=None))
    await redis.hset(job_key("iqiyi-old"), mapping={"video_url": "https://www.iqiyi.com/v_episode.html", "platform": "bilibili"})
    stage_input = await worker.load_input({"job_id": "iqiyi-old"})
    assert stage_input.platform == "iqiyi"
    worker._bili_service.get_account_for_task.assert_not_awaited()
