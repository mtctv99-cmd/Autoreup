"""Unit tests for BlackboardClient (Task 3.3).

Feature: sever-v2-rewrite
Tests: Requirements 3.4, 3.5, 3.6

These tests use a tiny in-memory async Redis double so they stay deterministic
and do not depend on local Redis credentials.
"""

from __future__ import annotations

import asyncio
import json
import fnmatch
import time
from collections.abc import AsyncIterator
from datetime import datetime, timezone

import pytest
import pytest_asyncio

from sever.core.blackboard import BlackboardClient
from sever.core.enums import JobStatus, StageState
from sever.api.services.actions import enqueue_manual_retry
from sever.core.events import AuditTrailRecord
from sever.core.keys import audit_key, chunk_key, inflight_key, job_key, queue_key, segment_key
from sever.core.transitions import InvalidTransitionError


class _FakeRedis:
    def __init__(self) -> None:
        self._hashes: dict[str, dict[str, str]] = {}
        self._strings: dict[str, str] = {}
        self._lists: dict[str, list[str]] = {}
        self._sets: dict[str, set[str]] = {}
        self._zsets: dict[str, dict[str, float]] = {}
        self._expires_at: dict[str, float] = {}

    def _purge_if_expired(self, key: str) -> None:
        expires_at = self._expires_at.get(key)
        if expires_at is not None and time.monotonic() >= expires_at:
            self._expires_at.pop(key, None)
            self._strings.pop(key, None)
            self._hashes.pop(key, None)
            self._lists.pop(key, None)
            self._sets.pop(key, None)

    async def hget(self, key: str, field: str):
        self._purge_if_expired(key)
        value = self._hashes.get(key, {}).get(field)
        return value.encode() if value is not None else None

    async def hset(self, key: str, field: str | None = None, value: str | None = None, mapping: dict[str, str] | None = None):
        self._purge_if_expired(key)
        target = self._hashes.setdefault(key, {})
        if mapping is not None:
            target.update(mapping)
        elif field is not None and value is not None:
            target[field] = value
        return 1

    async def hgetall(self, key: str):
        self._purge_if_expired(key)
        if key in self._strings or key in self._lists or key in self._sets:
            raise TypeError("WRONGTYPE Operation against a key holding the wrong kind of value")
        return {
            field.encode(): value.encode()
            for field, value in self._hashes.get(key, {}).items()
        }

    async def hincrby(self, key: str, field: str, increment: int = 1) -> int:
        self._purge_if_expired(key)
        target = self._hashes.setdefault(key, {})
        current = int(target.get(field, "0"))
        next_val = current + increment
        target[field] = str(next_val)
        return next_val

    async def hdel(self, key: str, *fields: str) -> int:
        self._purge_if_expired(key)
        target = self._hashes.get(key, {})
        removed = 0
        for field in fields:
            if field in target:
                target.pop(field, None)
                removed += 1
        return removed

    async def scan_iter(self, match: str = "*", count: int = 100):
        import fnmatch
        for key in list(self._hashes.keys()):
            if fnmatch.fnmatch(key, match):
                yield key.encode() if isinstance(key, str) else key

    async def ltrim(self, key: str, start: int, stop: int) -> bool:
        lst = self._lists.get(key, [])
        if not lst:
            return True
        if stop == -1:
            self._lists[key] = lst[start:] if start < 0 else lst[start:]
        else:
            self._lists[key] = lst[start : stop + 1]
        return True

    async def type(self, key: str):
        self._purge_if_expired(key)
        if key in self._hashes:
            return b"hash"
        if key in self._strings:
            return b"string"
        if key in self._lists:
            return b"list"
        if key in self._sets:
            return b"set"
        return b"none"

    async def incr(self, key: str) -> int:
        self._purge_if_expired(key)
        current = int(self._strings.get(key, "0"))
        next_val = current + 1
        self._strings[key] = str(next_val)
        return next_val

    async def get(self, key: str):
        self._purge_if_expired(key)
        value = self._strings.get(key)
        return value.encode() if value is not None else None

    async def setex(self, key: str, seconds: int, value: str) -> bool:
        self._purge_if_expired(key)
        self._strings[key] = value
        self._expires_at[key] = time.monotonic() + seconds
        return True

    async def set(self, key: str, value: str, nx: bool = False, ex: int | None = None):
        self._purge_if_expired(key)
        if nx and (key in self._strings or key in self._hashes):
            return False
        self._strings[key] = value
        if ex is not None:
            self._expires_at[key] = time.monotonic() + ex
        else:
            self._expires_at.pop(key, None)
        return True

    async def exists(self, key: str) -> int:
        self._purge_if_expired(key)
        return int(key in self._strings or key in self._hashes)

    async def scan(self, cursor: int = 0, match: str | None = None, count: int = 10):
        all_keys = list(self._hashes.keys()) + list(self._strings.keys()) + list(self._lists.keys()) + list(self._sets.keys())
        unique_keys = sorted(set(all_keys))
        if match is not None:
            unique_keys = [key for key in unique_keys if fnmatch.fnmatch(key, match)]
        if cursor >= len(unique_keys):
            return 0, []
        next_cursor = cursor + count
        batch = unique_keys[cursor:next_cursor]
        if next_cursor >= len(unique_keys):
            next_cursor = 0
        return next_cursor, [key.encode() for key in batch]

    async def keys(self, pattern: str = "*") -> list[bytes]:
        all_keys = list(self._hashes.keys()) + list(self._strings.keys()) + list(self._lists.keys()) + list(self._sets.keys())
        unique_keys = sorted(set(all_keys))
        if pattern is not None:
            unique_keys = [key for key in unique_keys if fnmatch.fnmatch(key, pattern)]
        return [key.encode() for key in unique_keys]

    async def ttl(self, key: str) -> int:
        self._purge_if_expired(key)
        expires_at = self._expires_at.get(key)
        if expires_at is None:
            return -1
        remaining = int(expires_at - time.monotonic())
        return max(remaining, 0)

    async def expire(self, key: str, ttl: int) -> bool:
        self._purge_if_expired(key)
        if key not in self._strings and key not in self._hashes and key not in self._lists and key not in self._sets:
            return False
        self._expires_at[key] = time.monotonic() + ttl
        return True

    async def persist(self, key: str) -> bool:
        self._purge_if_expired(key)
        if key in self._expires_at:
            self._expires_at.pop(key, None)
            return True
        return False

    async def unlink(self, *keys: str) -> int:
        return await self.delete(*keys)

    async def delete(self, *keys: str) -> int:
        deleted = 0
        for key in keys:
            self._purge_if_expired(key)
            existed = int(key in self._strings or key in self._hashes or key in self._lists or key in self._sets)
            self._strings.pop(key, None)
            self._hashes.pop(key, None)
            self._lists.pop(key, None)
            self._sets.pop(key, None)
            self._expires_at.pop(key, None)
            deleted += existed
        return deleted

    async def rpush(self, key: str, *values: str) -> int:
        self._purge_if_expired(key)
        target = self._lists.setdefault(key, [])
        target.extend(values)
        return len(target)

    async def blpop(self, key: str, timeout: int = 0):
        self._purge_if_expired(key)
        values = self._lists.get(key, [])
        if not values:
            return None
        value = values.pop(0)
        return key.encode(), value.encode()

    async def lrange(self, key: str, start: int, end: int):
        self._purge_if_expired(key)
        values = self._lists.get(key, [])
        if end == -1:
            end = len(values) - 1
        return [value.encode() for value in values[start : end + 1]]

    def _lrem_sync(self, key: str, count: int, value: str) -> int:
        self._purge_if_expired(key)
        values = self._lists.get(key, [])
        original_len = len(values)
        val_str = value.decode("utf-8", errors="ignore") if isinstance(value, bytes) else str(value)
        def _match(item):
            item_str = item.decode("utf-8", errors="ignore") if isinstance(item, bytes) else str(item)
            return item_str == val_str

        if count == 0:
            self._lists[key] = [item for item in values if not _match(item)]
        else:
            remaining = abs(count)
            iterable = range(len(values)) if count > 0 else range(len(values) - 1, -1, -1)
            indexes: set[int] = set()
            for index in iterable:
                if _match(values[index]) and remaining > 0:
                    indexes.add(index)
                    remaining -= 1
            self._lists[key] = [item for index, item in enumerate(values) if index not in indexes]
        return original_len - len(self._lists.get(key, []))

    async def lrem(self, key: str, count: int, value: str) -> int:
        return self._lrem_sync(key, count, value)

    def pipeline(self, transaction: bool = True):
        return _FakePipeline(self)

    async def llen(self, key: str) -> int:
        self._purge_if_expired(key)
        return len(self._lists.get(key, []))

    async def lpop(self, key: str, count: int | None = None):
        self._purge_if_expired(key)
        values = self._lists.get(key, [])
        if not values:
            return [] if count is not None else None
        if count is None:
            return values.pop(0).encode()
        popped = []
        for _ in range(min(count, len(values))):
            popped.append(values.pop(0).encode())
        return popped

    async def sadd(self, key: str, *values: str) -> int:
        self._purge_if_expired(key)
        target = self._sets.setdefault(key, set())
        before = len(target)
        target.update(str(value) for value in values)
        return len(target) - before

    async def smembers(self, key: str):
        self._purge_if_expired(key)
        return {value.encode() for value in self._sets.get(key, set())}

    async def sismember(self, key: str, value: str) -> bool:
        self._purge_if_expired(key)
        return str(value) in self._sets.get(key, set())

    async def scard(self, key: str) -> int:
        self._purge_if_expired(key)
        return len(self._sets.get(key, set()))

    async def zadd(self, key: str, mapping: dict[str, float]) -> int:
        self._purge_if_expired(key)
        target = self._zsets.setdefault(key, {})
        added = 0
        for member, score in mapping.items():
            if member not in target:
                added += 1
            target[str(member)] = float(score)
        return added

    async def zrangebyscore(self, key: str, min_score: str, max_score: str, *, withscores: bool = False):
        self._purge_if_expired(key)
        target = self._zsets.get(key, {})
        lo = float("-inf") if min_score == "-inf" else float(min_score)
        hi = float(max_score)
        result = [
            member.encode() if isinstance(member, str) else member
            for member, score in target.items()
            if lo <= float(score) <= hi
        ]
        return result

    async def eval(self, script: str, numkeys: int, *args):
        # Support basic lock evaluation and thumbnail processing list recovery
        if "redis.call('EXISTS', KEYS[2]) == 1" in script:
            proc_key, lease_key, queue_key = args[0], args[1], args[2]
            if await self.exists(lease_key):
                return 0
            items = self._lists.get(proc_key, [])
            moved = len(items)
            if moved:
                self._lists.setdefault(queue_key, []).extend(items)
                self._lists[proc_key] = []
            return moved
        if "redis.call('get', KEYS[1]) == ARGV[1]" in script or "redis.call(\"get\", KEYS[1]) == ARGV[1]" in script:
            key = args[0]
            val = args[1]
            current = self._strings.get(key)
            if current == val:
                self._strings.pop(key, None)
                return 1
            return 0
        return 0

    async def zrem(self, key: str, *values: str) -> int:
        self._purge_if_expired(key)
        target = self._zsets.get(key, {})
        removed = 0
        for value in values:
            if str(value) in target:
                del target[str(value)]
                removed += 1
        return removed

    async def srem(self, key: str, *values: str) -> int:
        self._purge_if_expired(key)
        target = self._sets.get(key, set())
        removed = 0
        for value in values:
            v = value.decode("utf-8", errors="ignore") if isinstance(value, bytes) else str(value)
            if v in target:
                target.remove(v)
                removed += 1
        return removed

    async def flushdb(self) -> None:
        self._hashes.clear()
        self._strings.clear()
        self._lists.clear()
        self._sets.clear()
        self._expires_at.clear()

    async def close(self) -> None:
        return None

    # ------------------------------------------------------------------
    # Script (EVAL) interface — mimics redis-py's register_script()
    # ------------------------------------------------------------------

    def register_script(self, script: str) -> "_FakeScript":
        """Register *script* and return a callable that mirrors AsyncScript.

        We can't run real Lua in tests, so we recognise our own scripts by
        text and dispatch to a Python implementation that preserves the
        atomic semantics each script was designed for.
        """
        return _FakeScript(self, script)


