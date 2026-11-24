from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pydub import AudioSegment
from pydub.generators import Sine

from sever.core.blackboard import BlackboardClient
from sever.core.enums import StageState
from sever.core.keys import chunk_key, job_key
from sever.adapters_stt import STTAdapter, STTTranscriber
from sever.tests.test_blackboard import _FakeRedis
from sever.workers.stt_worker import STTOutput, STTWorker


class _STTAdapter:
    def __init__(self, segments: list[dict]) -> None:
        self.segments = segments

    async def transcribe_chunk(self, audio_path: str):
        return SimpleNamespace(segments=self.segments, num_segments=len(self.segments))


def _segment(text: str, start: float, end: float) -> dict:
    return {
        "text": text,
        "src_text": text,
        "start": start,
        "end": end,
        "duration": round(end - start, 3),
        "start_ms": round(start * 1000.0, 1),
        "end_ms": round(end * 1000.0, 1),
        "duration_ms": round((end - start) * 1000.0, 1),
        "t_start": start,
        "t_end": end,
    }


def _worker(redis: _FakeRedis, segments: list[dict]) -> STTWorker:
    worker = STTWorker.__new__(STTWorker)
    worker._blackboard = BlackboardClient(redis)
    worker._queue_consumer = type("Queue", (), {"enqueue": AsyncMock()})()
    worker._inflight = type("Inflight", (), {"claim": AsyncMock(return_value=True), "release": AsyncMock(), "renew": AsyncMock(return_value=True)})()
    worker._metrics = type(
        "Metrics",
        (),
        {"record_stage_duration": AsyncMock(), "record_stage_error": AsyncMock()},
    )()
    worker._heartbeat = AsyncMock()
    worker.queue_name = "queue:stt"
    worker._event_emitter = None
    worker._adapter = _STTAdapter(segments)
    worker._stt_service = type("STTFileService", (), {
        "save_segments_to_file": AsyncMock(return_value=Path("/tmp/stt.jsonl")),
        "read_segments_from_file": AsyncMock(return_value=[]),
    })()
    worker.stage = "stt"
    worker.worker_id = "stt-test"
    worker._inflight_ttl = 60
    return worker


from unittest.mock import patch
@pytest.mark.asyncio
@patch("sever.core.stage_readiness.check_stage_readiness")
async def test_stt_worker_emits_translate_only(mock_check_readiness) -> None:
    from sever.core.stage_readiness import StageReadiness
    mock_check_readiness.return_value = StageReadiness(True)
    
    worker = STTWorker.__new__(STTWorker)
    worker._blackboard = type("Blackboard", (), {"get_job_fields": AsyncMock(return_value={"target_languages": '["vi"]'})})()
    worker._queue_consumer = type("Queue", (), {"enqueue": AsyncMock()})()
    output = STTOutput(
        job_id="job-1",
        chunk_index=3,
        segments=[{"text": "hello", "start": 0.0, "end": 1.0}],
        output_dir="",
    )

    await worker.emit_next(output)

    item = {
        "job_id": "job-1",
        "item_id": "job-1:translate",
        "language": "vi",
    }
    worker._queue_consumer.enqueue.assert_awaited_once_with("queue:translate", item)



@pytest.mark.asyncio
async def test_stt_empty_segments_are_persisted_and_do_not_fail(tmp_path: Path) -> None:
    redis = _FakeRedis()
    worker = _worker(redis, [])
    audio_path = tmp_path / "chunk.wav"
    audio_path.write_bytes(b"fake wav")
    await redis.hset(
        job_key("job-1"),
        mapping={"output_dir": str(tmp_path)},
    )
    await redis.hset(
        chunk_key("job-1", 0),
        mapping={
            "audio_segment_path": str(audio_path),
            "stt_state": StageState.PENDING.value,
        },
    )

    await worker._process_item({"job_id": "job-1", "chunk_index": 0, "item_id": "job-1:chunk:0"})

    chunk = await redis.hgetall(chunk_key("job-1", 0))
    assert chunk[b"stt_state"] == StageState.DONE.value.encode()
    assert json.loads(chunk[b"segments"].decode()) == []
    assert chunk[b"stt_segments_count"] == b"0"
    assert chunk[b"total_segments"] == b"0"


