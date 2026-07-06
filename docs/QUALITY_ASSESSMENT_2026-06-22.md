# Quality Assessment Report — sever-v2
**Date:** 2026-06-22
**Scope:** Full-stack codebase (Python backend in `sever/`, React/TypeScript frontend in `fontend_v3/`, plus `Fontend/` legacy frontend, config, tests, docs)
**Overall Grade: B- (6.6/10)**

---

## Executive Summary

sever-v2 is a Redis-backed media pipeline processing system with a clear architectural vision, documented design rules, and a serious test suite. The pipeline decomposition into stages with explicit scopes, Lua-atomic state transitions, and a supervised recovery worker represents solid software engineering. However, the codebase carries significant technical debt concentrated in a few critical files: a 1200-line god object (`BlackboardClient`) with known redundant methods, a 2200-line frontend component file that evades review via its sheer size, pervasive `any`/`as` type erosion on both sides of the stack, and silent error swallowing in both backend and frontend catch blocks. The test suite catches regressions (7 current failures prove this) but 22% of test files are empty, and control-plane modules, service backends, and startup code lack dedicated test coverage. The codebase is production-capable but needs targeted refactoring in the hotspot areas before its technical debt becomes a drag on feature velocity.

---

## What We Do Well

### 1. Architectural clarity through explicit contracts and state machines
The pipeline decomposition into 11 ordered stages with exactly three scopes (job-level, chunk-level, segment-level) is defined declaratively in `sever/core/contracts.py`. Transition matrices in `sever/core/transitions.py` are pure dict-of-sets. Every queue item has a schema with required fields validated at both enqueue and dequeue. This is rare discipline for a Python project.

### 2. Lua-atomic state transitions prevent race corruption
All core state transitions use `EVAL` with `_LUA_CAS_HASH_FIELD` — a Lua script that atomically checks-and-sets a hash field, rejecting stale writes. Two workers racing to advance the same stage cannot both succeed. Inflight claims use `SET NX`. Job creation uses a single Lua script covering HSET+SADD+ZADD. The race-condition injection in `test_blackboard.py` (`_RaceRedis`) proves the dedup handling is correct under concurrency.

### 3. Separation of control-plane from pipeline work
The control plane (`sever/control/registry.py`, `reconciler.py`, `runtime.py`) is cleanly separated from pipeline workers. The supervisor reconciles desired worker counts from Redis control state without touching job state. Recovery is a separate control-plane worker (`recovery/`), not a pipeline stage. This follows ARCHITECTURE.md Rule 7 precisely.

### 4. Well-instrumented error protocol in worker lifecycle
`StageWorkerBase.handle_controlled_error()` implements a 7-step protocol with per-step try/except isolation: set state -> retry budget -> enqueue -> escalate -> cascade -> mark failed -> emit event. Each step guards against cascading failure. The same class manages the `_renew_inflight_until_done` background task with proper cancellation in `finally` blocks.

### 5. Centralized config with enforced env-var gate
`sever/config/static.py` is the authoritative gateway for all environment variable reads. A lint test (`test_config_architecture.py`) scans for `os.getenv`/`os.environ.get` calls outside these whitelisted files and fails in CI. ConfigPolicy framework supports three activation modes (immediate, new-work-only, deferred) with documented rollback expectations.

---

## What Needs Work

### 1. BlackboardClient god object (severity: HIGH)
1261 lines, 6 redundant CAS methods (acknowledged by inline TODO at line 967), 8 set/clear field pairs for 4 scopes, plus raw Redis passthroughs (`hset()`, `hgetall()`, `sadd()`, `smembers()`, `delete()`) that let callers bypass all state guards. ARCHITECTURE.md Rule 1 ("Worker không trực tiếp ghi Redis keys") is violated by the same class meant to enforce it. This is the single largest source of technical debt.

### 2. Pervasive type erosion via `any` and `as` casts (severity: HIGH)
**Backend:** 505 `Any` usages across ~36k lines (1.4%). **Frontend:** `apiRequest<T>` returns `as T` from an `unknown` raw JSON parse — type checking is theater. Every API function returns `Promise<unknown>`, pushing `as Type[]` casts to every caller. The `any` in `Record<string, any>` for settings envelopes nullifies `strict: true`. Six months of type erosion makes refactoring dangerous.

