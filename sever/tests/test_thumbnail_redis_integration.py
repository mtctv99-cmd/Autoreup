"""Thumbnail ownership contracts against an isolated, disposable Redis server."""

import asyncio
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest
import pytest_asyncio
import redis.asyncio as aioredis

from sever.workers import thumbnail_worker


pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(sys.platform != "linux", reason="isolated Redis uses a Linux Unix socket"),
]


@pytest_asyncio.fixture
async def isolated_redis():
    executable = shutil.which("redis-server")
    if not executable:
        pytest.skip("redis-server is not installed")
    with tempfile.TemporaryDirectory(prefix="thumbnail-redis-") as directory:
        socket = Path(directory) / "redis.sock"
        process = subprocess.Popen(
            [executable, "--port", "0", "--unixsocket", str(socket),
             "--save", "", "--appendonly", "no", "--dir", directory],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        client = aioredis.Redis(unix_socket_path=str(socket), decode_responses=False)
        try:
            deadline = time.monotonic() + 5
            while True:
                try:
                    await client.ping()
                    break
                except (ConnectionError, aioredis.ConnectionError):
                    if process.poll() is not None or time.monotonic() >= deadline:
                        pytest.fail("isolated redis-server failed to start")
                    await asyncio.sleep(.02)
            yield client
        finally:
            try:
                await client.aclose()
            finally:
                if process.poll() is None:
                    process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)


async def test_recovery_preserves_live_claim_and_recovers_expired_once(isolated_redis):
    redis = isolated_redis
    live, expired = "thumbnail:processing:live", "thumbnail:processing:expired"
    await redis.rpush(live, "live-job")
    await redis.set(live + ":lease", "1", ex=120)
    await redis.rpush(expired, "first", "second")
    await redis.set(expired + ":lease", "1", ex=120)
    await redis.pexpire(expired + ":lease", 0)
    # Concurrent recovery must not duplicate or lose any abandoned claims.
    workers = [thumbnail_worker.ThumbnailWorker(redis) for _ in range(2)]
    await asyncio.gather(*(worker._recover_expired() for worker in workers))
    assert await redis.lrange(live, 0, -1) == [b"live-job"]
    assert await redis.exists(live + ":lease") == 1
    assert await redis.lrange(expired, 0, -1) == []
    assert await redis.lrange(thumbnail_worker.THUMBNAIL_QUEUE_KEY, 0, -1) == [b"first", b"second"]


async def test_ack_retry_is_atomic_and_idempotent_for_bytes_claim(isolated_redis):
    redis = isolated_redis
    worker = thumbnail_worker.ThumbnailWorker(redis)
    processing = "thumbnail:processing:ack"
    await redis.rpush(processing, b"claimed", b"other")
    await asyncio.gather(*(worker._ack(processing, b"claimed", "retry") for _ in range(2)))
    assert await redis.lrange(processing, 0, -1) == [b"other"]
    assert await redis.lrange(thumbnail_worker.THUMBNAIL_QUEUE_KEY, 0, -1) == [b"retry"]
    await worker._ack(processing, "other")
    assert await redis.exists(processing) == 0
    assert await redis.lrange(thumbnail_worker.THUMBNAIL_QUEUE_KEY, 0, -1) == [b"retry"]


async def test_token_renew_and_release_cannot_change_replacement(isolated_redis, monkeypatch):
    redis = isolated_redis
    key = "lock:thumbnail:job"
    await redis.set(key, "replacement", ex=30)
    real_sleep = asyncio.sleep
    ticks = 0
    async def immediate_tick(_):
        nonlocal ticks
        ticks += 1
        if ticks > 1:
            raise asyncio.CancelledError
        await real_sleep(0)
    monkeypatch.setattr(thumbnail_worker.asyncio, "sleep", immediate_tick)
    with pytest.raises(RuntimeError, match="ownership lost"):
        await thumbnail_worker._renew_thumbnail_lock(redis, key, "old-owner")
    assert 0 < await redis.ttl(key) <= 30
    await thumbnail_worker._release_thumbnail_lock(redis, key, "old-owner")
    assert await redis.get(key) == b"replacement"
    ticks = 0
    with pytest.raises(asyncio.CancelledError):
        await thumbnail_worker._renew_thumbnail_lock(redis, key, "replacement")
    assert await redis.ttl(key) > 290
    await thumbnail_worker._release_thumbnail_lock(redis, key, "replacement")
    assert await redis.exists(key) == 0
