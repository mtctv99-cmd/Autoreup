# Phase 2 Evidence — Worker Runtime, Scheduler Aging, Process Tree Guard & Artifact GC

- **Scheduler & Lease Tracking (`crates/control_plane`):**
  - `CLAIM_TASKS_SQL` (`crates/control_plane/src/store/postgres/sql.rs`): added bounded starvation-prevention aging (`LEAST(GREATEST(EXTRACT(EPOCH FROM (now() - t.created_at)), 0.0) / 10.0, 600.0)`).
  - `leases.rs` & `rollback.rs`: full `task_attempts` lifecycle recording (`leased`, `succeeded`, `failed` with `error_class`/`error_code`, `expired` on reaper, `cancelled` on rollback/cancel), plus `RateLimit` (`retry_after_ms`), `InvalidInput`, `InvalidOutput`, `Cancelled` handling.
  - `http/workers.rs` & `http/mod.rs`: `tokio::sync::Notify` immediate wakeups on intake/enqueue/commit/rollback/resume/reap while keeping PostgreSQL `FOR UPDATE SKIP LOCKED` as sole authority.
  - `http/jobs.rs`, `rollback.rs`, `memory.rs`: atomic `POST /v1/jobs/cancel` (cancels pending/leased tasks, releases GPU slots, rejects late commits with `409 Conflict`).
  - `store/artifacts.rs` & `http/admin.rs`: mark-and-sweep `POST /internal/gc/artifacts` referencing `v_referenced_artifact_keys` (current artifacts + active leases + active deliveries + source revisions) with grace period & symlink guard.
- **Worker SDK (`crates/worker_sdk/src/lib.rs`):**
  - Fixed `TaskContext` monotonic deadline tracking (`AtomicI64` updated by `heartbeat()`).
  - Added `run_command_guarded` (argv-only, bounded stderr, `kill_on_drop(true)`, Unix `process_group(0)` + `killpg`, immediate abort on deadline or `409` heartbeat conflict).
- **Verification commands & results:**
  - `cargo fmt --all -- --check`: PASS
  - `cargo clippy --workspace --all-targets --offline -- -D warnings`: PASS (0 warnings)
  - `PGRUST_TEST_DATABASE_URL="postgres://pgrust:pgrust_lab_pw@127.0.0.1:55432/pgrust_test" cargo test --workspace --offline -- --test-threads=1`: **68/68 PASS** (`19 http_tests` + `30 pg_tests` + `2 startup_tests` + `14 domain_tests` + `3 sdk_tests`).
  - Covers `T01` (10 concurrent claims), `T02` (orphan GC before/after grace & crash receipt replay), `T03` (expired lease rejection), `T08`/`T14` (heartbeat deadline extension + job cancel + subprocess tree abort).
