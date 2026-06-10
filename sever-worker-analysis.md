# Worker Nghiệp Vụ Analysis

## Worker Registry (control/registry.py)

| Worker | Category | Default Scale | Singleton | 
|--------|----------|--------------|-----------|
| job_init | pipeline | 1 | |
| metadata | pipeline | 1 | |
| download | pipeline | 2 | |
| watermark | pipeline | 2 | |
| audio_chunk | pipeline | 2 | |
| stt | pipeline | 2 | |
| translate | pipeline | 3 | |
| tts | pipeline | 3 | |
| overlay_chunk | pipeline | 2 | |
| final_concat | pipeline | 1 | |
| publish | pipeline | 1 | ✓ singleton |
| upload_queue | control | - | |
| browser_controller | control | - | |
| watcher | control | - | |
| observer | control | - | |
| recovery | control | - | |
| telemetry_delivery | control | - | |

## Line Count Heatmap (càng đỏ càng quá tải)

```
recovery_worker.py         1991 ████████████████████████████████ 🔴 QUÁ TẢI
watcher_worker.py           749 ████████████                   🟡
upload_queue/worker.py      720 ███████████                   🟡
facebook_uploader.py        914 ██████████████                 🔴
youtube_uploader.py         859 █████████████                  🟡
browser.py (downloader)     596 █████████                      🟡
classifier.py               535 ████████                       🟡
publish_worker.py           481 ███████                         🟢
observer_worker.py          373 █████                           🟢
tts_worker.py               399 ██████                          🟢
tiktok_uploader.py          351 █████                           🟢
snapshot.py                 342 █████                           🟢
job_init_worker.py          282 ████                            🟢
translate_worker.py         258 ████                            🟢
worker.py (browser_ctrl)    258 ████                            🟢
final_concat_worker.py      241 ███                             🟢
utils.py (downloader)       236 ███                             🟢
bbdown.py                   224 ███                             🟢
metadata_worker.py          214 ███                             🟢
download_worker.py          206 ███                             🟢
overlay_chunk_worker.py     193 ███                             🟢
publish_bridge.py           173 ██                              🟢
watermark_worker.py         158 ██                              🟢
monitor.py (downloader)     120 █                               🟢
stt_worker.py               119 █                               🟢
audio_chunk_worker.py       102 █                               🟢
base.py (downloader)         48                                🟢
```

---

## Từng Worker — Nghiệp Vụ & Đánh Giá

### Pipeline Workers

#### job_init_worker.py (282 lines) 🟢 OK
- **Việc:** Tạo job từ watcher source queue, validate URL, detect source type, ghi Redis state
- **Tách:** Clean — 1 đầu vào (watcher queue), 1 đầu ra (metadata queue)
- **Đánh giá:** Vừa phải. Không cần tách.

#### metadata_worker.py (214 lines) 🟢 OK
- **Việc:** Fetch metadata (title, duration, thumbnails) từ Bilibili API / yt-dlp
- **Tách:** Clean single responsibility
- **Đánh giá:** OK

#### download_worker.py (206 lines) 🟢 OK
- **Việc:** Download video qua BBDown, DrissionPage browser, fallback strategies
- **Tách:** Strategy pattern đã tách vào `downloader/strategies/` (base.py + bbdown.py + browser.py = 868 lines total)
- **Đánh giá:** OK. Logíc nặng trong strategies, worker nhẹ.

#### watermark_worker.py (158 lines) 🟢 OK
- **Việc:** Detect + remove watermark từ video (OCR, frame analysis)
- **Đánh giá:** OK

#### audio_chunk_worker.py (102 lines) 🟢 Sạch nhất
- **Việc:** Tách audio thành chunks theo segments
- **Đánh giá:** Mẫu mực. Worker nhỏ gọn, service logic nằm trong `audio_chunk_service.py (247 lines)`

#### stt_worker.py (119 lines) 🟢 OK
- **Việc:** Speech-to-text via Whisper
- **Đánh giá:** OK. Service logic nặng nhưng đã tách ra (`stt_service.py`)

