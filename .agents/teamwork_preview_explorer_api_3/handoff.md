# Handoff Report — Báo cáo Đánh giá Toàn diện Mã nguồn sever/api/ và sever/services/

## 1. Observation (Quan sát trực tiếp)

Dưới đây là các quan sát thực tế thu thập từ mã nguồn của hệ thống:

### A. Lỗi Logic và Cú pháp (Logic & Syntax Bugs)

*   **Lỗi tham chiếu hàm không gọi trong Rate Limiter Middleware:**
    *   **File:** `sever/api/app.py:L176`
    *   **Mã nguồn:**
        ```python
        if not _is_startup_resume_enabled:  # skip for tests
            return await call_next(request)
        ```
    *   **Chi tiết:** `_is_startup_resume_enabled` là một hàm (định nghĩa tại `L42`), nhưng ở đây được gọi như một biến/đối tượng hàm mà không có dấu ngoặc tròn `()`. Điều này khiến biểu thức `not _is_startup_resume_enabled` luôn có giá trị `False` (do đối tượng hàm luôn là True), dẫn đến việc rate limiter không bao giờ được bỏ qua trong môi trường test như mong muốn.

*   **Lỗi AttributeError khi giải quyết Edge TTS Engine:**
    *   **File:** `sever/adapters_tts.py:L280`
    *   **Mã nguồn:**
        ```python
        def _resolve_edge(self, voice_id: str) -> tuple[Any, str]:
            try:
                from workers.tts.edge_tts_worker import EdgeTTSWorker  # type: ignore
            except ImportError:
                return self._tts_service()._edge, voice_id
        ```
    *   **Chi tiết:** Trong trường hợp không import được `EdgeTTSWorker`, adapter cố gắng fallback bằng cách lấy `self._tts_service()._edge`. Tuy nhiên, trong hàm khởi tạo `__init__` của lớp `TTSService` (tại `sever/services/tts_service.py`), thuộc tính `_edge` hoàn toàn **không được định nghĩa**. Điều này sẽ gây ra lỗi runtime `AttributeError: 'TTSService' object has no attribute '_edge'`.

*   **Lỗi import sai đường dẫn làm hỏng cơ chế Scraper Fallback trong Metadata:**
    *   **File:** `sever/services/metadata_service.py:L191`
    *   **Mã nguồn:**
        ```python
        from shared.bilibili_scraper import BilibiliScraper
        ```
    *   **Chi tiết:** Thư mục/module `shared.bilibili_scraper` không tồn tại trong codebase. File scraper duy nhất có sẵn là `sever/services/bilibili_scraper_service.py` (chứa class `BilibiliScraperService`). Do lỗi import sai này, tầng fallback thứ 3 (`_try_browser_scraper`) trong `metadata_service.py` sẽ luôn ném ra lỗi `ModuleNotFoundError` và thất bại.

*   **Lỗi NameError và thiếu tham số trong cơ chế xử lý ngoại lệ của Artifacts Service:**
    *   **File:** `sever/api/services/artifacts.py:L45`
    *   **Mã nguồn:**
        ```python
        except Exception:
            logger.warning("artifacts: failed to list job %s artifacts", job_id, exc_info=True)
        ```
    *   **Chi tiết:** Lớp `ArtifactService` và hàm `_scan_dir` không hề import hay định nghĩa đối tượng `logger`. Ngoài ra, tham số `job_id` cũng không nằm trong phạm vi truy cập (scope) của hàm `_scan_dir`. Khi có ngoại lệ xảy ra trong khối `try`, trình thông dịch sẽ ném ra lỗi `NameError` (do thiếu `logger` và `job_id`), che lấp lỗi gốc và làm crash endpoint thay vì xử lý lỗi một cách an toàn.

