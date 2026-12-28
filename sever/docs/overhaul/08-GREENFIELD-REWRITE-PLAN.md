# 08 — Kế Hoạch Viết Mới Hoàn Toàn (Greenfield Rewrite) Trên Máy Local + WSL2

> **Ngày:** 2026-12-22
> **Mục tiêu:** Dựng hệ mới hoàn toàn (`reup_next`, dùng `pgrust_v3` làm nền control plane) chạy song song với `sever_v2`, test/debug trên Windows host + WSL2 Ubuntu bằng chính cấu hình provider của production (nhưng tách biệt dữ liệu/secret), **upload để cuối cùng**.
> **Không đụng production 117** trong quá trình viết/test; mọi thao tác production sau này (deploy/canary/cutover) phải được duyệt riêng.
> **Khung triển khai:** [09 — Khung Rust + PostgreSQL](09-RUST-POSTGRES-FOUNDATION.md) chốt ranh giới code, quyền ghi DB và giao dịch; tài liệu này giữ lộ trình.

---

## 1. Phạm Vi & Nguyên Tắc

1. **Viết mới runtime trong `pgrust_v3/`, không sửa runtime `sever_v2`:** lấy `sever/` làm baseline hành vi, không bê lớp Redis tương thích sang hệ mới. Giữ React/Vite; nối một API mới có version qua adapter frontend.
2. **PostgreSQL 16 sở hữu trạng thái và tham chiếu artifact:** job/chunk/segment/lane, task, lease, revision, sự kiện, cấu hình nghiệp vụ. File media ở volume dữ liệu, không lưu blob video trong DB. Không dual-write Redis/SQLite/manifest.
3. **Rust sở hữu điều phối và luồng stage; worker chỉ xử lý stage:** HTTP lease API; tái dùng FFmpeg/NVENC và adapter AI nguyên bản khi cần parity. PoC STT ONNX chạy đối chiếu, không chặn E2E đầu tiên.
4. **Luồng chính:** intake, metadata, nguồn được phép, phân tích hình và audio, STT, dịch/TTS theo lane, overlay, ghép final. Thumbnail là nhánh có trạng thái riêng; không buộc làm lại final khi thumbnail lỗi. V1 dừng ở `ready_local` theo lane với final đã kiểm tra; chưa chạy `publish`, bridge, queue upload, browser session hoặc lịch đăng. Export manifest local chỉ nếu có nhu cầu đọc ngoài hệ; không là nguồn sự thật.
5. **Provider:** giữ cấu hình không nhạy cảm tương đương production (model, thứ tự fallback, timeout, batch, giọng), mock mặc định. Smoke live dùng credential lab do người vận hành cấp, giới hạn quota/chi phí; không sao chép credential, session hoặc DB 117. Provider ngoài không bị sửa.
6. **Một job, một hệ sở hữu.** Nếu cutover được duyệt sau này, rollback routing áp dụng cho job mới; job đang chạy drain hoặc xử lý qua quy trình bàn giao có kiểm chứng riêng.

---

## 2. Môi Trường Dev/Test

| Thành phần | Thiết lập |
|---|---|
| Host | Windows 11, 20 logical CPU, 32 GB RAM, GTX 1050 Ti 4 GB (driver 582.78), Docker Desktop 29.1.3 |
| Runtime chính | WSL2 Ubuntu (đã cài, đang Running): Rust toolchain, Python 3.11 venv, FFmpeg, PostgreSQL 16 qua Docker/local |
| GPU/CUDA | Kiểm tra `nvidia-smi` trong WSL2 trước Phase 0. Nếu CUDA/NVENC qua WSL không ổn định: test logic/CPU trong WSL, smoke GPU/NVENC chạy trên Windows host hoặc dành cho staging 117; giữ `provider= cpu` fallback cho unit test |
| Ổ đĩa | C: còn ~85 GB → chỉ giữ fixture/output test ngắn, dọn artifact thường xuyên; không copy dữ liệu production vào C: |
| Database | Postgres 16 riêng trong WSL2, DB test dùng project/volume riêng, migrations có version; không kết nối DB/Redis 117 |
| Secret/provider config | Profile lab lấy thông số không nhạy cảm từ production; credential lab inject qua secret file/env ngoài git. Không đồng bộ `.env`, bản dump hoặc cookie; live tắt mặc định |
| Fixtures | Video được phép dùng (zh/vi/en, có/không chữ cứng, nhiều lane, nhiều FPS), WAV/TTS mẫu, baseline `sever_v2`; mock fixture không chứa payload/secret production |

