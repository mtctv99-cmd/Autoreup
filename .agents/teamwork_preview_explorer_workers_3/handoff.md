# Báo cáo đánh giá toàn diện mã nguồn và logic của các worker, adapter và runtime

Báo cáo này phân tích và đánh giá các vấn đề tìm thấy trong thư mục `sever/workers/`, các file `sever/adapters_*.py`, và `sever/runtime.py`.

## 1. Observation (Quan sát trực tiếp)

Dưới đây là các phát hiện quan sát được từ mã nguồn với thông tin chi tiết về file và số dòng:

### A. Critical (Nghiêm trọng cấp độ cao nhất)
*   **Phát hiện A1: Lỗi không hỗ trợ stage name đa ngôn ngữ trong check_stage_readiness**
    *   **Đường dẫn file**: `sever/core/stage_readiness.py:L272-L275`
    *   **Nội dung**:
        ```python
        272:     if stage == "overlay_chunk":
        273:         if chunk_index is None:
        274:             return _not_ready("chunk_index")
        275:         return await _check_overlay_chunk_readiness(blackboard, job_id, chunk_index)
        ```
    *   **Mô tả**: Trong khi `tts_worker.py:L411` gọi `check_stage_readiness` với stage name có hậu tố ngôn ngữ (ví dụ: `overlay_chunk:en`), hàm `check_stage_readiness` trong `stage_readiness.py` hoàn toàn không có nhánh xử lý cho `stage.startswith("overlay_chunk:")`. Nó chỉ kiểm tra `stage == "overlay_chunk"`. Do đó, bất kỳ truy vấn nào với `overlay_chunk:en` hoặc ngôn ngữ non-Việt khác đều rơi xuống nhánh trả về lỗi `unknown stage`, khiến quy trình xử lý của các ngôn ngữ này bị treo vĩnh viễn ở cuối giai đoạn TTS.

### B. High (Nghiêm trọng cấp độ cao)
*   **Phát hiện B1: Trình publish bỏ qua trường ngôn ngữ của video**
    *   **Đường dẫn file**: `sever/workers/publish_worker.py:L125-L127`
    *   **Nội dung**:
        ```python
        125:         video_path = job_data.get("final_video_path", "")
        126:         if not video_path:
        127:             raise ValueError(f"Missing final_video_path for job {job_id}")
        ```
    *   **Mô tả**: Khi `PublishWorker` load input, nó luôn lấy giá trị từ field `final_video_path` (đường dẫn video tiếng Việt). Tuy nhiên, các ngôn ngữ non-Việt lưu video tại field `final_video_path:{language}` (được ghi bởi `final_concat_worker.py:L170-172`). Vì vậy, khi publish một video non-Việt, worker hoặc sẽ ném lỗi thiếu video (nếu không có tiếng Việt), hoặc sẽ publish nhầm video tiếng Việt lên kênh của ngôn ngữ khác.
*   **Phát hiện B2: Gửi manifest cho toàn bộ channel bất kể ngôn ngữ**
    *   **Đường dẫn file**: `sever/workers/publish_worker.py:L166-L177`
    *   **Mô tả**: `PublishWorker` lặp qua toàn bộ `stage_input.target_channels` để ghi manifest đăng tải mà không lọc xem ngôn ngữ cấu hình của channel (`target.get("language")`) có khớp với ngôn ngữ đang xử lý trong queue item hay không. Điều này dẫn tới việc xuất bản trùng lặp và đăng tải sai phiên bản ngôn ngữ video lên các kênh.
*   **Phát hiện B3: Chạy tiến trình con (subprocess) mà không dọn dẹp hoặc đợi khi gặp Timeout/Exception**
    *   **Đường dẫn file**:
        1.  `sever/workers/tts_worker.py:L79-84`
        2.  `sever/workers/tts_worker.py:L245-247`
        3.  `sever/workers/tts_worker.py:L370-372`
        4.  `sever/adapters_download.py:L515-521`
        5.  `sever/adapters_download.py:L534-542`
        6.  `sever/services/qc_service.py:L130-133`
    *   **Mô tả**: Khi sử dụng `asyncio.wait_for(proc.communicate(), timeout=...)`, nếu xảy ra `TimeoutError` hoặc Exception khác, tác vụ giao tiếp bị hủy nhưng tiến trình hệ điều hành (`proc`) vẫn tiếp tục chạy trong nền hoặc trở thành zombie process do không gọi `proc.kill()` và `await proc.wait()`.