*   **SSRF Guard chặn việc kiểm tra cấu hình Local Tier trong Test Tier API:**
    *   **File:** `sever/api/routes/crud.py:L555`
    *   **Mã nguồn:**
        ```python
        base_url = _validate_base_url(base_url)
        ```
    *   **Chi tiết:** Hàm `test_tier` gọi `_validate_base_url(base_url)` mà không truyền tham số `allow_private=True`. Khi người dùng cố gắng kiểm tra các AI provider chạy local hợp lệ (như Ollama tại `http://localhost:11434` hoặc Copilot tại `http://localhost:8002/v1`), SSRF Guard sẽ giải quyết địa chỉ này thành IP local/loopback và ngay lập tức ném ra lỗi `HTTPException (400)` ngăn cản việc test.

*   **Audio Data của Voice Clone bị vứt bỏ hoàn toàn sau khi tải lên:**
    *   **File:** `sever/api/services/profiles.py:L203` và `sever/api/routes/api.py:L859`
    *   **Mã nguồn:**
        ```python
        async def create_voice(
            self, name: str, audio_data: bytes, text: Optional[str] = None, engine: str = "f5", language: Optional[str] = None
        ) -> dict[str, object]:
            ...
            # Seed into SQLite
            existing = TTSVoicesDB.list()
            if not any(v["voice_id"] == voice_id for v in existing):
                TTSVoicesDB.create(...)
            ...
            return {"voice_id": voice_id, "name": name, "provider": engine, "language": language or ""}
        ```
    *   **Chi tiết:** Endpoint nhận file audio upload từ người dùng dưới dạng `audio: UploadFile`, đọc toàn bộ bytes vào `audio_data` và truyền vào `create_voice`. Tuy nhiên, trong `create_voice`, dữ liệu nhị phân `audio_data` **không được ghi ra đĩa hay lưu vào cơ sở dữ liệu** mà bị bỏ qua hoàn toàn. Hệ thống chỉ tạo một bản ghi metadata trong SQLite. Đối với các công cụ tạo giọng clone (như F5), việc thiếu file audio gốc làm dữ liệu tham chiếu (reference audio) sẽ khiến việc gen giọng sau đó thất bại hoặc không thể thực hiện được.

### B. Vấn đề Đa luồng và Concurrency (Race Conditions & Concurrency)

*   **Kết nối SQLite đơn lẻ dùng chung giữa toàn bộ các Thread (Shared Connection Danger):**
    *   **File:** `sever/data/db.py:L133-L160`
    *   **Mã nguồn:**
        ```python
        _connection: sqlite3.Connection | None = None
        def _get_connection() -> sqlite3.Connection:
            global _connection
            if _connection is None:
                _connection = sqlite3.connect(str(_DB_PATH), check_same_thread=False)
                ...
            return _connection
        ```
    *   **Chi tiết:** Hàm `_get_connection` trả về duy nhất một đối tượng kết nối SQLite toàn cục (`_connection`). Vì FastAPI chạy các endpoint đồng bộ trong một thread pool (`run_in_threadpool`), nhiều luồng xử lý đồng thời sẽ sử dụng chung đối tượng kết nối này. Dù có cài đặt `check_same_thread=False` và chế độ `WAL`, việc dùng chung một kết nối để thực hiện các câu lệnh commit/rollback đồng thời từ các luồng khác nhau sẽ gây ra hiện tượng nhiễm độc transaction (một luồng commit nhầm công việc chưa hoàn thành của luồng khác), khóa cơ sở dữ liệu (`database is locked`), hoặc lỗi hỏng dữ liệu (data corruption).

*   **Xung đột thư mục User Data của Browser Scraper:**
    *   **File:** `sever/services/bilibili_scraper_service.py:L18`
    *   **Mã nguồn:**
        ```python
        self.profile_dir = str(Path.home() / ".config" / "bilibili_browser" / profile_name)
        ```
    *   **Chi tiết:** Đường dẫn profile của Chrome được cố định theo `profile_name` (mặc định là `"default"`). Nếu có nhiều tác vụ quét danh sách video (playlist scraper) chạy đồng thời cùng sử dụng profile này, các instance Chromium sẽ cố ghi và khóa chung một thư mục dữ liệu, dẫn đến lỗi xung đột truy cập file và khiến trình duyệt không thể khởi động.

