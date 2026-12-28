# 03 — Lộ Trình Đại Tu Theo Mô Hình Strangler Fig (Strangler Migration Plan)

> **Ngày lập:** 2026-12-22 (Đã rà soát sửa cơ chế Shadow/Cutover chống split-brain Redis↔Postgres và hiệu đính contract `JobDetailPage.tsx`)  
> **Nguyên tắc sống còn:** Không Big-Bang Rewrite và **tuyệt đối không cắt nửa vời từng stage trên cùng một job giữa Redis và Postgres** (tránh split-brain với `RecoveryWorker`). Hệ thống **production `117`** tiếp tục vận hành ổn định trên `sever_v2` trong suốt quá trình xây dựng; khi chuyển lưu lượng sẽ cắt theo **đơn vị Job / Source canary hoàn chỉnh end-to-end**, có kiểm soát dùng chung GPU và rollback nhanh.

---

## 1. Chiến Lược Strangler Fig Không Split-Brain

```text
[Hiện tại: Production 117]
  fontend_v3 ─► FastAPI (sever_v2) ─► Redis Blackboard + sever.db + manifest.json

[Giai đoạn 1 & 2: Dựng nền PgRust + Cắt Read/Config/Analytics (Không đụng luồng chạy job 117)]
  fontend_v3 ─► Rust API Gateway
                   ├── Config/Profiles/Playlists/ShortFilms/Analytics ─► PostgreSQL (SSOT)
                   └── Live Pipeline Job Mutations & Reads (tạm thời) ─► Proxy về FastAPI sever_v2 (117)

[Giai đoạn 3 & 4: Canary End-to-End theo Job/Source (100% tách biệt Redis vs Postgres)]
  Job cũ / Nguồn 90% ──► sever_v2 (Redis Blackboard) ──► Workers sever_v2 ──┐ (Chia sẻ GPU qua
  Job Canary / Mới   ──► PgRust (PostgreSQL SSOT)    ──► Stateless Workers ─┴─► GPU Governor chung)

[Giai đoạn 5: Cutover 100% & Decommission sever_v2]
  100% Jobs & Sources ──► PgRust + PostgreSQL + Stateless Python Workers
```

> **Vì sao KHÔNG cắt từng stage trên cùng 1 job (ví dụ `translate`+`tts` ở Postgres trong khi `stt` và `overlay_chunk` vẫn ở Redis)?**
> 1. `RecoveryWorker` (`recovery_worker.py:518-680`) quét toàn bộ `job:*` trên Redis; nếu stage giữa không cập nhật Redis nó sẽ tưởng bị kẹt/rơi và tự re-enqueue lại, tạo split-brain.
> 2. `events:pipeline` (`events.py:16-55`) chỉ chứa metadata chuyển pha (`job_id`, `stage`, `status`, `actor`, `ts`, `chunk/segment_index`, `error_*`), **không** chứa payload nội dung job/chunk/segment hay `manifest.json`, nên không thể dựng shadow SSOT thay cho `sever_v2` khi `sever_v2` vẫn đang ghi Redis/disk.
> 3. Cơ chế backpressure tầng `translate`/`tts` dựa trên độ sâu `overlay_chunk` chỉ chính xác khi cả chuỗi stage của job đó nằm trên cùng một Postgres queue.

---

## 2. Các Giai Đoạn Triển Khai Chi Tiết

### Giai Đoạn 0 — Baseline, Regression Fixtures, Khảo Sát Máy `117` & Hotfix An Toàn
- **Mục tiêu:** Bảo vệ production `117` ổn định, thu thập đủ thông số phần cứng thực tế của `117` và đóng gói regression fixtures.
- **Công việc:**
  1. **Khảo sát thông số production `117`:** Đo đạc thực tế số GPU, model GPU, VRAM, `SEVER_MAX_NVENC_SESSIONS` mỗi GPU, các biến môi trường đang bật, mountpoints `/media/reup/...`, và trạng thái Hunter OpenClaw (xem danh mục ở `02-PGRUST-TARGET-ARCHITECTURE.md §5`).
  2. **Hotfix an toàn trên `117` (không đổi Redis/SQLite schema):** Ngưng gọi `Autoreup/sever/monitoring_logger.py` (`KEYS` trên Redis live), kiểm soát perimeter mạng cho endpoint `GET /api/providers/` (hiện lộ `api_key` plaintext ở `crud.py:656-660`).
  3. **Đóng gói Regression Fixtures:** Từ `review/`, `_prod/`, `_deploy_sticker/`, `followup/sprite-017-local-experiment/` tạo bộ test kiểm chứng cho NVENC OOM theo từng GPU, Telea + overlay GPU slot, và early EOF / audio gap.
