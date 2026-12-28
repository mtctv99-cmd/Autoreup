# 06 — Vòng 2: Thư Viện/Model Thay Thế Chạy Rust + Kết Quả Test So Sánh Local (2026-12-22)

> **Bối cảnh:** Tiếp nối `05-RUST-ECOSYSTEM-DEEP-DIVE.md` theo góp ý: tìm thêm model/thư viện khác chạy được bằng Rust cho Demucs, OCR/inpaint, FFmpeg/NVENC/CUDA; và **test thật + so sánh** cho STT và OCR/Telea.
> **Môi trường test local:** Windows 11, Python 3.11.0, PyTorch `2.11.0+cpu`, onnxruntime CPU, OpenCV `5.0.0`; Rust `1.93.0`; GPU GTX 1050 Ti 4GB **không dùng cho các test dưới đây** (torch/ort local chỉ có CPU). **Không đụng production 117.**
> **Thư mục test tạm:** `C:\Users\MaiThanhChu\AppData\Local\Temp\pgrust_media_poc` (script, model tải về, output JSON/ảnh).

---

## 1. STT — Test Rust `sherpa-onnx` vs Python FunASR (production model cache)

### 1.1 Cấu hình test

- **Baseline Python:** `funasr 1.4.30`; dùng đúng 3 model đã cache local (cùng model production):
  - SeACo Paraformer large `iic--speech_seaco_paraformer_large_asr_nat-zh-cn-16k-common-vocab8404-pytorch` (~990 MB)
  - FSMN-VAD `iic--speech_fsmn_vad_zh-cn-16k-common-pytorch`
  - CT-Transformer punc `iic--punc_ct-transformer_cn-en-common-vocab471067-large` (~1.1 GB)
  - `device=cpu`, `AutoModel(..., vad_model=..., punc_model=..., trust_remote_code=True, disable_update=True)`, `generate(sentence_timestamp=True, return_raw_text=True)`.
- **Rust:** crate chính thức `sherpa-onnx 2.0.4` (core C++), build Linux trong Docker `rust:1.93-bookworm`, CPU 4 threads:
  - SenseVoice int8 `csukuangfj/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17` (~239 MB)
  - Paraformer zh int8 `csukuangfj/sherpa-onnx-paraformer-zh-2024-03-09` (~227 MB)
  - CT-Transformer punc `csukuangfj/sherpa-onnx-punct-ct-transformer-zh-en-vocab272727-2024-04-12` (~294 MB)
  - Không chạy VAD trong test single-shot này (wav test ngắn, đã sạch).
- **Lưu ý công bằng:** model Rust nhỏ/int8 khác checkpoint với SeACo large Python; test đo khả năng tích hợp + tương đối, không phải so cùng model. Trên Windows local, link static prebuilt `sherpa-onnx-sys` bị lỗi unresolved MSVC `__std_*` → đã test trong Docker Linux; production Linux không gặp lỗi này.

### 1.2 Kết quả

WAV test lấy từ chính repo model/example công khai: `sv_zh.wav`, `sv_en.wav`, `pf_0.wav`, `pf_2_zh_en.wav`, `funasr_example.wav`.

| WAV | Python FunASR (CPU) | Rust SenseVoice int8 (4 threads) | Rust Paraformer int8 (4 threads) |
|---|---|---|---|
| `sv_zh.wav` (5.59s) | **875 ms**, 13 token timestamps; text `开放时间早上九点至下午五点。` | 105 ms, 14 timestamps; `开饭时间早上9点至下午5点。` (normalized sim 0.769) | 83 ms, **timestamps rỗng**; `开放时间早上九点至下午五点` (sim 1.000) |
| `sv_en.wav` (7.15s) | 422 ms, 15 ts; `The driver tiefton called for the boy and presented him with fifty pieces of gold.` | 106 ms, 20 ts; `The tribal chieftain called for the boy and presented him with 50 pieces of code.` (sim 0.812) | 84 ms, **0 ts**; `the dribt fved him gld for the boy and presented him that fifty pieces of gold` (sim 0.831) |
| `pf_0.wav` (5.61s) | 375 ms, 29 ts; `对我做了介绍啊，那么我想说的是呢，大家如果对我的研究感兴趣呢嗯。` | 96 ms, 31 ts; thiếu chữ cuối `嗯` (sim 0.982) | 76 ms, **0 ts**; `对我做了介绍啊那么我想说的是呢大家如果对我的研究感兴趣呢嗯` (sim 1.000) |
| `pf_2_zh_en.wav` (8.1s) | 516 ms, 14 ts; `Yesterday was星期一today is tuesday,明天是星期三。` | 136 ms, 23 ts; `yesterday was星期一，today is Tuesdayesday.明天是星期三。` (sim 0.933) | 91 ms, **0 ts**; `yesterday was 星期一 today is tuesday 明天是星期三` (sim 1.000) |
| `funasr_example.wav` (13.05s) | 703 ms, 65 ts; `正是因为存在绝对正义，...没有正义。` | 186 ms, 70 ts; **trùng 100%** normalized (sim 1.000) | 154 ms, **0 ts**; trùng 100% normalized (sim 1.000) |
| **Punc CT-Transformer** | đã tích hợp sẵn | SenseVoice tự có dấu câu | `add_punctuation` chạy đúng; load punc ~2.35 s; `yesterday was星期一today is tuesday，明天是星期三。` |