*   **Phát hiện B4: Race condition và rò rỉ dọn dẹp file trung gian đa ngôn ngữ**
    *   **Đường dẫn file**: `sever/workers/final_concat_worker.py:L177-L179` và `L181-L204`
    *   **Mô tả**: Trong phương thức `persist_done`, khi một ngôn ngữ kết thúc `final_concat`, nếu `keep_artifacts` là False, nó sẽ gọi `_cleanup_intermediate` để xóa sạch các thư mục `tts`, `stt`, `audio_chunks`, `video_chunks`. Nếu công việc đa ngôn ngữ đang chạy song song, ngôn ngữ hoàn thành đầu tiên sẽ xóa các thư mục này và làm hỏng toàn bộ các ngôn ngữ khác chưa chạy xong (gây lỗi `FileNotFoundError`).
*   **Phát hiện B5: Triển khai sai hàng đợi trì hoãn trong bộ nhớ (In-memory backoff delay)**
    *   **Đường dẫn file**: `sever/workers/translate_worker.py:L327-L332`
    *   **Nội dung**:
        ```python
        327:             delay = min(60 * (2 ** (new_retry - 1)), 900)
        ...
        332:             asyncio.create_task(self._delayed_enqueue(item, delay))
        ```
    *   **Mô tả**: Thay vì requeue ngay lập tức vào Redis hoặc sử dụng một hàng đợi trì hoãn bền vững (durable delayed queue), `TranslateWorker` lại giữ item trong bộ nhớ bằng `asyncio.sleep` lên đến 15 phút. Nếu worker bị khởi động lại hoặc tắt trong khoảng thời gian này, queue item sẽ bị mất vĩnh viễn, khiến job bị kẹt ở trạng thái `RETRY_SCHEDULED` vô thời hạn.
*   **Phát hiện B6: Lỗi phân tích và xóa sai key nguồn đăng ký Watcher**
    *   **Đường dẫn file**: `sever/workers/watcher_command_handler.py:L111-L114`
    *   **Nội dung**:
        ```python
        111:         src_queue_key = f"source:queue:{source_id}"
        112:         await w._redis.delete(src_queue_key)
        113:         seen_key = f"source:seen:{source_id}"
        114:         await w._redis.delete(seen_key)
        ```
    *   **Mô tả**: Khi xóa một nguồn (source), hàm `_handle_remove_source` xóa các key `source:queue:{source_id}` và `source:seen:{source_id}`. Tuy nhiên, các key thực tế được sử dụng trong hệ thống (định nghĩa tại `sever/core/keys.py:L196-201`) là `source:playlist:{playlist_id}:queue` và `source:playlist:{playlist_id}:seen`. Sự không khớp này khiến dữ liệu cũ tích tụ vĩnh viễn trong Redis, gây rò rỉ bộ nhớ.
*   **Phát hiện B7: Triển khai ẩn Exception trong vòng lặp chính của Watcher**
    *   **Đường dẫn file**: `sever/workers/watcher_worker.py:L105-L109`
    *   **Mô tả**: Việc gọi `await asyncio.gather(..., return_exceptions=True)` cho các tác vụ nền dài hạn như `_queue_consumer_loop` và `_periodic_loop` sẽ nuốt hết mọi lỗi crash hệ thống hoặc DB, làm cho các vòng lặp này dừng hoạt động mà không thông báo hoặc báo crash để supervisor khởi động lại tiến trình.

### C. Medium (Cấp độ vừa)
*   **Phát hiện C1: Bỏ qua kiểm tra CAS duplicate-execution trong TranslateWorker**
    *   **Đường dẫn file**: `sever/workers/translate_worker.py:L355-L356`
    *   **Mô tả**: Việc override `_mark_stage_running` thành `return True` làm vô hiệu hóa cơ chế so khớp CAS trạng thái trên Redis, có thể dẫn tới việc hai worker chạy song song cùng một job dịch, gây xung đột ghi và lãng phí API token dịch thuật.
