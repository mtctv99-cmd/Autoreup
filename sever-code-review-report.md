# SEVER-V2 Comprehensive Code Review Report

> Generated: 2026-06-10 | Scope: 130 non-test files, ~60K lines Python
> Review agents: 6 (Core Engine, Workers, Services, API/Config, Upload Queue, Recovery/Observability)

---

## Executive Summary

**Overall health: MODERATE.** Codebase shows strong architecture (Redis-blackboard pattern, Lua CAS, stage contracts, config authority) but suffers from deferred technical debt, incomplete thread-safety retrofits, and several high-severity bugs that can corrupt state or crash workers.

**Top 3 blockers:**
1. **SQLite global connection with zero locking** (`db.py:137`) — multi-thread crash risk under concurrent API requests
2. **TikTok TTS infinite loop** (`tts_service.py:204-208`) — worker hangs permanently when all sessions rate-limited
3. **Dual WorkerRuntimeManager in stack mode** (`runtime.py:119-127`) — all worker management API endpoints return empty/invalid data

**Biggest wins:** 67 issues already fixed in recent ultracode sessions (56 bugs across 80 files on 06-05, 56 more on 06-06). Pipeline reliability has improved measurably. The remaining gaps are concentrated in: TikTok TTS error handling, DB concurrency, upload queue browser automation, and O(N) scan patterns.

---

## 1. CRITICAL Issues (fix immediately)

### Data Race / Corruption

- **`sever/data/db.py:137-161`** — Global `sqlite3.Connection` singleton with `check_same_thread=False`, zero locking. Multiple FastAPI coroutines from different threads interleave SQL on the same connection. Missing `PRAGMA journal_mode=WAL` and `PRAGMA busy_timeout=5000`. **Fix:** connection-per-request, `threading.Lock`, or switch to aiosqlite.

- **`sever/data/db.py:151-156`** — Detects `bilibili_cookies` table, logs migration message but performs ZERO migration. Data silently orphaned. **Fix:** Actually migrate data or remove dead code.

- **`sever/recovery/classifier.py:433`** — Hard retry cap (`retry_count >= 5`) only applies to `StageState.FAILED`, NOT `RETRY_SCHEDULED`. Publish stage budget=999. Item with `retry_count=10` in `RETRY_SCHEDULED` bypasses cap. **Fix:** Apply cap for RETRY_SCHEDULED too.

### Worker / Pipeline Bugs

- **`sever/services/tts_service.py:204-208`** — `TikTokTTSEngine._generate_part()` infinite loop. When all sessions cooled down, `TikTokSessionPool.acquire()` returns None, `continue` skips `attempt += 1`, attempt stays 0 forever. **Fix:** increment `attempt` before `continue`.

- **`sever/workers/tts_worker.py:86-88`** — `_holds_gpu_ownership()` returns `True` when `self._redis` is unset. Fail-open: every worker without `_redis` loads multi-GB omnivoice model, exhausting VRAM. **Fix:** return `False` (fail-closed).

- **`sever/core/stage_worker_base.py:291`** — `_MAX_CONTROLLED_RETRY=5` is a hard cap across all stages. Overrides recovery worker's per-stage budgets (publish=999). Item hits 5 retries → marked FAILED even if recovery budget says "retry more." **Fix:** Use per-stage dynamic cap from classifier budgets.

### Upload / Browser Automation

- **`sever/upload_queue/youtube_uploader.py:762`** — Hardcoded YouTube channel ID `UC8BcVS2yxmvRVlSZjxzKMOA` in `_videos_page_url()`. Non-matching account navigates to wrong channel, cannot extract published URL. **Fix:** Derive from authenticated user at runtime.

- **`sever/upload_queue/tiktok_uploader.py:200-210`** — Stale element reference in `_click_post()`. Button DOM node detaches after `_dismiss_all_popups()`, `states.is_enabled` raises `ElementLostError`. **Fix:** Re-fetch `self._post_button()` after each popup dismiss.

- **`sever/upload_queue/worker.py:440-470, 505-533`** — Synchronous `websocket` library blocks asyncio event loop. `ws.recv()` blocks up to 5s, preventing other entries from processing. **Fix:** Use `run_in_executor` or switch to `websockets` async library.

