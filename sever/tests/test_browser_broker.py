"""Unit tests for the browser broker predicates and lease (no browser needed)."""

from __future__ import annotations

import asyncio
import os
import time
from pathlib import Path

from sever.services.browser_broker import (
    Liveness,
    Lease,
    ProcessInfo,
    acquire,
    profile_liveness,
    release,
    renew,
    restore_allowed,
)


class _FakeRedis:
    def __init__(self) -> None:
        self.store: dict[str, str] = {}
        self.ttl: dict[str, int] = {}

    async def set(self, key: str, value: str, *args, **kwargs):
        if kwargs.get("nx") and key in self.store:
            return None
        self.store[key] = value
        if "ex" in kwargs:
            self.ttl[key] = int(kwargs["ex"])
        return True

    async def eval(self, script: str, _numkeys: int, key: str, token: str, *args):
        if self.store.get(key) != token:
            return 0
        if "'expire'" in script:
            self.ttl[key] = int(args[0])
            return 1
        del self.store[key]
        return 1


def test_liveness_is_tri_state(tmp_path: Path) -> None:
    profile = tmp_path / "a1"
    profile.mkdir()
    assert profile_liveness(profile, None) is Liveness.DEAD
    assert profile_liveness(profile, None, lookup_failed=True) is Liveness.UNKNOWN

    owner = ProcessInfo(pid=42, cmdline=f"chrome --user-data-dir={profile}", create_time=100.0)
    assert profile_liveness(profile, owner, acquired_at=100.0) is Liveness.LIVE

    stranger = ProcessInfo(pid=42, cmdline=f"chrome --user-data-dir={tmp_path / 'other'}", create_time=100.0)
    assert profile_liveness(profile, stranger) is Liveness.DEAD

    recycled = ProcessInfo(pid=42, cmdline=f"chrome --user-data-dir={profile}", create_time=10.0)
    assert profile_liveness(profile, recycled, acquired_at=100.0) is Liveness.DEAD


def test_restore_requires_dead_owner_and_torn_db(tmp_path: Path) -> None:
    default = tmp_path / "Default"
    default.mkdir()
    cookie_db = default / "Cookies"

    # No DB at all: restoring is safe.
    assert restore_allowed(tmp_path, Liveness.DEAD, wal_active=False) is True

    cookie_db.write_bytes(b"x" * 4096)
    assert restore_allowed(tmp_path, Liveness.DEAD, wal_active=False) is False
    assert restore_allowed(tmp_path, Liveness.LIVE, wal_active=False) is False
    assert restore_allowed(tmp_path, Liveness.UNKNOWN, wal_active=False) is False

    cookie_db.write_bytes(b"x" * 100)
    assert restore_allowed(tmp_path, Liveness.DEAD, wal_active=False) is True
    assert restore_allowed(tmp_path, Liveness.DEAD, wal_active=True) is False


def test_lease_is_exclusive_and_fenced() -> None:
    async def scenario():
        redis = _FakeRedis()
        first = await acquire(redis, "p1", "upload:job1")
        assert first is not None
        second = await acquire(redis, "p1", "refresh:controller")
        assert second is None

        stale = Lease(
            profile_id="p1",
            token="stale-token",
            owner="dead-worker",
            acquired_at=time.time() - 100,
            ttl=1800,
        )
        assert await release(redis, stale) is False
        assert await renew(redis, stale) is False

        assert await renew(redis, first, ttl=900) is True
        assert redis.ttl[first.key] == 900
        assert await release(redis, first) is True
        assert first.key not in redis.store
        assert await acquire(redis, "p1", "upload:job2") is not None

    asyncio.run(scenario())


def test_liveness_resolves_relative_user_data_dir(tmp_path, monkeypatch) -> None:
    """Prod launches Chrome with a relative --user-data-dir; the broker receives
    an absolute path. The predicate must resolve one against the other."""
    profile = tmp_path / "data" / "browser_profiles" / "a1"
    profile.mkdir(parents=True)
    monkeypatch.setattr(os, "getcwd", lambda: str(tmp_path))
    proc = ProcessInfo(
        pid=7,
        cmdline="chrome --user-data-dir=data/browser_profiles/a1",
        create_time=100.0,
    )
    assert profile_liveness(profile, proc) is Liveness.LIVE
