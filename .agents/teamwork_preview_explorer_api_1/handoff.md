# Handoff Report — Báo cáo đánh giá logic và an toàn API & Services

Bản báo cáo này đánh giá chi tiết các vấn đề bảo mật, lỗi logic, race condition, vấn đề hiệu năng và lỗi xử lý ngoại lệ trong các API endpoints (`sever/api/`) và các service nghiệp vụ (`sever/services/`).

---

## 1. Observation (Quan sát trực tiếp)

Dưới đây là các quan sát trực tiếp từ mã nguồn kèm theo đường dẫn file và số dòng cụ thể:

### 1.1. Lỗi bỏ quên dữ liệu giọng đọc và mặc định công nghệ đã bị loại bỏ (F5)
*   **Đường dẫn**: `sever/api/services/profiles.py:L203-L222`
*   **Đoạn code quan sát được**:
    ```python
    async def create_voice(
        self, name: str, audio_data: bytes, text: Optional[str] = None, engine: str = "f5", language: Optional[str] = None
    ) -> dict[str, object]:
        """Create a new voice clone from uploaded audio + optional transcript."""
        engine = (engine or "f5").strip().lower()
        voice_id = _slugify(name)
        
        # Seed into SQLite
        existing = TTSVoicesDB.list()
        if not any(v["voice_id"] == voice_id for v in existing):
            TTSVoicesDB.create(
                voice_id=voice_id,
                name=name,
                language=language or "multi",
                provider=engine,
            )

        logger.info("Created voice clone: %s (voice_id=%s, engine=%s)", name, voice_id, engine)
        reset_voice_engine_cache()
        return {"voice_id": voice_id, "name": name, "provider": engine, "language": language or ""}
    ```
    *Nhận xét*: Tham số `audio_data: bytes` chứa file âm thanh mẫu tải lên hoàn toàn bị bỏ trống, không được ghi ra file hay lưu trữ ở bất kỳ đâu. Ngoài ra, mặc định `engine="f5"` trong khi công nghệ F5 đã bị dọn sạch khỏi `_engine_resolvers` trong `sever/services/tts_service.py:L413`.

### 1.2. Lỗi phân tách phản hồi LLM từ OpenAI-compatible APIs
*   **Đường dẫn**: `sever/services/translation_service.py:L394-L400`
*   **Đoạn code quan sát được**:
    ```python
    def _parse_tier_response(self, content: str, original: List[TranslationSegment], tier_name: str) -> Optional[List[TranslatedSegment]]:
        try:
            json_text = self._extract_json_payload(content)
            data = json.loads(json_text)
            items = data if isinstance(data, list) else data.get("segments") or data.get("translations") or data.get("data")
            if not isinstance(items, list):
                return None
    ```
    *Nhận xét*: Hàm `_parse_tier_response` lấy trực tiếp nội dung phản hồi HTTP (`content`), sau đó giả định rằng JSON trả về chứa trực tiếp danh sách dịch hoặc có các trường như `segments` ở gốc. Trên thực tế, các dịch vụ tương thích với OpenAI trả về cấu trúc dạng `{"choices": [{"message": {"content": "..."}}]}`. Vì thiếu việc trích xuất `choices[0]["message"]["content"]`, việc parse này sẽ luôn trả về `None` khi tích hợp với các LLM thực tế (chỉ chạy được trong unit test do mock trả về mảng trực tiếp).

### 1.3. Lỗi quét và tải tất cả dữ liệu (Full SCAN) của Watcher Service
*   **Đường dẫn**: `sever/services/watcher.py:L72` & `L392`
*   **Đoạn code quan sát được** (ở `get_playlist_videos`):
    ```python
    async for key in self._scan_keys("job:*"):
        if await self._redis.type(key) != b"hash":
            continue
        data = await self._blackboard.get_job_fields(key.split(":", 1)[1])
        if data.get("source_id") != playlist_id and data.get("series_key") != playlist_id:
            continue
    ```
    *Nhận xét*: Hàm này thực hiện quét toàn bộ các key có pattern `job:*` trong Redis và chạy lệnh `hgetall` cho từng job để lọc các job thuộc playlist. Tương tự, hàm `delete_playlist` tại dòng 392 cũng quét toàn bộ `job:*` để tìm các job liên quan.

