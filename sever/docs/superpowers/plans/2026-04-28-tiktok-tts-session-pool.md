# TikTok TTS Session Pool Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Add a Redis-backed TikTok TTS session pool that leases a different account per TTS request, prevents concurrent use of the same account, and cools failing accounts down for 5 minutes.

**Architecture:** Keep `tiktok_accounts` in SQLite as the source of truth for configured TikTok sessions, and use Redis only for runtime coordination: global round-robin counter, per-session lease keys, and per-session cooldown keys. `TikTokTTSEngine` will ask a small session-pool helper for a session before each API attempt, release the lease after the request, and mark that session cooled down on rate-limit/blocking failures.

**Tech Stack:** Python async, Redis async client already available through worker dependencies, SQLite `TikTokAccountDB`, `aiohttp`, `pytest`.

---

## File Structure

- Modify `services/tts_service.py`
  - Add `TikTokSessionLease` and `TikTokSessionPool` near the TikTok engine.
  - Change `TikTokTTSEngine.generate()` to acquire one session per request attempt instead of building a local list and indexing it directly.
  - Add narrow helpers to classify TikTok response failures.
- Modify `adapters_tts.py`
  - Pass the current Redis client into the TikTok engine when the adapter is constructed by a worker.
- Modify `workers/tts_worker.py`
  - Construct `TTSAdapter(redis=redis)` so TikTok session leasing can coordinate globally across all TTS workers.
- Modify `tests/test_integration.py` or add `tests/test_tts_service.py`
  - Prefer a focused `tests/test_tts_service.py` for session pool unit tests.
  - Keep worker integration tests unchanged unless constructor signatures need updates.

---

### Task 1: Add Redis-backed TikTok session pool tests

**Files:**
- Create: `tests/test_tts_service.py`
- Modify: none
- Test: `tests/test_tts_service.py`

- [ ] **Step 1: Write failing tests for request-level round-robin and one-active-request-per-account**

Create `tests/test_tts_service.py` with this content:

```python
import pytest

from sever.services.tts_service import TikTokSessionPool


class FakeRedis:
    def __init__(self):
        self.values = {}

    async def incr(self, key):
        value = int(self.values.get(key, 0)) + 1
        self.values[key] = value
        return value

    async def set(self, key, value, ex=None, nx=False):
        if nx and key in self.values:
            return False
        self.values[key] = value
        return True

    async def get(self, key):
        return self.values.get(key)

    async def delete(self, key):
        self.values.pop(key, None)
        return 1


@pytest.mark.asyncio
async def test_acquire_rotates_sessions_per_request_and_skips_leased_accounts():
    redis = FakeRedis()
    pool = TikTokSessionPool(redis=redis, lease_ttl_seconds=30, cooldown_seconds=300)
    sessions = ["session-a", "session-b", "session-c"]

    first = await pool.acquire(sessions)
    second = await pool.acquire(sessions)
    third = await pool.acquire(sessions)

    assert first is not None
    assert second is not None
    assert third is not None
    assert [first.session_id, second.session_id, third.session_id] == sessions

    unavailable = await pool.acquire(sessions)
    assert unavailable is None

    await pool.release(first)
    fourth = await pool.acquire(sessions)
    assert fourth is not None
    assert fourth.session_id == "session-a"


@pytest.mark.asyncio
async def test_acquire_skips_sessions_in_cooldown_until_cooldown_is_cleared():
    redis = FakeRedis()
    pool = TikTokSessionPool(redis=redis, lease_ttl_seconds=30, cooldown_seconds=300)
    sessions = ["session-a", "session-b"]

    first = await pool.acquire(sessions)
    assert first is not None
    await pool.cooldown(first)
    await pool.release(first)

    second = await pool.acquire(sessions)
    assert second is not None
    assert second.session_id == "session-b"

    await pool.release(second)
    redis.values.pop(pool.cooldown_key("session-a"), None)

    third = await pool.acquire(sessions)
    assert third is not None
    assert third.session_id == "session-a"
```

