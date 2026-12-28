# 01 — Bản Đồ Hệ Sinh Thái Các Repo & Thư Mục Liên Quan (Related Repos Ecosystem)

> **Ngày lập:** 2026-12-22  
> **Nguồn dữ liệu & Phạm vi kiểm chứng:** Tổng hợp từ kết quả khảo sát `gh repo list --limit 50` (18 repo của `mtctv99-cmd`) và thư mục cục bộ `C:/Users/MaiThanhChu/Desktop/reup/`.  
> **Trạng thái đối chiếu mã nguồn local:** Tại máy local chỉ có `Autoreup`, `hub-build-copilot-remove` (đã đối chiếu trực tiếp `go.mod`: Go `1.23`, `github.com/gorilla/websocket v1.5.3`, `modernc.org/sqlite v1.36.1`, `gopkg.in/yaml.v3 v3.0.1`), `_postiz`, `_prod`, `_deploy_sticker`, `review`, và `followup`. **Không có bản clone cục bộ** của `Remotedesk`, `Recap_agent`, `producer-owner`, `reupapp`, `Reviewmanhua`, `W2A`, `Gemini2API`, `m365-copilot-provider`, `flim-ai`, `Colab-wan2`, `AI_Flim_Generator`, `Dow_video` — mọi chi tiết về cấu trúc file, line hay dependency của các repo này được ghi nhận theo bản khảo sát GitHub và **chưa kiểm chứng trực tiếp trên file nguồn tại local** (cần clone/kiểm tra trước khi copy pattern hoặc phụ thuộc).  
> **Lưu ý quan trọng:** Không tồn tại repo hay nhánh mang tên `pgrust` trong danh sách 18 repo GitHub hay thư mục cục bộ. Khái niệm **PgRust** là tên kiến trúc mục tiêu mới được tổng hợp để thay thế tầng điều phối Redis/SQLite của `Autoreup`.

---

## 1. Tổng Quan Hệ Sinh Thái

Hệ sinh thái xoay quanh `Autoreup` gồm 5 nhóm chức năng rõ rệt:
1. **Core Pipeline & UI hiện hành:** `Autoreup` (`sever` + `fontend_v3`).
2. **AI / TTS Gateway đang chạy production:** `Hub_Provider` (và bản kế thừa/đối chiếu `W2A`, `Gemini2API`, `m365-copilot-provider`).
3. **Mẫu kiến trúc Rust HTTP/WS nội bộ:** `Remotedesk` (`control-plane/`, `manager/`).
4. **Media / Recap / AI Producer / Desktop Apps lân cận:** `Recap_agent`, `producer-owner`, `reupapp`, `Reviewmanhua`, cụm tạo video AI (`flim-ai`, `Colab-wan2`, `AI_Flim_Generator`, `Dow_video`).
5. **Social Upload & Bằng chứng vận hành production cục bộ:** `_postiz`, `review/`, `_prod/`, `_deploy_sticker/`, `followup/`.

---

## 2. Bản Đồ Chi Tiết Từng Repo & Thư Mục Cục Bộ

### 2.1. `mtctv99-cmd/Autoreup` (Local: `C:/Users/MaiThanhChu/Desktop/reup/Autoreup`)
- **Nhánh/Commit khảo sát:** Nhánh `autoreup-recurrence-20261218` (commit `344b621` bổ sung `sever/core/revisions.py`), có thay đổi cục bộ chưa commit cho Hunter UI và subtitle policy.
- **Tech Stack:** Python (FastAPI, PyAV, OpenCV, FFmpeg, Demucs, FunASR), Redis (Lua CAS), SQLite (`sever.db`), React 19 + Vite + TypeScript (`fontend_v3`).
- **Vai trò:** Server Autoreup lõi (cả Control Plane lẫn Data Plane hiện hành).
- **Phần dùng lại được:**
  - Mô hình trạng thái 3 scope (`job` / `chunk` / `segment` trong `ARCHITECTURE.md` và `contracts.py`, `transitions.py`, `enums.py`).
  - Lõi xử lý media thuần: single-pass FFmpeg + `hwaccel.py` (NVENC/QSV/VAAPI), PyAV `audio_native.py`, `tts_text.py`, `AudioSeparationService`, `STTTranscriber`, `WatermarkVisionService`, `OverlayRenderService`, `QCService`, `TranslationValidator`, `ThumbnailService`, downloaders (`bbdown`, `browser`), `upload_queue` (`quota_budget.py`, `oauth_tokens.py`, `upload_schedule.py`).
  - `fontend_v3` (sau khi sửa lệch contract API và hợp nhất `/api/*` → `/api/v2/*`).
