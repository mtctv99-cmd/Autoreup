# Phase 3 Evidence: Source, Discovery, Download, Watermark, AudioChunk & STT

Date: 2026-12-23
Workspace: `pgrust_v3/`

## Components Implemented
1. **`crates/discovery`** (Rust):
   - `classify_source`: Classifies local relative paths (`mp4`/`mkv`/`mov`/`webm`), Bilibili (`BV...` / `?p=N`), iQIYI (strictly `PublicMetadata` per policy), and public URLs; blocks SSRF targets (`127.0.0.1`, RFC1918, link-local, `file://`, embedded creds) and DRM-protected `hongguoduanju.com`.
   - `parse_episode_range` & `filter_unseen_episodes`: Episode range parsing (`"1-3,5"`) and `(external_episode_id, subtitle_policy)` deduplication (`T13`).
   - `PgDiscoveryRepo`: Durable `sources`, `source_revisions`, `discovery_cursors`, and `discovery_items` with atomic `FOR UPDATE SKIP LOCKED` claim and `ON CONFLICT DO NOTHING` restart idempotency (`T13`).
   - Exposed `POST /v1/sources/classify` in `crates/control_plane/src/http/discovery.rs`.

2. **`crates/media`** (Rust):
   - `probe_media_sync` & `validate_full_decode_sync`: Argv-only `ffprobe` stream inspection & `ffmpeg -xerror -f null -` full decode verification.
   - `AudioChunkPlan::build` & `build_audio_chunk_args`: Rational-millisecond chunk extraction with configurable boundary overlap (`overlap_ms`) and `anullsrc` silence fallback.
   - `merge_overlap_segments`: Boundary-midpoint ownership + residual overlap deduplication across adjacent STT chunks (`T05`).
   - `coalesce_blur_regions`: Bounding-box coalescing & `max_regions` cap preventing FFmpeg filtergraph timeouts.

3. **PostgreSQL Barrier & Python Worker Enhancements**:
   - Wired `task_dependencies` + `barrier_generation` + `expected_dependency_count` into `PgStore::commit_task_pg` and `CLAIM_TASKS_SQL` (`crates/control_plane/src/store/postgres/{leases,sql}.rs`).
   - Added `FunASRPool` (`python_worker_sdk/funasr_local.py`) for persistent in-process model reuse and `merge_overlap_segments` parity.
   - Added `detect_watermark_and_motion` (`python_worker_sdk/watermark_local.py`) for OpenCV static-slideshow detection and burned-in subtitle band estimation.

## Measured Real-Model & Toolchain Benchmarks
- **WSL2 FunASR (`Paraformer-large` + `FSMN-VAD` + `CT-Transformer-Punc`, CPU)**:
  - Cold load (`FunASRPool.get` first call): `30.007s` (baseline cold script: `25.57s`)
  - Warm pool lookup (`FunASRPool.get` second call): `0.020222s` (~1480x faster acquisition)
  - Real `3018ms` Piper ONNX speech WAV inference: `inf1=0.515s`, `inf2=0.181s` (~16.7x realtime)
  - Silence `2000ms` WAV inference: `0.073s` (`text=''`, `sentence_info=[]`)

## Test Results
- `cargo test --workspace --offline -- --test-threads=1`: **75 passed, 0 failed** (`19 http_tests`, `30 pg_tests`, `2 startup_tests`, `3 discovery/phase3_tests`, `14 domain_tests`, `4 media_tests`, `3 sdk_tests`).
- `cargo clippy --workspace --all-targets --offline -- -D warnings`: **0 warnings**.
- `cargo fmt --all -- --check`: **clean**.
- Windows Python suites (`tests/` + `python_worker_sdk/tests/`): **23 + 5 = 28 passed**.
- WSL2 Linux venv (`test_phase3_media_stt.py` with `cv2 5.1.0`): **2 passed**.