- [ ] **Step 2: Run tests to verify they fail**

Run:

```bash
pytest tests/test_tts_service.py -q
```

Expected: FAIL because `TikTokSessionPool` does not exist yet.

- [ ] **Step 3: Commit the failing tests only if the repository workflow expects TDD commits**

Do not commit automatically in this session unless the user explicitly asks for commits.

---

### Task 2: Implement `TikTokSessionPool`

**Files:**
- Modify: `services/tts_service.py`
- Test: `tests/test_tts_service.py`

- [ ] **Step 1: Add the lease dataclass and pool class**

In `services/tts_service.py`, after the logger declaration and before `TikTokTTSEngine`, add:

```python
from dataclasses import dataclass


@dataclass(frozen=True)
class TikTokSessionLease:
    session_id: str
    token: str


class TikTokSessionPool:
    COUNTER_KEY = "tts:tiktok:session_rr_counter"
    LEASE_KEY_PREFIX = "tts:tiktok:session_lease:"
    COOLDOWN_KEY_PREFIX = "tts:tiktok:session_cooldown:"

    def __init__(self, *, redis: Any | None, lease_ttl_seconds: int = 30, cooldown_seconds: int = 300) -> None:
        self._redis = redis
        self._lease_ttl_seconds = lease_ttl_seconds
        self._cooldown_seconds = cooldown_seconds
        self._local_counter = 0

    def lease_key(self, session_id: str) -> str:
        return f"{self.LEASE_KEY_PREFIX}{session_id}"

    def cooldown_key(self, session_id: str) -> str:
        return f"{self.COOLDOWN_KEY_PREFIX}{session_id}"

    async def acquire(self, session_ids: list[str]) -> TikTokSessionLease | None:
        candidates = [session_id for session_id in session_ids if session_id]
        if not candidates:
            return TikTokSessionLease(session_id="", token="guest")

        start_index = await self._next_start_index(len(candidates))
        for offset in range(len(candidates)):
            session_id = candidates[(start_index + offset) % len(candidates)]
            if await self._is_cooled_down(session_id):
                continue
            lease = await self._try_lease(session_id)
            if lease is not None:
                return lease
        return None

    async def release(self, lease: TikTokSessionLease) -> None:
        if not lease.session_id or self._redis is None:
            return
        try:
            current_token = await self._redis.get(self.lease_key(lease.session_id))
            if self._decode(current_token) == lease.token:
                await self._redis.delete(self.lease_key(lease.session_id))
        except Exception:
            logger.warning("tiktok_tts: failed to release session lease", exc_info=True)

    async def cooldown(self, lease: TikTokSessionLease) -> None:
        if not lease.session_id or self._redis is None:
            return
        try:
            await self._redis.set(
                self.cooldown_key(lease.session_id),
                "1",
                ex=self._cooldown_seconds,
            )
        except Exception:
            logger.warning("tiktok_tts: failed to set session cooldown", exc_info=True)

    async def _next_start_index(self, size: int) -> int:
        if self._redis is None:
            index = self._local_counter
            self._local_counter += 1
            return index % size
        try:
            counter = await self._redis.incr(self.COUNTER_KEY)
            return (int(counter) - 1) % size
        except Exception:
            logger.warning("tiktok_tts: global round-robin failed; using local counter", exc_info=True)
            index = self._local_counter
            self._local_counter += 1
            return index % size

    async def _is_cooled_down(self, session_id: str) -> bool:
        if self._redis is None:
            return False
        try:
            return await self._redis.get(self.cooldown_key(session_id)) is not None
        except Exception:
            logger.warning("tiktok_tts: cooldown check failed", exc_info=True)
            return False

    async def _try_lease(self, session_id: str) -> TikTokSessionLease | None:
        token = str(random.getrandbits(64))
        if self._redis is None:
            return TikTokSessionLease(session_id=session_id, token=token)
        try:
            acquired = await self._redis.set(
                self.lease_key(session_id),
                token,
                ex=self._lease_ttl_seconds,
                nx=True,
            )
        except Exception:
            logger.warning("tiktok_tts: session lease failed", exc_info=True)
            return None
        if not acquired:
            return None
        return TikTokSessionLease(session_id=session_id, token=token)

    def _decode(self, value: Any) -> str | None:
        if value is None:
            return None
        if isinstance(value, bytes):
            return value.decode()
        return str(value)
```

