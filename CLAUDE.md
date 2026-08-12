# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Development commands

This repository contains a Python backend in `sever/` and a React/TypeScript/Vite frontend in `Fontend/`.

### Full local stack

- Start backend API/supervisor plus Vite frontend: `./run.sh`
- Default backend URL: `http://0.0.0.0:8001`
- Default frontend URL: `http://0.0.0.0:5173`
- Override stack ports/hosts with `BACKEND_HOST`, `BACKEND_PORT`, `FRONTEND_HOST`, and `FRONTEND_PORT`.
- `./run.sh` loads `.env` from the repository root when present and builds `REDIS_URL` from `REDIS_HOST`, `REDIS_PORT`, `REDIS_DB`, and `REDIS_PASSWORD` if `REDIS_URL` is unset.

### Backend

Run backend commands from the repository root with `PYTHONPATH` including the repo root when needed.

- Run the full backend test suite: `pytest sever/tests`
- Run a single backend test file: `pytest sever/tests/test_runtime_entrypoint.py`
- Run a single backend test: `pytest sever/tests/test_runtime_entrypoint.py -k reconcile_from_control_state`
- Start the API only: `python -m sever.runtime api`
- Start the supervisor only: `python -m sever.runtime supervisor`
- Run one supervisor reconcile pass: `python -m sever.runtime supervisor --once`
- Run API + supervisor together: `python -m sever.runtime stack`
- Run one worker by name: `python -m sever.runtime worker job_init`
- Launch pipeline workers in separate terminals: `./dev_workers_terminal.sh`

### Frontend

Run frontend commands from `Fontend/`.

- Install dependencies: `npm install`
- Start Vite dev server: `npm run dev`
- Build: `npm run build`
- Lint: `npm run lint`
- Run tests once: `npm test`
- Run tests in watch mode: `npm run test:watch`
- Run a single test file: `npx vitest run src/__tests__/api.test.ts`
- Override the dev proxy backend target: `VITE_BACKEND_PROXY_TARGET=http://localhost:8001 npm run dev`

## Architecture overview

### Repository layout

- `sever/` is the backend Python package. It owns the Redis-backed media pipeline, FastAPI API, worker runtime, recovery, and tests.
- `Fontend/` is the frontend React 19 application. It consumes backend HTTP and WebSocket endpoints through Vite dev-server proxies during local development.
- `run.sh` is the root development launcher for the backend stack and frontend dev server.
- `dev_workers_terminal.sh` is an operational helper for observing individual backend workers in separate terminal windows.

### Backend runtime model

The backend is a Redis-backed media-processing pipeline. Redis stores durable job/chunk/segment state, stage queues, worker control hashes, runtime heartbeats, inflight claim keys, audit records, and metrics.

`sever/runtime.py` is the main entrypoint. It supports:
- `api`: serves FastAPI from `sever/api/app.py`
- `supervisor`: reconciles desired worker counts from Redis control state
- `stack`: runs API and supervisor in one process
- `worker`: runs a single named worker runtime

`sever/api/app.py` initializes the shared Redis client, blackboard state writer, and in-process `WorkerRuntimeManager`. Startup hygiene deletes ephemeral runtime keys and resumes durable stages that were left running without a live inflight claim.

The ordered pipeline stages are load-bearing across contracts, queues, workers, and tests:
`job_init -> metadata -> download -> audio_chunk -> stt -> translate -> tts -> overlay_chunk -> final_concat -> publish`

Worker registration and scaling are centralized under `sever/control/`:
- `registry.py` defines registered pipeline and control-plane worker types.
- `factory.py` builds worker runtimes.
- `runtime.py` manages active in-process workers.
- `reconciler.py` reads desired state and reconciles actual workers.

Core pipeline contracts live under `sever/core/`. Important files include `contracts.py` for stage scopes and queue item schemas, `transitions.py` for allowed state transitions, `blackboard.py` for durable Redis writes, and `stage_worker_base.py` for the shared worker lifecycle. When changing stage names, queue payloads, or state transitions, update the corresponding contracts and tests together because resume/recovery behavior depends on those invariants.