---

## 3. Kiến Trúc Chốt Cho Bản Viết Mới

### 3.1 Control Plane (Rust)
- Kế thừa `pgrust_v3`: priority scheduler, near-complete ưu tiên, `FOR UPDATE SKIP LOCKED`, fencing, rollback nguyên tử theo stage/language, GPU slot governor hai pha, reaper.
- Bổ sung cần làm:
  - Auth/token/RBAC cho API nội bộ + worker token; worker registration/heartbeat.
  - Long-poll `wait_ms` cho claim; pause/resume job; series lock (`short_film_series_locks`).
  - Artifact/storage service (path layout cấu hình được, cleanup guard, checksums).
  - Settings/providers API (secret reference hoặc mã hoá; không trả plaintext qua API).
  - Metrics/Prometheus, structured log kèm `job_id/stage/lease_id/fencing_token`.
  - API tương thích cho `fontend_v3` (jobs, progress, logs, queue, settings, playlists).

### 3.2 Worker Runtime & Stage Workers
- Handler riêng cho từng stage, không cần service riêng cho từng handler. Ban đầu một control plane, PostgreSQL, pool worker CPU/media và pool GPU khi cần. Worker có thể giữ model warm nhưng không sở hữu trạng thái job. Fencing chặn kết quả cũ; completion idempotent, deadline monotonic và hủy cả process group phải làm riêng.
- Thứ tự hiện thực:
  1. Job từ file fixture đã được phép sử dụng; metadata và download URL được phép bổ sung sau, sau khi có đường đi end-to-end bằng file local.
  2. `audio_chunk` và phân tích watermark/phụ đề tách nhau nếu cùng chỉ cần video nguồn. Overlay chờ kết quả cả hai khi policy yêu cầu; không tự bỏ watermark khi bước này lỗi.
  3. `stt` (FunASR baseline; Rust `sherpa-onnx`/SeACo chỉ thử đối chiếu).
  4. `translate`, `tts` theo lane; mock CI, live smoke tùy chọn.
  5. `overlay_chunk`, `final_concat`, thumbnail nhánh riêng. Giữ policy render đã kiểm chứng; chọn boxblur/Telea theo vùng và cấu hình, không giả định default mã là cấu hình 117.
  6. Final đã xác minh chuyển lane thành `ready_local`; không gọi `publish` hay khởi tạo upload queue.
- Mỗi stage có contract test + golden fixture + fault test (kill giữa chừng, provider 429/500, DB restart, GPU hết slot).

### 3.3 Provider Abstraction
- Adapter cho từng provider (translation/LLM/TTS/STT/vision) đọc config từ DB/env; timeout/retry/rate-limit; health check; mock mode.
- Live tắt mặc định. Khi được duyệt, dùng credential lab, thông số không nhạy cảm tương đương production, input nhỏ và quota riêng; không log secret hoặc payload nhạy cảm.

---

## 4. Các Giai Đoạn & Điều Kiện Hoàn Thành

### Phase 0 — Lab, baseline & bảo mật (1–2 ngày)
- Kiểm tra WSL2 (`nvidia-smi`, Docker, Rust, Python, Postgres 16); tạo script bootstrap môi trường.
- Dựng mock trước. Khi có credential lab và ngân sách được duyệt, chạy smoke một câu/provider với cấu hình không nhạy cảm tương đương production.
- Thu 5–10 fixture + baseline output `sever_v2`; chạy lại `cargo test --workspace` và PG tests của `pgrust_v3`.
- **Exit:** WSL chạy Postgres + control plane; provider smoke pass; repo sạch secret.