- **Load / khởi động:** Python `AutoModel` load cả 3 model **19.14 s** (CPU, lần đầu); Rust load từng recognizer **~1.8–2.6 s**; punc Rust load thêm ~2.35 s.
- **Inference (warm, CPU):** Python **375–875 ms**/wav; Rust SenseVoice **96–186 ms**; Rust Paraformer **76–154 ms** (~4–8× nhanh hơn trên các wav ngắn này; chưa tính VAD/segment cho audio dài).
- **Độ khớp text:** Paraformer Rust (không punc) khớp normalized 1.000 với Python SeACo+punc trên 4/5 wav tiếng Trung/Trung-Anh; kém trên wav tiếng Anh thuần (model zh). SenseVoice khớp 100% trên `funasr_example`, 0.982 `pf_0`, 0.933 mixed, nhưng khác ITN/digit và có lỗi từ trên tiếng Anh.

### 1.3 Phát hiện chặn quan trọng

1. **Paraformer qua sherpa-onnx trả `timestamps = []`** (rỗng) trên cả 5 wav, trong khi Python FunASR trả đủ timestamp từng token (13/15/29/14/65). Production `adapters_stt.py` phụ thuộc nặng vào `sentence_timestamp`/`token_timestamps` để tách segment 6s/42 ký tự.
2. **SenseVoice qua sherpa-onnx CÓ timestamps** (14/20/31/23/70) nhưng tokenization khác (subword/token dấu câu) → phải viết lại logic map `tokens` ↔ `timestamps` ↔ ký tự tiếng Trung/Anh; không thả thẳng vào logic cũ.
3. **VAD:** test chưa chạy VAD; sherpa-onnx có Silero/TEN-VAD, không thấy FSMN-VAD; pipeline cần VAD+segment tương đương FunASR FSMN-VAD (hoặc dùng `rlx-funasr`/`sensevoice-rs` cho FSMN-VAD).
4. **Model:** production dùng SeACo Paraformer large; sherpa dùng Paraformer zh 2024-03-09 int8 — cần chọn đúng checkpoint/export hoặc chấp nhận khác biệt chất lượng; tiếng Anh thuần cần model đa ngôn ngữ (SenseVoice/FunASR Nano) hoặc giữ Python.

### 1.4 Kết luận STT

- Rust `sherpa-onnx` **đủ nhanh và khả thi** cho inference + punctuation; text Paraformer trùng khớp rất tốt trên tiếng Trung.
- **Chưa thể thay Python ngay** vì thiếu token timestamps ở Paraformer và khác VAD/segment; cần:
  - Phương án A: dùng SenseVoice (có timestamps) + viết lại aligner token→char/segment, hoặc
  - Phương án B: Paraformer + forced alignment (`sherpa-onnx` có `forced_alignment_chinese.rs`) hoặc `rlx-funasr` FSMN-VAD + timestamp, hoặc
  - Phương án C: giữ Python FunASR cho STT, chỉ Rust hóa các stage HTTP/FFmpeg trước.
- Đề xuất canary: chạy song song Rust `sherpa-onnx` vs Python FunASR trên 100–500 chunk thật (có VAD), so text/timestamp/punc + đo VRAM/CPU trước khi cắt.

---