- **Điều kiện qua giai đoạn:** Có bảng thông số phần cứng `117` xác thực và bộ fixture chạy tự động trên staging.

---

### Giai Đoạn 1 — Dựng Postgres SSOT + Rust Control Plane Skeleton + Config/Analytics Mirror
- **Mục tiêu:** Triển khai nhân Rust + Postgres với đầy đủ DDL và unit/integration test, chưa đụng vào luồng thực thi job trên `117`.
- **Công việc:**
  1. **Khởi tạo Rust Workspace (`axum 0.7` + `tokio` + `sqlx`):**
     - Triển khai toàn bộ migrations Postgres theo DDL tại `02-PGRUST-TARGET-ARCHITECTURE.md §2.2`: `jobs`, `job_language_states`, `job_chunks`, `job_chunk_language_states`, `chunk_segments`, `chunk_segment_language_states`, `stage_revisions`, `stage_tasks`, `stage_transitions_audit`, `gpu_slots`, `gpu_health`, `short_film_series_locks`, `render_profiles`, `upload_targets`, `upload_entries`, `youtube_quota_budgets`, `api_tokens`, `source_hunter_history`, `hunter_actions`, cùng các Views `v_*`.
     - Port logic thuần từ `Autoreup/sever/core/transitions.py` (lưu ý tách rõ Forward Path vs Privileged Rollback Path vì `DONE` là terminal trong `VALID_STAGE_TRANSITIONS:38` và dùng `is_paused` cho pause) và `Autoreup/sever/recovery/classifier.py`, kèm test đối chiếu 1:1 với bản Python.
  2. **Di trú dữ liệu tĩnh & danh mục (SQLite/Redis → Postgres):**
     - Viết tool đồng bộ có kiểm chứng cho `settings`, `render_profiles`, `upload_targets`, `providers` + `provider_secrets` (mã hóa AES-256-GCM bằng `SEVER_MASTER_KEY`), `browser_profiles`, `tts_voices`, `playlists` (đối soát & gộp sạch phần chia đôi giữa SQLite `/api/playlists` và Redis `/api/v2/playlists`), `short_film_sources`, `youtube_oauth_tokens`.
  3. **Read-Only Telemetry/Audit Mirror (chỉ phục vụ Analytics & Audit lịch sử):**
     - Đẩy bản sao `events:pipeline` (`events.py:16-55`) vào bảng lịch sử/telemetry trên Postgres để phục vụ thống kê & đối soát (không dùng bảng shadow này làm nguồn đọc trạng thái live của job đang chạy trên `sever_v2`).
- **Điều kiện qua giai đoạn:** 100% migrations + `Router::oneshot` + Postgres concurrency tests (`SKIP LOCKED`, `fencing_token` reject `409`, `stage_revisions` độc lập theo ngôn ngữ) pass.

---

