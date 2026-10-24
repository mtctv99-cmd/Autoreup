"""Tests for broker reconcile: orphan detection, shadow vs enforce, stale leases."""

from __future__ import annotations

import asyncio
import subprocess
import sys
import time
from pathlib import Path

from sever.services.browser_broker import (
    acquire,
    lease_key,
    reconcile,
    scan_owned_processes,
)


class _FakeRedis:
    def __init__(self) -> None:
        self.store: dict[str, str] = {}

    async def get(self, key: str):
        return self.store.get(key)

    async def set(self, key: str, value: str, *args, **kwargs):
        if kwargs.get("nx") and key in self.store:
            return None
        self.store[key] = value
        return True

    async def delete(self, key: str):
        return 1 if self.store.pop(key, None) is not None else 0

    async def eval(self, _script: str, _n: int, key: str, token: str):
        if self.store.get(key) != token:
            return 0
        del self.store[key]
        return 1


def _spawn_browser_like(profile_dir: Path) -> subprocess.Popen:
    return subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)", f"--user-data-dir={profile_dir}"]
    )


def test_scan_finds_the_oldest_process_for_a_profile(tmp_path: Path) -> None:
    profile = tmp_path / "p1"
    profile.mkdir()
    proc = _spawn_browser_like(profile)
    try:
        time.sleep(0.5)
        found = scan_owned_processes(tmp_path, name_filter=("python",))
        assert "p1" in found
        assert found["p1"].pid == proc.pid
    finally:
        proc.kill()
        proc.wait(timeout=10)


def test_shadow_reconcile_reports_but_does_not_kill(tmp_path: Path) -> None:
    profile = tmp_path / "p1"
    profile.mkdir()
    proc = _spawn_browser_like(profile)
    try:
        time.sleep(0.5)
        actions = asyncio.run(
            reconcile(_FakeRedis(), tmp_path, mode="shadow", name_filter=("python",))
        )
        assert actions["orphans"] == 1
        assert actions["killed"] == 0
        assert proc.poll() is None
    finally:
        proc.kill()
        proc.wait(timeout=10)


def test_enforce_reconcile_kills_an_unleased_browser(tmp_path: Path) -> None:
    profile = tmp_path / "p1"
    profile.mkdir()
    proc = _spawn_browser_like(profile)
    try:
        time.sleep(0.5)
        actions = asyncio.run(
            reconcile(_FakeRedis(), tmp_path, mode="on", name_filter=("python",))
        )
        assert actions["killed"] == 1
        proc.wait(timeout=15)
        assert proc.poll() is not None
    finally:
        if proc.poll() is None:
            proc.kill()


def test_stale_lease_is_dropped_when_no_process_holds_the_profile(tmp_path: Path) -> None:
    profile = tmp_path / "p1"
    profile.mkdir()
    redis = _FakeRedis()

    async def scenario():
        lease = await acquire(redis, "p1", "controller:c1")
        assert lease is not None
        assert lease_key("p1") in redis.store
        actions = await reconcile(redis, tmp_path, mode="shadow", name_filter=("python",))
        assert actions["stale_leases"] == 1
        assert lease_key("p1") not in redis.store

    asyncio.run(scenario())


def test_leased_live_browser_is_not_an_orphan(tmp_path: Path) -> None:
    profile = tmp_path / "p1"
    profile.mkdir()
    redis = _FakeRedis()
    proc = _spawn_browser_like(profile)
    try:
        time.sleep(0.5)

        async def scenario():
            assert await acquire(redis, "p1", "controller:c1") is not None
            actions = await reconcile(redis, tmp_path, mode="on", name_filter=("python",))
            assert actions["orphans"] == 0
            assert proc.poll() is None

        asyncio.run(scenario())
    finally:
        proc.kill()
        proc.wait(timeout=10)