### 3. Silent error swallowing in both stacks (severity: MEDIUM)
**Backend:** Bare `except Exception` in `translation_service.py`, `metadata_service.py`, `video_clip_service.py`. A dead `except: continue` in `translation_service.py:428`. **Frontend:** 10+ empty `catch { /* ignore */ }` blocks in `SettingsSections.tsx` alone. `ws.onerror = () => {}` in `realtime.ts` silences all WebSocket connectivity issues. Silent polling failures in `MonitorPage`. These mask real problems.

### 4. Monolithic files evading modular decomposition (severity: MEDIUM)
`SettingsSections.tsx` (2237 lines, exports 5 independent components), `recovery_executor.py` (1461 lines, 200-line decision function), `blackboard.py` (1261 lines, 6 redundant methods), `api.py` routes (945 lines, 16 imports from 10+ services). These large files discourage refactoring because changes touch too many concerns. The 2237-line TSX file is particularly harmful — it defeats the component model entirely.

### 5. Test suite holes and decay (severity: MEDIUM)
14 of 64 test files are empty (22%). 7 tests currently fail. Control-plane modules (`control/`), service backends (`services/*`), adapter backends (`adapters_*`), startup modules, and `data/db.py` lack dedicated test files. The 7 failures include a translate-worker dataclass mismatch (test not updated after refactor), a snapshot-readiness mismatch, and a missing allowlist entry — all real regressions the tests caught but nobody fixed. Empty test files signal an incomplete testing culture.

---

## Per-Dimension Breakdown

### 1. Architecture and Modularity — 8/10

**What works:**
- Pipeline stages defined once in `PIPELINE_STAGES` with exact order (contracts.py:47-50).
- Three scopes (job, chunk, segment) enforced by state field tuples and scope-per-stage mapping.
- Worker types registered via `WorkerTypeDefinition` frozen dataclass in `control/registry.py` — single source of truth.
- 6-method abstract interface on `StageWorkerBase` is minimal and well-documented.
- Control-plane separated from pipeline workers. Recovery is a separate supervisory worker.
- Gaia (ARCHITECTURE.md) documents design philosophy, business rules, and state machines.

**What does not:**
- `translate` stage is JOB-scoped in contracts.py but CHUNK-scoped in ARCHITECTURE.md table — one is wrong, creating implicit ordering dependency not documented.
- BlackboardClient exposes raw Redis passthroughs (`hset`, `hgetall`, `sadd`, `smembers`, `delete`), contradicting its own design role.
- Two frontend directories (`Fontend/` and `fontend_v3/`) create confusion. `run.sh` uses one, tests exist for the other.
- Lua CAS scripts embedded as raw string literals (blackboard.py:63-111) — not testable in isolation, not versioned.

**Quick wins:**
- Resolve the translate scope ambiguity by updating ARCHITECTURE.md to match contracts (or vice versa).
- Add a comment block at contracts.py:47 explaining why `job_init` is first.
- Remove the dead `Fontend/` directory (or archive it) after confirming no active use.

---

### 2. Error Handling and Robustness — 6/10

**What works:**
- `handle_controlled_error()` 7-step protocol with per-step try/except isolation (stage_worker_base.py:224-354).
- Lua-backed lock release in recovery_executor.py prevents stale lock deletion (lines 379-392).
- `get_job_status()` handles corrupt enum values gracefully (blackboard.py:149-161).
- `set_job_fields()` rejects invalid JobStatus values before writing (lines 419-427).
- `AbortController` with 30s timeout in frontend api.ts prevents hanging requests.
- `ErrorBoundary` wraps the full React tree at both `main.tsx` and `App.tsx`.

**What does not:**
- Bare `except Exception` pervasive in `translation_service.py`, `metadata_service.py`, `video_clip_service.py`.
- Dead `except: continue` in `translation_service.py:428` inside `_extract_json_payload`.
- `stage_worker_base.py` `_process_item()` single catch-all loses granularity between recoverable and unrecoverable errors.
- `publish_worker.py` `persist_done()` intentionally bypasses CAS with `set_job_fields` on `InvalidTransitionError` (documented but wrong).
- Frontend: 10+ empty catch blocks in `SettingsSections.tsx`, `ws.onerror = () => {}` silences all WebSocket errors.
- Frontend: Polling failures in `MonitorPage` silently caught with `.catch(() => {})`.
- No toast notification system — all errors are inline banners.
- No network-offline vs 4xx vs 5xx distinction in frontend error display.

