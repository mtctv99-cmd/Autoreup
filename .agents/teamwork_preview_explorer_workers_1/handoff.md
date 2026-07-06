# Báo cáo đánh giá toàn diện mã nguồn và logic của Workers & Adapters

## 1. Observation (Quan sát thực tế)

Qua quá trình rà soát chi tiết mã nguồn trong thư mục `sever/workers/`, các file `sever/adapters_*.py` và `sever/runtime.py`, chúng tôi ghi nhận các đoạn mã và hành vi thực tế như sau:

### O1. Lỗi khóa logic (Deadlock) khi gặp tập phim lỗi/hủy trong `publish_worker.py`
- **Đường dẫn & dòng:** `sever/workers/publish_worker.py:L421-453` (trong hàm `_find_unready_earlier_series_episode`).
- **Đoạn mã thực tế:**
  ```python
  for raw_member in raw_members:
      job_id = raw_member.decode() if isinstance(raw_member, bytes) else str(raw_member)
      if job_id == stage_input.job_id:
          continue
      job_data = await self._blackboard.get_job_fields(job_id)
      if not job_data:
          await self._blackboard.zrem(zkey, job_id)
          continue
      if job_data.get("queued_for_upload") == "true" or job_data.get("status") == "ready_for_upload":
          continue
      ep = self._parse_episode_number(job_data.get("episode_number"))
      return job_id, ep
  ```
- **Hành vi:** Hàm này lặp qua các tập phim trước đó của cùng một series trong Redis ZSET. Nó chỉ bỏ qua tập phim nếu tập đó đã có trạng thái `queued_for_upload == "true"` hoặc `status == "ready_for_upload"`.

### O2. Rò rỉ dung lượng đĩa khi xóa Job trong `delete_job_cascade`
- **Đường dẫn & dòng:** `sever/api/services/jobs.py:L664-671` và `sever/core/blackboard.py:L725-772`.
- **Đoạn mã thực tế:**
  ```python
  # Trong sever/api/services/jobs.py
  async def delete_job_payload(redis: aioredis.Redis, job_id: str) -> dict[str, str]:
      blackboard = BlackboardClient(redis)
      await blackboard.delete_job_cascade(job_id)
      return {"job_id": job_id, "status": "deleted"}
  ```
- **Hành vi:** `delete_job_cascade` chỉ thực hiện quét và xóa các key Redis liên quan đến job (`job:job_id:*`, `jobs:all`, `jobs:active`), nhưng không có bất kỳ lệnh nào để xóa thư mục output vật lý trên đĩa cứng (`output_dir` của job).

### O3. Bất nhất quán trong thiết kế đa ngôn ngữ của TTS worker (`tts_worker.py`)
- **Đường dẫn & dòng:** `sever/workers/tts_worker.py:L180-199`.
- **Đoạn mã thực tế:**
  ```python
  # Non-Vietnamese → thẳng remote TTS, không qua tiktok/gtts
  if language != "vi":
      remote_voice = await self._find_remote_tts_voice(language)
      ...
  else:
      tts_cfg = await self._resolve_tts_config(job_data)
  ```
- **Hành vi:** Đối với kênh tiếng Việt (`language == "vi"`), worker gọi thẳng `_resolve_tts_config` để lấy cấu hình từ profile hoặc defaults mà không kiểm tra xem job đó có chứa các kênh non-Việt khác trong `target_languages` hay không.

### O4. Lỗi mất gói tin/không tái tạo TTS audio khi dịch lại (`translate_worker.py`)
- **Đường dẫn & dòng:** `sever/workers/translate_worker.py:L91-137` (hàm `_persist_segments`).
- **Đoạn mã thực tế:**
  ```python
  already_emitted = bool(existing.get(tts_state_field))
  ...
  if not already_emitted:
      fields[tts_state_field] = StageState.PENDING.value
      ...
      await self._blackboard.set_segment_fields(job_id, chunk_index, segment.index, fields)
      await self._queue_consumer.enqueue(queue_key("tts"), item)
  else:
      await self._blackboard.set_segment_fields(job_id, chunk_index, segment.index, fields)
  ```
- **Hành vi:** Nếu segment đã từng được emit sang `queue:tts` trước đó (trạng thái `tts_state` đã được ghi), worker sẽ bỏ qua việc enqueue lại vào hàng đợi TTS khi text dịch thay đổi.