*   **Race Condition khi lập lịch xuất bản video (Publish Scheduling Race):**
    *   **File:** `sever/services/publish_service.py:L118` và `L143`
    *   **Chi tiết:** Hàm `_next_scheduled_time` thực hiện đọc các file `manifest.json` trong thư mục `pending/*/` để tính toán slot đăng bài khả dụng tiếp theo. Khi có nhiều yêu cầu xuất bản xảy ra đồng thời, các tiến trình sẽ đọc cùng một trạng thái đĩa, tính ra cùng một slot trống và cùng ghi đè/đăng ký vào slot đó. Điều này phá vỡ luật giãn cách đăng bài (upload pacing) của kênh.

### C. Rò rỉ Tài nguyên (Subprocess & Connection Leaks)

*   **Rò rỉ tiến trình con FFmpeg khi xảy ra Timeout:**
    *   **Các file ảnh hưởng:**
        *   `sever/services/render_service.py:L82` (hàm `render_segment`)
        *   `sever/services/render_service.py:L142` (hàm `render_no_transcript`)
        *   `sever/services/qc_service.py:L59` (hàm `_duration_with_ffmpeg`)
        *   `sever/services/qc_service.py:L130` (hàm `trim_silence`)
        *   `sever/services/audio_chunk_service.py:L138` (hàm `_resolve_audio_source`)
        *   `sever/services/audio_chunk_service.py:L242` (hàm `_split_video_chunks`)
        *   `sever/services/metadata_service.py:L162` (hàm `_try_ytdlp`)
    *   **Mã nguồn mẫu:**
        ```python
        proc = await asyncio.create_subprocess_exec(...)
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        ```
    *   **Chi tiết:** Khi gọi `asyncio.wait_for` với một giá trị `timeout`, nếu thời gian thực thi vượt quá giới hạn, hệ thống sẽ ném ra ngoại lệ `TimeoutError`. Tuy nhiên, tiến trình con (subprocess) được tạo ra bởi `create_subprocess_exec` **không tự động bị tiêu diệt**. Do mã nguồn ở các vị trí trên không thực hiện việc gọi `proc.kill()` và `await proc.wait()` trong khối xử lý ngoại lệ, các tiến trình FFmpeg/yt-dlp mồ côi sẽ tiếp tục chạy ngầm vô hạn trên hệ điều hành, làm cạn kiệt tài nguyên CPU/GPU và gây lỗi treo máy (DoS).

*   **Rò rỉ kết nối Redis trong các Dependency:**
    *   **File:** `sever/api/app.py:L258`
    *   **Mã nguồn:**
        ```python
        async def get_redis() -> aioredis.Redis:
            if _redis_client is None:
                return aioredis.from_url(get_redis_url(), decode_responses=False)
            return _redis_client
        ```
    *   **Chi tiết:** Khi chạy ngoài vòng đời lifespan (ví dụ trong các test case), `_redis_client` là `None`. Hàm `get_redis` sẽ trả về một kết nối Redis mới tạo qua `aioredis.from_url`. Tuy nhiên, do dependency này không được viết dưới dạng async generator có lệnh `yield` và đóng kết nối ở khối `finally`, kết nối mới tạo ra này sẽ không bao giờ được đóng lại, gây rò rỉ kết nối Redis (Connection Leak).

### D. Các vấn đề Hiệu năng nghiêm trọng (Performance & Blocking Loops)