@pytest.mark.asyncio
async def test_stt_persist_done_writes_segment_counts() -> None:
    redis = _FakeRedis()
    worker = _worker(redis, [])
    output = STTOutput(
        job_id="job-1",
        chunk_index=0,
        segments=[{"text": "hello", "start": 0.0, "end": 1.0}],
        output_dir="",
    )

    await worker.persist_done(output)

    chunk = await redis.hgetall(chunk_key("job-1", 0))
    assert json.loads(chunk[b"segments"].decode()) == output.segments
    assert chunk[b"stt_segments_count"] == b"1"
    assert chunk[b"total_segments"] == b"1"


def test_stt_adapter_adds_existing_funasr_site_packages(monkeypatch, tmp_path: Path) -> None:
    from sever import adapters_stt

    site_packages = tmp_path / "site-packages"
    funasr_package = site_packages / "funasr"
    funasr_package.mkdir(parents=True)
    (funasr_package / "__init__.py").write_text("", encoding="utf-8")
    monkeypatch.setattr(adapters_stt, "_FUNASR_IMPORT_PATHS", (site_packages,))
    monkeypatch.setattr(sys, "path", [])

    adapters_stt._ensure_funasr_import_path()

    assert sys.path == [str(site_packages)]


def test_stt_adapter_adds_existing_tools_dir_to_path(monkeypatch, tmp_path: Path) -> None:
    from sever import adapters_stt

    tools_dir = tmp_path / "data" / "tools"
    tools_dir.mkdir(parents=True)
    (tools_dir / "ffmpeg").write_text("", encoding="utf-8")
    monkeypatch.setattr(adapters_stt, "_TOOLS_PATHS", (tools_dir,))
    monkeypatch.setenv("PATH", "/usr/bin")

    adapters_stt._ensure_media_tool_path()

    assert os.environ["PATH"] == f"{tools_dir}{os.pathsep}/usr/bin"


def test_stt_adapter_uses_model_ids_when_local_models_are_missing(monkeypatch, tmp_path: Path) -> None:
    captured: dict[str, str] = {}

    class FakeAutoModel:
        def __init__(self, **kwargs) -> None:
            captured.update(kwargs)

    fake_funasr = ModuleType("funasr")
    fake_funasr.AutoModel = FakeAutoModel
    monkeypatch.setitem(sys.modules, "funasr", fake_funasr)

    STTTranscriber(model_root=str(tmp_path), device="cpu")

    assert captured["model"] == "iic/speech_seaco_paraformer_large_asr_nat-zh-cn-16k-common-vocab8404-pytorch"
    assert captured["vad_model"] == "iic/speech_fsmn_vad_zh-cn-16k-common-pytorch"
    assert captured["punc_model"] == "iic/punc_ct-transformer_cn-en-common-vocab471067-large"


def test_stt_adapter_idle_eviction_and_reload(monkeypatch, tmp_path: Path) -> None:
    init_count = 0

    class FakeAutoModel:
        def __init__(self, **kwargs) -> None:
            nonlocal init_count
            init_count += 1

        def generate(self, **kwargs) -> list[dict[str, Any]]:
            return [{"text": "hello", "start": 0.0, "end": 1.0}]

    fake_funasr = ModuleType("funasr")
    fake_funasr.AutoModel = FakeAutoModel
    monkeypatch.setitem(sys.modules, "funasr", fake_funasr)
    monkeypatch.setenv("STT_MODEL_IDLE_TIMEOUT", "0.05")  # 50ms for test

    transcriber = STTTranscriber(model_root=str(tmp_path), device="cpu")
    assert init_count == 1
    assert transcriber._model is not None

    # Wait for idle timeout cleanup thread
    time.sleep(0.15)
    assert transcriber._model is None

    # Calling generate re-loads the model
    dummy_wav = tmp_path / "dummy.wav"
    dummy_wav.write_bytes(b"RIFFdummyWAVE")
    res = transcriber.transcribe_chunk(str(dummy_wav))
    assert init_count == 2
    assert len(res) == 1
    transcriber.close()


