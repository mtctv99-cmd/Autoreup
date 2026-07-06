# Báo cáo đánh giá toàn diện mã nguồn sever/core/

Báo cáo này được thực hiện bởi Teamwork Explorer để phân tích cấu trúc mã nguồn, logic quản lý trạng thái (state management), blackboard client, transition logic, và base worker runtime của Python backend trong thư mục `sever/core/`.

---

## 1. Observation (Các phát hiện trực tiếp)

Dưới đây là các quan sát thực tế từ mã nguồn của dự án trong `sever/core/`:

### Phát hiện 1: Lỗi tính toán `retry_count` sai key namespace cho `segment` và `no_transcript` items
- **File**: `sever/core/stage_worker_base.py` (Dòng 253, 283-299)
- **Mã nguồn quan sát**:
  ```python
  253:         segment_index: int | None = _parse_segment_index(item)
  ...
  283:         retry_exceeded = False
  284:         try:
  285:             # Safely extract gap_index from either field name
  286:             gap_index: int | None = _parse_segment_index(item)
  287:             if gap_index is not None:
  288:                 new_retry = await self._increment_retry_count(
  289:                     job_id,
  290:                     chunk_index=chunk_index,
  291:                     segment_index=segment_index,
  292:                     gap_index=gap_index,
  293:                 )
  ```
- **Hàm `_parse_segment_index`** (`sever/core/stage_worker_base.py:L83-95`):
  ```python
  83: def _parse_segment_index(item: dict) -> int | None:
  84:     """Extract segment-like index from item dict with explicit None checks.
  85: 
  86:     Checks segment_index, then no_transcript_index, then gap_index.
  87:     Returns None if none are present.
  88:     """
  89:     if item.get("segment_index") is not None:
  90:         return int(item["segment_index"])
  91:     if item.get("no_transcript_index") is not None:
  92:         return int(item["no_transcript_index"])
  93:     if item.get("gap_index") is not None:
  94:         return int(item["gap_index"])
  95:     return None
  ```
- **Hàm `increment_retry_count`** trong `BlackboardClient` (`sever/core/blackboard.py:L620-636`):
  ```python
  620:     async def increment_retry_count(
  621:         self,
  622:         job_id: str,
  623:         chunk_index: int | None = None,
  624:         segment_index: int | None = None,
  625:         gap_index: int | None = None,
  626:     ) -> int:
  627:         """Atomically increment ``retry_count`` on the owning hash and return new value."""
  628:         if gap_index is not None and chunk_index is not None:
  629:             key = gap_key(job_id, chunk_index, gap_index)
  630:         elif segment_index is not None and chunk_index is not None:
  631:             key = segment_key(job_id, chunk_index, segment_index)
  632:         elif chunk_index is not None:
  633:             key = chunk_key(job_id, chunk_index)
  634:         else:
  635:             key = job_key(job_id)
  636:         return await self._redis.hincrby(key, "retry_count", 1)
  ```

---

### Phát hiện 2: Race condition giữa Recovery Executor và Worker do bypass state transition validation và thiếu CAS trong `reset_stage_state_for_recovery`
- **File**: `sever/core/blackboard.py` (Dòng 525-570)
- **Mã nguồn quan sát**:
  ```python
  525:     async def reset_stage_state_for_recovery(
  ...
  548:         if await self._redis.exists(inflight_key(stage, inflight_item_id)):
  549:             logger.debug(
  550:                 "reset_stage_state_for_recovery: skipping %s stage %s item %s — inflight live",
  ...
  553:             return
  554: 
  555:         if field in JOB_STAGE_FIELDS:
  556:             await self.set_job_fields(job_id, {field: next_state.value})
  557:             return
  558:         if field in CHUNK_STAGE_FIELDS:
  ...
  561:             await self.set_chunk_fields(job_id, chunk_index, {field: next_state.value})
  562:             return
  ```
- **Nhận xét**: Việc cập nhật trạng thái stage về `PENDING` được thực hiện trực tiếp bằng `hset` (`set_job_fields`/`set_chunk_fields`/`set_segment_fields`), bỏ qua validation transitions và không sử dụng CAS (Compare-And-Swap), dù trước đó có bước kiểm tra `exists` không nguyên tử (non-atomic).

---

