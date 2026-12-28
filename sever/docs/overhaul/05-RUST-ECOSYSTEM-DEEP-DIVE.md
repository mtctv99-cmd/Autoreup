# 05 — Deep-Dive Web: Rust Thay Được Gì Cho Từng Khối (2026-12-22)

> **Mục tiêu:** Trả lời từng góp ý trong bảng `04-FULL-RUST-OPTION.md` sau khi tìm **ngoài GitHub**: Hacker News, blog kỹ thuật, docs chính thức (sherpa-onnx, ONNX Runtime, NVIDIA, FFmpeg, Playwright, OpenClaw), crates.io/docs.rs, PyPI/pypistats, Hugging Face API và benchmark cộng đồng.
> **Ngày khảo sát:** 2026-12-22. Số sao/lượt tải là snapshot, có thể thay đổi.  
> **Vòng 2 (test local + thư viện thay thế):** xem [`06-RUST-ALTERNATIVES-AND-POC-20261222.md`](06-RUST-ALTERNATIVES-AND-POC-20261222.md).
> **Kết luận ngắn:** Rust + AI đã tiến rất xa trong 2025–2026; nhiều khối trước đây nói "không có Rust" nay **đã có repo/crate chạy thật**, nhưng đa số chưa có độ chín/adoption bằng Python. Khuyến nghị vẫn là **Hybrid + canary từng khối**, không đổi đồng loạt.

---

## 1. Demucs / Tách Nhạc–Giọng

### Đã tìm thấy gì