### 1.4. Lỗi lặp và quét Redis quy mô lớn trong Jobs API
*   **Đường dẫn**: `sever/api/services/jobs.py:L185` (`hydrate_scoped_stage_rollups`) & `L453` (`build_job_list_payload`)
*   **Đoạn code quan sát được** (ở `build_job_list_payload`):
    ```python
    while True:
        cursor, keys = await redis.scan(cursor=cursor, match="job:*", count=200)
        for raw_key in keys:
            ...
            raw = await redis.hgetall(key)
    ```
    *Nhận xét*: `build_job_list_payload` thực hiện SCAN tất cả job và gọi `hgetall` cho từng job trong luồng API đồng bộ. `hydrate_scoped_stage_rollups` cũng thực hiện pipeline gọi `hgetall` cho từng chunk và từng segment của job, có thể lên tới hàng ngàn lệnh Redis cùng một lúc cho các job lớn.

### 1.5. Lỗi rò rỉ tiến trình (Zombie Processes) khi timeout hoặc exception
*   **Đường dẫn**:
    *   `sever/services/metadata_service.py:L162-L167` (`_try_ytdlp`)
    *   `sever/services/audio_chunk_service.py:L138-L141` (`_resolve_audio_source`) & `L242-L245` (`_split_video_chunks`)
    *   `sever/services/render_service.py:L82-L85` (`render_segment`)
    *   `sever/services/qc_service.py:L59-L66` (`_duration_with_ffmpeg`) & `L130-L133` (`trim_silence`)
*   **Đoạn code quan sát được** (ở `render_service.py`):
    ```python
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
        )
        _, stderr = await asyncio.wait_for(proc.communicate(), timeout=300)
        ...
    except Exception as exc:
        logger.error("render_service: render error: %s", exc)
    ```
    *Nhận xét*: Khi `asyncio.wait_for` ném ra `TimeoutError`, hoặc bất kỳ ngoại lệ nào xảy ra trước khi tiến trình hoàn thành, tiến trình con (`yt-dlp` hoặc `ffmpeg`) không hề bị chấm dứt. Nó vẫn tiếp tục chạy trong nền và trở thành zombie process khi kết thúc, gây rò rỉ tài nguyên hệ thống (CPU, RAM, file descriptors).

### 1.6. Lỗi so khớp sai đối tượng hàm thay vì gọi hàm trong Rate Limiter Middleware
*   **Đường dẫn**: `sever/api/app.py:L176`
*   **Đoạn code quan sát được**:
    ```python
    @app.middleware("http")
    async def rate_limit_middleware(request: Request, call_next):
        """Simple in-memory rate limiter: 200 requests/min per IP."""
        if not _is_startup_resume_enabled:  # skip for tests
            return await call_next(request)
    ```
    *Nhận xét*: `_is_startup_resume_enabled` là một hàm: `def _is_startup_resume_enabled() -> bool:`. Việc kiểm tra `if not _is_startup_resume_enabled` sẽ so sánh trực tiếp đối tượng hàm với kiểu bool (luôn luôn là `True`, dẫn tới `not function` luôn là `False`). Do đó, middleware này không bao giờ được bỏ qua trong các môi trường test hoặc khi bị tắt cấu hình.

### 1.7. Rò rỉ bộ nhớ ở Rate Limiter Store
*   **Đường dẫn**: `sever/api/app.py:L169` & `L183-L185`
*   **Đoạn code quan sát được**:
    ```python
    _rate_limit_store: dict[str, list[float]] = {}
    # ...
    hits = _rate_limit_store.setdefault(client_ip, [])
    # prune old entries
    _rate_limit_store[client_ip] = [t for t in hits if t > window_start]
    ```
    *Nhận xét*: Khi dọn dẹp các bản ghi cũ quá thời gian `window_start`, dictionary `_rate_limit_store` chỉ làm rỗng mảng lưu mốc thời gian (`[]`) chứ không hề xóa key `client_ip` khỏi dict. Khi có nhiều địa chỉ IP duy nhất truy cập vào API, dict này sẽ phình to vô hạn theo thời gian.

