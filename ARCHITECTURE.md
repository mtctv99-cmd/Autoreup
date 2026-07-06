# sever-v2 Architecture & Design Philosophy

> Tài liệu kiến trúc tổng thể — mô tả triết lý thiết kế, quy tắc nghiệp vụ, và cấu trúc hệ thống.

---

## 1. Miền nghiệp vụ (Business Domain)

`sever-v2` là pipeline xử lý media tự động dành cho **content creators muốn đăng tải video đa ngôn ngữ lên nhiều nền tảng** (YouTube, TikTok, Facebook...). Pipeline nhận đầu vào là video gốc + URL, thực hiện:

1. **STT** (Speech-to-Text): Chuyển giọng nói trong video thành text
2. **Translate**: Dịch text sang ngôn ngữ đích
3. **TTS** (Text-to-Speech): Tổng hợp giọng nói mới từ text đã dịch
4. **Overlay**: Ghép TTS + video gốc + phụ đề ASS + ducking background audio → video hoàn chỉnh
5. **Publish**: Đăng tải lên các nền tảng xã hội

Mỗi job là một video cần xử lý. Pipeline đảm bảo **tính nhất quán** (consistent output), **khả năng phục hồi** (resume sau crash), và **kết quả đồng bộ** (A/V sync).

---

## 2. Triết lý thiết kế (Design Philosophy)

### 2.1. Overlay-only pipeline

Hệ thống trước đây có pipeline phức tạp với các stage:
- `video_clip`: cắt video theo segment
- `segment_render`: render từng segment riêng lẻ với smart-sync (pre-slow + adjust)
- `merge`: ghép segments lại → chunk, ghép chunks lại → final

**Vấn đề của segment-level render:**
- Mỗi segment render độc lập → sai số tích lũy → desync
- Smart-sync (tự động scale speed để fit audio) tạo ra output không nhất quán
- Merge stage cần distributed lock để tránh race condition
- Với 200 segments, merge concat 200 files cùng lúc → chậm, tốn tài nguyên
- Retry logic phức tạp cho file-level synchronization

**Giải pháp: Overlay-only pipeline:**
- `overlay_chunk`: Render **cả chunk** thành một video duy nhất với overlays (ASS subtitle, TTS, ducked background)
- `final_concat`: Concat các chunk-level videos → final video
- Bỏ toàn bộ `segment_render`, `merge`, `video_clip`, `qc`

**Lợi ích:**
- Không cần distributed lock (final_concat là stateless, single-worker)
- Không cần retry cho filesystem sync
- A/V sync được xử lý ở chunk-level, không tích lũy sai số
- Output nhất quán: mỗi chunk render đúng một lần, không smart-sync biến dạng
- Đơn giản hóa code: bỏ ~2000 dòng legacy worker code

### 2.2. State scopes (3 cấp độ)

Pipeline có 3 scope cho stage state, phản ánh đơn vị xử lý:

| Scope | Ý nghĩa | Stage thuộc scope |
|-------|---------|-------------------|
| **Job-level** | State tồn tại cho toàn bộ job | `job_init`, `metadata`, `download`, `watermark`, `audio_chunk`, `translate`, `final_concat`, `publish` |
| **Chunk-level** | State tồn tại cho mỗi chunk riêng lẻ | `stt`, `overlay_chunk` |
| **Segment-level** | State tồn tại cho mỗi segment | `tts` |

**Quy tắc:** Mỗi stage chỉ thuộc một scope. Scope quyết định cách stage được resume/recover và cách queue items được tạo ra.

### 2.3. Blackboard-driven architecture

Redis là **single source of truth** cho mọi trạng thái:
- Job state: `job:{job_id}:*`
- Chunk state: `job:{job_id}:chunk:{chunk_index}:*`
- Segment state: `job:{job_id}:chunk:{chunk_index}:segment:{segment_index}:*`
- Run queues: `queue:{stage_name}`
- Worker runtime: `worker:*`, `inflight:*`
- Audit trail: `audit:*`
- Metrics: `metric:*`

**Nguyên tắc:**
1. Worker đọc state từ Redis (qua `BlackboardClient`), không cache local
2. Worker ghi kết quả xuống Redis, không out-of-band state store
3. Chỉ `BlackboardClient` và `transitions.py` mới được mutate state
4. Worker không trực tiếp ghi Redis keys

### 2.4. Worker responsibility boundary

**Mỗi worker chỉ làm một việc:**
- `job_init`: Khởi tạo job fields
- `metadata`: Fetch metadata từ URL
- `download`: Download media về disk
- `audio_chunk`: Tách audio từ video, chia chunks
- `stt`: Speech-to-text
- `translate`: Dịch text
- `tts`: Text-to-speech (segment-level)
- `overlay_chunk`: Render chunk với overlays
- `final_concat`: Concat chunk videos
- `publish`: Đăng tải lên platform

**Cấm:**
- Worker không orchestrate stage khác
- Worker không tự quyết định retry/rollback workflow
- Worker không thay đổi job status (chỉ `BlackboardClient` làm việc này)
- Worker không đọc/ghi state trực tiếp (phải qua blackboard)