### Giai Đoạn 2 — Hợp Nhất Contract API / `fontend_v3` & Cắt Tầng Đọc/Config Không Gây Split-Brain
- **Mục tiêu:** Sửa dứt điểm toàn bộ lỗi contract giữa Backend và `fontend_v3`, giảm bão N+1 trên `117`, và chuyển dần nhóm endpoint **tĩnh / danh mục** sang Postgres SSOT; riêng trạng thái job đang chạy trên `sever_v2` tiếp tục đọc thẳng từ `sever_v2` (qua adapter tổng hợp, không đọc shadow thiếu payload).
- **Công việc:**
  1. **Rust API Gateway đứng trước (Reverse Proxy + Static `fontend_v3`):**
     - Áp dụng RBAC scoped tokens (`api_tokens`) và strict CORS (`SEVER_CORS_ORIGINS`), loại bỏ `allow_origins=["*"]` (`app.py:349`).
     - Chuyển các endpoint danh mục sang Postgres SSOT (đồng bộ ngược tạm nếu `sever_v2` còn đọc, hoặc cắt hẳn các endpoint chỉ phục vụ UI/admin): `/api/providers/*` (trả `api_key_set: bool`, **bỏ plaintext `api_key`**), `/api/v2/voices/*` (sửa `POST /api/v2/voices/test` khớp request `{ voice_id, text }` và binary/URL audio), `/api/v2/playlists/*` (bỏ route `/api/playlists/*` chia đôi).
  2. **Sửa triệt để Contract `fontend_v3` & Endpoint tổng hợp cho `sever_v2`:**
     - **Sửa `JobDetailPage.tsx` (`JobDetailPage.tsx:23-42,229-251`) & `GET /api/v2/jobs/{id}` (`jobs.py:169-184,313`, `api.py:133-163`):**
       - Lưu ý kỹ thuật: `build_pipeline_meta` (`jobs.py:169-184`) hiện **không** có trường `stages`, còn `build_job_detail_payload` (`:313`) trả `job_stage_states` với key dạng `{stage}_state` cho `JOB_STAGES` (thiếu `stt`, `tts`, `overlay_chunk`). Đồng thời `STAGE_ORDER` (`JobDetailPage.tsx:23-34`) đang **thiếu `watermark` và `thumbnail`** so với `PIPELINE_STAGES` (`contracts.py:53-56`) + `factory.py:152-158`, và `StageIcon` (`:40-41`) kiểm tra `"completed"`/`"success"` thay vì `"done"` (`StageState.DONE`).
       - Hành động: Bổ sung hợp đồng trả đủ 12 stage (gồm `watermark`, `thumbnail`, `stt`, `tts`, `overlay_chunk` + trạng thái theo ngôn ngữ từ `job_language_states` / `sever_v2` fields), trả đủ `original_title`, `translated_title`, `recovery`, `voice_id`, `num_chunks`, `series_title_reuse`, `output_dir`, `final_video_path`, `target_channels`, và `AuditRecord.error_message`; cập nhật `JobDetailPage.tsx` (`STAGE_ORDER` đủ 12 stage, `StageIcon` hỗ trợ `"done"`, đọc đúng schema mới).
     - **Sửa `AnalyticsPage.tsx` & Điều hướng bị đứt:** Sửa schema response tương thích `/metrics` hoặc endpoint analytics mới, thêm liên kết `/analytics` và `/settings/history` trên `Header.tsx:25-34`, gắn route cho `LogsPage.tsx` trong `App.tsx:27-46` (và sửa nút View Logs ở `JobDetailPage.tsx:387`).
     - **Dẹp bão truy vấn N+1 trên `MonitorPage`:** Tạo 1 endpoint `/api/v2/monitor/overview` (cho job PgRust đọc từ `v_monitor_overview`, cho job `sever_v2` đọc từ 1 helper cached/pipeline không dùng `SCAN` + không mở SQLite per-manifest) thay cho 10 request `/api/v2/jobs?limit=1` mỗi 8s; bỏ gọi các endpoint `/api/*` legacy trùng lặp trong `fontend_v3/src/lib/api.ts`.
     - **Sửa lỗi vận hành phát sinh ở API/Upload:** Sửa `NameError` thiếu `logger` ở `upload_queue.py:23` và chuẩn hóa xóa cascade khi `delete_short_film` (`short_films.py:184`) nếu vẫn còn job trên `sever_v2`.
- **Điều kiện qua giai đoạn:** 0 lỗi schema ở `JobDetailPage`, `AnalyticsPage`, `VoicesTest`, `Providers`; không còn `api_key` plaintext trên API; Monitor tải dữ liệu trong 1 request.

---

