from __future__ import annotations

import json
from pathlib import Path

import pytest

from sever.core.blackboard import BlackboardClient
from sever.core.enums import StageState
from sever.core.keys import chunk_key, job_key, segment_key
from sever.core.stage_readiness import check_stage_readiness
from sever.tests.test_blackboard import _FakeRedis


@pytest.mark.asyncio
async def test_publish_readiness_allows_empty_target_channels_json(tmp_path: Path) -> None:
    redis = _FakeRedis()
    blackboard = BlackboardClient(redis)
    final_video = tmp_path / "final.mp4"
    final_video.write_bytes(b"video")
    await blackboard.set_job_fields(
        "job-empty-upload",
        {
            "final_concat_state": "done",
            "final_video_path": str(final_video),
            "target_channels": json.dumps([]),
        },
    )

    readiness = await check_stage_readiness(blackboard, "job-empty-upload", "publish")

    assert readiness.ready is True


@pytest.mark.asyncio
async def test_th_overlay_readiness_requires_th_tts_artifact(tmp_path: Path) -> None:
    redis = _FakeRedis()
    blackboard = BlackboardClient(redis)
    video = tmp_path / "source.mp4"
    vi_audio = tmp_path / "vi.mp3"
    video.write_bytes(b"video")
    vi_audio.write_bytes(b"audio")
    await redis.hset(job_key("job-1"), mapping={"total_chunks": "1"})
    await redis.hset(
        chunk_key("job-1", 0),
        mapping={"total_segments": "1", "video_chunk_path": str(video)},
    )
    await redis.hset(
        segment_key("job-1", 0, 0),
        mapping={
            "tts_state": StageState.DONE.value,
            "audio_path": str(vi_audio),
            "tts_duration_ms": "1000",
        },
    )

    readiness = await check_stage_readiness(
        blackboard, "job-1", "overlay_chunk:th", chunk_index=0,
    )

    assert not readiness.ready
    assert readiness.missing == ("chunk:0:segment:0:tts_state:th",)


@pytest.mark.asyncio
async def test_overlay_chunk_not_ready_until_every_tts_path_exists(tmp_path) -> None:
    redis = _FakeRedis()
    blackboard = BlackboardClient(redis)
    video = tmp_path / "source.mp4"
    video.write_bytes(b"video")
    await redis.hset(job_key("job-1"), mapping={"total_chunks": "1", "video_path": str(video)})
    await redis.hset(
        chunk_key("job-1", 0),
        mapping={"total_segments": "2", "segments": json.dumps([{}, {}]), "video_chunk_path": str(video)},
    )
    audio = tmp_path / "seg0.mp3"
    audio.write_bytes(b"audio")
    await redis.hset(
        segment_key("job-1", 0, 0),
        mapping={"tts_state": StageState.DONE.value, "audio_path": str(audio), "tts_duration_ms": "1000"},
    )
    await redis.hset(segment_key("job-1", 0, 1), mapping={"tts_state": StageState.DONE.value, "tts_duration_ms": "1000"})

    readiness = await check_stage_readiness(blackboard, "job-1", "overlay_chunk", chunk_index=0)

    assert not readiness.ready
    assert "chunk:0:segment:1:audio_path" in readiness.missing
