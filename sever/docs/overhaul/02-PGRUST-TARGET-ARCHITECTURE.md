# 02 — Kiến Trúc Mục Tiêu PgRust (Postgres + Rust Control Plane + Stateless Python Media Workers)

> **Ngày lập:** 2026-12-22 (Đã rà soát & bổ sung DDL, Fencing per-stage/language, GPU Governor hai pha, Series Barrier, Agent Safety)  
> **Mục tiêu:** Thay thế hoàn toàn tầng điều phối phân mảnh `Redis Blackboard + Lua CAS + SQLite + manifest.json + RecoveryWorker/Observer` của `sever_v2` bằng **PostgreSQL (Single Source of Truth)** + **Rust Control Plane** + **Python Media Workers phi trạng thái (stateless)** tái sử dụng toàn bộ lõi xử lý FFmpeg/AI đã kiểm chứng.

---

## 1. Bức Tranh Tổng Thể & Nguyên Tắc Kiến Trúc

```text
┌───────────────────────────┐      HTTP/REST + SSE/WS       ┌──────────────────────────────┐
│  Autoreup/fontend_v3      │◄──────────────────────────────►│  Rust Control Plane (axum)   │
│  & AI Agent / Ops CLI     │   (Scoped RBAC + Strict CORS)  │  - Priority Scheduler        │
└───────────────────────────┘                                │  - Tiered Backpressure       │
                                                             │  - NVENC/Demucs GPU Governor │
┌───────────────────────────┐      HTTP/OpenAI + WS         │  - Lease Reaper & Classifier │
│  Hub_Provider (Go)        │◄──────────────────────┐        │  - Internal Worker API       │
└───────────────────────────┘                       │        └──────────────┬───────────────┘
                                                    │                       │ sqlx (ACID + SKIP LOCKED
                                                    │                       │       + LISTEN/NOTIFY)
┌───────────────────────────────────────────────────┴──────┐                ▼
│           Stateless Python Media Workers                 │ ┌──────────────────────────────┐
│  (pg_worker_sdk: claim/heartbeat/gpu-acquire/complete)   │ │   PostgreSQL 15/16+ (SSOT)   │
│  - Local deadline watchdog -> killpg / Job Object        │ │  - jobs + *_language_states  │
│  - FFmpegRunner + hwaccel + OverlayRenderService (Telea) │ │  - stage_tasks (SKIP LOCKED) │
│  - AudioSeparationService (resident Demucs multi-GPU)    │ │  - stage_revisions           │
│  - STTTranscriber (FunASR) / Translation / TTS / Thumb   │ │  - gpu_slots / gpu_health    │
│  - Downloaders & Upload Connectors (YT/FB/TT/_postiz)    │ │  - series_locks / upload     │
└──────────────────────────────────────────────────────────┘ │  - config / secrets / views  │
                                                             └──────────────────────────────┘
```

### 5 Bất Biến Bắt Buộc (Non-Negotiable Invariants)
1. **Một Nguồn Sự Thật Duy Nhất (Single Source of Truth):** Mọi trạng thái pipeline (`job`, `chunk`, `segment`, kèm bảng con theo `language`), hàng đợi `stage_tasks`, revision theo từng `(stage, language)`, slot GPU, cấu hình (`settings`, `render_profiles`, `upload_targets`), `browser_profiles`, `playlists`, `short_film_sources`, `upload_entries`, `youtube_quota_budgets`, và `hunter_actions` nằm trong **PostgreSQL**. Không còn Redis Blackboard, không còn `sever.db` SQLite, không còn `manifest.json` trên drop-folder.
2. **Tách Bạch Control Plane (Rust) vs Data Plane (Python):** Python worker **không** kết nối trực tiếp Postgres hay Redis để đọc/ghi trạng thái, **không** giữ `inflight` rồi `sleep()` chờ backpressure, và **không** tự quyết định lịch GPU hay recovery.
3. **Mọi Chuyển Pha Là ACID + Fencing Token + Local Deadline Kill:** Mỗi lần claim task đều tăng đơn điệu `fencing_token` (`BIGINT`). Mọi thao tác heartbeat/complete/fail/GPU acquire từ worker đều phải khớp `(lease_id, fencing_token)`. Song song, worker bắt buộc tự chạy local deadline timer (`lease_expires_at - safety_margin`) để kill cả process group nếu mất liên lạc với Control Plane.
4. **Không Còn `SCAN` / `KEYS` / `LRANGE 0 -1` Toàn Cục:** Mọi truy vấn lập lịch, dọn lease hết hạn, đếm thống kê UI, barrier series và chẩn đoán AI Agent đều đi qua SQL indexed hoặc Postgres Views.
5. **Tài Sản Thuần Được Tái Sử Dụng 100%:** Giữ nguyên các hàm thuần và engine media trong `Autoreup/sever/` (`transitions.py`, `recovery/classifier.py`, `core/ffmpeg.py`, `core/audio_native.py`, `services/overlay_render_service.py`, `adapters_stt.py`, `services/audio_separation_service.py`, `services/qc_service.py`, ...).