- **`sever/browser_controller/worker.py:117-191`** — Reserve-during-opening race. `_handle_open()` sets `browser_state: "opening"`, between that and `"running"`, `_handle_reserve()` runs, only checks `browser_reserved_by`, proceeds to reserve a still-opening profile. **Fix:** `_handle_reserve()` must also check `browser_state != "opening"`.

### API / Config

- **`sever/runtime.py:119-127`** — Dual `WorkerRuntimeManager` in stack mode. Supervisor creates its own manager. API creates another. API reads from empty manager. `GET /api/v2/workers` shows empty. **Fix:** Share the runtime manager instance.

- **`sever/config/runtime_settings.py:336-339`** — Race condition in voice engine cache. Two concurrent `get_engine_for_voice()` cache miss: caller A does `clear()` → `update()`, caller B arrives in window → returns None. **Fix:** Atomic dict comprehension.

- **`sever/config/activation.py:162-221`** — Sync file I/O (`path.read_text()`, `path.write_text()`) in async FastAPI routes. Blocks event loop. **Fix:** `asyncio.to_thread()`.

- **`sever/config/dynamic.py:24-28`** — Third Redis connection pool created by dynamic config. Never closed. Three pools exist when one suffices. **Fix:** Share connection from API lifespan.

- **`sever/telemetry/client.py:18-19`** — `os.getenv("AMPLITUDE_API_KEY")` and `os.getenv("AMPLITUDE_ENABLED")` violate config authority. Must migrate to `sever/config/`.

- **`sever/workers/downloader/strategies/browser.py:173-175`** — `os.environ.get("SEVER_BROWSER_PATH")` etc. direct env access. Config authority violation.

- **`sever/workers/downloader/strategies/base.py:29-48`** — `os.environ.get()`, `shutil.which()`, `platform.system()` direct. `SEVER_FFMPEG_PATH` already has config wrapper.

### Observer False Positives

- **`sever/observer/observer_worker.py:247-249`** — Inflight key uses `event.job_id` as item_id for ALL events, even chunk/segment-scoped ones. Observer emits false `SEGMENT_STUCK` alerts for every chunk/segment failure because inflight check always misses. **Fix:** Pass proper composite item_id.

### Telemetry Data Loss

- **`sever/telemetry/delivery_worker.py:71`** — ACKs events in Redis Stream BEFORE delivery to Amplitude confirmed. If Amplitude returns 500, events already acknowledged and lost forever. **Fix:** Collect ack IDs, ack only after successful batch delivery.

---

## 2. HIGH Issues (fix soon)

### Performance / Scalability

- **`sever/workers/final_concat_worker.py:118-131`** — `_short_film_episode_jobs` calls `get_all_job_ids()` which fetches EVERY job hash, then iterates ALL to filter by series_key. O(N) on total jobs. **Fix:** Use `watcher_source_jobs_key` secondary index.

- **`sever/workers/publish_worker.py:452-466`** — `_backfill_series_episode_index` also calls `get_all_job_ids()`. Same O(N) pattern.

- **`sever/api/services/jobs.py:176-231`** — N+1 Redis queries in job detail hydration. One `hgetall` per chunk + per segment. 10 chunks × 50 segments = 500+ round-trips. **Fix:** Use `redis.pipeline()`.

- **`sever/api/services/jobs.py:386-399`** — SCAN-based job listing. For 10k jobs, full SCAN + 10k hgets. **Fix:** Maintain sorted set index `jobs:by_created`.

- **`sever/api/services/jobs.py:637-639`** — SCAN with `*{value}*` pattern doesn't optimize — scans all keys.

- **`sever/workers/watcher_worker.py:342-359`** — `_backfill_source_job_index` SCANs ALL `job:*` keys. O(N). **Fix:** Run in background task with cursor.

- **`sever/startup/sanitize.py:45-75`** — Uses global `_MAX_CONTROLLED_RETRY` threshold (5) instead of stage-specific budget. Drains recoverable items with budget=999.

### Error Handling Gaps

- **`sever/workers/download_worker.py:171`** — Bare `except: pass` in `_apply_default_speed`. Swallows ALL exceptions, silently uses wrong default speed. **Fix:** Log the exception.