- **Bài học kiến trúc:** Non-CAS Redis `HSET` từng gây race `DONE/FAILED` (`sever-deep-audit-report.md`); Telea inpaint bỏ qua NVENC slot lock gây CUDA OOM (`review/BAO_CAO_REVIEW_PRODUCTION_2026-10-21.md`); SQLite blocking trong async loop; polling & `SCAN`/`LRANGE 0 -1` toàn cục gây nghẽn pipeline.

### 2.2. `mtctv99-cmd/Hub_Provider` (Local: `C:/Users/MaiThanhChu/Desktop/reup/hub-build-copilot-remove`)
- **Tech Stack:** Go 1.23 (`net/http`, `gorilla/websocket`, `modernc.org/sqlite` WAL, `yaml.v3`).
- **Vai trò:** Unified AI/TTS Provider Gateway đang chạy production (`0.1.58`–`0.1.69`). Cấp API thống nhất cho `Autoreup` (`sever/adapters_tts.py`), `Recap_agent` và các client AI.
- **Giao thức kết nối:**
  - OpenAI/Anthropic-compatible HTTP: `/v1/chat/completions`, `/v1/messages`, `/v1/audio/speech`, `/v1/models`.
  - Async TTS & WS hub: `/api/tts/generate`, `/api/tts/jobs/{id}`, `/api/tts/jobs/{id}/audio`, `/api/llm/ws/worker` (Colab WS hub max 8 slots).
- **Phần dùng lại & Tham khảo thiết kế:**
  - **Dùng lại trực tiếp** như dịch vụ gateway độc lập — server Rust mới chỉ đóng vai consumer qua `reqwest` + circuit breaker, tuyệt đối không gộp logic provider vào orchestrator.
  - Tham khảo schema tách bạch `identities` / `credentials` / `credential_secrets` (AES-256-GCM) / `runtime_leases` / `provider_breakers` (`internal/db/schema.sql`), pool 40/60 + sticky session, và `cmd/piper-worker`.
- **Bài học (`AUDIT_3_LEGACY_COMPARISON.md`):** Không cấp nhầm lease khác credential và không trả fake `202` khi thiếu supervisor.

### 2.3. `mtctv99-cmd/Remotedesk` (đặc biệt `control-plane/` và `manager/`)
- **Tech Stack:** Rust (`axum = "=0.7.9"`, `tokio = "=1.44.2"`, `tower = "=0.4.13"`, `rusqlite 0.31`, `ureq`, `ring`, `serde`), Flutter/Sciter.
- **Vai trò:** Repo Rust duy nhất hiện có của chủ sở hữu (miền nghiệp vụ Remote Desktop/Helpdesk, fork từ RustDesk). `control-plane/` và `manager/` là mẫu tham chiếu trực tiếp cho server HTTP/WS bằng Rust.
- **Phần dùng lại được:**
  - Cấu trúc crate standalone (`[workspace]` rỗng ở root) tránh dính build graph không cần thiết.
  - Stack `axum 0.7` + `tokio 1` + `tower` (kèm pattern test integration bằng `Router::oneshot`).
  - SSRF outbound guard (`manager/src/ai.rs`), token hashing SHA-256 + `ring` (`control-plane/src/db.rs`), tách DB short transaction không giữ mutex qua `.await`, và serve static frontend (`include_str!` hoặc `tower-http`).

### 2.4. `mtctv99-cmd/Recap_agent`
- **Tech Stack:** Python (`faster-whisper`, `yt-dlp`, `Pillow`, `numpy`, FFmpeg).
- **Vai trò:** Skill & pipeline CLI dựng video recap tiếng Việt (4–7 phút) và Short 9:16 (57–59.9s) từ transcript/Whisper/grid frames; gọi TTS qua `.env.tts` hoặc `TTS_CONFIG`.
- **Giao thức & Phần dùng lại:** Chạy làm worker/tool ngoại vi cho chế độ recap, nhận lease từ Control Plane. Tái sử dụng `scripts/script_prep.py` (chia mục TTS, Hán Việt `hanviet.py`, đọc số/ngày `vietnamese.py`), `scripts/qa.py` (ASR đối chiếu), `references/tts.md` (chuẩn `/audio/speech` + async polling `TTS_CONFIG`).

