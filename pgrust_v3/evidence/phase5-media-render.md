# Phase 5 Evidence: Media Engine, Render, Concat & Thumbnail

Date: 2026-12-23
Workspace: `pgrust_v3/`

## Components Implemented (`crates/media`)
1. **`filter_graph.rs`**:
   - `build_ass_subtitles`: UTF-8 ASS v4+ generation preserving CJK & Vietnamese Unicode glyphs (`PlayResX`/`PlayResY` native geometry).
   - `build_overlay_chunk_args`: Typed single-pass FFmpeg filtergraph argv compiler supporting `SubtitleOnly`, `TtsDubbed` (with `-20dB` ducking under speech intervals + `amix`), `OriginalVocals`, coalesced `boxblur` regions, and native aspect geometry (zero forced 3:4/16:9 reframe).
   - `render_chunk_with_nvenc_fallback`: Attempts `h264_nvenc` and transparently falls back to `libx264` on NVENC runtime failure (`T10`).
   - `concat_chunks_with_verified_fallback`: Probes all chunks via `verify_stream_copy_compatible`; uses `-c:v copy -c:a aac` (avoiding AAC 1024-sample priming non-monotonic DTS across chunk cuts) when video geometry/codec/fps match, and automatically falls back to full re-encode when streams diverge (`T09`), always ending with `validate_full_decode_sync`.
   - `build_thumbnail_frame_args`: Single-frame MJPEG thumbnail extraction (`T08`).

## Measured Real FFmpeg Findings & Benchmarks
- **AAC Stream-Copy Defect Found & Fixed**: Pure `-c copy` across chunk boundaries hit FFmpeg `Non-monotonic DTS; previous: 48128, current: 48000` on AAC stream. Stitching audio (`-c:a aac`) while keeping `-c:v copy` eliminated the mux failure while preserving video stream-copy speed.
- **12s 720p 4-Chunk Concat Benchmark**:
  - Video stream-copy (`-c:v copy -c:a aac`): **`0.188s`**
  - Full video+audio re-encode (`libx264 veryfast`): **`0.453s`** (**2.4x speedup** on 12s; scales linearly on longer multi-minute dramas).

## Test Results
- `cargo test --workspace --offline -- --test-threads=1`: **77 passed, 0 failed** (`media_tests` 5/5 including real FFmpeg 3-mode render, stream-copy + heterogeneous fallback, thumbnail, and NVENC/CPU fallback).
- `cargo clippy --workspace --all-targets --offline -- -D warnings`: **0 warnings**.
- `cargo fmt --all -- --check`: **clean**.
- Python media suites (`test_local_media.py`, `test_speech_media.py`): **24 passed**.