### 2.5. Config authority gate

**Mọi biến môi trường chỉ được đọc trong** `sever/config/static.py` và `sever/config/runtime_settings.py`.

**Lý do:**
- Tránh env-var scattered khắp codebase
- Dễ audit (chỉ cần check 2 files)
- Cung cấp type-safe wrappers
- Cho phép test mock dễ dàng

**Lint gate:** `test_config_architecture.py` quét toàn bộ codebase, nếu phát hiện `os.getenv()` / `os.environ.get()` bên ngoài 2 file config → **FAIL**.

---

## 3. State machine rules

### 3.1. Stage state transitions

```
PENDING ──→ RUNNING ──→ DONE
  │             │
  ├──→ SKIPPED  ├──→ FAILED ──→ RETRY_SCHEDULED ──→ RUNNING
  │             │                                  │
  │             └──→ RETRY_SCHEDULED                ├──→ FAILED
  │                                                 └──→ SKIPPED
  └─────────────────────────────────────────→ RETRY_SCHEDULED (via external retry)
```

**Invariants:**
- `DONE` và `SKIPPED` là terminal — không có outgoing transition
- `FAILED` chỉ có thể → `RETRY_SCHEDULED` hoặc `SKIPPED`
- `RETRY_SCHEDULED` → `RUNNING` là transition duy nhất cho phép retry
- Transition trái phép → `InvalidTransitionError`

### 3.2. Job status transitions

```
PENDING ──→ RUNNING ──→ COMPLETED
  │             │            │
  ├──→ CANCELLED ├──→ FAILED │
  │             ├──→ WAITING_RETRY ──→ RUNNING ──→ ...
  │             │         │
  │             ├──→ INTERRUPTED ──→ RUNNING
  │             │              │
  │             └──→ READY_FOR_UPLOAD ──→ UPLOADING ──→ UPLOADED
  │                                              │
  │                                              └──→ UPLOAD_FAILED ──→ UPLOADING
  └──→ CANCELLED
```

### 3.3. Startup hygiene

Khi API/supervisor khởi động:

1. **Sanitize** (`startup/sanitize.py`): Xoá ephemeral keys (`worker:*`, `inflight:*`, `recovery_lock:*`)
2. **Resume** (`startup/resume.py`): Quét job/chunk/segment hashes, tìm stage ở trạng thái `running` nhưng không còn inflight claim live → đánh dấu `retry_scheduled` và requeue

**Điều kiện:** `SEVER_STARTUP_SANITIZE=true` (default), `SEVER_STARTUP_RESUME=true` (default)

### 3.4. Recovery model

`RecoveryWorker` là control-plane worker chạy định kỳ:
- Quét jobs có stage `failed`
- Áp dụng retry policy (cooldown, max retries)
- Rollback nếu cần (dependency chain failure)
- Log audit trail cho mọi hành động

**Recovery không thuộc business worker.** Đây là Rule 7: supervisory boundary.

---

## 4. Pipeline flow chi tiết

```
job_init ──→ metadata ──→ download ──→ audio_chunk
                                              │
                                              ↓
    ┌───────────────────────────────────── chunks ──→ stt ──→ translate ──→ tts
    │                                                                         │
    │                                                                         ↓
    │                                                   overlay_chunk ←── segments done
    │                                                         │
    │                                                         ↓
    │                                                   final_video_chunk
    │                                                         │
    └─────────────────────────────────────────────────────────┘
                                                              │
                                                              ↓
                                                        final_concat
                                                              │
                                                              ↓
                                                          publish
```

**Chi tiết từng stage:**

| Stage | Input | Output | Scope | Ghi chú |
|-------|-------|--------|-------|---------|
| `job_init` | URL, profile | Job hash fields | Job | Tạo job trong Redis |
| `metadata` | Job | URL info (title, duration...) | Job | Fetch từ YouTube API hoặc extract |
| `download` | Job | Video file on disk | Job | Dùng yt-dlp/BBDown |
| `audio_chunk` | Job, video | Audio chunks in Redis | Job | Chia audio theo VAD |
| `stt` | Audio chunk | Text segments | Chunk | FunASR/Whisper |
| `translate` | Text segments | Translated text | Chunk | Google Translate/DeepL |
| `tts` | Text segment | Audio file | Segment | F5-TTS/CapCut |
| `overlay_chunk` | Chunk (video + TTS + segments) | Rendered chunk video | Chunk | ASS subs + ducking bg |
| `final_concat` | All chunk videos | Final video | Job | FFmpeg concat |
| `publish` | Final video | Published to platforms | Job | YouTube/TikTok/Facebook |

---

## 5. No-transcript regions

**Định nghĩa:** Khoảng thời gian STT không detect được speech. Trong các region này, original audio được giữ ở volume thấp (ducking, default -30dB), và **không có subtitle**.

**Lịch sử:** Trước đây gọi là "gap" segments. Đổi tên thành "no_transcript" để phản ánh đúng bản chất:
- Không phải gap (thiếu audio), mà là audio không có transcript
- STT false positives (âm thanh nền, filler words) thuộc loại này
- Giải pháp: filter short segments (< threshold) → no_transcript

