# AGENTS.md

## Commands
- Full dev stack: `./run.sh` from repo root. It creates/uses `.venv`, installs backend deps, ensures Redis, starts `python -m sever.runtime stack`, then starts Vite in `fontend_v3/`.
- Backend focused commands from repo root: `pytest sever/tests`, `pytest sever/tests/test_runtime_entrypoint.py`, `pytest sever/tests/test_runtime_entrypoint.py -k reconcile_from_control_state`.
- Backend runtime: `python -m sever.runtime api`, `python -m sever.runtime supervisor`, `python -m sever.runtime supervisor --once`, `python -m sever.runtime stack`, `python -m sever.runtime worker <worker_name>`.
- Frontend commands from `Fontend/`: `npm run dev`, `npm run build`, `npm run lint`, `npm test`, `npm run test:watch`, single file `npx vitest run src/__tests__/api.test.ts`.
- Frontend dev proxy target override: `VITE_BACKEND_PROXY_TARGET=http://localhost:8001 npm run dev` from `Fontend/`.

## Repo shape
- `sever/` is Python backend: FastAPI API, Redis blackboard, worker runtime, recovery, tests.
- `fontend_v3/` is the active frontend used by `run.sh` (React 19 + TypeScript + Vite, no test/lint scripts).
- `Fontend/` is the older frontend with full test/lint support (vitest, eslint).
- Backend entrypoint is `sever/runtime.py`; FastAPI app is `sever/api/app.py`.
- Worker registry/scaling source of truth is `sever/control/registry.py`; `publish` is singleton and cannot scale above 1.
- Core state contracts live in `sever/core/contracts.py`, transitions in `sever/core/transitions.py`, durable Redis writes in `sever/core/blackboard.py`.

## Pipeline invariants
- Current pipeline stages are `job_init -> metadata -> download -> watermark -> audio_chunk -> stt -> translate -> tts -> overlay_chunk -> final_concat -> publish`.
- Stage scopes: job-level `job_init`, `metadata`, `download`, `watermark`, `audio_chunk`, `final_concat`, `publish`; chunk-level `stt`, `translate`, `overlay_chunk`; segment-level `tts`.
- Queue payload schemas in `sever/core/contracts.py` are load-bearing for workers, resume, recovery, and tests; update contracts/tests together when changing stage names, scopes, or payload fields.
- Redis is source of truth for job/chunk/segment state, queues, inflight claims, worker runtime keys, audit, and metrics. Do not bypass `BlackboardClient`/transition helpers for workflow state writes.
- Startup runs config hydrate/profile seeding, orphan worker adoption, ephemeral key sanitize, and resume unless disabled by `SEVER_STARTUP_SANITIZE=false` or `SEVER_STARTUP_RESUME=false`.

## Config/env gotchas
- Environment reads are lint-gated: keep `os.getenv()` / `os.environ.get()` inside `sever/config/static.py` or `sever/config/runtime_settings.py` unless updating the architecture test intentionally.
- `run.sh` loads root `.env`, builds `REDIS_URL` from `REDIS_HOST`, `REDIS_PORT`, `REDIS_DB`, `REDIS_PASSWORD` when unset, and defaults Redis DB to `0` (same as `sever/config/static.py`). Override with `REDIS_DB=2` if needed.
- Local/generated paths are ignored and should not be treated as source: `data/`, `output/`, `logs/`, `backups/`, `tts/`, `.venv/`, `Fontend/dist/`, `Fontend/node_modules/`, `fontend_v3/dist/`, `fontend_v3/node_modules/`.

## Testing notes
- Many backend tests use fake/in-memory Redis; `pytest sever/tests` is primary backend validation for most changes.
- Worker tests that instantiate workers with `__new__` must set `worker._heartbeat = AsyncMock()` and `worker.queue_name = "queue:<stage>"` before calling `_process_item()`.
- Frontend `Fontend/` has `npm run build` (includes `tsc -b`), `npm run lint`, and `npm test`.

## Frontend/backend coupling
- `fontend_v3/vite.config.ts` proxies `/api` and `/ws` to backend; `Fontend/vite.config.ts` also proxies `/jobs`, `/workers`, `/metrics`. Keep frontend API paths aligned with backend routes and the active vite config.
- If `SEVER_API_KEY` is set, backend requires `X-API-Key` except `/docs`, `/health`, `/openapi.json`; frontend propagates key via API helpers and WebSocket `api_key` query.

## Multi-language channel design (BẮT BUỘC ĐỌC TRƯỚC KHI SỬA)
- **TikTok TTS + gTTS = CHỈ cho tiếng Việt.** Khi job có bất kỳ channel non-Việt nào:
  - Voice dropdown: **CHỈ** show `provider === 'remote_tts'`
  - Render profile: **CHỈ** profile dùng remote_tts voice
  - TikTok/gTTS bị ẩn hoàn toàn. Muốn dùng → chỉ chọn channel Việt.
- **Nếu remote TTS không có voice nào → silent fallback** (subtitle-only, TTS worker generate audio silent).
- **Remote TTS auto-detect language từ text**, không cần match language field trong DB. `_find_remote_tts_voice()` ưu tiên voice match language, fallback voice đầu tiên.
- **TTS worker load_input**: nếu engine ∈ (tiktok, gtts) VÀ language ≠ "vi" → `_find_remote_tts_voice()` → nếu có remote_tts thì override engine+voice, nếu không → silent fallback.
- **Frontend AddJobPage**: `isRemoteOnly` = có channel non-Việt → filter voices/RP như trên.
- **Channel CRUD**: `language` field lưu trong `config` qua `BROWSER_PROFILE_CONFIG_FIELDS`.
- **Seed voices** chỉ gồm: tiktok (BV074, BV075), gtts:vi. Edge/omni/f5/gtts:en đã dọn. Voice `remote:{provider_id}:{voice_id}` tạo động khi sync remote TTS server.
- Khi thêm voice mới → seed vào `tts_voices` table với provider tương ứng → tự động xuất hiện.