### Giai Đoạn 3 — Xây Bộ Stateless Python Workers & Kiểm Chứng End-to-End Trên Staging (PgRust Only)
- **Mục tiêu:** Hoàn thiện `pg_worker_sdk.py` và đóng gói toàn bộ 12 stage (`job_init`..`publish`, bao gồm `thumbnail`) + `upload_entries` chạy hoàn toàn trên PgRust trước khi đưa bất kỳ lưu lượng thật nào từ `117` vào.
- **Công việc:**
  1. **Xây `pg_worker_sdk.py`:**
     - Giao tiếp `/internal/workers/claim` (long-poll `wait_ms`), `heartbeat`, `gpu/acquire`, `gpu/release`, `complete`, `fail`.
     - Tích hợp **Local Deadline Watchdog** (`local_deadline = lease_ttl - margin`) tự `os.killpg` / Windows Job Object kill cả process group khi quá hạn hoặc nhận `409 Conflict`.
  2. **Đóng gói các Stateless Media Workers (tái sử dụng 100% lõi thuần):**
     - `thumbnail` hợp nhất về chuẩn `stage_tasks` (xóa `queue:thumbnail` raw & Lua riêng, dùng `httpx.AsyncClient`).
     - `translate`, `metadata`, `thumbnail` chạy song song theo `(job_id, language)` (bảo toàn ngữ cảnh `prev_translated[-20:]` theo từng ngôn ngữ).
     - `tts` giữ batch 25 item qua `Hub_Provider`, song song hóa QC + đo duration bằng PyAV `audio_native.av_audio_duration` (bỏ spawn `ffprobe` per-segment).
     - `audio_chunk` tách cắt audio gửi `stt` ngay; `AudioSeparationService` (Demucs) chạy resident model đa GPU nhận `gpu_index` từ GPU Slot Governor (bỏ `sever_demucs_gpu0.lock` và bỏ spawn subprocess per-chunk).
     - `overlay_chunk` & `final_concat` tái sử dụng `OverlayRenderService` (single-pass + Telea) & `FFmpegRunner`, dùng GPU Slot Governor hai pha (`gpu/acquire` trước pha Demucs/NVENC, `gpu/release` ngay sau pha GPU, không giữ slot khi stream-copy `reencode=False`), gộp các pass trung gian ở `FinalConcatWorker`, dùng `short_film_series_locks` + SQL barrier cho `full_series`.
     - `publish` & `upload_queue` dùng SQL series ordering barrier + `upload_entries` + `youtube_quota_budgets` trong Postgres (bỏ drop-folder `manifest.json`, `fcntl.flock`, `renameat2`, `shutil.move`).
     - `hunter` tách runner OpenClaw sau sidecar adapter riêng, lưu lịch sử & action vào Postgres (`source_hunter_history`, `hunter_actions`).
- **Điều kiện qua giai đoạn:** Chạy hoàn chỉnh các job mẫu đa ngôn ngữ, short-film series nhiều tập, video YouTube bật Demucs, và upload test trên môi trường staging PgRust 100% không cần Redis hay SQLite.

---

### Giai Đoạn 4 — Shadow GPU Co-Existence, Chaos Testing & Canary Cutover End-to-End Trên `117`
- **Mục tiêu:** Đưa PgRust vào chạy song song trên production `117` bằng **điều tuyến theo đơn vị Job / Source hoàn chỉnh end-to-end** (zero mid-job split-brain), vừa giữ các job cũ của `sever_v2` chạy hết tới `publish` vừa tăng dần tỷ lệ canary sang PgRust.
- **Cơ chế dùng chung GPU an toàn trong giai đoạn chạy song song:**
  - Nếu `sever_v2` và `PgRust` cùng chạy trên host GPU `117`, bắt buộc phân vùng rõ quota NVENC/Demucs (ví dụ: chia tĩnh số `gpu_slots` tối đa của PgRust theo tỷ lệ canary, hoặc gắn một shim nhẹ trong `sever_v2` gọi cùng GPU Governor endpoint của Rust Control Plane cho slot lock trong thời gian chuyển tiếp) để tránh 2 hệ thống cùng mở vượt trần `SEVER_MAX_NVENC_SESSIONS` gây CUDA OOM.