def test_stt_adapter_drops_low_energy_filler_false_positive(tmp_path: Path) -> None:
    adapter = STTAdapter()
    audio = AudioSegment.silent(duration=2000)
    audio_path = tmp_path / "chunk.wav"
    audio.export(audio_path, format="wav")

    cleaned = adapter._clean_segments_with_audio([_segment("啊", 1.22, 1.46)], str(audio_path))

    assert cleaned == []


def test_stt_adapter_trims_segment_to_nonsilent_audio(tmp_path: Path) -> None:
    adapter = STTAdapter()
    speech = Sine(440).to_audio_segment(duration=500).apply_gain(-6)
    audio = AudioSegment.silent(duration=1000) + speech + AudioSegment.silent(duration=1000)
    audio_path = tmp_path / "chunk.wav"
    audio.export(audio_path, format="wav")

    cleaned = adapter._clean_segments_with_audio([_segment("你好。", 0.0, 2.5)], str(audio_path))

    assert len(cleaned) == 1
    assert 0.9 <= cleaned[0]["start"] <= 1.1
    assert 1.4 <= cleaned[0]["end"] <= 1.6
    assert cleaned[0]["duration"] == round(cleaned[0]["end"] - cleaned[0]["start"], 3)
    assert cleaned[0]["start_ms"] == round(cleaned[0]["start"] * 1000.0, 1)
    assert cleaned[0]["end_ms"] == round(cleaned[0]["end"] * 1000.0, 1)
    assert cleaned[0]["t_start"] == cleaned[0]["start"]
    assert cleaned[0]["t_end"] == cleaned[0]["end"]


def test_stt_adapter_splits_short_text_long_segment_by_audio_islands(tmp_path: Path) -> None:
    adapter = STTAdapter()
    tone = Sine(440).to_audio_segment(duration=500).apply_gain(-6)
    audio = (
        AudioSegment.silent(duration=1000)
        + tone
        + AudioSegment.silent(duration=2000)
        + tone
        + AudioSegment.silent(duration=1000)
    )
    audio_path = tmp_path / "chunk.wav"
    audio.export(audio_path, format="wav")

    cleaned = adapter._clean_segments_with_audio([_segment("谢谢。", 0.0, 5.0)], str(audio_path))

    assert len(cleaned) == 2
    assert [seg["text"] for seg in cleaned] == ["谢谢。", ""]
    assert 0.9 <= cleaned[0]["start"] <= 1.1
    assert 1.4 <= cleaned[0]["end"] <= 1.6
    assert 3.4 <= cleaned[1]["start"] <= 3.6
    assert 3.9 <= cleaned[1]["end"] <= 4.1


@pytest.mark.asyncio
async def test_stt_adapter_audio_cleanup_preserves_result_contract(monkeypatch, tmp_path: Path) -> None:
    from sever import adapters_stt

    tone = Sine(440).to_audio_segment(duration=500).apply_gain(-6)
    audio = AudioSegment.silent(duration=1000) + tone + AudioSegment.silent(duration=1000)
    audio_path = tmp_path / "chunk.wav"
    audio.export(audio_path, format="wav")

    class FakeTranscriber:
        def transcribe_chunk(self, audio_path: str) -> list[dict]:
            return [_segment("啊", 0.1, 0.3), _segment("你好。", 0.0, 2.5)]

    monkeypatch.setattr(adapters_stt, "get_stt_transcriber", lambda: FakeTranscriber())

    result = await STTAdapter().transcribe_chunk(str(audio_path))

    assert result.num_segments == 1
    assert len(result.segments) == 1
    assert result.segments[0]["text"] == "你好。"
    assert result.segments[0]["start"] < result.segments[0]["end"]
    assert result.segments[0]["duration"] == round(
        result.segments[0]["end"] - result.segments[0]["start"], 3
    )