class _FakePipeline:
    def __init__(self, redis: _FakeRedis) -> None:
        self._redis = redis
        self._commands: list[tuple[str, tuple[str, ...]]] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        self._commands.clear()

    def lrem(self, key: str, count: int, value: str):
        self._commands.append(("lrem", (key, str(count), value)))
        return self

    def ltrim(self, key: str, start: int, stop: int):
        self._commands.append(("ltrim", (key, start, stop)))
        return self

    def rpush(self, key: str, *values: str):
        self._commands.append(("rpush", (key, *values)))
        return self

    def hset(self, key: str, mapping: dict | None = None, **kwargs):
        self._commands.append(("hset", (key, mapping or kwargs)))
        return self

    def sadd(self, key: str, *values: str):
        self._commands.append(("sadd", (key, *values)))
        return self

    def delete(self, *keys: str):
        self._commands.append(("delete", keys))
        return self

    def srem(self, key: str, *values: str):
        self._commands.append(("srem", (key, *values)))
        return self

    def hgetall(self, key: str):
        self._commands.append(("hgetall", (key,)))
        return self

    async def execute(self):
        results: list = []
        for name, args in self._commands:
            if name == "lrem":
                key, count, value = args
                results.append(self._redis._lrem_sync(key, int(count), value))
            elif name == "ltrim":
                key, start, stop = args
                results.append(await self._redis.ltrim(key, start, stop))
            elif name == "rpush":
                key, *values = args
                results.append(await self._redis.rpush(key, *values))
            elif name == "delete":
                results.append(await self._redis.delete(*args))
            elif name == "srem":
                key, *values = args
                results.append(await self._redis.srem(key, *values))
            elif name == "hset":
                key, mapping = args
                results.append(await self._redis.hset(key, mapping=mapping))
            elif name == "sadd":
                key, *values = args
                results.append(await self._redis.sadd(key, *values))
            elif name == "hgetall":
                key = args[0]
                results.append(await self._redis.hgetall(key))
        self._commands.clear()
        return results


