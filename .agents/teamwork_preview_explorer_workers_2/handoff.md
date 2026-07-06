# BÁO CÁO ĐÁNH GIÁ MÃ NGUỒN WORKERS, ADAPTERS VÀ RUNTIME (SEVER V2)

Báo cáo này trình bày các phát hiện từ việc phân tích mã nguồn và logic hoạt động của các thư mục `sever/workers/`, các file `sever/adapters_*.py`, `sever/runtime.py` và các thành phần liên quan. Các phát hiện được phân loại theo mức độ nghiêm trọng từ **Critical** đến **Optimization**.

---

## 1. Các phát hiện phân loại theo mức độ nghiêm trọng

### 1.1. [CRITICAL] Lỗi Lock ngoài tầm vực (Lock Scope Leak) gây Race Condition / Crash CUDA trong STT
- **Đường dẫn & dòng chính xác**: `sever/adapters_stt.py:L88-L109`
- **Observation (Quan sát trực tiếp)**:
  ```python
  88:         with self._infer_lock:
  89:             if self._torch is not None:
  90:                 try:
  91:                     with self._torch.inference_mode():
  92:                         return self.model.generate(
  93:                             input=str(audio_path),
  94:                             batch_size=1,
  95:                             sentence_timestamp=True,
  96:                             return_raw_text=True,
  97:                             max_single_segment_time=15000,
  98:                             vad_tail_silence=250,
  99:                         )
  100:                 except Exception:
  101:                     logger.debug("stt_adapter: torch inference context failed", exc_info=True)
  102:             return self.model.generate(
  103:                 input=str(audio_path),
  104:                 batch_size=1,
  105:                 sentence_timestamp=True,
  106:                 return_raw_text=True,
  107:                 max_single_segment_time=15000,
  108:                 vad_tail_silence=250,
  109:             )
  ```
- **Logic Chain (Chuỗi suy luận)**:
  - Khối lock `with self._infer_lock:` bắt đầu ở dòng 88.
  - Tuy nhiên, dòng 102 (`return self.model.generate(...)`) được thụt lề thẳng hàng với dòng 88, tức là nó nằm **ngoài** tầm vực của lock.
  - Nếu xảy ra exception trong khối `try` (dòng 90-99) hoặc nếu `self._torch` là `None` (dòng 89 sai), code sẽ nhảy xuống thực thi dòng 102.
  - Vì `STTTranscriber` hoạt động như một singleton được dùng chung bởi nhiều thread của worker (thông qua `asyncio.to_thread` trong STTAdapter), việc chạy `self.model.generate(...)` ở dòng 102 mà không có lock bảo vệ sẽ dẫn đến việc nhiều thread cùng gọi model inference song song.
  - Mô hình Paraformer/funasr không thread-safe, việc gọi song song sẽ dẫn đến lỗi bộ nhớ GPU (CUDA memory access error) hoặc crash CUDA ngẫu nhiên dưới tải cao.
- **Conclusion (Kết luận)**: Cần thụt lề khối `return` ở dòng 102 vào trong block lock `with self._infer_lock:` để đảm bảo an toàn luồng tuyệt đối.

---

### 1.2. [HIGH] Nhầm lẫn trường Profile ID dẫn đến sai lệch / mất cấu hình tốc độ video (final_speed)
- **Đường dẫn & dòng chính xác**: `sever/workers/download_worker.py:L167-L169`
- **Observation (Quan sát trực tiếp)**:
  ```python
  167:                 profile_id = job_data.get("profile_id", "")
  168:                 profile = profiles.get(str(profile_id), {}) if isinstance(profiles, dict) else {}
  169:                 speed = float(profile.get("final_speed", 0.9))
  ```
- **Logic Chain (Chuỗi suy luận)**:
  - Trong hệ thống, `profile_id` lưu trữ Bilibili Account ID (dùng để lấy cookie). Trong khi đó, Render Profile ID (chứa cấu hình `final_speed`, watermark, blur...) được lưu trữ dưới trường `render_profile_id` trên job hash.
  - Ở bước áp dụng tốc độ video `_apply_default_speed`, code cố gắng lấy Render Profile bằng cách gọi `profiles.get(str(profile_id))`.
  - Việc truyền `profile_id` (Bilibili Account ID) thay vì `render_profile_id` (Render Profile ID) sẽ khiến hệ thống tra cứu sai profile (hoặc trả về rỗng).
  - Kết quả là tốc độ video của job luôn bị rơi về giá trị mặc định là `0.9`, làm hỏng hoàn toàn tính năng thay đổi tốc độ video của Render Profile được thiết lập bởi người dùng.