- **`sever/services/translation_service.py:308-319`** — Bare `except: continue` in `_extract_json_payload`. Suppresses KeyboardInterrupt.

- **`sever/services/tts_service.py:162-163`** — `MAX_TEXT_CHARS=700` unreachable when `MAX_TEXT_BYTES=300`. For CJK (3 bytes/char), effective limit ~100 chars.

- **`sever/services/overlay_render_service.py:1017-1020`** — Always forces `libx264` CPU encoder even when NVENC available. GPU not used. **Fix:** Respect `config["encoder"]["use_gpu"]`.

- **`sever/services/translation_service.py:165`** — `on_partial_success` assumed awaitable without documentation. Sync callback raises TypeError. **Fix:** Document as awaitable or handle both.

- **`sever/services/render_service.py:84-85,142-146`** — `await proc.communicate()` without timeout. FFmpeg hang blocks worker forever. **Fix:** Add `timeout=300`.

- **`sever/services/metadata_service.py:118`** — `int("")` raises ValueError when URL has `?p=` with empty value. **Fix:** Filter empty strings.

- **`sever/services/publish_service.py:72`** — `manifest_cleanup_paths` overwritten instead of appended when thumbnail is present. Caller's paths silently lost. **Fix:** Append.

### Upload Issues

- **`sever/upload_queue/facebook_uploader.py:296-323`** — `_select_file_with_cdp_file_chooser()` registers `cdp.on("Page.fileChooserOpened", ...)` listener that's never removed. Each call leaks one listener.

- **`sever/upload_queue/worker.py:187`** — Unhandled `FileNotFoundError` in `_read_manifest()`. If manifest.json disappears between glob and read, crashes `run()` loop.

- **`sever/upload_queue/tiktok_uploader.py:93-98`** — Bare `except: pass` in `_target()`. Suppresses SystemExit, KeyboardInterrupt.

- **`sever/upload_queue/youtube_uploader.py:493-507`** — `_on_visibility_step()` falls back to `document.body` when no dialog root found, matches unrelated radio buttons.

- **`sever/upload_queue/youtube_uploader.py:514-528`** — Absolute XPaths (`html/body/...`) extremely brittle.

### Startup / Resume

- **`sever/startup/resume.py:698-740`** — `startup_resume` scans `job:*`, `job:*:chunk:*`, `job:*:chunk:*:segment:*` but NOT `job:*:chunk:*:gap:*`. Gap items left pending after restart are never resumed.

---

## 3. MEDIUM Issues

### Redis / I/O Patterns

- **`sever/core/stage_readiness.py:306-320`** — N sequential `hgetall` calls per segment in overlay_chunk readiness check. Use pipeline.
- **`sever/recovery/snapshot.py:225-239`** — `queue_contains_item` does `lrange(queue_key, 0, -1)` per candidate. O(n²) worst case. Cache queue contents.
- **`sever/data/db.py:179-183`** — `_close_connection` defined but never called. No atexit/cleanup.
- **`sever/data/db.py:212-267`** — All `SettingsDB` methods are static. No transaction grouping.

### Config Authority Violations

- `sever/workers/downloader/utils.py:43` — Hard-coded `"ffprobe"` path.
- `sever/services/metadata_service.py:188-192` — Hardcoded profile dir/port.
- `sever/services/tts_service.py:276` — `group_name="tts_pool"` hardcoded.

### Thread/Async Safety

- **`sever/services/audio_chunk_service.py:38, qc_service.py:144-146`** — `AudioSegment.converter = self._ffmpeg_command()` mutates pydub's global class attribute. Multiple instances race on shared state.
- **`sever/services/tts_service.py:594-605`** — `_local_counter` incremented from multiple async tasks without async lock.
- **`sever/services/video_clip_service.py:22-51`** — `subprocess.run()` in `__init__` blocks event loop.
- **`sever/services/tts_service.py:197-232`** — Cooldown only on `TikTokRateLimitedError`, not generic HTTP errors. Bad session not cooled down.
- **`sever/workers/publish_bridge.py:107-127`** — Creates new thread + new event loop per bridge call. Expensive.

### Translation / STT