class _FakeScript:
    """Mimic redis-py's :class:`AsyncScript` for our Lua CAS scripts.

    We don't ship a Lua interpreter into tests; instead we recognise our
    own scripts by exact text and dispatch to a Python implementation that
    preserves the atomic semantics each script was designed for.

    Adding a new Lua script to :mod:`sever.core.blackboard` requires a
    matching branch here so unit tests stay deterministic.
    """

    def __init__(self, redis: "_FakeRedis", script: str) -> None:
        self._redis = redis
        self._script = script

    async def __call__(
        self,
        keys: list[str] | tuple[str, ...] | None = None,
        args: list[str] | tuple[str, ...] | None = None,
    ) -> int:
        keys = list(keys or [])
        args = [str(a) for a in (args or [])]
        from sever.core.lua_scripts import LUA_CAS_HASH_FIELD, LUA_CREATE_JOB, LUA_ENQUEUE_DEDUP, LUA_RECOVERY_SCHEDULE

        if self._script == LUA_RECOVERY_SCHEDULE:
            for key in keys[2:]:
                self._redis._purge_if_expired(key)
                if key in self._redis._strings:
                    return 0
            fields = self._redis._hashes.setdefault(keys[0], {})
            if fields.get(args[0], "") != args[1]:
                return 0
            if any(fields.get(field, "") != value for field, value in json.loads(args[5]).items()):
                return 0
            if (
                (args[0] == "final_concat_state" or args[0].startswith("final_concat_state:"))
                and fields.get("recovery_terminal") == "true"
                and "recovery_terminal" not in json.loads(args[7])
                and (args[3] or args[2] in {"pending", "retry_scheduled"})
            ):
                return 0
            fields[args[0]] = args[2]
            if args[3]:
                if fields.get("runtime_state") != "processing":
                    fields.update(queue_state="queued", runtime_state="idle")
                    for field in ("error_code", "error_message", "recovery_deferred", "recovery_deferred_stage", "recovery_deferred_reason"):
                        fields.pop(field, None)
                self._redis._lrem_sync(keys[1], 0, args[3])
                self._redis._lists.setdefault(keys[1], []).append(args[3])
            fields.update(json.loads(args[4]))
            for field in json.loads(args[7]):
                fields.pop(field, None)
            aliases = set(json.loads(args[6]))
            if aliases:
                from sever.core.contracts import queue_item_identity
                for raw in list(self._redis._lists.get(keys[1], [])):
                    try:
                        identity = queue_item_identity("final_concat", json.loads(raw))
                    except (ValueError, TypeError):
                        identity = raw
                    if identity in aliases:
                        self._redis._lrem_sync(keys[1], 0, raw)
            return 1
        if self._script == LUA_CAS_HASH_FIELD:
            return await self._cas_hash_field(keys, args)
        if self._script == LUA_ENQUEUE_DEDUP:
            return await self._enqueue_dedup(keys, args)
        if self._script == LUA_CREATE_JOB:
            return await self._create_job_fake(keys, args)
        # Handle recovery lock release script: check-and-delete
        if "redis.call('get'" in self._script and "redis.call('del'" in self._script:
            return await self._check_and_delete(keys, args)
        raise NotImplementedError(
            f"Unrecognised Lua script in test fake (first 60 chars): {self._script[:60]!r}"
        )

    async def _check_and_delete(self, keys: list[str], args: list[str]) -> int:
        """Simulate: if GET key == arg[0] then DEL key; return 1/0."""
        key = keys[0]
        expected = args[0] if args else ""
        self._redis._purge_if_expired(key)
        current = self._redis._strings.get(key)
        if current == expected:
            self._redis._strings.pop(key, None)
            return 1
        return 0

    async def _cas_hash_field(self, keys: list[str], args: list[str]) -> int:
        if len(keys) != 1:
            raise ValueError("CAS script expects exactly one key")
        if len(args) < 3:
            raise ValueError("CAS script expects at least 3 ARGV entries")
        key = keys[0]
        field = args[0]
        expected = args[1]
        next_value = args[2]
        aux_field = args[3] if len(args) > 3 else ""
        aux_value = args[4] if len(args) > 4 else ""

        self._redis._purge_if_expired(key)
        if (
            (field == "final_concat_state" or field.startswith("final_concat_state:"))
            and next_value == "running"
            and self._redis._hashes.get(key, {}).get("recovery_terminal") == "true"
        ):
            return 0
        current = self._redis._hashes.get(key, {}).get(field)
        if expected == "":
            if current is not None and current != "":
                return 0
        else:
            if current is None or current != expected:
                return 0

        target = self._redis._hashes.setdefault(key, {})
        target[field] = next_value
        if aux_field:
            target[aux_field] = aux_value
        return 1

    async def _enqueue_dedup(self, keys: list[str], args: list[str]) -> int:
        """Simulate LREM(all variants) + RPUSH atomically."""
        if len(keys) not in (1, 2):
            raise ValueError("enqueue_dedup expects queue and optional owning job")
        key = keys[0]
        variants = args
        front = False
        if len(keys) == 2:
            if self._redis._hashes.get(keys[1], {}).get("recovery_terminal") == "true":
                return -1
            front = args[1] == "LPUSH"
            variants = [args[0], *args[2:]]
        for val in variants:
            self._redis._lrem_sync(key, 0, val)
        if front:
            target = self._redis._lists.setdefault(key, [])
            target.insert(0, args[0])
            return len(target)
        return await self._redis.rpush(key, args[0])

    async def _create_job_fake(self, keys: list[str], args: list[str]) -> int:
        """Fake the create_job Lua script: HSET fields, SADD to sets, ZADD series."""
        import json
        job_key_name = keys[0]
        all_key = keys[1]
        active_key = keys[2]
        series_key = keys[3] if len(keys) > 3 else ""
        fields_json = args[0]
        job_id = args[1]
        ep = int(args[2]) if len(args) > 2 else 0
        fields = json.loads(fields_json)
        target = self._redis._hashes.setdefault(job_key_name, {})
        target.update(fields)
        self._redis._sets.setdefault(all_key, set()).add(job_id)
        self._redis._sets.setdefault(active_key, set()).add(job_id)
        if series_key:
            self._redis._zsets.setdefault(series_key, {})[job_id] = float(ep)
        return 1