### Phase 1 — Chốt contract & schema v1 (2–3 ngày)
- Rút state machine v1 về pipeline tạo final local và nhánh thumbnail, chưa có `publish`. Chốt DAG, language lane, DTO worker, artifact identity, error/retry và rollback.
- Migration bổ sung (providers/settings, artifacts, worker registry, series locks, auth); OpenAPI/JSON schema DTO; fixture manifest.
- **Exit:** contract tests + migration fresh-volume pass; không còn field mơ hồ giữa control plane và worker.

### Phase 2 — Control plane hoàn chỉnh (3–5 ngày)
- Auth/RBAC, long-poll claim, pause/resume, series lock, artifact API, provider settings API, metrics/log correlation, import job.
- Chaos test lease hết hạn, worker chết, rollback language lane, concurrent claim.
- **Exit:** Postgres integration tests + crash/restart tests pass; API đủ cho frontend đọc/điều khiển.

### Phase 3 — Worker nhóm A: intake/metadata/audio_chunk/watermark
- Bắt đầu từ fixture local. Thêm download URL được phép sau vertical slice. Test Demucs CPU, GPU chỉ khi runtime đã qua smoke. Test watermark có/không vùng và chính sách lỗi rõ ràng.
- **Exit:** artifact audio và kết quả phân tích vùng có thể chạy lại độc lập; retry/rollback pass, không rò file tạm/secret.

### Phase 4 — Worker nhóm B: stt/translate/tts/overlay/final_concat/thumbnail (1.5–2 tuần)
- STT FunASR wrapper trước; translate/TTS gọi provider thật (có mock CI); overlay/render + final concat + thumbnail.
- Chạy một vertical slice file local → final bằng fixture/mocks trước khi phủ hết nguồn và cấu hình. Mở rộng lên 5–10 fixture; so text/timing, thời lượng TTS, video specs (`ffprobe`), chất lượng hình/tiếng với baseline `sever_v2`.
- Rollback test theo language lane; multi-language.
- **Exit:** final local từng lane qua `ffprobe` và kiểm tra thời lượng/đồng bộ A/V; thumbnail có trạng thái độc lập; so text, biên timing, đoạn thiếu/lặp và chất lượng nghe/nhìn theo fixture. Không dùng một điểm tương đồng tổng hoặc manifest publish làm dấu hoàn tất.

### Phase 5 — Ổn định, chaos & tối ưu trên WSL/Windows (1 tuần)
- Fault injection: kill worker, mất lease, DB restart, provider timeout/429, GPU slot cạn, disk cleanup; soak test 50–100 job; backup/restore Postgres.
- Đo p50/p95 theo stage (queue wait, inference, decode/encode, I/O), RAM/VRAM, cache hit và quota provider. Giữ model warm theo budget; tối ưu bằng phép đo cùng fixture. STT ONNX chỉ xét sau khi qua text/biên segment/VAD, đặc biệt tiếng Anh/mixed; OCR tiny cần fallback cả khi không có detection; giữ OpenCV/FFmpeg khi chưa có phương án tốt hơn trên video thật.
- **Exit:** không mất/trùng job trong chaos; tài nguyên ổn định; có dashboard/metrics; tài liệu vận hành local.

### Phase 6 — Upload (làm cuối cùng) (1.5–2 tuần)
- `publish` → upload queue → platform worker: ưu tiên theo rủi ro (YouTube API trước, Facebook/TikTok browser sau); test account/private/dry-run trước.
- Quota/schedule/dedup, retry, cancel, recovery sau crash, xác minh upload; tách hoàn toàn browser profile/credential khỏi production cho đến cutover.
- **Exit:** dry-run trước, live giới hạn chỉ khi được phép; có dedup và đối soát từ xa trước khi retry kết quả không rõ. Hủy local không hoàn tác nội dung đã đăng; gỡ nội dung từ xa là thao tác riêng.