def _frag(text: str, start: float, end: float) -> dict:
    return {
        "text": text,
        "src_text": text,
        "start": start,
        "end": end,
        "duration": round(end - start, 3),
        "start_ms": start * 1000.0,
        "end_ms": end * 1000.0,
        "duration_ms": round((end - start) * 1000.0, 1),
        "t_start": start,
        "t_end": end,
        "token_timestamps": [],
    }


def test_stt_adapter_merges_fragmented_short_segments() -> None:
    adapter = STTAdapter()

    # "犯我莫北者" then "杀" without trailing punctuation with a small gap should glue into one phrase.
    segments = adapter._merge_fragmented_segments(
        [_frag("犯我莫北者", 26.82, 28.06), _frag("杀", 28.20, 28.44)]
    )

    assert len(segments) == 1
    assert segments[0]["text"] == "犯我莫北者杀"
    assert segments[0]["start"] == 26.82
    assert segments[0]["end"] == 28.44


def test_stt_adapter_merge_allows_short_fragment_after_comma() -> None:
    adapter = STTAdapter()

    # Comma is a soft boundary: a 240ms fragment must merge so TTS never
    # receives a standalone sub-second line.
    segments = adapter._merge_fragmented_segments(
        [_frag("犯我莫北者，", 26.82, 28.06), _frag("杀", 28.20, 28.44)]
    )

    assert len(segments) == 1
    assert segments[0]["text"] == "犯我莫北者，杀"


def test_stt_adapter_merge_respects_large_silence_gap() -> None:
    adapter = STTAdapter()

    # A ~2.2s silence gap between two fragments must NOT merge.
    segments = adapter._merge_fragmented_segments(
        [_frag("谢", 15.56, 15.80), _frag("谢", 18.00, 18.24)]
    )

    assert len(segments) == 2


def test_stt_adapter_merge_does_not_merge_across_strong_punctuation() -> None:
    adapter = STTAdapter()

    # Segment ending with 。 must NOT merge with next fragment even if small gap
    segments = adapter._merge_fragmented_segments(
        [_frag("退下吧。", 5.82, 6.38), _frag("听说最近有万剑门的人", 6.72, 8.72)]
    )

    assert len(segments) == 2


def test_stt_adapter_splits_chinese_punctuation_without_spaces() -> None:
    adapter = STTAdapter()
    segment = {
        "text": "你走吧。我不想见你。",
        "src_text": "你走吧。我不想见你。",
        "start": 0.0,
        "end": 6.0,
        "duration": 6.0,
        "start_ms": 0.0,
        "end_ms": 6000.0,
        "duration_ms": 6000.0,
        "t_start": 0.0,
        "t_end": 6.0,
    }

    segments = adapter._split_long_segments([segment], max_duration=4.0)

    assert [seg["text"] for seg in segments] == ["你走吧。", "我不想见你。"]
    assert segments[0]["end"] == 2.4
    assert segments[1]["start"] == 2.4


def test_stt_adapter_refines_long_chinese_segments_at_strong_punctuation() -> None:
    adapter = STTAdapter()
    segment = {
        "text": "你走吧。我不想见你。",
        "src_text": "你走吧。我不想见你。",
        "start": 10.0,
        "end": 16.0,
        "duration": 6.0,
        "start_ms": 10000.0,
        "end_ms": 16000.0,
        "duration_ms": 6000.0,
        "t_start": 10.0,
        "t_end": 16.0,
    }

    segments = adapter._refine_segments([segment])

    assert [seg["text"] for seg in segments] == ["你走吧。", "我不想见你。"]
    assert segments[0]["start"] == 10.0
    assert segments[0]["end"] == 12.4
    assert segments[1]["start"] == 12.4
    assert segments[1]["end"] == 16.0


