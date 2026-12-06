from __future__ import annotations

from datetime import datetime, timedelta, timezone
import fnmatch

from scripts.prune_redis_jobs import prune_redis_jobs


class _SyncFakePipeline:
    def __init__(self, client: "_SyncFakeRedis") -> None:
        self._client = client
        self._ops: list[tuple] = []

    def hmget(self, key: str, *fields: str) -> "_SyncFakePipeline":
        self._ops.append(("hmget", key, fields))
        return self

    def zrem(self, key: str, *members: str) -> "_SyncFakePipeline":
        self._ops.append(("zrem", key, members))
        return self

    def execute(self) -> list:
        results = []
        for op in self._ops:
            if op[0] == "hmget":
                _, key, fields = op
                h = self._client.hashes.get(key, {})
                results.append([h.get(f) for f in fields])
            elif op[0] == "zrem":
                _, key, members = op
                z = self._client.zsets.get(key, set())
                for m in members:
                    z.discard(m)
                results.append(1)
        self._ops.clear()
        return results


class _SyncFakeRedis:
    def __init__(self) -> None:
        self.hashes: dict[str, dict[str, str]] = {}
        self.lists: dict[str, list[str]] = {}
        self.sets: dict[str, set[str]] = {}
        self.zsets: dict[str, set[str]] = {}

    def smembers(self, key: str):
        return {v.encode() for v in self.sets.get(key, set())}

    def srem(self, key: str, *values: str) -> int:
        target = self.sets.get(key, set())
        removed = 0
        for v in values:
            if v in target:
                target.remove(v)
                removed += 1
        return removed

    def scan(self, cursor: int = 0, match: str = "*", count: int = 100):
        all_keys = sorted(set(self.hashes) | set(self.lists))
        matched = [k.encode() for k in all_keys if fnmatch.fnmatch(k, match)]
        return 0, matched

    def pipeline(self, transaction: bool = False):
        return _SyncFakePipeline(self)

    def unlink(self, *keys: str) -> int:
        deleted = 0
        for k in keys:
            if k in self.hashes:
                del self.hashes[k]
                deleted += 1
            if k in self.lists:
                del self.lists[k]
                deleted += 1
        return deleted


def test_prune_redis_jobs_protects_active_recent_and_uploading() -> None:
    now = datetime(2026, 12, 6, 12, 0, tzinfo=timezone.utc)
    old_iso = (now - timedelta(days=10)).isoformat()
    recent_iso = (now - timedelta(days=2)).isoformat()

    r = _SyncFakeRedis()
    # 1. Job uploaded cũ (>7 ngày) -> phải bị prune
    r.hashes["job:old-uploaded"] = {"status": "uploaded", "updated_at": old_iso, "series_key": "s1"}
    r.hashes["job:old-uploaded:chunk:0"] = {"stt_state": "done"}
    r.lists["job:old-uploaded:audit"] = ["ok"]
    r.sets["jobs:all"] = {"old-uploaded", "recent-uploaded", "ready-upload", "active-bug"}
    r.zsets["series:s1:episodes"] = {"old-uploaded"}

    # 2. Job uploaded mới (<7 ngày) -> giữ lại
    r.hashes["job:recent-uploaded"] = {"status": "uploaded", "updated_at": recent_iso}
    r.hashes["job:recent-uploaded:chunk:0"] = {"stt_state": "done"}

    # 3. Job ready_for_upload cũ -> bảo vệ tuyệt đối
    r.hashes["job:ready-upload"] = {"status": "ready_for_upload", "updated_at": old_iso}

    # 4. Job dù status failed nhưng vẫn nằm trong jobs:active -> bảo vệ tuyệt đối
    r.hashes["job:active-bug"] = {"status": "failed", "updated_at": old_iso}
    r.sets["jobs:active"] = {"active-bug"}

    dry = prune_redis_jobs(r, min_age_days=7, apply=False, sleep_seconds=0, now=now)
    assert dry.apply is False
    assert dry.prunable_jobs == 1
    assert dry.pruned_keys == 3
    assert "job:old-uploaded" in r.hashes

    applied = prune_redis_jobs(r, min_age_days=7, apply=True, sleep_seconds=0, now=now)
    assert applied.apply is True
    assert applied.prunable_jobs == 1
    assert applied.pruned_keys == 3
    assert "job:old-uploaded" not in r.hashes
    assert "job:old-uploaded:chunk:0" not in r.hashes
    assert "job:old-uploaded:audit" not in r.lists
    assert "old-uploaded" not in r.sets["jobs:all"]
    assert "old-uploaded" not in r.zsets["series:s1:episodes"]

    assert "job:recent-uploaded" in r.hashes
    assert "job:ready-upload" in r.hashes
    assert "job:active-bug" in r.hashes