---

## 2. Tầng PostgreSQL (Single Source of Truth) & SQL DDL Cốt Lõi

### 2.1. Chuẩn Hóa Storage Path (Xóa Bỏ Hardcode `/media/reup/...`)
Thay vì hardcode `/media/reup/output1`, `/media/reup/output2`, `/media/reup/Data_sv4/SVRV/sever_v2/...` (`static.py:352-353`, `monitoring_logger.py:10,41`, `artifacts.py:67-72`), Postgres lưu **Logical Storage URI**:
- `storage_roots` (hoặc cấu hình mount map trên node): ánh xạ `volume_id` (vd: `out_primary`, `out_spillover`, `series_store`, `scratch`) tới đường dẫn mount thực tế của từng host/OS.
- Mọi cột path trong DB (`output_rel_dir`, `artifact_rel_path`) lưu dạng `(volume_id, relative_path)` hoặc `vol://<volume_id>/<relative_path>` để worker giải mã theo cấu hình mount tại node chạy, không phụ thuộc đường dẫn cứng một máy.

### 2.2. SQL DDL Chuẩn Hóa 3 Scope, Multi-Language, Revisions & Hàng Đợi

```sql
-- 1) Job-level & Per-language Job States
-- Chỉ chứa stage đơn trị ở job-scope; các stage thuộc LANGUAGE_STATE_STAGES
-- (contracts.py:91: translate, final_concat, publish) nằm ở bảng con job_language_states.
CREATE TABLE jobs (
    job_id              TEXT PRIMARY KEY,
    source_url          TEXT NOT NULL,
    source_id           TEXT,
    content_type        TEXT NOT NULL DEFAULT 'video', -- 'video' | 'short_film' | 'playlist'
    series_key          TEXT,
    episode_number      INT,
    title               TEXT NOT NULL DEFAULT '',
    original_title      TEXT NOT NULL DEFAULT '',
    status              TEXT NOT NULL DEFAULT 'pending',
    is_paused           BOOLEAN NOT NULL DEFAULT false, -- Tách pause khỏi JobStatus để không phá VALID_JOB_TRANSITIONS
    orchestrator        TEXT NOT NULL DEFAULT 'pgrust', -- 'sever_v2' | 'pgrust' (phục vụ Strangler Fig)
    source_language     TEXT NOT NULL DEFAULT 'zh',
    target_languages    JSONB NOT NULL DEFAULT '["vi"]'::jsonb,
    render_profile_id   TEXT NOT NULL DEFAULT '0',
    voice_id            TEXT,
    target_channels     JSONB NOT NULL DEFAULT '[]'::jsonb,
    series_title_reuse  BOOLEAN NOT NULL DEFAULT false,
    output_volume_id    TEXT,
    output_rel_dir      TEXT,
    num_chunks          INT NOT NULL DEFAULT 0,
    priority_boost      INT NOT NULL DEFAULT 0,
    edit_revision       BIGINT NOT NULL DEFAULT 0,

    -- Single-valued job stages (job_init..audio_chunk + thumbnail hợp nhất)
    job_init_state      TEXT NOT NULL DEFAULT 'pending',
    metadata_state      TEXT NOT NULL DEFAULT 'pending',
    download_state      TEXT NOT NULL DEFAULT 'pending',
    watermark_state     TEXT NOT NULL DEFAULT 'pending',
    audio_chunk_state   TEXT NOT NULL DEFAULT 'pending',
    thumbnail_state     TEXT NOT NULL DEFAULT 'pending',

    created_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX idx_jobs_status ON jobs (status) WHERE status NOT IN ('completed', 'uploaded', 'cancelled');
CREATE INDEX idx_jobs_series_ep ON jobs (series_key, episode_number) WHERE series_key IS NOT NULL;

CREATE TABLE job_language_states (
    job_id                  TEXT NOT NULL REFERENCES jobs(job_id) ON DELETE CASCADE,
    language                TEXT NOT NULL,
    translated_title        TEXT NOT NULL DEFAULT '',
    translate_state         TEXT NOT NULL DEFAULT 'pending',
    final_concat_state      TEXT NOT NULL DEFAULT 'pending',
    publish_state           TEXT NOT NULL DEFAULT 'pending',
    final_video_rel_path    TEXT,
    full_series_rel_path    TEXT,
    queued_for_upload       BOOLEAN NOT NULL DEFAULT false,
    updated_at              TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (job_id, language)
);

-- 2) Chunk-level & Per-language Chunk States
-- Bổ sung đủ translate_state (recovery_worker.py:555,573) và overlay_chunk_state/path theo ngôn ngữ.
CREATE TABLE job_chunks (
    job_id              TEXT NOT NULL REFERENCES jobs(job_id) ON DELETE CASCADE,
    chunk_index         INT NOT NULL,
    stt_state           TEXT NOT NULL DEFAULT 'pending',
    audio_rel_path      TEXT,
    video_rel_path      TEXT,
    vocals_rel_path     TEXT,
    duration_ms         INT,
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (job_id, chunk_index)
);

CREATE TABLE job_chunk_language_states (
    job_id                  TEXT NOT NULL,
    chunk_index             INT NOT NULL,
    language                TEXT NOT NULL,
    translate_state         TEXT NOT NULL DEFAULT 'pending',
    overlay_chunk_state     TEXT NOT NULL DEFAULT 'pending',
    overlay_chunk_rel_path  TEXT,
    updated_at              TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (job_id, chunk_index, language),
    FOREIGN KEY (job_id, chunk_index) REFERENCES job_chunks(job_id, chunk_index) ON DELETE CASCADE
);

-- 3) Segment-level & Per-language Segment States
-- Giữ đầy đủ text, start/end, manual_source_text, edit_revision, translated, manual_translation, tier (translate_worker.py:176-203, revisions.py:60).
CREATE TABLE chunk_segments (
    job_id              TEXT NOT NULL,
    chunk_index         INT NOT NULL,
    segment_index       INT NOT NULL,
    start_sec           DOUBLE PRECISION NOT NULL,
    end_sec             DOUBLE PRECISION NOT NULL,
    source_text         TEXT NOT NULL DEFAULT '',
    manual_source_text  TEXT,
    edit_revision       BIGINT NOT NULL DEFAULT 0,
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (job_id, chunk_index, segment_index),
    FOREIGN KEY (job_id, chunk_index) REFERENCES job_chunks(job_id, chunk_index) ON DELETE CASCADE
);

CREATE TABLE chunk_segment_language_states (
    job_id              TEXT NOT NULL,
    chunk_index         INT NOT NULL,
    segment_index       INT NOT NULL,
    language            TEXT NOT NULL,
    translated_text     TEXT NOT NULL DEFAULT '',
    manual_translation  TEXT,
    tier_used           TEXT NOT NULL DEFAULT '',
    tts_state           TEXT NOT NULL DEFAULT 'pending',
    duration_ms         INT,
    raw_audio_ref       TEXT,
    tts_audio_rel_path  TEXT,
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (job_id, chunk_index, segment_index, language),
    FOREIGN KEY (job_id, chunk_index, segment_index) REFERENCES chunk_segments(job_id, chunk_index, segment_index) ON DELETE CASCADE
);

-- 4) Revision độc lập theo từng (job_id, stage, language) (thay revision:{stage} ở revisions.py:64)
-- Rollback tts:en chỉ tăng revision của (job_id, 'tts', 'en') và các stage downstream của 'en',
-- KHÔNG làm mất hiệu lực task hợp lệ đang chạy song song như thumbnail hay overlay_chunk:vi.
CREATE TABLE stage_revisions (
    job_id              TEXT NOT NULL REFERENCES jobs(job_id) ON DELETE CASCADE,
    stage               TEXT NOT NULL,
    language            TEXT NOT NULL DEFAULT '', -- '' cho stage không phân ngôn ngữ
    revision            BIGINT NOT NULL DEFAULT 0,
    PRIMARY KEY (job_id, stage, language)
);

-- 5) Hàng đợi nguyên tử & Lease Fencing
CREATE TABLE stage_tasks (
    id                  BIGSERIAL PRIMARY KEY,
    job_id              TEXT NOT NULL REFERENCES jobs(job_id) ON DELETE CASCADE,
    stage               TEXT NOT NULL,
    scope_type          TEXT NOT NULL, -- 'job' | 'chunk' | 'segment'
    item_key            TEXT NOT NULL, -- vd: 'job1' | 'job1:c0:vi' | 'job1:c0:s3:vi'
    language            TEXT NOT NULL DEFAULT '',
    chunk_index         INT,
    segment_index       INT,
    task_revision       BIGINT NOT NULL DEFAULT 0,
    status              TEXT NOT NULL DEFAULT 'pending', -- 'pending'|'leased'|'done'|'failed'|'dead_letter'|'cancelled'
    priority_score      DOUBLE PRECISION NOT NULL DEFAULT 0,
    run_after           TIMESTAMPTZ NOT NULL DEFAULT now(),
    lease_id            UUID,
    fencing_token       BIGINT NOT NULL DEFAULT 0,
    leased_by           TEXT,
    lease_expires_at    TIMESTAMPTZ,
    heartbeat_at        TIMESTAMPTZ,
    retry_count         INT NOT NULL DEFAULT 0,
    last_error_code     TEXT,
    last_error_msg      TEXT,
    payload             JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX uq_stage_tasks_active_rev
    ON stage_tasks (stage, item_key, task_revision)
    WHERE status IN ('pending', 'leased');
CREATE INDEX idx_stage_tasks_claim
    ON stage_tasks (stage, priority_score DESC, run_after ASC, created_at ASC)
    WHERE status = 'pending';
CREATE INDEX idx_stage_tasks_expired
    ON stage_tasks (lease_expires_at)
    WHERE status = 'leased';
CREATE INDEX idx_stage_tasks_job_stage
    ON stage_tasks (job_id, stage, status);

-- 6) GPU Slot Governor, Health & Short Film Series Barriers
CREATE TABLE gpu_slots (
    gpu_index           INT NOT NULL,
    slot_kind           TEXT NOT NULL, -- 'nvenc' | 'demucs' | 'image_gen'
    slot_no             INT NOT NULL,
    task_id             BIGINT REFERENCES stage_tasks(id) ON DELETE SET NULL,
    lease_id            UUID,
    fencing_token       BIGINT,
    worker_id           TEXT,
    expires_at          TIMESTAMPTZ,
    PRIMARY KEY (gpu_index, slot_kind, slot_no)
);
CREATE INDEX idx_gpu_slots_avail
    ON gpu_slots (slot_kind, gpu_index)
    WHERE lease_id IS NULL;

CREATE TABLE gpu_health (
    gpu_index           INT PRIMARY KEY,
    device_name         TEXT NOT NULL DEFAULT '',
    vram_mb             INT,
    oom_cooldown_until  TIMESTAMPTZ,
    last_error          TEXT,
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE short_film_series_locks (
    series_key          TEXT NOT NULL,
    language            TEXT NOT NULL,
    holder_lease_id     UUID NOT NULL,
    fencing_token       BIGINT NOT NULL,
    worker_id           TEXT NOT NULL,
    expires_at          TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (series_key, language)
);
```