### Phát hiện 3: Vấn đề hiệu năng và giới hạn dòng lệnh trong `FFmpegRunner.concat_videos`
- **File**: `sever/core/ffmpeg.py` (Dòng 269-302)
- **Mã nguồn quan sát**:
  ```python
  269:     async def concat_videos(self, paths: List[str], output_path: str, reencode: bool = False) -> bool:
  270:         if reencode:
  271:             cmd = [self.ffmpeg_path, "-y"]
  272:             for path in paths:
  273:                 cmd.extend(["-i", path])
  274: 
  275:             filter_parts = []
  276:             concat_inputs = []
  277:             for index in range(len(paths)):
  278:                 filter_parts.append(f"[{index}:v]setpts=PTS-STARTPTS,fps=30[v{index}]")
  279:                 filter_parts.append(f"[{index}:a]asetpts=PTS-STARTPTS[a{index}]")
  280:                 concat_inputs.append(f"[v{index}][a{index}]")
  281:             filter_parts.append(f"{''.join(concat_inputs)}concat=n={len(paths)}:v=1:a=1[v][a]")
  ...
  ```
- **Nhận xét**: Hàm được gọi bởi `final_concat_worker` với `reencode=True`. Toàn bộ danh sách paths của video chunks được truyền trực tiếp vào tham số dòng lệnh FFmpeg.

---

### Phát hiện 4: Trùng lặp class `InvalidTransitionError` không nhất quán
- **File**: `sever/core/transitions.py` (Dòng 12-25) và `sever/core/exceptions.py` (Dòng 39-41)
- **Mã nguồn quan sát**:
  - Trong `transitions.py`:
    ```python
    12: class InvalidTransitionError(Exception):
    13:     """Raised when a state transition is not permitted..."""
    ```
  - Trong `exceptions.py`:
    ```python
    39: class InvalidTransitionError(SeverError):
    40:     """Raised when a state transition is not allowed."""
    41:     pass
    ```

---

### Phát hiện 5: Trình khởi tạo `FFmpegRunner` gọi sub-process kiểm tra GPU đồng bộ gây block event loop
- **File**: `sever/core/ffmpeg.py` (Dòng 22-25, 34-52)
- **Mã nguồn quan sát**:
  ```python
  22:     def __init__(self, ffmpeg_path: str | None = None, ffprobe_path: str | None = None):
  ...
  25:         self.encoder, self.use_gpu = self._detect_gpu_encoder()
  ...
  34:     def _detect_gpu_encoder(self) -> Tuple[str, bool]:
  ...
  47:                 if subprocess.run(cmd, capture_output=True, timeout=5).returncode == 0:
  48:                     return enc, True
  ```

---

### Phát hiện 6: Deduplication kém hiệu quả và không tin cậy trong `QueueConsumerBase.enqueue`
- **File**: `sever/core/queue_consumer.py` (Dòng 127-147)
- **Mã nguồn quan sát**:
  ```python
  141:         async with self._redis.pipeline(transaction=True) as pipe:
  142:             for variant in _legacy_queue_item_variants(stage, item):
  143:                 pipe.lrem(queue_name, 0, json.dumps(variant, sort_keys=True))
  144:             pipe.rpush(queue_name, serialised)
  145:             await pipe.execute()
  ```

---

## 2. Logic Chain (Chuỗi lập luận logic)

### Phát hiện 1: Lỗi tính toán `retry_count` sai key namespace
1. Khi một stage worker (ví dụ `tts` hay `translate`) xử lý thất bại một segment hoặc `no_transcript` item, nó kích hoạt quy trình xử lý lỗi tại `handle_controlled_error` (dòng 224).
2. Tại dòng 286, `gap_index` được gán bằng giá trị trả về của `_parse_segment_index(item)`.
3. Do `_parse_segment_index(item)` duyệt qua `segment_index` trước tiên, đối với một segment bình thường (có `segment_index` trong item), `gap_index` sẽ nhận giá trị của `segment_index`. Đối với một `no_transcript` item, cả hai biến `segment_index` và `gap_index` đều nhận giá trị của `no_transcript_index`.
4. Khi gọi `self._increment_retry_count(..., segment_index=segment_index, gap_index=gap_index)`, nó gọi tiếp `blackboard.increment_retry_count`.
5. Trong `blackboard.py:L620`, điều kiện kiểm tra đầu tiên là:
   `if gap_index is not None and chunk_index is not None: key = gap_key(job_id, chunk_index, gap_index)`
6. Do `gap_index` đã bị gán nhầm giá trị của segment/no_transcript index (nên nó khác `None`), điều kiện này luôn đúng. Do đó, Redis key được chọn để tăng `retry_count` là `gap_key` (hoặc `no_transcript` item bị ánh xạ vào `gap_key`).
7. **Hậu quả**: `retry_count` của segment/no_transcript item thực sự trong `segment_key`/`no_transcript_key` không bao giờ tăng (luôn là 0 hoặc None). Thay vào đó, nó làm tăng một key rác của `gap_key` vốn không tồn tại. Khi recovery worker quét trạng thái của segment/no_transcript đó, nó sẽ thấy `retry_count = 0` và tiếp tục đưa vào hàng đợi vô hạn lần, làm sai lệch logic giới hạn retry.