## 2. OCR + Telea — Test Rust `rusto-rs` vs Python RapidOCR & Rust `inpaint` vs `cv2.inpaint`

### 2.1 OCR

- **Baseline Python:** `rapidocr_onnxruntime` local (CPU; model mặc định đi kèm; init 593 ms).
- **Rust:** `rusto-rs 0.4.1` pure Rust (`rusto-nn`), model PP-OCRv6 `tiny` / `small` / `medium` (rten) tải từ `byrizki/rusto-models` (Apache-2.0 cho PP-OCRv6).
- **Ảnh test:** 5 ảnh thật `ec84_*.jpg` (1920×2160, nhiều dòng chữ Việt/Trung + watermark dạng contact sheet) và 3 frame review `out/frames-20261213-14/*_vi_0.jpg` (480×270/360, watermark nhỏ).

| Nhóm ảnh / engine | Init | Số dòng tổng | Tổng thời gian | Ghi chú |
|---|---:|---:|---:|---|
| Python RapidOCR | 593 ms | 106 | **64.0 s** (3–16.6 s/ảnh lớn; 3.1–3.8 s/frame nhỏ) | Phát hiện cả watermark siêu nhỏ `MTC/H72` trên frame 480px |
| RustO PP-OCRv6 **tiny** | 13 ms | 131 | **5.08 s** (0.27–0.95 s/ảnh) | Nhanh ~12×; miss 1 frame 480px có chữ nhỏ (`3138f62d`); chữ Việt sai dấu nhiều |
| RustO PP-OCRv6 **small** | 51 ms | 153 | **10.7 s** (0.48–2.1 s/ảnh) | Nhanh ~6×; bắt được frame 480px (1–3 dòng); điểm tin cậy TB 0.897 (cao nhất); cân bằng tốt nhất |
| RustO PP-OCRv6 **medium** | 162 ms | 148 | **72.7 s** (3.6–13.3 s/ảnh) | Không nhanh hơn Python; accuracy không rõ hơn small trên ảnh stylized; chưa đáng thay |

- **Chất lượng chữ:** cả Python và Rust đều đọc sai khá nhiều trên font comic/stylized + chữ nhỏ trong contact sheet; so sánh text trực tiếp bị lệch do model/thứ tự dòng. RustO **small** điểm tin cậy cao, bắt watermark nhỏ tốt hơn tiny; với tiếng Việt có dấu vẫn cần test thêm ảnh phụ đề thật (nguồn 1920×1080) trước khi kết luận độ chính xác.
- **Model khác:** Python RapidOCR mặc định không cùng model PP-OCRv6; muốn so model-parity phải chạy Python với đúng PP-OCRv6 ONNX. Kết quả trên là so **engine/khả dụng thực tế**.

**Kết luận OCR:** RustO pure Rust **khả thi và nhanh hơn rõ rệt** ở tier tiny/small; khuyến nghị PoC `ppocrv6-small` (hoặc thử `ocr-rs` MNN nếu cần accuracy cao hơn) và tự đánh giá trên bộ frame phụ đề thật; cần thêm test crop ROI watermark thay vì full ảnh contact sheet.

### 2.2 Telea Inpainting

- **Test:** ảnh 960×540 lấy từ frame thật + texture, chồng chữ `XIN CHAO VIET NAM 2026` (trắng, viền đen 4px), mask = diff glyph + dilate 5×5 × 2 (26,024 pixel mask), radius 4 — mô phỏng `_bright_glyph_mask` + `cv2.inpaint(..., 4, INPAINT_TELEA)`.
- **Kết quả:**

| Metric | OpenCV `cv2.inpaint` Telea | Rust crate `inpaint::telea_inpaint` |
|---|---:|---:|
| Thời gian (CPU, 960×540) | **15.0 ms** | 20.1 ms (~1.34× chậm hơn) |
| PSNR vs ảnh sạch | **28.780 dB** | 28.658 dB (chênh 0.122 dB) |
| MAE vs ảnh sạch | **1.431** | 1.463 |
| Khác biệt hai output | — | PSNR 41.43 dB; MAE 0.274; max abs diff 108 (chủ yếu sát biên mask) |