### Phase 7 — Chuẩn bị cutover production 117 (cần duyệt riêng)
- Chỉ sau duyệt: staging, canary theo job/source với tiêu chí dừng trước mỗi lần tăng tải; backup/restore Postgres và artifact. Cờ routing đưa job mới về `sever_v2`; đo thời gian rollback thực tế, không hứa chuyển nóng job đang chạy.
- **Exit:** tiêu chí nghiệm thu và quyền rollback được duyệt trước khi bật bất kỳ lưu lượng production nào.

---

## 5. Quy Trình Test/Debug Hằng Ngày

- **Vòng lặp nhanh:** `cargo fmt/clippy/test` → `pytest`/unittest cho worker → PG integration trên volume sạch → E2E script 1 fixture → live provider smoke (tùy chọn, có kiểm soát chi phí).
- **Chạy local:** `docker compose` (Postgres) + `cargo run -p control_plane` + worker runner cho từng stage + mock provider; log JSON có correlation id; dashboard đọc `/jobs/progress`.
- **Kiểm tra output:** ffprobe metadata, audio/TTS duration, subtitle timing, so sánh baseline; test lỗi provider/mất mạng; test secret scanner trước commit.
- **Định nghĩa "local E2E xong (chưa upload)":** final đã xác minh ở `ready_local` từng lane; thumbnail có trạng thái riêng; retry/rollback/lease/chaos pass; không mất việc hoặc commit trùng. Không phụ thuộc Redis/SQLite/manifest cũ, không gọi upload.

---

## 6. Việc Cần Làm Ngay Khi Bắt Đầu

1. Dùng `pgrust_v3/`; dựng WSL2 + Postgres + FFmpeg, chạy fixture local với provider mock.
2. Sửa hợp đồng commit, lease/retry và artifact trước khi nối worker thật (xem §7).
3. Làm một luồng từ file local tới `ready_local`, sau đó thêm multi-language, nguồn URL và provider lab.
4. Không chạm upload trước khi ổn định pipeline; không thao tác 117 nếu chưa duyệt riêng.

## 7. Cổng bắt buộc trước khi gắn worker thật

Đối chiếu `00`–`07`, `sever-constitution/constitution.md` (§4–§10), và mã hiện tại. Giữ nguyên tắc owner rõ, API mỏng, cấu hình có chính sách kích hoạt và thao tác có audit. Thay Redis, scan toàn cục và quyền tự phát task từ worker; hiến chương cũ mô tả `sever_v2`, không sửa để hợp thức hóa hệ mới.

| Hạng mục | Bằng chứng từ skeleton | Quy tắc mới / test nghiệm thu |
|---|---|---|
| State và DAG | `pgrust_v3/crates/control_plane/src/store/postgres.rs:929`, `:938`, `:977`: worker gửi counter, status và `next_items` | Worker trả output có kiểu; domain suy ra cạnh, fan-in, lane và trạng thái trong transaction. Unique key theo đơn vị công việc + revision. Test hai chunk commit đồng thời chỉ tạo một final; lane lỗi không chặn lane khác. |
| Retry/lease | `postgres.rs:409`, `:446`: reaper lấy hết lease quá hạn, trả `pending` và tăng count không áp trần ở nhánh này. `/health` từng chạy reaper; đã sửa ở cả hai store và có regression test Postgres. | Một policy cho expiry/lỗi transient, `run_after`, budget/dead-letter; reaper batch có chỉ mục. Test worker chết nhiều lần phải dừng; đo thời gian recovery và độ trễ job nhỏ. |
| Replay và rollback | `postgres.rs:894`, `:896`, `:995`: lease hết sau commit, không có replay kết quả ở đường này. `:940` và `:1483`: đường khóa job/task cần kiểm tra khi commit gặp rollback. | Cùng completion key trả cùng kết quả khi response thất lạc; payload lệch bị từ chối. Thống nhất thứ tự khóa, có test concurrency commit × rollback, reaper × acquire; lần chạy cũ không ghi đè lane mới. |
| File và DB | `postgres.rs:914`–`:927`: commit nhận JSON artifact; giao dịch DB không làm filesystem nguyên tử. | File riêng theo attempt/revision, kiểm tra kích thước/checksum hoặc probe phù hợp, rename cùng volume rồi đăng ký DB. Consumer chỉ đọc DB refs đang hiệu lực. Test chết trước/sau rename, mất DB, cleanup không xóa artifact còn tham chiếu; backup/restore cả metadata lẫn media. |
| GPU và watchdog | `postgres.rs:1146`–`:1200`: slot theo `gpu_index` toàn cục, preferred GPU không bắt buộc; `pgrust_v3/crates/worker_sdk/src/lib.rs:317`–`:350`: timeout tính theo lease lúc claim, heartbeat không cập nhật deadline context. | Slot theo node/device/kind, capability NVENC và VRAM riêng, acquire idempotent; không cấp lại tài nguyên cho runner còn sống quá lease khi chưa có xác nhận dừng hoặc thời gian cách ly. Deadline monotonic cập nhật theo heartbeat; test GPU 0 ở hai node, mất heartbeat và process con còn sống. |
| Cấu hình và test DB | `pgrust_v3/crates/control_plane/src/main.rs:8`–`:19`: thiếu DB tự về in-memory. Postgres tests có thể skip khi thiếu DB (`tests/pg_tests.rs:24`). | Profile durable thiếu DB phải fail fast; in-memory chỉ test/dev có cờ rõ. CI có job Postgres thật không được skip; schema version và permission độc lập với DB 117. |