**Quick wins:**
- Replace `except: continue` in `translation_service.py:428` with specific exception types.
- Add `console.error` to `ws.onerror` in `realtime.ts:60`.
- Change `MonitorPage` polling catch to at least set an error state for user-visible banner.
- Add AbortSignal handling so polling stops when component unmounts.

---

### 3. Type Safety (Python) — 5/10

**What works:**
- All `__init__.py` files use `from __future__ import annotations`.
- `contracts.py` uses typed `@dataclass(frozen=True)` for `QueueItemSchema`.
- `transitions.py` uses `Dict[StageState, Set[StageState]]` — explicit type bounds.
- `enums.py` uses `str, Enum` — correct for JSON/Redis serialization.
- Typed input/output dataclasses: `TranslateInput`, `TranslateOutput`, `TTSInput`, `TTSOutput`, `PublishInput`, `AudioChunkInput`, `STTInput`, `MetadataResult`.

**What does not:**
- 505 `Any` usages across ~36k lines of non-test code (1.4% of lines).
- ~50 untyped function return values in non-test code: `runtime.py:57`, `telemetry/client.py:34`, `workers/downloader/utils.py:13`, `stage_readiness.py` multiple helpers.
- `adapter` pattern in workers uses `*args, **kwargs` pass-through, breaking type chains.
- `blackboard.py` `hgetall()` returns `dict` not `dict[str, str]` — loses type context on passthroughs.
- `QueueConsumerBase.enqueue()` takes `item: dict` — no TypedDict or protocol.

**Quick wins:**
- Add return type annotations to the 5 untyped functions in `runtime.py` (fastest ROI per function).
- Change `blackboard.py` passthrough signatures from `dict` to `dict[str, str]`.
- Replace `Dict[str, Any]` in translation_service.py tier config with a TypedDict or dataclass.

---

### 4. Type Safety (TypeScript) — 6/10

**What works:**
- `tsconfig.app.json` enables `strict: true`, `noUnusedLocals`, `noUnusedParameters`, `noUncheckedSideEffectImports`.
- `tsc --noEmit` passes with zero errors. `vite build` succeeds.
- Type-only imports used properly (`import type`).

**What does not:**
- `apiRequest<T>` returns `as T` from `unknown` raw JSON — unchecked cast, breaking API changes produce no compile-time error.
- Every API function returns `Promise<unknown>`, pushing `as Type[]` casts to all 10+ callers.
- `Record<string, any>` for settings envelope at `SettingsPage.tsx:47` nullifies strict checking on the entire settings tree.
- `any` states: `useState<any[]>` (workers), `useState<any>` (settings), `upload_result: any` in types.ts.
- Inline comment at `types.ts:73` notes 3 duplicate BrowserProfile definitions exist.

**Quick wins:**
- Define response shapes as interfaces and make `apiRequest<T>` actually validate at runtime.
- Replace `Record<string, any>` in SettingsPage with a union of known setting section types.
- Remove duplicate BrowserProfile types and consolidate to one source.

---

### 5. Code Duplication and Consistency — 4/10

**What works:**
- TODO at blackboard.py:967-972 explicitly acknowledges 6 redundant CAS methods — awareness is the first step.
- Consistent `dataclass`/`Enum` patterns across all models.
- Uniform `StageWorkerBase` interface across all 11 pipeline worker types.

**What does not:**
- 6 CAS methods all doing the same Lua-backed CAS with different argument shapes (`set_stage_state`, `set_job_stage_state`, `set_chunk_stage_state`, `set_segment_stage_state`, `set_job_stage_state_cas`, `cas_stage_state_for_item`).
- 8 set/clear field methods for 4 scopes all sharing the identical `if not fields: return` + `hset`/`hdel` pattern.
- `translate_worker.py` `handle_controlled_error()` — 90% copy of the base class 60-line method, only to add a backoff delay.
- `_target_candidate` vs `_build_queue_payload` in recovery_executor.py — same scope-dispatch logic, different field construction.
- Hash field decode pattern `k.decode() if isinstance(k, bytes) else k` duplicated 15+ times across 5 files.
- Frontend: `Toggle` component defined inline in 3 separate page files. `isFb` check duplicated in 3 places. `PLATFORM_OPTIONS` constant defined in 2 files.
- `fetchAndSetLoading` pattern repeated in every component — no shared `useFetch` hook.