### O5. Thiết kế Thread/Event loop rườm rà và không an toàn trong `publish_bridge.py`
- **Đường dẫn & dòng:** `sever/workers/publish_bridge.py:L106-119` và `L122-131`.
- **Đoạn mã thực tế:**
  ```python
  async def _run_coro_sync(async_func, *args, **kwargs):
      loop = asyncio.get_running_loop()
      return await loop.run_in_executor(None, _run_in_new_loop, async_func, args, kwargs)

  def _run_in_new_loop(async_func, args, kwargs):
      new_loop = asyncio.new_event_loop()
      asyncio.set_event_loop(new_loop)
      try:
          return new_loop.run_until_complete(async_func(*args, **kwargs))
      ...
  ```
- **Hành vi:** Hàm `_runtime_upload_target` sử dụng `_run_coro_sync` để chạy coroutine `get_runtime_settings` (đọc dữ liệu từ Redis) bằng cách tạo một thread mới và một event loop mới.

### O6. Rò rỉ file video gốc trong `download_worker.py`
- **Đường dẫn & dòng:** `sever/workers/download_worker.py:L159-182` (hàm `_apply_default_speed`).
- **Đoạn mã thực tế:**
  ```python
  source = Path(video_path)
  # Include speed in filename so the path is idempotent across speed changes
  speed_suffix = f".speed{speed}"
  output_path = source.with_name(f"{source.stem}{speed_suffix}{source.suffix}")
  if output_path.exists():
      duration = await self._ffmpeg.get_duration(str(output_path))
      return str(output_path), duration
  await self._ffmpeg.apply_speed(str(source), speed, str(output_path))
  ```
- **Hành vi:** Sau khi apply speed từ file `source` ra `output_path`, file gốc `source` không được dọn dẹp/xóa bỏ.

### O7. Bất nhất quán trong drip-feed và rò rỉ bộ nhớ Redis của Watcher (`watcher_worker.py`)
- **Đường dẫn & dòng:**
  - `sever/workers/watcher_worker.py:L324-344` vs `L624-644`.
  - `sever/workers/watcher_worker.py:L656-664`.
  - `sever/workers/watcher_command_handler.py:L106-117`.
- **Hành vi:**
  - Nếu short_film đăng ký trong Redis `playlist_sources_all` với `short_film_mode=true`, nó được kích hoạt toàn bộ ngay lập tức không nghỉ. Nếu đăng ký qua SQLite `short_film_sources`, nó lại nhỏ giọt 3 tiếng 1 tập.
  - Các video trong queue short_film sau khi drip-feed (chuyển sang "running") vẫn tiếp tục được giữ lại trong queue Redis vĩnh viễn thông qua `rewrite_queue`.
  - Khi xóa source qua `_handle_remove_source`, các key queue và seen của short_film (`source:shortfilm:{source_id}:queue/seen`) không hề được dọn dẹp.

---

## 2. Logic Chain (Chuỗi suy luận)

Từ những quan sát thực tế trên, chúng tôi suy luận logic dẫn đến các kết luận lỗi như sau:

### L1. Deadlock tại Publish stage (Từ O1)
1. Một series gồm nhiều tập phim được xử lý song song hoặc nối tiếp.
2. Nếu tập $N-1$ bị thất bại (`StageState.FAILED`) hoặc bị hủy (`JobStatus.CANCELLED`), status của nó không bao giờ chuyển thành `ready_for_upload` hoặc `queued_for_upload`.
3. Khi tập $N$ chạy đến Publish stage, worker gọi `_find_unready_earlier_series_episode` để kiểm tra các tập trước.
4. Vì tập $N-1$ không thỏa mãn điều kiện đã upload/ready, hàm trả về `job_id` của tập $N-1$ làm blocker.
5. Kết quả là tập $N$ bị chuyển sang trạng thái `PublishOrderBlocked` (chờ dependency) vĩnh viễn, gây deadlock toàn bộ các tập phim phía sau của series đó.

