# Autoreup V2 — Rust AI Engines Implementation & Benchmark Evidence (2026-12-23)

> Environment: Local Windows 11 + WSL2 (`NVIDIA GeForce GTX 1050 Ti` SM 6.1, PyTorch `2.15+cu132` incompatible w/ SM < 7.5 so all benchmarks executed fairly on **CPU** inside Linux Docker `rust:1.93-trixie` / `rust:1.93-bookworm` and WSL2). **Production `192.168.1.117` untouched.**

## 1. Architecture Implemented

- **Core workspace crate (`crates/ai_engines/`, offline-locked, zero C++ deps):**
  - `src/stt.rs`: Silero-VAD padding (`pad_vad_segments`, default `300ms`) + Paraformer `us_cif_peak` token/timestamp aligner (`@@` BPE merge, punctuation attachment, `6s / 42 char` segmentation, monotonic validation).
  - `src/vision.rs`: Pure-Rust `_bright_glyph_mask` (gray > 195, 25×5 rect blackhat > 30, 5×5 ellipse dilations), temporal static-overlay detector (std + Sobel edge energy, top 22% / bottom 25% bands), vertical-band temporal OCR voter.
  - `src/inpaint.rs`: LaMa `512×512` ROI crop/composite planner + Telea/LaMa backend selector + PSNR/MAE metric helpers.
  - `src/separation.rs`: Model presets (`StemSplitterHtDemucs`, `CharonHtDemucs`, `CharonTigerDnr`, `MelBandRoFormerOnnx`, `ScNetOnnx`), 4→2 stem fold, NaN/Inf rejection, residual conservation & license policy gate.
  - Wired into `crates/media/src/worker/audio_ai.rs` so `pgrust_worker` accepts both FunASR JSON (`segments`) and `sherpa-onnx` Paraformer JSON (`tokens` + `timestamps` + `punct_text`).
- **Isolated per-stage Linux native binaries (`crates/ai_engines_linux/`, kept outside workspace `members` so incompatible `ort` RC pins never conflict and Windows/offline P0 gate stays clean):**
  - `stt_sherpa_bin` (`sherpa-onnx 2.0.4`)
  - `ocr_rapid_bin` (`rapidocr-core 0.3.1` [`ort =rc.15`] + `inpaint 0.1.7`)
  - `inpaint_lama_bin` (`ort =2.0.0-rc.15`, `Carve/LaMa-ONNX` FP32/CUDA 512×512 ROI)
  - `sep_charon_bin` (`charon-audio 0.1.2` [`ort =rc.13`], HTDemucs / TIGER-DnR)
  - `sep_stem_bin` (`stem-splitter-core 1.3.0` [`ort =rc.11`], HTDemucs CUDA auto)

## 2. Measured CPU Benchmarks

### STT (ModelScope SeACo-Paraformer-large / `sherpa-onnx` Paraformer `2023-09-14`)
- Python `funasr 1.4.27`: `concat_vad.wav` (45.51s) `1,590.8 ms`, ~1.5 GB RAM; `sv_zh.wav` `246.5 ms`.
- Rust `rlx-funasr 0.2.11` (pure Rust, GPL-3.0): `sv_zh.wav` cold `29.56 s` / warm `19.45 s`, **4.46–9.08 GB RAM** — rejected.
- Rust `sherpa-onnx 2.0.4` (`paraformer-zh-2023-09-14` int8 w/ `us_cif_peak`): `sv_zh.wav` `86.1 ms` (13/13 ts, mean drift `31.5 ms`, max `50 ms`); `pf_0.wav` `86.9 ms` (29/29 ts); `pf_2_zh_en.wav` `101.6 ms` (18/18 ts); `funasr_example.wav` `160.9 ms` (65/65 ts). With Silero-VAD on `concat_vad.wav`: `96.5 + 547.2 = 643.7 ms` (~2.5× faster than Python CPU, ~470 MB RAM).

### OCR (8 real frames from `Autoreup/out/frames-20261213-14/`)
| Engine | Init | Total 8 imgs | Lines | Peak RSS |
|---|---:|---:|---:|---:|
| Python `RapidOCR` (PP-OCRv4) | 991.7 ms | 12.11 s | 33 | ~400 MB |
| `ocrblaze 0.6.0` (`tile=0` / `tile=384`, PP-OCRv5) | 277.5 / 281.2 ms | 0.96 s / 1.02 s | 28 | 128 / 107 MB |
| `pure-onnx-ocr 0.3.2` (tract, PP-OCRv5) | 236.9 ms | 1.69 s | 20 | 230 MB |
| `ocr-rs 2.4.1` (MNN, PP-OCRv5) | 243.1 ms | 1.72 s | 29 | 330 MB |
| `rapidocr-core 0.3.1` (`ppocrv6-tiny`) | 162.8 ms | **3.06 s** | 31 | **102 MB** |
| `rapidocr-core 0.3.1` (`ppocrv6-small`) | 500.8 ms | 12.38 s | **36** | 136 MB |
| `rapidocr-core 0.3.1` (`ppocrv5-ch-mobile`) | 575.2 ms | 10.39 s | 34 | 216 MB |