### 2.5. `mtctv99-cmd/producer-owner`
- **Tech Stack:** Python 3.11+ (`FastAPI`, `pydantic`, `opencv`, `scenedetect`, `sqlite-vec`, `faster-whisper`).
- **Vai trò:** Platform AI Producer (Hermes Engine) local-first dựng recap anime với Dense Index (T0/T1/T2), Story Agent, Director, Verifier (T3), Editor Core (`EditCommand` + SQLite event log).
- **Phần dùng lại & Ranh giới:**
  - Tham khảo mô hình `docs/DESIGN.md` v0.3: **timeline là Single Source of Truth**, agent chỉ phát `EditCommand` đã validate, **verify-before-place** chống AI bịa cảnh, schema JSON chặt tại `core/schemas/json/*.schema.json`.
  - **Cảnh báo:** `core/queue.py` hiện vẫn dùng SQLite `status='pending'` đơn giản — khi tích hợp vào hệ sinh thái chung cần thay bằng worker nhận lease từ Postgres `FOR UPDATE SKIP LOCKED`.

### 2.6. `mtctv99-cmd/reupapp`
- **Tech Stack:** Python 3.10–3.12 (`FastAPI`, `uvicorn`, `pywebview`, `FunASR`, `Piper`, `Playwright`, FFmpeg).
- **Vai trò:** Ứng dụng desktop độc lập (*Sever Dub Studio Pro*) chạy đủ 8 bước dubbing/overlay trên máy cá nhân (FunASR + Gemini guest + Piper `ngoc_huyen`/TikTok).
- **Phần dùng lại & Ranh giới:** Tham khảo khi đóng gói worker standalone hoặc chế độ offline (`pipeline/step01..step08`, `providers/gemini_stealth.py`, `core/ffmpeg.py` auto NVENC/QSV/AMF). Không ghép trực tiếp vào Control Plane trung tâm.

### 2.7. `mtctv99-cmd/Reviewmanhua`
- **Tech Stack:** Electron + React + TypeScript + Python FastAPI.
- **Vai trò:** Desktop app *MK Studio* cho workflow comic/manhwa (tải, AI crop, viết frame 1-call, SSE, resume TTS/render).
- **Phần dùng lại & Ranh giới:** Không trùng pipeline video dài của `Autoreup`, nhưng tái sử dụng được pattern SSE `EventHub` (`app_backend`), resume TTS/render từ artifact sẵn có, và cấu hình OpenAI-compatible multi-model (`main_model`, `embedding`, `crop_model`).

### 2.8. `mtctv99-cmd/W2A`, `Gemini2API`, `m365-copilot-provider`
- **Tech Stack:** Go (`W2A`, `Gemini2API`), Node/Playwright (`W2A`), Python (`FastAPI`, `Playwright` trong `m365-copilot-provider`).
- **Vai trò:** Các AI provider thế hệ trước, phần lớn đã hợp nhất vào `Hub_Provider` (đối chiếu trong `Hub_Provider/PARITY.md` và `AUDIT_3_LEGACY_COMPARISON.md`).
- **Phần dùng lại & Ranh giới:** Tham khảo cơ chế pool 40/60 + overload borrowing, `X-Session-ID` sticky, queue 10s chống 503 trong `W2A`. Nếu pipeline cần Veo/Imagen/Playwright CDP mà `Hub_Provider` vẫn đánh dấu `501/Contract`, có thể tham chiếu từ `W2A`/`geminigo` qua gateway riêng.

### 2.9. Cụm Video AI & Tải đơn lẻ (`flim-ai`, `Colab-wan2`, `AI_Flim_Generator`, `Dow_video`, và các repo trống)
- **Tech Stack:** Python FastAPI (`flim-ai`, `Dow_video` + Gradio + yt-dlp), TypeScript/Express/WS/SQLite (`Colab-wan2`, `AI_Flim_Generator`).
- **Trạng thái repo:** `FlimAI`, `Reupos`, `editerai` hiện trống/chưa có code. `Dow_video` là tool tải đơn lẻ.
- **Phần dùng lại & Ranh giới:** `Colab-wan2/server.ts` và `flim-ai` minh họa pattern WebSocket Worker Hub + SQLite WAL (`node:sqlite`) cho GPU Colab / Chrome Extension runner (đồng bộ với `Hub_Provider/docs/video-colab.md`). Tách hoàn toàn khỏi Control Plane lõi.