- **Conclusion (Kết luận)**: Đổi `profile_id = job_data.get("profile_id", "")` thành `profile_id = job_data.get("render_profile_id", "")`.

---

### 1.3. [HIGH] Vi phạm quy tắc đa ngôn ngữ: Tự động ghi đè voice remote mà không check cấu hình engine
- **Đường dẫn & dòng chính xác**: `sever/workers/tts_worker.py:L180-L197`
- **Observation (Quan sát trực tiếp)**:
  ```python
  180:         if language != "vi":
  181:             remote_voice = await self._find_remote_tts_voice(language)
  182:             if remote_voice:
  183:                 tts_cfg = {
  184:                     "voice_id": remote_voice["voice_id"],
  185:                     "engine": "remote_tts",
  186:                 }
  ```
- **Logic Chain (Chuỗi suy luận)**:
  - Quy tắc nghiệp vụ trong `AGENTS.md` quy định: *"TikTok TTS + gTTS = CHỈ cho tiếng Việt. TTS worker load_input: nếu engine ∈ (tiktok, gtts) VÀ language ≠ "vi" → _find_remote_tts_voice() -> nếu có remote_tts thì override engine+voice, nếu không → silent fallback."*
  - Tuy nhiên, code hiện tại kiểm tra `if language != "vi":` và ngay lập tức ghi đè `tts_cfg` bằng voice remote đầu tiên khớp với ngôn ngữ đó mà không hề kiểm tra xem `engine` hiện tại có phải là `tiktok` hay `gtts` hay không.
  - Nếu người dùng đã chỉ định rõ một voice remote cụ thể (ví dụ: `remote:2:voice_custom`) cho job non-Việt đó, code này vẫn ghi đè nó bằng voice remote mặc định của ngôn ngữ đó, làm vô hiệu hóa cấu hình chi tiết của người dùng.
- **Conclusion (Kết luận)**: Cần kiểm tra xem engine hiện tại có thuộc `{"tiktok", "gtts"}` trước khi thực hiện ghi đè voice remote.

---

### 1.4. [HIGH] Ghi file trực tiếp không đảm bảo tính nguyên tử (Non-atomic File Write) dễ gây lỗi hỏng file (Corrupted Video)
- **Đường dẫn & dòng chính xác**: 
  - `sever/workers/download_worker.py:L177-L182`
  - `sever/workers/final_concat_worker.py:L113-L119`
- **Observation (Quan sát trực tiếp)**:
  ```python
  177:         if output_path.exists():
  178:             duration = await self._ffmpeg.get_duration(str(output_path))
  179:             return str(output_path), duration
  180:         await self._ffmpeg.apply_speed(str(source), speed, str(output_path))
  ```
- **Logic Chain (Chuỗi suy luận)**:
  - Cả `apply_speed` và `concat_videos` đều ghi trực tiếp kết quả vào `output_path`.
  - Nếu tiến trình đang xử lý ffmpeg bị ngắt đột ngột (do worker crash, restart hoặc sập nguồn), file video ghi dở (bị hỏng/corrupt) vẫn tồn tại ở `output_path`.
  - Ở lần chạy lại tiếp theo, code kiểm tra `if output_path.exists():` và lập tức trả về file hỏng này, dẫn đến crash ở các stage tiếp theo.
- **Conclusion (Kết luận)**: Cần ghi file ra đường dẫn tạm (ví dụ `output_path + ".tmp"`), sau khi xử lý thành công mới rename/replace sang `output_path` để đảm bảo tính nguyên tử.

---

### 1.5. [MEDIUM] Lỗi `UnboundLocalError` trong dọn dẹp browser của DrissionPage
- **Đường dẫn & dòng chính xác**: `sever/workers/downloader/strategies/browser.py:L430-L438` và `L511-L512`
- **Observation (Quan sát trực tiếp)**:
  ```python
  430:             try:
  431:                 page = ChromiumPage(co)
  ...
  438:                 page = ChromiumPage(co)
  ...
  511:             finally:
  512:                 page.quit()
  ```