API routes are mounted from `sever/api/routes/`. Legacy routes expose `/jobs` and `/workers`; newer control and inspection endpoints live under `/api/v2` and cover job detail/listing, worker control, metrics, logs, settings, playlists, and system status.

Watcher sources are managed through JSON command envelopes written by `WatcherStateClient.send_command()`. Existing sources use `SCAN`; discovered videos are stored as JSON records in per-source queues; user-entered URLs are retained as `anchor_url` while canonical `source_url` drives future scans. The legacy watcher backend bridge has been removed from production watcher flow, and watcher-created publish jobs must carry a non-empty `target_channels` list. Metadata worker gathers recent episode titles (up to 10) for series context, passing it to translation worker. Downloader uses BBDown with direct cookies and IPv4 constraint (`DOTNET_SYSTEM_NET_DISABLEIPV6=1`). Remote TTS engine allows scaling TTS workers up to 8 safely.

Recovery behavior lives in `sever/recovery/`, especially `recovery_worker.py`, and is covered by restart/resume and recovery tests. Many backend tests use fake/in-memory Redis doubles, so `pytest sever/tests` is the primary validation path for most backend changes.

### Config architecture

Environment variable reads must stay behind the config authority (`sever/config/`). The `config/static.py` and `config/runtime_settings.py` files are the whitelisted gateways. All `os.getenv()` / `os.environ.get()` calls in non-config code are lint-blocked by `test_config_architecture.py`.

The following env vars have config wrappers in `sever/config/static.py`:
- `FFMPEG_PATH`, `FFPROBE_PATH`, `REDIS_HOST`, `REDIS_PASSWORD`, `REDIS_URL` (legacy)
- `STT_DEVICE`, `USE_DOCKER_BROWSERS`, `HEADLESS_MODE`, `LOG_LEVEL`
- `SEVER_WORKER_INSTALL_SIGNAL_HANDLERS` → `worker_should_install_signal_handlers()`
- `SEVER_THUMBNAIL_FONT` → `get_thumbnail_font_path()`
- `SEVER_F5_TTS_ROOT` → `get_f5_tts_root()`, plus `get_f5_tts_model()`, `get_f5_tts_device()`, `get_f5_tts_nfe_step()`, `get_f5_tts_voice()`
- `SEVER_FFMPEG_PATH` → `get_sever_ffmpeg_path()`

### Worker test conventions

Worker tests that use `__new__` to bypass `__init__` must manually set `_heartbeat` and `queue_name` attributes, or `_process_item()` will fail with `AttributeError`. See `test_audio_chunk_worker.py:_worker()` for the correct pattern:

```python
worker._heartbeat = AsyncMock()
worker.queue_name = "queue:<stage>"
```

### Frontend architecture

`Fontend/src/App.tsx` defines the client routes under a shared `AppLayout`. The main pages include dashboard, playlists, logs, upload queue, settings, and redirects for render-studio/browser-identity routes.

`Fontend/src/lib/api.ts` centralizes API base URL resolution, API-key handling, fetch wrappers, response normalization, and backend data helpers. `VITE_API_BASE_URL` can point the frontend at a specific backend; otherwise development uses relative paths that Vite proxies to the backend.

`Fontend/src/lib/realtime.ts` builds WebSocket URLs for realtime backend channels and mirrors API-key propagation through the `api_key` query parameter.

`Fontend/vite.config.ts` proxies `/api`, `/jobs`, `/workers`, `/metrics`, and `/ws` to the backend during local development. Keep frontend API path changes aligned with backend routes and the Vite proxy configuration.

### Design philosophy & business rules

See `ARCHITECTURE.md` for the full design document covering:
- Overlay-only pipeline rationale (why segment_render/merge/video_clip were removed)
- Chunk-level render vs segment-level render trade-offs
- Blackboard-driven state machine rules
- Stage scope ownership (job-level vs chunk-level vs segment-level stages)
- Config authority and env-var gate
- Recovery and resume semantics
- Worker responsibility boundaries