## 8. Điểm cần đổi từ `sever_v2`

- **Điều phối:** đường chung pop Redis trước khi claim (`sever/core/stage_worker_base.py:611`), rồi persist/DONE/emit riêng (`:709`); lỗi enqueue có thể bị nuốt. Không bê vòng recovery quét để vá khoảng hở này. Audio đã có claim Lua bền hơn (`sever/core/blackboard.py:698`), làm baseline cho hành vi chống mất việc. Giữ priority gần hoàn tất nhưng thêm aging/công bằng và backpressure trước claim; không ngủ trong khi giữ lease.
- **Khởi động và phục hồi:** API và supervisor đều có đường khởi tạo (`sever/api/app.py:169`, `sever/runtime.py:68`); sanitizer có đường xóa lock rộng (`sever/startup/sanitize.py:149`) và có thể bỏ task lane còn chạy khi job đã `UPLOADING` ở lane khác (`:98`). Hệ mới chỉ có một owner cho thao tác supervisor, API restart không reset lease; observer chỉ đọc, cleanup chạy theo policy riêng. Generic rollback hiện có đường enqueue trước reset (`sever/recovery/recovery_executor.py:605`); DB transaction phải đổi revision và tạo task mới cùng lúc. Đo thời gian reaper từ lúc lease hết hạn, không tính từ khi process chết nếu chưa có detector riêng.
- **Đính chính audit cũ:** ngưỡng 128 vẫn chặn nhánh WATCH, nhưng không đủ để kết luận job mắc vĩnh viễn: candidate có đường fallback và executor kiểm lại nguyên tử (`sever/recovery/candidate_builder.py:835`, `sever/recovery/recovery_executor.py:208`). Chi phí scan và độ trễ backlog cần đo, không suy từ giới hạn sang số giờ thực tế.
- **Vận hành:** dùng một schema event/version từ domain; tránh producer `stage_done`/`stage_failed` nhưng consumer lọc `done`/`failed` (`sever/core/stage_worker_base.py:739`, `sever/telemetry/delivery_worker.py:67`). Dashboard tự cập nhật từng phần qua polling có giới hạn hoặc SSE khi cần; hiển thị lý do chờ/retry/lỗi, stage và lane, tuổi task và backlog; analytics delivery không được chặn pipeline.