- **Logic Chain (Chuỗi suy luận)**:
  - Trình duyệt được khởi tạo qua `page = ChromiumPage(co)`.
  - Nếu việc khởi tạo `ChromiumPage` thất bại ở cả hai lần (ví dụ do lỗi môi trường không tìm thấy Chrome), một exception sẽ được ném ra và kích hoạt khối `finally:`.
  - Trong khối `finally:`, code gọi `page.quit()`. Nhưng vì biến `page` chưa từng được gán thành công, nó sẽ bắn ra lỗi `UnboundLocalError: local variable 'page' referenced before assignment`.
  - Lỗi này che giấu exception gốc (lỗi không khởi động được trình duyệt), gây crash tiến trình worker một cách khó hiểu và khó debug.
- **Conclusion (Kết luận)**: Cần kiểm tra `if 'page' in locals() and page is not None:` trước khi gọi `page.quit()`.

---

### 1.6. [MEDIUM] Vấn đề hiệu năng: Gây Redis CPU Spike do liên tục quét keyspace khi có Playlist/ShortFilm Source mới
- **Đường dẫn & dòng chính xác**: `sever/workers/watcher_worker.py:L268-L270`
- **Observation (Quan sát trực tiếp)**:
  ```python
  268:         if not job_ids_raw:
  269:             await self._backfill_source_job_index(source_id, jobs_key)
  ```
- **Logic Chain (Chuỗi suy luận)**:
  - Khi một playlist/short film source mới tinh được đăng ký, nó chưa có bất kỳ job nào chạy, do đó index `jobs_key` trên Redis luôn rỗng.
  - Khi watcher quét nguồn định kỳ (mỗi 30 phút), hàm `_tracked_source_identities` kiểm tra `if not job_ids_raw:`.
  - Vì `job_ids_raw` rỗng, nó sẽ liên tục gọi `_backfill_source_job_index`.
  - Hàm `_backfill_source_job_index` chạy lệnh quét toàn bộ keyspace Redis (`SCAN job:*`).
  - Trên hệ thống lớn có hàng ngàn job, việc scan keyspace liên tục mỗi lần quét cho các source trống sẽ gây spike CPU của Redis cực kỳ lãng phí và làm giảm hiệu năng hệ thống.
- **Conclusion (Kết luận)**: Cần thiết lập một flag ghi nhận đã thực hiện backfill cho source đó (ví dụ gán một phần tử dummy vào Set) để tránh scan lặp lại nhiều lần.

---

### 1.7. [MEDIUM] Rò rỉ đĩa cứng (Disk Space Leak) và lỗi File-not-found khi trùng thư mục output
- **Đường dẫn & dòng chính xác**: `sever/workers/metadata_worker.py:L139-L156`
- **Observation (Quan sát trực tiếp)**:
  ```python
  148:         target = source.with_name(f"{job_id}_{safe_title}")
  ...
  153:         if target.exists():
  154:             return str(target)
  155:         source.rename(target)
  ```
- **Logic Chain (Chuỗi suy luận)**:
  - `_move_output_dir_to_title` đổi tên thư mục metadata tạm thời (`source`) thành tên chứa title (`target`).
  - Nếu `target` đã tồn tại (ví dụ do job trước chạy dở bị crash), dòng 153 sẽ lập tức trả về `str(target)` mà không thực hiện rename `source` sang `target`, cũng không xóa `source`.
  - Hậu quả:
    1. Thư mục `source` (chứa các file metadata tạm mới tải) bị bỏ hoang, gây rò rỉ dung lượng đĩa cứng.
    2. Các file mới tải (như thumbnail nằm ở `source`) không được di chuyển sang `target`, dẫn đến việc các stage sau tìm thumbnail ở `target` bị lỗi `FileNotFoundError`.
- **Conclusion (Kết luận)**: Nếu `target` tồn tại, cần sáp nhập/ghi đè file từ `source` sang `target` và xóa thư mục `source` trống đi.

---

### 1.8. [MEDIUM] Tranh chấp dữ liệu (Race Condition Overwriting) trong báo cáo QC ở stage TTS
- **Đường dẫn & dòng chính xác**: `sever/workers/tts_worker.py:L318-L319`
- **Observation (Quan sát trực tiếp)**:
  ```python
  318:                 "tts_audio_check_mode": output.audio_check_mode,
  319:                 "tts_trimmed": str(output.trimmed).lower(),
  ```
