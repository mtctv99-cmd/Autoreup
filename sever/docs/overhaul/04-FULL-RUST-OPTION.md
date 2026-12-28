# 04 — Phương Án Chuyển Toàn Bộ Sang Rust (Full-Rust Option)

> **Ngày lập:** 2026-12-22  
> **Bối cảnh:** Bộ khung `pgrust_v3/` hiện đã có **Rust Control Plane** (`crates/domain`, `crates/control_plane`, `sqlx` + PostgreSQL) và **Rust Worker SDK** (`crates/worker_sdk`), bên cạnh **Python Worker SDK** (`python_worker_sdk/`) để tái sử dụng các module media/AI thuần trong `Autoreup/sever/`.  
> **Câu hỏi:** Nếu chuyển luôn toàn bộ media workers sang Rust thì sao? Tài liệu này đánh giá từng phân hệ theo mức độ khả thi, chi phí, rủi ro và đưa ra khuyến nghị.  
> **Cập nhật 2026-12-22 sau deep-dive web (ngoài GitHub):** Xem [`05-RUST-ECOSYSTEM-DEEP-DIVE.md`](05-RUST-ECOSYSTEM-DEEP-DIVE.md). Kết luận bản đầu "Rust không có tương đương" đã **lỗi thời một phần**: đã có Rust Demucs (Burn/ONNX Runtime), Rust STT (`sherpa-onnx` API Rust, `rlx-funasr`, `sensevoice-rs`), OCR pure Rust (`rusto-rs`, `pure-onnx-ocr`), Telea pure Rust (`inpaint` crate) và browser CDP (`chromiumoxide`, `rustwright` bản alpha). Tuy nhiên adoption/parity chưa bằng Python và nhiều dự án còn rất mới → **vẫn khuyến nghị Hybrid + PoC/canary từng khối**, không đổi đồng loạt.

---

## 1. Kết Luận Ngắn Gọn (Executive Verdict)

- **Nên làm (ROI cao):** Giữ **Control Plane + Scheduler + Lease/GPU Governor + API + Reaper** bằng **Rust + PostgreSQL** (đã có trong `pgrust_v3/`). Viết thêm worker Rust cho các stage **gọi HTTP hoặc gọi binary CLI đơn giản**: `metadata`, `translate`, `tts` (gọi `Hub_Provider`), phần orchestration `download` (gọi `BBDown`/`yt-dlp`), `publish` qua **YouTube Data API**, phần lập lịch `upload_queue`, và **FFmpeg-only** cho `final_concat`/`overlay_chunk` nếu muốn giảm Python process.
- **Không nên thay ngay bằng Rust (ROI/parity/adoption chưa đủ; chi tiết + nguồn ở `05-RUST-ECOSYSTEM-DEEP-DIVE.md`):**
  - **Demucs (tách nhạc/giọng):** đã có Rust thật — pure Rust + Burn (`nikhilunni/demucs-rs`, `stackdump/demucs-rs`) và Rust + ONNX Runtime (`stem-splitter-core`, `charon-audio`). Nhưng adoption còn thấp, benchmark chưa đồng nhất (một benchmark thấy `demucs-rs` có NaN và vocal SDR thấp hơn; `stem-splitter-core` thấp hơn ~0.2–0.3 dB; `charon-audio` parity tốt nhưng CUDA chưa hỗ trợ/đo), weights Demucs có cảnh báo research-only → giữ Python baseline, PoC Rust staging trên GPU 117.
  - **FunASR STT + VAD/punctuation/alignment:** đã có **crate Rust chính thức `sherpa-onnx`** (core C++, 1.2M lượt tải, 68 ví dụ Rust gồm Paraformer/SenseVoice/FunASR Nano/CT-Transformer punc/VAD/forced alignment) và pure Rust `rlx-funasr` (69 tải, mới, CUDA chưa test) / `sensevoice-rs` (2.7k tải, chỉ SenseVoice+VAD) → dùng `sherpa-onnx` Rust làm canary; giữ Python FunASR baseline đến khi regression timestamp/punc/ITN đạt.
  - **Telea inpainting / OCR / watermark trong `overlay_chunk`:** OCR đã có Rust (`ocr-rs` MNN 354★; `rusto-rs` 167★ pure Rust; `pure-onnx-ocr` pure Rust tract; `ocrblaze` mới) và Telea pure Rust (`inpaint` crate `telea_inpaint`; lưu ý crate `opencv` hiện không bind `imgproc::inpaint`). **Phát hiện watermark/phụ đề theo mask glyph vẫn là logic riêng, không có crate sẵn** → port + regression ảnh thật; rủi ro chính là mask/vision chứ không phải Telea.
  - **Playwright automation** cho Facebook/TikTok/Bilibili login + upload UI + cookie/session: `playwright-rs` vẫn đóng gói Node driver (~130MB); `chromiumoxide` là CDP thấp tầng; `rustwright` (Rust CDP engine, alpha) nhanh hơn/ít memory hơn nhưng tự nhận không undetectable và async concurrency thấp; engine riêng (`obscura`/`moli`) rủi ro tương thích → **giữ Python Playwright**, chỉ thử `rustwright` như drop-in POC.