### 1.8. Lỗi giải mã cookie cũ và không khớp thuật toán mã hóa
*   **Đường dẫn**: `sever/services/browser_profile_sessions.py:L145-L163`
*   **Đoạn code quan sát được**:
    ```python
    def _decrypt_chrome_cookie(encrypted_value: bytes) -> str | None:
        # ...
        key = hashlib.pbkdf2_hmac("sha1", b"peanuts", b"saltysalt", 1, dklen=16)
        iv = b" " * 16
        decryptor = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
        decrypted = decryptor.update(encrypted_value[3:]) + decryptor.finalize()
    ```
    *Nhận xét*: Hàm sử dụng thuật toán AES-CBC với IV trống (16 khoảng trắng) để giải mã cookie của Chromium v10/v11. Tuy nhiên, các phiên bản Chromium hiện đại mã hóa bằng AES-GCM với IV (nonce) 12 bytes. Đoạn code giải mã này sẽ luôn thất bại và trả về `None`.

### 1.9. Thiếu cờ `allow_private` trong thiết lập kiểm tra tier dịch vụ
*   **Đường dẫn**: `sever/api/routes/crud.py:L555`
*   **Đoạn code quan sát được**:
    ```python
    base_url = _validate_base_url(base_url)
    ```
    *Nhận xét*: Khi gọi kiểm tra dịch vụ qua endpoint `/settings/test-tier`, hàm `_validate_base_url` được gọi mà không có tham số `allow_private=True`. Điều này ngăn cản người dùng chạy thử nghiệm (test) các dịch vụ AI nội bộ (chẳng hạn như Ollama hoặc Copilot proxy) đang lắng nghe trên `localhost` hoặc IP mạng nội bộ (private IP). Trong khi đó, API `/connect` của provider lại truyền cờ này một cách chính xác.

### 1.10. Rò rỉ tên biến và lỗi NameError tiềm ẩn trong Artifacts Service
*   **Đường dẫn**: `sever/api/services/artifacts.py:L45`
*   **Đoạn code quan sát được**:
    ```python
    def _scan_dir(self, directory: Path, prefix: Optional[str] = None) -> List[Dict[str, Any]]:
        # ...
        except Exception:
            logger.warning("artifacts: failed to list job %s artifacts", job_id, exc_info=True)
    ```
    *Nhận xét*: Biến `job_id` được sử dụng trong chuỗi log của khối `except` tại hàm `_scan_dir`, nhưng hàm này không nhận tham số `job_id` (chỉ nhận `directory` và `prefix`). Nếu xảy ra bất kỳ lỗi nào trong quá trình quét thư mục, hệ thống sẽ ném ra lỗi `NameError: name 'job_id' is not defined` thay vì ghi lại cảnh báo, che giấu lỗi gốc và có khả năng crash luồng xử lý.

### 1.11. Lộ lọt thông tin cấu trúc thư mục qua danh sách Artifacts (Directory Traversal)
*   **Đường dẫn**: `sever/api/services/artifacts.py:L15-L23`
*   **Đoạn code quan sát được**:
    ```python
    def list_job_artifacts(self, job_id: str) -> List[Dict[str, Any]]:
        job_dir = self.output_root / job_id
        if not job_dir.exists() or not job_dir.is_dir():
            return self._scan_dir(self.output_root, prefix=job_id)
        return self._scan_dir(job_dir)
    ```
    *Nhận xét*: Nếu người dùng gửi `job_id` là `.` (dấu chấm), `job_dir` sẽ trỏ trực tiếp tới `self.output_root / "."` (chính là thư mục root chứa kết quả đầu ra). Hàm này sẽ quét toàn bộ thư mục và trả về danh sách tất cả các file kết quả của toàn bộ các job trong hệ thống (rò rỉ thông tin nghiêm trọng).