#### translate_worker.py (258 lines) 🟢 OK
- **Việc:** Dịch segments, domino pattern
- **Tách:** Service logic trong `translation_service.py (346 lines)`
- **Đánh giá:** Worker OK. **Lưu ý:** Translate có cả logic domino + fallback persist + emit_next — hơi nhiều pattern trong 258 lines nhưng vẫn ổn

#### tts_worker.py (399 lines) 🟢 OK (cận biên)
- **Việc:** Text-to-speech generation, GPU ownership management, silence fallback
- **Tách:** Engine logic trong `tts_service.py (605 lines)`
- **Đánh giá:** Hơi dài nhưng vì có GPU lease + multi-engine resolve + retry logic. Có thể tách `GPU ownership` ra module riêng.

#### overlay_chunk_worker.py (193 lines) 🟢 OK
- **Việc:** Render overlay (subtitle, blur, logo) cho từng chunk
- **Đánh giá:** OK. Service nặng (`overlay_render_service.py 1298 lines`)

#### final_concat_worker.py (241 lines) 🟢 OK
- **Việc:** Ghép các chunk segments thành video cuối, xử lý short-film series
- **Đánh giá:** OK. Short film logic chiếm ~100 lines. Có thể tách short_film thành worker riêng nếu short film flow phức tạp hơn.

#### publish_worker.py (481 lines) 🟡 Cận quá tải
- **Việc:** Kiểm tra readiness, backfill series index, xử lý publish order blocking, target platform routing, gọi upload queue
- **Tách:** Nghiệp vụ quá nhiều:
  - Series episode ordering & backfill
  - Platform target detection (TikTok/YouTube/Facebook)
  - Short film publish logic
  - Upload queue integration
- **Đề xuất:** Tách `series_order_controller.py` + `platform_target_resolver.py` — giữ publish_worker ~250 lines

#### publish_bridge.py (173 lines) 🟢 OK
- **Việc:** Bridge async → sync cho upload queue workers
- **Đánh giá:** Ngắn gọn. Nhưng vì có `asyncio.run()` với foreign-loop (CRITICAL bug 1.4), cần refactor.

#### watcher_worker.py (749 lines) 🟡 QUÁ TẢI
- **Việc:** Quá nhiều:
  1. Queue command handler (scan, add, remove sources)
  2. Backfill source job index
  3. Drip feed video từ source queue → pipeline jobs
  4. Source metadata management
  5. Queue rewrite & cleanup
  6. Short film source handling
  7. Source registration & scan
  8. Periodic loop + consumer loop
- **Đánh giá:** Nghiệp vụ đa dạng nhất trong tất cả workers. Xứng đáng tách thành 2-3 files:
  1. `watcher_command_handler.py` — xử lý command envelopes
  2. `watcher_drip_feeder.py` — drip feed + pipeline job creation
  3. `watcher_worker.py` — orchestration (giữ ~200 lines)

### Upload Queue Workers

#### upload_queue/worker.py (720 lines) 🟡 QUÁ TẢI
- **Việc:** Quá nhiều vai trò:
  1. Entry management (scan active, read manifests, list/sort entries)
  2. Publishing orchestration (chọn uploader theo platform)
  3. Browser profile management (reserve, ensure open, close)
  4. Upload state machine (pending → uploading → done/failed)
  5. Requeue + retry + recover stale entries
  6. Facebook-specific slot scheduling
- **Đề xuất:** Tách:
  1. `upload_queue_manager.py` — entry lifecycle (pending/uploading/done/failed)
  2. `upload_queue_publisher.py` — gọi uploader + browser profile

#### facebook_uploader.py (914 lines) 🟠 QUÁ TẢI (đỉnh)
- **Việc:** Quá nhiều platform logic:
  1. Playwright browser management
  2. CDP file chooser integration
  3. Post scheduling
  4. Share-to-feed toggle
  5. Upload progress detection (4 methods)
  6. Error handling + retry
  7. Session/profile management
- **Đề xuất:** Tách Facebook uploader thành:
  1. `facebook_upload_core.py` — file chooser + upload flow (~350 lines)
  2. `facebook_upload_ui.py` — dialogs, popups, scheduling (~350 lines)  
  3. `facebook_upload_error.py` — error detection + retry (~200 lines)