class _RaceRedis(_FakeRedis):
    def __init__(self) -> None:
        super().__init__()
        self._lrem_calls = 0
        self._both_lrem_started = asyncio.Event()

    async def lrem(self, key: str, count: int, value: str) -> int:
        removed = self._lrem_sync(key, count, value)
        self._lrem_calls += 1
        if self._lrem_calls >= 2:
            self._both_lrem_started.set()
        await self._both_lrem_started.wait()
        return removed


@pytest_asyncio.fixture
async def redis_client() -> AsyncIterator[_FakeRedis]:
    client = _FakeRedis()
    yield client
    await client.flushdb()
    await client.close()


@pytest_asyncio.fixture
async def blackboard(redis_client: _FakeRedis) -> BlackboardClient:
    return BlackboardClient(redis_client)


class TestJobStatusOperations:
    """Test job status read/write operations."""

    @pytest.mark.asyncio
    async def test_get_job_status_nonexistent(self, blackboard: BlackboardClient) -> None:
        """get_job_status should return None for nonexistent job."""
        status = await blackboard.get_job_status("nonexistent-job")
        assert status is None

    @pytest.mark.asyncio
    async def test_set_and_get_job_status(
        self, blackboard: BlackboardClient, redis_client: _FakeRedis
    ) -> None:
        """set_job_status should write and get_job_status should read correctly."""
        job_id = "test-job-1"

        # Create job with initial PENDING status (production flow)
        from datetime import datetime, timezone
        from sever.core.contracts import build_job_creation_fields
        fields = build_job_creation_fields("http://example.com/test.mp4", "Test Video", datetime.now(tz=timezone.utc).isoformat())
        await blackboard.create_job_record(job_id, fields)

        # Transition PENDING → RUNNING
        await blackboard.set_job_status(job_id, JobStatus.PENDING, JobStatus.RUNNING)

        # Read back
        status = await blackboard.get_job_status(job_id)
        assert status == JobStatus.RUNNING

        # Verify in Redis directly
        raw = await redis_client.hget(job_key(job_id), "status")
        assert raw.decode() == "running"

    @pytest.mark.asyncio
    async def test_set_job_status_invalid_transition_raises(
        self, blackboard: BlackboardClient
    ) -> None:
        """set_job_status should raise InvalidTransitionError on illegal transition."""
        job_id = "test-job-2"
        
        with pytest.raises(InvalidTransitionError) as exc_info:
            await blackboard.set_job_status(
                job_id, JobStatus.COMPLETED, JobStatus.RUNNING
            )
        assert exc_info.value.current == "completed"
        assert exc_info.value.next_state == "running"