*   **Quét toàn bộ Keyspace Redis (Unbounded Redis SCAN):**
    *   **Các file ảnh hưởng:**
        *   `sever/services/watcher.py:L72-L82` (hàm `get_playlist_videos`)
        *   `sever/services/watcher.py:L392-L400` (hàm `delete_playlist`)
        *   `sever/api/services/jobs.py:L472` (hàm `build_job_list_payload`)
        *   `sever/api/routes/short_films.py:L163` (hàm `_backfill_source_job_index`)
    *   **Chi tiết:** Các hàm trên sử dụng lệnh `SCAN` của Redis với pattern `job:*` để lọc ra danh sách job. Khi số lượng job tăng lên hàng ngàn, lệnh `SCAN` này sẽ duyệt qua toàn bộ database của Redis. Nguy hiểm hơn, trong vòng lặp kết quả quét, mã nguồn lại thực hiện lệnh **`hgetall` một cách tuần tự (sequential blocking)** cho từng key mà không gom nhóm (pipelining) hay chạy song song. Điều này làm tăng độ trễ (latency) của API lên tới vài giây và chặn toàn bộ các lệnh khác của Redis (do Redis chạy đơn luồng).

*   **Chặn Event Loop bởi các tác vụ nặng (CPU Blocking on Event Loop):**
    *   **Các file ảnh hưởng:**
        *   `sever/services/thumbnail_service.py:L48-L60`: Hàm `prepare_upload_thumbnail` là hàm `async def` nhưng lại chạy thuật toán xử lý ảnh OpenCV (`cv2`) và OCR (`pytesseract.image_to_data` tạo tiến trình đồng bộ) trực tiếp trên luồng chính của asyncio.
        *   `sever/services/watermark_vision_service.py:L72-L86`: Tương tự, hàm `detect_regions` thực hiện chạy model nhận diện chữ nặng (RapidOCR ONNX/OpenCV) trực tiếp trên event loop.
        *   `sever/services/browser_profile_sessions.py:L106-L139`: Hàm `_read_tiktok_session_from_devtools` sử dụng thư viện đồng bộ `requests` và `websocket-client` chặn luồng chính trong quá trình kết nối và lấy cookie từ Chrome DevTools.
    *   **Chi tiết:** Do chạy các tác vụ CPU-bound nặng hoặc I/O đồng bộ trực tiếp trên luồng chính của asyncio, Event Loop sẽ bị đóng băng (block) từ vài giây đến hàng chục giây. Trong thời gian này, server không thể phản hồi bất kỳ request nào khác và các worker sẽ bị mất heartbeat (dẫn đến bị hệ thống coi là đã chết/offline).

*   **Vòng lặp dịch tuần tự trong Google Translate Fallback:**
    *   **File:** `sever/services/translation_service.py:L291`
    *   **Mã nguồn:**
        ```python
        for seg in pending:
            translated = await asyncio.to_thread(translator.translate, seg.text)
        ```
    *   **Chi tiết:** Hàm thực hiện gọi dịch từng đoạn văn bản qua Google Translate tuần tự trong một vòng lặp `for`. Nếu có 50 phân đoạn cần dịch, và mỗi request mất 0.5 giây, toàn bộ tác vụ dịch sẽ mất 25 giây. Việc này nên được thực hiện song song bằng `asyncio.gather`. Ngoài ra, nếu bất kỳ lệnh gọi dịch nào ném ra lỗi, toàn bộ vòng lặp sẽ crash và các phân đoạn phía sau sẽ không bao giờ được xử lý.

### E. Không đồng bộ cấu hình (Configuration Out-of-Sync)

*   **SQLite và Redis không đồng bộ dữ liệu cấu hình tại Runtime:**
    *   **File:** `sever/api/routes/crud.py`
    *   **Chi tiết:** Khi thực hiện tạo, cập nhật, hoặc xóa Browser Profiles hoặc Render Profiles qua các CRUD endpoint (ví dụ `/api/profiles/browser` hoặc `/api/render-profiles/`), dữ liệu thay đổi chỉ được lưu vào SQLite. Các phương thức đồng bộ sang Redis như `AdminConfigService.project_browser_profile` hoàn toàn **không được gọi**. Do các worker runtime và các API V2 đọc cấu hình từ Redis, các cấu hình này sẽ bị cũ (stale) hoặc thiếu hụt hoàn toàn cho đến khi toàn bộ server được khởi động lại (do việc nạp dữ liệu từ SQLite sang Redis chỉ diễn ra một lần duy nhất tại startup).

