# Báo Cáo Đánh Giá Mã Nguồn & Logic Toàn Diện: API & Services

Báo cáo này trình bày kết quả rà soát và đánh giá mã nguồn của các thư mục `sever/api/` (bao gồm app, routes, api services) và `sever/services/` (các service nghiệp vụ nền tảng). 

---

## 1. Observation (Quan sát thực tế)

Dưới đây là các lỗi, lỗ hổng và nợ kỹ thuật được ghi nhận trực tiếp từ mã nguồn kèm theo đường dẫn file và số dòng chính xác:

### 1.1. Mức độ Nghiêm trọng: CRITICAL

#### [BUG-01] Lỗi Logic Giải Mã JSON Phản Hồi Từ LLM/Translation Provider
* **Đường dẫn file:** `sever/services/translation_service.py:L394-L400`
* **Mô tả:** Hàm `_parse_tier_response` nhận text raw response (`content`) từ OpenAI-compatible API. Tuy nhiên, thay vì bóc tách trường `content` của message (`choices[0]["message"]["content"]`), hàm lại gọi thẳng `_extract_json_payload(content)` trên toàn bộ chuỗi response. Điều này dẫn đến việc trích xuất và giải mã root JSON object của OpenAI. Vì object này không chứa các key mong đợi như `"segments"`, `"translations"` hay `"data"` ở root, biến `items` luôn là `None` và kết quả dịch qua OpenAI-compatible API luôn thất bại, âm thầm rơi vào Google Translate fallback.
* **Mẫu code lỗi:**
  ```python
  def _parse_tier_response(self, content: str, original: List[TranslationSegment], tier_name: str) -> Optional[List[TranslatedSegment]]:
      try:
          json_text = self._extract_json_payload(content)
          data = json.loads(json_text)
          items = data if isinstance(data, list) else data.get("segments") or data.get("translations") or data.get("data")
  ```

#### [BUG-02] Bỏ Quên Lưu Dữ Liệu Audio Mẫu Khi Khởi Tạo Clone Voice
* **Đường dẫn file:** `sever/api/services/profiles.py:L203`
* **Mô tả:** Trong hàm `create_voice`, mặc dù nhận tham số `audio_data` (chứa bytes tệp âm thanh tải lên để làm mẫu clone), hàm chỉ thực hiện lưu metadata vào SQLite (`TTSVoicesDB.create`) mà hoàn toàn không ghi tệp âm thanh này xuống đĩa hay database. Điều này khiến tính năng clone voice (ví dụ bằng F5-TTS) bị lỗi khi thực thi do thiếu tệp âm thanh mẫu.
* **Mẫu code lỗi:**
  ```python
  async def create_voice(
      self, name: str, audio_data: bytes, text: Optional[str] = None, engine: str = "f5", language: Optional[str] = None
  ) -> dict[str, object]:
      # ... (Lưu vào SQLite nhưng hoàn toàn không ghi audio_data)
  ```

---

### 1.2. Mức độ Nghiêm trọng: HIGH

#### [BUG-03] Nghẽn Event Loop Do Gọi Chrome DevTools Qua HTTP & Websocket Đồng Bộ
* **Đường dẫn file:** `sever/services/browser_profile_sessions.py:L106` (được gọi từ `sever/services/tts_service.py:L293` và các API endpoints)
* **Mô tả:** Hàm `_read_tiktok_session_from_devtools` sử dụng thư viện `requests.get` và `websocket.create_connection` đồng bộ để kết nối và nhận cookies từ Chrome DevTools với timeout lên tới 2 giây. Khi Chrome bị treo hoặc không phản hồi, thao tác này block hoàn toàn event loop chính của API/Worker, khiến toàn bộ ứng dụng bị đơ (freeze).
* **Mẫu code lỗi:**
  ```python
  def _read_tiktok_session_from_devtools(port: int) -> str | None:
      # ...
      pages = requests.get(f"http://127.0.0.1:{port}/json", timeout=1).json()
      # ...
      ws = websocket.create_connection(page["webSocketDebuggerUrl"], timeout=2)
  ```

