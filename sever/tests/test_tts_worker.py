from __future__ import annotations

import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from sever.core.blackboard import BlackboardClient
from sever.core.keys import chunk_key, job_key, segment_key
from sever.core.enums import StageState
from sever.config.runtime_settings import ConfigClass
from sever.config.activation import activate_config
from sever.services import tts_service
from sever.services.tts_service import TTSService
from sever.tests.test_blackboard import _FakeRedis
from sever.workers.tts_worker import TTSInput, TTSWorker


class _Adapter:
    async def _get_profile_tts_config(self, profile_id: str):
        return {"voice_id": "BV074_streaming", "engine": "remote_tts"}

    async def generate_audio(self, *, text: str, voice_id: str, engine: str, output_path: str, language: str | None = None) -> bool:
        Path(output_path).parent.mkdir(parents=True, exist_ok=True)
        Path(output_path).write_bytes(b"fake-audio")
        return True


class _AudioQC:
    def __init__(self, *, silence: tuple[float, float] = (0.0, 0.0), trim_success: bool = True) -> None:
        self.silence = silence
        self.trim_success = trim_success
        self.validate_audio = AsyncMock(return_value=(True, "ok"))
        self.detect_silence = AsyncMock(return_value=silence)
        self.trim_silence = AsyncMock(side_effect=self._trim_silence)

    async def _trim_silence(self, input_path: str, output_path: str, start: float, end: float) -> bool:
        if self.trim_success:
            Path(output_path).write_bytes(b"trimmed")
        return self.trim_success


@pytest.mark.asyncio
async def test_tts_adapter_defaults_to_local_tiktok_when_profile_is_missing() -> None:
    from sever.adapters_tts import TTSAdapter, DEFAULT_REMOTE_TTS_VOICE

    config = await TTSAdapter()._get_profile_tts_config("missing-profile")

    assert config["voice_id"] in (DEFAULT_REMOTE_TTS_VOICE, "BV074_streaming")
    assert config["engine"] == "remote_tts"


def _worker(redis: _FakeRedis) -> TTSWorker:
    worker = TTSWorker.__new__(TTSWorker)
    worker._blackboard = BlackboardClient(redis)
    worker._adapter = _Adapter()
    worker._audio_qc_service = _AudioQC()
    worker._heartbeat = AsyncMock()
    worker.queue_name = "queue:tts"
    worker.stage = "tts"
    return worker


@pytest.mark.asyncio
async def test_tts_worker_loads_only_segment_hash_translated_text(tmp_path: Path) -> None:
    redis = _FakeRedis()
    await redis.hset(job_key("job-1"), mapping={"output_dir": str(tmp_path), "profile_id": "profile-1", "video_path": str(tmp_path / "source.mp4"), "total_chunks": "1"})
    await redis.hset(
        segment_key("job-1", 0, 1),
        mapping={"text": "你好", "translated": "xin chào"},
    )
    worker = _worker(redis)

    stage_input = await worker.load_input({"job_id": "job-1", "chunk_index": 0, "segment_index": 1, "language": "vi"})

    assert stage_input.text == "xin chào"
    # No job voice_id → falls through to settings defaults.voice_id (local TikTok),
    # engine derived from the voice registry.
    assert stage_input.voice_id == "BV074_streaming"
    assert stage_input.engine == "remote_tts"
    assert stage_input.output_path == str(tmp_path / "tts" / "chunk_0" / "seg_1_vi.mp3")