### 2.3. Các Bảng Config, Upload, Quota, Hunter & Audit
- **Cấu hình & Credentials:** `settings` (JSONB versioned + `activation_history`), `render_profiles` (`id`, `name`, `config JSONB` gồm `final_speed`, sticker/subtitle settings như `final_concat_worker.py:376`), `upload_targets` (`id`, `platform`, `language`, `final_speed`, `schedule_config JSONB` như `final_concat_worker.py:358`), `providers`, `provider_secrets` (mã hóa AES-256-GCM/Fernet kèm `key_id`, API trả `api_key_set: bool`), `browser_profiles` (hợp nhất cấu hình + trạng thái runtime `login_required`, `cookies_valid`, `youtube_upload_blocked`, `health`), `tts_voices`, `playlists`, `short_film_sources`, `youtube_oauth_tokens`.
- **Upload & Quota:** `upload_entries` (`id`, `job_id`, `channel_id`, `platform`, `language`, `status`, `scheduled_at`, `artifact_rel_path`, `metadata JSONB`, `retry_count`, `last_error`), `youtube_quota_budgets` (`channel_id`, `date_key`, `used_count`). Thay thế hoàn toàn `data/upload_queue/*/manifest.json` + `fcntl.flock`/`renameat2`/`shutil.move`.
- **Audit & Security:** `stage_transitions_audit` (append-only ghi mọi chuyển pha bởi `worker` / `reaper` / `admin` / `agent`), `api_tokens` (SHA-256 token hash + `role` RBAC), `source_hunter_history`, `hunter_actions` (chuyển từ bảng ngoài schema & RAM sang Postgres).