**Quick wins:**
- Collapse 6 CAS methods to 1 core + 1 item-routing adapter (the todo has been waiting too long).
- Add a `_schedule_retry` hook to `StageWorkerBase` and remove the `translate_worker.py` override.
- Extract `Toggle` to shared components in frontend.
- Create shared `useFetch` hook to eliminate loading-state boilerplate.

---

### 6. Test Coverage and Quality — 7/10

**What works:**
- 1138 passing tests across 64 files.
- Every pipeline stage has a worker test file. Core modules (blackboard, transitions, contracts, events) have dedicated tests.
- Architecture-level AST-parsing tests enforce coding conventions (42+54 tests).
- Exhaustive transition matrix testing for both stage states and job statuses.
- Fake Redis (`_FakeRedis`) provides deterministic testing without real Redis dependency.
- Race-condition injection (`_RaceRedis`) for concurrency testing.
- 7 current test failures prove the suite catches real regressions.

**What does not:**
- 14 of 64 test files contain zero test functions (22% dead coverage).
- No dedicated tests for: control-plane modules (`control/`), service backends (`services/*`), adapter backends (`adapters_download.py`, `adapters_stt.py`), startup (`startup/resume.py`), `data/db.py`, config sub-modules, `runtime.py`.
- 7 test failures represent decay that should have been fixed immediately.
- No real integration tests (no real Redis, no real external API calls).
- Over-mocking: worker lifecycle tests never exercise Lua-atomic CAS semantics (CAS mock returns True unconditionally).
- TTL-wait tests use `asyncio.sleep(1.5)` — ~6 seconds of pure sleep that could be eliminated.

**Quick wins:**
- Fix the 7 test failures (most are simple: dataclass mismatch, missing allowlist entry).
- Fill the 14 empty test files with at least one meaningful assertion each.
- Replace `asyncio.sleep` TTL waits with `time.monotonic` manipulation in `_FakeRedis`.
- Add a dedicated test for `sever/runtime.py` entrypoint routing.

---

### 7. Pipeline State Machine Correctness — 8/10

**What works:**
- Transition matrices defined as pure dict-of-sets in `transitions.py` for both `StageState` and `JobStatus`.
- `VALIDATE_STAGE_TRANSITIONS` and `VALIDATE_JOB_TRANSITIONS` checked before every transition.
- Terminal states (DONE, FAILED, CANCELLED) correctly reject all outgoing transitions.
- `InvalidTransitionError` is raised specifically and caught in error handling paths.
- Recovery classifier (pure function, no I/O) covers 48+ decision branches.

**What does not:**
- `set_job_fields` overwrites `"status"` unconditionally — two callers racing get last-write-wins despite validation gate. Only `set_job_status_cas` uses proper CAS.
- `reset_stage_state_for_recovery` sets state without CAS — worker completing the same stage to DONE at the same instant produces silent corruption.
- `set_job_status` + `SREM` from `jobs:active` not atomic — crash between steps leaves terminal-status job visible in `jobs:active`.
- `translate` scope mismatch means recovery/deferral logic may not account for chunk-level vs job-level ordering correctly.

**Quick wins:**
- Make `set_job_fields` use CAS when `"status"` is in the field set (or reject status updates entirely, forcing callers through `set_job_status_cas`).
- Add CAS to `reset_stage_state_for_recovery`.
- Document whether translate is JOB or CHUNK scope (settle the contracts vs ARCHITECTURE.md discrepancy).

---

### 8. Data Integrity (Redis) — 6/10

**What works:**
- 3 Lua scripts covering the three critical multi-key operations: CAS for hash fields, dedup enqueue, job creation.
- Inflight created with `SET NX` and TTL — atomic claim with automatic expiry.
- Recovery dedup lock with Lua ownership check on release.
- Key hierarchy `job:{id}` -> `job:{id}:chunk:{n}` -> `job:{id}:chunk:{n}:segment:{m}` is consistent and self-documenting.
- All production scans use `SCAN` with cursor — zero `KEYS` calls.

**What does not:**
- `queue_contains_item` and `remove_queue_item` call `LRANGE 0, -1` — loads entire queue into memory. O(N) per recovery cycle for busy queues.
- No key schema registry. Adding a new key type requires touching `keys.py`, `candidate_builder.py` regexes, and `delete_job_cascade`.
- No TTL on `jobs:all` and `jobs:active` sets — unbounded growth unless `delete_job_cascade` runs.
- `gap` and `no_transcript` keys share the same `m` integer namespace with no protection — collision possible.
- No schema validation for hash fields — any writer can set any field to any string.
- `set_job_fields` HSET + SADD/SREM not atomic (crash between produces stale `jobs:active` membership).

