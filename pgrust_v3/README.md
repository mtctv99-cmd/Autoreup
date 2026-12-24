# PgRust v3 Skeleton

Bộ khung khởi tạo sạch từ đầu thay thế dần tầng điều phối Redis Blackboard + SQLite + `manifest.json` của `sever_v2` bằng:

- **PostgreSQL 16 (Single Source of Truth)**: job/chunk/segment + multi-language lanes, `stage_revisions`, `stage_tasks`, `stage_leases`, `nvenc_slots`, `gpu_health`, `stage_events`, `agent_actions`.
- **Rust Control Plane** (`crates/domain` + `crates/control_plane`): HTTP API, lease protocol, fencing, backpressure, GPU slot Governor, reaper, AI Agent API, `PgStore` (sqlx) + `InMemoryStore` cho test offline.
- **Rust Worker SDK** (`crates/worker_sdk`) và **Python Worker SDK** (`python_worker_sdk`, stdlib-only) cho stateless media workers, cùng dùng HTTP lease API.

> Thư mục `pgrust_v3/` hoàn toàn tách biệt; không sửa runtime trong `sever/` hay `fontend_v3/`.
> Tài liệu audit/đại tu nằm ở `../sever/docs/overhaul/`, gồm `04-FULL-RUST-OPTION.md` (phân tích chuyển media workers sang Rust).

## 1. Cấu trúc thư mục

Xem chi tiết ranh giới 3 tầng (**Control Plane + Doctor [gồm recovery cũ]** / **Workers** / **Tools & External Resources**) tại [ADR-0001](docs/adr/0001-architecture-boundaries.md).

```text
pgrust_v3/
├── Cargo.toml                         # Rust workspace (9 crates cốt lõi)
├── docker-compose.yml                 # PostgreSQL 16 cho dev cục bộ
├── vendor/
│   ├── README.md                      # SHA-256 & phiên bản malisper/pgrust
│   └── pgrust-0.4-beta-linux-x86_64/  # Binary DB malisper/pgrust (gitignored, 76 MB)
├── migrations/                        # 0001..0015 schema thống nhất
├── crates/
│   ├── domain/                        # Luật thuần túy: state machine, fencing, priority, policy
│   ├── control_plane/
│   │   ├── src/main.rs                # Startup + unified Doctor loop (5s, gồm recovery cũ)
│   │   ├── src/http/                  # Router, auth, jobs, workers, discovery, admin, compat
│   │   ├── src/store/postgres/        # graph, leases, gpu_slots, completion, doctor, reaper, rollback
│   │   └── tests/                     # HTTP, PostgreSQL thật (kể cả Doctor), startup
│   ├── worker_sdk/                    # Rust lease/heartbeat/watchdog SDK
│   ├── media/                         # Media/AI Worker + download worker + FFmpeg/ffprobe + AI CLI
│   ├── providers/                     # Client & TierRouter gọi dịch vụ ngoài (LLM/TTS server)
│   ├── discovery/                     # Discovery/Watcher daemon worker + cursor/scanner/policy
│   ├── delivery/                      # Upload worker + ledger/reconcile + dry-run/command adapter
│   ├── ai_engines/                    # Thuật toán AI thuần Rust (0 C++ deps, trong workspace)
│   └── ai_engines_linux/              # 5 binary AI native Linux (ngoài workspace để cô lập ort RC)
├── python_worker_sdk/                 # SDK/runner Python cho test đối chứng local
├── docs/                              # ADR-0001 & runbooks
├── evidence/                          # Báo cáo benchmark, recovery, durable queue
└── scripts/                           # verify_local_p0.py & verifier scripts
```

- **API:** [router](crates/control_plane/src/http/mod.rs) và [auth](crates/control_plane/src/http/auth.rs). Handler gọi store, tách token operator vs worker.
- **Doctor / Recovery:** [doctor.rs](crates/control_plane/src/store/postgres/doctor.rs) gom toàn bộ chữa lành/recovery cũ + bảo trì + chẩn đoán (`GET /api/v2/doctor`, `POST /api/v2/doctor/heal`). [reaper.rs](crates/control_plane/src/store/postgres/reaper.rs) chỉ là helper nội bộ do Doctor gọi.
- **Media/AI Worker:** [worker/mod.rs](crates/media/src/worker/mod.rs) + [ai_cli.rs](crates/media/src/worker/ai_cli.rs) gọi `ffmpeg`/`ffprobe` và 5 binary trong `crates/ai_engines_linux/`.
- **Workers đã có binary riêng:** `discovery_worker` (poll cursor + scanner command -> tạo job), `download_worker`/`pgrust_worker --stages download` (remote `download` stage: `aria2c`/`bbdown`/`yt-dlp`), `upload_worker` (`DryRunUploadAdapter` hoặc `--adapter-cmd` sidecar Playwright/API), `pgrust_worker` (media/AI stages).
- **Còn chờ phase cuối:** adapter upload thật (YouTube API/Playwright FB/TikTok), benchmark CUDA SM ≥ 7.5, soak nhiều giờ; **TTS server (`:18080`)** và **LLM proxy (`:20128`)** là dịch vụ ngoài, không thuộc `pgrust_v3`.

