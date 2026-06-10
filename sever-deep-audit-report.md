# SEVER-V2 Deep Audit Report

Generated: 2026-06-10 | 194 files scanned | ~33K lines production code

---

## Executive Summary

**Count:** 7 CRITICAL · 8 HIGH · 22 MEDIUM · 30 LOW = **67 findings**

**Top 3 critical:**
1. Non-CAS stage transitions → double-finalization race
2. API keys plaintext SQLite + auth disabled by default
3. Caches never invalidated on CRUD (voice engine, provider credentials)

---

## 1. CRITICAL

### 1.1 Non-CAS DONE/FAILED — data corruption race
- **`sever/core/blackboard.py:459-468`** — `set_chunk_stage_state` uses direct HSET, not Lua CAS. Two workers both validate `PENDING→RUNNING` then both HSET. No compare-and-swap.
- **`sever/core/blackboard.py:470-485`** — same: `set_segment_stage_state`
- **`sever/core/blackboard.py:453-457`** — same: `set_job_stage_state`
- **Fix:** Replace with `_LUA_CAS_HASH_FIELD` (already defined at line 56, unused)

### 1.2 API keys plaintext SQLite, returned unredacted
- `sever/data/db.py:43` — schema `api_key TEXT`
- `db.py:241,280,300` — returned unmasked on all reads
- `config/schemas.py:308-321` — masking only at frontend layer, not DB layer
- **Fix:** Encrypt with Fernet, mask at DB layer

### 1.3 Auth disabled by default
- `sever/api/app.py:157-168` — guard checks `is not None` (true when unset → no auth)
- `sever/config/static.py:332-334` — returns None when `SEVER_API_KEY` unset
- **Fix:** Require `SEVER_API_KEY` at startup, fail if unset

### 1.4 asyncio.run() with foreign-loop coroutine
- `sever/workers/publish_bridge.py:107-127` — `_run_coro_sync()` creates coroutine on main loop, passes to `threading.Thread(asyncio.run(coro))`. RuntimeError in Python 3.10+.
- **Fix:** Create coroutine inside the thread

### 1.5 Voice engine cache never cleared on CRUD
- `sever/config/runtime_settings.py:300-354` — `reset_voice_engine_cache()` has **zero callers**
- **Fix:** Call in voice CRUD API handlers

### 1.6 RemoteTTSEngine provider cache never cleared
- `sever/adapters_tts.py:25,113` — `clear_cache()` has **zero callers**
- **Fix:** Wire into provider settings change