#### [BUG-04] Rò Rỉ Tiến Trình FFmpeg (Process Leak) Khi Gặp Timeout
* **Đường dẫn file:** 
  * `sever/services/render_service.py:L85`, `L145`
  * `sever/services/qc_service.py:L66`, `L133`
  * `sever/services/audio_chunk_service.py:L141`, `L245`
  * `sever/services/metadata_service.py:L167`
* **Mô tả:** Khi gọi `asyncio.create_subprocess_exec` để chạy tiến trình FFmpeg/yt-dlp và chờ qua `asyncio.wait_for(proc.communicate(), timeout=...)`, nếu xảy ra ngoại lệ `TimeoutError`, các hàm này không thực hiện gọi `proc.kill()` hay `proc.terminate()`. Điều này khiến tiến trình FFmpeg tiếp tục chạy ngầm vô hạn (zombie process), gây rò rỉ tài nguyên CPU/GPU nghiêm trọng.
* **Mẫu code lỗi (ví dụ trong render_service.py):**
  ```python
  proc = await asyncio.create_subprocess_exec(
      *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
  )
  _, stderr = await asyncio.wait_for(proc.communicate(), timeout=300)
  # (Thiếu khối except TimeoutError để gọi proc.kill() và await proc.wait())
  ```

#### [BUG-05] Hiệu Năng Redis Cực Kỳ Kém Do Lạm Dụng SCAN Trên API
* **Đường dẫn file:** 
  * `sever/api/services/jobs.py:L453`
  * `sever/services/watcher.py:L72`, `L392`
  * `sever/api/routes/short_films.py:L158`
* **Mô tả:** Lạm dụng `redis.scan` để tìm tất cả các key `job:*` trong Redis để phân trang hoặc lọc video. Khi số lượng job trong hệ thống lớn (hàng chục ngàn), thao tác SCAN và HGETALL tuần tự trên từng key trong API request sẽ gây tắc nghẽn Redis, tăng CPU và block tất cả các client khác.
* **Mẫu code lỗi (ví dụ trong jobs.py):**
  ```python
  while True:
      cursor, keys = await redis.scan(cursor=cursor, match="job:*", count=200)
      for raw_key in keys:
          # ...
          raw = await redis.hgetall(key)
  ```

#### [BUG-06] Lỗ Hổng Bảo Mật: Path Traversal Trong Upload Queue Service
* **Đường dẫn file:** `sever/api/services/upload_queue.py:L142`
* **Mô tả:** Tham số `channel_id` nhận trực tiếp từ API endpoint được nối thẳng vào đường dẫn thư mục đích: `Path(base_dir) / channel_id / target_status / source_dir.name`. Kẻ tấn công có thể truyền giá trị `channel_id` chứa ký tự `..` (ví dụ `../../../tmp`) để di chuyển thư mục upload sang một vị trí tùy ý trên hệ thống tệp tin (Arbitrary Directory Move).
* **Mẫu code lỗi:**
  ```python
  def move_upload_queue_entry(channel_id: str, job_id: str, target_status: str, base_dir: str | Path = "data/upload_queue") -> dict[str, Any]:
      # ...
      target_dir = Path(base_dir) / channel_id / target_status / source_dir.name
      # ...
      shutil.move(str(source_dir), str(target_dir))
  ```

#### [BUG-07] Lỗ Hổng Bảo Mật: Authentication Bypass Trong Middleware
* **Đường dẫn file:** `sever/api/app.py:L234`
* **Mô tả:** Sử dụng `any(path.startswith(skip) for skip in _SKIP_AUTH_PATHS)` để xác định xem có skip authentication hay không. Kẻ tấn công có thể dễ dàng bypass API key authentication bằng cách gửi request tới một endpoint có dạng `/docs_secret` hoặc tận dụng path traversal `/docs/../api/v2/jobs` (tùy thuộc vào ASGI server/FastAPI routing).
* **Mẫu code lỗi:**
  ```python
  _SKIP_AUTH_PATHS = frozenset({"/docs", "/health", "/openapi.json", "/api/v2/health"})
  # ...
  if configured_key and not any(path.startswith(skip) for skip in _SKIP_AUTH_PATHS):
  ```

