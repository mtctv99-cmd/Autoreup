# Phase 7 Evidence: API/UI Compatibility, SSE Resume, Metrics, Security & Soak

Date: 2026-12-23
Workspace: `pgrust_v3/`

## Components Implemented
1. **`crates/control_plane/src/http/compat.rs`**:
   - Added `fontend_v3`-compatible `/api/v2/*` & `/api/*` envelope routes (`{ data, meta, error }`):
     - `GET /api/v2/jobs` (status filter + `offset`/`limit` + `total`, enabling `getJobCounts` & independent loading)
     - `POST /api/v2/jobs`, `GET /api/v2/jobs/{job_id}`, `POST /api/v2/jobs/{job_id}/cancel`
     - `GET /api/v2/jobs/{job_id}/events/stream?after_event_id=...` (cursor-resumable SSE stream `T14`)
     - `GET /api/v2/workers`, `GET /api/v2/system/status`, `GET /api/hardware/metrics`, `GET/POST /api/v2/settings*`, `GET /api/upload-queue/stats`
2. **`crates/control_plane/src/http/auth.rs` & `admin.rs`**:
   - Added `X-API-Key` token validation alongside `Authorization: Bearer` with constant-time compare and strict operator vs `/internal/workers/*` role isolation.
   - Enriched Prometheus `/metrics` with `pgrust_jobs_by_status{status=...}` gauges.
3. **`docs/runbooks/operations.md`**:
   - Operator runbook covering startup, token separation, pause/drain/cancel/rollback, orphan GC, unknown-delivery reconciliation, and `pg_dump`/artifact backup & restore.

## Test Results
- `cargo test --workspace --offline -- --test-threads=1`: **82 passed, 0 failed**:
  - `t19_v2_api_compat_and_security_guards`: unauthenticated `401`, wrong-role `403`, path traversal `../../etc/passwd.mp4` `400`, SSRF `169.254.169.254` `400`, `/api/v2/*` envelope & `/metrics` verified.
  - `t14_pg_sse_cursor_reconnect_streams_only_new_events`: PostgreSQL-backed SSE cursor resume replays only events `> after_event_id`.
  - `t18_soak_60_jobs_concurrent_workers_complete_with_zero_stuck_leases`: 60 synthetic `job_init` tasks, 6 simulated workers, `InMemoryStore`, `0.21s` for this run. No database or FFmpeg/provider traffic in this test; it is not a production-equivalent soak.
- `cargo clippy --workspace --all-targets --offline -- -D warnings`: **0 warnings**.
- `cargo fmt --all -- --check`: **clean**.