### 2.4. Claim & Commit Nguyên Tử Bằng `FOR UPDATE SKIP LOCKED` + Fencing Token
**Claim task (có kiểm tra `is_paused = false` ở `jobs`):**
```sql
WITH picked AS (
    SELECT t.id
    FROM stage_tasks t
    JOIN jobs j ON j.job_id = t.job_id
    WHERE t.stage = $1
      AND t.status = 'pending'
      AND t.run_after <= now()
      AND j.is_paused = false
    ORDER BY t.priority_score DESC, t.created_at ASC
    FOR UPDATE OF t SKIP LOCKED
    LIMIT $2
)
UPDATE stage_tasks t
SET status = 'leased',
    lease_id = $3,
    fencing_token = t.fencing_token + 1,
    leased_by = $4,
    lease_expires_at = now() + ($5::int * interval '1 second'),
    heartbeat_at = now(),
    updated_at = now()
FROM picked
WHERE t.id = picked.id
RETURNING t.*;
```
**Commit kết quả & đẩy stage kế tiếp trong 1 Transaction ACID:**
1. `UPDATE stage_tasks SET status = 'done', updated_at = now() WHERE id = $task_id AND status = 'leased' AND lease_id = $lease_id AND fencing_token = $fencing_token RETURNING job_id, task_revision;` (nếu `0 rows` → worker bị stale, reject `409 Conflict`).
2. Kiểm tra `stage_revisions` khớp `task_revision`; cập nhật bảng scope tương ứng (`jobs` / `job_language_states` / `job_chunks` / `job_chunk_language_states` / `chunk_segments` / `chunk_segment_language_states`) theo ma trận `VALID_STAGE_TRANSITIONS`.
3. Tra `stage_revisions` của stage kế tiếp rồi `INSERT INTO stage_tasks (...) ON CONFLICT DO NOTHING` (xóa bỏ vĩnh viễn lỗi `emit_next` bị nuốt ở `stage_worker_base.py:716-723` và lỗi `TranslateWorker` ghi state trước enqueue ở `translate_worker.py:213-227`).
4. `INSERT INTO stage_transitions_audit (...)` và `SELECT pg_notify('pipeline_events', ...);`.