**Quick wins:**
- Add Lua-based `queue_contains_item` using `LINDEX` iteration instead of `LRANGE 0, -1`.
- Wrap `set_job_fields` + SADD/SREM in a Lua script for atomicity.
- Add TTL to `jobs:all` membership or make `delete_job_cascade` run on a schedule.

---

### 9. Recovery and Resilience — 8/10

**What works:**
- Classifier is a pure function (no Redis I/O) — testable, deterministic, correct.
- Covers all state combinations: terminal job, terminal dependency, running+inflight, running+no-inflight, retry_scheduled+queue-present/missing, queued+present/absent, failed+ready/not-ready, deferred+ready/not-ready, pending+ready/not-ready.
- `ArtifactMissing` -> rollback with retry budget guard prevents infinite redo.
- `MAX_ESCALATION_COUNT = 5` prevents infinite rollback loops.
- Shadowed candidate filtering correctly drops downstream candidates when upstream recovery is pending.
- `recovery_terminal=true` prevents classifier from retrying permanently abandoned jobs.

**What does not:**
- `reset_stage_state_for_recovery` lacks CAS, creating race condition with worker completing the same stage.
- Recovery executor enqueues payload first, then CAS state to `RETRY_SCHEDULED` — worker could pick item from queue before state is set (no corruption but order is logically wrong).
- Hard cap at `retry_count >= 5` only applies to `StageState.FAILED`, not `RETRY_SCHEDULED` — a `RETRY_SCHEDULED` stage with retry_count=50 falls through to per-stage budget (publish budget=999, effectively unlimited).
- Recovery scan does full SCAN of all `job:*` keys every 30 seconds — expensive with many jobs.
- `queue_contains_item` O(N) memory per recovery cycle.

**Quick wins:**
- Add CAS to `reset_stage_state_for_recovery` (same fix as dimension 7).
- Apply retry cap to `RETRY_SCHEDULED` stages as well or document the deliberate asymmetry.
- Add an index set for pending/failed items to avoid full SCAN every cycle.

---

### 10. Performance and Scalability — 6/10

**What works:**
- Pipeline operations are async subprocess-based (FFmpeg, yt-dlp) — I/O-bound workers don't block.
- Asyncio event loop drives all Redis operations, worker lifecycle, WebSocket handling.
- Vite code-splitting produces well-separated vendor chunks (227KB vendor-react).
- All production Redis scans use `SCAN` with cursor.

**What does not:**
- `queue_contains_item` full `LRANGE 0, -1` for every recovery cycle O(N) on queue size.
- Recovery scan does full SCAN of 4 key patterns every 30 seconds.
- No pipeline batching for bulk hash reads in recovery/candidate construction (sequential `await` per key).
- `video_clip_service.py` `_detect_gpu_encoder()` uses blocking `subprocess.run()` inside async method.
- `metadata_service.py` `download_thumbnail()` uses blocking `open().write()` inside `async def`.
- No progress bars or stage-completion indicators for 10-stage pipeline.
- Frontend: No virtualization on long tables. UploadQueue could have hundreds of rows rendered as DOM.
- No load testing evidence in repo.

**Quick wins:**
- Wrap `_detect_gpu_encoder` in `asyncio.to_thread`.
- Replace `open().write()` in metadata_service.py with `aiofiles`.
- Add Lua-based queue contains with `LINDEX` iteration.

---

### 11. Security — 7/10

**What works:**
- `safeHref()` utility prevents XSS via `javascript:` URLs in all external links.
- API key in `sessionStorage` (cleared on tab close), propagated via query param or header consistently.
- No raw user input rendered as HTML in frontend — all content goes through React's text rendering.
- ErrorBoundary prevents full-page crashes from revealing internals.
- No SQL injection vector (SQLite via SQLAlchemy parameterized queries).

**What does not:**
- No rate limiting on API endpoints.
- No authentication at the WebSocket level beyond API key in query string (logged in server logs).
- No audit logging for sensitive operations (job cancel, settings change).
- API key stored in `sessionStorage` is accessible to any JS on the same origin (XSS -> full compromise).
- No CSRF protection.
- No `Content-Security-Policy` header in nginx config or frontend HTML.
- Secrets (API keys for external services) stored in Redis hashes without encryption.

