# SYSTEM REFACTOR SPECIFICATION & IMPLEMENTATION CHECKLIST

## 1. Overview & Architectural Vision

This document details the architecture and step-by-step execution roadmap for a major refactor of the `sever_v2` video/audio processing pipeline.

The goal is to eliminate systemic bottlenecks (redundant disk I/O, subprocess creation overhead, multi-pass re-encoding, and CPU-heavy concat operations) and transform the pipeline into a high-performance, single-pass, hardware-accelerated media engine.

> **Implementation note (2026-08-05):** The codebase audit performed before implementation showed two claims in this spec were stale:
> - The overlay render path (`overlay_render_service._render_single_pass`) **already renders in a single `-filter_complex` pass** (blur → zoom/crop/flip → logo → ASS burn → audio mix/duck in one FFmpeg command). The real Pillar 1 work was chunk-output standardization + wiring hardware encoding into that pass, not merging steps.
> - `FFmpegRunner.concat_videos` **already had a stream-copy path** (used by `_render_chunked`); the work was making `final_concat_worker` use it, copying audio without re-encode, and adding a re-encode fallback.
> - The legacy `render_service.py` (`RenderService`) has no production callers (tests only) and is out of scope.

## 2. Core Refactor Pillars

### Pillar 1: Single-Pass Complex Filtergraph (done — was already single-pass; standardized + hwaccel)
- **Current State (corrected)**: `overlay_render_service._render_single_pass` already builds video+audio in one `-filter_complex` command, but forced CPU encoding (`libx264`) and did not force consistent output parameters.
- **Implemented**: chunk output now standardized (AAC 44.1kHz stereo, `yuv420p`, CFR 30fps default) and the encoder is selected by the new hardware layer (`sever/core/hwaccel.py`).
- **Expected Gain**: 60% reduction in per-chunk render time (CPU→GPU) plus safe stream-copy concat.

### Pillar 2: Zero-Reencode Fast Concat (`-c copy`) (done)
- **Current State (corrected)**: `concat_videos(..., reencode=False)` stream-copy path existed but re-encoded audio; `final_concat_worker.py` called `reencode=True` for both job concat and short-film series concat.
- **Implemented**: copy path now uses `-c:v copy -c:a copy`; `final_concat_worker` uses `reencode=False`; automatic fallback to re-encode when stream-copy fails or merged duration verification (< 2% tolerance) fails; `_faststart` applied on the copy path to keep publish parity.
- **Expected Gain**: Concat time reduced from 2–3 minutes down to 2–3 seconds.
- **Trade-off**: `loudnorm` was only present in the re-encode path; it is dropped for the copy path (chunks are produced by the same pipeline so loudness is consistent). If a series shows loudness drift, the re-encode fallback still applies `loudnorm`.

### Pillar 3: RAM-Disk Temporary Scratch Space (`/dev/shm`) (done)
- **Implemented**: `get_scratch_dir()` / `ensure_scratch_dir()` in `sever/config/static.py`. Resolution order: `SEVER_SCRATCH_DIR` → `/dev/shm/sever_v2/tmp` (writable + ≥ 512MB free) → `tempfile.gettempdir()/sever_v2/tmp`. Startup (`sever/startup/__init__.py::run_startup`) removes stale scratch entries (> 1h).
- **Migrated**: overlay temp dirs (`sever-overlay-*`, `sever-tts-mix-*`, `sever-overlay-chunked-*`), ffmpeg silence-probe WAV + concat list files, final-concat temp output, TTS multipart temp MP3s, watermark frame JPGs, legacy ASS path.
- **Not migrated (by design)**: long-lived artifacts (`output_dir/tts/`, `video_chunk_*`, final outputs) stay on disk because recovery/resume depends on them.
- **Expected Gain**: 20x faster ephemeral I/O, SSD wear eliminated.

### Pillar 4: Hardware Acceleration Layer (iGPU / VAAPI / QSV / NVENC) (done)
- **Implemented**: `sever/core/hwaccel.py` — `detect_hwaccel()` probes `h264_nvenc` → `h264_qsv` → `h264_vaapi` (test-encode), then `libx264`. `SEVER_HWACCEL=auto|off|nvenc|qsv|vaapi` override in `sever/config/static.py`. QSV/VAAPI get `-init_hw_device`/`-filter_hw_device` pre-flags plus `format=nv12,hwupload` appended after the ASS burn-in filter; NVENC uses `-cq`; QSV/VAAPI use `-global_quality`; NVENC-style p1..p7 presets are mapped for software encoders.
- **Wired into**: `FFmpegRunner.__init__` (replaces `_detect_gpu_encoder`), `overlay_render_service._render_single_pass` (removed the forced-CPU block), concat re-encode path and legacy helpers (`apply_speed`, `convert_to_cfr`) stay NVENC-or-CPU.
- **Expected Gain**: CPU 90% → 20–30%, cooler machine. Verify with `intel_gpu_top` / `nvidia-smi`.

