import pytest

from sever.services.tts_service import DEFAULT_REMOTE_TTS_VOICE


@pytest.mark.asyncio
async def test_tts_service_rejects_legacy_tiktok_engine_with_operator_error(monkeypatch, tmp_path):
    from sever.services import tts_service
    from sever.services.tts_service import TTSService

    errors = []
    monkeypatch.setattr(
        tts_service.logger, "error", lambda msg, *a: errors.append(msg % a if a else msg)
    )

    service = TTSService()
    result = await service.generate("hello", "BV074_streaming", "tiktok", str(tmp_path / "out.mp3"))

    assert result is False
    assert any("removed" in e and "BV074_streaming" in e for e in errors)


@pytest.mark.asyncio
async def test_tts_service_rejects_unknown_engine_without_fallback() -> None:
    from unittest.mock import AsyncMock

    from sever.services.tts_service import TTSService

    service = TTSService()
    service._remote_tts.generate = AsyncMock(return_value=True)

    result = await service.generate("hello", "vi", "unknown", "/tmp/out.mp3")

    assert result is False
    service._remote_tts.generate.assert_not_awaited()


def test_tts_adapter_passes_redis_to_tts_service(monkeypatch):
    from sever.adapters_tts import TTSAdapter

    redis = object()
    captured = []

    class Service:
        _remote_tts = object()

    def fake_get_tts_service(*, redis=None):
        captured.append(redis)
        return Service()

    monkeypatch.setattr("sever.adapters_tts.get_tts_service", fake_get_tts_service)

    adapter = TTSAdapter(redis=redis)
    generator, voice = adapter._resolve_remote_tts(DEFAULT_REMOTE_TTS_VOICE)

    assert generator is Service._remote_tts
    assert voice == DEFAULT_REMOTE_TTS_VOICE
    assert captured == [redis]


@pytest.mark.asyncio
async def test_piper_engine_generate_success(tmp_path):
    from unittest.mock import patch

    from sever.adapters_tts import PiperEngine

    engine = PiperEngine()
    out = str(tmp_path / "seg.mp3")

    with patch.object(engine, "_load_voice", return_value=object()) as load, \
         patch.object(engine, "_synthesize_to_file") as synth:
        result = await engine.generate("xin chào", "piper:ngoc_huyen", out)

    assert result is True
    load.assert_called_once_with("ngoc_huyen")
    synth.assert_called_once()
    assert synth.call_args[0][1] == "xin chào"
    assert synth.call_args[0][2] == out


@pytest.mark.asyncio
async def test_piper_engine_generate_returns_false_on_missing_model(tmp_path):
    from sever.adapters_tts import PiperEngine

    engine = PiperEngine()
    result = await engine.generate("xin chào", "piper:does_not_exist", str(tmp_path / "o.mp3"))

    assert result is False


@pytest.mark.asyncio
async def test_tts_service_routes_piper_engine_to_piper_generator(tmp_path):
    from unittest.mock import AsyncMock

    from sever.services.tts_service import TTSService

    service = TTSService()
    service._piper.generate = AsyncMock(return_value=True)
    service._remote_tts.generate = AsyncMock(return_value=True)

    result = await service.generate("xin chào", "piper:ngoc_huyen", "piper", str(tmp_path / "o.mp3"))

    assert result is True
    service._piper.generate.assert_awaited_once()
    service._remote_tts.generate.assert_not_awaited()


@pytest.mark.asyncio
async def test_tts_worker_constructs_default_adapter_with_redis():
    from sever.workers.tts_worker import TTSWorker

    redis = object()
    worker = object.__new__(TTSWorker)

    TTSWorker.__init__(
        worker,
        redis=redis,
        blackboard=object(),
        queue_consumer=object(),
        heartbeat=object(),
        inflight=object(),
        metrics=object(),
        stage="tts",
        queue_name="queue:tts",
        worker_id="tts-test",
    )

    assert worker._adapter._redis is redis
