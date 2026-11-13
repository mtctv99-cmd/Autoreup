# Hướng Dẫn Onboarding Codebase `sever_v2`

> Tài liệu tự động tạo từ Knowledge Graph của Understand Anything (Commit: `a7a82f49d8`)

## 1. Project Overview (Tổng quan dự án)

- **Tên dự án**: `sever_v2`
- **Mục đích**: Pipeline tự động hóa tải video (Bilibili/URL), nhận dạng giọng nói STT, dịch thuật ngữ cảnh, tổng hợp giọng nói TTS, render overlay phụ đề/watermark bằng GPU/CPU và tự động đăng tải đa kênh (YouTube, TikTok, Facebook).
- **Công nghệ Backend**: Python 3.11+, FastAPI, Redis (Blackboard, Pub/Sub, Streams), FFmpeg/OpenCV, Playwright/Browser Automation.
- **Công nghệ Frontend**: React 18, TypeScript, Vite, Tailwind CSS, Lucide Icons (`fontend_v3`).
- **Hạ tầng**: Docker, Docker Compose, systemd/bash process management.

## 2. Key Concepts & Design Patterns (Khái niệm cốt lõi)

1. **Kiến trúc Blackboard (Bảng đen dùng chung)**:
   - Toàn bộ dữ liệu trạng thái job, artifact paths, cấu hình render được lưu tập trung trong Redis thông qua lớp trừu tượng `Blackboard` (`sever/core/blackboard.py`).
   - Thay đổi trạng thái dùng cơ chế **Compare-And-Swap (CAS)** qua Redis Lua scripts để chống race-condition giữa nhiều workers.

2. **Stage Readiness & Worker Pipeline**:
   - Các workers kế thừa từ `StageWorkerBase` (`sever/core/stage_worker_base.py`).
   - Mỗi worker chỉ đảm nhận một công đoạn (Download -> Audio Chunk -> STT -> Translate -> TTS -> Overlay -> Concat -> Publish).
   - Chuyển tiếp công đoạn được kiểm soát bởi `stage_readiness.py` và máy trạng thái `transitions.py`.

3. **Control Plane & Process Management**:
   - `ProcessManager` và `WorkerFactory` (`sever/control/`) khởi tạo, giám sát và quản lý scale số lượng workers theo cấu hình runtime dynamic.
   - Hỗ trợ live-reload cấu hình mà không làm sập pipeline đang chạy.

4. **Recovery Runtime & Self-Healing**:
   - Hệ thống tự động snapshot trạng thái định kỳ.
   - Khi gặp sự cố hoặc OOM, `RecoveryWorker` và `SeriesDoctor` phân loại lỗi và tự kích hoạt kịch bản khôi phục (resume job từ checkpoint gần nhất).

5. **AI Sentinel & Multi-Platform Upload Queue**:
   - Quản lý hàng đợi xuất bản video thông minh (`sever/upload_queue/`), hỗ trợ lịch đăng đa kênh, proxy browser profile và kiểm tra an toàn bản quyền.

## 3. Architecture Layers (Các tầng kiến trúc)

### Tầng API (`layer:api` - 23 tệp)

Cung cấp các endpoint HTTP RESTful FastAPI, định nghĩa schemas và xử lý yêu cầu/phản hồi điều khiển hệ thống

**Các tệp tiêu biểu**:
- `sever/api/routes/workers.py` (moderate): Endpoint điều khiển worker (mở rộng, dừng, trạng thái). Định nghĩa chính: RetryRequest, RetryResponse, _get_redis, list_workers, manual_retry. Worker control endpoints for the sever API. Routes: GET /workers — list all worker runtime statuses POST /jobs/{job_id}/retry — manual retry for a specific stage item
- `sever/api/services/settings.py` (complex): Service đọc/ghi cài đặt runtime, kích hoạt và kiểm tra tầng dịch vụ. Định nghĩa chính: _record_payload, settings_payload_from_snapshot, hydrated_shared_tier_configs, _sqlite_settings_overlay, _compose_settings_snapshot, _redact_secrets. Include SQLite-managed fields that the frontend needs for display
- `sever/api/app.py` (complex): Điểm khởi động FastAPI, đăng ký router, middleware và vòng đời runtime. Định nghĩa chính: _is_startup_sanitize_enabled, _is_startup_resume_enabled, _run_startup_steps, _check_redis, initialize_runtime, shutdown_runtime. FastAPI application entry point for sever API. Provides dependency injection for Redis and BlackboardClient, includes all route modules, and manages startup/shutdown lifecycle.
- `sever/api/schemas.py` (simple): Schema Pydantic dùng chung cho request/response của API. Định nghĩa chính: ResponseMeta, ErrorBody, ApiResponse, ApiErrorResponse, ok.
- `sever/api/services/system.py` (complex): Service trạng thái hệ thống, worker và điều khiển quy mô. Định nghĩa chính: build_system_status_payload, system_status_response_from_payload, build_system_capabilities_payload, build_system_control_response, build_missing_worker_error, build_invalid_scale_error.
- `sever/api/routes/__init__.py` (simple): Gói router API, tập hợp các module định tuyến con. API route modules: jobs, workers, metrics.
- `sever/api/services/__init__.py` (simple): Gói service API, đánh dấu package Python.
- `sever/api/services/upload_queue.py` (moderate): Service hàng đợi đăng tải đa nền tảng. Định nghĩa chính: _load_profile_names, _resolve_channel_name, _manifest_dirs, _read_manifest, _uploaded_video_url, _channel_url. Fallback: channel_id with first 8 chars