- Ảnh so sánh trực quan (`inpaint_compare.png`) cho thấy chất lượng gần như tương đương; không thấy lỗi hình ảnh lớn.
- **Lưu ý:** `inpaint` crate 0.1.7 pure Rust (`telea_inpaint`), ít adoption (7k tải); feature `image` của crate bị lỗi compile do xung đột ndarray (`image-ndarray` dùng ndarray 0.17 vs crate 0.16) → dùng trực tiếp `ndarray` như PoC. Cần test thêm nhiều mask glyph thật (chữ Trung, viền mỏng, nền phức tạp) và batch video.

**Kết luận Telea:** Rust crate `inpaint` **thay được Telea** với chất lượng gần tương đương OpenCV, chậm hơn ~34% single-thread trên CPU (có thể song song hóa ROI theo frame/chunk); cần port thêm logic tạo `_bright_glyph_mask` (OpenCV morphology/threshold/contour) — phần khó nhất vẫn là mask/vision, không phải Telea.

---

## 3. Thư Viện/Model Khác Chạy Được Bằng Rust Cho Tách Nhạc (Demucs Alternatives)

### 3.1 Các crate Rust mới

| Crate / repo | Mô hình / kiến trúc | Runtime | Adoption / trạng thái | License / lưu ý |
|---|---|---|---|---|
| [`stem-splitter-core`](https://crates.io/crates/stem-splitter-core) / `gentij/stem-splitter-core` | HTDemucs (4-stem), ONNX `htdemucs_ort_v1` | Rust + ONNX Runtime (`ort`); auto provider CUDA → oneDNN → XNNPACK → CPU | 27★, **4.2k tải** (1.9k recent), cập nhật 2026-12 | MIT/Apache code; weights Meta research-only; Charon đo SDR thấp hơn PyTorch ~0.2–0.3 dB |
| [`charon-audio`](https://crates.io/crates/charon-audio) | HTDemucs 4-stem + TIGER-DnR music branch | Rust + `ort` + STFT/iSTFT `realfft`; CPU/CoreML; **CUDA chưa hỗ trợ** | 18★, 547 tải, 2026-09 | Code MIT/Apache; parity PyTorch tới 1.2e-4; benchmark chi tiết MUSDB18; macOS CoreML focus |
| [`candle-roformer`](https://crates.io/crates/candle-roformer) | **MelBandRoformer, Unwa, BS-RoFormer/HyperACE, MDX-Net ONNX, VR Arch, HTDemucs, Whisper** | Pure Rust + Candle; CPU (chậm ~1/4 real-time cho MelBand 384/6); feature CUDA/Metal compile, mới test 1 host/family | 0★, 101 tải, cập nhật 2026-12 | MIT code; **không tải weights** — người dùng tự cung cấp checkpoint; nhiều family chưa verify thực tế; API giống `audio-separator` |
| [`uvr-core`](https://crates.io/crates/uvr-core) / [`uvr-roformer`](https://crates.io/crates/uvr-roformer) / `IronHpc/UVR-rs` | **BS-RoFormer 1296**, VR 5-HP/6-HP karaoke, DeEcho/DeReverb | Pure Rust CPU; đọc trực tiếp `.pth`/`.ckpt` | 5★, 254 + 38 tải, 2026-09 | License **MITNC-1.0 (non-commercial?)**; CPU RTF ~2 (~3× Python reference theo README); auto chains chưa xong; cần kiểm tra license trước khi dùng thương mại |
| [`hexastem`](https://crates.io/crates/hexastem) / `apilot/hexastem` | **BS-RoFormer 6-stem** | Rust + ONNX Runtime, CUDA + CPU fallback | 0★, 12 tải, 2026-10 | Apache-2.0; batch SMB/TUI; rất mới |
| `rlx-roformer-sep` / `rlx-demucs` trong `MIT-RLX/rlx-models` | BS-RoFormer / Mel-Band-RoFormer; HTDemucs | Pure Rust RLX; CPU | Chưa publish crates.io (404); repo 41★, 2026 | Rất thí nghiệm |
| `sherpa-onnx` source separation | **Spleeter, UVR** (không phải Demucs) | C++ core + bindings; docs chỉ thấy Python example | 16.8k★ nhưng không có example Rust cho source separation | Không ưu tiên nếu muốn Rust thuần API |

- **ONNX exports trên Hugging Face:** có BS-RoFormer/MelBand/MDX/Spleeter/Open-Unmix ONNX cộng đồng (`bdsqlsz/mel_band_roformer_karaoke_aufr33-ONNX`, `silverdaw/mel-band-roformer-vocals-onnx`, `xycld/BS-RoFormer-ONNX`, `aaatmy/uvr-mdx-net-onnx`, `MixDirective/open-unmix-umxhq-*-onnx`, ...) nhưng hầu hết 0–vài chục lượt tải, license không đồng nhất; cần tự export/validate pipeline (STFT/segment/overlap-add).
- **Gợi ý mô hình cho Reup:** Reup chỉ cần `vocals` + `no_vocals` (2 stem) → có thể thử **BS-RoFormer / MelBandRoformer vocal 2-stem** (chất lượng vocal SDR thường cao, nhưng nặng GPU hơn) hoặc **HTDemucs** qua `stem-splitter-core`/`charon-audio` (ít thay đổi output/ hành vi, dễ rollback). `candle-roformer` là crate duy nhất gom nhiều family (Demucs + RoFormer + MDX + VR) nhưng mới 0★/101 tải; `UVR-rs` license cần kiểm tra.

### 3.2 Đề xuất test Demucs alternatives (chưa chạy local do model nặng/không GPU phù hợp)

1. Trên staging/GPU (RTX 3080/3060 Ti hoặc máy có CUDA), benchmark `stem-splitter-core` (htdemucs ONNX CUDA) và `charon-audio` (CPU; CoreML nếu có Mac) so với Python Demucs:
   - Chất lượng: SDR/nghe thử trên 20–50 clip ngắn thật (thoại + nhạc nền), đặc biệt `vocals` dùng cho `original_vocals`; kiểm tra tổng `vocals + no_vocals` khớp input (Reup dùng cả hai stem — khác biệt phase/residual quan trọng).
   - Tài nguyên: VRAM, thời gian/chunk, NaN/Inf, khả năng chạy song song với NVENC/TTS.
2. Nếu muốn thử model khác: `candle-roformer` (MelBandRoformer / BS-RoFormer) hoặc `UVR-rs` (BS-RoFormer 1296, 5-HP) — so tốc độ/VRAM/SDR và **license weights** trước; 2-stem residual đảm bảo `vocals + instrumental = input` nếu cấu hình exact residual.
3. Không thay Python Demucs production cho đến khi vượt quality gate + license rõ ràng.

---

## 4. FFmpeg / NVENC / CUDA / cuDNN — Repo/Thư Viện/Cách Mới

### 4.1 Thư viện mới đáng chú ý (crates.io, 2026-12)

| Nhu cầu | Crate / repo | Tín hiệu | Ghi chú |
|---|---|---|---|
| Gọi FFmpeg CLI/lib | `ffmpeg-next` 9.1.0, `ffmpeg-sidecar` 2.7.1 | 10.2M / 2.6M tải | Vẫn dùng FFmpeg native; wrapper Rust |
| NVIDIA Video Codec SDK (encode/decode) | `nvidia-video-codec-sdk` 0.4.0 (26k tải), **`shiguredo_nvcodec` 2026.3.0** (11.7k), `kodecs-nvenc` 0.5.0 (9.2k), `rusty_nvenc` 0.7.0 (750), `singe-nvdec` 0.1.0 (51) | Nhiều crate mới/đang cập nhật 2026 | Vẫn gọi NVIDIA driver/SDK; có thể dùng encode trực tiếp không qua FFmpeg nếu cần, nhưng filters/subtitle/overlay/compositing sẽ phải làm bằng CUDA/Vulkan/custom |
| CUDA | `cudarc` 0.19.10 (~14.5M tải), `cudnn` 1.3.1 (52k), `baracuda`, `cuda-oxide` (NVlabs, HN 2026-05) | Hệ sinh thái bindings/kernel Rust đang lớn | `cuda-oxide`/Rust-CUDA cho phép viết CUDA kernel bằng Rust; vẫn cần CUDA toolkit/driver; `speakrs` chứng minh có thể nhanh hơn ONNX/Python nhưng là dự án chuyên biệt |
| TensorRT | `tensorrt` 0.1.0 (3k), `trtx` 0.11 (TensorRT-RTX, README ghi **experimental, not for production**) | Chưa chín | ONNX Runtime CUDA EP (`ort`) là đường ổn định hơn |
| Vulkan Video (cross-vendor GPU encode/decode) | `gpu-video-azul` 0.4.0 (23.9k tải), `pixelforge` 0.16 (1.8k), `vulkan_video` 0.1.0 (1.5k), `oxideav-vulkan-video` 0.0.3, `vacc` 0.1.2 | Xu hướng mới, nhiều crate nhỏ | Chưa chín bằng NVENC/FFmpeg; hữu ích nếu muốn tránh CUDA/NVIDIA hoặc encode cross-vendor; hardware/driver support hẹp |
| Codec thuần Rust | `rav1e` 0.8.1 (73.7M tải — AV1 software), `openh264` 0.9.10 (3.4M), `rusty_av1e`, `zenav1-svt` | `rav1e` chín nhưng CPU AV1 encode | Không thay NVENC H.264/HEVC; upload platforms cần H.264/HEVC; AV1 chưa phù hợp pipeline hiện tại |
| FFmpeg alternative thuần Rust | `OxiMedia` (HN 2026-03, v0.1.0, 92 crate, 1.36M dòng, 1 commit, **không H.264/H.265/AAC** do patent), `IronAV` (`ironav-core/codec/hwaccel`, mới ~0.2.0), `Geneva` (Rust CLI nhưng vẫn dùng libav) | Chưa dùng được production | Giữ FFmpeg; theo dõi nhưng không đưa vào đường tới hạn |

### 4.2 Cách mới khả thi (đề xuất)

1. **Không thay FFmpeg/NVENC/CUDA/cuDNN trong đại tu này.** Giữ FFmpeg CLI + NVENC + GPU Governor hiện tại; Rust worker điều phối bằng `tokio::process`/`ffmpeg-sidecar`.
2. Nếu muốn giảm overhead FFmpeg cho encode thuần: viết module Rust dùng `shiguredo_nvcodec`/`kodecs-nvenc` cho encode H.264/HEVC trực tiếp từ frame raw/CUDA surface — chỉ đáng làm sau khi đo bottleneck; filter graph (overlay, subtitles, boxblur, ducking, concat) vẫn nên để FFmpeg hoặc port phức tạp.
3. **Vulkan Video** (`gpu-video-azul`/`pixelforge`) là hướng mới cross-vendor đáng theo dõi trong 6–12 tháng, chưa thay NVENC production.
4. **CUDA kernel Rust** (`cuda-oxide`/`cudarc`): chỉ dùng cho kernel cụ thể nếu profiling cho thấy bottleneck (như trường hợp `speakrs`); không port toàn bộ FFmpeg.
5. Model/ORT: tiếp tục dùng `ort` (ONNX Runtime) + CUDA EP / `candle`/`burn` nếu cần; chấp nhận native libs CUDA/cuDNN/NVENC.

---

## 5. Cập Nhật Khuyến Nghị Cuối

- **STT:** Rust `sherpa-onnx` đã đủ nhanh, text Paraformer trùng tốt; nhưng **chưa thể cắt Python FunASR** cho đến khi giải quyết token timestamps (Paraformer sherpa rỗng), VAD FSMN/segment alignment và model khác biệt cho tiếng Anh. Đề xuất: canary song song; nghiên cứu SenseVoice timestamps hoặc forced alignment; giữ Python baseline.
- **OCR + Telea:** RustO `ppocrv6-small` + crate `inpaint` là combo pure Rust khả thi, nhanh hơn Python RapidOCR (~6× trên ảnh test) và Telea gần tương đương OpenCV; cần test thêm ảnh phụ đề 1080p thật + port `_bright_glyph_mask`.
- **Tách nhạc:** có nhiều lựa chọn Rust hơn dự kiến (`stem-splitter-core`, `charon-audio`, `candle-roformer`, `UVR-rs`, `hexastem`, `rlx-models`); `stem-splitter-core` có adoption tốt nhất (4.2k tải) và CUDA; `candle-roformer` hỗ trợ nhiều family nhưng rất mới (0★); cần benchmark trên GPU 117 + kiểm tra license weights (Meta research-only; UVR MITNC).
- **FFmpeg/NVENC/CUDA:** giữ native stack; không có giải pháp pure Rust thay thế đủ chín; các crate mới (`shiguredo_nvcodec`, `kodecs-nvenc`, `cuda-oxide`, Vulkan Video) chỉ dùng cho module chuyên biệt sau profiling.
- Chưa đụng production 117; toàn bộ kết quả/test nằm ở temp và tài liệu này.
