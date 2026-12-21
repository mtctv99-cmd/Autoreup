from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from sever.services import audio_separation_service as separation
from sever.services.audio_chunk_service import AudioChunkService
from sever.workers.audio_chunk_worker import AudioChunkInput, AudioChunkWorker


def test_vocals_cache_is_bound_to_source_content_and_stem(tmp_path):
    source = tmp_path / "source.wav"
    source.write_bytes(b"first")
    first = separation._vocals_cache_path(str(source), str(tmp_path / "vocals.wav"))
    assert first == separation._vocals_cache_path(str(source), str(tmp_path / "vocals.wav"))
    source.write_bytes(b"other")
    assert first != separation._vocals_cache_path(str(source), str(tmp_path / "vocals.wav"))
    assert first.name.startswith("vocals.")


@pytest.mark.asyncio
async def test_prepare_once_per_source_chunk_before_language_fanout(tmp_path, monkeypatch):
    monkeypatch.setattr(AudioChunkService, "assert_split_safe", AsyncMock())
    separate = AsyncMock(side_effect=["clean0.wav", "clean1.wav"])
    monkeypatch.setattr(separation, "separate_vocals", separate)
    worker = AudioChunkWorker.__new__(AudioChunkWorker)
    worker._blackboard = object()
    worker._adapter = SimpleNamespace(split_into_chunks=AsyncMock(return_value=SimpleNamespace(
        num_chunks=2, chunk_paths=["source0.wav", "source1.wav"],
        split_points=[0, 300, 600], video_chunk_paths=["background0.mp4", "background1.mp4"])))
    result = await worker.execute_stage(AudioChunkInput("job", "source.mp4", None, str(tmp_path), audio_mode="original_vocals"))
    assert result.original_vocals_paths == ["clean0.wav", "clean1.wav"]
    assert [call.args[0] for call in separate.await_args_list] == ["source0.wav", "source1.wav"]
    assert result.chunk_paths == ["source0.wav", "source1.wav"]


@pytest.mark.asyncio
async def test_separation_failure_does_not_substitute_music(tmp_path, monkeypatch):
    monkeypatch.setattr(AudioChunkService, "assert_split_safe", AsyncMock())
    monkeypatch.setattr(separation, "separate_vocals", AsyncMock(return_value=None))
    worker = AudioChunkWorker.__new__(AudioChunkWorker)
    worker._blackboard = object()
    worker._adapter = SimpleNamespace(split_into_chunks=AsyncMock(return_value=SimpleNamespace(
        num_chunks=1, chunk_paths=["source.wav"], split_points=[0, 300], video_chunk_paths=["bg.mp4"])))
    with pytest.raises(RuntimeError, match="separation failed"):
        await worker.execute_stage(AudioChunkInput("job", "source.mp4", None, str(tmp_path), audio_mode="original_vocals"))


@pytest.mark.asyncio
async def test_persist_vocals_preserves_stt_source_bytes_and_timeline(tmp_path):
    original = tmp_path / "original.wav"
    original.write_bytes(b"original untouched music and speech")
    clean = tmp_path / "clean.wav"
    clean.write_bytes(b"separated voice")
    board = SimpleNamespace(get_job_fields=AsyncMock(return_value={"target_languages": "[\"vi\",\"en\"]"}),
        get_chunk_fields=AsyncMock(return_value={}), set_job_fields=AsyncMock(),
        set_chunk_fields=AsyncMock(), commit_audio_chunks=AsyncMock())
    service = AudioChunkService(board)
    await service.persist_chunks("job", 1, [str(original)], [0.0, 300.0], ["background.mp4"], [str(clean)])
    fields = board.commit_audio_chunks.await_args.args[1][0]
    assert fields["audio_segment_path"] == str(original)
    assert fields["original_vocals_path"] == str(clean)
    assert fields["chunk_start_ms"] == "0.0"
    assert fields["chunk_end_ms"] == "300000.0"
    assert fields["chunk_duration_ms"] == "300000.0"
    assert original.read_bytes() == b"original untouched music and speech"