class TestStageStateOperations:
    """Test stage state read/write operations."""

    @pytest.mark.asyncio
    async def test_get_stage_state_nonexistent(self, blackboard: BlackboardClient) -> None:
        """get_stage_state should return None for absent state at the correct scope."""
        state = await blackboard.get_stage_state("nonexistent-job", "translate", chunk_index=0)
        assert state is None

    @pytest.mark.asyncio
    async def test_get_stage_state_requires_scope_indexes(self, blackboard: BlackboardClient) -> None:
        # stt is chunk-scoped — missing chunk_index should raise
        with pytest.raises(ValueError):
            await blackboard.get_stage_state("nonexistent-job", "stt")

        # tts is segment-scoped — missing segment_index should raise
        with pytest.raises(ValueError):
            await blackboard.get_stage_state("nonexistent-job", "tts", chunk_index=0)

    @pytest.mark.asyncio
    async def test_set_and_get_stage_state(
        self, blackboard: BlackboardClient, redis_client: _FakeRedis
    ) -> None:
        """set_stage_state should write and get_stage_state should read correctly."""
        job_id = "test-job-3"
        stage = "stt"  # chunk-scoped stage

        # Set initial PENDING state (production flow: create_job_record sets this)
        await redis_client.hset(chunk_key(job_id, 0), f"{stage}_state", StageState.PENDING.value)

        await blackboard.set_stage_state(
            job_id, stage, StageState.PENDING, StageState.RUNNING, chunk_index=0
        )

        state = await blackboard.get_stage_state(job_id, stage, chunk_index=0)
        assert state == StageState.RUNNING

        raw = await redis_client.hget(chunk_key(job_id, 0), f"{stage}_state")
        assert raw.decode() == "running"

    @pytest.mark.asyncio
    async def test_set_and_get_job_scoped_stage_state(
        self, blackboard: BlackboardClient, redis_client: _FakeRedis
    ) -> None:
        job_id = "test-job-job-scope"
        stage = "metadata"

        # Set initial PENDING state
        await redis_client.hset(job_key(job_id), f"{stage}_state", StageState.PENDING.value)

        await blackboard.set_stage_state(job_id, stage, StageState.PENDING, StageState.RUNNING)

        state = await blackboard.get_stage_state(job_id, stage)
        assert state == StageState.RUNNING

        raw = await redis_client.hget(job_key(job_id), f"{stage}_state")
        assert raw.decode() == "running"

    @pytest.mark.asyncio
    async def test_set_and_get_segment_scoped_stage_state(
        self, blackboard: BlackboardClient, redis_client: _FakeRedis
    ) -> None:
        job_id = "test-job-segment-scope"
        stage = "tts"

        # Set initial PENDING state
        await redis_client.hset(segment_key(job_id, 0, 3), f"{stage}_state", StageState.PENDING.value)

        await blackboard.set_stage_state(
            job_id,
            stage,
            StageState.PENDING,
            StageState.RUNNING,
            chunk_index=0,
            segment_index=3,
        )

        state = await blackboard.get_stage_state(
            job_id,
            stage,
            chunk_index=0,
            segment_index=3,
        )
        assert state == StageState.RUNNING

        raw = await redis_client.hget(segment_key(job_id, 0, 3), f"{stage}_state")
        assert raw.decode() == "running"

    @pytest.mark.asyncio
    async def test_get_stage_state_requires_owner_scope_indexes(
        self, blackboard: BlackboardClient
    ) -> None:
        with pytest.raises(ValueError):
            await blackboard.get_stage_state("job-1", "stt")

        with pytest.raises(ValueError):
            await blackboard.get_stage_state("job-1", "tts", chunk_index=0)

    @pytest.mark.asyncio
    async def test_set_stage_state_requires_owner_scope_indexes(
        self, blackboard: BlackboardClient
    ) -> None:
        # stt is chunk-scoped — missing chunk_index should raise
        with pytest.raises(ValueError):
            await blackboard.set_stage_state("job-1", "stt", StageState.PENDING, StageState.RUNNING)

        # tts is segment-scoped — missing segment_index should raise
        with pytest.raises(ValueError):
            await blackboard.set_stage_state(
                "job-1",
                "tts",
                StageState.PENDING,
                StageState.RUNNING,
                chunk_index=0,
            )

        with pytest.raises(ValueError):
            await blackboard.set_stage_state("job-1", "unknown_stage", StageState.PENDING, StageState.RUNNING)

        with pytest.raises(ValueError):
            await blackboard.get_stage_state("job-1", "unknown_stage")

    @pytest.mark.asyncio
    async def test_set_chunk_fields_empty_is_noop(self, blackboard: BlackboardClient, redis_client: _FakeRedis) -> None:
        job_id = "test-job-chunk-fields-empty"

        await blackboard.set_chunk_fields(job_id, 0, {})

        exists = await redis_client.exists(chunk_key(job_id, 0))
        assert exists == 0

    @pytest.mark.asyncio
    async def test_set_job_fields_empty_is_noop(self, blackboard: BlackboardClient, redis_client: _FakeRedis) -> None:
        job_id = "test-job-job-fields-empty"

        await blackboard.set_job_fields(job_id, {})

        exists = await redis_client.exists(job_key(job_id))
        assert exists == 0

    @pytest.mark.asyncio
    async def test_set_chunk_fields_writes_chunk_hash(
        self, blackboard: BlackboardClient, redis_client: _FakeRedis
    ) -> None:
        job_id = "test-job-chunk-fields"

        await blackboard.set_chunk_fields(job_id, 2, {"error_code": "ValueError"})

        raw = await redis_client.hget(chunk_key(job_id, 2), "error_code")
        assert raw.decode() == "ValueError"

    @pytest.mark.asyncio
    async def test_set_job_fields_writes_job_hash(
        self, blackboard: BlackboardClient, redis_client: _FakeRedis
    ) -> None:
        job_id = "test-job-job-fields"

        await blackboard.set_job_fields(job_id, {"error_code": "ValueError"})

        raw = await redis_client.hget(job_key(job_id), "error_code")
        assert raw.decode() == "ValueError"

    @pytest.mark.asyncio
    async def test_set_job_fields_status_syncs_active_index(
        self, blackboard: BlackboardClient, redis_client: _FakeRedis
    ) -> None:
        job_id = "test-job-status-index"

        await blackboard.set_job_fields(job_id, {"status": JobStatus.RUNNING.value})
        assert await redis_client.sismember("jobs:active", job_id)

        await blackboard.set_job_fields(job_id, {"status": JobStatus.COMPLETED.value})
        assert not await redis_client.sismember("jobs:active", job_id)

    @pytest.mark.asyncio
    async def test_set_job_fields_rejects_invalid_status_before_writing(
        self, blackboard: BlackboardClient, redis_client: _FakeRedis
    ) -> None:
        """An invalid status (e.g. a StageState value) must never be persisted.

        Regression: a stage value ``"done"`` leaking into the job ``status``
        field made ``get_job_status`` return ``None``, so recovery treated the
        job as non-terminal forever and requeued it in an infinite loop. The
        guard must raise *before* the corrupt value reaches Redis.
        """
        job_id = "test-job-bad-status"

        with pytest.raises(ValueError):
            await blackboard.set_job_fields(job_id, {"status": "done"})

        # Nothing was written — the hash must not carry the corrupt value.
        assert await redis_client.hget(job_key(job_id), "status") is None

    @pytest.mark.asyncio
    async def test_set_job_fields_rejects_invalid_status_keeps_other_fields_unwritten(
        self, blackboard: BlackboardClient, redis_client: _FakeRedis
    ) -> None:
        """A rejected status write must not partially apply sibling fields."""
        job_id = "test-job-bad-status-atomic"

        with pytest.raises(ValueError):
            await blackboard.set_job_fields(
                job_id, {"status": "done", "error_code": "ShouldNotPersist"}
            )

        assert await redis_client.hget(job_key(job_id), "error_code") is None

    @pytest.mark.asyncio
    async def test_set_stage_state_invalid_transition_raises(
        self, blackboard: BlackboardClient
    ) -> None:
        """set_stage_state should raise InvalidTransitionError on illegal transition."""
        job_id = "test-job-4"

        with pytest.raises(InvalidTransitionError) as exc_info:
            await blackboard.set_stage_state(
                job_id, "stt", StageState.DONE, StageState.PENDING, chunk_index=0
            )
        assert exc_info.value.current == "done"
        assert exc_info.value.next_state == "pending"

    @pytest.mark.asyncio
    async def test_set_stage_state_invalid_transition_raises(
        self, blackboard: BlackboardClient
    ) -> None:
        """set_stage_state should raise InvalidTransitionError on illegal transition."""
        job_id = "test-job-4"
        
        with pytest.raises(InvalidTransitionError) as exc_info:
            await blackboard.set_stage_state(
                job_id, "stt", StageState.DONE, StageState.PENDING
            )
        assert exc_info.value.current == "done"
        assert exc_info.value.next_state == "pending"