---

### 1.3. Mức độ Nghiêm trọng: MEDIUM

#### [BUG-08] Rò Rỉ Bộ Nhớ (Memory Leak) Trong Rate Limiter Middleware
* **Đường dẫn file:** `sever/api/app.py:L169`, `L183-L194`
* **Mô tả:** Rate limiter sử dụng dict `_rate_limit_store` để lưu trữ timestamp các lượt gọi từ client IP. Mặc dù các bản ghi cũ được dọn dẹp khỏi list, key `client_ip` không bao giờ bị xóa khỏi dict. Khi có hàng triệu IP truy cập (ví dụ từ botnet hoặc scan bot), dict này sẽ phình to vô hạn gây rò rỉ bộ nhớ.
* **Mẫu code lỗi:**
  ```python
  hits = _rate_limit_store.setdefault(client_ip, [])
  _rate_limit_store[client_ip] = [t for t in hits if t > window_start] # Key client_ip không bao giờ bị xóa
  ```

#### [BUG-09] Lỗi NameError Khi Gặp Exception Gây Crash Chương Trình
* **Đường dẫn file:**
  * `sever/api/services/artifacts.py:L45`
  * `sever/api/services/upload_queue.py:L27`
* **Mô tả:** Trong các khối `except`, code cố gắng ghi log bằng cách dùng biến `logger` hoặc tham chiếu tới `job_id` nhưng các biến này không tồn tại trong scope hoặc chưa được import. Khi xảy ra lỗi I/O hoặc DB, Python sẽ ném tiếp lỗi `NameError` và làm crash chương trình thay vì log lỗi một cách an toàn.
* **Mẫu code lỗi (artifacts.py):**
  ```python
  except Exception:
      logger.warning("artifacts: failed to list job %s artifacts", job_id, exc_info=True) # logger và job_id không được định nghĩa!
  ```

#### [BUG-10] Block Event Loop Do Thao Tác SQLite Đồng Bộ Trực Tiếp Trong API Endpoints
* **Đường dẫn file:** 
  * `sever/api/routes/crud.py:L269`, `L961`, `L962`
  * `sever/api/services/settings.py:L178-L210`
* **Mô tả:** Các API endpoint async thực hiện trực tiếp các truy vấn I/O đồng bộ với SQLite DB (`sqlite3.connect`, `list()`, `save()`, `delete()`) mà không sử dụng `asyncio.to_thread` hoặc `run_in_threadpool`. Điều này làm block toàn bộ luồng xử lý của FastAPI, tăng độ trễ khi có nhiều request đồng thời.

#### [BUG-11] Rò Rỉ Cookies Bilibili Nhạy Cảm Do Chuyển Hướng Tự Động (Open Redirect / SSRF)
* **Đường dẫn file:** `sever/services/bilibili_source_service.py:L150`
* **Mô tả:** Sử dụng `httpx.AsyncClient(cookies=cookies, follow_redirects=True)` để crawl thông tin từ Bilibili. Nếu URL nguồn do người dùng nhập trỏ tới một domain trung gian thực hiện chuyển hướng (redirect) ra ngoài, HTTP client sẽ tự động gửi kèm cookie Bilibili nhạy cảm tới domain lạ đó.

#### [BUG-12] Lỗi Logic Trong Middleware Rate Limiter Check
* **Đường dẫn file:** `sever/api/app.py:L176`
* **Mô tả:** Kiểm tra `if not _is_startup_resume_enabled:` để skip rate limit cho môi trường test. Tuy nhiên, `_is_startup_resume_enabled` là một hàm (`def`). Việc thiếu dấu ngoặc `()` khiến biểu thức này luôn là `False` (vì function object luôn truthy), làm cho logic skip rate limit không bao giờ được kích hoạt.

---

### 1.4. Mức độ Nghiêm trọng: LOW & OPTIMIZATION