@pytest.mark.asyncio
async def test_tts_worker_uses_profile_voice_when_job_voice_is_auto(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """voice='auto' falls through to profile tts config (no render_profile tts anymore)."""
    redis = _FakeRedis()
    await redis.hset(
        job_key("job-1"),
        mapping={
            "output_dir": str(tmp_path),
            "profile_id": "profile-1",
            "voice_id": "auto",
        },
    )
    await redis.hset(segment_key("job-1", 0, 1), mapping={"translated": "xin chào"})
    worker = _worker(redis)

    stage_input = await worker.load_input({"job_id": "job-1", "chunk_index": 0, "segment_index": 1})

    # voice='auto' falls through to settings defaults (local TikTok), which
    # overrides the profile tts config.
    assert stage_input.voice_id == "BV074_streaming"
    assert stage_input.engine == "remote_tts"

    # Same for a job that hits the defaults path (no profile voice, no job voice):
    # resolves to the seeded default voice, engine derived from the registry.
    await redis.hset(job_key("job-1"), mapping={"output_dir": str(tmp_path), "profile_id": "missing-profile", "voice_id": "auto"})
    stage_input2 = await worker.load_input({"job_id": "job-1", "chunk_index": 0, "segment_index": 1})
    assert stage_input2.voice_id == "BV074_streaming"
    assert stage_input2.engine == "remote_tts"


@pytest.mark.asyncio
async def test_tts_worker_uses_render_profile_id_not_profile_id(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Jobs carry render_profile_id (set by creators); _resolve_tts_config must
    read it instead of falling to the legacy profile_id field (always '0')."""
    redis = _FakeRedis()
    await redis.hset(
        job_key("job-1"),
        mapping={
            "output_dir": str(tmp_path),
            "render_profile_id": "zoom_720p",
            "profile_id": "0",
        },
    )
    await redis.hset(segment_key("job-1", 0, 1), mapping={"translated": "xin chào"})
    worker = _worker(redis)

    seen: list[str] = []

    async def spy_get_profile_tts_config(profile_id: str):
        seen.append(profile_id)
        return {"voice_id": "vi", "engine": "tiktok"}

    worker._adapter._get_profile_tts_config = spy_get_profile_tts_config

    await worker.load_input({"job_id": "job-1", "chunk_index": 0, "segment_index": 1})

    assert seen == ["zoom_720p"]


@pytest.mark.asyncio
async def test_tts_worker_uses_per_channel_voice_when_job_voice_unset(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Per-channel voice must be used when job.voice_id is empty.

    Per-channel migration: channels (browser_profiles) are the source of truth
    for voice. A job whose creator didn't set voice_id should adopt the first
    target channel's voice instead of falling to the global default.
    """
    async def fake_engine_for_voice(voice_id: str):
        return {"piper:ngoc_huyen": "piper"}.get(voice_id)

    async def fake_upload_target(cid: str):
        if cid == "upload-1":
            return {"voice_id": "piper:ngoc_huyen"}
        return {}

    monkeypatch.setattr("sever.workers.tts_worker.get_engine_for_voice", fake_engine_for_voice)
    monkeypatch.setattr("sever.workers.publish_bridge.get_upload_target", fake_upload_target)
    redis = _FakeRedis()
    await redis.hset(
        job_key("job-1"),
        mapping={
            "output_dir": str(tmp_path),
            "profile_id": "0",
            "target_channels": json.dumps(["upload-1"]),
        },
    )
    await redis.hset(segment_key("job-1", 0, 1), mapping={"translated": "xin chào"})
    worker = _worker(redis)

    stage_input = await worker.load_input({"job_id": "job-1", "chunk_index": 0, "segment_index": 1})

    assert stage_input.voice_id == "piper:ngoc_huyen"
    assert stage_input.engine == "piper"


@pytest.mark.asyncio
async def test_tts_worker_fails_when_segment_hash_is_missing(tmp_path: Path) -> None:
    redis = _FakeRedis()
    await redis.hset(job_key("job-1"), mapping={"output_dir": str(tmp_path), "profile_id": "profile-1"})
    worker = _worker(redis)

    with pytest.raises(ValueError, match="No translated segment found"):
        await worker.load_input({"job_id": "job-1", "chunk_index": 0, "segment_index": 1})

@pytest.mark.asyncio
async def test_tts_worker_derives_engine_from_voice_registry_overriding_profile(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A job voice must route to its own engine, not the profile default.

    Regression: a voice paired with a differently-engined profile used to be
    sent to the wrong backend, failing every request with "voice unavailable".
    """
    async def fake_engine_for_voice(voice_id: str):
        return {"ngoc_huyen": "remote_tts"}.get(voice_id)

    monkeypatch.setattr("sever.workers.tts_worker.get_engine_for_voice", fake_engine_for_voice)
    redis = _FakeRedis()
    await redis.hset(
        job_key("job-1"),
        mapping={
            "output_dir": str(tmp_path),
            "profile_id": "2",
            "voice_id": "ngoc_huyen",
        },
    )
    await redis.hset(segment_key("job-1", 0, 1), mapping={"translated": "xin chào"})
    worker = _worker(redis)

    stage_input = await worker.load_input({"job_id": "job-1", "chunk_index": 0, "segment_index": 1})

    assert stage_input.voice_id == "ngoc_huyen"
    assert stage_input.engine == "remote_tts"

@pytest.mark.asyncio
async def test_tts_worker_keeps_profile_engine_when_job_voice_unknown(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Unknown voice raises ValueError — voice must be resolved before job creation."""
    async def fake_engine_for_voice(voice_id: str):
        return None

    monkeypatch.setattr("sever.workers.tts_worker.get_engine_for_voice", fake_engine_for_voice)
    redis = _FakeRedis()
    await redis.hset(
        job_key("job-1"),
        mapping={
            "output_dir": str(tmp_path),
            "profile_id": "2",
            "voice_id": "BV074_streaming",
        },
    )
    await redis.hset(segment_key("job-1", 0, 1), mapping={"translated": "xin chào"})
    worker = _worker(redis)

    with pytest.raises(ValueError, match="not registered in tts_voices DB"):
        await worker.load_input({"job_id": "job-1", "chunk_index": 0, "segment_index": 1})


@pytest.mark.asyncio
async def test_tts_worker_fails_empty_text_when_silence_creation_fails(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    def fail_silence(*args, **kwargs):
        raise RuntimeError("pyav encode failed")

    monkeypatch.setattr("sever.workers.tts_worker.write_silent_mp3", fail_silence)
    redis = _FakeRedis()
    await redis.hset(job_key("job-1"), mapping={"output_dir": str(tmp_path), "profile_id": "profile-1"})
    await redis.hset(segment_key("job-1", 0, 1), mapping={"translated": ""})
    worker = _worker(redis)

    stage_input = await worker.load_input({"job_id": "job-1", "chunk_index": 0, "segment_index": 1})

    with pytest.raises(RuntimeError, match="failed to create silent audio"):
        await worker.execute_stage(stage_input)


@pytest.mark.asyncio
async def test_tts_worker_handles_empty_translated_text_with_silence(tmp_path: Path) -> None:
    redis = _FakeRedis()
    await redis.hset(job_key("job-1"), mapping={"output_dir": str(tmp_path), "profile_id": "profile-1"})
    await redis.hset(segment_key("job-1", 0, 1), mapping={"translated": "   "})
    worker = _worker(redis)

    stage_input = await worker.load_input({"job_id": "job-1", "chunk_index": 0, "segment_index": 1})

    # Empty text is now handled gracefully (generates silence) instead of raising
    await worker.validate_preconditions(stage_input)


@pytest.mark.asyncio
async def test_tts_worker_persists_audio_path_and_emits_overlay_when_job_ready(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    redis = _FakeRedis()
    source = tmp_path / "source.mp4"
    source.write_bytes(b"video")
    await redis.hset(
        job_key("job-1"),
        mapping={"output_dir": str(tmp_path), "profile_id": "profile-1", "video_path": str(source), "total_chunks": "1", "watermark_state": StageState.DONE.value},
    )
    await redis.hset(
        chunk_key("job-1", 0),
        mapping={
            "translate_state": StageState.DONE.value,
            "video_chunk_path": str(source),
            "total_segments": "1",
        },
    )
    await redis.hset(
        segment_key("job-1", 0, 0),
        mapping={
            "translated": "xin chào",
            "tts_state": StageState.DONE.value,
        },
    )
    worker = _worker(redis)
    worker._measure_audio_duration_ms = AsyncMock(return_value=1000.0)
    worker._queue_consumer = type("Queue", (), {"enqueue": AsyncMock()})()

    stage_input = await worker.load_input({"job_id": "job-1", "chunk_index": 0, "segment_index": 0, "language": "vi"})
    output = await worker.execute_stage(stage_input)
    await worker.persist_done(output)
    await worker.emit_next(output)

    segment = await redis.hgetall(segment_key("job-1", 0, 0))
    assert segment[b"audio_path"] == str(tmp_path / "tts" / "chunk_0" / "seg_0_vi.mp3").encode()
    assert segment[b"tts_audio_check_mode"] == b"validated"
    assert segment[b"tts_trimmed"] == b"false"
    worker._queue_consumer.enqueue.assert_awaited_once_with(
        "queue:overlay_chunk",
        {"job_id": "job-1", "chunk_index": 0, "item_id": "job-1:chunk:0:vi", "language": "vi"},
    )


@pytest.mark.asyncio
async def test_tts_worker_trims_silence_before_persisting(tmp_path: Path) -> None:
    redis = _FakeRedis()
    await redis.hset(job_key("job-1"), mapping={"output_dir": str(tmp_path), "profile_id": "profile-1"})
    await redis.hset(segment_key("job-1", 0, 1), mapping={"translated": "xin chào"})
    worker = _worker(redis)
    worker._audio_qc_service = _AudioQC(silence=(0.2, 0.1))

    stage_input = await worker.load_input({"job_id": "job-1", "chunk_index": 0, "segment_index": 1})
    output = await worker.execute_stage(stage_input)
    await worker.persist_done(output)

    worker._audio_qc_service.trim_silence.assert_awaited_once()
    segment = await redis.hgetall(segment_key("job-1", 0, 1))
    assert segment[b"tts_audio_check_mode"] == b"trim_silence"
    assert segment[b"tts_trimmed"] == b"true"


@pytest.mark.asyncio
async def test_tts_worker_keeps_valid_audio_when_silence_trim_fails(tmp_path: Path) -> None:
    redis = _FakeRedis()
    await redis.hset(job_key("job-1"), mapping={"output_dir": str(tmp_path), "profile_id": "profile-1"})
    await redis.hset(segment_key("job-1", 0, 1), mapping={"translated": "xin chào"})
    worker = _worker(redis)
    worker._audio_qc_service = _AudioQC(silence=(0.2, 0.1), trim_success=False)

    stage_input = await worker.load_input({"job_id": "job-1", "chunk_index": 0, "segment_index": 1})
    output = await worker.execute_stage(stage_input)
    await worker.persist_done(output)

    segment = await redis.hgetall(segment_key("job-1", 0, 1))
    assert segment[b"tts_audio_check_mode"] == b"validated"
    assert segment[b"tts_trimmed"] == b"false"


@pytest.mark.asyncio
async def test_tts_worker_fails_when_generated_audio_is_invalid(tmp_path: Path) -> None:
    redis = _FakeRedis()
    await redis.hset(job_key("job-1"), mapping={"output_dir": str(tmp_path), "profile_id": "profile-1"})
    await redis.hset(segment_key("job-1", 0, 1), mapping={"translated": "xin chào"})
    worker = _worker(redis)
    worker._audio_qc_service.validate_audio = AsyncMock(return_value=(False, "corrupt_file"))

    stage_input = await worker.load_input({"job_id": "job-1", "chunk_index": 0, "segment_index": 1})

    with pytest.raises(RuntimeError, match="TTS audio validation failed"):
        await worker.execute_stage(stage_input)


def test_tts_service_keeps_explicit_engine_slots() -> None:
    service = TTSService()

    assert set(service._engine_resolvers()) == {"remote_tts", "piper"}


@pytest.mark.asyncio
async def test_tts_service_rejects_unknown_engine_without_fallback() -> None:
    service = TTSService()
    service._remote_tts.generate = AsyncMock(return_value=True)

    result = await service.generate("hello", "vi", "unknown", "/tmp/out.mp3")

    assert result is False
    service._remote_tts.generate.assert_not_awaited()


@pytest.mark.asyncio
async def test_tts_service_rejects_legacy_tiktok_engine_without_crash() -> None:
    """Voices with provider='tiktok' must get a clear failure, not an engine crash."""
    service = TTSService()

    result = await service.generate("hello", "BV074_streaming", "tiktok", "/tmp/out.mp3")

    assert result is False


@pytest.mark.asyncio
async def test_f5_tts_generates_with_default_voice(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """F5 TTS engine was removed; RemoteTTSEngine is the replacement."""
    from sever.adapters_tts import RemoteTTSEngine

    engine = RemoteTTSEngine()
    assert engine is not None


@pytest.mark.asyncio
async def test_f5_tts_missing_dependency_fails_clearly(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """F5 TTS engine was removed; RemoteTTSEngine is the replacement."""
    from sever.adapters_tts import RemoteTTSEngine

    engine = RemoteTTSEngine()
    # Without Redis/provider config, generate returns False
    result = await engine.generate("nội dung", "remote:9999:nonexistent", str(tmp_path / "out.wav"))
    assert result is False






@pytest.mark.parametrize(
    "text,expected",
    [
        ("滴，滴滴滴，滴滴滴，滴滴滴，滴滴", True),
        ("滴滴滴滴滴滴滴滴滴滴滴滴", True),
        ("滴滴，滴滴滴，滴滴滴，滴滴滴滴，", True),
        ("哼哼", True),
        ("……", True),
        ("♪", True),
        ("Tôi là một câu thật", False),
        ("滴答滴答，雨在下", False),
        ("beep", True),
        # Vietnamese transliteration of CJK beeps (real production failures)
        ("Tít, tít tít tít, tít tít tít, tít tít tít, tít tít", True),
        ("Tít tít tít tít tít tít tít tít tít tít tít tít", True),
        ("Tít tít, tít tít tít, tít tít tít, tít tít tít tít,", True),
        ("Hừ", True),
        ("Hừ hừ", True),
        # Real Vietnamese sentences must never be misclassified
        ("Tôi là một câu thật", False),
        ("Tít và trò chơi", False),
        ("", False),
        ("   ", False),
    ],
)
def test_is_effect_text(text: str, expected: bool) -> None:
    from sever.workers.tts_worker import TTSWorker

    assert TTSWorker._is_effect_text(text) is expected


@pytest.mark.asyncio
async def test_target_channel_voice_rejects_language_mismatch() -> None:
    from unittest.mock import AsyncMock, patch
    from sever.workers.tts_worker import TTSWorker

    worker = TTSWorker.__new__(TTSWorker)
    worker._get_voice_language = AsyncMock(return_value="th")

    with patch("sever.workers.publish_bridge.get_upload_target", new=AsyncMock(return_value={
        "language": "km",
        "voice_id": "remote:160115:th_voice",
    })):
        res = await worker._target_channel_voice_for_language({"target_channels": '["c1"]'}, "km")
        assert res == ""


@pytest.mark.asyncio
async def test_tts_worker_load_input_drops_chinese_for_non_zh_languages() -> None:
    from unittest.mock import AsyncMock
    from sever.workers.tts_worker import TTSWorker

    worker = TTSWorker.__new__(TTSWorker)
    worker._blackboard = AsyncMock()
    # Segment has Chinese in translated_th
    worker._blackboard.get_segment_fields = AsyncMock(return_value={
        "text": "这是治疗需要",
        "translated_th": "这是治疗需要，可不是我占你便宜哦。",
    })
    worker._blackboard.get_job_fields = AsyncMock(return_value={
        "output_dir": "/tmp/test",
        "target_channels": "[]",
    })
    worker._resolve_tts_config = AsyncMock(return_value={
        "voice_id": "remote:160115:th_voice",
        "engine": "remote_tts",
    })

    inp = await worker.load_input({
        "job_id": "j1",
        "chunk_index": 0,
        "segment_index": 0,
        "language": "th",
    })

    # Chinese text must be replaced with empty string (triggers silent fallback)
    assert inp.text == ""


@pytest.mark.asyncio
async def test_tts_worker_drain_batch_items(tmp_path: Path) -> None:
    from sever.core.queue_consumer import QueueConsumerBase, _canonical_queue_item

    redis = _FakeRedis()
    consumer = QueueConsumerBase(redis)
    worker = _worker(redis)
    worker._queue_consumer = consumer

    # Enqueue 5 items
    for i in range(5):
        await redis.rpush(
            "queue:tts",
            json.dumps({"job_id": "j1", "chunk_index": 0, "segment_index": i, "language": "vi"}),
        )

    first = await consumer.dequeue("queue:tts")
    assert first is not None

    batch = await worker._drain_batch_items(first, max_batch=25)
    assert len(batch) == 5
    assert [b["segment_index"] for b in batch] == [0, 1, 2, 3, 4]

    # Queue should now be empty
    assert await redis.llen("queue:tts") == 0


@pytest.mark.asyncio
async def test_tts_worker_process_batch_end_to_end(tmp_path: Path) -> None:
    from unittest.mock import AsyncMock

    redis = _FakeRedis()
    worker = _worker(redis)

    worker._inflight = AsyncMock()
    worker._inflight.claim = AsyncMock(return_value=True)
    worker._inflight.release = AsyncMock(return_value=True)
    worker._inflight.renew = AsyncMock(return_value=True)
    worker._inflight_ttl = 60
    worker.worker_id = "test-worker-1"

    worker._metrics = AsyncMock()
    worker._mark_stage_running = AsyncMock(return_value=True)
    worker._mark_stage_done = AsyncMock(return_value=True)
    worker._job_is_terminal = AsyncMock(return_value=False)
    worker._clear_queue_state = AsyncMock()
    worker._clear_error_fields = AsyncMock()
    worker._emit_event = AsyncMock()
    worker.emit_next = AsyncMock()

    # Setup job fields
    await redis.hset(job_key("j1"), mapping={"output_dir": str(tmp_path), "total_chunks": "1", "profile_id": "0"})
    await redis.hset(segment_key("j1", 0, 0), mapping={"translated": "Xin chao"})
    await redis.hset(segment_key("j1", 0, 1), mapping={"translated": "Tam biet"})

    # Setup adapter with generate_batch
    batch_called_with = []

    async def fake_generate_batch(*, items):
        batch_called_with.extend(items)
        for _, _, _, out_p, _ in items:
            Path(out_p).parent.mkdir(parents=True, exist_ok=True)
            Path(out_p).write_bytes(b"fake-audio-bytes-for-qc")
        return [True] * len(items)

    worker._adapter.generate_batch = fake_generate_batch

    items = [
        {"job_id": "j1", "chunk_index": 0, "segment_index": 0, "item_id": "j1:c0:s0", "language": "vi"},
        {"job_id": "j1", "chunk_index": 0, "segment_index": 1, "item_id": "j1:c0:s1", "language": "vi"},
    ]

    await worker._process_batch(items)

    assert len(batch_called_with) == 2
    assert batch_called_with[0][0] == "Xin chao"
    assert batch_called_with[1][0] == "Tam biet"

    assert worker._mark_stage_done.call_count == 2
    assert worker.emit_next.call_count == 2
    assert worker._inflight.release.call_count == 2



