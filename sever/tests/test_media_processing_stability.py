from __future__ import annotations

import asyncio
import contextlib
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from sever.services import audio_separation_service as separation
from sever.services.audio_chunk_service import AudioChunkService
from sever.core.blackboard import BlackboardClient
from sever.core.keys import job_key
from sever.tests.test_blackboard import _FakeRedis
from sever.workers.download_worker import DownloadOutput, DownloadWorker
from sever.workers.final_concat_worker import FinalConcatOutput, FinalConcatWorker


class WaitingProcess:
    def __init__(self):
        self.returncode = None
        self.started = asyncio.Event()
        self.killed = False
        self.reaped = False

    async def communicate(self):
        self.started.set()
        await asyncio.Future()

    def kill(self):
        self.killed = True
        self.returncode = -9

    async def wait(self):
        self.reaped = True
        return self.returncode


@pytest.mark.asyncio
async def test_streaming_audio_cancel_kills_and_reaps_child(tmp_path, monkeypatch):
    process = WaitingProcess()
    monkeypatch.setattr(asyncio, "create_subprocess_exec", AsyncMock(return_value=process))
    task = asyncio.create_task(AudioChunkService()._split_audio_chunks_ffmpeg("audio.wav", [0, 300], str(tmp_path)))
    await process.started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert process.killed and process.reaped


@pytest.mark.asyncio
@pytest.mark.parametrize("stop", ["cancel", "timeout"])
async def test_demucs_stops_child_before_releasing_gpu(tmp_path, monkeypatch, stop):
    source = tmp_path / "input.mp4"
    source.write_bytes(b"source")
    out = tmp_path / "music.wav"
    process = WaitingProcess()
    probe = SimpleNamespace(returncode=0, communicate=AsyncMock(return_value=(b"audio", b"")))
    monkeypatch.setattr(asyncio, "create_subprocess_exec", AsyncMock(side_effect=[probe, process]))
    separation._INPROC_LOCKS.clear()
    task = asyncio.create_task(separation.separate_no_vocals(str(source), str(out), timeout=.05 if stop == "timeout" else 10))
    await process.started.wait()
    if stop == "cancel":
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        assert await task is None
    assert process.killed and process.reaped
    assert not separation._get_inproc_lock(0).locked()
    assert not out.exists()


@pytest.mark.asyncio
async def test_demucs_deadline_includes_waiting_for_gpu(tmp_path, monkeypatch):
    source = tmp_path / "input.mp4"
    source.write_bytes(b"source")
    probe = SimpleNamespace(returncode=0, communicate=AsyncMock(return_value=(b"audio", b"")))
    spawn = AsyncMock(return_value=probe)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    separation._INPROC_LOCKS.clear()
    lock = separation._get_inproc_lock(0)
    await lock.acquire()
    try:
        result = await separation.separate_no_vocals(str(source), str(tmp_path / "out.wav"), timeout=.02)
        assert result is None
        assert spawn.await_count == 1  # probe only; no Demucs launched after timeout
    finally:
        lock.release()


@pytest.mark.asyncio
async def test_cross_process_gpu_lock_wait_is_cancellable():
    async with separation._cross_process_gpu_lock(92345):
        entered = False
        async def waiter():
            nonlocal entered
            async with separation._cross_process_gpu_lock(92345):
                entered = True
        task = asyncio.create_task(waiter())
        await asyncio.sleep(.02)
        assert not entered
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    async with separation._cross_process_gpu_lock(92345):
        pass  # cancelled waiter left no lock behind


@pytest.mark.asyncio
async def test_fresh_download_erases_before_downstream(tmp_path, monkeypatch):
    redis = _FakeRedis()
    worker = DownloadWorker.__new__(DownloadWorker)
    worker._blackboard = BlackboardClient(redis)
    source = tmp_path / "source.mp4"
    erased = tmp_path / "erased.mp4"
    source.write_bytes(b"source")
    erased.write_bytes(b"erased")
    async def erase(blackboard, job_id, fields, path):
        assert fields["video_path"] == str(source)
        await blackboard.set_job_fields(job_id, {"video_path": str(erased)})
        return str(erased)
    monkeypatch.setattr("sever.workers.job_init_worker.ensure_once_subtitle_erase", erase)
    output = DownloadOutput("fresh", str(source), 10)
    await worker.persist_done(output)
    assert (await worker._blackboard.get_job_fields("fresh"))["video_path"] == str(erased)
    assert output.video_path == str(erased)