### Phát hiện 2: Race condition do bypass validation và thiếu CAS trong `reset_stage_state_for_recovery`
1. Recovery Worker quyết định reset trạng thái stage về `PENDING` bằng cách gọi `reset_stage_state_for_recovery`.
2. Hàm này kiểm tra `inflight_key` bằng `self._redis.exists` (non-atomic). Nếu không có, nó chạy tiếp xuống các lệnh ghi đè `hset` trực tiếp như `set_chunk_fields` để đặt giá trị `pending`.
3. Vì việc check `exists` và `hset` không nguyên tử, một race condition có thể xảy ra: ngay sau khi recovery check xong và chuẩn bị ghi đè, worker thực sự chạy và hoàn thành CAS `_mark_stage_running` (chuyển trạng thái stage sang `running` và tạo inflight key).
4. Recovery tiếp tục thực hiện ghi đè, ghi đè trực tiếp trạng thái stage trong Redis thành `pending` (trong khi worker đang xử lý và nghĩ là `running`).
5. Khi worker xử lý xong, nó gọi CAS để chuyển trạng thái từ `RUNNING` -> `DONE`. CAS này sẽ thất bại vì trạng thái hiện tại trong Redis là `pending` (không khớp với expected `running`).
6. **Hậu quả**: Stage bị kẹt vĩnh viễn ở trạng thái `pending` trong Redis mặc dù worker đã xử lý hoàn tất và lưu file thành công.

### Phát hiện 3: Vấn đề hiệu năng/giới hạn trong `FFmpegRunner.concat_videos`
1. Khi `reencode=True` (mặc định cho tất cả concatenation của `final_concat_worker`), danh sách các file video chunk được duyệt qua để build command line và filter complex.
2. Với video dài hoặc playlist nhiều tập, số lượng file chunk có thể lên tới hàng chục hoặc hàng trăm.
3. Việc truyền hàng trăm file input qua tham số `-i` trực tiếp có thể vượt quá giới hạn chiều dài arguments của hệ điều hành Linux (`ARG_MAX`), gây crash worker với lỗi `OSError: [Errno 7] Argument list too large`.
4. Việc xây dựng filter graph của FFmpeg với hàng trăm input tiêu tốn lượng RAM khổng lồ của server và có thể gây nghẽn hoàn toàn CPU hoặc crash tiến trình do cạn kiệt tài nguyên.

### Phát hiện 4: Trùng lặp class `InvalidTransitionError` không nhất quán
1. Dự án tồn tại hai định nghĩa `InvalidTransitionError` trùng tên ở `transitions.py` và `exceptions.py`.
2. Các worker và blackboard client đang import từ `transitions.py`.
3. **Hậu quả**: Định nghĩa ở `exceptions.py` không được sử dụng. Một cơ chế bắt lỗi tập trung bắt class cha `SeverError` (từ `exceptions.py`) sẽ bỏ sót `InvalidTransitionError` (vì class này kế thừa trực tiếp từ `Exception` thay vì `SeverError`).

### Phát hiện 5: Trình khởi tạo `FFmpegRunner` gọi sub-process kiểm tra GPU đồng bộ gây block event loop
1. Constructor của `FFmpegRunner` gọi hàm `_detect_gpu_encoder` đồng bộ.
2. Hàm này thực hiện chạy thử lần lượt tối đa 3 câu lệnh `subprocess.run(ffmpeg ...)` với timeout 5 giây mỗi lệnh.
3. Do đây là Blocking I/O đồng bộ, nó sẽ block hoàn toàn event loop của worker tại thời điểm khởi tạo, làm tăng độ trễ khởi động và có thể gây đứt quãng kết nối heartbeat với Redis nếu thời gian kiểm tra kéo dài.

### Phát hiện 6: Deduplication kém hiệu quả trong `QueueConsumerBase.enqueue`
1. Để xóa các item trùng lặp trước khi push item mới, `enqueue` dùng `lrem` trên các legacy variants của item được serialize thành chuỗi JSON.
2. Tuy nhiên, `lrem` so khớp chuỗi chính xác 100%. Nếu item trong Redis có thêm bớt trường phụ (ví dụ `retry_count` thay đổi) hoặc được serialize không có `sort_keys=True`, lệnh `lrem` sẽ không khớp và không xóa được.
3. **Hậu quả**: Cơ chế deduplicate bằng client-side pipeline `lrem` chạy không ổn định, dễ gây lặp dữ liệu trong queue.

---

## 3. Caveats (Các giả định & Giới hạn điều tra)