## 2. Chạy PostgreSQL dev

```bash
cd pgrust_v3
docker compose up -d postgres
```

Compose áp tất cả file `migrations/*.sql` khi khởi tạo volume mới (`/docker-entrypoint-initdb.d`). Volume cũ không tự chạy migration mới. Để thử từ DB sạch mà giữ nguyên DB dev hiện tại, dùng gate P0 ở mục 3.

Seed mặc định trong `0002`: 2 GPU × (3 `nvenc` + 1 `demucs` + 1 `image_gen`) = **10 GPU slots** (`gpu_index` 0 và 1).

## 3. Chạy kiểm thử & chạy Rust Control Plane

Chạy toàn workspace và integration test PostgreSQL bằng gate P0 bên dưới. Không trỏ `PGRUST_TEST_DATABASE_URL` vào DB dev hay DB sẵn có: fixture tạo schema và chạy migration; địa chỉ loopback không chứng minh DB dùng một lần.

Coverage hiện tại: claim `FOR UPDATE SKIP LOCKED`, priority gần hoàn tất, fencing token, GPU slot acquire/heartbeat/release, commit + enqueue next trong 1 transaction, retry/fail semantics, expired-lease reaper, drain, nvenc-budget, rollback cô lập theo ngôn ngữ, concurrent claims không double-lease, Rust worker SDK lifecycle qua HTTP.

### Gate P0: Postgres lab local, CPU/mock

Chạy từ thư mục `pgrust_v3` trên Windows x64. Gate không dùng Compose hay DB dev ở trên.

```powershell
python -I -B scripts/verify_local_p0.py --check
python -I -B scripts/verify_local_p0.py --preflight
python -I -B scripts/verify_local_p0.py
```

- **Preflight:** cần Python 3.11+, Docker Desktop Linux Engine tại `npipe:////./pipe/dockerDesktopLinuxEngine`, hai image Linux amd64 có sẵn `postgres:16-alpine` và `rust:1.93-bookworm`, và cache crates.io trong `%USERPROFILE%\.cargo`. Không cần Rust hay linker trên Windows. `--check` kiểm parser và điều kiện cô lập bằng dữ liệu mẫu. `--preflight` chỉ đọc image/engine và liệt kê mục cache thiếu; không tạo container, chép dữ liệu hay chạy test. Gate đầy đủ xác minh dependency cho `x86_64-unknown-linux-gnu` bằng Cargo offline; thiếu dependency cần thiết thì dừng, không tải gì.
- **Cô lập:** chạy Rust và PostgreSQL trong cùng một container `--network=none --pull=never`, chỉ có loopback, không publish cổng. Container nguồn PostgreSQL chỉ dùng để xuất filesystem local, không bao giờ start. Runner kiểm cấu hình trước/sau start, dùng tmpfs rỗng cho PGDATA; không bind-mount repo, dùng volume sẵn có, đọc `.env`, nhận URL DB hay Docker context. Runner chỉ chép mã nguồn theo danh sách cho phép và cache công khai theo lockfile, không chép config hay credential Cargo. Migration chạy theo số qua socket; URL lab ngẫu nhiên chỉ dùng trong container. SDK Python chạy riêng trên host từ bản chép, dùng HTTP mock loopback. Runner dọn container lab và thư mục tạm khi xong.
- **Bằng chứng:** lần chạy đầy đủ dùng `cargo test --workspace --offline --locked -- --test-threads=1 --show-output` và `python -I -B -m unittest discover -s <staged-sdk-tests> -v`. Log ghi hash snapshot, lệnh, exit, thời gian và số test, không in mật khẩu lab. Thiếu target PG, PG không chạy test, có skip, hoặc suite lỗi thì gate đỏ. Chỉ lần chạy đầy đủ mới là bằng chứng cho bản đang kiểm.
- **Phạm vi gate P0:** test graph `job_init` → `overlay_chunk` → `final_concat` → `ready_local`, HTTP SDK mock và mô phỏng GPU slot. Gate Rust/Postgres không chạy FFmpeg; media dùng kiểm tra riêng bên dưới.