**Quick wins:**
- Add a CSP header to the frontend nginx config.
- Add rate limiting on `/api/v2/jobs` POST and `/api/v2/settings` PUT endpoints.
- Ensure API key is stripped from server-side request logs.

---

### 12. Documentation — 8/10

**What works:**
- `ARCHITECTURE.md` documents design philosophy, pipeline rules, state machines, layering.
- `AGENTS.md` catalogs operational invariants and gotchas.
- `CLAUDE.md` provides development commands, architecture overview, test conventions, config architecture.
- `CLA.md` and `CODE_OF_CONDUCT.md` present.
- Docstrings on key classes (`StageWorkerBase`, `BlackboardClient` methods, transition matrices).
- Inline TODO at blackboard.py:967 acknowledging technical debt (rare and valuable honesty).

**What does not:**
- `ARCHITECTURE.md` and `contracts.py` disagree on translate scope (job vs chunk).
- No API documentation (OpenAPI/Swagger) accessible at a known endpoint.
- No onboarding guide for new contributors (how to set up Redis, install FFmpeg, configure env vars).
- Internal method comments in `recovery_executor.py` are sparse for a 1461-line file.
- `run.sh` and `dev_workers_terminal.sh` have no usage docs beyond the command itself.

**Quick wins:**
- Fix the translate scope discrepancy.
- Add a `GETTING_STARTED.md` with environment setup steps.
- Enable FastAPI's automatic OpenAPI docs (`/docs`).

---

### 13. UI/UX Quality — 6/10

**What works:**
- `SkeletonPanel`, `SkeletonTable`, `SkeletonCards`, `SkeletonText` cover the spectrum of loading shapes. Shimmer animation is well-executed.
- `React.lazy` + `Suspense` on every route with consistent skeleton fallback.
- `EmptyState` component with icon, title, description, action slot used across most pages.
- `ErrorBoundary` wraps the full app. Consistent error banner pattern with dark mode support.
- Responsive sidebar with hamburger toggle, fluid grid layouts, `overflow-x-auto` for table overflow.
- Geist variable font with `font-display: swap` — fast initial render.
- Theme system persists to localStorage, resolves system preference, watches live changes.

**What does not:**
- No toast notification system — success/error messages are inline banners that consume layout space.
- No progress bars for multi-stage pipeline (no "3/10 stages complete" indicator).
- Accessibility: 4/10 — no skip-to-content link, no modal focus trapping, no `aria-live` for dynamic content, no `prefers-reduced-motion` support, keyboard gaps in custom interactions.
- No virtualization on long tables — performance degrades with hundreds of rows.
- `UploadQueuePage` has no auto-refresh — manually click "Refresh" to see status changes.
- Only Settings page uses WebSocket for live updates — MonitorPage, JobListPage, JobDetailPage all poll or reload manually.
- Empty states on SettingsPage use plain text instead of `EmptyState` component.

**Quick wins:**
- Add a global toast container and a `useToast` hook.
- Add `skip-to-content` link at the top of `App.tsx`.
- Add `aria-live="polite"` region for dynamic content updates.
- Add `prefers-reduced-motion` media query to disable page transition animations.

---

### 14. Code Organization (File Sizing, Naming) — 5/10

**What works:**
- Python modules are organized by function: `core/`, `api/`, `services/`, `workers/`, `control/`, `recovery/`, `config/`, `data/`.
- Frontend pages are in `/pages/` with subdirectories per page domain.
- Frontend shared components in `/components/`.
- CSS variables in `fonts.css` with Tailwind theme integration.
- Naming conventions are consistent: snake_case for Python, PascalCase for components, camelCase for functions.
- `keys.py` centralizes Redis key patterns (except for scattered regex duplicates).

**What does not:**
- Top 3 largest files by debt-adjusted sprawl: `SettingsSections.tsx` (2237 lines), `recovery_executor.py` (1461 lines), `blackboard.py` (1261 lines). All have clear modular decomposition opportunities.
- `api.py` (945 lines) is a hub file importing from 10+ service modules — should be split by domain.
- `upload_queue/worker.py` (890 lines) and `data/db.py` (914 lines) are large but more justified by complexity.
- Two frontend directories (`Fontend/` and `fontend_v3/`) with different states of activity.
- `gap` and `no_transcript` key naming is inconsistent — same logical entity, different names for read vs write.
- `video_url` alias for `source_url` perpetuates legacy naming.