### F. Rò rỉ thông tin nhạy cảm và lỗ hổng bảo mật (Security & Session Leakage)

*   **Rò rỉ Cookie/Session Credential ra đĩa dưới dạng plain text:**
    *   **File:** `sever/services/bilibili_service.py:L80-L91`
    *   **Chi tiết:** Hàm `get_cookie_path` xuất dữ liệu cookie chứa thông tin đăng nhập vô cùng nhạy cảm (như SESSDATA của Bilibili) ra đĩa cứng tại thư mục `data/cookies/bilibili/` dưới dạng file văn bản thuần túy (plain text) với quyền truy cập mặc định (thường là 0644). Điều này cho phép bất kỳ người dùng local nào trên server cũng có thể đọc trộm cookie. Hơn nữa, hệ thống không có cơ chế tự động xóa các file cookie cũ khi tài khoản bị xóa hoặc hết hạn.

---

## 2. Logic Chain (Chuỗi lập luận)

1.  **Từ `sever/api/app.py:L176`:** Biểu thức `if not _is_startup_resume_enabled` kiểm tra thực thể hàm thay vì giá trị trả về của nó. Vì thực thể hàm luôn được đánh giá là `True` trong Python, điều kiện này luôn trả về `False`, khiến khối lệnh bỏ qua rate limit cho test không bao giờ được thực hiện $\rightarrow$ **Kết luận: Lỗi logic vô hiệu hóa tính năng bỏ qua rate limit trong test.**
2.  **Từ `sever/adapters_tts.py:L280`:** Nhánh `except ImportError` trả về `self._tts_service()._edge`. Tuy nhiên, thuộc tính `_edge` không hề được định nghĩa trong `TTSService` $\rightarrow$ **Kết luận: Khi lỗi import xảy ra, hệ thống sẽ crash trực tiếp do lỗi AttributeError.**
3.  **Từ `sever/services/metadata_service.py:L191`:** Lệnh `from shared.bilibili_scraper import BilibiliScraper` cố gắng nạp một package không tồn tại $\rightarrow$ **Kết luận: Cơ chế cào metadata bằng browser fallback luôn luôn bị lỗi `ModuleNotFoundError` và không hoạt động.**
4.  **Từ `sever/api/services/artifacts.py:L45`:** Khối `except` sử dụng biến `logger` và `job_id` không hề được khai báo trong scope của file/hàm $\rightarrow$ **Kết luận: Khi có lỗi xảy ra trong quá trình quét file kết quả, hệ thống sẽ crash vì lỗi NameError thay vì ghi nhận cảnh báo.**
5.  **Từ `sever/api/routes/crud.py:L555`:** Hàm `test_tier` gọi kiểm tra URL qua `_validate_base_url` mà không cho phép IP nội bộ (`allow_private=False`), mặc dù Ollama/Copilot được thiết kế chạy local $\rightarrow$ **Kết luận: Người dùng không thể cấu hình và test các tier AI chạy trên localhost hoặc mạng nội bộ.**
6.  **Từ `sever/api/services/profiles.py:L203`:** Hàm `create_voice` nhận `audio_data` nhưng không thực hiện lưu trữ vào bất cứ đâu $\rightarrow$ **Kết luận: Hệ thống mất hoàn toàn file ghi âm mẫu của giọng clone, khiến các worker TTS không thể nhân bản giọng nói.**
7.  **Từ `sever/data/db.py:L133-L160`:** Một kết nối SQLite toàn cục được chia sẻ bởi nhiều luồng thực thi đồng thời trong FastAPI $\rightarrow$ **Kết luận: Gây ra lỗi race condition trên database, lỗi transaction chéo nhau hoặc khóa ghi đồng thời.**
8.  **Từ các tiến trình con FFmpeg/yt-dlp:** Khi `asyncio.wait_for` ném ra `TimeoutError`, tiến trình con vẫn tiếp tục thực thi ngầm do không có lệnh kill $\rightarrow$ **Kết luận: Hệ thống bị rò rỉ tiến trình con nghiêm trọng, tích tụ lâu ngày làm cạn kiệt tài nguyên máy chủ.**
9.  **Từ các truy vấn SCAN tuần tự trong Redis:** Việc duyệt qua tất cả key và thực hiện `hgetall` tuần tự từng key một $\rightarrow$ **Kết luận: Tạo điểm nghẽn hiệu năng cực lớn (O(N) latency), chặn đứng Redis và làm chậm toàn bộ hệ thống API.**
10. **Từ các thao tác CPU-bound trên Event Loop:** Thumbnail rendering, OCR và các thư viện requests đồng bộ đều chạy trên thread chính của asyncio $\rightarrow$ **Kết luận: Làm đóng băng event loop, gián đoạn truyền tải heartbeat của worker và gây treo ứng dụng.**
11. **Từ việc thiếu đồng bộ cấu hình tại runtime:** CRUD API chỉ ghi dữ liệu vào SQLite mà không cập nhật Redis $\rightarrow$ **Kết luận: Runtime configuration out-of-sync, các worker sử dụng cấu hình cũ cho đến khi reboot.**