- **Không thuộc phạm vi Rust hóa:** FFmpeg/NVENC/CUDA/cuDNN/model weights (giữ native stack, Rust chỉ orchestrate/bind — `ffmpeg-next`/`ffmpeg-sidecar`/`kodecs-nvenc`/`ort`), provider ngoài (Hub_Provider Go, TTS model server, LLM/dịchvụ tạo ảnh — server riêng, chỉ gọi HTTP), OpenClaw/Hunter (tách service/sidecar, giữ workspace Python; chỉ chuyển state sang Postgres và có thể viết bridge Rust), React/Vite (giữ nguyên).
- **Khuyến nghị:** Mô hình **Hybrid có biên giới rõ ràng** — Rust Control Plane + Rust Worker SDK; worker nào "đơn giản/HTTP/CLI" viết Rust, worker nào "ML/OpenCV/Playwright" giữ Python và nhận lease qua cùng HTTP API. Hai loại worker dùng chung một hàng đợi Postgres và một GPU Governor.

---

## 2. Ma Trận Đánh Giá Theo Phân Hệ

Thang điểm: **S** = 1–3 ngày, **M** = 1–2 tuần, **L** = 3–6 tuần, **XL** = >2 tháng / rủi ro cao.

| Phân hệ hiện tại (`sever/`) | Viết bằng Rust? | Thư viện/cách làm nếu Rust | Công sức | Rủi ro parity | Khuyến nghị |
|---|---|---|---|---|---|
| Control Plane / Scheduler / Lease / Recovery | **Đã làm** | `axum 0.8`, `tokio`, `sqlx 0.8`, `PostgreSQL` (`FOR UPDATE SKIP LOCKED`) | — | Thấp | **Giữ Rust 100%** (`pgrust_v3`) |
| API Gateway / Auth / Static fontend_v3 | Nên | `axum` + `tower-http` + `rust-embed`; vẫn phục vụ frontend React/Vite đã build | S–M | Thấp | **Rust API**; không port UI sang WASM/Yew |
| Domain state machine / priority / backpressure / NVENC governor | **Đã làm** | `crates/domain` | — | Thấp | **Giữ Rust 100%** |
| Worker SDK / Lease protocol | **Đã làm** | `crates/worker_sdk` (reqwest + deadline guard) & `python_worker_sdk` | — | Thấp | Dùng chung cho Rust & Python workers |
| `metadata` | Được | Đọc metadata từ downloader + gọi dịch title qua HTTP (`Hub_Provider`); xử lý ảnh bìa nếu cần `image` crate | S–M | Thấp–TB | **Rust nếu muốn giảm Python** |
| `translate` | Rất phù hợp | Chỉ orchestrate HTTP tới `Hub_Provider` (batch/single), lưu JSONB segment vào Postgres; cần port logic chunking/segment/quality gate | M | TB (logic text) | **Rust nếu viết lại cẩn thận**, không thì giữ Python gọi HTTP |
| `tts` | Rất phù hợp | HTTP `POST /v1/audio/speech/batch` tới `127.0.0.1:18080`; batch 25 item; ghép audio + `ffprobe`/symphonia | M | TB | **Rust worker gọi HTTP** (bỏ phụ thuộc Python cho stage này) |
| `download` | Một phần | Gọi `BBDown`/`yt-dlp` bằng `tokio::process`; phần Playwright/iQIYI/DRM/anti-bot nên giữ Python | S cho CLI; XL cho browser | Thấp cho CLI; cao cho browser | **Hybrid:** CLI stages sang Rust, browser stages giữ Python |
| `watermark` | Một phần | Phần cắt/che watermark bằng FFmpeg (`delogo`, `crop`, `boxblur`) dễ; phát hiện bằng OCR/OpenCV khó | S cho FFmpeg; L cho vision | TB | Giữ Python cho detector; overlay FFmpeg có thể Rust |
| `audio_chunk` | Phần lớn được | FFmpeg `silence detect`/`segment` + `tokio::process`; tách vocals (Demucs) đã có Rust ONNX/Burn nhưng chưa chín bằng Python | M cho split; M–L cho Demucs | TB | Split/metadata bằng Rust; Demucs giữ Python baseline + PoC `stem-splitter-core`/`charon-audio` |
| `stt` (FunASR + chunk alignment) | **Có (canary)** | `sherpa-onnx` crate Rust chính thức (core C++): Paraformer/SenseVoice/FunASR Nano + CT-Transformer punc + VAD/alignment; pure Rust: `rlx-funasr` (mới), `sensevoice-rs` (hẹp) | M–L | TB–Cao (timestamp/punc/ITN) | **Giữ Python baseline; Rust `sherpa-onnx` canary** |
| `overlay_chunk` | Một phần | FFmpeg filter-complex qua `tokio::process` tốt; OCR Rust (`ocr-rs`, `rusto-rs`, `pure-onnx-ocr`); Telea pure Rust crate `inpaint`; mask glyph tự port | M cho FFmpeg; M–L cho vision | TB–Cao | **Chia:** FFmpeg + NVENC slot Rust; OCR/Telea/vision PoC rồi canary |
| `final_concat` | Rất phù hợp | `ffmpeg` CLI (concat, `apply_speed`, sprite overlay, AI ticker) qua `tokio::process`; gần đúng chuỗi lệnh đang dùng | M | TB (test render) | **Ứng viên Rust tốt nhất** sau control plane |
| `publish` / `upload_queue` | Một phần | YouTube Data API thuần HTTP (`reqwest`) khả thi; Facebook/TikTok/Playwright UI + cookie/session nên giữ Python | M cho YouTube; XL cho FB/TikTok | Cao với browser | **YouTube API → Rust; browser upload giữ Python** |
| `thumbnail` | Được | `image` + `ab_glyph` + HTTP tới provider tạo ảnh; hoặc giữ Python PIL | M | TB | Ưu tiên thấp; giữ Python trước |
| `hunter` (OpenClaw) | **Chỉ bridge** | OpenClaw là local agent platform riêng; Hunter workspace Python (`channel_manager.py`, `playlist_filter.py`) | S cho bridge; M–L nếu port script | TB | **Tách service riêng + Postgres state**; giữ OpenClaw workspace; có thể viết bridge Rust; port script sau nếu cần |
| `monitoring_logger` / `telemetry` | Rất phù hợp | Query Postgres views; đẩy telemetry bằng `reqwest`; bỏ hoàn toàn `KEYS`/`SCAN` | S | Thấp | **Bỏ Python script**, dùng Rust Control Plane queries |
| `fontend_v3` (React/Vite) | Giữ nguyên | Không cần viết lại UI bằng Rust/WASM; chỉ serve tĩnh từ Rust | — | — | **Giữ TS/React** |

