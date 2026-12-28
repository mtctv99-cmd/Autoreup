# 07 — Vòng 3: STT Timestamps + VAD, ONNX Nhẹ/Nhanh, OCR Tiny + AI, OpenCV Mask/Telea (2026-12-22)

> **Bối cảnh:** Tiếp nối `06-RUST-ALTERNATIVES-AND-POC-20261222.md`, phân tích sâu các điểm người dùng yêu cầu: tiếp tục STT (timestamp + VAD), xác nhận ONNX có nhẹ/nhanh hơn không, đánh giá OCR `tiny` khi còn stage AI, và OpenCV có thay được / tối ưu được không.
> **Môi trường:** local Windows 11, CPU-only (`funasr 1.4.30`, PyTorch CPU, OpenCV 5.0.0, Rust 1.93.0, crate `sherpa-onnx 2.0.4` build Linux Docker). **Không chạm production 117.** Test artifacts nằm ở `C:\Users\MaiThanhChu\AppData\Local\Temp\pgrust_media_poc`.

---

## 1. STT — Timestamp Alignment & VAD Parity

### 1.1 Timestamp của Rust SenseVoice so với Python FunASR (SeACo large)

Cùng 5 WAV test ở doc 06. Map ký tự (bỏ dấu câu/khoảng trắng) giữa output FunASR và SenseVoice, so **thời điểm bắt đầu token** (SenseVoice trong sherpa trả 1 mốc thời gian/token; FunASR trả cặp `[start_ms, end_ms]`):

| WAV | Ký tự khớp | Abs diff trung bình | Median | p90 | Max | Ghi chú |
|---|---:|---:|---:|---:|---:|---|
| `funasr_example.wav` | 65 / 65 | 40.2 ms | 10 ms | 70 ms | 150 ms | Văn bản trùng 100%, tiếng Trung thuần |
| `sv_zh.wav` | 10 / 13 | 34.0 ms | 30 ms | 70 ms | 70 ms | Có lỗi nhận dạng `开放`→`开饭`, `九/五`→`9/5` |
| `pf_0.wav` | 28 / 29 | 31.4 ms | 20 ms | 60 ms | 100 ms | Thiếu chữ `嗯` cuối |
| `sv_en.wav` | 54 / 67 | 70.4 ms | 40 ms | 160 ms | 420 ms | Sentence English bị lệch đầu câu (~-160 ms) |
| `pf_2_zh_en.wav` | 35 / 35 | 132.3 ms | 50 ms | 370 ms | 490 ms | Mixed zh-en lệch do token/subword khác |
| **Tổng** | **192** | **63.9 ms** | **30 ms** | **100 ms** | **490 ms** | **89.1% ≤100 ms; 94.8% ≤200 ms** |

**Kết luận timestamp:** với câu tiếng Trung thuần, timestamp SenseVoice đủ tốt để tách segment (median 10–30 ms, p90 ≤70 ms). Với câu English/mixed, sai lệch tăng (p90 160–370 ms, max 490 ms) vì tokenization subword khác và text khác; cần adapter riêng và test thực tế.

**Mô phỏng trực tiếp logic tách segment production** (`_segments_from_token_timestamps`: tách khi dấu câu, gap >250 ms, elapsed >6 s, hoặc ≥42 ký tự):

- `funasr_example.wav`: FunASR tách **5 group**, SenseVoice tách **5 group** cùng nội dung; biên lệch ~50–150 ms (ví dụ group 1: FA 410–2230 ms vs SV 360–2160 ms). Khớp tốt.
- `pf_0.wav`: FunASR **3 group**, SenseVoice **3 group** cùng dấu câu; biên lệch ~100–200 ms (FA 340–1560 vs SV 240–1440). Khớp tốt.
- `sv_zh.wav`: FunASR tách **2 group** (`...九点至` | `下午五点。`) do gap `点`→`至` 360 ms; SenseVoice **1 group** (`开饭时间早上9点至下午5点。`, 720–5520 ms). Nguyên nhân: SenseVoice chỉ trả **start timestamp**, không có end timestamp; nếu lấy end = start token kế tiếp thì mọi gap = 0 nên rule gap >250 ms không bao giờ kích hoạt. Đây là **chi tiết cần sửa trong adapter** (ước lượng end hoặc so start-to-start / dùng VAD), không phải lỗi model. Dù không tách, group 13 ký tự/4.8 s vẫn nằm trong giới hạn 6 s/42 ký tự nên không nghiêm trọng.
- Lưu ý production hiện chỉ tách theo token timestamp khi `len(timestamps) == len(speech_chars)`; với câu English/mixed, FunASR trả timestamp theo **word** (15 timestamp vs 67 ký tự) nên thực tế production fallback về sentence-level segment. SenseVoice cũng cần map lại `token ↔ char` (subword) nếu muốn dùng timestamp cho English/mixed.