| Dự án / cách làm | Runtime | Tín hiệu cộng đồng / adoption | Ghi chú kỹ thuật |
|---|---|---|---|
| [`nikhilunni/demucs-rs`](https://github.com/nikhilunni/demucs-rs) | Pure Rust + Burn (wgpu: Metal/Vulkan/WebGPU) | 174★, 30 fork; Show HN 2026-03 [`HN 47234566`](https://news.ycombinator.com/item?id=47234566) (19 điểm, 3 comment); HN nhỏ, tác giả tự nhận "**not a perfect replication** of the original after all the tuning", hiện **MacOS heavy**; 6 issue mở [`#10` WebGPU device lost] | Chạy native CLI, WASM/WebGPU, VST3/CLAP; model `htdemucs`, `htdemucs_6s`, `htdemucs_ft`; tải weights F16 safetensors từ HF. Phù hợp demo/PoC, chưa đủ bằng chứng production |
| [`stackdump/demucs-rs`](https://github.com/stackdump/demucs-rs) | Pure Rust + Burn | 0★, rất mới (pushed 2026-11) | Tuyên bố match PyTorch **85–125 dB SNR/stem**; có tool ONNX Runtime để đối chiếu; **chưa có benchmark độc lập/cộng đồng**; cảnh báo weights Demucs chỉ research-only |
| [`gentij/stem-splitter-core`](https://github.com/gentij/stem-splitter-core) / crate [`stem-splitter-core`](https://crates.io/crates/stem-splitter-core) | Rust + ONNX Runtime (`ort`) | 27★, 4.2k tải crate (1.9k gần đây), cập nhật 2026-12 | Chạy `htdemucs_ort_v1`; auto chọn CUDA → oneDNN → XNNPACK → CPU (Linux); CoreML/DirectML ở nền tảng khác; không Python runtime |
| [`Valkyra-Labs/charon-audio`](https://github.com/Valkyra-Labs/charon-audio) / crate [`charon-audio`](https://crates.io/crates/charon-audio) | Rust + ONNX Runtime + STFT/iSTFT bằng `realfft` | 18★, 547 tải; pushed 2026-09 | Có [`docs/MEASUREMENTS.md`](https://github.com/Valkyra-Labs/charon-audio/blob/main/docs/MEASUREMENTS.md) rất chi tiết: parity PyTorch Demucs 4.1.0 tới **1.2e-4 max sample diff** trên 193s track; CPU 16.7s/193s track; CoreML GPU 6.2s (M4 Pro); **CUDA/WebGPU chưa hỗ trợ/đo** |
| [`MIT-RLX/rlx-models`](https://github.com/MIT-RLX/rlx-models) — `rlx-demucs` | Rust thuần trên RLX | 41★ repo, 54★ `rlx`; crate `rlx-funasr` chỉ 69 tải; `rlx-demucs` chưa publish crates.io | Có trong catalog model, CPU-only, rất mới (repo tạo 2026-05), chưa có bằng chứng production |

### Benchmark cộng đồng / đối chiếu

- Charon công bố benchmark MUSDB18-7s previews (50 track, M4 Pro) trong [`MEASUREMENTS.md`](https://github.com/Valkyra-Labs/charon-audio/blob/main/docs/MEASUREMENTS.md):
  - PyTorch Demucs 4.1.0: drums `9.50`, bass `9.04`, other `5.19`, vocals `8.88` dB SDR.
  - `charon-audio` (CPU/CoreML): trùng số với PyTorch.
  - `stem-splitter-core 1.2.0`: thấp hơn khoảng `0.2–0.3 dB`/stem (drums 9.31, bass 8.76, other 4.89, vocals 8.55).
  - `demucs-rs` commit `5d9f61a` (Metal tại thời điểm đo): vocals `7.48`, **NaN ở 6/50 track / 53% frame**.
  - Đây là benchmark do một dự án Rust khác công bố → cần tự chạy lại trên 117 (RTX 3080/3060 Ti), không dùng như kết luận cuối.
- Benchmark bên thứ ba `stemsplitter.github.io` (2026-03, M4) cho HTDemucs base ~8.38 dB SDR trung bình, FT ~6.4s/track; chỉ để tham khảo, không phải benchmark Rust.
- Lượng tải Python `demucs`: **1.67M lượt/tháng** (PyPI, 2026-12) so với crate Rust thấp hơn hàng trăm lần → Python vẫn là baseline production đã được kiểm chứng.

### Cảnh báo giấy phép weights

- [`stackdump/demucs-rs`](https://github.com/stackdump/demucs-rs) và [`charon-audio`](https://github.com/Valkyra-Labs/charon-audio) đều trích Meta issue [`facebookresearch/demucs#327`](https://github.com/facebookresearch/demucs/issues/327): code MIT nhưng pretrained weights **có thể không nằm dưới MIT**, chỉ research-only.
- README gốc Demucs ghi MIT, HF re-host `StemSplitio/htdemucs-onnx` tag `license:mit`, nhưng có mâu thuẫn. **Việc dùng Demucs weights cho mục đích thương mại cần pháp lý xác nhận — không phải vấn đề Rust hay Python.**

### Kết luận Demucs

- **Rust đã thay được về mặt kỹ thuật**, ít nhất theo hướng **Rust + ONNX Runtime** (`stem-splitter-core`, `charon-audio`) hoặc **pure Rust + Burn** (`nikhilunni/demucs-rs`, `stackdump/demucs-rs`).
- **Chưa nên thay ngay production 117:** chưa có dự án nào đạt độ chín + benchmark độc lập trên GPU NVIDIA Linux + lượng adoption tương đương Python Demucs.
- **Đề xuất:** giữ Python Demucs làm baseline; dựng PoC Rust trên staging với `stem-splitter-core` (CUDA) hoặc `charon-audio` (nếu thêm CUDA), so SDR/tốc độ/VRAM/NaN trên 20–50 track thật; đạt parity mới canary 10% → 50% → 100%.

---

## 2. FunASR STT + VAD + Punctuation/ITN + Alignment

### Đã tìm thấy gì

| Dự án / cách làm | Runtime | Tín hiệu cộng đồng / adoption | Phạm vi |
|---|---|---|---|
| [`sherpa-onnx`](https://github.com/k2-fsa/sherpa-onnx) + crate chính thức [`sherpa-onnx`](https://crates.io/crates/sherpa-onnx) | C++ core + **Rust API chính thức** | 16.8k★, crate `sherpa-onnx` 2.0.4 **1.2M lượt tải**; docs chính thức có [Rust API](https://k2-fsa.github.io/sherpa/onnx/rust-api/index.html); 68 ví dụ Rust chính thức | Có `paraformer.rs`, `sense_voice.rs`, `funasr_nano.rs`, `offline_punctuation.rs`, `online_punctuation.rs`, `silero_vad_remove_silence.rs`, `ten_vad_remove_silence.rs`, `forced_alignment_chinese.rs`; model Paraformer/SenseVoice/FunASR Nano/CT-Transformer punc |
| [`MIT-RLX/rlx-models` — `rlx-funasr`](https://github.com/MIT-RLX/rlx-models) | **Pure Rust** trên RLX (CPU/Metal/MLX/wgpu; CUDA/ROCm code path chưa test) | `rlx` 54★, `rlx-models` 41★; crate `rlx-funasr` 0.2.11 **69 lượt tải**; repo mới 2026 | Port đủ pipeline: Paraformer, SenseVoiceSmall, **FSMN-VAD**, CT-Transformer punctuation, CAM++ speaker; README tuyên bố match char-for-char trên weights thật, nhưng **chưa có cộng đồng kiểm chứng độc lập** |
| [`darkautism/sensevoice-rs`](https://github.com/darkautism/sensevoice-rs) | Pure Rust + Candle + FSMN-VAD; RKNN optional | 43★, crate `sensevoice-rs` 0.2.0 **2.7k lượt tải**, cập nhật 2026-12 | Chỉ SenseVoiceSmall + FSMN-VAD, đọc trực tiếp `model.pt`; không thay đủ Paraformer/punctuation pipeline |
| `FunASR_ort_rust` (0★) | Rust + ORT | Hobby, không production | — |

### Điểm quan trọng từ docs / cộng đồng

- Docs chính thức sherpa-onnx xác nhận:
  - [SenseVoice](https://k2-fsa.github.io/sherpa/onnx/sense-voice/index.html): đa ngôn ngữ zh/en/ja/ko/yue, có timestamps, ITN.
  - [Paraformer](https://k2-fsa.github.io/sherpa/onnx/paraformer/index.html): non-streaming/streaming, zh/en/cantonese.
  - [FunASR Nano](https://k2-fsa.github.io/sherpa/onnx/funasr-nano/index.html): model `Fun-ASR-Nano-2512`, đã convert ONNX, có API Rust.
  - [Punctuation](https://k2-fsa.github.io/sherpa/onnx/punctuation/index.html): `ct-transformer-zh-en-vocab272727` int8/fp32.
  - [VAD](https://k2-fsa.github.io/sherpa/onnx/vad/index.html): Silero/TEN-VAD/FireRedVAD; không thấy FSMN-VAD của FunASR.
  - [Source separation](https://k2-fsa.github.io/sherpa/onnx/source-separation/index.html): có Spleeter/UVR, **không có Demucs** (đừng nhầm sang Demucs).
- HN comments 2026-12: cộng đồng local STT đang dùng **SenseVoice nhỏ/nhanh, CTC dễ timestamps**; `Fun-ASR-Nano` gần bằng tiếng Trung thuần nhưng yếu hơn khi trộn tiếng Anh; nhiều dự án Rust local STT dùng sherpa-onnx (`wavo`, `audio-chat-box`, v.v.). Đây là tín hiệu adoption thực tế, không chỉ sao GitHub.
- Python `funasr` vẫn **~506k lượt tải/tháng** (PyPI) → baseline Python còn lớn.
- Cần kiểm chứng parity cho pipeline của mình: timestamp/segment alignment, dấu câu tiếng Trung, ITN, hậu xử lý riêng của `adapter_stt`/`_align`, các trường hợp tiếng Việt/tiếng Anh nếu có.

### Kết luận STT

- **Không còn đúng nếu nói "Rust không làm được STT".**
- Hướng thực dụng nhất: **Rust worker dùng crate `sherpa-onnx`** (core C++ nhưng API Rust chính thức, nhiều ví dụ, adoption lớn) cho Paraformer/SenseVoice/FunASR Nano + CT-Transformer + VAD/forced alignment; giữ Python chỉ để đối chiếu.
- Hướng "pure Rust không C++": **`rlx-funasr`** là port đầy đủ nhất trên giấy nhưng **quá mới, 69 tải, CUDA chưa test**; **`sensevoice-rs`** nhẹ hơn nhưng thiếu Paraformer/punc. Chỉ dùng sau regression + benchmark trên GPU 117.
- Không nên bỏ Python FunASR ngay; chạy song song 1 tháng, so transcript/timestamp/punc theo từng chunk, đạt ngưỡng mới chuyển.

---

## 3. OpenCV / Telea Inpainting / OCR / Phát Hiện Watermark–Phụ Đề

### OCR: hệ sinh thái Rust đã có nhiều lựa chọn thật

| Dự án / crate | Backend | Tín hiệu | Ghi chú |
|---|---|---|---|
| [`zibo-chen/ocr-rs`](https://github.com/zibo-chen/ocr-rs) | Rust API + **MNN (C++)** | 354★, 52 fork, Apache-2.0 | PaddleOCR PP-OCRv4/v5/v6, đa ngôn ngữ (zh/en/ja...), CLI/GUI/C API; backend MNN native nên không pure Rust |
| [`byrizki/rusto-rs`](https://github.com/byrizki/rusto-rs) / crate `rusto-rs` | Pure Rust + `rusto-nn` (MNN Rust) + ONNX/Paddle | 167★, crate 0.4.1 **5.7k tải** | Pure Rust OCR dựa trên RapidOCR/PaddleOCR, bindings Python/Node/Flutter; đáng PoC |
| [`siska-tech/pure-onnx-ocr`](https://github.com/siska-tech/pure-onnx-ocr) / crate `pure-onnx-ocr` | Pure Rust + `tract-onnx` | 25★, crate 0.3.2 **5.9k tải** (4.3k recent) | PP-OCRv5/v6 DBNet+CTC, không C/C++, chạy WASM/WASI; CPU-only, cần benchmark tốc độ |
| [`White-NX/rapidocr-rs`](https://github.com/White-NX/rapidocr-rs) | Rust + `ort` | 8★, crate `rapidocr-core` 0.3.1 **6.4k tải** | README tự nhận **chưa phải full replacement**, còn parity gaps |
| [`sundarshahi/ocrblaze`](https://github.com/sundarshahi/ocrblaze) | Rust + ORT | 2★, 184 tải, mới 2026-12 | Tuyên bố exact parity RapidOCR 3.10 (216/216), nhưng adoption gần như chưa có |
| [`robertknight/ocrs`](https://github.com/robertknight/ocrs) | Pure Rust + RTen | 1.9k★, crate `ocrs` **955k tải** | Early preview, **chỉ Latin**, không dùng cho phụ đề Trung |
| [`TimmyOVO/deepseek-ocr.rs`](https://github.com/TimmyOVO/deepseek-ocr.rs) | Rust + multi-backend OCR/VLM | 2.2k★ | DeepSeek-OCR/PaddleOCR-VL/DotsOCR; nặng, thiên VLM, không thay pipeline DBNet+CTC nhẹ |

- HF có model PaddleOCR chính thức [`PaddlePaddle/PP-OCRv5_mobile_det`](https://huggingface.co/PaddlePaddle/PP-OCRv5_mobile_det) (Apache-2.0) và nhiều bản PP-OCRv5/v6 ONNX; RapidOCR/PP-OCR weights tương thích các crate trên.
- Python `rapidocr-onnxruntime` ~**7.0M lượt tải/tháng**, `paddleocr` ~1.3M/tháng → crate Rust còn kém xa về adoption, nhưng đã đủ để PoC nghiêm túc.

### Telea / Inpainting / Watermark

- Crate [`inpaint`](https://crates.io/crates/inpaint) 0.1.7 (7k tải, cập nhật 2025-11) có hàm **pure Rust `telea_inpaint`** ([docs.rs](https://docs.rs/inpaint/latest/inpaint/fn.telea_inpaint.html)) — có thể thay trực tiếp bước inpaint Telea, nhưng cần test chất lượng/tốc độ so với `cv2.inpaint`.
- Crate [`opencv`](https://crates.io/crates/opencv) 0.102 (5.58M tải, 1.1M recent) là bindings OpenCV; tuy nhiên rà `docs.rs/opencv/latest/opencv/all.html` **không thấy binding `imgproc::inpaint`** (chỉ có `xphoto`/`videostab` inpainters). Muốn dùng đúng OpenCV Telea từ Rust phải tự FFI thêm hoặc dùng crate `inpaint`.
- LaMa ONNX có sẵn trên HF (`Carve/LaMa-ONNX` Apache-2.0; `anyisalin/big-lama-onnx` 1.1k tải), chạy được bằng `ort`/Candle nếu muốn inpaint AI thay Telea; khác chất lượng/chi phí.
- [`frederik-uni/manga-image-translator-rust`](https://github.com/frederik-uni/manga-image-translator-rust) (101★) là ví dụ cộng đồng về pipeline OCR + inpaint bằng Rust, nhưng không phải watermark detector dùng chung.
- **Không có crate/dự án Rust nào làm sẵn việc phát hiện phụ đề/logo watermark theo mask glyph của Reup.** Phần này là logic riêng: vẫn phải port OpenCV morphology/threshold/contour hoặc tự viết bằng `image` + `imageproc`, rồi regression trên frame thật.
- Watermark removal repo Rust (`DeleteWatermark` 1★, `guatermark` 0★) đều thử nghiệm, không đáng tin.

### Kết luận OpenCV/OCR/Telea

- **OCR: Rust thay được** — chọn `ocr-rs` (MNN, chín hơn) hoặc `rusto-rs` / `pure-onnx-ocr` (pure Rust, gọn dependency); phải test lại độ chính xác với ảnh phụ đề/watermark thật (chữ nghiêng, viền, nền phức tạp).
- **Telea: Rust thay được** bằng crate `inpaint` hoặc custom FFI OpenCV; đây là port nhỏ nhưng cần A/B hình ảnh và tốc độ.
- **Phát hiện watermark/phụ đề + mask glyph: chưa có hàng sẵn**, phải port logic; đây là phần tốn công và rủi ro parity nhất, không phải Telea/OCR.

---

## 4. Playwright / Chromium Automation (Facebook, TikTok, Bilibili)

### Đã tìm thấy gì

| Dự án | Bản chất | Tín hiệu | Dùng được cho login/upload? |
|---|---|---|---|
| [`padamson/playwright-rust`](https://github.com/padamson/playwright-rust) / crate `playwright-rs` | Rust bindings cho Microsoft Playwright; **vẫn đóng gói Node.js driver (~130MB)** | 181★, crate 0.22.0 **353k tải** (211k recent); Pre-1.0; active 2026-12 | Chuyển code Playwright Rust khá gần API gốc, nhưng không bỏ Node driver, chưa v1.0 |
| [`mattsse/chromiumoxide`](https://github.com/mattsse/chromiumoxide) | Rust CDP async client | 1.46k★, crate 0.9.1 **7.0M tải** (2.7M recent); Show HN từ 2020 [`HN 25416686`](https://news.ycombinator.com/item?id=25416686); 71 issue mở | Chạy được, nhưng thấp tầng: tự làm profiles/cookies/downloads/waits/stealth |
| [`Skyvern-AI/rustwright`](https://github.com/Skyvern-AI/rustwright) | **Rust CDP engine** + API Playwright cho Python/Node (Rust API alpha) | 997★; beta 0.3.x; Show HN [`HN 48923788`](https://news.ycombinator.com/item?id=48923788): 2.6× nhanh hơn, **70% ít memory hơn**, 2.55× boot, 1046 test; PyPI `rustwright` ~34k tải/tháng vs `playwright` 151M/tháng | Alpha; README nói rõ: **không undetectable**, CreepJS vẫn detect headless, 3/4 fingerprint targets sạch, async ≤25 workflow/process |
| [`TurtIeSocks/zendriver-rs`](https://github.com/TurtIeSocks/zendriver-rs) | Stealth CDP port | 28★, early | PoC stealth, chưa chín |
| [`octaltree/playwright-rust`](https://github.com/octaltree/playwright-rust) | Playwright port cũ | 457★ nhưng crate 0.0.20 từ 2022, không push từ 2024 | Không dùng mới |
| [`h4ckf0r0day/obscura`](https://github.com/h4ckf0r0day/obscura) | Headless browser engine riêng bằng Rust, **không chạy Chromium process**; có endpoint protocol tương thích Puppeteer/Playwright | 42.5k★, 432 issue, trending 2026 | Feature browser **varies**; rủi ro tương thích UI upload phức tạp; không khuyến nghị production |
| [`lexmount/moli`](https://github.com/lexmount/moli) | Browser riêng cho AI agent | 25.4k★, 1.3k issue | Tương tự Obscura; hype lớn, chưa chứng minh cho FB/TikTok/Bilibili |
| HN comment 2026-04 [`47753661`](https://news.ycombinator.com/item?id=47753661) | Kinh nghiệm thực tế | Nhiều feature phụ thuộc full Chrome stack → dùng Chromium thật thực dụng hơn browser engine tự viết | Ủng hộ giữ Chromium thật |

### Điểm mấu chốt

- **Ngôn ngữ không quyết định detect hay không**; anti-bot phụ thuộc Chromium binary, profile, cookie/session, IP, fingerprint, cờ launch. Rust không tự làm mất detect.
- `playwright-rs` vẫn dùng Node driver → **không giảm memory/boot như kỳ vọng**; chỉ là API Rust.
- `chromiumoxide` bỏ được Playwright/Node nhưng phải tự viết lại toàn bộ flow đã rất khó của FB/TikTok/Bilibili; rủi ro regression cao.
- `rustwright` đáng thử nghiệm **giữ code Python hiện tại** (đổi import) để giảm memory/boot và bỏ fingerprint Playwright driver; nhưng alpha, không undetectable, async concurrency thấp.
- Obscura/Moli là browser engine riêng (không phải CDP tới Chromium thật) → rủi ro trang upload/login không tương thích; không dùng cho production account.

### Kết luận Browser

- **Giữ Python Playwright cho login/upload Facebook/TikTok/Bilibili.**
- Thí nghiệm rẻ, không đổi kiến trúc: thử `rustwright` như drop-in Python trên staging cho 1 flow upload (không đăng thật hoặc tài khoản test), đo memory/boot, tỷ lệ pass, detect; nếu ổn mới cân nhắc.
- Nếu cần Rust worker thuần: `chromiumoxide` + Chromium thật cho flow đơn giản; không port các flow anti-bot phức tạp ngay.
- Không dùng Obscura/Moli làm nền tảng chính cho đến khi chứng minh tương thích.

---

## 5. Hunter / OpenClaw — "Thằng này riêng thì làm sao?"

### Hiện trạng trong repo

- `sever/api/routes/hunter.py`: là **approval bridge** cho web UI; Hunter thật nằm ở OpenClaw workspace/cron (`/home/reup/.openclaw/agents/hunter/workspace`), chia sẻ `sever.db`; bridge FastAPI spawn subprocess `channel_manager.py` / `playlist_filter.py`, giữ `hunter_actions` receipt trong RAM `request.app.state.hunter_actions`.
- [`openclaw.ai`](https://openclaw.ai/blog/introducing-openclaw) (2026): OpenClaw là **open-source local agent platform** chạy trên máy riêng, kết nối chat apps (WhatsApp/Telegram/Discord/Slack/Teams); >100k sao GitHub. Nó không phải thư viện media để port sang Rust.

### Phương án hợp lý

1. **Tách Hunter thành service độc lập, giữ OpenClaw workspace Python nguyên vẹn** (khuyến nghị):
   - Web/API bridge có thể viết mới bằng Rust `axum` hoặc giữ FastAPI nhưng **tách process/port riêng**.
   - Bơm command qua queue/allowlist HTTP thay vì `subprocess` trực tiếp từ web API.
   - Lưu `source_hunter_history`, `hunter_actions`, receipt/filter reports vào **Postgres** (bảng riêng), không dùng RAM state.
   - OpenClaw vẫn chạy cron/agent; chỉ gọi HTTP nội bộ tới Hunter service khi cần duyệt/từ chối.
2. **Muốn bỏ Python khỏi Hunter hoàn toàn:** port `channel_manager.py` + `playlist_filter.py` sang Rust (`reqwest`, `sqlx`, Bilibili API, `tokio` cron) — khả thi vì chủ yếu HTTP/DB/lọc playlist, nhưng cần đọc code workspace thật và test kỹ flow duyệt video/playlist/short film. Chỉ làm sau khi tách service (bước 1) đã ổn.
3. **Không nên nhét Hunter vào chung PgRust control plane** hay cố thay OpenClaw platform: giữ biên giới rõ — Hunter là source-discovery/approval service ngoài, PgRust chỉ tiêu thụ nguồn/job thông qua API/DB.

---

## 6. Provider Ngoài (Hub_Provider Go, TTS Model Server, LLM Dịch, Tạo Ảnh)

- Đây là **các server/service riêng**, không nằm trong phạm vi Rust hóa; **không đụng/không thay**.
- PgRust Control Plane/worker chỉ gọi HTTP/API tới chúng; không port Go/Python provider sang Rust.
- Ghi nhận đúng như góp ý: "server riêng, không dùng/không đụng".

---

## 7. FFmpeg / NVENC / CUDA / cuDNN / File Model

### Sự thật từ docs & cộng đồng

- **FFmpeg / NVENC / CUDA / cuDNN**: là C/C++/driver NVIDIA; Rust chỉ bind/gọi:
  - crate `ffmpeg-next` 9.1.0 **10.2M tải**, `ffmpeg-sidecar` 2.7.1 **2.6M tải** — đều bọc FFmpeg C/CLI.
  - crate `kodecs-nvenc` 0.5.0 **9.2k tải** (dlopen NVENC/NVDEC), `rusty_nvenc` 0.7.0 **750 tải**; `rust-av/nvidia-video-codec-rs` (35★) không push từ 2021.
  - [`NVIDIA Video Codec SDK 13.0`](https://docs.nvidia.com/video-technologies/video-codec-sdk/13.0/index.html) vẫn là API NVENC/NVDEC chính thức, tài liệu "FFmpeg with NVIDIA GPU".
  - [`ONNX Runtime CUDA EP`](https://onnxruntime.ai/docs/execution-providers/CUDA-ExecutionProvider.html) dùng CUDA/cuDNN/TensorRT native; crate `ort` (32.5M tải) chỉ là wrapper.
  - `cudarc` (14.5M tải) là safe bindings CUDA driver; `candle-core` 14.3M tải, `burn` 2.96M tải là framework Rust nhưng vẫn gọi CUDA/CubeCL kernel khi dùng GPU.
- **Có thể viết GPU kernel bằng Rust** (ví dụ blog [`speakrs`](https://avencera.com/blog/writing-gpu-kernels-in-rust-speakrs-60x-faster-than-pyannote): pipeline PyAnnote bằng Rust/ONNX rồi tự viết CUDA kernel Rust, nhanh 60× pyannote) — nhưng đây là dự án chuyên sâu cho model cụ thể, không áp dụng cho pipeline FFmpeg/filter của Reup.
- **Thay cả FFmpeg bằng Rust?**
  - [`OxiMedia`](https://github.com/cool-japan/oximedia) Show HN [`HN 47302515`](https://news.ycombinator.com/item?id=47302515): v0.1.0, 92 crate, 1.36M dòng, **một commit duy nhất** (squashed), **không có H.264/H.265/AAC** vì patent → không dùng được cho pipeline hiện tại; comment HN nghi ngờ khả năng kiểm chứng.
  - [`Geneva`](https://genevarender.com) Show HN [`HN 50086224`](https://news.ycombinator.com/item?id=50086224): CLI video Rust + HTML/CSS render, nhưng **dưới nền vẫn dùng libav codecs từ FFmpeg**; không thay NVENC/CUDA.
- **File model**: vẫn là file weights rời (ONNX/safetensors/pt/GGUF) tải từ HF/ModelScope; Rust runtime chỉ nạp/chạy; không "thay model file".

### Kết luận

- **Không thay** FFmpeg/NVENC/CUDA/cuDNN/model files trong đại tu này; giữ nguyên FFmpeg CLI/lib + NVIDIA stack, Rust worker orchestrate bằng `tokio::process`/`ffmpeg-sidecar`/FFmpeg C bindings đúng như kiến trúc PgRust.
- Chỉ cân nhắc `cudarc`/custom kernel nếu sau này có model quá chậm mà không có giải pháp native; không phải ưu tiên.

---

## 8. Giao Diện React/Vite (`fontend_v3`)

- Giữ nguyên React/Vite; Rust chỉ serve static + API/SSE. Không port UI sang Rust/WASM/Yew.

---

## 9. Bảng Tổng Kết Sau Deep-Dive

| Khối | Rust thay được? | Mức độ chín (2026-12) | Khuyến nghị |
|---|---|---|---|
| Control Plane / Scheduler / Lease / GPU Governor / API | **Có** | Đã tự viết `pgrust_v3`, test live PG | Dùng ngay |
| Metadata / Translate / TTS HTTP / Final concat / YouTube API | **Có** | SDK Rust sẵn sàng, công việc chủ yếu HTTP/FFmpeg CLI | Làm Mức A |
| Demucs | **Có** (ONNX ORT hoặc Burn) | Có repo chạy được nhưng adoption thấp, parity/benchmark chưa đồng nhất; có cảnh báo weights | PoC staging trên GPU 117, chưa thay ngay |
| FunASR STT/VAD/Punc/Align | **Có** | `sherpa-onnx` Rust API chín (C++ core); pure Rust `rlx-funasr`/`sensevoice-rs` mới | Dùng `sherpa-onnx` Rust làm canary; giữ Python baseline |
| OCR | **Có** | `ocr-rs` (MNN) chín vừa; `rusto-rs`/`pure-onnx-ocr` pure Rust mới | PoC và A/B ảnh phụ đề |
| Telea inpaint | **Có** | Crate `inpaint` pure Rust, ít dùng; OpenCV crate thiếu binding `inpaint` | PoC đối chiếu `cv2.inpaint` |
| Phát hiện watermark/phụ đề | **Không có hàng sẵn** | Logic riêng của Reup | Port + regression, đừng kỳ vọng crate |
| Playwright login/upload FB/TikTok/Bilibili | **Rust thay được một phần** | `playwright-rs` còn Node driver; `chromiumoxide` thấp tầng; `rustwright` alpha; engine riêng nhiều rủi ro | Giữ Python Playwright; thử `rustwright` như drop-in |
| Hunter / OpenClaw | **Rust chỉ nên bọc/tách service** | OpenClaw là platform riêng; script Python workspace | Tách service + Postgres state; giữ OpenClaw; port script sau nếu cần |
| Provider ngoài | **Không đụng** | Server riêng | Giữ nguyên, chỉ gọi HTTP |
| FFmpeg / NVENC / CUDA / cuDNN / weights | **Không thay** | Native stack + wrapper Rust | Giữ nguyên, orchestrate từ Rust |
| React/Vite | **Không cần thay** | — | Giữ nguyên |

---

## 10. Nguồn Tham Khảo Chính (ngoài GitHub + GitHub như một nguồn)

- Hacker News:
  - Demucs Rust: https://news.ycombinator.com/item?id=47234566
  - Rustwright: https://news.ycombinator.com/item?id=48923788 (và `48932230`)
  - Chromiumoxide: https://news.ycombinator.com/item?id=25416686
  - OxiMedia: https://news.ycombinator.com/item?id=47302515
  - Geneva: https://news.ycombinator.com/item?id=50086224
  - Ocrs: https://news.ycombinator.com/item?id=39883539
  - Stealth Rust browser: https://news.ycombinator.com/item?id=46459932
  - HN comments về sherpa-onnx/FunASR/local STT: `50803263`, `50802513`, `50287289`, `50782251`
- Docs chính thức:
  - sherpa-onnx Rust API: https://k2-fsa.github.io/sherpa/onnx/rust-api/index.html
  - sherpa-onnx models: https://k2-fsa.github.io/sherpa/onnx/pretrained_models/index.html
  - FunASR Nano: https://k2-fsa.github.io/sherpa/onnx/funasr-nano/index.html
  - Punctuation: https://k2-fsa.github.io/sherpa/onnx/punctuation/index.html
  - Source separation: https://k2-fsa.github.io/sherpa/onnx/source-separation/index.html
  - ONNX Runtime CUDA EP: https://onnxruntime.ai/docs/execution-providers/CUDA-ExecutionProvider.html
  - NVIDIA Video Codec SDK 13.0: https://docs.nvidia.com/video-technologies/video-codec-sdk/13.0/index.html
  - FFmpeg docs: https://ffmpeg.org/ffmpeg-all.html
  - Playwright docs: https://playwright.dev/docs/intro
  - OpenCV inpaint (crate docs): https://docs.rs/inpaint/latest/inpaint/fn.telea_inpaint.html
- Blog / benchmark cộng đồng:
  - `speakrs` GPU kernel Rust: https://avencera.com/blog/writing-gpu-kernels-in-rust-speakrs-60x-faster-than-pyannote
  - Geneva renderer: https://genevarender.com
  - OpenClaw giới thiệu: https://openclaw.ai/blog/introducing-openclaw
  - HTDemucs benchmark bên thứ ba: https://stemsplitter.github.io/htdemucs-benchmark-results/
- Adoption (crates.io / PyPI / Hugging Face API):
  - `sherpa-onnx` 2.0.4 ~1.2M downloads; `ort` ~32.5M; `candle-core` ~14.3M; `burn` ~2.96M; `ocrs` ~955k; `opencv` ~5.58M; `playwright-rs` ~353k; `chromiumoxide` ~7.0M; `inpaint` ~7k; `stem-splitter-core` ~4.2k; `charon-audio` ~547; `rlx-funasr` ~69.
  - PyPI recent: `demucs` ~1.67M/month; `funasr` ~506k/month; `rapidocr-onnxruntime` ~7.0M/month; `paddleocr` ~1.31M/month; `opencv-python` ~34.1M/month; `playwright` ~151M/month; `rustwright` ~34k/month.
  - Hugging Face: `PaddlePaddle/PP-OCRv5_mobile_det` (Apache-2.0, ~90k downloads), `FunAudioLLM/SenseVoiceSmall` (license other, ~55k downloads), LaMa ONNX, Demucs ONNX re-hosts.
- Repo dự án (một nguồn, không phải toàn bộ):
  - `nikhilunni/demucs-rs`, `stackdump/demucs-rs`, `gentij/stem-splitter-core`, `Valkyra-Labs/charon-audio`, `MIT-RLX/rlx-models`, `darkautism/sensevoice-rs`, `zibo-chen/ocr-rs`, `byrizki/rusto-rs`, `siska-tech/pure-onnx-ocr`, `White-NX/rapidocr-rs`, `sundarshahi/ocrblaze`, `robertknight/ocrs`, `padamson/playwright-rust`, `mattsse/chromiumoxide`, `Skyvern-AI/rustwright`, `h4ckf0r0day/obscura`, `lexmount/moli`, `TurtIeSocks/zendriver-rs`, `k2-fsa/sherpa-onnx`, `cool-japan/oximedia`.