- [ ] **Step 2: Update imports**

At the top of `services/tts_service.py`, add `dataclass` to imports:

```python
from dataclasses import dataclass
```

If the file already has the import from Step 1, keep only one import.

- [ ] **Step 3: Run session pool tests**

Run:

```bash
pytest tests/test_tts_service.py -q
```

Expected: PASS for both tests.

---

### Task 3: Wire TikTok engine to acquire a lease for each API request

**Files:**
- Modify: `services/tts_service.py`
- Test: `tests/test_tts_service.py`

- [ ] **Step 1: Add tests that engine releases leases and cools down rate-limited sessions**

Append these tests to `tests/test_tts_service.py`:

```python
from sever.services.tts_service import TikTokSessionLease, TikTokTTSEngine


@pytest.mark.asyncio
async def test_tiktok_engine_releases_session_after_success(monkeypatch, tmp_path):
    engine = TikTokTTSEngine(redis=FakeRedis())
    lease = TikTokSessionLease(session_id="session-a", token="token-a")
    released = []

    async def fake_acquire(session_ids):
        return lease

    async def fake_release(value):
        released.append(value)

    async def fake_run_request(text, voice_id, session_id, endpoint, output_path):
        return True

    monkeypatch.setattr(engine, "_session_ids", lambda: ["session-a"])
    monkeypatch.setattr(engine._session_pool, "acquire", fake_acquire)
    monkeypatch.setattr(engine._session_pool, "release", fake_release)
    monkeypatch.setattr(engine, "_run_request", fake_run_request)

    result = await engine.generate("hello", "BV074_streaming", str(tmp_path / "out.mp3"))

    assert result is True
    assert released == [lease]


@pytest.mark.asyncio
async def test_tiktok_engine_cools_down_session_on_rate_limit(monkeypatch, tmp_path):
    engine = TikTokTTSEngine(redis=FakeRedis())
    lease = TikTokSessionLease(session_id="session-a", token="token-a")
    cooled_down = []

    async def fake_acquire(session_ids):
        return lease

    async def fake_cooldown(value):
        cooled_down.append(value)

    async def fake_release(value):
        pass

    async def fake_run_request(text, voice_id, session_id, endpoint, output_path):
        raise TikTokRateLimitedError("rate limit")

    monkeypatch.setattr(engine, "_session_ids", lambda: ["session-a"])
    monkeypatch.setattr(engine._session_pool, "acquire", fake_acquire)
    monkeypatch.setattr(engine._session_pool, "cooldown", fake_cooldown)
    monkeypatch.setattr(engine._session_pool, "release", fake_release)
    monkeypatch.setattr(engine, "_run_request", fake_run_request)

    result = await engine.generate("hello", "BV074_streaming", str(tmp_path / "out.mp3"))

    assert result is False
    assert cooled_down == [lease, lease, lease]
```

- [ ] **Step 2: Add the rate-limit exception class**

In `services/tts_service.py`, before `TikTokTTSEngine`, add:

```python
class TikTokRateLimitedError(RuntimeError):
    pass
```

- [ ] **Step 3: Change `TikTokTTSEngine.__init__` to accept Redis and create a pool**

Replace the class body start with:

```python
class TikTokTTSEngine:
    """TikTok TTS engine with request-level session leasing and retry logic."""

    API_ENDPOINTS = [
        "https://api16-normal-c-useast1a.tiktokv.com/media/api/text/speech/invoke/",
        "https://api16-normal-useast5.us.tiktokv.com/media/api/text/speech/invoke/",
        "https://api16-normal-v6.tiktokv.com/media/api/text/speech/invoke/",
        "https://api22-core-c-alisg.tiktokv.com/media/api/text/speech/invoke/",
    ]

    def __init__(self, *, redis: Any | None = None) -> None:
        self._session_pool = TikTokSessionPool(redis=redis)
```