class TestInflightKeyLifecycle:
    """Test inflight key create/renew/delete lifecycle (Requirement 3.4, 3.5, 3.6)."""

    @pytest.mark.asyncio
    async def test_create_inflight_success(
        self, blackboard: BlackboardClient, redis_client: _FakeRedis
    ) -> None:
        """create_inflight should create key with TTL and correct payload."""
        stage = "translate"
        item_id = "item-1"
        worker_id = "worker-123"
        ttl = 60
        extra = {
            "job_id": "job-1",
            "chunk_index": "0",
            "segment_index": "5",
            "claimed_at": "2024-01-01T00:00:00+00:00",
            "heartbeat_at": "2024-01-01T00:00:00+00:00",
        }
        
        # Create inflight
        result = await blackboard.create_inflight(stage, item_id, worker_id, ttl, extra)
        assert result is True
        
        # Verify key exists
        key = inflight_key(stage, item_id)
        exists = await redis_client.exists(key)
        assert exists == 1
        
        # Verify TTL is set
        key_ttl = await redis_client.ttl(key)
        assert 50 < key_ttl <= 60  # Allow some time for execution
        
        # Verify payload
        raw = await redis_client.get(key)
        payload = json.loads(raw.decode())
        assert payload["worker_id"] == worker_id
        assert payload["stage"] == stage
        assert payload["job_id"] == "job-1"
        assert payload["chunk_index"] == "0"

    @pytest.mark.asyncio
    async def test_create_inflight_already_exists(
        self, blackboard: BlackboardClient
    ) -> None:
        """create_inflight should return False when key already exists (SET NX)."""
        stage = "tts"
        item_id = "item-2"
        
        # First claim succeeds
        result1 = await blackboard.create_inflight(
            stage, item_id, "worker-1", 60, {"job_id": "job-2"}
        )
        assert result1 is True
        
        # Second claim fails (key exists)
        result2 = await blackboard.create_inflight(
            stage, item_id, "worker-2", 60, {"job_id": "job-2"}
        )
        assert result2 is False

    @pytest.mark.asyncio
    async def test_renew_inflight_extends_ttl(
        self, blackboard: BlackboardClient, redis_client: _FakeRedis
    ) -> None:
        """renew_inflight should extend TTL of existing key."""
        stage = "segment_render"
        item_id = "item-3"
        
        # Create with short TTL
        await blackboard.create_inflight(
            stage, item_id, "worker-3", 10, {"job_id": "job-3"}
        )
        
        # Renew with longer TTL
        result = await blackboard.renew_inflight(stage, item_id, 120)
        assert result is True
        
        # Verify new TTL
        key = inflight_key(stage, item_id)
        key_ttl = await redis_client.ttl(key)
        assert 110 < key_ttl <= 120

    @pytest.mark.asyncio
    async def test_renew_inflight_nonexistent_returns_false(
        self, blackboard: BlackboardClient
    ) -> None:
        """renew_inflight should return False for nonexistent key."""
        result = await blackboard.renew_inflight("stt", "nonexistent-item", 60)
        assert result is False

    @pytest.mark.asyncio
    async def test_delete_inflight_removes_key(
        self, blackboard: BlackboardClient, redis_client: _FakeRedis
    ) -> None:
        """delete_inflight should remove the key from Redis."""
        stage = "merge"
        item_id = "item-4"
        
        # Create inflight
        await blackboard.create_inflight(
            stage, item_id, "worker-4", 60, {"job_id": "job-4"}
        )
        
        # Verify exists
        key = inflight_key(stage, item_id)
        assert await redis_client.exists(key) == 1
        
        # Delete
        await blackboard.delete_inflight(stage, item_id)
        
        # Verify gone
        assert await redis_client.exists(key) == 0

    @pytest.mark.asyncio
    async def test_delete_inflight_nonexistent_is_noop(
        self, blackboard: BlackboardClient
    ) -> None:
        """delete_inflight should not raise when key doesn't exist."""
        # Should not raise
        await blackboard.delete_inflight("publish", "nonexistent-item")

    @pytest.mark.asyncio
    async def test_is_inflight_valid_true_when_exists(
        self, blackboard: BlackboardClient
    ) -> None:
        """is_inflight_valid should return True when key exists."""
        stage = "video_clip"
        item_id = "item-5"
        
        await blackboard.create_inflight(
            stage, item_id, "worker-5", 60, {"job_id": "job-5"}
        )
        
        result = await blackboard.is_inflight_valid(stage, item_id)
        assert result is True

    @pytest.mark.asyncio
    async def test_is_inflight_valid_false_when_expired(
        self, blackboard: BlackboardClient
    ) -> None:
        """is_inflight_valid should return False when key expired."""
        stage = "segment_render"
        item_id = "item-6"
        
        # Create with 1 second TTL
        await blackboard.create_inflight(
            stage, item_id, "worker-6", 1, {"job_id": "job-6"}
        )
        
        # Wait for expiry
        import asyncio
        await asyncio.sleep(1.5)
        
        result = await blackboard.is_inflight_valid(stage, item_id)
        assert result is False

    @pytest.mark.asyncio
    async def test_get_inflight_returns_payload(
        self, blackboard: BlackboardClient
    ) -> None:
        """get_inflight should return decoded payload dict."""
        stage = "download"
        item_id = "item-7"
        worker_id = "worker-7"
        extra = {
            "job_id": "job-7",
            "claimed_at": "2024-01-01T00:00:00+00:00",
        }
        
        await blackboard.create_inflight(stage, item_id, worker_id, 60, extra)
        
        payload = await blackboard.get_inflight(stage, item_id)
        assert payload is not None
        assert payload["worker_id"] == worker_id
        assert payload["stage"] == stage
        assert payload["job_id"] == "job-7"

    @pytest.mark.asyncio
    async def test_get_inflight_returns_none_when_expired(
        self, blackboard: BlackboardClient
    ) -> None:
        """get_inflight should return None when key expired."""
        stage = "audio_chunk"
        item_id = "item-8"
        
        # Create with 1 second TTL
        await blackboard.create_inflight(
            stage, item_id, "worker-8", 1, {"job_id": "job-8"}
        )
        
        # Wait for expiry
        import asyncio
        await asyncio.sleep(1.5)
        
        payload = await blackboard.get_inflight(stage, item_id)
        assert payload is None


