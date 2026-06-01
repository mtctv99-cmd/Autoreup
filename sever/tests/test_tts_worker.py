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
        return {"voice_id": "vi", "engine": "gtts"}

    async def generate_audio(self, *, text: str, voice_id: str, engine: str, output_path: str) -> bool:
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
async def test_tts_adapter_defaults_to_tiktok_female_voice_when_profile_is_missing() -> None:
    from sever.adapters_tts import TTSAdapter

    config = await TTSAdapter()._get_profile_tts_config("missing-profile")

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

    stage_input = await worker.load_input({"job_id": "job-1", "chunk_index": 0, "segment_index": 1})

    assert stage_input.text == "xin chào"
    assert stage_input.voice_id == "vi"
    assert stage_input.engine == "gtts"
    assert stage_input.output_path == str(tmp_path / "tts" / "chunk_0" / "seg_1.mp3")


@pytest.mark.asyncio
async def test_tts_worker_uses_render_profile_voice_when_job_voice_is_auto(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    async def fake_render_profile(profile_id: str):
        assert profile_id == "shorts"
        return {"tts": {"voice_id": "vi-VN-HoaiMyNeural", "engine": "edge"}}

    monkeypatch.setattr("sever.workers.tts_worker.get_render_profile", fake_render_profile)
    redis = _FakeRedis()
    await redis.hset(
        job_key("job-1"),
        mapping={
            "output_dir": str(tmp_path),
            "profile_id": "profile-1",
            "render_profile_id": "shorts",
            "voice_id": "auto",
        },
    )
    await redis.hset(segment_key("job-1", 0, 1), mapping={"translated": "xin chào"})
    worker = _worker(redis)

    stage_input = await worker.load_input({"job_id": "job-1", "chunk_index": 0, "segment_index": 1})

    assert stage_input.voice_id == "vi-VN-HoaiMyNeural"
    assert stage_input.engine == "edge"


@pytest.mark.asyncio
async def test_tts_worker_uses_render_profile_engine_when_voice_is_auto(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    async def fake_render_profile(profile_id: str):
        assert profile_id == "shorts"
        return {"tts": {"voice_id": "auto", "engine": "f5"}}

    monkeypatch.setattr("sever.workers.tts_worker.get_render_profile", fake_render_profile)
    redis = _FakeRedis()
    await redis.hset(
        job_key("job-1"),
        mapping={
            "output_dir": str(tmp_path),
            "profile_id": "profile-1",
            "render_profile_id": "shorts",
            "voice_id": "auto",
        },
    )
    await redis.hset(segment_key("job-1", 0, 1), mapping={"translated": "xin chào"})
    worker = _worker(redis)

    stage_input = await worker.load_input({"job_id": "job-1", "chunk_index": 0, "segment_index": 1})

    assert stage_input.voice_id == "ngoc_huyen"
    assert stage_input.engine == "f5"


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
        return {"ngoc_huyen_omni": "omnivoice"}.get(voice_id)

    monkeypatch.setattr("sever.workers.tts_worker.get_engine_for_voice", fake_engine_for_voice)
    redis = _FakeRedis()
    await redis.hset(
        job_key("job-1"),
        mapping={
            "output_dir": str(tmp_path),
            "profile_id": "2",
            "voice_id": "ngoc_huyen_omni",
        },
    )
    await redis.hset(segment_key("job-1", 0, 1), mapping={"translated": "xin chào"})
    worker = _worker(redis)

    stage_input = await worker.load_input({"job_id": "job-1", "chunk_index": 0, "segment_index": 1})

    assert stage_input.voice_id == "ngoc_huyen_omni"
    assert stage_input.engine == "omnivoice"

@pytest.mark.asyncio
async def test_tts_worker_keeps_profile_engine_when_job_voice_unknown(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Unknown voice falls back to the profile/default engine instead of guessing."""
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

    stage_input = await worker.load_input({"job_id": "job-1", "chunk_index": 0, "segment_index": 1})

    assert stage_input.voice_id == "BV074_streaming"
    # _Adapter profile config returns engine="gtts"; unknown voice keeps it.
    assert stage_input.engine == "gtts"


@pytest.mark.asyncio
async def test_tts_worker_fails_empty_text_when_silence_creation_fails(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    async def fail_exec(*args, **kwargs):
        raise OSError("ffmpeg missing")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fail_exec)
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
        mapping={"output_dir": str(tmp_path), "profile_id": "profile-1", "video_path": str(source), "total_chunks": "1"},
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

    stage_input = await worker.load_input({"job_id": "job-1", "chunk_index": 0, "segment_index": 0})
    output = await worker.execute_stage(stage_input)
    await worker.persist_done(output)
    await worker.emit_next(output)

    segment = await redis.hgetall(segment_key("job-1", 0, 0))
    assert segment[b"audio_path"] == str(tmp_path / "tts" / "chunk_0" / "seg_0.mp3").encode()
    assert segment[b"tts_audio_check_mode"] == b"validated"
    assert segment[b"tts_trimmed"] == b"false"
    worker._queue_consumer.enqueue.assert_awaited_once_with(
        "queue:overlay_chunk",
        {"job_id": "job-1", "chunk_index": 0, "item_id": "job-1:chunk:0"},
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

    assert set(service._engine_resolvers()) == {"tiktok", "edge", "gtts", "f5", "omnivoice"}


@pytest.mark.asyncio
async def test_tts_service_rejects_unknown_engine_without_fallback() -> None:
    service = TTSService()
    service._edge.generate = AsyncMock(return_value=True)

    result = await service.generate("hello", "vi", "unknown", "/tmp/out.mp3")

    assert result is False
    service._edge.generate.assert_not_awaited()


@pytest.mark.asyncio
async def test_tts_service_gtts_maps_voice_to_language(tmp_path: Path) -> None:
    service = TTSService()
    generator = AsyncMock(return_value=True)
    service._gtts._generate_audio = generator

    result = await service.generate("xin chào", "vi_female_1", "gtts", str(tmp_path / "out.mp3"))

    assert result is True
    generator.assert_awaited_once_with("xin chào", "vi", str(tmp_path / "out.mp3"))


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
    root = tmp_path / "f5-vivoice"
    voice_dir = root / "f5_voice_refs" / "ngoc_huyen"
    model_dir = root / "model"
    vocos_dir = root / "vocos-mel-24khz"
    voice_dir.mkdir(parents=True)
    model_dir.mkdir(parents=True)
    vocos_dir.mkdir(parents=True)
    (voice_dir / "ref.wav").write_bytes(b"wav")
    (voice_dir / "ref.txt").write_text("xin chào", encoding="utf-8")
    (model_dir / "model_last.pt").write_bytes(b"model")
    (model_dir / "vocab.txt").write_text("a", encoding="utf-8")
    (vocos_dir / "pytorch_model.bin").write_bytes(b"vocos")

    calls = []

    class FakeF5TTS:
        def __init__(self, **kwargs):
            calls.append(("init", kwargs))

        def infer(self, **kwargs):
            calls.append(("infer", kwargs))
            Path(kwargs["file_wave"]).write_bytes(b"wav-audio")
            return b"audio", 24000, None

    def fake_convert(wav_path: Path, output_path: Path) -> None:
        calls.append(("convert", {"wav_path": str(wav_path), "output_path": str(output_path)}))
        output_path.write_bytes(wav_path.read_bytes().replace(b"wav", b"mp3"))

    monkeypatch.setenv("SEVER_F5_TTS_ROOT", str(root))
    monkeypatch.setattr(tts_service, "_import_f5_tts_class", lambda: FakeF5TTS)
    monkeypatch.setattr(tts_service.F5TTSEngine, "_convert_wav_to_output", staticmethod(fake_convert))

    engine = tts_service.F5TTSEngine()
    output = tmp_path / "out.mp3"

    assert await engine.generate("nội dung", "ngoc_huyen", str(output)) is True
    assert output.read_bytes() == b"mp3-audio"
    assert calls[0][1]["ckpt_file"] == str(model_dir / "model_last.pt")
    assert calls[0][1]["vocab_file"] == str(model_dir / "vocab.txt")
    assert calls[0][1]["vocoder_local_path"] == str(vocos_dir)
    assert calls[1][1]["ref_file"] == str(voice_dir / "ref.wav")
    assert calls[1][1]["ref_text"] == "xin chào"
    assert calls[1][1]["gen_text"] == "nội dung"
    assert calls[1][1]["file_wave"].endswith(".wav")
    assert calls[2][0] == "convert"


@pytest.mark.asyncio
async def test_f5_tts_missing_dependency_fails_clearly(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    root = tmp_path / "f5-vivoice"
    voice_dir = root / "f5_voice_refs" / "ngoc_huyen"
    model_dir = root / "model"
    vocos_dir = root / "vocos-mel-24khz"
    voice_dir.mkdir(parents=True)
    model_dir.mkdir(parents=True)
    vocos_dir.mkdir(parents=True)
    (voice_dir / "ref.wav").write_bytes(b"wav")
    (voice_dir / "ref.txt").write_text("xin chào", encoding="utf-8")
    (model_dir / "model_last.pt").write_bytes(b"model")
    (model_dir / "vocab.txt").write_text("a", encoding="utf-8")
    (vocos_dir / "pytorch_model.bin").write_bytes(b"vocos")

    def raise_import_error():
        raise ModuleNotFoundError("No module named 'f5_tts'")

    monkeypatch.setenv("SEVER_F5_TTS_ROOT", str(root))
    monkeypatch.setattr(tts_service, "_import_f5_tts_class", raise_import_error)

    engine = tts_service.F5TTSEngine()

    with pytest.raises(RuntimeError, match="F5-TTS dependency is not installed"):
        await engine.generate("nội dung", "ngoc_huyen", str(tmp_path / "out.wav"))


@pytest.mark.asyncio
async def test_tts_worker_gpu_owner_lease_acquired_then_renewed() -> None:
    redis = _FakeRedis()
    worker = _worker(redis)
    worker._redis = redis
    worker.worker_id = "tts-A"

    # First call acquires the free lease; second call (same worker) renews it.
    assert await worker._holds_gpu_ownership() is True
    assert await worker._holds_gpu_ownership() is True


@pytest.mark.asyncio
async def test_tts_worker_gpu_lease_blocks_second_worker() -> None:
    redis = _FakeRedis()
    owner = _worker(redis)
    owner._redis = redis
    owner.worker_id = "tts-A"
    other = _worker(redis)
    other._redis = redis
    other.worker_id = "tts-B"

    assert await owner._holds_gpu_ownership() is True
    # A different worker cannot take the lease while the owner holds it.
    assert await other._holds_gpu_ownership() is False


@pytest.mark.asyncio
async def test_tts_worker_defers_gpu_engine_when_not_owner(tmp_path: Path) -> None:
    from sever.workers.tts_worker import TTSGpuBusy

    redis = _FakeRedis()
    # Pre-claim the GPU lease for a different worker so this worker is a non-owner.
    await redis.set("tts:gpu_owner", "tts-OTHER", nx=True, ex=60)

    worker = _worker(redis)
    worker._redis = redis
    worker.worker_id = "tts-SELF"

    stage_input = TTSInput(
        job_id="job-1",
        chunk_index=0,
        segment_index=1,
        text="xin chào",
        voice_id="ngoc_huyen_omni",
        engine="omnivoice",
        output_path=str(tmp_path / "seg.mp3"),
    )

    with pytest.raises(TTSGpuBusy):
        await worker.execute_stage(stage_input)


@pytest.mark.asyncio
async def test_tts_worker_runs_gpu_engine_when_owner(tmp_path: Path) -> None:
    redis = _FakeRedis()
    worker = _worker(redis)
    worker._redis = redis
    worker.worker_id = "tts-A"

    stage_input = TTSInput(
        job_id="job-1",
        chunk_index=0,
        segment_index=1,
        text="xin chào",
        voice_id="ngoc_huyen_omni",
        engine="omnivoice",
        output_path=str(tmp_path / "seg.mp3"),
    )

    # Owner acquires the lease and runs through the adapter (writes fake audio).
    output = await worker.execute_stage(stage_input)
    assert output.audio_path == str(tmp_path / "seg.mp3")
    assert Path(stage_input.output_path).exists()


@pytest.mark.asyncio
async def test_tts_worker_cpu_engine_not_gated_by_gpu_lease(tmp_path: Path) -> None:
    redis = _FakeRedis()
    # GPU lease held by someone else — must NOT affect a CPU/cloud engine.
    await redis.set("tts:gpu_owner", "tts-OTHER", nx=True, ex=60)

    worker = _worker(redis)
    worker._redis = redis
    worker.worker_id = "tts-SELF"

    stage_input = TTSInput(
        job_id="job-1",
        chunk_index=0,
        segment_index=1,
        text="xin chào",
        voice_id="BV074_streaming",
        engine="tiktok",
        output_path=str(tmp_path / "seg.mp3"),
    )

    output = await worker.execute_stage(stage_input)
    assert Path(stage_input.output_path).exists()
    assert output.audio_path == str(tmp_path / "seg.mp3")


@pytest.mark.asyncio
async def test_tts_worker_gpu_defer_requeues_without_retry_increment(tmp_path: Path) -> None:
    from sever.workers.tts_worker import TTSGpuBusy

    redis = _FakeRedis()
    await redis.hset(segment_key("job-1", 0, 1), mapping={"tts_state": "running", "retry_count": "0"})

    worker = _worker(redis)
    worker._redis = redis
    worker.worker_id = "tts-SELF"
    worker._inflight = AsyncMock()
    enqueued: list = []

    class _QC:
        async def enqueue(self, queue_name: str, item: dict) -> None:
            enqueued.append((queue_name, item))

    worker._queue_consumer = _QC()
    worker._gpu_defer_sleep_seconds = 0

    item = {"job_id": "job-1", "chunk_index": 0, "segment_index": 1, "item_id": "seg-1"}
    await worker.handle_controlled_error(item, TTSGpuBusy("busy"))

    # Requeued for the GPU owner, inflight released, retry_count untouched.
    assert enqueued == [("queue:tts", item)]
    worker._inflight.release.assert_awaited_once()
    seg = await redis.hgetall(segment_key("job-1", 0, 1))
    assert seg[b"retry_count"] == b"0"
    assert seg[b"tts_state"] == b"retry_scheduled"