### 2.10. Thư mục Cục Bộ (`_postiz`, `review/`, `_prod/`, `_deploy_sticker/`, `followup/`)
- **`C:/Users/MaiThanhChu/Desktop/reup/_postiz`:** Bản clone của `gitroomhq/postiz-app` (TypeScript/PNPM/Docker), **chưa tích hợp** vào `Autoreup`. Nếu tách hẳn phân hệ upload khỏi `Autoreup`, có thể dùng làm dịch vụ đăng bài đa nền tảng hoặc giữ connector Python (`facebook_uploader.py`, `tiktok_uploader.py`, `youtube_api_uploader.py`) phía sau adapter API chuẩn của Postgres `upload_jobs`.
- **`review/`, `_prod/`, `_deploy_sticker/`, `followup/` (như `followup/sprite-017-local-experiment`):** Lưu bằng chứng sự cố production thực tế của `Autoreup` (NVENC OOM, Telea per-frame bottleneck, early EOF audio gap, sprite overlay). **Bắt buộc giữ lại làm regression fixtures** để kiểm chứng server mới trước khi cắt tải production `117`.

---

## 3. Ma Trận Giao Thức & Ranh Giới Tích Hợp Với Server PgRust Mới

| Thành phần ngoài | Vai trò với Server PgRust | Giao thức kết nối | Ranh giới tích hợp (Boundary Rules) |
|---|---|---|---|
| **PostgreSQL 15/16+** | Single Source of Truth (jobs, stages, leases, GPU slots, config, upload queue, audit views) | `sqlx` (TCP/TLS pool + `LISTEN/NOTIFY`) | Chỉ Rust Control Plane sở hữu migration & schema; Python workers **không** kết nối DB trực tiếp (tránh lặp lại lỗi SQLite rải rác) mà nhận/trả lease qua HTTP/gRPC nội bộ của Control Plane. |
| **`Hub_Provider` (Go)** | Gateway LLM / Translation / TTS / Colab WS | HTTP REST (`/v1/*`, `/api/tts/*`) + WS | Tương tác qua HTTP client có timeout + circuit breaker; không nhúng provider credential/cookies vào Rust Orchestrator. |
| **Python Media Workers (`Autoreup/sever/services/*`)** | Thực thi FFmpeg, Demucs, FunASR, OCR/Telea, QC, Download | Internal Worker API (HTTP/JSON hoặc gRPC: `claim`, `heartbeat`, `complete`, `fail`) | Stateless theo task lease + `fencing_token`; không đọc/ghi Redis blackboard, không tự quản lý queue hay NVENC Redis lock. |
| **`Recap_agent` & `producer-owner`** | Sinh video recap / anime từ kịch bản & timeline | Subprocess hoặc Worker Adapter nhận lease từ Control Plane | Chỉ trả artifact + `EditCommand`/`VerifyReport`; không tự ghi trạng thái job ngoài hợp đồng lease. |
| **Upload Connectors (`upload_queue/*` hoặc `_postiz`)** | Đăng YouTube / Facebook / TikTok + OAuth & Quota | Worker API + `upload_jobs` trong Postgres | Bỏ hoàn toàn drop-folder `data/upload_queue/*/manifest.json` và `fcntl.flock`/`shutil.move`. Mọi chuyển trạng thái upload chạy qua Postgres transaction + Fernet encrypted tokens. |
| **`Autoreup/fontend_v3` (React 19 + Vite)** | Admin Dashboard & Monitor | REST `/api/v2/*` + SSE/WS từ `axum` (`LISTEN/NOTIFY`) | Serve static qua Rust `axum` (`tower-http`); không query nhiều endpoint để đếm trên client; dùng OpenAPI/typed schema thống nhất. |
| **AI Agent / Ops CLI** | Giám sát, chẩn đoán kẹt, điều phối an toàn | `/api/agent/*` (REST JSON) + Postgres read-only views | Agent chỉ đọc SQL views & gọi safe action có idempotency key + audit log; cấm chạy `SCAN`/`KEYS` hay sửa DB trực tiếp. |