### 2.5. Read-Only Views Cho AI Agent & Dashboard
- `v_monitor_overview`: Trả về trong **1 query** tổng số job theo từng `status`, số lượng `stage_tasks` theo `(stage, status)`, số worker active, tình trạng `gpu_slots` theo `(gpu_index, slot_kind)`, và thống kê `upload_entries` (thay thế bão 10 request/8s từ `MonitorPage.tsx`).
- `v_job_progress`: Tính `%` hoàn thành theo `job_chunks`, `job_chunk_language_states`, `chunk_segment_language_states` cho Priority Scheduler và `JobDetailPage`.
- `v_stuck_tasks`: Lọc theo index các task `leased` quá hạn, `retry_count > 0`, hoặc `pending` chờ upstream.
- `v_agent_diagnostic_summary`: Tổng hợp trạng thái chẩn đoán cho AI Agent không cần `SCAN`.

---

## 3. Tầng Rust Control Plane (`axum` + `tokio` + `sqlx`)

### 3.1. Stack, Encryption Key & Bảo Mật API
- **Crate Stack:** Tham khảo cấu trúc workspace standalone ở `Remotedesk/control-plane/` (lưu ý chỉ mới khảo sát qua GitHub, chưa đối chiếu local): `axum = "0.7"`, `tokio = "1"`, `tower` / `tower-http`, `sqlx` (`postgres`, `runtime-tokio`, `migrate`), `serde`, `uuid`, `sha2`, `aes-gcm` (hoặc `ring`), `reqwest` (kèm SSRF outbound guard).
- **Quản lý Encryption Key (`provider_secrets`, `youtube_oauth_tokens`):**
  - Dùng `SEVER_MASTER_KEY` (khóa 32-byte đọc từ biến môi trường hoặc secret file `0600` ngoài DB, hỗ trợ `key_id` rotation). Dữ liệu nhạy cảm mã hóa AES-256-GCM trước khi ghi Postgres; API chỉ trả `api_key_set: bool`.
- **RBAC & Strict CORS (Thay thế `SEVER_API_KEY` đơn & `allow_origins=["*"]` tại `app.py:326,349`):**
  - Tách 5 role token (hash SHA-256 trong `api_tokens`): `admin`, `operator`, `agent_readonly`, `agent_operator`, `worker_internal`.
  - CORS sử dụng allowlist cấu hình qua `SEVER_CORS_ORIGINS` (mặc định chỉ origin quản trị nội bộ, bỏ `allow_origins=["*"]`).

### 3.2. Priority Scheduler & Tiered Backpressure
- **Điểm ưu tiên động (`priority_score`):**
  $$\text{priority\_score} = W_{\text{stage}} + W_{\text{progress}} \times \text{completion\_ratio} + W_{\text{boost}} - W_{\text{fair\_penalty}}$$
  - `W_stage`: `publish > final_concat > thumbnail > overlay_chunk > tts > translate > stt > audio_chunk > watermark > download > metadata > job_init`.
  - Video sắp xong (`completion_ratio` cao) tự động vượt lên hoàn tất để giải phóng pipeline & disk.
  - `W_fair_penalty` theo `job_id` ngăn một job hàng trăm segment chiếm trọn `tts`/`overlay_chunk`.
- **Tiered Backpressure Tại Admission / Claim:**
  - `job_init`/`download` kiểm tra tổng active jobs và tổng backlog `tts + overlay_chunk` trong Postgres trước khi cấp lease (job sắp xong ở `final_concat`/`publish` không bao giờ bị chặn — **xóa Head-of-Line blocking**).
  - `translate`/`tts` kiểm tra high/low watermark của `overlay_chunk` tại Scheduler (hysteresis); nếu đầy thì tạm giữ ở `pending` không cấp lease (worker rảnh tự chuyển sang lấy task `overlay_chunk` hoặc `final_concat` thay vì `sleep()` ôm `inflight` lock).

