# Autoreup V2 (`pgrust_v3`) Acceptance Evidence & Test Results

Date: 2026-12-23
Branch: `feat/autoreup-v2-pgrust` (base `344b621`, production snapshot `b79b545`)

## 1. Master Acceptance Verification Matrix (`T01`–`T20`)

| ID | Acceptance Criterion | Evidence / Test Coverage | Status |
|---|---|---|---|
| `T01` | Fresh DB migrations `0001`..`0015` + schema version `15` | `pg_v2_migrations_and_contracts_roundtrip` + `verify_local_p0.py` | PASS |
| `T02` | Crash/restart/reaper lease recovery + fencing token rejection | `pg_control_plane_process_restart_keeps_live_lease_and_receipt`, `pg_store_expired_lease_reaper_and_agent_controls`, `rust_worker_heartbeat_extends_deadline_and_subprocess_aborts_on_expiry` | PASS |
| `T03` | Concurrent worker claim exclusivity (`FOR UPDATE SKIP LOCKED`) | `pg_concurrent_10_workers_claim_disjoint_tasks`, `pg_store_concurrent_claims_do_not_double_lease` | PASS |
| `T04` | Targeted language-lane rollback preserves sibling lanes | `rollback_bumps_revisions_cancels_active_tasks_and_preserves_other_lanes`, `pg_store_rollback_bumps_revisions_cancels_and_releases_gpu` | PASS |
| `T05` | Audio chunk overlap extraction + STT boundary dedup + `no_speech` | `media_tests::t05_audio_chunk_plan_and_stt_overlap_dedup`, `test_phase3_media_stt.py`, `test_speech_media.py` | PASS |
| `T06` | Isolated missing-ID & negation repair without silent downgrade | `providers_tests::t06_t17_translation_isolated_missing_id_and_negation_repair_plus_secret_redaction` | PASS |
| `T07` | TTS batch synthesis, content-addressed cache & fit policies | `providers_tests::t07_tts_batch_cache_and_fit_policies`, `test_phase4_ai_tts.py`, `test_piper_local.py` | PASS |
| `T08` | Full pipeline across `subtitle_only`, `tts_dubbed`, `original_vocals` + thumb | `media_tests::t08_t09_t10_t15_render_three_modes_stream_copy_fallback_and_thumbnail`, `pg_v1_real_media_preserves_timeline_and_lane_revisions` | PASS |
| `T09` | Stream-copy verification & heterogeneous re-encode fallback | `media_tests::t08_t09_t10_t15_render_three_modes_stream_copy_fallback_and_thumbnail` | PASS |
| `T10` | Multi-GPU isolation, OOM cooldown, NVENC->CPU fallback | `domain_tests::multi_node_resource_pool_isolates_gpus_and_quarantines_unexited_leases`, `media_tests::t08...` | PASS |
| `T11` | Delivery intent deduplication, `UNKNOWN` reconciliation, series gate | `delivery_tests::t11_unknown_reconciliation_prevents_duplicate_upload_and_series_unblocks` | PASS |
| `T12` | Exclusive fenced browser/upload profile lease | `delivery_tests::t12_profile_lease_prevents_concurrent_same_profile_upload` | PASS |
| `T13` | Idempotent discovery cursor scan & episode range filtering | `discovery/phase3_tests::t13_episode_range_and_unseen_filtering`, `t13_pg_discovery_cursor_restart_does_not_duplicate_items` | PASS |
| `T14` | Cursor-resumable SSE live updates (`after_event_id`) | `phase7_tests::t14_pg_sse_cursor_reconnect_streams_only_new_events` | PASS |
| `T15` | Native frame geometry & Unicode ASS preserved | `media_tests::ass_and_ffmpeg_argv_preserve_native_geometry_and_unicode`, `t08...` | PASS |
| `T16` | Orphan artifact GC safety (`v_referenced_artifact_keys` spared) | `pg_tests::pg_v2_orphan_gc_cancel_and_rate_limit_attempts` | PASS |
| `T17` | AI tier routing requested vs actual + secret redaction | `providers_tests::t06_t17_translation_isolated_missing_id_and_negation_repair_plus_secret_redaction` | PASS |
| `T18` | Concurrent 60-job soak (6 workers, zero stuck leases) | `phase7_tests::t18_soak_60_jobs_concurrent_workers_complete_with_zero_stuck_leases` | PASS |
| `T19` | Security: role separation, SSRF, path traversal, DRM policy | `phase7_tests::t19_v2_api_compat_and_security_guards`, `discovery::phase3_tests` | PASS |
| `T20` | Legacy SQLite/manifest dry-run migration & secret scrubbing | `scripts/migrate_legacy_to_pg.py`, `tests/test_legacy_migration.py` | PASS |