- **`sever/services/translation_service.py:142-175`** — Sub-batch partial failure cools down entire tier. 1 out of 10 fails → all 9 remaining affected.
- **`sever/services/translation_service.py:259`** — `response_format: null` sent for non-OpenAI models. Some API servers reject null.
- **`sever/adapters_stt.py:549-579`** — `_fill_segment_gaps()` is dead code. Never called.

### Code Quality

- **`sever/services/watcher.py:117-118`** — `None` value becomes string `"None"` in Redis.
- **`sever/workers/translate_worker.py:256`** — Fallback uses hard-coded `"queue:tts"` instead of `queue_key("tts")`.
- **`sever/workers/watcher_worker.py:86-98`** — `string_command_handlers()` and `json_command_handlers()` declared but never used for dispatch.
- **`sever/api/services/profiles.py:229-236`** — No timeout on FFmpeg subprocess wait during voice creation.
- **`sever/api/routes/crud.py:458-464`** — Dead `getattr(router, "redis", None)` — always None.
- **`sever/workers/upload_queue/worker.py:568`** — Dead code: `_close_browser_profile_for_local_upload()` defined but never called.
- **`sever/core/feature_flags.py`** — Entire class DEPRECATED. All WORKFLOW_* env vars unused.
- **`sever/core/url_utils.py:38`** — Only handles Bilibili URL detection.
- **`sever/data/db.py:258-259`** — SQLite UPSERT requires >=3.24. Undocumented minimum version.

---

## 4. LOW / Code Quality Issues

- **`sever/services/bilibili_profile_service.py vs bilibili_service.py`** — Duplicate account selection/verification logic. Different priority dicts, different selection strategies. Deduplicate.
- **`sever/api/services/metrcis.py + workers.py + runtime.py`** — `decode_hash()` duplicated in 3+ files. Extract to `sever/core/keys`.
- **`sever/api/routes/api.py:271-274`** — Lazy import inside request handler (`from sever.api.routes.short_films import ...`). Move to module-level.
- **`sever/core/__init__.py:7`** — `sys.path.insert(0, str(_DATA_DIR))` adds `data/` to Python path — any `.py` in `data/` could shadow stdlib.
- **`sever/config/static.py:241-242`** — `get_youtube_headless_mode()` function exists but appears unused across all reviewed files.
- **`sever/config/activation.py:183`** — `version_id = f"{class_name}-{time.time_ns()}"`. Monotonic clock versioning; container restart with same clock → duplicate IDs.
- **`sever/services/tts_service.py:363`** — `import edge_tts` inside async function. Acceptable (sys.modules cache) but unusual.
- **`sever/services/upload_schedule.py:108`** — `after.astimezone(tz)` raises `ValueError` if `after` is a naive datetime.
- **`sever/services/browser_profile_sessions.py:159`** — `hashlib.pbkdf2_hmac("sha1", b"peanuts", ...)` — Chrome cookie key derivation only works for legacy Chrome; documented in docstring.
- **`sever/recovery/__init__.py:1`**, `sever/telemetry/__init__.py:1`, `sever/observer/__init__.py:1` — Empty docstrings.
- **`sever/upload_queue/facebook_uploader.py:889`** — `_body_text()` swallows all exceptions, returns empty string silently.
- **`sever/upload_queue/youtube_uploader.py:89-92`** — Both `headless(True)` and `--headless=new` set. Redundant.

---

## 5. Architecture Observations

### Strengths

1. **Config authority pattern** (`sever/config/static.py` + `runtime_settings.py`) — centralized env var reads are enforceable via `test_config_architecture.py`. Most modules comply.
2. **Lua CAS scripts** — atomic state transitions via Redis EVAL prevent race conditions in distributed workers.
3. **Stage contracts + scope enforcement** — clear separation of job/chunk/segment stages with validation on queue operations.
4. **BlackboardClient as state authority** — centralizes key construction, enum validation, and transition enforcement.
5. **Inflight + Heartbeat pattern** — distributed claim/renew/release works correctly for most cases.
6. **Recovery classifier + audit trail** — structured retry decisions are observable and reversable.

### Concerns