class TestOperationalWriteHelpers:
    """Test centralized audit and queue write helpers."""

    @pytest.mark.asyncio
    async def test_append_audit_record_appends_to_job_audit_list(
        self, blackboard: BlackboardClient, redis_client: _FakeRedis
    ) -> None:
        record = AuditTrailRecord(
            job_id="job-1",
            stage="metadata",
            attempt=2,
            decision="requeue_failed",
            reason="manual retry",
            actor="api_manual_retry",
            ts="2026-01-01T00:00:00+00:00",
        )

        length = await blackboard.append_audit_record(record)

        assert length == 1
        stored = [item.decode() for item in await redis_client.lrange(audit_key("job-1"), 0, -1)]
        assert AuditTrailRecord.from_json(stored[0]) == record

    @pytest.mark.asyncio
    async def test_enqueue_stage_item_validates_and_serializes_payload(
        self, blackboard: BlackboardClient, redis_client: _FakeRedis
    ) -> None:
        payload = {"job_id": "job-1", "item_id": "job:job-1:chunk:0", "chunk_index": 0}

        length = await blackboard.enqueue_stage_item("stt", payload)

        assert length == 1
        queued = [item.decode() for item in await redis_client.lrange(queue_key("stt"), 0, -1)]
        assert json.loads(queued[0]) == payload

    @pytest.mark.asyncio
    async def test_enqueue_stage_item_deduplicates_existing_stage_payload(
        self, blackboard: BlackboardClient, redis_client: _FakeRedis
    ) -> None:
        first_payload = {
            "job_id": "job-1",
            "item_id": "job:job-1:chunk:0:segment:1",
            "chunk_index": 0,
            "segment_index": 1,
            "language": "vi",
        }
        second_payload = {
            "job_id": "job-1",
            "chunk_index": 0,
            "segment_index": 1,
            "item_id": "job:job-1:chunk:0:segment:1",
            "language": "vi",
        }

        await blackboard.enqueue_stage_item("tts", first_payload)
        length = await blackboard.enqueue_stage_item("tts", second_payload)

        queued = [item.decode() for item in await redis_client.lrange(queue_key("tts"), 0, -1)]
        assert length == 1
        assert [json.loads(item) for item in queued] == [second_payload]

    @pytest.mark.asyncio
    async def test_enqueue_stage_item_deduplicates_across_job_prefix_forms(
        self, blackboard: BlackboardClient, redis_client: _FakeRedis
    ) -> None:
        # translate emits "{job}:chunk:{c}:segment:{s}:{lang}" (no prefix),
        # recovery emits "job:{job}:chunk:{c}:segment:{s}:{lang}" (with prefix).
        # The variant toggle must collapse both to a single queued item.
        translate_payload = {
            "job_id": "job-1",
            "chunk_index": 0,
            "segment_index": 1,
            "item_id": "job-1:chunk:0:segment:1:vi",
            "language": "vi",
        }
        recovery_payload = {
            "job_id": "job-1",
            "chunk_index": 0,
            "segment_index": 1,
            "item_id": "job:job-1:chunk:0:segment:1:vi",
            "language": "vi",
        }

        await blackboard.enqueue_stage_item("tts", translate_payload)
        length = await blackboard.enqueue_stage_item("tts", recovery_payload)

        queued = [item.decode() for item in await redis_client.lrange(queue_key("tts"), 0, -1)]
        assert length == 1
        assert [json.loads(item) for item in queued] == [recovery_payload]

    @pytest.mark.asyncio
    async def test_enqueue_stage_item_rejects_invalid_payload(
        self, blackboard: BlackboardClient
    ) -> None:
        with pytest.raises(ValueError):
            await blackboard.enqueue_stage_item("tts", {"job_id": "job-1", "item_id": "segment-1", "language": "vi"})

    @pytest.mark.asyncio
    async def test_enqueue_stage_item_deduplicates_concurrent_same_payload(self) -> None:
        redis = _RaceRedis()
        blackboard = BlackboardClient(redis)
        payload = {
            "job_id": "job-1",
            "item_id": "job:job-1:chunk:0:segment:1",
            "chunk_index": 0,
            "segment_index": 1,
            "language": "vi",
        }

        await asyncio.gather(
            blackboard.enqueue_stage_item("tts", payload),
            blackboard.enqueue_stage_item("tts", payload),
        )

        queued = [item.decode() for item in await redis.lrange(queue_key("tts"), 0, -1)]
        assert [json.loads(item) for item in queued] == [payload]

    @pytest.mark.asyncio
    async def test_enqueue_stage_item_dedup_job_prefix_variant(
        self, blackboard: BlackboardClient, redis_client: _FakeRedis
    ) -> None:
        """translate emits item_id without the ``job:`` prefix; recovery emits it
        with one. Both encode the same (job,chunk,segment) and must collapse to
        a single queue item instead of inflating the queue."""
        payload = {
            "job_id": "job-1",
            "item_id": "job-1:chunk:0:segment:1:vi",
            "chunk_index": 0,
            "segment_index": 1,
            "language": "vi",
        }

        await blackboard.enqueue_stage_item("tts", payload)
        await blackboard.enqueue_stage_item(
            "tts",
            {**payload, "item_id": "job:job-1:chunk:0:segment:1:vi"},
        )

        queued = [item.decode() for item in await redis_client.lrange(queue_key("tts"), 0, -1)]
        assert len(queued) == 1
        # The latest enqueue wins (LREM all variants, then RPUSH current payload).
        assert json.loads(queued[0])["item_id"] == "job:job-1:chunk:0:segment:1:vi"

    @pytest.mark.asyncio
    async def test_enqueue_stage_item_does_not_dedup_same_segment_diff_lang(
        self, blackboard: BlackboardClient, redis_client: _FakeRedis
    ) -> None:
        """Same (job,chunk,segment) in a different language is a distinct item —
        the lang suffix must be preserved so multi-lang jobs do not collide."""
        vi = {
            "job_id": "job-1",
            "item_id": "job-1:chunk:0:segment:1:vi",
            "chunk_index": 0,
            "segment_index": 1,
            "language": "vi",
        }
        th = {
            "job_id": "job-1",
            "item_id": "job-1:chunk:0:segment:1:th",
            "chunk_index": 0,
            "segment_index": 1,
            "language": "th",
        }

        await blackboard.enqueue_stage_item("tts", vi)
        await blackboard.enqueue_stage_item("tts", th)

        queued = [item.decode() for item in await redis_client.lrange(queue_key("tts"), 0, -1)]
        assert len(queued) == 2

    @pytest.mark.asyncio
    async def test_manual_retry_marks_failed_stage_retry_scheduled_before_enqueue(
        self, redis_client: _FakeRedis
    ) -> None:
        await redis_client.hset(job_key("job-1"), mapping={"job_init_state": StageState.FAILED.value})

        await enqueue_manual_retry(
            redis_client,
            job_id="job-1",
            stage="job_init",
            item_id="job-1",
            chunk_index=None,
            segment_index=None,
            reason="manual retry",
        )

        stored = await redis_client.hgetall(job_key("job-1"))
        assert stored[b"job_init_state"] == StageState.RETRY_SCHEDULED.value.encode()


