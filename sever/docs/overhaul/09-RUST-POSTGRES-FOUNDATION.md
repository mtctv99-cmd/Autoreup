# 09 — Khung Rust + PostgreSQL cho Autoreup mới

**Phạm vi:** chốt ranh giới code, chủ sở hữu dữ liệu và giao dịch trước khi mở rộng từ bản mẫu. Dùng `pgrust_v3/`, không tạo repo hoặc workspace thứ hai. [08](08-GREENFIELD-REWRITE-PLAN.md) giữ lộ trình; [02](02-PGRUST-TARGET-ARCHITECTURE.md) là tài liệu thiết kế tham khảo, không phải DDL đem chạy thẳng. Các thử nghiệm [04](04-FULL-RUST-OPTION.md)–[07](07-RUST-STT-ONNX-OPENCV-V3-20261222.md) quyết định chọn engine, không đổi hợp đồng stage.

## 1. Khung code và quyền ghi

```text
pgrust_v3/
  crates/domain/          Kiểu job, lane, stage, revision; DAG, retry và policy thuần
  crates/control_plane/   Axum API + điều phối + PgStore/sqlx; một binary
  crates/worker_sdk/      Client Rust: claim, heartbeat, commit, fail
  python_worker_sdk/     Cùng hợp đồng; chứa adapter AI/media cần Python
  migrations/            Migration PostgreSQL có thứ tự; test cài mới và nâng tại chỗ
  tests/ và scripts/     Fixture, kiểm thử isolated, benchmark có baseline
```

- **Control plane là bên duy nhất ghi Postgres.** API gửi lệnh vào control plane; dashboard đọc dữ liệu có kiểu, tách các phần để một phần lỗi không chặn phần khác. Worker chỉ nhận task, ghi file trong vùng được cấp và trả kết quả stage. Worker không được trả `next_items`, sửa `job_status` hoặc tự cập nhật DB trên đường V1.
- **Một tiến trình điều phối, nhiều pool worker khi cần**, không dựng một service riêng cho mỗi stage. Rust cho điều phối, API, chính sách và handler HTTP/CLI nhẹ khi có lợi. Tái dùng FunASR, Demucs, FFmpeg/NVENC và OpenCV làm chuẩn đối chiếu; ONNX/OCR thay thế qua kiểm tra chất lượng và benchmark, không đổi đồng loạt. React/Vite, Hunter và provider ngoài giữ ranh giới riêng.
- Local Windows/WSL2, DB lab độc lập. Không nhập dữ liệu/credential production, không kết nối 117. `publish`, upload, browser session và lịch đăng nằm ngoài nền V1.

## 2. PostgreSQL 16: dữ liệu nào là nguồn sự thật?

| Nhóm | Bảng / khóa đề xuất hoặc hiện có | Quy tắc |
|---|---|---|
| Job và timeline | `jobs`, `job_language_states`, `chunks`, `segments`; thêm định danh intake bền khi nối nhiều nguồn | Một job có một mode/cấu hình bất biến cho lượt chạy. Chunk/segment chung giữ timeline nguồn; dữ liệu dịch/TTS/overlay theo lane. Không suy luận im lặng từ transcript rỗng. |
| Kết quả nghiệp vụ theo lane | `chunk_language_states`, `segment_language_states` hiện có | Chứa liên kết kết quả chunk/segment theo ngôn ngữ. Nếu cần trạng thái tổng hợp, cập nhật trong cùng giao dịch với task hoặc dựng view; không có writer thứ hai. |
| Hàng đợi và phiên bản | `stage_tasks`, `stage_revisions`, `stage_leases`, `completion_receipts` | Khóa đơn vị việc V1 `(job, stage, lane, item_key, revision)`, kể cả task đã done. Một lease hiệu lực mỗi task; lần claim mới có fence mới. Postgres giữ `run_after`, attempt count và dead-letter. |
| Media | `artifacts` và `v_current_artifacts` giữ storage key, kích thước, SHA-256 và revision/attempt qua task | Byte nằm trên disk. STT/final đối chiếu checksum khi đọc; còn thiếu lưu probe, đối soát artifact đã xong và backup/restore. |
| Cấu hình | `config_versions`, `active_config`, `jobs.config_version_id` | Intake ghim snapshot; claim trả snapshot của job. Hiện có profile STT local và số thread render. Chưa nối model ID/giọng/fallback của provider dịch/TTS. Không đưa secret vào snapshot hoặc log. |
| Audit và đọc | `stage_events`, `agent_actions`, `v_job_progress` | Event và hành động cùng commit với thay đổi liên quan. GET không thu hồi lease hay thay trạng thái. Chỉ thêm outbox khi có bên tiêu thụ cần delivery bền; `NOTIFY` nếu dùng chỉ để đánh thức, không thay queue. |
| Năng lực worker | Mục tiêu: slot/cooldown theo `(node_id, device_id, kind)`; schema hiện còn theo `gpu_index` | Dev CPU không mang seed GPU của topology cũ vào policy thật. Chỉ cấp lại tài nguyên sau khi có chính sách xác minh process dừng/cách ly; chưa bật GPU khi chưa qua test runtime. |