def test_stt_adapter_falls_back_to_even_split_when_punctuation_split_leaves_long_segment() -> None:
    adapter = STTAdapter()
    segment = {
        "text": "宰我操是谢谢你为你你想干什么。",
        "src_text": "宰我操是谢谢你为你你想干什么。",
        "start": 37.32,
        "end": 60.71,
        "duration": 23.39,
        "start_ms": 37320.0,
        "end_ms": 60710.0,
        "duration_ms": 23390.0,
        "t_start": 37.32,
        "t_end": 60.71,
    }

    segments = adapter._split_long_segments([segment], max_duration=10.0)

    assert len(segments) == 3
    assert all(seg["duration"] <= 10.0 for seg in segments)
    assert segments[0]["start"] == 37.32
    assert segments[-1]["end"] == 60.71


def test_stt_transcriber_uses_shorter_sentence_boundaries(monkeypatch, tmp_path: Path) -> None:
    captured: dict[str, object] = {}

    class FakeModel:
        def generate(self, **kwargs):
            captured.update(kwargs)
            return []

    service = STTTranscriber.__new__(STTTranscriber)
    service.model = FakeModel()
    service._infer_lock = type("Lock", (), {"__enter__": lambda self: None, "__exit__": lambda self, *args: None})()
    service._torch = None
    audio_path = tmp_path / "chunk.wav"
    audio_path.write_bytes(b"audio")

    service._generate(audio_path)

    assert captured["max_single_segment_time"] == 15000
    assert captured["vad_tail_silence"] == 250


def test_stt_adapter_parses_sentence_timestamp_fallback() -> None:
    service = STTTranscriber.__new__(STTTranscriber)

    segments = service._parse_result(
        [
            {
                "sentence_info": [
                    {
                        "text": "你好。",
                        "timestamp": [[120, 300], [300, 980]],
                    }
                ]
            }
        ]
    )

    assert segments == [
        {
            "text": "你好。",
            "src_text": "你好。",
            "start": 0.12,
            "end": 0.98,
            "duration": 0.86,
            "start_ms": 120.0,
            "end_ms": 980.0,
            "duration_ms": 860.0,
            "t_start": 0.12,
            "t_end": 0.98,
            "token_timestamps": [(120.0, 300.0), (300.0, 980.0)],
        }
    ]


def test_stt_adapter_splits_sentence_timestamp_gaps_into_text_segments() -> None:
    service = STTTranscriber.__new__(STTTranscriber)

    segments = service._parse_result(
        [
            {
                "sentence_info": [
                    {
                        "text": "你好。谢谢。",
                        "timestamp": [[100, 300], [300, 520], [2500, 2700], [2700, 2920]],
                    }
                ]
            }
        ]
    )

    assert [seg["text"] for seg in segments] == ["你好。", "谢谢。"]
    assert segments[0]["start"] == 0.1
    assert segments[0]["end"] == 0.52
    assert segments[1]["start"] == 2.5
    assert segments[1]["end"] == 2.92


def test_stt_adapter_splits_long_sentence_timestamp_text_at_punctuation() -> None:
    service = STTTranscriber.__new__(STTTranscriber)
    text = "这是第一句很长的内容，还是继续说很多字。第二句也继续讲更多内容，避免字幕太长。"
    timestamps = [[index * 300, index * 300 + 260] for index, char in enumerate(text) if char not in "，。！？,.!?；;：:、"]

    segments = service._parse_result([{"sentence_info": [{"text": text, "timestamp": timestamps}]}])

    assert [seg["text"] for seg in segments] == [
        "这是第一句很长的内容，",
        "还是继续说很多字。",
        "第二句也继续讲更多内容，",
        "避免字幕太长。",
    ]
    assert segments[0]["end"] <= segments[1]["start"]
    assert all(len(seg["text"]) <= 42 for seg in segments)


def test_stt_adapter_splits_long_sentence_timestamp_text_by_target_duration() -> None:
    service = STTTranscriber.__new__(STTTranscriber)
    text = "这是一个没有强停顿但是持续说很久很久所以必须按照时间切开避免字幕和配音太长"
    timestamps = [[index * 300, index * 300 + 260] for index, _ in enumerate(text)]

    segments = service._parse_result([{"sentence_info": [{"text": text, "timestamp": timestamps}]}])

    assert len(segments) > 1
    assert all(seg["duration"] <= 6.3 for seg in segments)
    assert "".join(seg["text"] for seg in segments) == text
