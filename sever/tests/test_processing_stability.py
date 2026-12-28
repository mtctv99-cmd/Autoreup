from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from sever.adapters_stt import STTTranscriber
from sever.services.watermark_vision_service import WatermarkVisionService
from sever.workers import thumbnail_worker, tts_worker


def _cpu_transcriber(free=4 * 1024**3):
    stt = STTTranscriber.__new__(STTTranscriber)
    stt._device = "cpu"
    stt._configured_device = "cuda:1"
    stt._gpu_retry_after = 0
    stt._model = object()
    stt._torch = SimpleNamespace(cuda=SimpleNamespace(is_available=lambda: True, mem_get_info=Mock(return_value=(free, 8*1024**3))))
    return stt


def test_stt_recovery_requires_headroom_and_cooldown():
    stt = _cpu_transcriber(free=1024)
    stt._load_model = Mock()
    stt._maybe_restore_gpu()
    stt._load_model.assert_not_called()
    stt._torch.cuda.mem_get_info.return_value = (4*1024**3, 8*1024**3)
    stt._maybe_restore_gpu()
    stt._load_model.assert_not_called()
    stt._gpu_retry_after = 0
    stt._maybe_restore_gpu()
    stt._load_model.assert_called_once_with(allow_cpu_fallback=False)
    assert stt._device == "cuda:1"


def test_stt_failed_gpu_promotion_preserves_cpu_model():
    stt = _cpu_transcriber()
    original = stt._model
    stt._load_model = Mock(side_effect=RuntimeError("CUDA out of memory"))
    stt._maybe_restore_gpu()
    assert stt._device == "cpu"
    assert stt._model is original
    assert stt._gpu_retry_after > 0


@pytest.mark.asyncio
async def test_watermark_ai_only_vote_has_valid_center(tmp_path, monkeypatch):
    frame = tmp_path / "frame.jpg"
    frame.write_bytes(b"frame")
    service = WatermarkVisionService()
    service._ffmpeg = SimpleNamespace(get_duration=AsyncMock(return_value=30), get_dimensions=AsyncMock(return_value=(1280,720)))
    service._extract_frames = AsyncMock(return_value=[frame])
    service._detect_text_boxes = Mock(return_value=[])
    service._ai_subtitle_band = Mock(return_value={"y": 600, "h":40, "confidence":.95})
    monkeypatch.setattr("sever.config.dynamic.get_shared_tier_configs", AsyncMock(return_value=[{"enabled":True}]))
    result = await service.vote_once_regions(video_path="unused")
    assert result["stable"] is True
    assert result["band"]["center"] == 620


@pytest.mark.asyncio
async def test_tts_capacity_wait_observes_stop(monkeypatch):
    worker = tts_worker.TTSWorker.__new__(tts_worker.TTSWorker)
    worker._running = True
    worker._blackboard = SimpleNamespace(redis_client=SimpleNamespace(llen=AsyncMock(return_value=100)))
    monkeypatch.setattr(tts_worker, "get_backpressure_chunk_threshold", lambda:10)
    async def stop(_):
        worker._running = False
    monkeypatch.setattr(tts_worker.asyncio, "sleep", stop)
    with pytest.raises(asyncio.CancelledError):
        await worker._wait_for_overlay_capacity()


class _ThumbnailRedis:
    def __init__(self):
        self.pending = ["job1"]
        self.processing = []
        self.attempts = []
        self.worker = None
        self.registry = set()
    async def sadd(self, key, value): self.registry.add(value); return 1
    async def smembers(self, key): return self.registry.copy()
    async def srem(self, key, value): self.registry.discard(value); return 1
    async def exists(self, key): return key.endswith(":lease")
    async def llen(self, key): return len(self.processing)
    async def set(self,*args,**kw): return True
    async def delete(self,*args): return 1
    async def expire(self,*args): return True
    async def scan_iter(self,**kw):
        for x in []: yield x
    async def lmove(self,*args):
        if not self.pending:
            self.worker._running=False
            return None
        raw=self.pending.pop(0)
        self.processing.append(raw)
        return raw
    async def lset(self,key,index,value):
        self.processing[index]=value
    async def hgetall(self,key): return {"status":"running"}
    async def eval(self,script,n,*args):
        if n == 3:
            # The current owner's processing lease is live; recovery must leave
            # its durable claim alone, exactly as the Lua EXISTS guard does.
            assert await self.exists(args[1])
            return 0
        processing,queue,raw,retry=args
        self.processing.remove(raw)
        if retry: self.pending.append(retry)
        return 1