**Quick wins:**
- Split `SettingsSections.tsx` into 5 files (one per exported component).
- Split `api.py` routes into `api_routes_jobs.py`, `api_routes_settings.py`, `api_routes_watchers.py`, etc.
- Collapse the gap/no_transcript naming to one term.
- Archive `Fontend/` directory.

---

### 15. Async and Concurrency — 7/10

**What works:**
- `asyncio.create_subprocess_exec` for all FFmpeg/ffprobe/yt-dlp calls — properly async.
- `_renew_inflight_until_done` uses `asyncio.create_task` with proper cancellation in `finally`.
- `QueueConsumerBase.dequeue()` uses `BLPOP` — correct blocking async pattern, not busy-poll.
- `TranslationService` uses `asyncio.wait_for` with specific timeouts (25s for segments, 10s for titles).
- `EventEmitter` uses `XADD`/`XREADGROUP` — proper Redis Stream async consumption.
- Named tasks (`"sv2-supervisor"`) for debuggability.

**What does not:**
- `translate_worker.py:332` does fire-and-forget `asyncio.create_task` with no task reference — lost on shutdown.
- `translation_service.py:312-313` mixes sync `_redis.get()` with `asyncio.iscoroutine()` check — uncertain client type.
- `video_clip_service.py:30` uses blocking `subprocess.run()` in async method.
- `metadata_service.py:266` uses blocking `open().write()` in async method.
- `recovery_executor.py:1326` uses sequential `await` per key in nested SCAN loops — no pipeline batching.
- `runtime.py` SupervisorLoop has dead `run()` that does nothing (the actual tick loop is in `run_supervisor()`).

**Quick wins:**
- Store translate_worker delayed enqueue task refs in a set and cancel them on shutdown.
- Wrap `subprocess.run` and `open().write()` calls in `asyncio.to_thread`.
- Remove dead `SupervisorLoop.run()` or make it the actual tick loop.
- Batch hash reads with Redis pipeline in recovery executor.

---

## Technical Debt Hotspots

Ranked by technical debt level (combination of file size, copy-paste, type erosion, and architectural violations).

| Rank | File | Lines | Primary Issues |
|------|------|-------|----------------|
| 1 | `sever/core/blackboard.py` | 1261 | God object: 6 redundant CAS methods, 8 set/clear field pairs, raw Redis passthroughs violating ARCHITECTURE.md Rule 1. Inline TODO at line 967 confirms the debt. |
| 2 | `fontend_v3/src/pages/Settings/SettingsSections.tsx` | 2237 | Monolithic component exporting 5 independent sections. 10+ empty catch blocks. Duplicated constants and Toggle component. Single largest file in the project. |
| 3 | `sever/recovery/recovery_executor.py` | 1461 | 200-line `decide_recovery_action` function. Copy-paste scope routing in `_target_candidate`/`_build_queue_payload`. Sequential SCAN loops without pipeline batching. |
| 4 | `sever/api/routes/api.py` | 945 | Hub file with 16 imports from 10+ service modules. Every domain touches this file. Should be split by domain (jobs, settings, workers, watchers). |
| 5 | `sever/workers/translate/translate_worker.py` | ~400 (estimate) | 90% copy of base class `handle_controlled_error` — only 5 lines differ (backoff delay). Fire-and-forget `asyncio.create_task`. |
| 6 | `fontend_v3/src/pages/UploadQueuePage.tsx` | 903 | 30+ useState, 20+ useCallback. Inline helpers recreated every render. No auto-refresh. No virtualization. |
| 7 | `sever/data/db.py` | 914 | Multiple domains (profiles, TTS voices, settings) in one SQLite file. Large but partly justified by SQLite conventions. |
| 8 | `fontend_v3/src/lib/api.ts` | 548 | All API functions return `Promise<unknown>`, pushing `as Type[]` to every caller. `unwrapArray` tries 6 response shapes, suggesting inconsistent backend format. |
| 9 | `sever/api/routes/crud.py` | 1444 | CRUD sprawl over job/chunk/segment lifecycle. Likely justified for surface area but signals missing service layer extraction. |
| 10 | `Fontend/` (legacy directory) | N/A | Entire inactive frontend directory creates confusion. Extraneous directory that must be navigated around. Tests exist here but active development is in `fontend_v3/`. |