### 1.2 VAD: FSMN-VAD (Python) vs Silero VAD (Rust sherpa-onnx)

Tạo file test 45.5075 s bằng cách ghép 5 WAV test + 1.2 s im lặng giữa các câu. Production truyền `max_single_segment_time=15000`, `vad_tail_silence=250`.

| Engine | Load | Thời gian chạy 45.5 s | Số segment | Segment (ms) |
|---|---:|---:|---:|---|
| FunASR FSMN-VAD (Python, 4 MB) | ~0.11 s | RTF 0.003 (~0.14 s) | 5 | `[420,5450] [7600,13520] [15170,20400] [22010,29910] [31390,44370]` |
| Rust Silero VAD `sherpa-onnx 2.0.4` mặc định (threshold 0.5, min_silence 0.25, max_speech 20) | 0.048–0.058 s | ~95–111 ms | 15 | Tách nhỏ do ngắt ở các khoảng lặng ngắn trong câu |
| Rust Silero VAD tuned (threshold 0.5, min_silence 0.8, min_speech 0.25, max_speech 15) | 0.056 s | 96 ms | 6 | `[742,5120] [7878,13344] [15462,20096] [22342,29600] [31686,35552] [36870,44128]` |

**Nhận xét VAD:**
- Silero VAD Rust rất nhẹ (model 0.63 MB, load <60 ms, nhanh ngang FSMN trên CPU) và chạy ổn định khi feed từng chunk 512 samples + pop segment.
- Với tham số tune gần FSMN (`min_silence=0.8`, `max_speech=15`), Silero cho 6 segment thay vì 5: biên cắt sớm hơn FSMN ~0.3–0.5 s ở đầu/cuối từng câu, và tách câu dài 13 s ở khoảng lặng nội bộ ~1.3 s (Silero tách `[31686,35552]` + `[36870,44128]`; FSMN giữ nguyên `[31390,44370]`). Cần canary/tune threshold/min_silence hoặc chấp nhận khác biệt vì stage cleanup phía sau có `_clean_segments_with_audio` và split theo timestamp.
- `sherpa-onnx 2.0.4` Rust chỉ expose **Silero** và **TEN-VAD**, không có FSMN-VAD; bản C++ master mới thêm FireRedVAD nhưng crate Rust 2.0.4 chưa có field này. `rlx-funasr` (69 download) có nhắc FSMN-VAD nhưng rất thí nghiệm, chưa nên dựa vào.

### 1.3 Hướng gỡ blocker Paraformer timestamps bằng export SeACo

Đã kiểm tra source thực tế:
- `sherpa-onnx/csrc/offline-paraformer-greedy-search-decoder.cc`: nếu model có output `us_cif_peak` (shape `[N, T]`, peak > 1-1e-4) thì sherpa tự sinh timestamp cho từng token, scale `10 ms * 6 / 3` (CIF upsample 3×, LFR window 6); `OfflineParaformerModel::Forward` chỉ truyền **2 input** (`speech`, `speech_lengths`) và lấy toàn bộ output names theo thứ tự model.
- `funasr/models/seaco_paraformer/export_meta.py`: export mặc định của SeACo có **3 input** `speech, speech_lengths, bias_embed` và **4 output** `logits, token_num, us_alphas, us_cif_peak`. Sherpa không có `bias_embed` → không load trực tiếp được.
- `funasr/models/seaco_paraformer/model.py`: khi không truyền hotword (`hw_list is None`) — đúng trường hợp production hiện không dùng hotword — nhánh SeACo decode trả thẳng `decoder_pred` từ decoder gốc, **không dùng nhánh `bias_embed`/`seaco_decoder`**.
- `seaco_paraformer/export_meta.py` đã có sẵn `export_backbone_forward` với `predictor.get_upsample_timestmap(...)` trả `us_alphas, us_cif_peak`.

