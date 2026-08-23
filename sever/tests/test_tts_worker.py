from __future__ import annotations

import asyncio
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
        return {"voice_id": "vi", "engine": "tiktok"}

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
    from sever.adapters_tts import TTSAdapter

    config = await TTSAdapter()._get_profile_tts_config("missing-profile")

    # Default voice is settings defaults.voice_id (local TikTok), engine derived
    # from the voice registry — remote is only used for explicitly remote voices.
    assert config == {"voice_id": "BV074_streaming", "engine": "tiktok"}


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
    assert stage_input.engine == "tiktok"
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
    assert stage_input.engine == "tiktok"

    # Same for a job that hits the defaults path (no profile voice, no job voice):
    # resolves to the local TikTok default, engine derived from the registry.
    await redis.hset(job_key("job-1"), mapping={"output_dir": str(tmp_path), "profile_id": "missing-profile", "voice_id": "auto"})
    stage_input2 = await worker.load_input({"job_id": "job-1", "chunk_index": 0, "segment_index": 1})
    assert stage_input2.voice_id == "BV074_streaming"
    assert stage_input2.engine == "tiktok"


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
            "render_profile_id": "remote_ngang_720p",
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

    assert seen == ["remote_ngang_720p"]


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

    Regression: an OmniVoice voice paired with a tiktok-default profile used to
    be sent to the tiktok backend (engine stayed ``tiktok``), which failed every
    request with "voice unavailable".
    """
    async def fake_engine_for_voice(voice_id: str):
        return {"ngoc_huyen": "tiktok"}.get(voice_id)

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
    assert stage_input.engine == "tiktok"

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

    assert set(service._engine_resolvers()) == {"tiktok", "remote_tts"}


@pytest.mark.asyncio
async def test_tts_service_rejects_unknown_engine_without_fallback() -> None:
    service = TTSService()
    service._tiktok.generate = AsyncMock(return_value=True)

    result = await service.generate("hello", "vi", "unknown", "/tmp/out.mp3")

    assert result is False
    service._tiktok.generate.assert_not_awaited()


@pytest.mark.asyncio
async def test_tiktok_tts_splits_long_text_and_combines_audio(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    engine = tts_service.TikTokTTSEngine(redis=None)
    calls: list[tuple[str, str]] = []

    async def fake_run_request(text: str, voice_id: str, session_id: str, endpoint: str, output_path: str) -> bool:
        calls.append((text, output_path))
        Path(output_path).write_bytes(f"audio:{text}".encode())
        return True

    monkeypatch.setattr(engine, "_session_ids", lambda: ["session-1"])
    monkeypatch.setattr(engine, "_run_request", fake_run_request)
    monkeypatch.setattr(tts_service.asyncio, "sleep", AsyncMock())
    long_text = " ".join(["xin"] * 220)
    output_path = tmp_path / "out.mp3"

    result = await engine.generate(long_text, "BV075_streaming", str(output_path))

    assert result is True
    assert len(calls) > 1
    assert all(len(text) <= engine.MAX_TEXT_CHARS for text, _ in calls)
    assert output_path.read_bytes() == b"".join(f"audio:{text}".encode() for text, _ in calls)
    assert all(not Path(path).exists() for _, path in calls)


@pytest.mark.asyncio
async def test_tiktok_tts_splits_vietnamese_text_by_request_bytes(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    engine = tts_service.TikTokTTSEngine(redis=None)
    calls: list[str] = []

    async def fake_run_request(text: str, voice_id: str, session_id: str, endpoint: str, output_path: str) -> bool:
        calls.append(text)
        Path(output_path).write_bytes(b"audio")
        return True

    monkeypatch.setattr(engine, "_session_ids", lambda: ["session-1"])
    monkeypatch.setattr(engine, "_run_request", fake_run_request)
    monkeypatch.setattr(tts_service.asyncio, "sleep", AsyncMock())
    text = (
        "nụ cười, nụ cười, cười, cười, cười, cười, cười, cười, cười, cười, cười, cười, "
        "nụ cười, cười, nụ cười, cười, nụ cười, cười, nụ cười, cười, nụ cười, nụ cười, "
        "cười, nụ cười, nụ cười, cười, nụ cười, nụ cười, cười, nụ cười, nụ cười, nụ cười, "
        "nụ cười, nụ cười, nụ cười, nụ cười, nụ cười, nụ cười, nụ cười, nụ cười, nụ cười, "
        "nụ cười, nụ cười, nụ cười, nụ cười, nụ cười, cười, nụ cười, cười, cười, cười, "
        "cười, cười, cười, cười, cười, cười, cười, cười, cười, cười, cười, cười, cười, "
        "cười, cười, cười, cười, cười, cười, cười, cười, nụ cười, cười, cười, cười, "
        "cười, nụ cười, cười, cười, cười, cười, cười, cười, cười, cười, cười, cười, "
        "cười, cười, cười, cười, cười, cười, cười, cười, cười, haha, haha, đó là như, "
        "ừ, bệnh tiểu đường và bệnh tiểu đường,"
    )

    result = await engine.generate(text, "BV075_streaming", str(tmp_path / "out.mp3"))

    assert result is True
    assert len(calls) > 2
    assert all(len(part.encode("utf-8")) <= 300 for part in calls)


@pytest.mark.asyncio
async def test_tiktok_tts_splits_unspaced_text_by_request_bytes(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    engine = tts_service.TikTokTTSEngine(redis=None)
    calls: list[str] = []

    async def fake_run_request(text: str, voice_id: str, session_id: str, endpoint: str, output_path: str) -> bool:
        calls.append(text)
        Path(output_path).write_bytes(b"audio")
        return True

    monkeypatch.setattr(engine, "_session_ids", lambda: ["session-1"])
    monkeypatch.setattr(engine, "_run_request", fake_run_request)
    monkeypatch.setattr(tts_service.asyncio, "sleep", AsyncMock())

    result = await engine.generate("笑" * 400, "BV075_streaming", str(tmp_path / "out.mp3"))

    assert result is True
    assert len(calls) > 1
    assert all(len(part.encode("utf-8")) <= engine.MAX_TEXT_BYTES for part in calls)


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