*   **Phát hiện C2: Truy vấn cấu hình lặp đi lặp lại không cần thiết**
    *   **Đường dẫn file**: `sever/workers/translate_worker.py:L165` lồng trong `L156` và `L144`
    *   **Mô tả**: Hàm `get_translator()` được gọi trong vòng lặp lồng cho từng chunk và từng ngôn ngữ. Nó truy vấn Redis để lấy thông tin shared translation tiers mỗi lần gọi, dẫn tới hàng trăm truy vấn Redis thừa thãi cho một job lớn.
*   **Phát hiện C3: Sai sót phân bổ engine cho Default Voice trong TTS Adapter**
    *   **Đường dẫn file**: `sever/adapters_tts.py:L247-L257`
    *   **Mô tả**: Nếu profile không có cấu hình `voice_id` và adapter fallback về `default_voice_id` của hệ thống, engine trả về vẫn mặc định là `"tiktok"` (`engine = engine or "tiktok"`). Nếu `default_voice_id` là một remote voice (ví dụ: `remote:...`), engine của nó sẽ bị gán sai là `"tiktok"`, dẫn tới lỗi phân giải voice tại worker.
*   **Phát hiện C4: Giao thức đồng bộ hóa cấu hình quá phức tạp tại publish_bridge.py**
    *   **Đường dẫn file**: `sever/workers/publish_bridge.py:L106-L109`
    *   **Mô tả**: Sử dụng `_run_coro_sync` để chạy một hàm async `get_runtime_settings()` thông qua một thread executor và event loop mới là hoàn toàn dư thừa vì cả hai đầu gọi đều là môi trường async, chỉ cần `await get_runtime_settings()` trực tiếp.

### D. Low (Cấp độ thấp)
*   **Phát hiện D1: Import thừa BlackboardClient không sử dụng**
    *   **Đường dẫn file**: `sever/runtime.py:L127-L128`
    *   **Mô tả**: Khai báo biến `blackboard` cục bộ nhưng không sử dụng ở bất kỳ đâu trong hàm `run_worker`.
*   **Phát hiện D2: Vi phạm quy tắc đa ngôn ngữ khi thiết lập Job với kênh non-Việt**
    *   **Đường dẫn file**: `sever/workers/tts_worker.py:L198-L199`
    *   **Mô tả**: Theo quy tắc AGENTS.md, nếu job có bất kỳ kênh non-Việt nào, hệ thống phải cấm hoàn toàn TikTok/gTTS và chỉ sử dụng `remote_tts`. Tuy nhiên, khi sinh giọng đọc tiếng Việt cho job này (ví dụ job chạy song ngữ), worker vẫn tải cấu hình mặc định (có thể là TikTok/gTTS) mà không kiểm tra xem job đó có chứa kênh non-Việt nào khác hay không.

### E. Optimization (Tối ưu hóa)
*   **Phát hiện E1: Tránh re-encode video không cần thiết khi tốc độ (final_speed) là 1.0**
    *   **Đường dẫn file**: `sever/workers/download_worker.py:L180`
    *   **Mô tả**: Khi `final_speed` của profile là `1.0`, worker vẫn gọi `apply_speed` thông qua ffmpeg để mã hóa lại toàn bộ video. Việc này tiêu tốn lượng lớn tài nguyên CPU/GPU vô ích, thay vì chỉ cần sao chép hoặc liên kết tệp.
*   **Phát hiện E2: Code dư thừa/Chức năng không sử dụng (Dead code)**
    *   **Đường dẫn file**: `sever/adapters_tts.py:L109-L132` (`generate_batch`)
    *   **Mô tả**: Hàm `generate_batch` được định nghĩa nhưng không có worker nào gọi tới ở môi trường production.

---

## 2. Logic Chain (Chuỗi lập luận)

1.  **Từ Phát hiện A1**:
    *   *Quan sát*: `StageWorkerBase` gọi `check_stage_readiness` với tên stage dạng `overlay_chunk:{lang}`.
    *   *Lập luận*: Trong `stage_readiness.py`, không có mẫu matching cho `overlay_chunk:`. Nhánh duy nhất là `stage == "overlay_chunk"`.
    *   *Kết luận*: Do đó, hàm này trả về `unknown stage` cho mọi ngôn ngữ khác tiếng Việt, làm kẹt luồng xử lý `overlay_chunk` của các ngôn ngữ này.