#### youtube_uploader.py (859 lines) 🟠 QUÁ TẢI
- **Việc:** Tương tự Facebook:
  1. Multiple page navigation (upload page, videos page)
  2. Form filling (title, description, thumbnail, tags, visibility)
  3. Wizard/dialog handling
  4. URL extraction sau publish
  5. Error + DOM dump debugging
- **Đề xuất:** Tách method groups thành mixins hoặc helpers:
  1. `youtube_upload_form.py` — form filling (title, desc, thumbnail)
  2. `youtube_upload_publish.py` — publish + url extraction + dialog

#### tiktok_uploader.py (351 lines) 🟢 OK
- **Việc:** Upload video lên TikTok
- **Đánh giá:** OK. Post-confirmation + dismiss popups logic hơi rối nhưng chấp nhận được cho browser automation.

### Control Workers

#### recovery_worker.py (1991 lines) 🔴 QUÁ TẢI NGHIÊM TRỌNG
- **Việc:** File lớn nhất toàn bộ codebase. Chứa:
  1. Candidate building & scanning
  2. Classification logic
  3. Recovery execution (12-step chain)
  4. Chunk/segment rollback
  5. Queue gap detection
  6. Cleanup + state healing
  7. Audit logging
- **Đánh giá:** Nghiệp vụ quá nặng cho 1 file. Cần tách ngay:
  1. `recovery_candidate_builder.py` — build + scan candidates
  2. `recovery_executor.py` — execute decision (rollback, cleanup, enqueue)
  3. `recovery_worker.py` — orchestration ~300 lines
  4. Giữ `classifier.py` + `snapshot.py` + `audit.py` riêng (đã tách tốt)

#### classifier.py (535 lines) 🟡 Cận quá tải
- **Việc:** Phân loại trạng thái recovery candidate, quyết định action
- **Đánh giá:** Hơi dài. Có thể tách stage-specific classification ra file riêng (classify_stages.py ~200 lines). Nhưng ổn cho hiện tại.

#### observer_worker.py (373 lines) 🟢 OK
- **Việc:** Observe worker heartbeats, emit dead worker events
- **Đánh giá:** OK

#### telemetry/ (2 files, ~117 lines each) 🟢 OK
- **Việc:** Thu thập + gửi telemetry lên Amplitude
- **Đánh giá:** Nhỏ gọn. OK

### Downloader Strategies

#### browser.py (596 lines) 🟡 QUÁ TẢI
- **Việc:** DrissionPage-based browser download
- **Nghiệp vụ:**
  1. Browser path resolution
  2. Cookie injection
  3. Download monitoring
  4. URL resolution & fixup
  5. Browser launch management
- **Đề xuất:** Tách browser launcher ra `browser_launcher.py` (~150 lines). Giữ strategy ~400 lines.

---

## Tổng Kết: Worker Health

### 🔴 Cần tách gấp
| Worker | Lines | Root Cause | Tách thành |
|--------|-------|------------|------------|
| **recovery_worker.py** | 1991 | Gộp 5+ nghiệp vụ khác nhau | candidate_builder, executor, worker |
| **facebook_uploader.py** | 914 | 3 nghiệp vụ: upload, UI, error handling | upload_core, upload_ui, upload_error |
| **youtube_uploader.py** | 859 | Form + publish + URL extraction 1 file | upload_form, upload_publish |

### 🟡 Cần tách (khi có thời gian)
| Worker | Lines | Lý do |
|--------|-------|-------|
| **watcher_worker.py** | 749 | 4 nghiệp vụ: command, backfill, drip, short_film |
| **upload_queue/worker.py** | 720 | Entry lifecycle + publish orchestration + browser profile |
| **publish_worker.py** | 481 | Series order + platform target + short film |
| **classifier.py** | 535 | Stage-specific classification có thể tách |
| **browser.py (downloader)** | 596 | Browser launcher riêng |

### 🟢 Ổn
All pipeline workers ≤ 400 lines, đa số ≤ 250 lines. OK.

### ✨ Worker sạch nhất
1. `audio_chunk_worker.py` (102 lines) — single responsibility, service tách biệt
2. `stt_worker.py` (119 lines) — mẫu mực
3. `watermark_worker.py` (158 lines) — đúng chuẩn