### Media CPU local và benchmark

```bash
# Từ pgrust_v3, chạy các test với ffmpeg và ffprobe có sẵn trên PATH.
python3 -B -m unittest discover -s tests -v
python3 -B -m unittest discover -s scripts -p 'test_*.py' -v

# Từ WSL2, dùng control_plane binary Linux build bằng cargo build --offline --locked.
unshare --user --map-root-user --net sh -c 'ip link set lo up && exec python3 -I -B scripts/local_demo.py --binary "$1" --out "$2" --repeat 5 --chunks 3' sh "$BINARY" "$NEW_OUT_DIR"
python3 -I -B scripts/benchmark_concat.py --repeat 5
```

Demo dùng worker FFmpeg thật, một lane và 3 chunk tổng hợp. Chỉ xuất `video.mp4`/`benchmark.json` khi PgRust đạt `ready_local`, không còn task active/lỗi, và cả video, audio đã giải mã cùng phụ đề khớp giữa hai nhánh. So sánh cùng handler chạy trực tiếp với handler qua PgRust, không phải benchmark toàn `sever_v2`. Mặc định demo dùng `InMemoryStore`; chỉ thêm `--fixture-postgres-port` khi PostgreSQL tạm đã nạp migrations và chạy trong cùng network namespace chỉ có loopback. Script không nhận DSN production. `benchmark_concat.py` chỉ so recipe concat A/V cũ/mới trên cùng chunk, báo riêng chênh audio và lỗi recipe cũ khi có phụ đề.

### Phụ đề nguồn với FunASR local

```bash
"$FUNASR_PYTHON" -I -B -X utf8 scripts/speech_smoke.py \
  --binary "$BINARY" --wav "$LOCAL_SPEECH_WAV" --model "$ASR_SNAPSHOT" \
  --vad "$VAD_SNAPSHOT" --punc "$PUNC_SNAPSHOT" --out "$NEW_OUT_DIR" --repeat 5
```

Dùng WAV PCM16 mono 16 kHz được phép sử dụng, FFmpeg/ffprobe trên PATH và ba snapshot model tin cậy đã có local. Không tự tải model. Thêm `--fixture-postgres-port` chỉ trong namespace có mỗi loopback, với PostgreSQL tạm (`demo`/`demo`) đã áp `0001`–`0012`. `POST /v1/jobs` chọn `workflow_mode: "subtitle_only"`; bỏ field giữ graph demo cũ. Smoke kiểm hai lane dùng chung STT nguồn, chunk PCM toàn số 0, audio giải mã, timestamp và rollback lane. Mặc định không dịch, không TTS, không upload. `--mock-translate` (không dùng cùng `--repeat`) chọn `subtitle_translated`, giữ timestamp nguồn và kiểm cue riêng theo lane; nội dung gắn `[mock ...]`, không phải bản dịch. Thay `--mock-translate` bằng `--translation-port PORT --translation-model MODEL` để gọi provider lab OpenAI-compatible trên `127.0.0.1`; không có URL fallback hoặc credential production. Thêm `--piper-vi MODEL.onnx` để kiểm lane `vi` lồng tiếng thật (`tts_dubbed`); model/config phải có sẵn. Bản lab thay audio nguồn bằng track thoại, không trộn nhạc nền. Giữ 1× và từ chối câu không vừa cửa sổ ở tối đa `atempo=1.4`; chưa có fallback stretch/lenient. Phạm vi thử là nguồn MP4 native CFR, audio stream đầu tiên; chưa xác nhận VFR, nhiều track hoặc chất lượng STT đại trà.

Chạy Rust Control Plane:

```bash
# Lab RAM: chỉ loopback, không đặt PGRUST_DATABASE_URL.
PGRUST_STORE=memory PGRUST_BIND=127.0.0.1:8088 cargo run -p control_plane

# PostgreSQL đã áp 0001–0012. Worker và server dùng cùng thư mục private đã tạo sẵn.
PGRUST_ARTIFACT_ROOT="$LOCAL_ARTIFACT_DIR" \
PGRUST_OPERATOR_TOKEN="$LAB_OPERATOR_TOKEN" PGRUST_WORKER_TOKEN="$LAB_WORKER_TOKEN" \
PGRUST_DATABASE_URL="postgres://pgrust:pgrust_dev@127.0.0.1:5432/pgrust_v3" \
PGRUST_BIND=127.0.0.1:8088 cargo run -p control_plane
```