### L2. Rò rỉ dung lượng đĩa vật lý (Từ O2 và O6)
1. Khi user click xóa job hoặc hệ thống tự động xóa job, chỉ có dữ liệu Redis bị xóa thông qua `delete_job_cascade`.
2. Do không có lệnh xóa thư mục `output_dir` trên ổ đĩa cứng, toàn bộ tệp tin đa phương tiện của job (có dung lượng từ vài trăm MB đến hàng GB) vẫn tồn tại vĩnh viễn trên đĩa.
3. Đồng thời, trong quá trình download, file video gốc tải về không được xóa sau khi đã tạo ra file video đổi tốc độ (`apply_speed`), làm nhân đôi dung lượng lưu trữ của job đó trong suốt vòng đời của nó.

### L3. Vi phạm quy tắc nghiệp vụ đa ngôn ngữ của TTS (Từ O3)
1. Đặc tả trong `AGENTS.md` quy định: *"Khi job có bất kỳ channel non-Việt nào: TikTok/gTTS bị ẩn hoàn toàn (vô hiệu hóa)"*.
2. Khi một job đa ngôn ngữ được khởi tạo (ví dụ: `target_languages = ["vi", "en"]`), nếu profile được chọn sử dụng engine `tiktok` (như `BV074_streaming`), thì đối với kênh `"vi"`, `tts_worker.py` vẫn dùng config từ profile đó vì nó rơi vào nhánh `else` của `load_input` (không có kiểm tra job-level target_languages).
3. Do đó, kênh `"vi"` của job đa ngôn ngữ vẫn được tạo âm thanh bằng TikTok TTS, vi phạm nghiêm trọng quy tắc nghiệp vụ "TikTok/gTTS bị ẩn hoàn toàn khi có kênh non-Việt".

### L4. Lỗi mismatch âm thanh khi dịch lại (Từ O4)
1. Khi một job được dịch lại (ví dụ do bản dịch cũ bị lỗi hoặc dịch lại một phần), text mới sẽ được ghi đè lên Redis.
2. Tuy nhiên, vì segment đó đã có trạng thái `tts_state` cũ (từ lần chạy đầu tiên), biến `already_emitted` sẽ là `True`.
3. `translate_worker` do đó sẽ bỏ qua không enqueue segment này vào `queue:tts` nữa.
4. Kết quả là audio TTS của segment không bao giờ được tạo lại, dẫn đến việc video đầu ra chứa phụ đề mới dịch lại nhưng âm thanh phát ra vẫn là tiếng đọc của bản dịch cũ.

### L5. Treo hệ thống/Rò rỉ kết nối Redis từ thread pool (Từ O5)
1. `_run_coro_sync` đẩy coroutine `get_runtime_settings` sang một thread mới của `ThreadPoolExecutor` và tự tạo một event loop mới cho thread đó.
2. Thư viện `redis.asyncio` (aioredis) không được thiết kế để chia sẻ kết nối hoặc gọi chéo giữa các event loop độc lập chạy song song trên các thread khác nhau mà không được quản lý an toàn.
3. Việc tạo event loop mới liên tục để thực hiện các thao tác Redis async sẽ làm tăng số lượng kết nối Redis (connection pool exhaustion), gây rò rỉ kết nối và có thể dẫn đến treo cứng (deadlock) hoặc timeout hệ thống khi chịu tải cao.

### L6. Rò rỉ bộ nhớ Redis vĩnh viễn của Watcher (Từ O7)
1. Các video short_film sau khi drip-feed thành công vẫn nằm lại trong Redis list `source:shortfilm:{source_id}:queue` với status "running" thay vì bị loại bỏ.
2. Khi xóa nguồn short_film, hệ thống chỉ dọn dẹp các key queue thông thường mà bỏ qua các key có namespace `:shortfilm:`, dẫn đến việc các key Redis của short_film tồn tại vô hạn trong RAM của Redis.

---

## 3. Caveats (Lưu ý & Giả định)

- Báo cáo này được thực hiện hoàn toàn dưới chế độ **Đọc (Read-only)**. Chúng tôi không thực hiện bất kỳ thay đổi nào trên mã nguồn thực tế.
- Giả định rằng hệ thống Redis chạy trong môi trường Production có cấu hình giới hạn kết nối (maxconnections).
- Giả định rằng đĩa cứng của server không có cơ chế dọn dẹp tự động (cronjob bên ngoài) để quét dọn các thư mục `/output/` bị mồ côi.

---

## 4. Conclusion (Kết luận & Phân loại mức độ nghiêm trọng)