---

## Recommended Improvement Roadmap

### Now (<1 day, 3-5 items)

1. **Fix the 7 test failures.** Four are from the same translate-worker dataclass refactor — update test expectations. One is missing allowlist entry for `hdel`. One is snapshot-readiness mismatch. One is voice config change. These are quick fixes and the 0.6% failure rate erodes test credibility.

2. **Replace `except: continue` in `translation_service.py:428` with specific exception types.** This is a one-line change that removes a `KeyboardInterrupt`-swallowing bug.

3. **Add `console.error` to `ws.onerror` in `realtime.ts:60`.** Silence on WebSocket errors masks connectivity problems. One line.

4. **Fix translate scope discrepancy.** Update ARCHITECTURE.md table or contracts.py to match. Confusion between JOB and CHUNK scope affects recovery and deferral logic.

### Soon (1-2 weeks, 3-5 items)

5. **Collapse the 6 CAS methods in blackboard.py to 1 core + 1 adapter.** The inline TODO at line 967 has been waiting. This eliminates ~200 lines of copy-paste and makes the transition codebase easier to reason about.

6. **Add a `_schedule_retry` hook to `StageWorkerBase` and remove translate_worker.py's `handle_controlled_error` override.** Eliminates a 90% copy-paste of the base class. The hook should be a simple `async def _schedule_retry(self, item) -> None` that defaults to immediate enqueue and can be overridden for delayed retry.

7. **Split `SettingsSections.tsx` into 5 files (one per exported component).** Pure mechanical extraction. Reduces the largest file in the project by 2000 lines and makes each section independently testable.

8. **Add return type annotations to untyped functions in `runtime.py` and `telemetry/client.py`.** ~10 functions, each takes 2 minutes. Highest type-safety ROI per minute.

9. **Wrap blocking I/O calls in async paths.** `_detect_gpu_encoder` (subprocess.run) and `download_thumbnail` (open().write()) should use `asyncio.to_thread`.

### Later (1-3 months, 3-5 items)

10. **Refactor BlackboardClient: extract state authority into a separate `StateAuthority` class.** The god object should be split into a thin client (connection management) + a state authority (CAS transitions + validation) + a query layer (reads). This is the most impactful architectural change.

11. **Add dedicated unit tests for control-plane modules, service backends, and startup code.** `control/` module (registry, reconciler, runtime, factory) has zero dedicated tests. `adapters_stt.py`, `translation_service.py`, `startup/resume.py` are currently covered only through integration or not at all.

12. **Add WebSocket channels for job status updates.** Currently only Settings page uses WS. Adding job status and queue update channels would eliminate polling on JobListPage, JobDetailPage, and UploadQueuePage, giving real-time updates without the 10s polling latency.

13. **Implement a useFetch hook and shared component library for the frontend.** Eliminates repetitive loading/error state boilerplate across all 8+ data-fetching components. Extract duplicated Toggle, isFb check, PLATFORM_OPTIONS into shared utilities.

14. **Add end-to-end tests with real Redis and a test pipeline.** Currently all tests use fake Redis and mock adapters. A single e2e test that exercises the full pipeline (job_create -> metadata -> ... -> publish) against a test Redis instance would catch integration bugs the unit tests miss.

---

## Verdict

**Grade: B- (6.6/10)**

sever-v2 is a codebase with excellent architectural bones and real engineering discipline (Lua-atomic state transitions, config env-var gate, pure-function recovery classifier, separated control-plane) weighed down by accumulated technical debt in a few critical files and a pervasive tolerance for type erosion and silent error handling. The BlackboardClient god object, the 2237-line SettingsSections component, and the 505 `Any` usages are the three most impactful quality issues. The test suite is serious (1138 passing tests, architectural AST enforcement, race-condition injection) but has decayed (7 failures, 22% empty files). The frontend compiles and builds cleanly but uses unchecked casts throughout, making `strict: true` an aspiration rather than a guarantee. With targeted refactoring of the identified hotspots — collapsing the CAS methods, splitting the monolithic files, fixing the test failures, and adding type annotations to the untyped functions — the codebase can reach a solid A- within 2-3 months of disciplined work.

---

*Assessment methodology: Manual code review of 25+ source files across backend and frontend, analysis of test output, git history review, and structural analysis of module dependencies, file sizes, and naming conventions.*