@pytest.mark.asyncio
async def test_thumbnail_failure_retries_are_bounded(monkeypatch):
    redis = _ThumbnailRedis()
    worker = thumbnail_worker.ThumbnailWorker(redis)
    redis.worker=worker
    worker._running=True
    generate = AsyncMock(side_effect=RuntimeError("provider unavailable"))
    monkeypatch.setattr(thumbnail_worker,"generate_ai_thumbnail_for_job",generate)
    real_sleep=asyncio.sleep
    async def quick_sleep(_): await real_sleep(0)
    monkeypatch.setattr(thumbnail_worker.asyncio,"sleep",quick_sleep)
    await worker.run()
    assert generate.await_count==3
    assert redis.processing==[]
    assert redis.pending==[]


@pytest.mark.asyncio
async def test_thumbnail_cancellation_preserves_claim(monkeypatch):
    redis = _ThumbnailRedis()
    worker = thumbnail_worker.ThumbnailWorker(redis)
    redis.worker=worker
    worker._running=True
    monkeypatch.setattr(thumbnail_worker,"generate_ai_thumbnail_for_job",AsyncMock(side_effect=asyncio.CancelledError))
    with pytest.raises(asyncio.CancelledError): await worker.run()
    assert len(redis.processing)==1
    assert '"attempt": 1' in redis.processing[0]


@pytest.mark.asyncio
async def test_tts_batch_waits_before_provider_dispatch(monkeypatch):
    worker = tts_worker.TTSWorker.__new__(tts_worker.TTSWorker)
    worker._blackboard = SimpleNamespace(
        get_job_fields=AsyncMock(return_value={}),
        get_segment_fields=AsyncMock(return_value={}),
    )
    worker.stage = "tts"
    worker.worker_id = "test"
    worker._inflight_ttl = 60
    worker.queue_name = "queue:tts"
    worker._running = True
    worker._inflight = SimpleNamespace(claim=AsyncMock(return_value=True), release=AsyncMock(), renew=AsyncMock())
    worker._heartbeat = SimpleNamespace(mark_busy=AsyncMock(),mark_idle=AsyncMock())
    worker._job_is_terminal=AsyncMock(return_value=False)
    worker._mark_stage_running=AsyncMock(return_value=True)
    worker._clear_queue_state=AsyncMock()
    worker.validate_preconditions=AsyncMock()
    worker.load_input=AsyncMock(return_value=tts_worker.TTSInput(job_id="j",chunk_index=0,segment_index=0,text="Spoken sentence",voice_id="v",engine="remote_tts",output_path="unused"))
    events=[]
    async def gate(): events.append("capacity")
    async def generate(**kw): events.append("provider"); return [False,False]
    worker._wait_for_overlay_capacity=gate
    worker._adapter=SimpleNamespace(generate_batch=generate)
    worker.handle_controlled_error=AsyncMock()
    monkeypatch.setattr("sever.config.static.get_allow_tts_silent_fallback",lambda:False)
    items=[{"job_id":"j","chunk_index":0,"segment_index":i,"item_id":f"j:chunk:0:segment:{i}:vi","language":"vi"} for i in range(2)]
    await worker._process_batch(items)
    assert events==["capacity","provider"]
    assert worker.handle_controlled_error.await_count==2


def test_stt_cold_start_skips_gpu_without_headroom(monkeypatch):
    import sys
    constructor = Mock(return_value=object())
    monkeypatch.setitem(sys.modules,"funasr",SimpleNamespace(AutoModel=constructor))
    stt = _cpu_transcriber(free=3*1024**3)
    stt._device="cuda:1"
    stt._model_path=stt._vad_model_path=stt._punc_model_path=Path("model")
    stt._load_model()
    assert stt._device=="cpu"
    assert constructor.call_args.kwargs["device"]=="cpu"
    assert stt._gpu_retry_after>0


class _LockRedis:
    def __init__(self): self.value="owner"; self.renewals=0
    async def eval(self, script, count, key, token):
        if self.value!=token: return 0
        if "'expire'" in script:
            self.renewals+=1
            return 1
        self.value=None
        return 1


@pytest.mark.asyncio
async def test_thumbnail_old_owner_never_releases_replacement_lock():
    redis=_LockRedis()
    redis.value="replacement"
    await thumbnail_worker._release_thumbnail_lock(redis,"key","owner")
    assert redis.value=="replacement"
    await thumbnail_worker._release_thumbnail_lock(redis,"key","replacement")
    assert redis.value is None