class TestSegmentOperations:
    """Test segment field read/write operations."""

    @pytest.mark.asyncio
    async def test_set_and_get_segment_fields(
        self, blackboard: BlackboardClient, redis_client: _FakeRedis
    ) -> None:
        """set_segment_fields should write and get_segment_fields should read correctly."""
        job_id = "test-job-5"
        chunk_index = 0
        segment_index = 3
        fields = {
            "translate_state": "done",
            "tts_state": "running",
            "translated_text": "Hello world",
            "tts_audio_path": "/path/to/audio.wav",
        }
        
        # Write fields
        await blackboard.set_segment_fields(job_id, chunk_index, segment_index, fields)
        
        # Read back
        result = await blackboard.get_segment_fields(job_id, chunk_index, segment_index)
        assert result["translate_state"] == "done"
        assert result["tts_state"] == "running"
        assert result["translated_text"] == "Hello world"
        assert result["tts_audio_path"] == "/path/to/audio.wav"

    @pytest.mark.asyncio
    async def test_get_segment_fields_nonexistent_returns_empty(
        self, blackboard: BlackboardClient
    ) -> None:
        """get_segment_fields should return empty dict for nonexistent segment."""
        result = await blackboard.get_segment_fields("nonexistent-job", 0, 0)
        assert result == {}

    @pytest.mark.asyncio
    async def test_set_segment_fields_empty_is_noop(
        self, blackboard: BlackboardClient, redis_client: _FakeRedis
    ) -> None:
        """set_segment_fields with empty dict should not create key."""
        job_id = "test-job-6"
        
        await blackboard.set_segment_fields(job_id, 0, 0, {})
        
        # Verify key not created
        key = segment_key(job_id, 0, 0)
        exists = await redis_client.exists(key)
        assert exists == 0


@pytest.mark.asyncio
async def test_final_job_statuses_expire_and_reactivate_persists(monkeypatch: pytest.MonkeyPatch) -> None:
    redis = _FakeRedis()
    bb = BlackboardClient(redis)  # type: ignore[arg-type]
    monkeypatch.setenv("SEVER_REDIS_JOB_TTL_SECONDS", "3600")

    job_upload = "job-ttl-upload"
    await redis.hset(job_key(job_upload), mapping={"status": JobStatus.RUNNING.value})
    await redis.hset(chunk_key(job_upload, 0), mapping={"stt_state": "done"})

    # ready_for_upload và uploading không được gán TTL vì còn trong luồng upload_queue
    assert await bb.set_job_status(job_upload, JobStatus.RUNNING, JobStatus.READY_FOR_UPLOAD)
    assert await redis.ttl(job_key(job_upload)) == -1
    assert await redis.ttl(chunk_key(job_upload, 0)) == -1

    assert await bb.set_job_status(job_upload, JobStatus.READY_FOR_UPLOAD, JobStatus.UPLOADING)
    assert await redis.ttl(job_key(job_upload)) == -1

    # Chuyển sang uploaded -> gắn TTL cho job và chunk
    assert await bb.set_job_status(job_upload, JobStatus.UPLOADING, JobStatus.UPLOADED)
    assert await redis.ttl(job_key(job_upload)) > 0
    assert await redis.ttl(chunk_key(job_upload, 0)) > 0

    # Job failed gắn TTL và retry thủ công gỡ TTL (persist)
    job_failed = "job-ttl-failed"
    await redis.hset(job_key(job_failed), mapping={"status": JobStatus.RUNNING.value})
    await redis.hset(chunk_key(job_failed, 0), mapping={"stt_state": "done"})
    assert await bb.set_job_status(job_failed, JobStatus.RUNNING, JobStatus.FAILED)
    assert await redis.ttl(job_key(job_failed)) > 0
    assert await redis.ttl(chunk_key(job_failed, 0)) > 0

    await bb.reactivate_job_for_retry(job_failed)
    assert await redis.ttl(job_key(job_failed)) == -1
    assert await redis.ttl(chunk_key(job_failed, 0)) == -1