---

## 3. Chi Phí & Thời Gian Nếu "All-In Rust"

| Mức độ | Phạm vi | Thời gian ước tính | Ghi chú |
|---|---|---|---|
| **Mức A — Rust-First Hybrid (khuyến nghị)** | Control Plane (đã xong) + Rust worker SDK + Rust workers cho `metadata`, `translate`, `tts`, `final_concat`, YouTube API publish + FFmpeg orchestration; Python giữ `stt`, Demucs, Telea/OCR, Playwright uploaders | ~4–8 tuần cho toàn bộ worker còn lại | Rủi ro thấp nhất, đạt 80% lợi ích vận hành (một ngôn ngữ cho hạ tầng, ít process Python hơn) |
| **Mức B — Pure Rust trừ browser/ML sidecar** | Thêm `audio_chunk` (split FFmpeg), `thumbnail` (image+ab_glyph), `watermark` phần FFmpeg; vẫn gọi Python sidecar cho FunASR/Demucs/Telea/Playwright | +6–12 tuần | Cần bộ regression render/audio test rất dày; nên làm sau khi Mức A chạy production ổn định |
| **Mức C — Toàn bộ 100% Rust (không Python)** | Port FunASR, Demucs, OpenCV Telea/OCR, Playwright automation sang Rust | **6–12+ tháng** | **Không khuyến nghị trong năm nay:** rủi ro parity chất lượng âm thanh/phụ đề/upload rất lớn, lợi ích vận hành không tương xứng |