- [ ] **Step 4: Add `_session_ids` helper**

Inside `TikTokTTSEngine`, add:

```python
    def _session_ids(self) -> list[str]:
        sessions = TikTokAccountDB.list(group_name="tts_pool")
        alive_sessions = [s for s in sessions if s["status"] == "alive"]
        session_ids = []
        for session in alive_sessions:
            session_id = session["data"].get("sessionid") or session["data"].get("session_id")
            if session_id:
                session_ids.append(session_id)
        return list(dict.fromkeys(session_ids))
```

- [ ] **Step 5: Replace `generate` with lease-per-attempt logic**

Replace `TikTokTTSEngine.generate` with:

```python
    async def generate(self, text: str, voice_id: str, output_path: str) -> bool:
        session_ids = self._session_ids()
        if not session_ids:
            logger.warning("tiktok_tts: no alive sessions in pool; using guest request")

        voice_candidates = [voice_id, "BV074_streaming", "BV075_streaming", "en_us_001"]
        max_attempts = max(len(session_ids), 3)

        for attempt in range(max_attempts):
            lease = await self._session_pool.acquire(session_ids)
            if lease is None:
                logger.warning("tiktok_tts: no available session lease; waiting before retry")
                await asyncio.sleep(1)
                continue

            current_voice = voice_candidates[attempt % len(voice_candidates)]
            endpoint = self.API_ENDPOINTS[attempt % len(self.API_ENDPOINTS)]
            session_label = lease.session_id[:8] if lease.session_id else "guest"
            logger.info(
                "tiktok_tts: attempt %d/%d using voice %s and session %s...",
                attempt + 1,
                max_attempts,
                current_voice,
                session_label,
            )

            try:
                success = await self._run_request(text, current_voice, lease.session_id, endpoint, output_path)
                if success:
                    return True
            except TikTokRateLimitedError:
                await self._session_pool.cooldown(lease)
                logger.warning("tiktok_tts: session %s cooled down for rate limit", session_label)
            finally:
                await self._session_pool.release(lease)

            await asyncio.sleep(0.5)

        return False
```

- [ ] **Step 6: Update `_run_request` to raise on rate-limit responses**

In `_run_request`, replace the rate-limit block with:

```python
                        if self._is_rate_limit_error(error_msg, resp.status):
                            raise TikTokRateLimitedError(str(error_msg or resp.status))
```

Also after the non-200 branch begins, add:

```python
                        if resp.status == 429:
                            raise TikTokRateLimitedError("http_429")
```

Add this helper inside `TikTokTTSEngine`:

```python
    def _is_rate_limit_error(self, error_msg: Any, status: int) -> bool:
        normalized = str(error_msg or "").lower()
        return status == 429 or "rate limit" in normalized or "too many" in normalized or "blocked" in normalized
```

- [ ] **Step 7: Run tests**

Run:

```bash
pytest tests/test_tts_service.py -q
```

Expected: PASS.

---

### Task 4: Pass Redis from TTS worker into TikTok engine

**Files:**
- Modify: `adapters_tts.py`
- Modify: `workers/tts_worker.py`
- Test: `tests/test_integration.py`

- [ ] **Step 1: Update `TTSAdapter` constructor**

In `adapters_tts.py`, add an initializer:

```python
class TTSAdapter:
    def __init__(self, *, redis: Any | None = None) -> None:
        self._redis = redis
```

Keep the existing methods below it.

- [ ] **Step 2: Update TikTok resolver to pass Redis**

Replace `_resolve_tiktok` with:

```python
    def _resolve_tiktok(self, voice_id: str) -> tuple[Any, str]:
        return get_tts_service(redis=self._redis)._tiktok, voice_id
```

- [ ] **Step 3: Update `TTSService` singleton handling**

In `services/tts_service.py`, change `TTSService.__init__` and `get_tts_service` to:

```python
class TTSService:
    """Orchestrates multiple TTS engines."""

    def __init__(self, *, redis: Any | None = None):
        self._tiktok = TikTokTTSEngine(redis=redis)
        self._edge = EdgeTTSEngine()
        self._gtts = GTTSEngine()
        self._f5 = F5TTSEngine()
```

```python
def get_tts_service(*, redis: Any | None = None) -> TTSService:
    global _TTS_SERVICE
    if redis is not None:
        return TTSService(redis=redis)
    if _TTS_SERVICE is None:
        with _TTS_LOCK:
            if _TTS_SERVICE is None:
                _TTS_SERVICE = TTSService()
    return _TTS_SERVICE
```

- [ ] **Step 4: Update TTS worker adapter construction**

In `workers/tts_worker.py`, replace:

```python
        self._adapter = adapter or TTSAdapter()
```

with:

```python
        self._adapter = adapter or TTSAdapter(redis=kwargs.get("redis"))
```

- [ ] **Step 5: Run existing TTS integration tests**

Run:

```bash
pytest tests/test_integration.py -k tts -q
```

Expected: PASS.

---

### Task 5: Add request-level behavior tests for worker integration boundaries

**Files:**
- Modify: `tests/test_integration.py`
- Test: `tests/test_integration.py`

- [ ] **Step 1: Add a constructor regression test if one does not already exist**

Append this focused test near existing TTS worker tests:

```python
def test_tts_worker_constructs_default_adapter_with_redis(redis_client, blackboard, queue_consumer, heartbeat, inflight, metrics):
    worker = TTSWorker(
        redis=redis_client,
        blackboard=blackboard,
        queue_consumer=queue_consumer,
        heartbeat=heartbeat,
        inflight=inflight,
        metrics=metrics,
        stage="tts",
        queue_name="queue:tts",
        worker_id="tts-test",
    )

    assert worker._adapter._redis is redis_client
```

If the fixture names differ in the file, reuse the existing TTS worker construction helper in that file and assert `worker._adapter._redis is <redis fake>`.

- [ ] **Step 2: Run the focused integration test**

Run:

```bash
pytest tests/test_integration.py -k "tts_worker_constructs_default_adapter_with_redis" -q
```

Expected: PASS.

- [ ] **Step 3: Run all TTS-related tests**

Run:

```bash
pytest tests/test_tts_service.py tests/test_integration.py -k tts -q
```

Expected: PASS.

---

### Task 6: Final validation

**Files:**
- No code changes unless tests expose a bug.
- Test: `tests/test_tts_service.py`, `tests/test_integration.py`, `tests/test_runtime_settings.py`

- [ ] **Step 1: Run focused test suite**

Run:

```bash
pytest tests/test_tts_service.py tests/test_integration.py -k tts -q
```

Expected: PASS.

- [ ] **Step 2: Run broader safety tests**

Run:

```bash
pytest tests/test_runtime_settings.py tests/test_config_architecture.py tests/test_worker_architecture.py -q
```

Expected: PASS.

- [ ] **Step 3: Summarize behavior manually**

Confirm these statements from the implemented code:

- `TikTokTTSEngine.generate()` acquires a lease for every TikTok request attempt.
- A worker does not retain or own a TikTok account between requests.
- Redis `SET ... NX` prevents the same session from being leased concurrently.
- Rate-limit/blocking failures set a 300-second cooldown key for that session.
- Session cooldown does not change SQLite `tiktok_accounts.status`.

---

## Self-Review

- Spec coverage: The plan covers central session storage, request-level global round-robin, one request per account, 5-minute per-session cooldown, no DB disabling, and clean v2 integration.
- Placeholder scan: No TBD/TODO placeholders remain. Task 5 includes a fixture adaptation note because fixture names must match current tests; the required assertion is explicit.
- Type consistency: `TikTokSessionLease`, `TikTokSessionPool`, `TikTokRateLimitedError`, `TikTokTTSEngine(redis=...)`, `TTSService(redis=...)`, and `TTSAdapter(redis=...)` are used consistently.