**Tác động đến pipeline:**
- `stt` không tạo segments cho no-transcript regions
- `overlay_chunk` đọc segment indices để biết region nào có transcript, region nào no-transcript
- No-transcript region: original audio ở -30dB, SUBTITLES_OFF
- Transcript region: TTS audio + optional vocal removal, subtitles ON

---

## 6. Vocal removal (tính năng optional)

**Mục đích:** Khi có TTS voiceover, loại bỏ giọng nói gốc ở region đã được dịch, thay bằng TTS.

**Cơ chế:**
- Dùng Demucs-based separation (HTDemucs model)
- Chỉ áp dụng cho region có TTS (transcript region)
- Original speech stripped → TTS overlay nghe rõ hơn
- No-transcript region: giữ nguyên original audio

**Kích hoạt:** Render profile field `remove_vocals: bool`

---

## 7. Anti-drift rules

Để tránh kiến trúc xuống cấp, áp dụng các rule sau:

### Rule 1: Broken state authority
❌ Viết state trực tiếp vào Redis bằng raw `hset`/`set` ngoài blackboard
✅ Luôn qua `BlackboardClient` và `transitions.py`

### Rule 2: Expanded worker responsibility
❌ Worker đọc state của stage khác → quyết định action
✅ Worker chỉ đọc input, produce output, emit next queue item

### Rule 3: API drift into orchestration
❌ API route gọi worker methods, start/stop stage, v.v.
✅ API chỉ đọc state, expose data. Orchestration do supervisor + queue.

### Rule 4: Fragmented configuration
❌ os.getenv() rải rác khắp codebase
✅ Config tập trung tại `sever/config/static.py` và `runtime_settings.py`

### Rule 5: Scope violation
❌ Job-level stage đọc chunk-level data trực tiếp
✅ Worker chỉ access data trong scope của nó (job-level worker đọc job fields, chunk-level worker đọc chunk fields, etc.)

---

## 8. Testing philosophy

### Backend tests
- Dùng fake/in-memory Redis doubles cho unit tests (chạy nhanh, không cần Redis)
- Integration tests (`test_integration.py`) coverage: pipeline contract, restart/resume, recovery matrix, dedup
- Worker tests: test `_process_item()` với mock data
- Config architecture test (`test_config_architecture.py`): lint gate cho env-var

### Frontend tests
- Vitest + React Testing Library
- API layer tests (mock fetch)
- Component tests

**Rule:** Mọi thay đổi về stage name, queue payload, state transition → PHẢI update contracts và tests cùng lúc.

---

## 9. Observability

### Metrics
- Worker duration, processed count, error count
- Queue depth per stage
- Job throughput (created, completed, failed)

### Audit trail
- Mọi state transition được log qua `audit:*` keys
- Worker heartbeat: `worker:{name}:heartbeat` với timestamp
- Job log: log entries per job qua `LogService`

### Health check
- API endpoint `/health`: Redis connectivity + worker runtime status
- Worker runtime: actual vs desired count

---

## 10. Data model (Redis keys)

### Job
```
job:{job_id} → Hash {
    status: str (PENDING|RUNNING|COMPLETED|FAILED|...)
    source_url: str
    title: str
    created_at: str (ISO datetime)
    updated_at: str (ISO datetime)
    {stage}_state: str (PENDING|RUNNING|DONE|FAILED|...)
    ... (stage-specific fields)
}
```

### Chunk
```
job:{job_id}:chunk:{chunk_index} → Hash {
    {stage}_state: str
    ... (chunk-specific fields)
}
```

### Segment
```
job:{job_id}:chunk:{chunk_index}:segment:{segment_index} → Hash {
    {stage}_state: str
    text: str
    src_text: str
    start: float
    end: float
    duration: float
    start_ms: float
    end_ms: float
    duration_ms: float
    t_start: float
    t_end: float
    ... (stage-specific fields)
}
```

### Queues
```
queue:{stage_name} → List [item_json, ...]
```

### Worker control
```
sv2:worker-control:{worker_name} → Hash {
    desired_count: str (int)
    ... (runtime settings)
}
```

### Runtime (ephemeral — bị sanitize khi startup)
```
worker:{name}:{instance_id} → Hash (heartbeat + metadata)
inflight:{stage}:{job_id}:{item_id} → String (TTL-based claim)
```

---

## 11. Glossary

| Thuật ngữ | Ý nghĩa |
|-----------|---------|
| **Job** | Một video cần xử lý, đơn vị công việc cao nhất |
| **Chunk** | Một phần của video, chia theo VAD (voice activity detection) |
| **Segment** | Một phần của chunk, ứng với một utterance/transcript |
| **Stage** | Một bước trong pipeline (stt, translate, ...) |
| **Scope** | Cấp độ state (job/chunk/segment) |
| **Blackboard** | Redis-based shared state — source of truth |
| **No-transcript** | Region không có transcript (trước đây gọi là "gap") |
| **Overlay** | Render chunk với tất cả effects (subs, audio, ducking) |
| **Final concat** | Ghép các chunk videos thành final video |
| **Smart-sync** | (Legacy) Auto-speed video để fit audio — đã bỏ |