PostgreSQL là mặc định; thiếu DSN, artifact root, schema hoặc token thì không mở listener. Chỉ bind loopback. Cấp hai token lab ngẫu nhiên độc lập (32 byte mã hóa hex) qua môi trường, không đặt trong repo, URL hoặc log. Token worker chỉ dùng `/internal/workers/*`; token operator dùng API điều khiển. `GET /health` không cần token. Token theo vai trò chưa thay cho danh tính/registry từng worker.

Media V1 được xác minh kích thước và SHA-256 trước khi control plane commit bản ghi `artifacts`, receipt và successor cùng giao dịch. `v_current_artifacts` loại revision cũ; STT và final đối chiếu checksum khi đọc. Rollback không xóa file. Workspace phải riêng, file attempt bất biến. Chưa thu gom file mồ côi hay tự đối soát file đã hoàn tất. Đã thử backup/restore lab: dừng ghi, `pg_dump`/`pg_restore` vào DB tạm khác, chép cây attempt và đối chiếu bản ghi hiện hành. Dùng `scripts/verify_artifact_backup.py --root DIR --manifest JSONL --expect-count N` với export `json_build_object('path',storage_key,'size_bytes',size_bytes,'sha256',encode(sha256,'hex'))` từ `v_current_artifacts` và số dòng từ cùng snapshot. Không dùng backup thiếu DB hoặc file làm bản phục hồi. `job_init` của pipeline speech đăng ký bản sao MP4 nguồn theo attempt; audio, thumbnail, render và final đọc bản đó, đối chiếu checksum khi chạy PostgreSQL. Backup phải chứa cả MP4 nguồn. Rollback lane dùng lại nguồn đã ghim; rollback `job_init` nhập lại từ MP4 local được phép. Với job lab cũ thiếu artifact nguồn, chỉ rollback `job_init` khi còn đúng đầu vào tin cậy; không sửa DB hoặc bỏ qua checksum.

Khi chạy với Postgres, background task gọi `reap_expired_leases` mỗi 5 giây (ngoài endpoint thủ công `POST /internal/reaper/run`).

### HTTP endpoints chính

- `GET /health` — trạng thái store + tổng GPU slots.
- `GET /metrics` — gauge Prometheus chỉ đọc: job đang hoạt động, task pending/leased, GPU slots tổng/đang dùng. Cần token operator ở chế độ PostgreSQL; chưa có phân rã theo stage/lý do.
- `POST /v1/jobs`, `GET /jobs/progress` — intake V1 / xem tiến độ. Cùng `job_id` và payload trả trạng thái hiện tại; payload khác trả `409`.
- `POST /v1/jobs/pause` với `{job_id, paused, idempotency_key, reason}` — chặn claim mới, không hủy lease đang chạy. `paused: false` tiếp tục.
- `GET /v1/settings` và `POST /v1/settings` — đọc/bật snapshot PostgreSQL. POST cần `expected_version_id` và `settings` gồm `stt_profile` (`funasr_local` hoặc `mock`), `render_threads` (1–16). Worker nhận cấu hình ghim lúc intake. Claim media chỉ cấp lease khi `stt_profile` khớp; mặc định `funasr_local`. Chưa điều phối theo GPU/model chi tiết.
- `POST /tasks` — enqueue stage task (idempotent theo active revision).
- `GET /v1/jobs/{job_id}` — trạng thái job, từng lane, mode và phiên bản cấu hình, không lộ đường dẫn lưu file.
- `GET /v1/jobs/{job_id}/events?before=&limit=` — lịch sử stage theo cursor (mới trước), không trả payload hoặc lỗi thô từ worker.
- `GET /v1/workers` — 200 worker thấy gần nhất, stage khai báo, lần hoạt động cuối và số lease còn hạn. ID gắn với node lúc claim; token dùng chung theo vai trò, chưa xác thực riêng từng worker.
- `POST /internal/workers/claim|heartbeat|commit|fail` — giao thức worker. Claim nhận `wait_ms` tùy chọn (0–5000), chỉ chờ giữa các giao dịch khi chưa có việc.
- `POST /internal/workers/gpu/acquire|release` — GPU slot Governor hai pha.
- `POST /internal/reaper/run` — thu hồi lease hết hạn thủ công.
- `POST /agent/reprioritize|drain|nvenc-budget|rollback` — AI Agent API (idempotent qua `idempotency_key`, ghi `agent_actions` + `stage_events`).
- `GET /agent/actions` — audit action gần nhất.