**Đề xuất PoC kế tiếp (chưa chạy):** sửa tạm export script (không sửa production) để bỏ input `bias_embed` và bỏ nhánh SeACo hotword khi export backbone, giữ 4 output `logits, token_num, us_alphas, us_cif_peak`; ghi metadata ONNX `vocab_size/lfr_window_size/lfr_window_shift/neg_mean/inv_stddev` theo config FunASR; export tokens.txt từ tokenizer của model; chạy thử bằng Rust `sherpa-onnx` và so timestamp/text với FunASR gốc. Nếu thành công sẽ giải quyết cả hai vấn đề model SeACo + timestamp mà không cần `bias_embed`. Cần kiểm tra thêm vocab id (`NOBIAS=8377`), token list và chất lượng int8/fp32.

### 1.4 Kết luận STT vòng 3

- **Có thể làm tiếp bằng Rust:** `sherpa-onnx` nhanh, nhẹ; SenseVoice timestamp đủ tốt cho tiếng Trung (median 10–30 ms), Silero VAD nhanh/tiny tương đương tốc độ FSMN.
- **Còn 3 việc bắt buộc trước khi cắt Python:** (1) export SeACo 4-output không `bias_embed` hoặc chấp nhận SenseVoice + adapter char/token/end-time, (2) adapter tách segment dùng start timestamp + gap logic mới, (3) canary VAD Silero vs FSMN trên 50–100 chunk thật (biên lệch 300–500 ms, câu dài bị tách khác) + kiểm tra tiếng Anh/mixed. Giữ Python FunASR làm baseline/canary.

---

## 2. ONNX Nhẹ & Nhanh Hơn Không?

**Trả lời ngắn:** Trong test local CPU, **đúng là nhẹ hơn và nhanh hơn rõ rệt**, nhưng cần hiểu rõ caveat vì test so checkpoint khác (ONNX int8 nhỏ vs PyTorch SeACo large) và chỉ đo CPU.

| Hạng mục | Python FunASR (PyTorch CPU, SeACo large + FSMN-VAD + punc large) | Rust `sherpa-onnx` (ONNX int8, SenseVoice/Paraformer zh + punc) |
|---|---|---|
| Dung lượng model trên đĩa | ~999 MB + ~1,187 MB punc + 4 MB VAD ≈ **2.19 GB** | SenseVoice 239 MB + punc 294 MB ≈ **533 MB**; Paraformer int8 227 MB + punc 294 MB ≈ **521 MB**; VAD 0.63 MB |
| RAM sau khi load (RSS đo thực tế) | **3,516 MB** | SenseVoice **~450 MB**; Paraformer int8 **~321 MB** (chưa gồm punc ~+300 MB nếu load kèm) |
| Thời gian load | **19.14 s** | recognizer **1.8–2.7 s**; punc **2.35 s**; VAD **0.05–0.11 s** |
| Inference warm/WAV ngắn | **375–875 ms** | SenseVoice **96–186 ms**; Paraformer **76–154 ms** (nhanh hơn ~4–8×) |
| RTF (CPU 4 threads) | — | **0.013–0.024** |

**Caveat quan trọng:**
1. **Không cùng model:** Rust đang chạy SenseVoice small / Paraformer zh 2024 int8; Python production chạy SeACo Paraformer large + punc CT-Transformer large. Text khớp 100% normalized trên 4/5 WAV tiếng Trung/mixed cho Paraformer, nhưng tiếng Anh thuần kém (model zh), SenseVoice có lỗi digit/ITN/từ tiếng Anh. Cần so cùng checkpoint hoặc chấp nhận accuracy gate.
2. **INT8 quantization:** giảm size/RAM/tăng tốc CPU nhưng có thể giảm nhẹ độ chính xác; nên test fp32 ONNX (Paraformer fp32 823 MB) hoặc so trên bộ chunk thật.
3. **GPU production 117:** test này CPU-only; PyTorch trên GPU có thể nhanh hơn nhiều so với CPU, nên khoảng cách inference có thể thu hẹp. Tuy nhiên load/RAM/model size của ONNX vẫn nhỏ hơn nhiều; ONNX Runtime GPU EP vẫn cần CUDA/cuDNN native libs. Phải benchmark trên chính GPU 117 (không chạm production trong đợt này) trước khi kết luận tốc độ GPU.
4. ONNX không tự giải quyết timestamp/VAD/hotword: cần export đúng contract (mục 1.3) và Silero VAD / adapter.

**Kết luận:** ONNX là hướng đúng cho Rust worker (nhẹ ~1/4 đĩa, ~1/8 RAM, load ~10× nhanh, inference CPU ~4–8× nhanh), nhưng "nhanh hơn" phải được xác nhận lại trên GPU và cùng model trước khi thay production.

---

## 3. OCR `tiny` + Stage AI