@pytest.mark.asyncio
async def test_thumbnail_lock_renews_only_current_owner(monkeypatch):
    redis=_LockRedis()
    calls=0
    async def tick(_):
        nonlocal calls
        calls+=1
        if calls==2: redis.value="replacement"
    monkeypatch.setattr(thumbnail_worker.asyncio,"sleep",tick)
    with pytest.raises(RuntimeError,match="ownership lost"):
        await thumbnail_worker._renew_thumbnail_lock(redis,"key","owner")
    assert redis.renewals==1
    assert redis.value=="replacement"


@pytest.mark.asyncio
async def test_thumbnail_lock_contention_does_not_exhaust_recovered_attempt(monkeypatch):
    redis=_ThumbnailRedis()
    worker=thumbnail_worker.ThumbnailWorker(redis)
    worker._running=True
    redis.worker=worker
    async def busy_then_success(*args):
        if not getattr(redis,"was_busy",False):
            redis.was_busy=True
            raise thumbnail_worker.ThumbnailAlreadyClaimed("job1")
        assert '\"attempt\": 1' in redis.processing[0]
        return "existing.jpg"
    monkeypatch.setattr(thumbnail_worker,"generate_ai_thumbnail_for_job",busy_then_success)
    real_sleep=asyncio.sleep
    async def quick_sleep(_): await real_sleep(0)
    monkeypatch.setattr(thumbnail_worker.asyncio,"sleep",quick_sleep)
    await worker.run()
    assert redis.processing==[]
    assert redis.pending==[]


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["cancel", "lost_lock", "success"])
async def test_thumbnail_thread_only_publishes_complete_owned_image(tmp_path, monkeypatch, outcome):
    import threading

    cover = tmp_path / "cover.jpg"
    cover.write_bytes(b"mock cover")
    started, finish, finished = threading.Event(), threading.Event(), threading.Event()
    target = tmp_path / "ai_thumbnail.jpg"
    redis = SimpleNamespace(
        hgetall=AsyncMock(return_value={"output_dir": str(tmp_path), "cover_path": str(cover)}),
        hset=AsyncMock(), eval=AsyncMock(return_value=1),
    )
    locks = {}
    async def acquire(key, value, **kwargs):
        assert kwargs.get("nx") is True
        assert kwargs.get("ex", 0) > 0
        if kwargs.get("nx") and key in locks:
            return False
        locks[key] = value
        return True
    async def current(key):
        if outcome == "lost_lock" and key == "lock:thumbnail:job1":
            return b"replacement"
        value = locks.get(key)
        return value.encode() if value is not None else None
    async def lock_script(script, count, key, token):
        if await current(key) != token.encode():
            return 0
        if "'del'" in script:
            del locks[key]
        return 1
    redis.set, redis.get = acquire, current
    redis.eval = AsyncMock(side_effect=lock_script)
    monkeypatch.setattr(thumbnail_worker, "_post_json_sync", Mock(return_value={}))
    monkeypatch.setattr(thumbnail_worker, "_collect_transcript_lines", AsyncMock(return_value=["speech"]))
    monkeypatch.setattr(thumbnail_worker.SettingsDB, "hydrated_shared_tier_configs", lambda: [])
    monkeypatch.setattr(thumbnail_worker, "_resolve_endpoints_from_tiers", lambda _: ("", "", "", []))
    def slow_writer(source, path, **kwargs):
        assert Path(path) != target
        Path(path).write_bytes(b"partial")
        started.set()
        try:
            assert finish.wait(5), "test did not release composer thread"
            Path(path).write_bytes(b"complete")
        finally:
            finished.set()
    monkeypatch.setattr(thumbnail_worker, "compose_drama_thumbnail", slow_writer)
    task = asyncio.create_task(thumbnail_worker.generate_ai_thumbnail_for_job(redis, "job1"))
    try:
        assert await asyncio.to_thread(started.wait, 5)
        assert not target.exists()
        if outcome == "cancel":
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert not target.exists()
            # The lock has been returned while the old composer is still alive.
            assert "lock:thumbnail:job1" not in locks
            assert thumbnail_worker.THUMBNAIL_IMAGE_GEN_LOCK_KEY not in locks
        finish.set()
        assert await asyncio.to_thread(finished.wait, 5)
        if outcome == "lost_lock":
            with pytest.raises(RuntimeError, match="ownership lost before publish"):
                await task
        elif outcome == "success":
            assert await task == str(target)
            assert target.read_bytes() == b"complete"
        for _ in range(30):
            if not list(tmp_path.glob(".ai_thumbnail.*.tmp.jpg")):
                break
            await asyncio.sleep(.01)
        assert not list(tmp_path.glob(".ai_thumbnail.*.tmp.jpg"))
        if outcome != "success":
            assert not target.exists()
            redis.hset.assert_not_awaited()
    finally:
        finish.set()
        if not task.done():
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
