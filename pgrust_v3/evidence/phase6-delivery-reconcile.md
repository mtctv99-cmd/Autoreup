# Phase 6 Evidence: Delivery Planner, Outbox, Reconciliation & Profile Lease

Date: 2026-12-23
Workspace: `pgrust_v3/`

## Components Implemented (`crates/delivery`)
1. **`planner.rs`**:
   - `plan_delivery_items`: Transactional PostgreSQL insertion into `delivery_items` + `outbox` (`delivery.planned`) keyed by `{job_id}:{destination}:rev{final_revision}:{publication_intent}`.
   - Enforces series episode ordering (`Blocked` if `episode_number - 1` is not `confirmed`/`cancelled`).
   - Defect caught & fixed during test: `PublishIntentKey::canonical()` originally omitted `job_id`, causing episode 2 to alias episode 1's intent row; scoping by `job_id` fixed multi-episode planning.
2. **`executor.rs`**:
   - `execute_delivery_item`: Enforces `DeliveryState` transitions; on `Unknown` state, calls `adapter.reconcile()` instead of blindly retrying `submit()`, preventing duplicate platform uploads (`T11`). Records every attempt in `delivery_attempts`, writes `delivery.confirmed` to `outbox`, and automatically unblocks `episode_number + 1`.
   - `DryRunUploadAdapter`: Non-network dry-run implementation (real uploads strictly disabled per safety policy).
   - `export_manifest_compat`: Projects non-authoritative legacy `manifest.json` view from PostgreSQL rows.
3. **`profile_lease.rs`**:
   - `acquire_profile_lease` & `release_profile_lease`: Row-locked exclusive profile leasing with fencing tokens (`T12`).

## Test Results
- `cargo test --workspace --offline -- --test-threads=1`: **79 passed, 0 failed** (`delivery_tests` 2/2: `t11_unknown_reconciliation_prevents_duplicate_upload_and_series_unblocks` + `t12_profile_lease_prevents_concurrent_same_profile_upload`).
- `cargo clippy --workspace --all-targets --offline -- -D warnings`: **0 warnings**.
- `cargo fmt --all -- --check`: **clean**.