- **API/config:** job detail thiếu stage metadata và frontend đọc key state khác shape (`sever/api/services/jobs.py:301`, `fontend_v3/src/pages/Jobs/JobDetailPage.tsx:229`); analytics/TTS preview cũng phải có contract test với client. Một API summary phân trang/chỉ mục thay nhiều count call; đường hiện tại có Redis set + bulk reads, SCAN chỉ là fallback ở một số nhánh. API provider mới chỉ trả trạng thái đã cấu hình, không trả credential (đường legacy `sever/api/routes/crud.py:656`). Bật auth mặc định ngoài chế độ lab rõ ràng; giới hạn origin, không dùng credential trong URL. Hiện activation ghi SQLite rồi mới ghi active snapshot (`sever/api/services/settings.py:172`); bản mới commit config version + active pointer + audit cùng transaction, snapshot nghiệp vụ theo job; credential và runtime control có vòng đời riêng.
- **Intake và upload:** hợp nhất manual/watcher/short films qua một API nhập nguồn; giữ identity theo source + episode + policy/lane và dedup đã có (`sever/services/watcher_job_queue.py:11`). Hunter ngoài hệ, chỉ chuyển đề xuất/approval cơ bản sang intake, không để subprocess hoặc receipt in-memory giữ workflow truth. `publish` cũ ghi manifest vào hàng đợi thật (`sever/workers/publish_worker.py:478`), nên không gọi dù đang test local.

- **Hợp đồng media theo mode:** trạng thái `no_speech` là thành công xác nhận, không là cache lỗi. `subtitle_only` không chờ TTS; `original_vocals` không bị kéo vào luồng lồng tiếng. Hiện STT có thể ghi `[]` nhưng job replay vẫn làm lại (`sever/workers/stt_worker.py:111`, `sever/workers/job_init_worker.py:543`); `translate` bỏ TTS cho `subtitle_only` nhưng overlay vẫn cần TTS trên đường chung (`sever/workers/translate_worker.py:205`, `sever/workers/overlay_chunk_worker.py:130`). Test cả ba mode, chunk im lặng/xen lẫn thoại và nhiều lane. Thumbnail chạy khi có input thực sự cần, không chờ final mặc định (`sever/workers/stt_worker.py:174`).
- **Cache và timeline:** cache key từ nội dung upstream + config/model version + lane + loại output, không chỉ path (`sever/services/audio_separation_service.py:205`); đường dẫn tạm theo attempt không dùng làm cache key (`sever/workers/overlay_chunk_worker.py:309`). Ghép final phải kiểm codec/stream layout, FPS/timebase và A/V, không chỉ duration (`sever/core/ffmpeg.py:1768`). Giữ frame native và final mặc định 1.0× so nguồn; tốc độ trung gian là biến đổi có khai báo, không đổi chung bằng một cờ. Test thay bytes cùng path, concat cùng duration nhưng khác codec, artifact mất ở một lane, và stale output không qua được gate.
- **Ưu tiên tối ưu sau parity:** đo decode/probe lặp, cache hit và thời gian load model trước khi đổi thư viện. Bản Rust đã thử nhanh ở STT CPU nhưng khác checkpoint; Paraformer thiếu timestamp và Silero cắt biên khác. Giữ FunASR, Demucs, FFmpeg/NVENC, OpenCV path Telea làm chuẩn; đưa OCR tiny vào test sau khi có recall theo ROI và fallback independent khi tiny trả rỗng.

**WSL2:** dựng một vertical slice fixture nhỏ qua Postgres, FFmpeg và mock provider; test được finalize, retry, rollback, backup/restore trước khi thêm hết adapter. Windows dùng UI/debug; CPU là đường test bắt buộc, CUDA/NVENC chỉ tính đạt sau encode thử trong đúng runtime. Không xem `nvidia-smi` là bằng chứng NVENC chạy được.

**Xác minh đợt audit:** regression test xác nhận trước sửa `/health` thu hồi lease (`reaped=0` ở lần gọi reaper kế tiếp, mong đợi `1`). Sau sửa, toàn bộ workspace Rust pass 21 test, gồm nhóm `pg_tests` 5/5 trên Postgres 16 local mới nạp migration. Chưa chạy media E2E/provider live hoặc thay đổi 117.