### Rollback nguyên tử

`POST /agent/rollback` nhận `{ idempotency_key, job_id, stage, language, known_languages, chunk_index?, segment_index?, reason }`:

- Trong **một transaction**: bump `stage_revisions` cho stage mục tiêu + downstream (chỉ lane ngôn ngữ liên quan nếu stage language-scoped), cancel task `pending/leased` cũ, xoá lease + giải phóng `nvenc_slots`, reset state tương ứng (`jobs.*_state`, `chunks.stt_state`, `job_language_states`, `chunk_language_states`, `segment_language_states`), enqueue task rollback mới ở revision mới, ghi `stage_events` + `agent_actions`.
- Lane ngôn ngữ khác (vd rollback `tts:vi`) **không** bị bump/cancel/reset.

## 4. Chạy Python Worker SDK & kiểm thử

Worker speech độc lập với smoke runner. Đặt `PGRUST_WORKER_TOKEN` trong môi trường và dùng cùng workspace private với control plane:

```bash
"$FUNASR_PYTHON" -B -m python_worker_sdk.speech_media \
  --api-url http://127.0.0.1:8088 --workspace "$LOCAL_ARTIFACT_DIR" \
  --source-root "$SOURCE_DIR" --source-path input.mp4 \
  --model "$ASR_SNAPSHOT" --vad "$VAD_SNAPSHOT" --punc "$PUNC_SNAPSHOT"
```

Worker lab này chỉ nhận một file đã cho phép; chạy queue lab riêng cho file đó. Dùng `--drain` để thoát khi hết việc; mặc định poll liên tục. Chỉ cấu hình `--translation-port`, `--translation-model`, `--piper-vi` với provider và model local phù hợp workload.

```bash
python -m unittest discover -s pgrust_v3/python_worker_sdk/tests -v
```

Tích hợp một service thuần từ `Autoreup/sever/services/`:

```python
from pgrust_v3.python_worker_sdk import ControlPlaneClient, WorkerConfig, WorkerRunner

client = ControlPlaneClient("http://127.0.0.1:8088")
runner = WorkerRunner(
    client=client,
    config=WorkerConfig(worker_id="w-tts-1", node_id="node-1", stages=["tts"]),
    handler=my_stateless_media_handler,
)
runner.run_once()
```

## 5. Nguyên tắc Strangler Fig (Thay thế dần không Split-Brain)

1. **Không cắt nửa vời theo stage trên cùng một job:** Mỗi job chạy 100% end-to-end hoặc trên `sever_v2` (Redis), hoặc trên `pgrust_v3` (Postgres) để tránh xung đột với `RecoveryWorker`.
2. **Chia sẻ GPU qua Governor hai pha:** Worker chỉ xin `nvenc_slots` ngay trước pha NVENC/Demucs (`gpu/acquire`) và giải phóng ngay sau khi xong (`gpu/release`).
3. **Fencing Token + Local Watchdog:** Mọi `heartbeat`/`commit`/`fail` phải khớp `(lease_id, fencing_token)`; worker tự đặt `local_deadline` để kill process con khi mất kết nối Control Plane.
4. **Cắt lưu lượng Canary theo Job/Source:** Bắt đầu từ job thử nghiệm / 10% nguồn mới -> 50% -> 100%, giữ đường rollback flag về `sever_v2` trong < 1 phút.

## 6. Phạm vi skeleton & phần triển khai tiếp theo

Bản lab chưa thay thế được `sever_v2`. Các cổng còn lại theo kế hoạch 08:

- Series lock, danh tính riêng từng worker, điều phối theo capability, API tương thích React/Vite và metrics chi tiết theo stage/lý do.
- Intake nguồn được phép, phân tích vùng, Demucs, dịch/TTS và render theo mode. Thumbnail hiện trích JPEG từ nguồn; chưa chọn ảnh/chữ theo baseline cũ.
- Backup/restore DB và file, chaos/soak, fixture đa dạng và so sánh chạy thật với `sever_v2`. Upload làm cuối. Không bật production/canary nếu chưa duyệt riêng.
