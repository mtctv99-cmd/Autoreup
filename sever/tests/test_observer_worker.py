from __future__ import annotations

import logging
from datetime import datetime, timezone

import pytest

from sever.observer.observer_worker import PipelineObserverWorker
from sever.tests.test_blackboard import _FakeRedis


class _EventEmitter:
    async def emit(self, event) -> None:
        pass

    async def create_consumer_group(self, consumer_group: str) -> None:
        pass


@pytest.mark.asyncio
async def test_observer_accepts_iso_heartbeat_timestamps(caplog) -> None:
    redis = _FakeRedis()
    worker = PipelineObserverWorker(redis=redis, event_emitter=_EventEmitter(), heartbeat_timeout=60)
    emitted: list[str] = []

    async def emit_timeout(worker_id: str) -> None:
        emitted.append(worker_id)

    worker.emit_worker_timeout_event = emit_timeout
    await redis.hset(
        "worker:stt-12345678",
        mapping={"last_heartbeat_at": datetime.now(tz=timezone.utc).isoformat()},
    )

    with caplog.at_level(logging.WARNING):
        await worker.observe_worker_heartbeats()

    assert emitted == []
    assert "could not convert string to float" not in caplog.text


def test_compute_stuck_timeout() -> None:
    from sever.observer.observer_worker import compute_stuck_timeout

    # 1. Baseline timeout
    assert compute_stuck_timeout({}) == 3600.0

    # 2. Scaled by video duration (e.g. 4600s * 3 = 13800s)
    assert compute_stuck_timeout({"duration": "4600"}) == 13800.0

    # 3. Scaled by segment count (e.g. 1550 segs * 15 = 23250s)
    assert compute_stuck_timeout({"render_total_segments": "1550"}) == 23250.0

    # 4. Takes max of duration vs segment count vs baseline
    assert compute_stuck_timeout({"duration": "1000", "render_total_segments": "500"}) == 7500.0


@pytest.mark.asyncio
async def test_cleanup_failed_jobs_removes_old_output_dirs(tmp_path) -> None:
    from datetime import timedelta
    redis = _FakeRedis()
    worker = PipelineObserverWorker(redis=redis, event_emitter=_EventEmitter())

    # 1. Job failed 2 days ago (>24h)
    old_job_dir = tmp_path / "old_failed_job"
    old_job_dir.mkdir()
    (old_job_dir / "temp.txt").write_text("trash")
    old_time = (datetime.now(tz=timezone.utc) - timedelta(days=2)).isoformat()
    await redis.hset("job:job-old", mapping={"status": "failed", "updated_at": old_time, "output_dir": str(old_job_dir)})

    # 1b. Job cancelled 2 hours ago (>1h threshold)
    cancelled_job_dir = tmp_path / "old_cancelled_job"
    cancelled_job_dir.mkdir()
    (cancelled_job_dir / "temp.txt").write_text("trash")
    two_hours_ago = (datetime.now(tz=timezone.utc) - timedelta(hours=2)).isoformat()
    await redis.hset("job:job-cancelled", mapping={"status": "cancelled", "updated_at": two_hours_ago, "output_dir": str(cancelled_job_dir)})

    # 1c. Job uploaded 3 hours ago (>2h threshold)
    uploaded_job_dir = tmp_path / "old_uploaded_job"
    uploaded_job_dir.mkdir()
    (uploaded_job_dir / "temp.txt").write_text("trash")
    three_hours_ago = (datetime.now(tz=timezone.utc) - timedelta(hours=3)).isoformat()
    await redis.hset("job:job-uploaded", mapping={"status": "uploaded", "updated_at": three_hours_ago, "output_dir": str(uploaded_job_dir)})

    # 2. Job failed 1 hour ago (<24h)
    fresh_job_dir = tmp_path / "fresh_failed_job"
    fresh_job_dir.mkdir()
    (fresh_job_dir / "temp.txt").write_text("keep")
    fresh_time = (datetime.now(tz=timezone.utc) - timedelta(hours=1)).isoformat()
    await redis.hset("job:job-fresh", mapping={"status": "failed", "updated_at": fresh_time, "output_dir": str(fresh_job_dir)})

    await worker.cleanup_failed_jobs()

    assert not old_job_dir.exists()
    assert not cancelled_job_dir.exists()
    assert not uploaded_job_dir.exists()
    assert fresh_job_dir.exists()


@pytest.mark.asyncio
async def test_cleanup_failed_jobs_ignores_subkeys_with_wrongtype(tmp_path) -> None:
    redis = _FakeRedis()
    worker = PipelineObserverWorker(redis=redis, event_emitter=_EventEmitter())

    # String subkeys like job:<id>:job_state
    await redis.set("job:job-1:job_state", "done")
    await redis.set("job:job-1:publish:state", "done")

    # Should not raise exception
    await worker.cleanup_failed_jobs()
    await worker.observe_stuck_jobs()
