from __future__ import annotations

import asyncio
import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from sever.api.services.actions import _reactivate_dependent_series_jobs
from sever.config import static
from sever.core.blackboard import BlackboardClient
from sever.core.enums import JobStatus
from sever.core.ffmpeg import FFmpegRunner
from sever.services.audio_chunk_service import AudioChunkService
from sever.tests.test_blackboard import _FakeRedis


def test_f1_scratch_dir_default_and_cleanup(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.delenv("SEVER_SCRATCH_DIR", raising=False)
    monkeypatch.setenv("SEVER_SCRATCH_ALLOW_SHM", "false")

    scratch_dir = static.get_scratch_dir()
    assert "/dev/shm" not in str(scratch_dir)

    legacy_shm = tmp_path / "legacy_shm"
    legacy_shm.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(static, "_LEGACY_SHM_SCRATCH", legacy_shm)

    stale_file = legacy_shm / "sever-concat-123.mp4"
    stale_dir = legacy_shm / "sever-overlay-456"
    fresh_file = legacy_shm / "sever-concat-789.mp4"

    stale_file.write_bytes(b"test")
    stale_dir.mkdir(parents=True, exist_ok=True)
    (stale_dir / "child.txt").write_bytes(b"child")
    fresh_file.write_bytes(b"test")

    old_time = time.time() - 7300
    os.utime(stale_file, (old_time, old_time))
    os.utime(stale_dir, (old_time, old_time))

    monkeypatch.setattr(static, "_scratch_usable", lambda p: False)

    cleaned = static.cleanup_stale_scratch_files(max_age_seconds=7200)
    assert cleaned >= 2
    assert not stale_file.exists()
    assert not stale_dir.exists()
    assert fresh_file.exists()


@pytest.mark.asyncio
async def test_f2_audio_streaming_long_file() -> None:
    service = AudioChunkService()

    duration = 28800.0
    split_points = service._fixed_split_points(duration)
    num_chunks = len(split_points) - 1

    assert num_chunks == pytest.approx(28800 / 300, abs=1)
    assert split_points[0] == 0.0
    assert split_points[-1] == 28800.0
    assert split_points[1] == 300.0


@pytest.mark.asyncio
async def test_f3_apply_speed_timeout_capped(tmp_path: Path) -> None:
    runner = FFmpegRunner()
    with patch.object(runner, "get_duration", new_callable=AsyncMock) as mock_dur:
        mock_dur.return_value = 28800.0  # 8 hours
        captured_timeout = None

        async def fake_run(cmd, timeout=None, **kwargs):
            nonlocal captured_timeout
            captured_timeout = timeout
            return b"", b""

        runner._run_command = fake_run
        dummy_in = str(tmp_path / "in.mp4")
        dummy_out = str(tmp_path / "out.mp4")
        Path(dummy_in).write_bytes(b"x")

        await runner.apply_speed(dummy_in, 1.05, dummy_out)
        assert captured_timeout == 43200


@pytest.mark.asyncio
async def test_f4_reactivate_dependent_series_jobs_safety() -> None:
    redis = _FakeRedis()
    blackboard = BlackboardClient(redis)

    await redis.hset("job:parent1", mapping={"status": "running"})
    await redis.hset("job:child1", mapping={"status": "failed", "waiting_for_job_id": "parent1"})

    await _reactivate_dependent_series_jobs(blackboard, "parent1")
    child_status = await blackboard.get_job_status("child1")
    assert child_status == JobStatus.FAILED

    await redis.hset("job:parent1", mapping={"status": "completed"})
    await _reactivate_dependent_series_jobs(blackboard, "parent1")
    child_status = await blackboard.get_job_status("child1")
    assert child_status == JobStatus.RUNNING


@pytest.mark.asyncio
async def test_f6_audit_ltrim_cap() -> None:
    redis = _FakeRedis()
    blackboard = BlackboardClient(redis)

    from sever.core.events import AuditTrailRecord
    from sever.core.keys import audit_key
    for i in range(1200):
        rec = AuditTrailRecord(job_id="job_audit_test", stage="test", attempt=i, decision="ok", reason="test", actor="test", ts="now")
        await blackboard.append_audit_record(rec)

    assert len(redis._lists[audit_key("job_audit_test")]) == 1000


@pytest.mark.asyncio
async def test_f8_clean_zombie_jobs() -> None:
    clean_zombie_jobs = pytest.importorskip(
        "sever.scripts.clean_zombie_jobs", reason="Optional legacy maintenance script is not shipped"
    ).clean_zombie_jobs
    redis = _FakeRedis()
    blackboard = BlackboardClient(redis)

    old_ts = (datetime.now(tz=timezone.utc) - timedelta(days=10)).isoformat()
    fresh_ts = (datetime.now(tz=timezone.utc) - timedelta(days=1)).isoformat()

    await redis.hset("job:zombie1", mapping={"status": "running", "updated_at": old_ts})
    await redis.hset("job:fresh1", mapping={"status": "running", "updated_at": fresh_ts})
    await redis.sadd("jobs:active", "zombie1", "fresh1")

    dry_results = await clean_zombie_jobs(redis, max_age_days=7.0, dry_run=True)
    assert len(dry_results) == 1
    assert dry_results[0]["job_id"] == "zombie1"
    assert await blackboard.get_job_status("zombie1") == JobStatus.RUNNING

    apply_results = await clean_zombie_jobs(redis, max_age_days=7.0, dry_run=False)
    assert len(apply_results) == 1
    assert await blackboard.get_job_status("zombie1") == JobStatus.FAILED
    assert await blackboard.get_job_status("fresh1") == JobStatus.RUNNING
    assert "zombie1" not in redis._sets.get("jobs:active", set())