## 2. Commands Executed & Measured Results
- **WSL2 `malisper/pgrust` v0.4-beta (`build 20911cc`, PG 18.6 protocol) Full Rust Workspace (`cargo test --workspace --offline --locked -- --test-threads=1` after migrations `0001`–`0015`, `v_pgrust_schema_version = 15`)**:
  - **83 passed, 0 failed, 0 ignored** (`control_plane`: 19 unit + 30 `pg_tests` + 3 `phase7_tests` + 2 `startup_tests`; `delivery`: 2 `delivery_tests`; `discovery`: 3 `phase3_tests`; `domain`: 14 `domain_tests`; `media`: 5 `media_tests`; `providers`: 2 `providers_tests`; `worker_sdk`: 3 `sdk_tests`)
  - Also verified `job_detail`, `load_job_progress_tx`, and `v_job_progress` queries on 100–200 synthetic jobs with chunks/segments/tasks (no `gravity` `D1108` errors)
- **Rust `pgrust_worker` + `control_plane` + `malisper/pgrust` Real-Speech E2E (`scripts/verify_pgrust_rust_e2e.py`, 28s Chinese speech MP4)**:
  - `tts_dubbed` (FunASR `Paraformer-large` + mock OpenAI repair translator + real WSL2 Piper ONNX `ngoc_huyen.onnx` + Rust FFmpeg overlay/concat/ducking): **`6.14s`** (`rust_e2e_dubbed.mp4`, 721,537 bytes, 160x128 preserved, full decode pass)
  - `subtitle_only` + worker `SIGKILL` mid-flight recovery: survivor worker reclaimed expired lease and finished `rust_e2e_sub.mp4` (755,124 bytes, full decode pass)
- **Live Browser Integration (`scripts/verify_pgrust_ui_smoke.py`: `fontend_v3` Vite -> Rust `control_plane` -> `malisper/pgrust`)**:
  - Headless Chromium (Playwright) loaded `/`, `/jobs`, `/jobs/ui_smoke_1`, `/settings`, `/upload-queue` + `/ws/status` WebSocket + `/api/v2/*` with **0 HTTP >= 400** and **0 console/page errors**
- **Isolated Offline Linux Docker P0 Gate (`python -I -B scripts/verify_local_p0.py`, PostgreSQL 16 baseline)**:
  - `Local P0 gate passed in 77.88s`
  - `Rust workspace: passed=83 failed=0 ignored=0 filtered=0`
  - `pg_tests: passed=30 failed=0 ignored=0 filtered=0 skip_marker=0`
  - `Python SDK: tests=5`
- **Windows Host Rust Workspace (`cargo test --workspace --offline -- --test-threads=1` against PostgreSQL 16 + FFmpeg 9.0.1)**:
  - **83 passed, 0 failed** (`control_plane`: 19 http + 30 pg + 3 phase7 + 2 startup; `delivery`: 2; `discovery`: 3; `domain`: 14; `media`: 5; `providers`: 2; `worker_sdk`: 3)
  - `cargo clippy --workspace --all-targets --offline --locked -- -D warnings`: **0 warnings**
  - `cargo fmt --all -- --check`: **clean**
- **Windows Host Python Suites (`tests/` + `python_worker_sdk/tests/`)**:
  - `tests/`: **25 passed, 0 failed**
  - `python_worker_sdk/tests/`: **5 passed, 0 failed**
- **WSL2 Linux `.venv-linux` Real-Model & OpenCV Checks**:
  - `test_phase3_media_stt.py` (`cv2 5.1.0`): **2 passed**
  - FunASR CPU (`Paraformer-large` + `FSMN-VAD` + `CT-Transformer-Punc`): cold load `30.007s`, warm `FunASRPool.get` `0.020s` (~1480x faster lookup), `3018ms` speech inference `0.181s–0.515s`.
  - Piper ONNX (`ngoc_huyen.onnx`): 3 real Vietnamese sentences (`8103ms` speech) synthesized in `0.955s` (~8.5x realtime).
  - FFmpeg 4-chunk 720p concat benchmark: video stream-copy + AAC stitch `0.188s` vs full re-encode `0.453s` (`2.4x` speedup).

## 3. Explicit Scope Boundaries & Unexecuted Items
- Production `192.168.1.117` (`:18080` TTS, `:20128` LLM, production DB/Redis) was **not** accessed; live external AI/upload calls were replaced with loopback mock servers and `DryRunUploadAdapter` per safety policy.
- Production Shadow (Phase 8) and Cutover (Phase 9) are documented as ready-for-review in [docs/runbooks/shadow-cutover-readiness.md](../docs/runbooks/shadow-cutover-readiness.md) and **not** executed without explicit operator approval.