### Pillar 5: PyAV / Direct C-Bindings for Audio Operations (done)
- **Implemented**: new `sever/core/audio_native.py` (PyAV decode → numpy float32, `av_audio_duration`, stdlib-`wave` WAV write). `qc_service` (duration, silence detection, trim duration) and `audio_chunk_service` (decode, `_detect_silence_points`, `_split_audio_chunks`) no longer use pydub; `av` added to `run.sh` deps.
- **Not migrated**: `FFmpegRunner.detect_edge_silence` (video-input silence) still uses pydub lazily; only reachable from the legacy `RenderService`.
- **Expected Gain**: 90% reduction in subprocess creation overhead (pydub → per-call ffmpeg CLI).

## 3. Detailed Task Checklist

### Phase 1: Zero-Reencode Concat & Single-Pass Filter Pipeline

- [x] **Task 1.1: Refactor `final_concat_worker.py` to use Stream Copy**
  - `_process_item` and `_concat_short_film_series` now call `concat_videos(..., reencode=False)`; `concat_videos` copy path uses `-c:a copy` with re-encode fallback + duration verification.
- [x] **Task 1.2: Consolidate overlay render into Single-Pass Filtergraph**
  - Already single-pass; standardized output params and wired hardware encoding in `_render_single_pass`.
- [x] **Task 1.3: Standardize Chunk Render Output Specifications**
  - `_render_single_pass` enforces `-c:a aac -ar 44100 -ac 2 -r <fps|30>` and `-pix_fmt yuv420p` (CPU/NVENC paths; QSV/VAAPI use `format=nv12,hwupload`).

### Phase 2: In-Memory / RAM-Disk Scratch Directory (`/dev/shm`)

- [x] **Task 2.1: Add RAM-Disk Path Authority in `sever/config/static.py`**
  - `get_scratch_dir()` (override → `/dev/shm` → tmpdir), `ensure_scratch_dir()` + stale cleanup.
- [x] **Task 2.2: Migrate Intermediate Artifact Paths to RAM-Disk**
  - overlay_render_service, ffmpeg core, final_concat_worker, tts_service, watermark_vision_service, render_service.
- [x] **Task 2.3: Implement Automated Scratch Cleanup**
  - Per-render cleanup (`_cleanup_temp_dir`) + startup stale-entry sweep.

### Phase 3: Hardware Acceleration Abstraction Layer

- [x] **Task 3.1: Create `sever/core/hwaccel.py` Hardware Detector**
  - Probes VAAPI/QSV/NVENC, `SEVER_HWACCEL` override, `build_encode_flags` / `normalize_preset` helpers.
- [x] **Task 3.2: Integrate HW Acceleration into FFmpeg Core Service**
  - `FFmpegRunner` + `overlay_render_service._render_single_pass`; concat re-encode path.

### Phase 4: Native Audio Processing (PyAV Migration)

- [x] **Task 4.1: Eliminate Pydub Subprocess Overheads**
  - `audio_chunk_service` (decode, silence detection, WAV split) on PyAV + numpy.
- [x] **Task 4.2: Replace Subprocess Probing in `qc_service.py`**
  - `validate_audio`, `detect_silence`, `trim_silence` durations via PyAV.

## 4. Verification & Testing Protocol

1. **Unit & Integration Tests**:
   - `pytest sever/tests` — full backend suite (1150 passed after refactor).
   - New: `sever/tests/test_hwaccel.py`, `sever/tests/test_audio_native.py`, `sever/tests/test_scratch_dir.py`; updated `test_render_service.py` (encoder matrix), `test_ffmpeg_runner.py` (copy/fallback/verify), `test_config_architecture.py` (env surface).
2. **Known pre-existing failure (unrelated to refactor)**: `test_initialize_runtime_applies_startup_hygiene` fails with the current uncommitted WIP in `sever/startup/resume.py` / `sever/api/app.py` / `test_api_routes.py`; passes on clean HEAD and with the refactor-only tree.
3. **Benchmark Test Protocol**:
   - Process a sample 10-episode short film series before and after refactoring.
   - Record and compare:
     - Total render time (target: < 1 min per 10-min video)
     - Final concat duration (target: < 3 seconds)
     - Peak CPU % & GPU/iGPU %
     - Total Disk Write bytes (target: > 80% reduction)

*Document updated on 2026-08-05 for `sever_v2` project.*