#### [BUG-13] Rò Rỉ Kết Nối Redis Trong Hàm get_redis() Fallback
* **Đường dẫn file:** `sever/api/app.py:L262`
* **Mô tả:** Khi `_redis_client` là `None` (chạy test ngoài lifespan), mỗi lần dependency `get_redis` được gọi sẽ khởi tạo một client mới qua `aioredis.from_url` nhưng không bao giờ đóng kết nối, dẫn đến rò rỉ pool kết nối Redis.

#### [BUG-14] Lạm Dụng I/O File Đồng Bộ Trong Async Functions
* **Đường dẫn file:**
  * `sever/services/stt_service.py:L36`, `L63`
  * `sever/services/thumbnail_service.py:L72`, `L81`
  * `sever/services/thumbnail_vision_service.py:L175`
* **Mô tả:** Mở tệp tin, ghi JSONL, đọc bytes ảnh và thực hiện encode base64 đồng bộ trực tiếp trong các hàm `async def` mà không đưa sang luồng chạy riêng (`asyncio.to_thread`).

---

## 2. Logic Chain (Chuỗi lập luận)

1. **Từ [BUG-01]:** OpenAI API (hoặc Copilot) luôn trả về dữ liệu bọc trong cấu trúc JSON có dạng `{"choices": [{"message": {"content": "..."}}]}`. Hàm `_extract_json_payload` được thiết kế để tìm ký tự `{` hoặc `[` đầu tiên. Khi chạy trên raw response của OpenAI, nó sẽ tìm thấy `{` ở đầu và giải mã toàn bộ response JSON của OpenAI. Tuy nhiên, code sau đó lại gọi `data.get("segments")` trực tiếp trên object này. Vì root object của OpenAI không có key `segments` (nó nằm trong content của choice), kết quả luôn trả về `None`. Khi đó, hệ thống sẽ âm thầm kích hoạt fallback sang Google Translate. Trong bộ test, do Google Translate cũng dịch đúng cụm từ test ("你好" -> "Xin chào") nên test case pass ảo mà không phát hiện ra là LLM API thực chất đã bị lỗi parse.
2. **Từ [BUG-02]:** Tính năng clone voice yêu cầu một tệp âm thanh mẫu (reference audio) để huấn luyện/sử dụng cho mô hình TTS. Hàm `create_voice` trong `ProfileService` nhận tệp âm thanh qua biến `audio_data`. Tuy nhiên, khi kiểm tra mã nguồn của hàm, ta thấy nó chỉ gọi `TTSVoicesDB.create` để tạo bản ghi database và `reset_voice_engine_cache()`, hoàn toàn bỏ qua việc ghi tệp `audio_data` này ra đĩa. Do đó, tệp âm thanh clone bị biến mất vĩnh viễn ngay sau khi request hoàn tất.
3. **Từ [BUG-03]:** Chrome DevTools hỗ trợ giao tiếp qua giao thức Websocket. Hàm `_read_tiktok_session_from_devtools` thực hiện gọi HTTP đồng bộ tới endpoint `/json` và sau đó sử dụng thư viện `websocket` đồng bộ (`create_connection`, `send`, `recv`) để lấy cookie. Việc gọi các request mạng đồng bộ và block websocket này (với timeout lên tới 2 giây) trực tiếp trên event loop sẽ block hoàn toàn event loop của server.
4. **Từ [BUG-04]:** Khi sử dụng `asyncio.create_subprocess_exec` để quản lý tiến trình con, Python sẽ tạo ra một tiến trình hệ điều hành (FFmpeg). Khi ta bọc lệnh chờ trong `asyncio.wait_for(proc.communicate(), timeout=300)`, nếu quá 5 phút, `wait_for` sẽ ném ra ngoại lệ `TimeoutError`. Tuy nhiên, tiến trình FFmpeg vẫn đang chạy ở tầng hệ điều hành và không tự động tắt. Nếu không bắt ngoại lệ để gọi `proc.kill()` và `await proc.wait()`, tiến trình FFmpeg đó sẽ chạy ngầm mãi mãi trên VPS/Server cho đến khi hết RAM/CPU.
5. **Từ [BUG-06]:** Trong hệ điều hành Linux, việc nối đường dẫn sử dụng `/`. Hàm `move_upload_queue_entry` nối trực tiếp `channel_id` nhận từ API mà không loại bỏ các ký tự điều hướng thư mục `..`. Kẻ tấn công có thể lợi dụng điều này để chỉ định đường dẫn tương đối trỏ ra ngoài thư mục `data/upload_queue`, cho phép họ di chuyển thư mục upload đến bất kỳ thư mục nào mà ứng dụng có quyền ghi.