### 1.12. Rò rỉ key phụ trong Redis khi xóa Short Film
*   **Đường dẫn**: `sever/api/routes/short_films.py:L123-L130`
*   **Đoạn code quan sát được**:
    ```python
    @router.delete("/short-films/{source_id}")
    async def delete_short_film(source_id: str) -> ApiResponse[Dict[str, Any]]:
        def _delete():
            with get_db() as conn:
                conn.execute("DELETE FROM short_film_sources WHERE id = ?", (source_id,))
                conn.commit()
        await asyncio.to_thread(_delete)
        return ok({"id": source_id, "deleted": True})
    ```
    *Nhận xét*: Khi xóa short film, SQL record bị xóa nhưng key Redis lưu danh sách job liên kết `sv2:watcher:source:jobs:<source_id>` không bao giờ được dọn dẹp.

### 1.13. Race Condition trong giải phóng session lease của TikTok TTS
*   **Đường dẫn**: `sever/services/tts_service.py:L80-L82`
*   **Đoạn code quan sát được**:
    ```python
    async def release(self, lease: TikTokSessionLease) -> None:
        if not lease.session_id or self._redis is None:
            return
        try:
            current_token = await self._redis.get(self.lease_key(lease.session_id))
            if self._decode(current_token) == lease.token:
                await self._redis.delete(self.lease_key(lease.session_id))
    ```
    *Nhận xét*: Hành động lấy token (`get`) và xóa khóa (`delete`) không mang tính nguyên tử (atomic). Một worker khác có thể đã acquire khóa với token mới ngay sau khi kiểm tra dòng 81 nhưng trước khi dòng 82 chạy, dẫn đến việc worker hiện tại xóa nhầm khóa của worker mới.

---

## 2. Logic Chain (Chuỗi suy luận logic)