@pytest.mark.asyncio
async def test_first_last_episode_checks_series_after_persist(tmp_path):
    redis = _FakeRedis()
    worker = FinalConcatWorker.__new__(FinalConcatWorker)
    worker._blackboard = BlackboardClient(redis)
    await redis.hset(job_key("last"), mapping={"content_type": "short_film", "series_key": "series", "target_languages": '["vi"]'})
    final = tmp_path / "last.mp4"
    final.write_bytes(b"video")
    full = tmp_path / "full.mp4"
    full.write_bytes(b"series")
    async def merge(stage_input):
        fields = await worker._blackboard.get_job_fields("last")
        assert fields["final_video_path"] == str(final)
        return str(full)
    worker._concat_short_film_series = AsyncMock(side_effect=merge)
    worker._persist_short_film_full_series = AsyncMock()
    output = FinalConcatOutput("last", str(final))
    await worker.persist_done(output)
    worker._concat_short_film_series.assert_awaited_once()
    assert output.full_series_video_path == str(full)
    assert (await worker._blackboard.get_job_fields("last"))["full_series_video_path"] == str(full)


@pytest.mark.asyncio
async def test_once_erase_uses_mp4_temp_and_retries_old_failure(tmp_path, monkeypatch):
    from sever.workers import job_init_worker as module
    source = tmp_path / "source.mp4"
    source.write_bytes(b"source")
    redis = _FakeRedis()
    board = BlackboardClient(redis)
    renderer = SimpleNamespace(_ffmpeg=SimpleNamespace(get_dimensions=AsyncMock(return_value=(1920, 1080))))
    async def inpaint(**kwargs):
        assert Path(kwargs["output_path"]).suffix == ".mp4"
        Path(kwargs["output_path"]).write_bytes(b"x" * (1024 * 1024 + 1))
        return True
    renderer._inpaint_video_with_telea = AsyncMock(side_effect=inpaint)
    monkeypatch.setattr(module, "get_render_config", AsyncMock(return_value={"inpaint_engine": "telea"}))
    monkeypatch.setattr(module, "OverlayRenderService", lambda: renderer)
    monkeypatch.setattr(module, "WatermarkVisionService", lambda: SimpleNamespace(vote_once_regions=AsyncMock(return_value={"stable": True, "regions": [{"label": "subtitle"}], "band": {"y": 900, "h": 50}})))
    result = await module.ensure_once_subtitle_erase(board, "once", {"subtitle_erase_skipped": "true", "subtitle_erase_reason": "inpaint_error:old suffix"}, str(source))
    assert result != str(source) and Path(result).is_file()
    assert (await board.get_job_fields("once"))["subtitle_erase_done"] == "true"


@pytest.mark.asyncio
async def test_resume_existing_chunks_keeps_per_chunk_erase(tmp_path, monkeypatch):
    from sever.workers import job_init_worker as module
    source = tmp_path / "source.mp4"
    source.write_bytes(b"source")
    config = AsyncMock()
    monkeypatch.setattr(module, "get_render_config", config)
    result = await module.ensure_once_subtitle_erase(None, "resume", {"audio_chunk_state": "done"}, str(source))
    assert result == str(source)
    config.assert_not_awaited()


@pytest.mark.asyncio
async def test_once_erase_cancellation_discards_partial_media(tmp_path, monkeypatch):
    from sever.workers import job_init_worker as module
    source = tmp_path / "source.mp4"
    source.write_bytes(b"source")
    board = BlackboardClient(_FakeRedis())
    started = asyncio.Event()

    async def inpaint(**kwargs):
        Path(kwargs["output_path"]).write_bytes(b"partial")
        started.set()
        await asyncio.Future()

    renderer = SimpleNamespace(
        _ffmpeg=SimpleNamespace(get_dimensions=AsyncMock(return_value=(1920, 1080))),
        _inpaint_video_with_telea=inpaint,
    )
    monkeypatch.setattr(module, "get_render_config", AsyncMock(return_value={"inpaint_engine": "telea"}))
    monkeypatch.setattr(module, "OverlayRenderService", lambda: renderer)
    monkeypatch.setattr(module, "WatermarkVisionService", lambda: SimpleNamespace(
        vote_once_regions=AsyncMock(return_value={"stable": True, "regions": [{"label": "subtitle"}]}),
    ))
    task = asyncio.create_task(module.ensure_once_subtitle_erase(board, "cancel", {}, str(source)))
    try:
        await asyncio.wait_for(started.wait(), timeout=2)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert list(tmp_path.iterdir()) == [source]
    assert not (await board.get_job_fields("cancel")).get("subtitle_erase_done")


