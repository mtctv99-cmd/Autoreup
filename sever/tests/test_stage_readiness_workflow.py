from pathlib import Path

import pytest

pytestmark = pytest.mark.xfail(reason="legacy render worker removed from active overlay pipeline", strict=False)

from sever.core.blackboard import BlackboardClient
from sever.core.enums import StageState
from sever.core.keys import chunk_key, job_key, segment_key
from sever.core.stage_readiness import check_stage_readiness
from sever.tests.test_blackboard import _FakeRedis


@pytest.mark.asyncio
async def test_segment_render_ready_for_subtitle_only_without_tts_or_audio(monkeypatch, tmp_path: Path) -> None:
    async def fake_get_render_profile(profile_id: str):
        assert profile_id == "sub-only"
        return {"workflow": {"mode": "subtitle_only"}}

    monkeypatch.setattr("sever.core.stage_readiness.get_render_profile", fake_get_render_profile)
    redis = _FakeRedis()
    clip = tmp_path / "clip.mp4"
    clip.write_bytes(b"clip")
    await redis.hset(job_key("job-1"), mapping={"output_dir": str(tmp_path), "render_profile_id": "sub-only"})
    await redis.hset(chunk_key("job-1", 0), mapping={"total_segments": "1"})
    await redis.hset(
        segment_key("job-1", 0, 0),
        mapping={"translated": "xin chào", "video_clip_state": StageState.DONE.value, "video_clip_path": str(clip)},
    )

    readiness = await check_stage_readiness(BlackboardClient(redis), "job-1", "segment_render", chunk_index=0, segment_index=0)

    assert readiness.ready is True


@pytest.mark.asyncio
async def test_segment_render_still_requires_audio_for_tts_dubbed(monkeypatch, tmp_path: Path) -> None:
    async def fake_get_render_profile(profile_id: str):
        return {"workflow": {"mode": "tts_dubbed"}}

    monkeypatch.setattr("sever.core.stage_readiness.get_render_profile", fake_get_render_profile)
    redis = _FakeRedis()
    clip = tmp_path / "clip.mp4"
    clip.write_bytes(b"clip")
    await redis.hset(job_key("job-1"), mapping={"output_dir": str(tmp_path), "render_profile_id": "dubbed"})
    await redis.hset(chunk_key("job-1", 0), mapping={"total_segments": "1"})
    await redis.hset(
        segment_key("job-1", 0, 0),
        mapping={"translated": "xin chào", "video_clip_state": StageState.DONE.value, "video_clip_path": str(clip)},
    )

    readiness = await check_stage_readiness(BlackboardClient(redis), "job-1", "segment_render", chunk_index=0, segment_index=0)

    assert readiness.ready is False
    assert "tts_state" in readiness.missing
    assert "audio_path" in readiness.missing