- **Chaos & Load Test Bắt Buộc Trước Khi Mở Rộng Canary:**
  1. **Kill worker đột ngột (`SIGKILL`) & Ngắt mạng tới Control Plane:** Xác nhận local deadline watchdog tự kill process con FFmpeg/Demucs, Lease Reaper thu hồi trong `< 5s`, task cũ trả kết quả trễ bị `fencing_token` chặn với `409 Conflict`, **0 double-done / double-upload**.
  2. **Backlog > 1.000 segment + > 500 chunk + job nhỏ sắp xong:** Xác nhận job sắp xong (`final_concat`/`publish`) vượt lên hoàn tất nhanh, không bị Head-of-Line blocking, không còn kẹt ngưỡng `llen > 128` hay giới hạn 32 segment/30s.
  3. **Giả lập GPU OOM trên 1 GPU:** Chỉ GPU đó vào `gpu_health.oom_cooldown_until`, GPU khác tiếp tục nhận slot bình thường; lỗi `nvenc_capacity` không làm mất retry budget.
  4. **Rollback một ngôn ngữ (`tts:en`) khi ngôn ngữ khác (`overlay_chunk:vi`, `thumbnail`) đang chạy:** Xác nhận `stage_revisions` độc lập giúp `vi` và `thumbnail` hoàn thành bình thường trong khi `en` rollback sạch trong 1 transaction.
- **Lộ trình tăng tải Canary trên `117`:**
  - `10%` job mới / nguồn short-film/playlist thử nghiệm chạy 100% end-to-end trên PgRust → nâng lên `50%` → `100%` job mới (các job cũ trên `sever_v2` drain tự nhiên tới `completed`/`uploaded`).
  - Trong suốt quá trình canary, nếu có sự cố nghiêm trọng: đổi flag định tuyến nguồn mới về `sever_v2` để rollback luồng nhập job trong `< 1 phút`.

---

### Giai Đoạn 5 — Tiêu Chí Nghiệm Thu & Gỡ Bỏ Hoàn Toàn `sever_v2`
Chỉ được phép tắt `sever_v2` trên production `117` và xóa code legacy khi **tất cả 6 cổng nghiệm thu (Acceptance Gates)** sau đạt 100%:

| Hạng mục | Tiêu chí nghiệm thu bắt buộc |
|---|---|
| **1. Zero-Stuck & Tính đúng đắn** | Chạy 100% lưu lượng production `117` trên PgRust liên tục tối thiểu **7 ngày**: 0 job kẹt không lý do, 0 gap xuyên stage (`stt`→`translate`→`tts`→`overlay_chunk`→`final_concat`→`publish`), 0 double-publish, 0 series ghép thiếu tập. |
| **2. Hiệu năng & Loại bỏ Redis/SQLite bottleneck** | 0 lệnh `SCAN`/`KEYS`/`LRANGE 0 -1` (Redis Blackboard không còn dùng trong hot path); Monitor overview `< 50ms`; 0 lỗi `sqlite3.OperationalError: database is locked` hay `NameError`. |
| **3. An toàn GPU & NVENC** | 100% NVENC và Demucs qua GPU Governor hai pha; Demucs phân bổ đa GPU; OOM 1 GPU không khóa GPU còn lại; không còn tiến trình FFmpeg/Demucs zombie chạy quá hạn lease. |
| **4. Parity & Bảo mật API/UI** | 100% màn hình `fontend_v3` hoạt động đúng contract (`JobDetailPage` đủ 12 stage + `done`, `AnalyticsPage`, `VoicesTest`, `LogsPage`, `UploadQueuePage`, `HunterPage`, `ShortFilmsPage`, `PlaylistsPage`); `api_key` không bao giờ trả plaintext; RBAC token & strict CORS hoạt động. |
| **5. AI Agent & Rollback an toàn** | Agent chỉ dùng scoped token, qua rate-limit/blast-radius cap và human-approval gate cho tác vụ rủi ro; toàn bộ chaos tests pass 100%. |
| **6. Dọn dẹp Legacy** | Sau 7 ngày ổn định 100% không rollback: ngưng `RecoveryWorker`, `tts_gap_reconciler`, `stuck_job_sweeper`, `series_doctor`, `PipelineObserverWorker`, `ProcessWorkerManager`, tắt Redis Blackboard, archive `sever.db` và `data/upload_queue/*/manifest.json`. |