### 1.7 retry_count race: HINCRBY vs HSET
- `sever/core/stage_worker_base.py:269` — worker uses `HINCRBY` (atomic)
- `sever/recovery/recovery_worker.py:1372` — recovery uses `HSET` with snapshot+1 (non-atomic, overwrites worker's increment)
- **Fix:** Recovery use `HINCRBY`

---

## 2. HIGH

| # | Finding | File | Fix |
|---|---------|------|-----|
| 2.1 | 6 async blocking sqlite calls | watcher_worker.py:569,584,600; final_concat_worker.py:234; short_films.py:89,122 | `asyncio.to_thread()` |
| 2.2 | 8 subprocess communicate() no timeout | render_service.py:85,145; video_clip_service.py:66,92,175,208; tts_worker.py:123,221 | `asyncio.wait_for(timeout=...)` |
| 2.3 | asyncio.gather no return_exceptions | adapters_tts.py:88; watcher_worker.py:130 | Add `return_exceptions=True` |
| 2.4 | SQLite no WAL, single connection | db.py:134-161 | Enable WAL, consider per-request conn |
| 2.5 | AudioSegment.converter class race | audio_chunk_service.py:38; qc_service.py:144 | Set once at module level |
| 2.6 | BBDown argument injection | bbdown.py:137-138 | Validate URL starts with http(s):// |
| 2.7 | SSRF via test-tier endpoint | crud.py:500-563 | URL allowlist, scheme validation |
| 2.8 | Cookie exposed via procfs CLI args | bbdown.py:151 | Write cookie to temp file, pass path |

---

## 3. MEDIUM (selected)

- 7 bare `except:` blocks
- Fire-and-forget `create_task` with no cancellation
- Voice engine cache concurrent clear+update race
- Translate worker enqueue before persist → orphan TTS items
- Upload queue status-then-fields partial write
- Recovery multi-step without transaction
- create_job_record orphan risk
- set_job_status CAS + separate srem race
- set_job_fields bypasses state machine
- Double-processing via item loss on BLPOP+inflight fail

## 4. LOW (selected)

- 8 `global` declarations
- 26 tempfile usages without guaranteed cleanup
- 8/11 workers with empty `persist_failed` (suppresses base class error writes)
- 53 `# type: ignore` (38 in tests, 15 production)
- Dead code: ~450 lines removable

## 5. Security

- **CRITICAL** — API keys plaintext (1.2)
- **CRITICAL** — Auth disabled (1.3)
- **HIGH** — SSRF test-tier endpoint (2.7)
- **HIGH** — BBDown argument injection (2.6)
- **HIGH** — Cookies in procfs CLI args (2.8)
- **MEDIUM** — Thumbnail sends file content to external LLM
- **LOW** — xdotool injection via video_path
- **LOW** — Unvalidated cookie DB path

## 6. Resource Leaks

| Type | File | Issue |
|------|------|-------|
| Task | adapters_download.py:413-430 | stdout/stderr tasks not cancelled on early return |
| Task | browser_controller/worker.py:164 | Fire-and-forget poll task orphans on shutdown |
| Temp | api.py:818, tts_service.py:536 | tempfile delete=False no atexit cleanup |
| Redis | config/dynamic.py:24-28 | Double-init connection leak |

## 7. Async / Threading Issues

- **CRITICAL** asyncio.run() foreign-loop (1.4)
- **HIGH** 6 blocking sqlite calls (2.1)
- **HIGH** 8 communicate() no timeout (2.2)
- **HIGH** gather no return_exceptions (2.3)
- **HIGH** AudioSegment class race (2.5)
- **MEDIUM** Cache clear+update race
- **MEDIUM** Fire-and-forget tasks
- **MEDIUM** Signal handler in non-main thread
- **MEDIUM** asyncio.sleep no cancellation protection

## 8. Dead Code (~450 lines removable)

- **`sever/api/services/runtime.py`** — entire 92-line file (0 symbols used)
- **`sever/core/feature_flags.py`** — entire module (self-declared deprecated)
- 11 functions never called (excl. test-only)

## 9. Data Integrity Risks

| Risk | File | Impact |
|------|------|--------|
| Non-CAS DONE/FAILED | blackboard.py:459-485 | Double-finalization, state corruption |
| retry_count race | stage_worker_base.py vs recovery_worker.py | Under-reported retries |
| Enqueue before persist | translate_worker.py:156-161 | TTS item orphaned on crash |
| create_job orphan | blackboard.py:578-599 | Invisible to recovery |
| Item loss on BLPOP+inflight fail | stage_worker_base.py:434-440 | Silent item drop |
| set_job_fields bypasses state machine | blackboard.py:391-415 | Any status change allowed |

## 10. Top 15 Recommendations

| # | Pri | Fix | Effort |
|---|-----|-----|--------|
| 1 | 🔴 | Lua CAS for DONE/FAILED transitions | 2h |
| 2 | 🔴 | Encrypt API keys at rest | 4h |
| 3 | 🔴 | Require SEVER_API_KEY at startup | 30m |
| 4 | 🔴 | Wire cache invalidation (voice + provider) | 2h |
| 5 | 🔴 | Fix publish_bridge thread+loop crash | 1h |
| 6 | 🔴 | HINCRBY in recovery for retry_count | 1h |
| 7 | 🟠 | asyncio.to_thread for 6 sqlite calls | 1h |
| 8 | 🟠 | Add timeout to 8 communicate() | 1h |
| 9 | 🟠 | return_exceptions=True on gather calls | 15m |
| 10 | 🟠 | AudioSegment.converter module-level | 30m |
| 11 | 🟠 | SQLite WAL mode | 2h |
| 12 | 🟠 | BBDown URL validation + cookie file | 1h |
| 13 | 🟠 | SSRF guard on test-tier endpoint | 30m |
| 14 | 🟡 | Fix 7 bare except: blocks | 30m |
| 15 | 🟡 | Delete ~450 lines dead code | 2h |