@pytest.mark.asyncio
async def test_iqiyi_download_input_bypasses_bilibili_accounts_and_forwards_identity(tmp_path, monkeypatch):
    from sever.workers import download_worker as module
    from sever.adapters_download import DownloadResult
    redis = _FakeRedis()
    worker = DownloadWorker.__new__(DownloadWorker)
    worker._blackboard = BlackboardClient(redis)
    worker._downloader = SimpleNamespace(resolve_cookie_path=AsyncMock(return_value=None), download_and_validate=AsyncMock(return_value=DownloadResult(str(tmp_path / "episode.mp4"), 30)))
    worker._apply_default_speed = AsyncMock(return_value=(str(tmp_path / "episode.mp4"), 30))
    monkeypatch.setattr(module, "get_worker_bilibili_profile_override", AsyncMock(return_value=None))
    pooled = AsyncMock(side_effect=AssertionError("iQIYI must not use Bili pool"))
    monkeypatch.setattr(module, "get_bilibili_tier_config", pooled)
    await redis.hset(job_key("iqiyi"), mapping={"video_url": "https://www.iqiyi.com/v_example.html", "platform": "bilibili", "output_dir": str(tmp_path), "series_mode": "merge", "video_identity": "iqiyi:episode:42"})
    data = await worker.load_input({"job_id": "iqiyi"})
    assert data.platform == "iqiyi" and data.source_provider == "iqiyi"
    pooled.assert_not_awaited()
    await worker.execute_stage(data)
    kwargs = worker._downloader.download_and_validate.call_args.kwargs
    assert kwargs["series_mode"] == "merge"
    assert kwargs["video_identity"] == "iqiyi:episode:42"
    assert kwargs["source_provider"] == "iqiyi"


@pytest.mark.asyncio
@pytest.mark.skipif(__import__("sys").platform != "linux", reason="POSIX process-group descendant check uses Linux /proc")
@pytest.mark.parametrize("stop", ["cancel", "timeout"])
async def test_demucs_cancellation_stops_real_decoder_grandchild(tmp_path, monkeypatch, stop):
    import os
    import signal
    import sys

    source=tmp_path / "input.mp4"
    source.write_bytes(b"source")
    pid_file=tmp_path / "decoder.pid"
    spawn=asyncio.create_subprocess_exec
    children=[]
    script=("import subprocess,sys,time; "
            "p=subprocess.Popen([sys.executable,'-c','import time; time.sleep(60)']); "
            "open(sys.argv[1],'w').write(str(p.pid)); time.sleep(60)")
    async def fake_media_spawn(*args, **kwargs):
        if args[0] != sys.executable:
            return SimpleNamespace(returncode=0,communicate=AsyncMock(return_value=(b"audio",b"")))
        assert kwargs.get("start_new_session") is True
        proc=await spawn(sys.executable,"-c",script,str(pid_file),**kwargs)
        children.append(proc)
        return proc
    monkeypatch.setattr(asyncio,"create_subprocess_exec",fake_media_spawn)
    separation._INPROC_LOCKS.clear()
    task=asyncio.create_task(separation.separate_no_vocals(str(source),str(tmp_path/"music.wav"),timeout=1 if stop=="timeout" else 10))
    try:
        for _ in range(200):
            if pid_file.exists() and pid_file.read_text().strip(): break
            await asyncio.sleep(.01)
        assert pid_file.exists(), "decoder child did not start"
        decoder_pid=int(pid_file.read_text())
        if stop=="cancel":
            task.cancel()
            with pytest.raises(asyncio.CancelledError): await task
        else:
            assert await task is None
        assert children[0].returncode is not None
        def decoder_alive():
            try:
                state=Path(f"/proc/{decoder_pid}/stat").read_text().split(")",1)[1].split()[0]
                return state not in {"Z","X"}
            except (FileNotFoundError, ProcessLookupError):
                return False
        for _ in range(100):
            if not decoder_alive(): break
            await asyncio.sleep(.01)
        assert not decoder_alive(), "decoder remained running after GPU lock release"
        assert not separation._get_inproc_lock(0).locked()
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError): await task
        for proc in children:
            with contextlib.suppress(ProcessLookupError): os.killpg(proc.pid,signal.SIGKILL)
            await proc.wait()