### Các mốc triển khai đề xuất (nếu chọn Mức A)

1. **R0 (xong):** `pgrust_v3` Control Plane + Postgres schema + Rust/Python Worker SDK + test `SKIP LOCKED`/fencing + migration.
2. **R1:** Đưa Rust worker cho `metadata` + `translate` + `tts` chạy staging; gọi `Hub_Provider` HTTP; đo throughput so với Python workers.
3. **R2:** `final_concat` + `overlay_chunk` (chỉ chuỗi FFmpeg/NVENC, giữ Python cho Telea/OCR) nhận `gpu_slot` từ Governor; kiểm chứng bằng bộ regression fixture trong `review/`, `followup/`.
4. **R3:** `publish` YouTube Data API bằng `reqwest`; giữ Python Playwright cho Facebook/TikTok; upload queue chuyển sang Postgres `upload_entries`.
5. **R4:** Chuyển `monitoring_logger`/`telemetry` sang đọc SQL views; canary 10% → 100%; giữ Python sidecar cho ML/browser đến khi có nhu cầu rất lớn mới cân nhắc Mức B/C.

---

## 4. Lưu Ý Kỹ Thuật Quan Trọng Khi Viết Worker Rust

- **Process kill an toàn:** Mọi tiến trình con FFmpeg/BBDown phải spawn bằng `tokio::process::Command` với `kill_on_drop(true)` (Unix có thể dùng `process_group(0)` + `killpg`), và phải bị hủy khi local deadline hết hạn (`TaskContext::run_guarded` trả `DeadlineExceeded`).
- **Fencing token trong worker:** Không giữ token cũ sau khi retry/reaper thu hồi lease; luôn gửi `(task_id, lease_id, fencing_token)` và xử lý `409 Conflict` (`SdkError::LeaseConflict`) bằng cách bỏ kết quả, không commit.
- **GPU slot Governor hai pha:** Chỉ `acquire_gpu` trước pha Demucs/NVENC và `release_gpu` ngay sau khi xong (không giữ slot khi stream-copy thuần); hỏi `preferred_gpu` nhưng luôn tôn trọng GPU mà Control Plane cấp.
- **Không kết nối DB trực tiếp từ worker:** Worker nhận payload qua lease API, ghi artifact + enqueue `next_items` trong một `commit` nguyên tử; không tự `SELECT`/`UPDATE` bảng `jobs`/`stage_tasks`.
- **Log/observability:** Đẩy log có `task_id`, `lease_id`, `fencing_token`, `gpu_index` để đối chiếu với `stage_events` trong Postgres.

---

## 5. Kết Luận Cho Quyết Định Đại Tu

- Nếu mục tiêu là **ổn định, dễ vận hành, AI agent tự hành**: **Đã đủ và nên dừng ở Mức A (Hybrid)** — Rust cho toàn bộ control plane/state/scheduling/agent API + worker nhẹ; Python cho các module ML/OpenCV/Playwright đã kiểm chứng.
- Nếu muốn giảm số tiến trình Python xuống tối thiểu: **viết Rust worker cho `translate`, `tts`, `metadata`, `final_concat` trước** (đều là HTTP/FFmpeg CLI, không cần model ML mới). Rust Worker SDK đã sẵn sàng tại `pgrust_v3/crates/worker_sdk`.
- **Không nên** viết lại Demucs/FunASR/Telea/Playwright **đồng loạt** chỉ để "đồng bộ ngôn ngữ": chi phí/ rủi ro parity lớn. Tuy nhiên sau deep-dive `05`: không còn là "Rust không làm được" — hãy **PoC + canary từng khối** (`sherpa-onnx` Rust cho STT, `stem-splitter-core`/`charon-audio` cho Demucs, `rusto-rs`/`pure-onnx-ocr` cho OCR, `inpaint` crate cho Telea) sau khi Mức A ổn định, chỉ thay Python baseline khi vượt regression/quality gate. FFmpeg/NVENC/CUDA/cuDNN/weights, provider ngoài, OpenClaw platform và React/Vite vẫn giữ nguyên.