### 3.3. NVENC & GPU Slot Governor Hai Pha (Không DB Write Churn)
Khắc phục triệt để nhược điểm cấp slot từ đầu task dài và DB write churn khi poll:
1. **Không cấp `gpu_slots` lúc `claim` task:** Với `overlay_chunk`, `final_concat`, `audio_chunk`, `watermark`, `download`, `thumbnail`, worker claim task trước để chạy pha chuẩn bị CPU/OCR/probe (hoặc `final_concat` stream-copy `reencode=False` hoàn toàn không đụng NVENC).
2. **Acquire / Release theo pha (`POST /internal/workers/gpu/acquire` & `release`):**
   - Ngay trước pha GPU (`slot_kind = 'demucs'` hoặc `'nvenc'` hoặc `'image_gen'`), worker gọi `acquire` kèm `(task_id, lease_id, fencing_token, slot_kind)`.
   - Control Plane chạy 1 lệnh `UPDATE` nguyên tử chọn slot trống từ `gpu_slots` trên GPU có `gpu_health.oom_cooldown_until IS NULL OR <= now()` (ưu tiên GPU ít tải nhất — cho phép Demucs phân bổ đa GPU thay vì ép `gpu_index=0`).
   - **Chống DB write churn:** Nếu hết slot, Control Plane **không** update `stage_tasks.run_after`; Control Plane giữ một in-memory `tokio::sync::Notify` theo `slot_kind` và trả `503 Retry-After` (hoặc giữ long-poll tới khi có slot giải phóng / timeout ngắn).
   - Khi worker gửi task heartbeat (`POST /internal/workers/heartbeat`), Control Plane gia hạn đồng thời cả `stage_tasks.lease_expires_at` lẫn `gpu_slots.expires_at` (và `short_film_series_locks.expires_at`) trong 1 transaction.
3. **Seed `gpu_slots` & GPU Telemetry:**
   - Khi Control Plane khởi động (hoặc GPU node đăng ký), đọc topology GPU khai báo (`gpu_nodes` / `SEVER_GPU_SLOTS_CONFIG` hoặc `nvidia-smi -L` 1 lần lúc boot ở background task) để seed các dòng trong `gpu_slots` theo `(gpu_index, slot_kind, slot_no)`.
   - **Lưu ý thông số production `117`:** Cấu hình chính xác số GPU, VRAM và `max_nvenc_sessions` trên từng GPU của máy `117` cần được khảo sát thực tế trước khi chốt giá trị seed (xem Mục 6).

### 3.4. Lease Reaper, Rollback Nguyên Tử & Series Barriers
- **Lease Reaper:** Quét định kỳ mỗi vài giây theo index `idx_stage_tasks_expired` (`lease_expires_at < now()`), dọn đồng thời các `gpu_slots` và `short_film_series_locks` mồ côi, rồi áp dụng rule thuần từ `Autoreup/sever/recovery/classifier.py` để requeue (`run_after` backoff + jitter) hoặc đánh dấu `dead_letter`.
- **Phân biệt Forward Transitions vs Privileged Rollback:**
  - Tại `Autoreup/sever/core/transitions.py:32-40`, `VALID_STAGE_TRANSITIONS` coi `StageState.DONE` là terminal (`set()`), và `VALID_JOB_TRANSITIONS` (`:46-77`) không có trạng thái `PAUSED`.
  - Do đó Rust Control Plane tách rõ:
    - **Forward Worker Path:** Kiểm tra nghiêm ngặt `VALID_STAGE_TRANSITIONS` (worker không bao giờ tự lùi một stage đã `DONE`).
    - **Privileged Rollback Path (Reaper / Admin / Approved Agent):** Thực thi hàm Postgres ACID riêng: tăng `stage_revisions` cho `(job_id, target_stage, language)` và các stage downstream của ngôn ngữ đó, reset các bảng state mục tiêu/downstream về `pending`, cancel các task `pending`/`leased` cũ, insert task rollback mới, và ghi `stage_transitions_audit`.
    - **Pause Job:** Dùng cột boolean `jobs.is_paused` để giữ nguyên ma trận `VALID_JOB_TRANSITIONS` chuẩn xác.
- **Short Film Series Barrier & Publish Ordering Trong Postgres:**
  - **Series Concat Barrier (`final_concat_worker.py:491-649`):** Thay khóa Redis `full_series:{series}:{lang}` bằng `short_film_series_locks`; thay vòng lặp O(N) `get_all_job_ids()` + `Path.exists()` bằng SQL check trên `jobs` + `job_language_states` + `watcher_queue_items` + `short_film_sources.excluded_episodes` xác minh đủ tập liên tiếp `1..N` và không còn item pending ở watcher trước khi concat `full_series`.
  - **Publish Episode Ordering (`publish_worker.py:708-745`):** Thay Redis ZSET `series_episodes_key` bằng SQL check trên `jobs` (`series_key`, `episode_number < current`) + `job_language_states` để giữ tập `N` chờ các tập trước sẵn sàng.