2.  **Từ Phát hiện B1 & B2**:
    *   *Quan sát*: `PublishWorker` load `final_video_path` từ job hash và publish lên toàn bộ `target_channels`.
    *   *Lập luận*: Video non-Việt nằm ở field khác (`final_video_path:{lang}`). Hơn nữa, mỗi kênh đăng tải có thuộc tính ngôn ngữ riêng.
    *   *Kết luận*: Nếu không lọc kênh theo ngôn ngữ và không map đúng field video của ngôn ngữ đó, hệ thống sẽ đăng tải sai video (đăng video tiếng Việt lên kênh tiếng Anh) hoặc lỗi không tìm thấy file.
3.  **Từ Phát hiện B3 & B7**:
    *   *Quan sát*: `asyncio.wait_for` được bọc ngoài `proc.communicate()` mà không dọn dẹp tiến trình con khi catch exception.
    *   *Lập luận*: Việc task bị cancel không tự động kill tiến trình hệ điều hành của ffmpeg/ffprobe.
    *   *Kết luận*: Tạo ra hàng loạt zombie process và rò rỉ tài nguyên hệ thống nghiêm trọng trên server chạy lâu dài.
4.  **Từ Phát hiện B4**:
    *   *Quan sát*: `final_concat_worker.py` gọi `shutil.rmtree` xóa các thư mục file thô ngay khi một ngôn ngữ chạy xong.
    *   *Lập luận*: Các ngôn ngữ khác chạy song ngữ dùng chung thư mục đầu ra `output_dir` và thư mục `video_chunks`.
    *   *Kết luận*: Xóa tài nguyên dùng chung này trước khi tất cả các ngôn ngữ hoàn thành sẽ trực tiếp phá hủy tiến trình của các ngôn ngữ còn lại.

---

## 3. Caveats (Giới hạn đánh giá)

*   Đánh giá này hoàn toàn là đọc mã nguồn tĩnh (static analysis) và đối chiếu tài liệu quy tắc nghiệp vụ trong `AGENTS.md`.
*   Chưa thực hiện chạy kiểm thử tích hợp (integration tests) trực tiếp để đo lường tần suất xảy ra của các race condition này trên thực tế.

---

## 4. Conclusion (Kết luận)

Hệ thống xử lý đa ngôn ngữ hiện tại của các worker có một số điểm nghẽn nghiêm trọng (Critical) và lỗi kiến trúc (High) có thể dẫn đến việc treo luồng xử lý ngôn ngữ phụ, rò rỉ zombie process và đăng tải sai nội dung video. Việc sửa chữa yêu cầu cập nhật bộ lọc trạng thái sẵn sàng (`stage_readiness.py`), điều chỉnh logic lấy đường dẫn video và lọc kênh trong `publish_worker.py`, quản lý chặt chẽ vòng đời của tiến trình con trong các helper và sửa các key Redis bị lệch trong Watcher.

---

## 5. Verification Method (Phương pháp xác minh)

Để kiểm chứng các phát hiện trên mà không làm ảnh hưởng tới hệ thống:
1.  **Xác minh lỗi treo luồng đa ngôn ngữ (A1)**:
    *   Kiểm tra logic so khớp trong `sever/core/stage_readiness.py:L272` và chạy test với tên stage `overlay_chunk:en`.
2.  **Xác minh zombie process (B3)**:
    *   Mô phỏng timeout bằng cách thiết lập timeout cực thấp (ví dụ `0.001s`) trong `detect_silence` của `qc_service.py` và kiểm tra danh sách tiến trình hệ thống bằng lệnh `ps aux | grep ffmpeg` sau khi ném lỗi.
3.  **Xác minh rò rỉ key Redis (B6)**:
    *   Đăng ký một playlist nguồn vào Watcher, xóa nguồn đó bằng lệnh command, sau đó kiểm tra sự tồn tại của key `source:playlist:<source_id>:queue` trong Redis qua redis-cli: `KEYS *source:playlist*`.