---

## 3. Caveats (Các giả định & Giới hạn khảo sát)

*   Chúng tôi giả định các worker TTS chạy F5 hoặc các mô hình clone giọng nói thực sự cần file audio mẫu để hoạt động (điều này đúng với hầu hết kiến trúc TTS clone giọng hiện nay). Nếu hệ thống sử dụng một API TTS bên thứ ba hoàn toàn tự quản lý file audio, việc vứt bỏ `audio_data` ở backend có thể chỉ là code thừa nhưng vẫn là một nợ kỹ thuật lớn.
*   Việc kiểm tra tiến trình FFmpeg bị rò rỉ được suy ra trực tiếp từ cấu trúc code gọi `create_subprocess_exec` kết hợp `asyncio.wait_for`. Chúng tôi giả định hành vi của Python Subprocess tuân thủ đúng chuẩn (tiến trình con không tự đóng khi task gọi bị hủy).

---

## 4. Conclusion (Kết luận & Đánh giá mức độ nghiêm trọng)

### Bảng phân loại lỗi theo mức độ nghiêm trọng

| ID | File & Số dòng | Mô tả lỗi | Mức độ |
|---|---|---|---|
| 1 | `sever/data/db.py:L133` | SQLite connection đơn lẻ dùng chung giữa các Thread | **Critical** |
| 2 | `sever/services/render_service.py:L82`<br>`sever/services/qc_service.py:L59`<br>`sever/services/audio_chunk_service.py:L138` | Rò rỉ tiến trình con FFmpeg/yt-dlp khi gặp timeout | **High** |
| 3 | `sever/api/routes/crud.py` | Không đồng bộ cấu hình (Profiles/Settings) từ SQLite sang Redis tại Runtime | **High** |
| 4 | `sever/services/metadata_service.py:L191` | `ModuleNotFoundError` khi import `shared.bilibili_scraper` | **High** |
| 5 | `sever/adapters_tts.py:L280` | `AttributeError` khi resolve Edge TTS do thiếu `_edge` | **High** |
| 6 | `sever/api/services/artifacts.py:L45` | `NameError` trong khối catch ngoại lệ của scan artifacts | **High** |
| 7 | `sever/api/services/profiles.py:L203` | Dữ liệu audio mẫu của Voice Clone bị vứt bỏ hoàn toàn | **High** |
| 8 | `sever/services/watcher.py:L72`<br>`sever/api/services/jobs.py:L472` | Quét toàn bộ Redis keyspace và gọi `hgetall` tuần tự gây treo Redis | **High** |
| 9 | `sever/services/thumbnail_service.py:L48`<br>`sever/services/watermark_vision_service.py:L72`<br>`sever/services/browser_profile_sessions.py:L106` | Chặn Event Loop của asyncio bởi các tác vụ nặng (OpenCV, OCR, Requests) | **Medium** |
| 10 | `sever/api/app.py:L176` | Gọi hàm `_is_startup_resume_enabled` thiếu dấu `()` trong Rate Limiter | **Medium** |
| 11 | `sever/api/routes/crud.py:L555` | Test Tier chặn IP local/localhost của Ollama/Copilot | **Medium** |
| 12 | `sever/services/bilibili_service.py:L25` | Ghi Plain Text Cookie nhạy cảm ra đĩa với quyền đọc rộng rãi | **Medium** |
| 13 | `sever/services/bilibili_scraper_service.py:L18` | Xung đột ghi chung thư mục profile của Chromium Scraper | **Medium** |
| 14 | `sever/services/publish_service.py:L118` | Race condition khi tính toán thời gian đăng bài | **Medium** |
| 15 | `sever/services/translation_service.py:L291` | Dịch tuần tự chậm trong Google Fallback và thiếu catch lỗi lẻ | **Medium** |
| 16 | `sever/api/app.py:L169` | Rò rỉ bộ nhớ (Memory Leak) trong Rate Limiter Store | **Low** |
| 17 | `sever/api/app.py:L258` | Rò rỉ kết nối Redis khi chạy ngoài lifespan | **Low** |
| 18 | `sever/services/bilibili_source_service.py:L150` | Tạo đi tạo lại `AsyncClient` trong vòng lặp cào danh sách video | **Optimization** |