### Tầng Core & Dữ liệu (`layer:core` - 33 tệp)

Các mô-đun nền tảng, quản lý state Blackboard, Redis CAS, xử lý audio/video ffmpeg và điều phối tiến trình

**Các tệp tiêu biểu**:
- `sever/control/process_manager.py` (complex): Quản lý tiến trình worker: khởi tạo, giám sát và thu hồi. Định nghĩa chính: ManagedProcess, ProcessWorkerManager, _rotate_worker_log_if_needed, _is_terminal_mode, adopt_orphan_workers.
- `sever/control/reconciler.py` (moderate): Đối soát trạng thái mong muốn/thực tế của worker và điều phối thay đổi. Định nghĩa chính: WorkerControlState, WorkerControlReconciler, build_worker_control_fields, write_worker_control_fields, _decode_hash, parse_desired_scale.
- `sever/control/registry.py` (moderate): Registry tiến trình worker, theo dõi PID và trạng thái sống. Định nghĩa chính: WorkerTypeDefinition, SingletonScaleViolation, get_worker_type_definition, is_singleton_worker, enforce_singleton_scale.
- `sever/control/runtime.py` (moderate): Trình quản lý runtime trung tâm, giữ blackboard và điều phối vòng đời. Định nghĩa chính: ManagedWorker, WorkerRuntimeManager.
- `sever/core/watcher_state.py` (complex): Quản lý trạng thái nguồn theo dõi, playlist và lô phim ngắn. Định nghĩa chính: WatcherStateClient. WatcherStateClient — Authority cho Watcher-specific state. Theo Constitution Rule 5, state authority phải được tập trung. WatcherStateClient quản lý: - Playlist source metadata (pl
- `sever/data/db.py` (complex): Lớp truy cập SQLite: cài đặt, nhà cung cấp, hồ sơ, tài khoản và danh sách phát. Định nghĩa chính: SettingsDB, ProvidersDB, BrowserProfilesDB, TTSVoicesDB, BilibiliAccountDB, TikTokAccountDB. SQLite database module for sever application data. Tables: settings, providers, browser_profiles, tts_voices, bilibili_cookies, playlists
- `sever/core/blackboard.py` (complex): May khach Redis tap trung quan ly trang thai job, stage, chunk, segment, inflight, khoa va CAS cho pipeline.
- `sever/core/enums.py` (moderate): Dinh nghia enum JobStatus, StageState va WorkerRuntimeStatus dung chung toan pipeline.

### Tầng Dịch vụ Nghiệp vụ (`layer:services` - 39 tệp)

Dịch vụ tích hợp Bilibili, Facebook, STT, TTS, dịch thuật, render phụ đề/watermark và quản lý upload queue

**Các tệp tiêu biểu**:
- `sever/adapters_tts.py` (complex): Adapter TTS, chuẩn hóa các engine giọng nói cho pipeline xử lý media. Định nghĩa chính: RemoteTTSEngine, PiperEngine, TTSAdapter, _resolve_tts_model, invalidate_provider_cache.
- `sever/browser_controller/worker.py` (complex): Worker điều khiển trình duyệt, thực thi lệnh mở URL, quét và đồng bộ phiên. Định nghĩa chính: BrowserProfileProcessManager, BrowserControllerWorker. TTL for the reservation key set by _handle_reserve. Mirrors UploadQueueWorker.PROFILE_RESERVATION_TTL_SECONDS (30 min): a crashed controller must not brick a profile with an immort
- `sever/services/__init__.py` (simple): Gói service API, đánh dấu package Python.
- `sever/services/tts_service.py` (moderate): Service TTS: chọn engine/giọng nói và tổng hợp âm thanh cho segment. Định nghĩa chính: TTSService, get_tts_service. ponytail: fallback voice id must exist in tts_voices with provider 'remote:*'; if the remote provider is re-seeded, update this constant. Local TikTok TTS engine removed (ops switc
- `sever/services/admin_config.py` (moderate): Service cầu nối cấu hình quản trị, đồng bộ SQLite từ cài đặt đang hoạt động. Định nghĩa chính: AdminConfigService, browser_profile_key, backfill_sqlite_from_active_settings. Keep Redis projection in sync — otherwise rename 3 lần vẫn thấy tên cũ ở worker/browser_controller vì chúng đọc sv2:profiles:browser:*. Fire-and-forget when called from sync contex
- `sever/services/upload_schedule.py` (moderate): Lập lịch đăng tải: tính slot, giới hạn song song và hàng đợi theo kênh. Định nghĩa chính: calculate_daily_quota, default_upload_schedule, normalize_upload_schedule, schedule_from_config, apply_default_schedule, _schedule_timezone.
- `sever/services/bilibili_scraper_service.py` (moderate): Service trích xuất dữ liệu Bilibili qua trình duyệt/playwright. Định nghĩa chính: BilibiliScraperService.
- `sever/services/watcher.py` (complex): Lớp tương thích watcher, ủy thác sang service watcher chính. Định nghĩa chính: PlaylistCreateRequest, WatcherCommandRequest, WatcherService.

### Tầng Worker Tiến trình (`layer:workers` - 22 tệp)

Các worker độc lập chạy nền xử lý pipeline tải về, tách âm thanh, STT, dịch, TTS, overlay và xuất bản video

**Các tệp tiêu biểu**:
- `sever/workers/watcher_command_handler.py` (moderate): Xử lý lệnh watcher: tiếp nhận và thực thi lệnh từ hàng đợi. Định nghĩa chính: WatcherCommandHandler. WatcherCommandHandler — Routes and dispatches watcher commands. Extracted from WatcherWorker to reduce watcher_worker.py size.
- `sever/workers/watcher_worker.py` (complex): Worker watcher chạy nền: quét nguồn Bilibili và sinh job pipeline. Định nghĩa chính: WatcherWorker, decode_watcher_video_item, encode_watcher_video_item, watcher_video_item_ids, watcher_video_item_job_id, parse_excluded_episodes. WatcherWorker V2 — Monitor Bilibili sources và điều phối jobs. Sạch, Chuẩn, Không Legacy. - Quét nguồn (Playlist/Series/ShortFilm) và tìm BVID mới. - Quản lý hàng chờ nhỏ giọt (Dri
- `sever/workers/publish_bridge.py` (moderate): Cầu nối publish: chuyển yêu cầu đăng tải tới service upload và DB. Định nghĩa chính: PublishBridgeAdapter, _create_manifest, _write_to_drop_folder, _browser_profile_upload_target, get_upload_target, write_publish_manifest.
- `sever/workers/audio_chunk_worker.py` (moderate): Worker chia audio thanh chunk va phat su kien cho stage tiep theo.
- `sever/workers/job_init_worker.py` (complex): Worker khoi tao job, xu ly playlist va Bilibili, slot pipeline va trang thai chan.
- `sever/workers/download_worker.py` (moderate): Pipeline worker orchestrating video download: loads input with Bilibili cookie/profile resolution, downloads via DownloadAdapter, applies default speed, persists results.
- `sever/workers/final_concat_worker.py` (complex): Worker cho stage final_concat. Nối các overlay chunk thành video hoàn chỉnh, hỗ trợ ghép series short film, cleanup intermediate files, persist kết quả vào database và blackboard.
- `sever/workers/overlay_chunk_worker.py` (complex): Worker cho stage overlay_chunk. Load input từ chunk data, gọi OverlayRenderService để render overlay, merge detected blur regions với profile config, persist output và emit next stage.

### Tầng Runtime, Giám sát & Phục hồi (`layer:runtime` - 17 tệp)

Cơ chế snapshot, tự động phục hồi lỗi (Recovery), giám sát sức khỏe (Observer) và đo kiểm telemetry

**Các tệp tiêu biểu**:
- `sever/runtime.py` (complex): Điểm vào runtime, khởi động API và các worker nền của hệ thống. Định nghĩa chính: SupervisorLoop, _SafeRotatingFileHandler, _validate_supervisor_interval, reconcile_from_control_state, _check_redis_connection, run_supervisor.
- `sever/observer/observer_worker.py` (complex): Worker quan sat pipeline, phat hien job ket hoac qua han va don thu muc output hong.
- `sever/recovery/__init__.py` (simple): Tai lieu barrel cho tang phuc hoi gom RecoveryWorker, ma tran retry va audit.
- `sever/recovery/audit.py` (simple): Ghi ban ghi audit trail cho hoat dong phuc hoi.
- `sever/recovery/candidate_builder.py` (complex): Quet blackboard va xay danh sach ung vien phuc hoi theo queue, inflight va readiness.
- `sever/recovery/classifier.py` (complex): Phan loai tinh trang phuc hoi va chon rollback, requeue hoac bo qua theo ngan sach retry.
- `sever/recovery/models.py` (moderate): Mo hinh QueueState, RuntimeState, RecoveryCandidate va RecoveryAction cua tang phuc hoi.
- `sever/recovery/recovery_executor.py` (complex): Quyet dinh va thuc thi hanh dong phuc hoi gom rollback, requeue, promote va don stale.

### Tầng Giao diện Người dùng (`layer:ui` - 68 tệp)

Ứng dụng web React Vite frontend, components UI Tailwind CSS, quản lý cấu hình và bảng điều khiển

**Các tệp tiêu biểu**:
- `fontend_v3/src/App.tsx` (simple): Diem vao dinh tuyen cua frontend, khai bao lazy-load cac trang va boc providers chung.
- `fontend_v3/src/components/BilibiliLoginCard.tsx` (complex): The dang nhap Bilibili ho tro quet ma QR, nhap cookie thu cong va quan ly ho so tai khoan.
- `fontend_v3/src/components/ConfirmDialog.tsx` (moderate): Hop thoai xac nhan dung chung, ho tro phim Escape va trang thai ban khi xu ly.
- `fontend_v3/src/components/ErrorBoundary.tsx` (moderate): Error boundary chan loi render toan cay component va hien thi man hinh khoi phuc.
- `fontend_v3/src/components/LogViewer.tsx` (moderate): Trinh xem log voi tim kiem, loc theo cap do va trang thai tai.
- `fontend_v3/src/components/Toast.tsx` (moderate): He thong thong bao toast dung store pub-sub, ho tro tam dung/hen gio dong va render qua portal.
- `fontend_v3/src/components/WorkerProgress.tsx` (moderate): Hien thi tien do cac worker voi thanh phan tram va gioi han so instance.
- `fontend_v3/src/components/dashboard/StatTiles.tsx` (moderate): Cum the thong ke dashboard hien thi cac chi so tong quan.

### Tầng Hạ tầng & Cấu hình (`layer:infrastructure` - 10 tệp)

Cấu hình Docker, script khởi động tiến trình, cài đặt runtime tĩnh/động và thiết lập môi trường

**Các tệp tiêu biểu**:
- `sever/config/activation.py` (complex): Quản lý chế độ kích hoạt và chính sách dự phòng của cấu hình runtime. Định nghĩa chính: ConfigChangeType, ConfigActivationRecord, ConfigVersionHistory, _ensure_config_dir, get_config_history_path, get_config_active_path. Config activation storage, rollback/version persistence, and audit emission. Implements the declared config policy contract for activation storage, rollback expectations, and audit
- `sever/config/runtime_settings.py` (complex): Đọc/ghi cài đặt runtime, hợp nhất file cấu hình và biến môi trường. Định nghĩa chính: ConfigClass, ConfigActivationMode, ConfigFallbackPolicy, ConfigPolicy, get_config_policy, get_config_policies.
- `sever/config/schemas.py` (complex): Định nghĩa schema và giá trị mặc định cho toàn bộ cài đặt hệ thống. Định nghĩa chính: WorkerTierConfig, TTSConfig, STTConfig, TranslationTierConfig, PublishChannel, BusinessProfile.
- `sever/config/__init__.py` (simple): Barrel cấu hình, gom và tái xuất các helper cấu hình động/tĩnh cho toàn backend.
- `sever/config/dynamic.py` (moderate): Cấu hình động đọc từ Redis/DB, cung cấp tier dùng chung, override profile Bilibili và kênh mục tiêu.
- `sever/config/static.py` (complex): Cấu hình tĩnh trung tâm đọc từ biến môi trường: đường dẫn FFmpeg, thư mục dữ liệu, đĩa, GPU, worker.
- `.env.example` (simple): Tập tin cấu hình mẫu định nghĩa các biến môi trường cho Redis và dịch vụ phân tích Amplitude.
- `dev_workers_terminal.sh` (moderate): Script shell khởi chạy pipeline workers và control workers trong các cửa sổ terminal riêng biệt phục vụ giám sát trực quan.

### Tầng Tài liệu & Điều phối (`layer:documentation` - 73 tệp)

Tài liệu kiến trúc, đặc tả pipeline, hướng dẫn tích hợp và hồ sơ điều phối tác tử (Agent briefings/plans)

**Các tệp tiêu biểu**:
- `.agents/orchestrator/BRIEFING.md` (moderate): Tài liệu briefing chỉ thị vai trò, quy tắc điều phối, ràng buộc thực thi và phân rã các pha audit mã nguồn cho Code Review Orchestrator.
- `.agents/orchestrator/ORIGINAL_REQUEST.md` (simple): Yêu cầu ban đầu từ người dùng giao nhiệm vụ cho Code Review Orchestrator thực hiện rà soát từng dòng mã nguồn backend Python.
- `.agents/orchestrator/PROJECT.md` (moderate): Mô tả kiến trúc tổng quan hệ thống sever_v2 (api, core, workers, control, recovery) và các mốc milestone review code.
- `.agents/orchestrator/README.md` (simple): Tài liệu giới thiệu ngắn về thư mục orchestrator chứa kế hoạch, tiến độ và metadata điều phối đánh giá mã nguồn.
- `.agents/orchestrator/plan.md` (simple): Kế hoạch chi tiết phân chia các milestone đánh giá code cho từng module (core, api, workers, control, recovery) và tổng hợp báo cáo.
- `.agents/orchestrator/progress.md` (simple): Bảng theo dõi tiến độ thực hiện các vòng lặp review mã nguồn và trạng thái hoàn thành từng milestone.
- `.agents/teamwork_preview_explorer_api_1/BRIEFING.md` (simple): Tài liệu tóm tắt nhiệm vụ (briefing) của explorer điều tra mã nguồn API và Services, ghi nhận phạm vi rà soát, ràng buộc và các quyết định kỹ thuật chính.
- `.agents/teamwork_preview_explorer_api_1/ORIGINAL_REQUEST.md` (simple): Yêu cầu nhiệm vụ ban đầu cho explorer thực hiện rà soát toàn diện mã nguồn backend FastAPI và các service nghiệp vụ trong hệ thống.

### Tầng Kiểm thử (`layer:tests` - 85 tệp)

Bộ kiểm thử tự động pytest bao gồm unit test, integration test, benchmark hiệu năng và kiểm thử E2E

**Các tệp tiêu biểu**:
- `sever/tests/test_bilibili_source_service.py` (simple): Service nguồn Bilibili: theo dõi uploader/playlist và phát hiện video mới. Định nghĩa chính: _BilibiliService, test_source_html_fetch_uses_runtime_bilibili_scan_tier, test_discover_videos_expands_direct_bv_when_html_has_series_context, test_discover_videos_expands_explicit_series_url.
- `sever/tests/test_singleton_workers.py` (complex): Kiểm thử tính đơn nhất của worker qua reconciler/registry. Định nghĩa chính: test_publish_worker_is_marked_singleton, test_non_singleton_workers_remain_scalable, test_is_singleton_worker_handles_unknown_names, test_enforce_singleton_scale_allows_zero_or_one, test_enforce_singleton_scale_rejects_above_one, test_enforce_singleton_scale_ignores_non_singleton_workers. Singleton worker constraint enforcement. Defends the invariant that worker types flagged ``singleton=True`` (notably ``publish``) onl
- `sever/tests/test_browser_profile_sessions.py` (complex): Quản lý phiên hồ sơ trình duyệt, khóa và tái sử dụng context. Định nghĩa chính: _chrome_expiry_microseconds, _build_chrome_cookies_db, test_has_session_returns_true_when_v11_encrypted_sessionid_is_present, test_has_session_returns_false_when_sessionid_is_missing, test_has_session_returns_false_when_sessionid_is_expired, test_has_session_returns_false_when_cookies_db_missing. Tests for browser_profile_sessions: TikTok session presence checks. Regression: on Linux Chrome ≥80 with KDE/portal secret
- `sever/tests/test_tts_service.py` (moderate): Service TTS: chọn engine/giọng nói và tổng hợp âm thanh cho segment. Định nghĩa chính: test_tts_service_rejects_legacy_tiktok_engine_with_operator_error, test_tts_service_rejects_unknown_engine_without_fallback, test_tts_adapter_passes_redis_to_tts_service, test_piper_engine_generate_success, test_piper_engine_generate_returns_false_on_missing_model, test_tts_service_routes_piper_engine_to_piper_generator.
- `sever/tests/test_external_upload_api.py` (moderate): Endpoint nhận yêu cầu đăng tải từ hệ thống ngoài, đẩy vào hàng đợi upload. Định nghĩa chính: client, test_list_external_channels, test_create_external_upload_with_file, test_get_external_upload_status, test_get_external_upload_not_found.
- `sever/tests/test_tts_voice_seed.py` (simple): Kiểm thử seed dữ liệu giọng nói TTS mặc định trong DB. Định nghĩa chính: test_tts_voices_are_seeded_when_database_is_empty, test_default_voices_include_f5_ngoc_huyen. Legacy TikTok engine removed — seeded voices route to the remote provider. Local Piper voice is seeded alongside the remote voices.
- `sever/tests/test_admin_config_service.py` (moderate): Service cầu nối cấu hình quản trị, đồng bộ SQLite từ cài đặt đang hoạt động. Định nghĩa chính: test_admin_config_service_projects_browser_profiles_to_redis, test_backfill_sqlite_from_active_settings, test_activate_settings_payload_persists_empty_shared_tiers, test_shared_tiers_hydrate_provider_connection_fields, test_shared_tiers_replace_masked_connection_fields.
- `sever/tests/test_frontend_alignment.py` (complex): Kiểm thử căn chỉnh frontend-backend: schema job, profile và hàng đợi. Định nghĩa chính: test_job_detail_payload_includes_pipeline_meta, test_job_detail_payload_keeps_missing_chunk_pending, test_job_detail_payload_rolls_up_chunk_and_segment_state, test_flatten_browser_profile_exposes_upload_target_fields, test_flatten_browser_profile_exposes_tiktok_tts_profile_link, test_tiktok_browser_profile_readiness_separates_upload_from_tts_session.

## 4. Guided Tour (Lộ trình đọc code từng bước)

### Bước 1: Tổng quan kiến trúc hệ thống

Khởi đầu với tài liệu kiến trúc tổng thể, mô tả toàn bộ luồng tự động hóa media và pipeline xử lý job của sever_v2.

**Tệp cần kiểm tra**:
- `ARCHITECTURE.md`
- `CLAUDE.md`
- `DEPENDENCY_MAP.md`

### Bước 2: Điểm khởi động Backend (FastAPI Entrypoint)

Khởi tạo ứng dụng FastAPI, cấu hình CORS, lifespan quản lý vòng đời tài nguyên, nạp router và tích hợp middleware.

**Tệp cần kiểm tra**:
- `sever/api/app.py`
- `sever/runtime.py`

### Bước 3: Điểm khởi động Frontend (React Vite)

Cấu hình build Vite, điểm mount ứng dụng React và cấu hình định tuyến trang chính trong fontend_v3.

**Tệp cần kiểm tra**:
- `fontend_v3/src/main.tsx`
- `fontend_v3/src/App.tsx`
- `fontend_v3/vite.config.ts`

### Bước 4: Nền tảng Core: Blackboard & Hợp đồng dữ liệu

Trọng tâm kiến trúc dữ liệu dùng chung (Blackboard), cơ chế Compare-And-Swap (CAS), các hợp đồng dữ liệu và máy trạng thái.

**Tệp cần kiểm tra**:
- `sever/core/blackboard.py`
- `sever/core/contracts.py`
- `sever/core/stage_worker_base.py`
- `sever/core/stage_readiness.py`

### Bước 5: Pipeline Workers: Chuỗi xử lý video tuần tự

Các worker độc lập chạy ngầm: tải media Bilibili, bóc tách audio, nhận dạng giọng nói STT, dịch thuật và tổng hợp giọng nói TTS.

**Tệp cần kiểm tra**:
- `sever/workers/download_worker.py`
- `sever/workers/job_init_worker.py`
- `sever/workers/stt_worker.py`
- `sever/workers/translate_worker.py`
- `sever/workers/tts_worker.py`

### Bước 6: Render hoàn thiện: Overlay & Concat Video

Render phụ đề song ngữ, watermark hình ảnh và ghép nối thành phẩm video đa nền tảng chất lượng cao.

**Tệp cần kiểm tra**:
- `sever/workers/overlay_chunk_worker.py`
- `sever/workers/final_concat_worker.py`
- `sever/services/overlay_render_service.py`

### Bước 7: Tầng API & Dịch vụ điều khiển

Các endpoint RESTful quản lý vòng đời job, cấu hình hệ thống động, theo dõi tiến độ và xử lý danh sách upload.

**Tệp cần kiểm tra**:
- `sever/api/routes/jobs.py`
- `sever/api/routes/api.py`
- `sever/api/services/jobs.py`
- `sever/api/services/settings.py`

### Bước 8: Hàng đợi Đăng tải đa nền tảng (Upload Queue)

Hệ thống quản lý hàng đợi đăng tải video lên YouTube, TikTok, Facebook tự động và tác tử giám sát AI Sentinel.

**Tệp cần kiểm tra**:
- `sever/upload_queue/worker.py`
- `sever/upload_queue/ai_sentinel.py`
- `sever/upload_queue/youtube_api_uploader.py`
- `sever/upload_queue/tiktok_uploader.py`
- `sever/upload_queue/facebook_uploader.py`

### Bước 9: Giao diện Quản trị & Giám sát (Frontend Pages)

Các màn hình chính hiển thị dashboard giám sát thời gian thực, quản lý job, cấu hình tham số và nhật ký thực thi.

**Tệp cần kiểm tra**:
- `fontend_v3/src/pages/Dashboard/MonitorPage.tsx`
- `fontend_v3/src/pages/Jobs/JobListPage.tsx`
- `fontend_v3/src/pages/UploadQueuePage.tsx`
- `fontend_v3/src/pages/Settings/SettingsPage.tsx`

### Bước 10: Control Plane & Điều phối tiến trình

Bộ quản lý tiến trình ProcessManager, Worker Factory, Registry và Reconciler đảm bảo worker luôn hoạt động đúng trạng thái mong muốn.

**Tệp cần kiểm tra**:
- `sever/control/process_manager.py`
- `sever/control/factory.py`
- `sever/control/registry.py`
- `sever/control/reconciler.py`

### Bước 11: Khả năng Phục hồi sự cố & Tự chẩn đoán (Recovery)

Cơ chế chụp snapshot trạng thái, phân loại lỗi, Series Doctor và thực thi tự động phục hồi pipeline khi gặp sự cố ngoài dự kiến.

**Tệp cần kiểm tra**:
- `sever/recovery/recovery_worker.py`
- `sever/recovery/classifier.py`
- `sever/recovery/series_doctor.py`
- `sever/recovery/recovery_executor.py`

### Bước 12: Hạ tầng Container & Thiết lập môi trường

Tập hợp các script khởi chạy hệ thống, file Docker Compose orchestrate các container backend/frontend/Redis và cấu hình runtime.

**Tệp cần kiểm tra**:
- `docker-compose.yml`
- `run.sh`
- `dev_workers_terminal.sh`
- `sever/config/runtime_settings.py`

## 5. Complexity Hotspots (Các khu vực logic phức tạp)

Những tệp có độ phức tạp cao (`complex`) cần nắm vững trước khi chỉnh sửa:

1. **`sever/adapters_tts.py`**
   - *Vai trò*: Adapter TTS, chuẩn hóa các engine giọng nói cho pipeline xử lý media. Định nghĩa chính: RemoteTTSEngine, PiperEngine, TTSAdapter, _resolve_tts_model, invalidate_provider_cache.
   - *Tags*: `tts, giong-noi, backend`
2. **`sever/api/services/settings.py`**
   - *Vai trò*: Service đọc/ghi cài đặt runtime, kích hoạt và kiểm tra tầng dịch vụ. Định nghĩa chính: _record_payload, settings_payload_from_snapshot, hydrated_shared_tier_configs, _sqlite_settings_overlay, _compose_settings_snapshot, _redact_secrets. Include SQLite-managed fields that the frontend needs for display
   - *Tags*: `service, lop-dich-vu, cau-hinh`
3. **`sever/control/process_manager.py`**
   - *Vai trò*: Quản lý tiến trình worker: khởi tạo, giám sát và thu hồi. Định nghĩa chính: ManagedProcess, ProcessWorkerManager, _rotate_worker_log_if_needed, _is_terminal_mode, adopt_orphan_workers.
   - *Tags*: `dieu-phoi, runtime, backend`
4. **`sever/api/app.py`**
   - *Vai trò*: Điểm khởi động FastAPI, đăng ký router, middleware và vòng đời runtime. Định nghĩa chính: _is_startup_sanitize_enabled, _is_startup_resume_enabled, _run_startup_steps, _check_redis, initialize_runtime, shutdown_runtime. FastAPI application entry point for sever API. Provides dependency injection for Redis and BlackboardClient, includes all route modules, and manages startup/shutdown lifecycle.
   - *Tags*: `entry-point, khoi-dong, backend, tested`
5. **`sever/api/services/system.py`**
   - *Vai trò*: Service trạng thái hệ thống, worker và điều khiển quy mô. Định nghĩa chính: build_system_status_payload, system_status_response_from_payload, build_system_capabilities_payload, build_system_control_response, build_missing_worker_error, build_invalid_scale_error.
   - *Tags*: `service, lop-dich-vu, backend, tested`
6. **`sever/api/routes/api.py`**
   - *Vai trò*: Router API tổng hợp, gom endpoint quản trị pipeline và điều phối worker. Định nghĩa chính: CreateJobRequest, JobSummary, JobDetail, JobList, AuditRecord, RetryRequest.
   - *Tags*: `api-handler, dinh-tuyen, backend, tested`
7. **`sever/api/services/actions.py`**
   - *Vai trò*: Service thực thi hành động điều khiển worker và pipeline qua reconciler. Định nghĩa chính: enqueue_manual_retry, _reactivate_dependent_series_jobs, _clear_recovery_terminal_fields, manual_retry_response_from_payload, cancel_job, reconcile_worker_action. If stage or item_id is missing, auto-detect the failed stage Search pipeline stages for failed state Fallback to recovery_terminal_stage or download
   - *Tags*: `service, lop-dich-vu, backend`
8. **`sever/api/routes/crud.py`**
   - *Vai trò*: Endpoint CRUD cài đặt, nhà cung cấp, giọng nói và cấu hình pipeline. Định nghĩa chính: _validate_base_url, _default_browser_profile_path, _normalize_page_target, _normalize_facebook_profile_request, browser_profile_open_url, _clean_facebook_page_url. CRUD API endpoints for sever frontend integration. Provides endpoints that map to the frontend's expected envelope format: {success, data, message, detail} Routes: /api/settings/* 
   - *Tags*: `api-handler, dinh-tuyen, backend, tested`
9. **`sever/core/watcher_state.py`**
   - *Vai trò*: Quản lý trạng thái nguồn theo dõi, playlist và lô phim ngắn. Định nghĩa chính: WatcherStateClient. WatcherStateClient — Authority cho Watcher-specific state. Theo Constitution Rule 5, state authority phải được tập trung. WatcherStateClient quản lý: - Playlist source metadata (pl
   - *Tags*: `giam-sat, watcher, backend`
10. **`sever/api/routes/external_upload.py`**
   - *Vai trò*: Endpoint nhận yêu cầu đăng tải từ hệ thống ngoài, đẩy vào hàng đợi upload. Định nghĩa chính: _is_channel_session_ready, list_external_channels, create_external_upload, get_external_upload_status, retry_external_upload, cancel_external_upload.
   - *Tags*: `api-handler, dinh-tuyen, dang-tai, nen-tang`
11. **`sever/api/services/jobs.py`**
   - *Vai trò*: Service nghiệp vụ job: tạo, truy vấn trạng thái, phân trang và lịch sử pipeline. Định nghĩa chính: decode_hash, is_job_root_key, build_create_job_fields, build_job_summary_payload, job_summary_from_payload, job_summary_response_from_payload.
   - *Tags*: `service, lop-dich-vu, cong-viec, tested`
12. **`sever/browser_controller/worker.py`**
   - *Vai trò*: Worker điều khiển trình duyệt, thực thi lệnh mở URL, quét và đồng bộ phiên. Định nghĩa chính: BrowserProfileProcessManager, BrowserControllerWorker. TTL for the reservation key set by _handle_reserve. Mirrors UploadQueueWorker.PROFILE_RESERVATION_TTL_SECONDS (30 min): a crashed controller must not brick a profile with an immort
   - *Tags*: `trinh-duyet, backend, python`
13. **`sever/data/db.py`**
   - *Vai trò*: Lớp truy cập SQLite: cài đặt, nhà cung cấp, hồ sơ, tài khoản và danh sách phát. Định nghĩa chính: SettingsDB, ProvidersDB, BrowserProfilesDB, TTSVoicesDB, BilibiliAccountDB, TikTokAccountDB. SQLite database module for sever application data. Tables: settings, providers, browser_profiles, tts_voices, bilibili_cookies, playlists
   - *Tags*: `database, sqlite, backend, tested`
14. **`sever/config/activation.py`**
   - *Vai trò*: Quản lý chế độ kích hoạt và chính sách dự phòng của cấu hình runtime. Định nghĩa chính: ConfigChangeType, ConfigActivationRecord, ConfigVersionHistory, _ensure_config_dir, get_config_history_path, get_config_active_path. Config activation storage, rollback/version persistence, and audit emission. Implements the declared config policy contract for activation storage, rollback expectations, and audit
   - *Tags*: `configuration, cau-hinh, backend, tested`
15. **`sever/runtime.py`**
   - *Vai trò*: Điểm vào runtime, khởi động API và các worker nền của hệ thống. Định nghĩa chính: SupervisorLoop, _SafeRotatingFileHandler, _validate_supervisor_interval, reconcile_from_control_state, _check_redis_connection, run_supervisor.
   - *Tags*: `entry-point, khoi-dong, backend, tested`