1.  **Từ quan sát 1.1**: Hàm `create_voice` nhận `audio_data` nhưng không ghi nó ra tệp tin cấu hình giọng đọc của F5 (chẳng hạn lưu vào thư mục `tts/f5/{voice_id}.mp3`). Đồng thời, tham số mặc định `engine="f5"` sẽ được chuyển tiếp tới `tts_service.py:L388`. Tuy nhiên, vì F5 engine đã bị loại bỏ khỏi danh sách resolvers (`_engine_resolvers` chỉ hỗ trợ `tiktok`, `edge`, `gtts`, `remote_tts`), việc khởi tạo giọng đọc mặc định này hoặc chạy thử giọng qua endpoint `/voices/test` (mặc định cũng dùng `f5`) sẽ kích hoạt `raise ValueError(f"Unknown TTS engine: {engine}")` và gây crash hệ thống. Do đó, **tính năng nhân bản giọng đọc tùy chỉnh (custom voice clone) hiện tại hoàn toàn bị hỏng (Broken Feature).**
2.  **Từ quan sát 1.2**: Phản hồi từ các mô hình ngôn ngữ tương thích với OpenAI luôn nằm trong trường nội dung của phần tử lựa chọn đầu tiên (`choices[0].message.content`). Hàm `_parse_tier_response` lấy trực tiếp văn bản thô của HTTP response và cố gắng parse nó thành JSON của mảng kết quả. Do đó, đối với bất kỳ LLM API thực tế nào, JSON thô sẽ có dạng dict chứa key `choices` chứ không phải một mảng thô hoặc dict chứa `segments`. Lỗi so khớp này khiến **tất cả các kênh dịch thuật thông qua LLM (như GPT, Copilot, DeepSeek) đều thất bại khi phân tích kết quả dịch và buộc hệ thống phải rơi vào chế độ dịch Google Translate (hoặc lỗi hoàn toàn).**
3.  **Từ quan sát 1.3 & 1.4**: Redis là một cơ sở dữ liệu dạng single-threaded key-value store. Lệnh `SCAN` có độ phức tạp O(N) với N là tổng số key. Việc quét toàn bộ các key dạng `job:*` hoặc `worker:*` rồi thực hiện tuần tự hàng trăm/hàng nghìn lệnh `HGETALL` (ví dụ trong `get_playlist_videos` hay `build_job_list_payload`) trực tiếp bên trong một request HTTP đồng bộ sẽ gây ra nghẽn I/O nghiêm trọng, block event loop của FastAPI và làm tăng vọt độ trễ (latency) của toàn bộ các API khác đang chạy song song.
4.  **Từ quan sát 1.5**: Trong Python, khi `asyncio.wait_for` ném ra `TimeoutError`, hoặc bất kỳ ngoại lệ nào xảy ra trước khi tiến trình hoàn thành, nó chỉ hủy bỏ coroutine đang chờ (`communicate`), chứ không tự động gửi tín hiệu kết thúc tới tiến trình hệ điều hành được tạo bởi `create_subprocess_exec`. Nếu không gọi `proc.kill()` và `await proc.wait()` một cách tường minh trong khối ngoại lệ, các tiến trình `yt-dlp` hoặc `ffmpeg` bị treo sẽ tiếp tục chạy vô hạn, chiếm dụng tài nguyên hệ thống cho đến khi hệ điều hành cạn kiệt CPU/RAM/file descriptors.
5.  **Từ quan sát 1.8**: Chromium lưu trữ các cookie nhạy cảm như `sessionid` dưới dạng mã hóa `v10`/`v11` (AES-GCM). Việc cố gắng giải mã các cookie này bằng thuật toán AES-CBC cùng với khóa tĩnh PBKDF2 "peanuts" và IV khoảng trắng sẽ luôn thất bại. Do đó, **các chức năng đồng bộ hóa session tự động từ Browser Profile sang cơ sở dữ liệu tài khoản TikTok (`sync_tiktok_session_from_browser_profile`) sẽ không bao giờ hoạt động ổn định trên các hệ thống Linux không có keyring UI.**
6.  **Từ quan sát 1.13**: Do thao tác `get` và `delete` khóa không nguyên tử, trong hệ thống phân tán đa luồng hoặc đa tiến trình (multiple workers), việc xóa nhầm khóa của worker khác có thể xảy ra khi khóa cũ hết hạn ngay sau thời điểm kiểm tra. Điều này phá vỡ cơ chế lock kiểm soát giới hạn tần suất (rate limits) của TikTok TTS session.

---

## 3. Caveats (Các điểm lưu ý / Giới hạn điều tra)

*   **Phạm vi kiểm tra**: Đánh giá này hoàn toàn là đọc mã nguồn tĩnh (static analysis) và suy luận logic I/O. Chúng tôi không trực tiếp thực thi mã nguồn để kiểm tra các hành vi động của trình duyệt (Playwright) hoặc các phản hồi thực tế từ TikTok/Bilibili do giới hạn quyền điều tra (Read-only).
*   **Giả định**: Giả định rằng hệ thống chạy trên môi trường Linux VPS (không đầu/headless) nơi Chromium lưu trữ cookie dưới dạng mã hóa `v10`/`v11` thông qua phương pháp dự phòng `peanuts`.

---

## 4. Conclusion (Kết luận chi tiết & Phân loại lỗi)

Dưới đây là danh sách phân loại toàn bộ các phát hiện theo mức độ nghiêm trọng:

### 🔴 Critical (Nghiêm trọng - Gây hỏng tính năng cốt lõi / Crash hệ thống)
1.  **Lỗi Nhân bản giọng đọc bị hỏng hoàn toàn (Broken Voice Cloning)**
    *   **Vị trí**: `sever/api/services/profiles.py:L204` & `sever/api/routes/api.py:L854`
    *   **Chi tiết**: API tạo giọng đọc tùy chỉnh nhận tệp âm thanh tải lên nhưng không lưu trữ tệp tin này ở bất kỳ đâu. Mặc định hệ thống vẫn sử dụng `engine="f5"`, một engine đã bị xóa hoàn toàn khỏi backend. Khiến các luồng xử lý hoặc chạy thử giọng đọc custom bị crash với lỗi `ValueError: Unknown TTS engine: f5`.

