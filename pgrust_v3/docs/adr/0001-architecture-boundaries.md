# ADR-0001: Autoreup V2 Architecture Boundaries (`pgrust_v3`)

## Status
Accepted & Updated (2026-12-23)

## Context
`prod-117-source-20261223` (`Autoreup/sever`) suffers from three-way state fragmentation (Redis + SQLite + drop-folder `manifest.json`), non-atomic stage handoff, HoL blocking via worker sleep loops, global `SCAN`/`LRANGE` recovery storms, GPU0 Demucs/NVENC contention, and API/UI contract drift.

`pgrust_v3/` unifies workflow state in `malisper/pgrust` v0.4-beta (PostgreSQL-compatible, vendored under `vendor/pgrust-0.4-beta-linux-x86_64/`) and organizes runtime code strictly into **3 non-overlapping layers**:

## 1. Layer Model (No Role Confusion)

### Layer A — Control Plane & Doctor (`crates/control_plane/`, `crates/domain/`)
- **Control Plane**: Single writer to DB state. Exposes operator/UI HTTP+SSE+WS (`/api/v2/*`, `/v1/*`, `/agent/*`, `/ws/status`) and worker lease protocol (`/internal/workers/*`). Enforces distinct 64-hex operator vs worker tokens.
- **Doctor (REPLACES & INCLUDES legacy `recovery`)**:
  - There is **no separate `recovery` service or loop** in V2.
  - `crates/control_plane/src/store/postgres/doctor.rs` consolidates **all** self-healing, recovery, diagnostics, and maintenance:
    1. Expired lease reaping (delegates internally to `reaper.rs::reap_expired_tx`)
    2. Orphan / expired `nvenc_slots` release
    3. Expired upload `profile_leases` cleanup
    4. Orphan open `task_attempts` closure (`error_code = 'orphan_attempt'`)
    5. Stuck non-terminal job rescue (`running`/`waiting_retry`/`interrupted` with zero `pending`/`leased` tasks) — promotes via `refresh_graph_job` or marks complete when all tasks succeeded; leaves terminal failures visible without blind retry loops
    6. Dead-letter grouping by `(stage, error_code)`, `unknown_deliveries` count, `gpu_cooldowns` count
    7. Artifact orphan GC (`dry_run` in `GET /api/v2/doctor`, safe deletion with grace >= 300s via `POST /api/v2/doctor/heal` or scheduled `PGRUST_DOCTOR_AUTO_GC=1`)
  - `POST /internal/reaper/run` is retained strictly as a compatibility alias delegating to `doctor_heal(...)`.

### Layer B — Stateless Workers ("Nhân viên chuyên môn")
Workers hold zero durable workflow state, claim tasks with fencing tokens, execute one role, verify outputs, and report structured status/errors back to `control_plane`:

| Worker Role | Status in `pgrust_v3` | Code | Operated Tools / Machines |
|---|---|---|---|
| **Discovery / Watcher Worker** | Implemented daemon: `discovery_worker` (cursor poll + scanner command + job intake) | `crates/discovery/` (`worker.rs`, `bin/discovery_worker.rs`) + `POST /v1/sources/classify` | Source scanner HTTP/APIs, `discovery_cursors`, `discovery_items` |
| **Download Worker** | Implemented: `download_worker` + `download` graph stage for remote URLs | `crates/media/src/worker/download.rs`, `crates/media/src/bin/download_worker.rs` | Download tools: `aria2c` (direct), `bbdown` (Bilibili), `yt-dlp` (generic), `ffprobe`/`ffmpeg` |
| **Media / AI Worker** | Implemented (`pgrust_worker`) | `crates/media/` + `crates/worker_sdk/` | `ffmpeg`/`ffprobe`, `crates/ai_engines_linux/*`, GPU/NVENC slots, external LLM/TTS clients |
| **Upload / Delivery Worker** | Implemented worker loop with `DryRunUploadAdapter` + external command sidecar adapter; live platform adapters deferred | `crates/delivery/src/bin/upload_worker.rs`, `adapters.rs` | Browser/Playwright sidecar (FB/TikTok), YouTube Data API sidecar, `browser_profiles`, `profile_leases` |

### Layer C — Tools, Machines & External Resources ("Cỗ máy / Tài nguyên")
Tools perform concrete work when invoked by workers and must report health/capacity without owning orchestration rules:

| Resource | Location / Ownership | Status / Health Reported |
|---|---|---|
| `malisper/pgrust` DB (unified source of truth) | `vendor/pgrust-0.4-beta-linux-x86_64/` (`migrations/0001..0015`) | Schema version (`15`), connectivity, lock/latency |
| Artifact Root | Local disk / volume (`attempts/` -> atomic rename) | Referenced vs orphan count (`v_referenced_artifact_keys`), reclaimed bytes |
| AI Native Linux CLI Binaries | `crates/ai_engines_linux/{stt_sherpa_bin, ocr_rapid_bin, inpaint_lama_bin, sep_charon_bin, sep_stem_bin}` (isolated outside workspace `members` to avoid `ort` RC conflicts) | Exit status, JSON payload, execution time |
| Pure-Rust AI Algorithms | `crates/ai_engines/` (workspace member, zero C++ deps) | Pure functions: VAD pad/align, glyph mask/band voting, LaMa ROI crop/composite, stem fold + license gate |
| `ffmpeg` / `ffprobe` & GPU/NVENC | Host/container | `nvenc_slots` (total/busy), `gpu_health` (OOM cooldowns) |
| Downloaders (`aria2`, `bbdown`, `yt-dlp`) | Invoked by `download_worker` / `pgrust_worker --stages download`; binaries are host tools configured via CLI/env | Exit status, downloaded artifact size/duration via `ffprobe`; failures mapped to worker error kinds |
| Browser / Profiles (Playwright + cookies) | Legacy runtime in `Autoreup/sever/` until final phase | `browser_profiles` (`session_status`, `cookies_valid`, `business_asset_id`) + `profile_leases` |
| External TTS Server (`:18080`) & LLM Proxy (`:20128`) | **External services** (outside `pgrust_v3`; `Piper` is lab-only) | Called via `crates/providers/` (`TierRouter` failover, secret redaction, `429` -> `RateLimit`) |
| Web UI (`fontend_v3/`) | Separate React/Vite app (unchanged) | Connects to `control_plane` `/api/v2/*` and `/ws/status` |

## 2. Explicit Failure & Safety Rules
1. **No silent fallback** on AI tiers, watermark skipping, or passthrough translations.
2. **Idempotent delivery**: `delivery_items.intent_key` prevents duplicate publishes; ambiguous external outcomes enter `unknown` and **must** call `adapter.reconcile()` before retry.
3. **Production isolation**: Never deploy to or connect `pgrust_v3` local lab tests to production `192.168.1.117`, never commit plaintext secrets, never publish real videos in tests.
4. **Commercial weight policy**: `ai_engines::separation::SeparationPreset::validate_commercial_policy` blocks research-only Meta HTDemucs weights unless `allow_research_only_weights = true`.
