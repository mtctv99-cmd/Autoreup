from __future__ import annotations

import asyncio
from collections import Counter

import pytest

from sever.recovery import tts_gap_reconciler as gap


class _Redis:
    """Binary Redis replies with a controllable clock and real NX/EX behavior."""

    def __init__(self) -> None:
        self.now = 0
        self.values: dict[str, bytes] = {}
        self.expiry: dict[str, int] = {}
        self.writes: list[str] = []

    async def get(self, key: str) -> bytes | None:
        if self.expiry.get(key, self.now + 1) <= self.now:
            self.values.pop(key, None)
            self.expiry.pop(key, None)
        return self.values.get(key)

    async def set(self, key: str, value: str, *, nx: bool = False, ex: int | None = None) -> bool:
        if nx and await self.get(key) is not None:
            return False
        self.values[key] = value.encode()
        if ex is not None:
            self.expiry[key] = self.now + ex
        else:
            self.expiry.pop(key, None)
        self.writes.append(key)
        return True


class _Blackboard:
    def __init__(self, jobs: list[str]) -> None:
        self.jobs = set(jobs)
        self.fields = {
            jid: {"status": "running", "tts_state": "pending", "overlay_chunk_state": "pending"}
            for jid in jobs
        }
        self.active_reads = 0

    async def get_active_job_ids(self) -> set[bytes]:
        self.active_reads += 1
        return {jid.encode() for jid in self.jobs}

    async def get_job_fields(self, job_id: str) -> dict[str, str]:
        return self.fields.get(job_id, {})


def _record(monkeypatch, calls: list[str]) -> None:
    async def reconcile(_blackboard, job_id):
        calls.append(job_id)
        return {"marked": 0, "tts_emitted": 1, "overlay_pushed": 0, "watermark_pushed": 0}

    monkeypatch.setattr(gap, "reconcile_job", reconcile)


@pytest.mark.asyncio
async def test_49_jobs_do_not_starve_across_100_bounded_cycles(monkeypatch) -> None:
    redis = _Redis()
    jobs = [f"job-{i:03}" for i in range(49)]
    blackboard = _Blackboard(jobs)
    calls: list[tuple[str, int]] = []

    async def reconcile(_blackboard, job_id):
        calls.append((job_id, redis.now))
        return {"marked": 0, "tts_emitted": 1, "overlay_pushed": 0, "watermark_pushed": 0}

    monkeypatch.setattr(gap, "reconcile_job", reconcile)
    for tick in range(100):
        redis.now = tick * 30
        before = len(calls)
        result = await gap.reconcile_active_jobs(redis, blackboard)
        assert result["jobs"] == len(calls) - before <= 2
        assert result["tts_emitted"] == result["jobs"]
        if tick == 24:
            # Every job is reached within one rotation, even though early
            # cooldowns expired before the cursor reached the final job.
            assert {jid for jid, _ in calls} == set(jobs)

    counts = Counter(jid for jid, _ in calls)
    assert set(counts) == set(jobs)
    assert min(counts.values()) >= 4
    for jid in jobs:
        times = [at for called, at in calls if called == jid]
        assert all(second - first >= 300 for first, second in zip(times, times[1:]))


@pytest.mark.asyncio
async def test_restart_uses_persisted_binary_cursor_after_cooldowns_expire(monkeypatch) -> None:
    redis = _Redis()
    calls: list[str] = []
    _record(monkeypatch, calls)
    jobs = ["a", "b", "c", "d"]
    await gap.reconcile_active_jobs(redis, _Blackboard(jobs))
    assert calls == ["a", "b"]
    redis.now = 600
    # A fresh blackboard/worker and expired cooldowns must still start after b.
    await gap.reconcile_active_jobs(redis, _Blackboard(jobs))
    assert calls == ["a", "b", "c", "d"]


@pytest.mark.asyncio
async def test_removed_cursor_churn_wrap_and_cooldown_skip(monkeypatch) -> None:
    redis = _Redis()
    calls: list[str] = []
    _record(monkeypatch, calls)
    await redis.set(gap._RECONCILE_CURSOR_KEY, "c")
    blackboard = _Blackboard(["a", "b", "d", "e", "g"])
    await redis.set(gap._RECONCILE_LOCK_PREFIX + "d", "1", nx=True, ex=300)
    await gap.reconcile_active_jobs(redis, blackboard)
    assert calls == ["e", "g"]
    await gap.reconcile_active_jobs(redis, blackboard)
    assert calls == ["e", "g", "a", "b"]
    redis.now = 300
    await gap.reconcile_active_jobs(redis, blackboard)
    assert calls[-2:] == ["d", "e"]


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [RuntimeError("job failed"), asyncio.CancelledError()])
async def test_progress_survives_exception_or_outer_timeout_cancellation(monkeypatch, error) -> None:
    redis = _Redis()
    blackboard = _Blackboard(["a", "b", "c"])

    async def fail(_blackboard, job_id):
        assert job_id == "a"
        assert await redis.get(gap._RECONCILE_CURSOR_KEY) == b"a"
        raise error

    monkeypatch.setattr(gap, "reconcile_job", fail)
    with pytest.raises(type(error)):
        await gap.reconcile_active_jobs(redis, blackboard)
    redis.now = 600
    calls: list[str] = []
    _record(monkeypatch, calls)
    await gap.reconcile_active_jobs(redis, _Blackboard(["a", "b", "c"]))
    assert calls == ["b", "c"]


@pytest.mark.asyncio
@pytest.mark.parametrize("max_jobs", [0, -1])
async def test_nonpositive_budget_does_no_reads_or_writes(monkeypatch, max_jobs) -> None:
    redis = _Redis()
    blackboard = _Blackboard(["a"])
    calls: list[str] = []
    _record(monkeypatch, calls)
    result = await gap.reconcile_active_jobs(redis, blackboard, max_jobs=max_jobs)
    assert not any(result.values())
    assert blackboard.active_reads == 0
    assert not redis.writes
    assert not calls


@pytest.mark.asyncio
async def test_terminal_and_finished_jobs_still_do_not_consume_batch(monkeypatch) -> None:
    redis = _Redis()
    blackboard = _Blackboard(["a", "b", "c", "d", "e"])
    blackboard.fields["a"]["status"] = "completed"
    blackboard.fields["b"].update(tts_state="done", overlay_chunk_state="done")
    blackboard.fields.pop("c")
    calls: list[str] = []
    _record(monkeypatch, calls)
    result = await gap.reconcile_active_jobs(redis, blackboard)
    assert result["jobs"] == 2
    assert calls == ["d", "e"]