### Inpainting (960×540 subtitle overlay w/ black stroke)
- OpenCV Telea (r=4): 15–67 ms CPU, PSNR mask `15.787 dB`, MAE `28.504`.
- Rust `inpaint::telea_inpaint` 0.1.7 (r=4): `24.7 ms` CPU, PSNR mask `15.665 dB`, MAE `29.136`.
- `Carve/LaMa-ONNX` (`lama_fp32.onnx`, 512×512 ROI): `5,138.6 ms` CPU, PSNR mask **`17.178 dB` (+1.4 dB)**, MAE **`24.805` (-13%)**. Requires GPU (`ort` CUDA/TensorRT).

### Vocal Separation (12s stereo mix, real Chinese speech + accompaniment, `mir_eval`)
| Engine | Load | Infer 12s | RTF | Vocals SDR | Music SDR | Max Residual | Peak RSS |
|---|---:|---:|---:|---:|---:|---:|---:|
| Python `demucs` `htdemucs` | 8.41 s | 66.49 s | 5.541 | 13.53 dB | 24.74 dB | 0.024 | 1,547 MB |
| Python `demucs` `htdemucs_ft` | 57.29 s | 256.43 s | 21.369 | 14.40 dB | 23.52 dB | 0.077 | 1,880 MB |
| `charon-audio 0.1.2` (`htdemucs.onnx`) | 13.54 s | **4.80 s** | **0.400** | **13.48 dB** | 24.31 dB | **0.027** | **1,318 MB** |
| `stem-splitter-core 1.3.0` (`htdemucs_ort_v1`) | 14.86 s | 6.39 s | 0.532 | 13.17 dB | 24.31 dB | 0.062 | 4,766 MB |

## 3. Core Workspace Verification After Implementation
- `cargo fmt --check`: clean.
- `cargo clippy --workspace --all-targets --offline --locked -- -D warnings`: 0 warnings.
- `python -I -B scripts/verify_local_p0.py` (offline Linux Docker, PG 16): **PASS in 76.41 s** (`Rust workspace: passed=87 failed=0 ignored=0`, `pg_tests: passed=30`, `Python SDK: tests=5`).

## 4. Linux Native Stage Binaries Smoke Tests (`rust:1.93-trixie`, `--release`, CPU)
| Binary | Crate Pin | Build | Smoke Test Input | Result |
|---|---|---|---|---|
| `stt_sherpa_bin` | `sherpa-onnx 2.0.4` | 26.76 s | `concat_vad.wav` (45,507 ms) + Silero-VAD + Paraformer int8 + CT-Transformer | **PASS** — `n_segments: 12`, aligned ZH/EN text w/ punctuation & monotonic timestamps |
| `ocr_rapid_bin` | `rapidocr-core 0.3.1` (`ort =rc.15`) + `inpaint 0.1.7` | 60 s | `inpaint_overlay.png` + `inpaint_mask.png` | **PASS** — OCR (`ppocrv6-tiny`) detected `"MTC"` (0.825), `"C"` (0.566), `"XIN CHAO VIET NAM2026"` (0.974); Telea wrote `/tmp/out_telea.png` (805 KB) |
| `inpaint_lama_bin` | `ort =2.0.0-rc.15` (`Carve/LaMa-ONNX`) | 33.40 s | `lama_fp32.onnx` + `inpaint_overlay.png` + `inpaint_mask.png` | **PASS** — `infer_ms: 1328.1`, `roi: {x0:108, y0:9, width:512, height:512}`, wrote `/tmp/out_lama.png` (824 KB) |
| `sep_charon_bin` | `charon-audio 0.1.2` (`ort =rc.13`) | 47.77 s | `mix_12s.wav` (`htdemucs.onnx`) | **PASS** — `load_s: 19.58`, `infer_s: 11.46`, 4 stems (`bass/drums/other/vocals.wav`, 4.1 MB each) |
| `sep_stem_bin` | `stem-splitter-core 1.3.0` (`ort =rc.11`) | 44.53 s | `mix_12s.wav` (`htdemucs_ort_v1`) | **PASS** — `load_s: 16.9`, `infer_s: 5.44`, 4 stems (`mix_12s_*.wav`, 2.1 MB each) |

> Note: `stt_sherpa_bin` removed a single `unused_mut` warning on `vad` after the 26.76 s build; runtime logic unchanged.