Dưới đây là bảng phân loại các phát hiện theo mức độ nghiêm trọng:

| ID | Phát hiện | File & Dòng | Mức độ | Trạng thái |
|---|---|---|---|---|
| **F1** | Khóa logic (Deadlock) ở Publish stage khi có tập phim lỗi/hủy trong series. | `sever/workers/publish_worker.py:L421-453` | **Critical** | Cần sửa ngay |
| **F2** | Rò rỉ bộ nhớ đĩa vật lý nghiêm trọng do xóa Job không xóa thư mục output. | `sever/api/services/jobs.py:L664-671`<br>`sever/core/blackboard.py:L725-772` | **High** | Cần sửa |
| **F3** | Vi phạm quy tắc nghiệp vụ ẩn hoàn toàn TikTok/gTTS khi job có kênh non-Việt. | `sever/workers/tts_worker.py:L180-199` | **High** | Cần sửa |
| **F4** | Không tái tạo âm thanh TTS khi dịch lại (Audio mismatch). | `sever/workers/translate_worker.py:L91-137` | **High** | Cần sửa |
| **F5** | Thiết kế Thread/Event loop không an toàn dễ gây sập/rò rỉ kết nối Redis. | `sever/workers/publish_bridge.py:L106-131` | **Medium** | Nên sửa |
| **F6** | Rò rỉ file video gốc không đổi tốc độ trong thư mục output. | `sever/workers/download_worker.py:L159-182` | **Medium** | Nên sửa |
| **F7** | Bất nhất quán drip-feed và rò rỉ bộ nhớ Redis của Watcher Short Film. | `sever/workers/watcher_worker.py:L324-344`<br>`sever/workers/watcher_command_handler.py:L106-117` | **Medium** | Nên sửa |
| **F8** | Hàm phát hiện ngôn ngữ nguồn hardcode luôn trả về `"zh"`. | `sever/adapters_metadata.py:L83-86` | **Low** | Nợ kỹ thuật |
| **F9** | Gộp thư mục output trùng tên không dọn dẹp thư mục tạm. | `sever/workers/metadata_worker.py:L139-156` | **Low** | Nợ kỹ thuật |

---

## 5. Verification Method (Phương pháp xác minh)

Để kiểm chứng độc lập các phát hiện trên, người kế nhiệm có thể thực hiện các bước sau:

### V1. Kiểm chứng Deadlock Publish (F1):
1. Tạo 1 series ngắn gồm 2 tập.
2. Cho tập 1 chạy và cố tình làm cho nó thất bại ở một stage nào đó (hoặc đặt trạng thái của nó thành `failed`).
3. Cho tập 2 chạy đến stage `publish`. Quan sát log của `publish_worker` và trạng thái của tập 2 trong Redis. Tập 2 sẽ bị kẹt vĩnh viễn ở trạng thái `RETRY_SCHEDULED` với trường `waiting_for_dependency` là `true`.

### V2. Kiểm chứng Rò rỉ đĩa (F2):
1. Chạy hoàn tất 1 job để tạo ra thư mục output vật lý trong `data/output/` hoặc `output/`.
2. Gọi API delete job hoặc xóa job trên giao diện Web UI.
3. Kiểm tra xem thư mục `output/<job_id>_*` trên đĩa cứng có còn tồn tại hay không. Thư mục vẫn sẽ còn nguyên.

### V3. Kiểm chứng TTS Đa ngôn ngữ (F3):
1. Tạo một Job mới với `target_languages = ["vi", "en"]` và sử dụng một profile có cấu hình TTS tiếng Việt là `tiktok` (`BV074_streaming`).
2. Quan sát log của `tts_worker` khi xử lý segment tiếng Việt (`language == "vi"`). Nó vẫn sẽ gọi TikTok TTS thay vì override sang `remote_tts`.

### V4. Kiểm chứng Mismatch Audio dịch lại (F4):
1. Chạy một job dịch thành công đến stage `tts` hoặc `overlay_chunk`.
2. Thực hiện sửa đổi text dịch của một segment trong Redis (hoặc chạy lại stage translate với text dịch mới).
3. Kiểm tra xem segment đó có được đẩy lại vào `queue:tts` hay không. Hàng đợi `queue:tts` sẽ không nhận được segment này, và file audio cũ vẫn được giữ nguyên.
