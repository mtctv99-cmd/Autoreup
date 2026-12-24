# Phase 1 Evidence — Domain Contracts & PostgreSQL Schema

- **Migrations added:**
  - `migrations/0013_v2_contracts.sql`: `sources`, `source_revisions`, `production_variants`, `task_dependencies`, `task_attempts`, `worker_nodes`, `resource_allocations`, `artifact_inputs`, `provider_configs` (secret-by-reference), `tts_voices`, `channel_policies`, plus `jobs` (`original_vocals`, `subtitle_policy`, `audio_mode`, `failure_policy`, `idempotency_key`) and `stage_tasks` budget/barrier columns.
  - `migrations/0014_delivery_and_discovery.sql`: `series`, `series_episodes`, `discovery_cursors`, `discovery_items`, `browser_profiles`, `profile_leases`, `delivery_items` (unique `intent_key`), `delivery_attempts`, `outbox`.
  - `migrations/0015_schema_migrations_and_indexes.sql`: `schema_migrations`, aging/attempt indexes, `v_referenced_artifact_keys` GC view, `v_pgrust_schema_version = 15`.
  - `crates/control_plane/src/store/postgres/migrations.rs`: embedded numbered runner with SHA-256 checksum verification (`CURRENT_SCHEMA_VERSION = 15`).
- **Domain modules added/updated (`crates/domain`):**
  - `state_machine.rs`: `TaskState`, `validate_task_state_transition`, `AudioMode` (`TtsDubbed`, `SubtitleOnly`, `OriginalVocals`), `SubtitlePolicy`, `BarrierSpec` (frozen generation + explicit expected IDs).
  - `delivery.rs`: `DeliveryState` + `validate_delivery_transition` (`Unknown` cannot blind-retry without reconciliation), `PublishIntentKey`.
  - `policy.rs`: `ErrorClass`, `RetryBudget` (attempts + elapsed ms + cost USD + `ResourceExhausted` exemption), `evaluate_retry`, `FailurePolicy`.
  - `resources.rs`: `NodeResourcePool` (node+device-scoped GPU/VRAM/RAM/CPU/disk headroom + expired-lease quarantine until process exit verified).
  - `fingerprint.rs`: deterministic `v1:<sha256>` canonical content fingerprinting.
  - `security.rs`: path traversal / Windows reserved name rejection, SSRF outbound URL guard, metadata control-char validation, secret redaction.
  - `priority.rs` & `backpressure.rs`: `compute_priority_with_aging`, `evaluate_backpressure_with_disk`.
- **Verification commands & results:**
  - `cargo fmt --all -- --check`: PASS
  - `cargo clippy --workspace --all-targets --offline -- -D warnings`: PASS (0 warnings)
  - `PGRUST_TEST_DATABASE_URL="postgres://pgrust:pgrust_lab_pw@127.0.0.1:55432/pgrust_test" cargo test --workspace --offline -- --test-threads=1`: **66/66 PASS** (`19 http_tests` + `29 pg_tests` + `2 startup_tests` + `14 domain_tests` + `2 sdk_tests`).
