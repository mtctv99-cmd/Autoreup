from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
import pytest

from sever.core.keys import active_jobs_key, job_key, queue_key
from sever.tests.test_blackboard import _FakeRedis
from sever.tools.drain_zombies_and_queues import run_drain


@pytest.mark.asyncio
async def test_run_drain_dry_run_and_apply():
    redis = _FakeRedis()
    now = datetime.now(tz=timezone.utc)
    old_ts = (now - timedelta(hours=72)).isoformat()
    new_ts = (now - timedelta(hours=2)).isoformat()

    # Job 1: Old zombie job (>48h, no inflight)
    j1 = "11111111-1111-1111-1111-111111111111"
    await redis.hset(job_key(j1), mapping={"status": "running", "updated_at": old_ts, "title": "Old Movie"})
    await redis.sadd(active_jobs_key(), j1)

    # Job 2: Fresh active job (2h old)
    j2 = "22222222-2222-2222-2222-222222222222"
    await redis.hset(job_key(j2), mapping={"status": "running", "updated_at": new_ts, "title": "Fresh Movie"})
    await redis.sadd(active_jobs_key(), j2)

    # Push items to queue:overlay_chunk
    qkey = queue_key("overlay_chunk")
    await redis.rpush(qkey, json.dumps({"job_id": j1, "chunk": 0}))
    await redis.rpush(qkey, json.dumps({"job_id": j2, "chunk": 0}))
    await redis.rpush(qkey, json.dumps({"job_id": j1, "chunk": 1}))

    # 1. Test Dry-Run
    res_dry = await run_drain(redis, max_age_hours=48.0, dry_run=True)
    assert res_dry["zombies_count"] == 1
    assert res_dry["queue_total"] == 3
    assert res_dry["queue_purged"] == 2
    assert res_dry["queue_kept"] == 1

    # Verify nothing was changed in dry run
    assert await redis.sismember(active_jobs_key(), j1) is True
    assert await redis.llen(qkey) == 3

    # 2. Test Apply
    res_apply = await run_drain(redis, max_age_hours=48.0, dry_run=False)
    assert res_apply["zombies_count"] == 1
    assert res_apply["queue_kept"] == 1

    # Verify j1 was removed from active and queue was pruned
    assert await redis.sismember(active_jobs_key(), j1) is False
    assert await redis.sismember(active_jobs_key(), j2) is True
    assert await redis.llen(qkey) == 1

    remaining = await redis.lrange(qkey, 0, -1)
    d = json.loads(remaining[0].decode() if isinstance(remaining[0], bytes) else remaining[0])
    assert d["job_id"] == j2