---

## 3. Caveats (Lưu ý & Giả định)

* **Giả định về cấu hình AI Providers:** Giả định rằng hệ thống tích hợp với các OpenAI-compatible API tiêu chuẩn. Nếu hệ thống sử dụng một API gateway đặc biệt tự động bóc tách choices và trả về raw JSON string ở root, thì lỗi [BUG-01] có thể không xảy ra trên gateway đó, nhưng nó chắc chắn sẽ xảy ra đối với các API OpenAI/DeepSeek/Ollama chuẩn.
* **Quyền hạn hệ thống tệp tin:** Các lỗ hổng như Path Traversal phụ thuộc vào quyền hạn của user chạy tiến trình Python. Nếu tiến trình chạy dưới quyền `root`, lỗ hổng này có thể gây ảnh hưởng cực kỳ nghiêm trọng.
* **Môi trường chạy Test:** Các test case của backend sử dụng cơ chế mock Redis và aiohttp. Việc mock quá mức dẫn đến việc không phát hiện được lỗi tích hợp thực tế (ví dụ: test pass ảo đối với translation service).

---

## 4. Conclusion (Kết luận)

Qua đánh giá toàn diện, hệ thống API và các Service nền tảng của dự án đang tồn tại một số lỗi logic nghiêm trọng và lỗ hổng bảo mật đáng lo ngại:
1. **Lỗi logic dịch thuật (Critical)** khiến cho tính năng dịch qua LLM/Copilot thực chất bị hỏng hoàn toàn và luôn bị hạ cấp xuống Google Translate fallback mà không ai hay biết.
2. **Lỗi mất file clone voice (Critical)** làm cho chức năng clone giọng nói F5-TTS/TikTok không thể hoạt động đúng do tệp âm thanh mẫu không được lưu trữ.
3. **Các lỗi nghẽn Event Loop (High)** do thực hiện socket DevTools đồng bộ hoặc I/O đồng bộ trên main thread, có thể khiến hệ thống dễ dàng bị treo hoặc quá tải khi có lượng truy cập lớn.
4. **Lỗ hổng bảo mật (High)** liên quan đến Authentication Bypass trong middleware và Path Traversal trong upload queue cần được vá ngay lập tức để bảo vệ dữ liệu.

---

## 5. Verification Method (Phương pháp xác minh)

### 5.1. Xác minh lỗi dịch thuật [BUG-01]
Tạo một file test nhanh `/tmp/verify_bug_1.py` với nội dung mock response giống hệt OpenAI API chuẩn và chạy thử để kiểm tra kết quả giải mã:
```bash
python3 /tmp/verify_bug_1.py
```
Nếu kết quả in ra là `None`, điều đó xác nhận lỗi logic giải mã JSON khiến API translation luôn trả về rỗng.

### 5.2. Xác minh lỗi tiến trình ngầm [BUG-04]
Chạy thử một job render và cấu hình timeout thấp (ví dụ 1 giây) trong code. Sau khi xảy ra TimeoutError, kiểm tra danh sách tiến trình hệ thống:
```bash
ps aux | grep ffmpeg
```
If tiến trình `ffmpeg` vẫn đang chạy và chiếm CPU dù API đã báo lỗi timeout, điều đó xác nhận rò rỉ tiến trình.

### 5.3. Xác minh lỗi Event Loop Blocking [BUG-03]
Gửi liên tiếp các yêu cầu kiểm tra cookie DevTools trong khi tắt trình duyệt Chrome. Sử dụng công cụ đo hiệu năng hoặc gửi request song song tới endpoint `/health`. Nếu request `/health` bị block/delay đúng bằng thời gian timeout của DevTools (2 giây), điều đó chứng minh event loop bị nghẽn.