### 🟠 High (Cao - Vấn đề hiệu năng nghiêm trọng / Sai sót logic nghiệp vụ lớn)
2.  **Lỗi Phân tích kết quả dịch thuật từ LLM (Broken LLM Translation parsing)**
    *   **Vị trí**: `sever/services/translation_service.py:L394` (`_parse_tier_response`)
    *   **Chi tiết**: Thiếu bước giải nén nội dung phản hồi từ cấu trúc JSON chuẩn của OpenAI (`choices[0].message.content`). Dẫn đến việc parse kết quả dịch từ các LLM thực tế luôn trả về `None`, làm vô hiệu hóa toàn bộ cấu hình dịch thuật bằng AI chất lượng cao của người dùng và ép hệ thống phải sử dụng Google Translate làm dự phòng.
3.  **Vấn đề hiệu năng: Nghẽn Event Loop do quét toàn bộ key trong Watcher Service**
    *   **Vị trí**: `sever/services/watcher.py:L72` & `L392`
    *   **Chi tiết**: Gọi `SCAN` trên toàn bộ cơ sở dữ liệu Redis với pattern `job:*` và thực hiện `HGETALL` cho từng phần tử trực tiếp trong luồng request API đồng bộ của Watcher. Gây nghẽn nghiêm trọng khi số lượng job lớn.
4.  **Vấn đề hiệu năng: Bão truy vấn Redis trong Jobs API**
    *   **Vị trí**: `sever/api/services/jobs.py:L185` (`hydrate_scoped_stage_rollups`) & `L453` (`build_job_list_payload`)
    *   **Chi tiết**: Thực hiện hàng loạt truy vấn `hgetall` đồng thời trong pipeline cho tất cả các chunk và segment để tính toán trạng thái rollup, gây áp lực I/O cực lớn lên Redis.

### 🟡 Medium (Trung bình - Rò rỉ tài nguyên / Lỗi logic cục bộ / Race Condition)
5.  **Rò rỉ tiến trình con (Zombie Process Leak) khi Timeout hoặc Exception**
    *   **Vị trí**:
        *   `sever/services/metadata_service.py:L162` (`_try_ytdlp`)
        *   `sever/services/audio_chunk_service.py:L138` & `L242` (`ffmpeg`)
        *   `sever/services/render_service.py:L82` (`ffmpeg`)
        *   `sever/services/qc_service.py:L59` & `L130` (`ffmpeg`)
    *   **Chi tiết**: Thiếu lệnh terminate/kill tiến trình con (`yt-dlp` và `ffmpeg`) khi coroutine bị timeout bởi `asyncio.wait_for` hoặc gặp Exception khác.
6.  **Lỗi logic bypass Rate Limiter trong môi trường Test**
    *   **Vị trí**: `sever/api/app.py:L176`
    *   **Chi tiết**: Kiểm tra đối tượng hàm `_is_startup_resume_enabled` thay vì kết quả gọi hàm `_is_startup_resume_enabled()`, khiến kiểm tra này luôn là `False` và rate limiter không thể bị tắt trong các bài kiểm tra tự động.
7.  **Rò rỉ bộ nhớ ở bộ lưu trữ giới hạn tần suất (Rate Limiter Memory Leak)**
    *   **Vị trí**: `sever/api/app.py:L169`
    *   **Chi tiết**: Không xóa các khóa địa chỉ IP trống khỏi `_rate_limit_store` sau khi lọc hết các mốc thời gian quá hạn, làm tiêu hao dung lượng RAM vô ích khi có lượng lớn IP vãng lai truy cập.