1. **SQLite in async context** — `data/db.py` uses a global sync connection with `check_same_thread=False`. This is the biggest architectural debt. Every `TTSVoicesDB.list()`, `ProvidersDB.get()`, `SettingsDB.set()` call from an async handler blocks the event loop. Need to wrap in `asyncio.to_thread()` or switch to aiosqlite/asyncpg.
2. **O(N) Redis scans** — Multiple subsystems (final_concat, publish_worker, watcher_worker, job listing API) independently implement full-scan logic. No shared index strategy. Will not scale past a few thousand jobs.
3. **Browser automation fragility** — TikTok/YouTube/Facebook uploaders rely on brittle selectors, absolute XPaths, and platform-specific DOM structures. Each platform update breaks upload.
4. **Telemetry is fire-and-forget** — Events acked before delivery confirmed. Data loss on Amplitude errors is silent.
5. **Dual connection pools** — API lifespan, supervisor, dynamic config create separate Redis connections. Share one.
6. **Worker-level retry cap vs recovery budget** — `_MAX_CONTROLLED_RETRY=5` conflicts with per-stage budgets. Clearer layering needed.

### Migration / Scalability Notes

- Current architecture works for tens of workers + hundreds of jobs.
- At 10k+ jobs: job listing API becomes unusable (SCAN + N+1 hgetall), startup resume slows, recovery scan times grow.
- For 100k+ jobs: Need secondary indexes (sorted sets/zsets for creation time, status, stage). Need sharded queue Redis instances.

---

## 6. Test Coverage Gaps

| Gap | Risk | What's missing |
|-----|------|----------------|
| **TTS Tiktok infinite loop** | CRITICAL | No test for `_generate_part` with all sessions cooled down |
| **DB concurrent access** | CRITICAL | No test with multiple coroutines hitting `get_db()` simultaneously |
| **Dual WorkerRuntimeManager** | HIGH | No test for stack mode API worker endpoints |
| **Upload queue stale refs** | HIGH | No test for `_click_post()` with DOM mutation mid-flow |
| **Gap resume on startup** | MEDIUM | No test for `startup_resume` scanning gap patterns |
| **O(N) scan behavior** | MEDIUM | No performance regression tests for job listing at 1000+/5000+ jobs |
| **Voice engine cache race** | MEDIUM | No concurrent `get_engine_for_voice` test |
| **Translation tier cooldown** | LOW | No test for partial failure cascading to other sub-batches |
| **GPU ownership fail-closed** | HIGH | No test for `_holds_gpu_ownership()` with `_redis=None` |
| **Config authority violations** | HIGH | `test_config_architecture.py` exists but violations found in downloader strategies |

---

## 7. Top 10 Recommendations (priority ordered)

| # | Priority | Issue | Effort | Impact |
|---|----------|-------|--------|--------|
| 1 | 🔴 | **Fix DB thread safety**: WAL + busy_timeout + per-request connections | 1 day | Prevents crash under concurrent API requests |
| 2 | 🔴 | **Fix TikTok TTS infinite loop**: increment attempt before continue | 30 min | Worker hang resolved |
| 3 | 🔴 | **Share WorkerRuntimeManager in stack mode** | 2 hours | Worker management API starts working |
| 4 | 🔴 | **Fix observer inflight key** — use composite item_id not just job_id | 1 hour | Eliminates false SEGMENT_STUCK alerts |
| 5 | 🔴 | **Fix telemetry ACK ordering** — ack only after delivery confirmed | 1 hour | Stops silent data loss |
| 6 | 🟠 | **Build Redis secondary indexes** for job listing + stage scanning | 2 days | Scalability to 10k+ jobs |
| 7 | 🟠 | **Fix upload queue brittleness**: hardcoded channel ID, stale refs, blocking ws | 1-2 days | Upload reliability |
| 8 | 🟠 | **Move config violations** to config authority | 1 day | Stops future env-var drift |
| 9 | 🟡 | **Sync DB calls in async handlers** → `asyncio.to_thread()` | 1 day | Unblocks event loop |
| 10 | 🟡 | **Fix O(N) all-job scans** → use watcher_source_jobs index | 4 hours | Pipeline throughput at scale |

---

**Total findings aggregated: ~290**
- CRITICAL: 25
- HIGH: 45
- MEDIUM: 80
- LOW / Code Quality: 140

**Files reviewed across 6 subsystems: 125**