- **Logic Chain (Chuỗi suy luận)**:
  - Cấu hình QC được lưu trữ vào các trường chung `"tts_audio_check_mode"` và `"tts_trimmed"` trên segment hash.
  - Khi một job chạy đa ngôn ngữ (ví dụ: tiếng Việt "vi" và tiếng Anh "en"), các luồng TTS sẽ chạy song song hoặc tuần tự cho cùng một segment.
  - Việc dùng chung trường QC không phân biệt ngôn ngữ sẽ dẫn đến việc kết quả kiểm định của ngôn ngữ chạy sau ghi đè lên ngôn ngữ chạy trước, làm mất dấu vết kiểm tra QC của các ngôn ngữ khác.
- **Conclusion (Kết luận)**: Nên lưu QC riêng theo ngôn ngữ: `tts_audio_check_mode:{language}` và `tts_trimmed:{language}`.

---

### 1.9. [OPTIMIZATION] Vòng lặp Supervisor Loop dư thừa, vô dụng trong runtime
- **Đường dẫn & dòng chính xác**: `sever/runtime.py:L39-L55` và `L77-L85`
- **Observation (Quan sát trực tiếp)**:
  - Class `SupervisorLoop` được định nghĩa và khởi chạy dưới dạng `loop_task`, nhưng bên trong nó chỉ làm một nhiệm vụ duy nhất là `asyncio.sleep` liên tục.
  - Trong khi đó, logic giám sát thực tế được chạy trực tiếp ở vòng lặp `while True` của hàm `run_supervisor`.
  - Việc duy trì `SupervisorLoop` là dư thừa và làm rối cấu trúc code.
- **Conclusion (Kết luận)**: Loại bỏ class `SupervisorLoop` và thực hiện sleep trực tiếp trong vòng lặp chính của `run_supervisor`.

---

### 1.10. [OPTIMIZATION] Sử dụng `_run_coro_sync` không hiệu quả gây overhead cho Event Loop
- **Đường dẫn & dòng chính xác**: `sever/workers/publish_bridge.py:L106-L123`
- **Observation (Quan sát trực tiếp)**:
  ```python
  123:     settings = await _run_coro_sync(get_runtime_settings)
  ```
- **Logic Chain (Chuỗi suy luận)**:
  - Hàm `_run_coro_sync` tạo ra một event loop mới trên một thread pool riêng biệt để chạy một coroutine.
  - Tuy nhiên, `get_runtime_settings` bản thân nó là một hàm async và hoàn toàn có thể `await` trực tiếp trong event loop hiện tại mà không cần chuyển luồng.
  - Việc chuyển sang thread pool khác làm phát sinh overhead không đáng có (context switch, thread creation) khi phân giải target upload.
- **Conclusion (Kết luận)**: Thay thế bằng `settings = await get_runtime_settings()`.

---

## 2. Caveats (Các lưu ý & Giả định)

- Giả định rằng hệ thống sử dụng PyTorch/funasr phiên bản tiêu chuẩn, vốn không hỗ trợ đa luồng an toàn (thread-safety) khi thực hiện model inference đồng thời trên cùng một đối tượng instance.
- Quá trình phân tích được thực hiện dưới dạng **Read-only**, do đó không có bất kỳ dòng code nào bị thay đổi trực tiếp trên codebase thực tế.

---

## 3. Conclusion (Kết luận)

Qua đánh giá mã nguồn, hệ thống pipeline của workers và adapters được thiết kế modular tốt, tuy nhiên vẫn còn tồn tại một số lỗi nghiêm trọng (Critical/High) liên quan đến đồng bộ hóa luồng (STT lock), nhầm lẫn cấu hình (profile_id) và thiết kế đa ngôn ngữ (TTS override). Các khuyến nghị cụ thể đã được nêu rõ trong từng phần phát hiện.

---

## 4. Verification Method (Phương thức xác minh)

Để kiểm chứng các lỗi trên một cách độc lập:

1. **Xác minh lỗi Lock trong STT**:
   - Sử dụng pytest chạy đồng thời nhiều test case STT dưới tải cao:
     ```bash
     pytest sever/tests/ -k "stt"
     ```
   - Kiểm tra mã nguồn file `sever/adapters_stt.py` dòng 88-109 để thấy rõ khối `return` dòng 102 bị đặt lệch ra ngoài block `with self._infer_lock:`.

2. **Xác minh lỗi Profile ID trong Download Worker**:
   - Chạy test case download và cấu hình `final_speed` khác `0.9` (ví dụ `1.1`), sau đó kiểm tra xem file xuất ra có thực sự thay đổi tốc độ hay không.
   - Kiểm tra mã nguồn file `sever/workers/download_worker.py` dòng 167.
