from unittest.mock import AsyncMock

import pytest

from sever.core.events import PipelineEvent
from sever.telemetry.delivery_worker import TelemetryDeliveryWorker


@pytest.mark.asyncio
async def test_invalid_telemetry_timestamp_uses_durable_stream_time(monkeypatch):
    event = PipelineEvent("job", "publish", "done", "worker", "invalid")
    worker = TelemetryDeliveryWorker(AsyncMock())
    worker._emitter.ack = AsyncMock()
    sender = AsyncMock(return_value=True)
    monkeypatch.setattr("sever.telemetry.delivery_worker.track_batch", sender)
    await worker._process_batch([("1796256000123-0", event)])
    assert sender.await_args.args[0][0]["time"] == 1796256000123
    worker._emitter.ack.assert_awaited_once()


@pytest.mark.asyncio
async def test_active_browser_upload_is_not_parked_as_stale(tmp_path):
    import asyncio
    from sever.tests.test_upload_queue_worker_audit import _write_entry, _set_manifest
    from sever.tests.test_blackboard import _FakeRedis
    from sever.upload_queue.worker import UploadQueueWorker

    entry = _write_entry(tmp_path, "fb", "fb-channel", status="uploading")
    _set_manifest(entry, platform="facebook", uploading_started_at="2020-01-01T00:00:00+00:00")
    worker = UploadQueueWorker(redis=_FakeRedis(), upload_queue_base=tmp_path)
    release = asyncio.Event()
    task = asyncio.create_task(release.wait())
    worker._active_upload_tasks[entry.parent.parent / "pending" / entry.name] = ("browser", task)
    try:
        assert await worker.process_once(wait_for_uploads=False) == 0
        assert entry.exists()
        assert not (tmp_path / "fb-channel" / "failed" / entry.name).exists()
    finally:
        release.set()
        await task


@pytest.mark.asyncio
async def test_youtube_upload_does_not_touch_browser_lifecycle(tmp_path, monkeypatch):
    from sever.tests.test_upload_queue_worker_audit import _write_entry, _set_manifest
    from sever.tests.test_blackboard import _FakeRedis
    from sever.upload_queue.worker import UploadQueueWorker

    entry = _write_entry(tmp_path, "yt", "yt-channel")
    _set_manifest(entry, platform="youtube", upload_immediately=True)
    monkeypatch.setattr("sever.upload_queue.worker.track", AsyncMock())
    monkeypatch.setattr("sever.upload_queue.quota_budget.reserve", AsyncMock(return_value=True))
    worker = UploadQueueWorker(redis=_FakeRedis(), upload_queue_base=tmp_path,
                               uploader=AsyncMock(return_value={"ok": True, "video_id": "abc"}))
    worker._reserve_browser_profile = AsyncMock()
    worker._browser_was_running_before = AsyncMock()
    worker._close_browser_profile = AsyncMock()
    assert await worker._process_entry(entry) is True
    worker._reserve_browser_profile.assert_not_awaited()
    worker._browser_was_running_before.assert_not_awaited()
    worker._close_browser_profile.assert_not_awaited()


@pytest.mark.asyncio
async def test_telemetry_failure_is_pending_then_replayed_with_same_id(monkeypatch):
    event = PipelineEvent("job", "publish", "done", "worker", "2026-12-03T00:00:00+00:00")
    redis = AsyncMock()
    worker = TelemetryDeliveryWorker(redis)
    worker._emitter.ack = AsyncMock()
    sender = AsyncMock(side_effect=[False, True])
    monkeypatch.setattr("sever.telemetry.delivery_worker.track_batch", sender)
    with pytest.raises(RuntimeError, match="retaining pending"):
        await worker._process_batch([("123-0", event)])
    worker._emitter.ack.assert_not_awaited()
    redis.xreadgroup.return_value = [(b"events:pipeline", [(b"123-0", event.to_dict())])]
    pending = await worker._pending_events()
    await worker._process_batch(pending)
    worker._emitter.ack.assert_awaited_once_with("telemetry_delivery", "123-0")
    first, second = [call.args[0][0] for call in sender.await_args_list]
    assert first["insert_id"] == second["insert_id"] == "pipeline:123-0"
    assert first["time"] == second["time"]