Kết quả đo lại từ log (8 ảnh: 5 ảnh thật 1920×2160 + 3 frame 480px):

| Engine | Init | Tổng dòng | Tổng thời gian | Avg score | Frame nhỏ `3138f62d` |
|---|---:|---:|---:|---:|---|
| Python RapidOCR | 593 ms | 106 | 64.03 s (3.1–16.6 s/ảnh) | — | Có |
| RustO PP-OCRv6 **tiny** | 12.7 ms | 131 | **5.08 s** (0.27–0.94 s/ảnh) | 0.835 | **0 dòng (miss)** |
| RustO PP-OCRv6 **small** | 50.6 ms | 153 | **10.71 s** (0.48–2.10 s/ảnh) | 0.897 | 1 dòng, score 0.919 |
| RustO PP-OCRv6 **medium** | 161.5 ms | 148 | 72.74 s (3.6–13.3 s/ảnh) | 0.889 | 2 dòng |

- **Tiny ổn làm first-pass/prefilter khi đã có stage AI phía sau:** nhanh gấp ~2× small và ~12× Python, init gần như tức thời, đủ bắt phần lớn watermark/chữ; nếu AI stage (hoặc fallback) xử lý được ca miss/độ tin cậy thấp thì tiny là lựa chọn hợp lý cho throughput.
- **Tuy nhiên** tiny miss hẳn 1/8 frame nhỏ (0 dòng) và điểm tin cậy thấp hơn (0.835 vs 0.897); nếu stage AI không bao phủ 100% hoặc cần watermark detection ổn định, **small** chỉ chậm thêm ~2× (vẫn nhanh hơn RapidOCR ~6×) và bắt được frame miss. Khuyến nghị: dùng **tiny + fallback small/AI khi confidence thấp hoặc không có detection**, hoặc chọn small nếu ưu tiên recall; medium không đáng (ngang Python).

---

## 4. OpenCV — Thay Được Không Hay Tối Ưu?

### 4.1 OpenCV đang dùng ở đâu

- **Mặc định production:** `inpaint_engine = "boxblur"` — dùng FFmpeg native boxblur chung pass với NVENC; comment trong code ghi rõ nhanh hơn OpenCV Telea CPU ~30–50×. **Telea/OpenCV chỉ chạy khi `render_config` chỉ định `inpaint_engine="telea"` hoặc region mode `telea`.**
- Trong path Telea (`_inpaint_video_with_telea`):
  - ROI-crop quanh từng region (static polygon precompute mask; dynamic subtitle/logo build mask mỗi frame bằng `_glyph_mask_from_roi` → `_bright_glyph_mask`).
  - Mask dùng OpenCV: `cvtColor`, `threshold >195`, `MORPH_BLACKHAT/TOPHAT` kernel rect 25×5, `dilate` ellipse 5×5 ×2/×3, `bitwise_and/or`, `fillPoly`, row-density numpy/CV.
  - Inpaint: `cv2.inpaint(roi, mask, radius 4 (subtitle) / 3 (logo), INPAINT_TELEA)`.
  - Chunk nhiều region tự động demote sang boxblur (`telea_max_regions`, default 100).

### 4.2 PoC pure Rust port `_bright_glyph_mask`

Đã port sang Rust (`image` + custom morphology/threshold/bitwise, không dùng OpenCV) và so pixel với OpenCV trên ảnh 960×540 có chữ `XIN CHAO VIET NAM 2026` trắng viền đen, kernel ellipse 5×5 giống `cv2.getStructuringElement`:

| Kiểm tra | Ảnh full 960×540 | ROI 616×80 quanh chữ |
|---|---:|---:|
| Số pixel mask OpenCV | 181,209 | 35,032 |
| Số pixel mask Rust | 181,209 | 35,032 |
| Khác biệt pixel / IoU | **0 px / IoU 1.000** | **0 px / IoU 1.000** |
| Thời gian OpenCV (warm) | 2.478 ms | 0.172 ms |
| Thời gian Rust pure (single-thread, bản naive nhanh nhất) | ~50 ms (~20× chậm hơn) | 4.15 ms (~24× chậm hơn) |