### 3.5. Đặc Tả Internal Worker API (`/internal/workers/*`)
Tất cả endpoint nội bộ yêu cầu token role `worker_internal` và chạy JSON qua HTTP/1.1 hoặc HTTP/2 keep-alive:
- `POST /internal/workers/claim`: Input `{ worker_id, node_id, stages[], max_tasks, capabilities }`. Trả về danh sách task đã lease `{ task_id, lease_id, fencing_token, lease_ttl_secs, job_revision, stage, item_key, language, payload, resolved_config, input_paths }` hoặc `204 No Content` (hỗ trợ `?wait_ms=15000` long-poll đánh thức bằng `PgListener` / `tokio::sync::Notify` thay vì busy-poll `0.25s`).
- `POST /internal/workers/heartbeat`: Input `{ task_id, lease_id, fencing_token, progress_pct }`. Gia hạn đồng bộ `stage_tasks.lease_expires_at`, `gpu_slots.expires_at`, `short_film_series_locks.expires_at`. Trả `200 OK` (`{ lease_expires_at }`) hoặc `409 Conflict` (`obsolete_lease` / `obsolete_revision` → worker kill subprocess ngay).
- `POST /internal/workers/gpu/acquire` & `POST /internal/workers/gpu/release`: Input `{ task_id, lease_id, fencing_token, slot_kind, preferred_gpu? }`. Trả `{ gpu_index, slot_no }` hoặc `503 Retry-After`.
- `POST /internal/workers/complete`: Input `{ task_id, lease_id, fencing_token, artifacts, state_updates, next_items }`. Control Plane thực thi trong 1 ACID transaction. Trả `409 Conflict` nếu fencing mismatch.
- `POST /internal/workers/fail`: Input `{ task_id, lease_id, fencing_token, error_kind, error_code, error_message, gpu_index? }`. Phân loại `error_kind`:
  - `transient` → tăng `retry_count`, đặt `run_after = now() + backoff`.
  - `nvenc_capacity` → **không** trừ `retry_count` (sửa lỗi bọc `RuntimeError` ở `overlay_chunk_worker.py:441-445`), đặt `run_after` ngắn.
  - `gpu_oom` → đánh dấu `gpu_health[gpu_index].oom_cooldown_until = now() + cooldown` (chỉ GPU bị OOM, **không** khóa toàn host), giải phóng `gpu_slots`, requeue lên GPU khác.
  - `permanent` → chuyển `failed` / `dead_letter` và dừng retry.

### 3.6. AI Agent Tool API & Ranh Giới An Toàn
- **Read Endpoints (`/api/agent/views/*`, role `agent_readonly`):** Đọc `v_monitor_overview`, `v_job_progress`, `v_stuck_tasks`, `v_agent_diagnostic_summary`, `stage_transitions_audit`.
- **Safe Action Endpoints (`/api/agent/actions/*`, role `agent_operator`):**
  - Chỉ cho phép các action có kiểm soát: `requeue_task`, `pause_job`, `resume_job`, `release_gpu_cooldown`, `rollback_job_stage`.
  - **Blast-Radius Cap & Rate Limit:** Middleware giới hạn tối đa `N` request mutate/phút (vd `10 req/phút`) và mỗi call chỉ tác động tối đa `1` `job_id` hoặc `1` `task_id` (cấm wildcard/batch delete).
  - **Human-Approval Gate:** Các action rủi ro cao (ví dụ rollback job đã `DONE`/`published`, xóa dữ liệu, hoặc reset toàn bộ series) tạo bản ghi `pending_approval` cần `admin`/`operator` xác nhận trước khi thực thi.
  - Bắt buộc `idempotency_key` + `reason`, ghi nhận vào `agent_audit_log` và `stage_transitions_audit`.

---

## 4. Tầng Python Media Workers & Ranh Giới Dịch Vụ Lân Cận

### 4.1. `pg_worker_sdk.py` & Local Deadline Watchdog
Để chống triệt để tình trạng worker chạy quá hạn lease khi rớt mạng hoặc Control Plane restart (không chỉ trông chờ `409 Conflict` ở heartbeat):
- Ngay khi nhận task với `lease_ttl_secs`, SDK đặt `local_deadline = time.monotonic() + max(5, lease_ttl_secs - safety_margin_secs)`.
- Một thread/task watchdog song song kiểm tra mỗi giây: nếu `time.monotonic() >= local_deadline` **hoặc** heartbeat lỗi/timeout liên tiếp vượt ngưỡng **hoặc** nhận `409 Conflict`, watchdog lập tức **hủy toàn bộ cây tiến trình con** (`os.killpg(pgid, signal.SIGKILL)` trên Linux khi spawn với `start_new_session=True`, hoặc Windows Job Object `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE` / `TerminateJobObject` trên Windows), dọn file scratch cục bộ của task và thoát khỏi tác vụ.