- **Giả định**: Báo cáo giả định các worker chạy trên môi trường Linux tiêu chuẩn. Giới hạn `ARG_MAX` có thể thay đổi tùy thuộc vào cấu hình hạt nhân (kernel) của máy chủ, nhưng vấn đề hiệu năng khi FFmpeg xử lý filter complex với quá nhiều file input song song vẫn tồn tại trên mọi hệ điều hành.
- **Giới hạn điều tra**: Do đây là quy trình điều tra chỉ đọc (Read-only investigation), chúng tôi không thay đổi mã nguồn để chạy thử thực tế các trường hợp lỗi race condition phức tạp mà chỉ chứng minh qua lập luận logic cấu trúc mã nguồn.

---

## 4. Conclusion (Kết luận & Đề xuất hành động)

### Tổng hợp các phát hiện theo mức độ nghiêm trọng:

| STT | Phát hiện | File & Dòng | Mức độ | Đề xuất khắc phục |
|---|---|---|---|---|
| 1 | Lỗi tính toán `retry_count` sai key namespace cho segment và no_transcript | `stage_worker_base.py:L286` | **Critical** | Phân tách rõ ràng việc lấy `segment_index`, `gap_index`, `no_transcript_index` từ item. Cập nhật `increment_retry_count` để hỗ trợ riêng biệt key cho `no_transcript`. |
| 2 | Race condition kẹt stage do reset trạng thái không dùng CAS | `blackboard.py:L525` | **High** | Sửa `reset_stage_state_for_recovery` để thực hiện transition qua CAS (chuyển từ các trạng thái lỗi/chạy sang pending), tránh ghi đè tùy tiện. |
| 3 | FFmpeg concat_videos reencode truyền tham số dòng lệnh trực tiếp | `ffmpeg.py:L269` | **High** | Chuyển sang phương pháp phân cấp (hierarchical concat) hoặc sử dụng file danh sách kết hợp chuyển đổi sang định dạng MPEG-TS tạm thời để concat hiệu quả hơn. |
| 4 | Trùng lặp class `InvalidTransitionError` không nhất quán | `transitions.py:L12`, `exceptions.py:L39` | **Low** | Loại bỏ định nghĩa thừa ở `exceptions.py` hoặc chuyển định nghĩa trong `transitions.py` kế thừa từ `SeverError`. |
| 5 | Constructor `FFmpegRunner` block event loop để detect GPU | `ffmpeg.py:L34` | **Optimization**| Cache kết quả detect GPU ở cấp độ module/class variable để tránh chạy lại sub-process đồng bộ mỗi khi khởi tạo. |
| 6 | Deduplication kém hiệu quả bằng so khớp chuỗi lrem | `queue_consumer.py:L141` | **Medium** | Sử dụng Lua script để so khớp và xóa item dựa trên thuộc tính ID (`job_id`/`chunk_index`) thay vì so khớp toàn bộ chuỗi JSON. |

---

## 5. Verification Method (Phương pháp kiểm chứng)

Để kiểm chứng độc lập các lỗi nêu trên, implementer có thể thực hiện:

1. **Kiểm chứng phát hiện 1 (retry_count)**:
   - Viết một unit test giả lập lỗi trong một chunk/segment worker (ví dụ `tts`).
   - Đảm bảo worker gọi `handle_controlled_error` cho segment đó.
   - Kiểm tra Redis key thực tế được tạo ra. Sẽ thấy key `job:{job_id}:chunk:{chunk_index}:gap:{segment_index}` tăng `retry_count`, trong khi key đúng `job:{job_id}:chunk:{chunk_index}:segment:{segment_index}` có `retry_count` bằng 0.
   - Command kiểm tra Redis: `KEYS *` và `HGETALL job:{job_id}:chunk:{chunk_index}:segment:{segment_index}`.

2. **Kiểm chứng phát hiện 2 (Race condition recovery vs worker)**:
   - Mô phỏng một worker xử lý chậm và recovery worker kích hoạt reset stage về `PENDING`.
   - Mock hàm `reset_stage_state_for_recovery` để nó dừng lại sau khi check `exists` và trước khi ghi đè, đúng lúc đó cho worker hoàn thành việc ghi nhận `RUNNING`.
   - Chạy tiếp recovery để thực hiện `hset`.
   - Cho worker hoàn tất xử lý và gọi `_mark_stage_done`. Kiểm tra xem CAS có trả về `False` và log cảnh báo kẹt hay không.

3. **Kiểm chứng phát hiện 3 (FFmpeg limit)**:
   - Tạo danh sách giả lập gồm 200 chunk video.
   - Gọi `concat_videos(paths, output, reencode=True)`.
   - Đo lường mức sử dụng RAM/CPU của FFmpeg và kiểm tra xem có xảy ra lỗi `Argument list too large` trên các máy chủ có giới hạn dòng lệnh thấp hay không.