- Port Rust cho kết quả **bit-exact** với OpenCV (kể cả ellipse kernel 17 pixel đặc thù của OpenCV), chứng minh logic mask có thể thay hoàn toàn. Các nhánh còn lại của `_glyph_mask_from_roi` (polygon fill, top-hat/blackhat, row-density bands, fallback) đều là threshold/morphology/bitwise/row-count đơn giản, port được; chỉ còn polygon rasterization.
- **Nhưng tốc độ pure Rust hiện chậm hơn OpenCV ~20–24×** vì OpenCV dùng SIMD/C++ tối ưu; các bản thử dùng sliding deque còn chậm hơn bản naive (do overhead). Muốn thay phải tối ưu bằng bitmask/SIMD/rayon hoặc chấp nhận chậm hơn.
- Thư viện pure Rust khác: `opencv-no-c-imgproc 0.1.0` có `morphology_ex`, `dilate`, `erode`, `threshold`, `get_structuring_element` mô phỏng đúng OpenCV nhưng mới 0.1.0 (~614 downloads); `kornia-imgproc 0.2.0` có morphology/threshold/grayscale, rayon + CUDA, nhưng **không có inpaint**; adoption còn thấp, chưa nên đưa vào production.

### 4.3 Telea inpaint

| Metric | `cv2.inpaint` Telea | Rust crate `inpaint::telea_inpaint` |
|---|---:|---:|
| Thời gian 960×540 | **15.0 ms** | 20.1 ms (~1.34× chậm hơn) |
| PSNR vs ảnh sạch | **28.780 dB** | 28.658 dB |
| MAE | **1.431** | 1.463 |
| Hai output khác nhau | PSNR 41.43 dB, MAE 0.274 | |

Chất lượng gần như tương đương; Rust chậm hơn ~34% single-thread. Ghép mask Rust + inpaint Rust cho path Telea ước tính ~24 ms vs ~15.2 ms của OpenCV (chậm ~1.6× trên ảnh test), chưa kể cần port/thay các nhánh mask phức tạp và test frame thật.

### 4.4 Kết luận OpenCV

- **Không nên thay OpenCV ngay.** Production mặc định đã dùng FFmpeg boxblur (nhanh hơn Telea ~30–50×); OpenCV chỉ nằm trên path optional `telea`.
- **Nếu mục tiêu là tối ưu path Telea hiện tại:** giữ OpenCV (mask 0.17 ms ROI, Telea 15 ms rất nhanh), tối ưu phía Python/flow: đã có ROI-crop + static mask precompute + demote heavy chunk; có thể hoist `cv2.getStructuringElement` (hiện tạo `hat_kernel`/`stroke_kernel` mỗi lần gọi), tránh `cvtColor` lặp lại trong `_glyph_mask_from_roi` → `_bright_glyph_mask`, cache mask cho logo tĩnh, song song hóa frame/region bằng tiến trình/worker (cv2 nhả GIL khi gọi C++), hoặc tăng `telea_max_regions` để demote nhiều region sang boxblur hơn.
- **Nếu mục tiêu là bỏ dependency OpenCV / thuần Rust:** khả thi về chức năng (đã chứng minh mask bit-exact + Telea crate), nhưng hiệu năng hiện chưa đạt; cần SIMD/bitmask/parallel hoặc dùng `kornia-imgproc`/`opencv-no-c-imgproc` cho mask và `inpaint` cho Telea, rồi benchmark/kiểm tra trên ảnh phụ đề thật trước khi canary. Không phải việc ưu tiên so với STT/ONNX.

---

## 5. Tóm Tắt Hành Động Đề Xuất

1. **STT Rust:** làm PoC export SeACo không `bias_embed` (4 output có `us_alphas/us_cif_peak`) → test sherpa `paraformer` timestamps; song song viết adapter SenseVoice timestamp (start-only, char/token mapping) + Silero VAD tuned; canary 50–100 chunk thật (so text, timestamp, VAD boundaries, tiếng Anh/mixed) trước khi cắt Python.
2. **ONNX:** chốt ONNX Runtime (sherpa-onnx hoặc `ort`) làm runtime Rust; benchmark thêm trên GPU 117 và cùng checkpoint/fp32 để xác nhận; giữ Python FunASR làm baseline.
3. **OCR:** dùng `ppocrv6-tiny` làm prefilter nếu stage AI xử lý fallback; fallback `small` khi tiny miss/confidence thấp; không dùng medium.
4. **OpenCV:** giữ nguyên OpenCV; ưu tiên default boxblur và tối ưu Python wrapper (hoist kernel, cache mask, parallel/demote) cho path Telea; chỉ port pure Rust khi thực sự muốn bỏ libopencv và có thời gian tối ưu SIMD/parallel + test thực tế.
5. Không thay đổi production 117 trong đợt này; mọi kết quả đo nằm ở temp + tài liệu này.