Không dual-write Redis/SQLite/manifest. Chỉ `stage_tasks` và revision là nguồn sự thật cho việc cần chạy; `jobs`/lane là kết quả tổng hợp có quy tắc rõ. Dùng cột có kiểu cho khóa, trạng thái, thời gian và quan hệ; JSON chỉ cho payload/output có schema theo stage, không làm bảng key-value thay Redis.

## 3. Bốn giao dịch phải giữ đúng

1. **Intake:** xác thực đầu vào và cấu hình, tạo job/lane/task đầu cùng giao dịch. Retry cùng identity trả cùng job; payload xung đột không ghi đè. Watcher, Short Films và manual dùng cùng authority khi bổ sung.
2. **Claim:** chọn task đúng revision và đến hạn bằng `FOR UPDATE SKIP LOCKED`; áp quota trước claim, ưu tiên job gần xong nhưng không bỏ đói job cũ. Job chưa được nhận không được vượt quota sau rollback. Lease có owner, deadline và fencing token.
3. **Commit:** kiểm lease/fence/revision, xác nhận output có kiểu; ghi kết quả, receipt, audit, successor và thay đổi lane cùng giao dịch. Gửi lại cùng attempt/payload trả receipt đã ghi; không enqueue lại. File ghi vào vùng riêng theo attempt, kiểm media, rename cùng volume trước khi DB trỏ vào. Crash trước commit có thể để file mồ côi; cleanup không xóa file còn tham chiếu. Chỉ fan-in `final_concat` khi đủ chunk đúng lane và revision.
4. **Fail/reaper/rollback:** retry transient và lease hết hạn dùng chung ngân sách/backoff; chờ capacity không đốt lượt. Rollback đổi revision, vô hiệu lease và tạo task thay thế nguyên tử, giữ lane không liên quan. Lock theo thứ tự nhất quán; worker cũ không sửa output mới. Restore kiểm cả DB và file, không coi `ready_local` còn hợp lệ nếu thiếu artifact.

## 4. DAG đích và mốc kế tiếp

```text
intake → metadata → source_local
                      ├─ phân tích hình/watermark ───────────────┐
                      └─ audio_chunk → STT → dịch theo lane ─────┤
                                         ├─ TTS nếu tts_dubbed ──┤
                                         └─ thumbnail riêng       │
                                              overlay_chunk → final_concat → ready_local
```

- `subtitle_only` giữ audio nguồn, không đợi TTS. `original_vocals` dùng stem tương ứng, không lấy voice tổng hợp. `no_speech` có chứng cứ riêng và đi tiếp không cần mock segment. Thumbnail lỗi không bắt final chạy lại. Đầu ra giữ khung hình native và tốc độ final mặc định 1× so nguồn.
- **Đã có:** migrations `0001`–`0012`, `/v1/jobs` replay cùng ID/payload, claim/lease với chờ có giới hạn, replay receipt, pause/resume, rollback, snapshot cấu hình và registry worker. PostgreSQL mặc định không fallback RAM; hai quyền operator/worker chỉ chạy loopback. Smoke WSL2 + PostgreSQL 16 + FunASR chạy hai lane `subtitle_only`, kiểm `no_speech`, frame/tốc độ native và audio giải mã. Commit media xác minh file và ghi bản ghi artifact; rollback đổi tập tham chiếu hiện hành, không xóa file. Đây chưa phải parity.
- **Thumbnail local:** nhánh JPEG từ nguồn có trạng thái riêng. Lỗi hoặc rollback thumbnail không vô hiệu final. Chưa đạt chọn ảnh/chèn chữ tương đương `sever_v2`.
- **Phụ đề dịch lab:** `subtitle_translated` thêm `translate` theo lane, giữ nguyên timestamp và không gọi TTS. Đã chạy với STT thật và adapter dịch kiểm bằng fixture; chưa có bằng chứng chất lượng provider thật.
- **Lồng tiếng lab:** `tts_dubbed` thêm TTS theo lane/chunk, kiểm WAV nguồn tổng hợp đúng timeline và dùng file đã đăng ký để ghép final. Đã chạy một lane `vi` với Piper thật và lời fixture qua HTTP. Giữ 1×, giới hạn `atempo=1.4`; chưa mix nhạc nền, chưa stretch/lenient, chưa `original_vocals`.
- **Nguồn và restore lab:** `job_init` ghim bản sao MP4 theo attempt. Consumer dùng artifact đúng revision và kiểm checksum, không đọc lại file nhập ban đầu. Đã dump/restore PostgreSQL tạm và đối chiếu đủ 8 artifact của một job lồng tiếng; bỏ bản sao nguồn làm verifier báo thiếu. Chưa xác nhận restore dưới tải hoặc cleanup tự động.
- **Mở rộng kế tiếp:** nối provider lab tương đương, mở rộng bộ mẫu và hoàn thiện fit/mix cùng kho artifact. Benchmark toàn `sever_v2` local trên cùng đầu vào khi có đường chạy tương đương; số đo direct/PgRust chỉ là chi phí điều phối. Metadata/nguồn URL, UI và vận hành mở rộng theo 08; upload làm cuối.