### 4.2. Tái Sử Dụng & Tối Ưu Hóa Các Engine Media Hiện Có
- **Demucs (`services/audio_separation_service.py`):** Chạy resident model trên từng GPU được cấp bởi GPU Governor (không khóa `sever_demucs_gpu0.lock`, không spawn `sys.executable` nạp lại `htdemucs` từng chunk).
- **Audio Chunk (`services/audio_chunk_service.py`):** Đẩy audio chunk sang `stt` ngay sau khi cắt xong, chạy song song với video chunking.
- **Multi-language `translate` (bảo toàn ngữ cảnh `prev_translated[-20:]`):**
  - Song song hóa theo đơn vị `(job_id, language)` thay vì `(job_id, chunk_index, language)` làm mặc định — mỗi ngôn ngữ chạy trên một worker độc lập nhưng giữ đúng thứ tự chunk trong ngôn ngữ đó để truyền `prev_translated[-20:]` và neighbor windows (`translate_worker.py:279-309`) không làm gãy mạch dịch!
  - Nếu muốn tăng tốc thêm cho video rất dài: thiết kế riêng chế độ 2 pha (Pass 1 trích `glossary` + tóm tắt toàn bộ; Pass 2 chạy song song các chunk với glossary đã chốt + ngữ cảnh cố định 2 câu trước/sau).
- **TTS (`adapters_tts.py`, `tts_worker.py`):** Giữ batch synthesis 25 item tới `Hub_Provider`, song song hóa hậu kỳ QC + đo thời lượng bằng PyAV in-process (`audio_native.av_audio_duration` thay `ffprobe` từng segment) và gửi kết quả batch 1 lần qua `/internal/workers/complete`.
- **Overlay & Final Concat (`overlay_render_service.py`, `core/ffmpeg.py`):** Giữ single-pass ASS/ducking + Telea inpaint + `hwaccel.py`; gộp các pass trung gian của `FinalConcatWorker` để giảm số lần re-encode và ghi scratch disk.
- **Thumbnail (`thumbnail_service.py`, `thumbnail_vision_service.py`):** Hợp nhất `ThumbnailWorker` về `pg_worker_sdk` (dùng `httpx.AsyncClient`), xóa nhánh queue/Lua riêng.
- **Hunter & OpenClaw Runner (`hunter.py:322-330`, `static.py:972-973`):** Hiện `hunter.py` spawn subprocess Python trỏ tới `/home/reup/.openclaw/agents/hunter/workspace` (`channel_manager.py`, `playlist_filter.py`). Trong PgRust, bảng `source_hunter_history` và `hunter_actions` chuyển về Postgres; phần gọi OpenClaw workspace phải được đóng gói sau một **Hunter Runner Adapter / Sidecar** tách biệt (giao tiếp qua HTTP nội bộ có allowlist script/tham số thay vì để web API spawn trực tiếp script workspace ngoài), và dần thay thế logic lọc playlist/channel bằng service chuẩn trong repo.

---

## 5. Danh Mục Thông Số Cần Khảo Sát Trước Trên Production `117`

Trước khi điền giá trị mặc định vào migration seed `gpu_slots`, `storage_roots` và ngưỡng backpressure cho giai đoạn Cutover, đội dev/vận hành **bắt buộc đo đạc trực tiếp trên máy production `117`** (không suy đoán):
1. **Phần cứng GPU:** Số lượng GPU vật lý, tên model từng GPU (vd RTX 3080 / 3060 Ti được nhắc trong comment `process_manager.py:210`), dung lượng VRAM mỗi GPU, và giới hạn `SEVER_MAX_NVENC_SESSIONS` thực tế cho phép trên từng GPU.
2. **Biến môi trường đang bật trên `117`:** Giá trị thực tế của `SEVER_HWACCEL`, `SEVER_RENDER_GPU`, `SEVER_ALLOW_FFMPEG_CPU_FALLBACK`, `SEVER_BACKPRESSURE_CHUNK_THRESHOLD`, `MAX_ACTIVE_PIPELINE_JOBS`, `STT_DEVICE`, và các biến `HUB_PROVIDER` / `TTS`.
3. **Storage & Mountpoints:** Các đường dẫn mount thực tế (`/media/reup/output1`, `/media/reup/output2`, spillover, scratch, shared disk giữa worker nếu có multi-host) để điền chính xác vào `storage_roots`.
4. **OpenClaw Hunter:** Xác nhận `117` có đang bật Hunter bridge trỏ `/home/reup/.openclaw/agents/hunter/workspace` hay chạy qua standalone `18091` (`hunter_standalone.py`), để chọn chiến lược bọc sidecar hay di trú hoàn toàn.