8.  **Lỗi giải mã Cookie Chromium không tương thích**
    *   **Vị trí**: `sever/services/browser_profile_sessions.py:L145`
    *   **Chi tiết**: Sử dụng sai giải thuật mã hóa (AES-CBC thay vì AES-GCM) để giải mã cookie của trình duyệt. Khiến chức năng đồng bộ hóa tự động session TikTok bị hỏng hoàn toàn.
9.  **Lỗi chặn IP nội bộ khi chạy Test Tier**
    *   **Vị trí**: `sever/api/routes/crud.py:L555`
    *   **Chi tiết**: Hàm kiểm tra tier dịch vụ (`/settings/test-tier`) gọi hàm validate URL mà quên truyền cờ `allow_private=True`. Khiến người dùng không thể test thử các mô hình chạy nội bộ như Ollama tại `localhost` hoặc mạng LAN.
10. **Race Condition khi giải phóng khóa session TikTok TTS**
    *   **Vị trí**: `sever/services/tts_service.py:L80-L82`
    *   **Chi tiết**: Thao tác giải phóng khóa (`release`) không nguyên tử, dẫn tới khả năng xóa nhầm khóa của worker khác khi khóa cũ hết hạn ngay sau thời điểm kiểm tra, làm suy yếu cơ chế lock tần suất của API TikTok TTS.

### 🔵 Low (Thấp - Lỗi xử lý ngoại lệ phụ / Lỗi hiển thị)
11. **Lỗi rò rỉ thông tin qua dấu chấm cấu trúc tệp (Directory Traversal)**
    *   **Vị trí**: `sever/api/services/artifacts.py:L15`
    *   **Chi tiết**: Việc truyền `job_id="."` cho phép liệt kê toàn bộ các file đầu ra của tất cả các job có trong thư mục `output/`.
12. **Lỗi NameError che giấu ngoại lệ thực tế (NameError in Artifacts Service)**
    *   **Vị trí**: `sever/api/services/artifacts.py:L45`
    *   **Chi tiết**: Biến `job_id` không tồn tại trong phạm vi của hàm helper `_scan_dir` nhưng lại được gọi ở log cảnh báo trong khối ngoại lệ, gây ra crash phụ `NameError`.
13. **Rò rỉ key phụ trong Redis khi xóa Short Film**
    *   **Vị trí**: `sever/api/routes/short_films.py:L123`
    *   **Chi tiết**: Khi xóa short film, SQL record bị xóa nhưng key Redis lưu danh sách job liên kết `sv2:watcher:source:jobs:<source_id>` không bao giờ được dọn dẹp.

---

## 5. Verification Method (Phương pháp xác minh)

Để kiểm chứng độc lập các phát hiện trên, người triển khai có thể kiểm tra trực tiếp mã nguồn tại các đường dẫn được chỉ ra ở trên hoặc thực hiện các phương pháp sau:

1.  **Xác minh lỗi LLM Parse**:
    *   Truy cập file `sever/services/translation_service.py` dòng 394.
    *   Kiểm tra logic hàm `_parse_tier_response` xem có đoạn code nào trích xuất key `"choices"` hoặc `"content"` trước khi đưa vào `json.loads` hay không.
2.  **Xác minh lỗi Zombie Process**:
    *   Truy cập các file `render_service.py`, `metadata_service.py`, `audio_chunk_service.py`, `qc_service.py` tại các vị trí được chỉ ra ở phần 4.
    *   Kiểm tra các khối `except` hoặc việc gọi `wait_for` xem có bất kỳ lệnh gọi `proc.kill()` và `await proc.wait()` nào không.
3.  **Xác minh lỗi tạo Voice clone**:
    *   Truy cập `sever/api/services/profiles.py` dòng 204.
    *   Xác minh xem tham số `audio_data` có được lưu ra ổ đĩa hoặc cơ sở dữ liệu không, hay chỉ được log ra.
4.  **Chạy kiểm thử tích hợp (Integration Tests)**:
    ```bash
    # Chạy toàn bộ test suite của backend để đảm bảo không làm gãy các luồng hiện tại
    pytest sever/tests
    ```