@pytest.mark.asyncio
async def test_api_upload_does_not_wait_for_browser_slot(tmp_path, monkeypatch):
    import asyncio
    from sever.tests.test_upload_queue_worker_audit import _write_entry, _set_manifest
    from sever.tests.test_blackboard import _FakeRedis
    from sever.upload_queue.worker import UploadQueueWorker
    fb = _write_entry(tmp_path, "fb", "fb-channel")
    yt = _write_entry(tmp_path, "yt", "yt-channel")
    _set_manifest(fb, platform="facebook", upload_immediately=True)
    _set_manifest(yt, platform="youtube", upload_immediately=True)
    monkeypatch.setattr("sever.upload_queue.worker._youtube_token_ready", lambda _: True)
    monkeypatch.setattr("sever.upload_queue.quota_budget.can_upload", AsyncMock(return_value=(True, "ok")))
    worker = UploadQueueWorker(redis=_FakeRedis(), upload_queue_base=tmp_path)
    api_started = asyncio.Event()
    async def process(entry):
        if entry.parent.parent.name == "fb-channel":
            await asyncio.wait_for(api_started.wait(), timeout=1)
        else:
            api_started.set()
        return True
    worker._process_entry = process
    assert await worker.process_once() == 2
    assert api_started.is_set()


@pytest.mark.asyncio
async def test_ambiguous_facebook_upload_retains_video_and_never_retries(tmp_path, monkeypatch):
    from sever.tests.test_upload_queue_worker_audit import _write_entry, _set_manifest, _read_manifest
    from sever.tests.test_blackboard import _FakeRedis
    from sever.upload_queue.worker import UploadQueueWorker
    entry = _write_entry(tmp_path, "fb", "fb-channel")
    _set_manifest(entry, platform="facebook", upload_immediately=True)
    uploader = AsyncMock(return_value={"ok": False, "platform": "facebook", "no_auto_retry": True,
                                      "error": "Facebook publish completion could not be verified: no correlated post ID; reconcile manually"})
    worker = UploadQueueWorker(redis=_FakeRedis(), upload_queue_base=tmp_path, uploader=uploader)
    worker._reserve_browser_profile = AsyncMock(return_value=True)
    worker._browser_was_running_before = AsyncMock(return_value=True)
    worker._ensure_browser_open = AsyncMock()
    worker._close_browser_profile = AsyncMock()
    await worker.process_once()
    await worker.process_once()
    uploader.assert_awaited_once()
    failed = _read_manifest(tmp_path, "fb-channel", "fb", "failed")
    assert failed["no_auto_retry"] == "true"
    assert (tmp_path / "fb-channel" / "failed" / "fb_final" / "video.mp4").read_bytes() == b"video"


@pytest.mark.asyncio
async def test_telemetry_http_rejection_is_not_accepted(monkeypatch):
    from unittest.mock import MagicMock
    from sever.telemetry.client import track_batch
    monkeypatch.setattr("sever.telemetry.client.AMPLITUDE_ENABLED", True)
    monkeypatch.setattr("sever.telemetry.client.AMPLITUDE_API_KEY", "test")
    client = AsyncMock()
    client.post.return_value = MagicMock(status_code=429, text="retry later")
    context = MagicMock()
    context.__aenter__ = AsyncMock(return_value=client)
    context.__aexit__ = AsyncMock(return_value=False)
    monkeypatch.setattr("sever.telemetry.client.httpx.AsyncClient", lambda **kw: context)
    assert await track_batch([{"event_name": "stage.completed", "insert_id": "pipeline:123-0", "time": 123}]) is False
    event = client.post.await_args.kwargs["json"]["events"][0]
    assert event["insert_id"] == "pipeline:123-0"
    assert event["time"] == 123


@pytest.mark.asyncio
async def test_background_scan_refills_api_while_browser_still_running(tmp_path, monkeypatch):
    import asyncio
    from sever.tests.test_upload_queue_worker_audit import _write_entry, _set_manifest
    from sever.tests.test_blackboard import _FakeRedis
    from sever.upload_queue.worker import UploadQueueWorker
    for job, channel, platform in [("fb", "fb-channel", "facebook"), ("yt1", "yt-channel1", "youtube")]:
        _set_manifest(_write_entry(tmp_path, job, channel), platform=platform, upload_immediately=True)
    monkeypatch.setattr("sever.upload_queue.worker._youtube_token_ready", lambda _: True)
    monkeypatch.setattr("sever.upload_queue.quota_budget.can_upload", AsyncMock(return_value=(True, "ok")))
    worker = UploadQueueWorker(redis=_FakeRedis(), upload_queue_base=tmp_path)
    browser_release = asyncio.Event()
    calls = []
    async def process(path):
        calls.append(path.name)
        if path.name == "fb_final":
            await browser_release.wait()
        else:
            (path / "manifest.json").unlink()
        return True
    worker._process_entry = process
    await worker.process_once(wait_for_uploads=False)
    await asyncio.sleep(0)
    _set_manifest(_write_entry(tmp_path, "yt2", "yt-channel2"), platform="youtube", upload_immediately=True)
    await worker.process_once(wait_for_uploads=False)
    await asyncio.sleep(0)
    assert "yt2_final" in calls
    assert calls.count("fb_final") == 1
    assert len(worker._active_upload_tasks) <= 2
    browser_release.set()
    await asyncio.gather(*(task for _, task in worker._active_upload_tasks.values()))