---

## 5. Verification Method (Phương pháp xác minh)

Để kiểm chứng độc lập các phát hiện trên, người kiểm thử có thể thực hiện:

1.  **Xác minh rò rỉ tiến trình con:**
    *   Chạy test hoặc giả lập một tác vụ render video / trích xuất nhạc có thời gian chạy dài hơn timeout (ví dụ set timeout = 1 giây).
    *   Sau khi API báo lỗi timeout, sử dụng lệnh terminal: `ps aux | grep ffmpeg` để kiểm tra xem tiến trình FFmpeg có bị treo ngầm hay không.
2.  **Xác minh không đồng bộ cấu hình:**
    *   Gửi request `POST /api/profiles/browser` để thêm một profile mới.
    *   Ngay sau đó, kiểm tra danh sách bằng `GET /api/v2/profiles/browser` (đọc từ Redis) để thấy profile mới không xuất hiện cho đến khi restart server.
3.  **Xác minh lỗi `AttributeError` trong Edge TTS:**
    *   Chạy lệnh: `pytest sever/tests/test_adapters.py` hoặc tạo đoạn script test resolve giọng nói sử dụng engine `edge` trong điều kiện giả lập không import được `EdgeTTSWorker`.
4.  **Xác minh lỗi SQLite thread-safety:**
    *   Sử dụng công cụ bench test (như `locust` hoặc `ab`) gửi đồng thời hàng chục request ghi/đọc đến các CRUD API như `/api/settings/` hoặc `/api/providers/` để kích hoạt lỗi `database is locked` hoặc lỗi transaction.
5.  **Xác minh chặn Event Loop:**
    *   Bật log debug của asyncio (`PYTHONASYNCIODEBUG=1`) và thực hiện tạo thumbnail hoặc scan watermark. Kiểm tra log xem có xuất hiện cảnh báo `Executing <Task...> took X seconds` (với X > 1s) hay không.
