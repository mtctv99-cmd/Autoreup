# Báo cáo đánh giá toàn diện mã nguồn và logic thư mục `sever/core/`

Báo cáo này trình bày kết quả phân tích tĩnh và đánh giá logic của thư mục `sever/core/` (Python backend). Các phát hiện được phân loại theo mức độ nghiêm trọng từ **Critical** đến **Optimization**.

---

## 1. Phát hiện chi tiết (Observation)

### [Critical] Lỗi kiểm tra Stage Readiness của `overlay_chunk` cho các ngôn ngữ phi-Việt (multi-language channel) dẫn đến kẹt pipeline
*   **File và dòng chính xác**: `sever/core/stage_readiness.py:L272-L275` kết hợp với `sever/workers/tts_worker.py:L408-L413`.
*   **Mã nguồn liên quan**:
    Trong `stage_readiness.py`:
    ```python
    272:     if stage == "overlay_chunk":
    273:         if chunk_index is None:
    274:             return _not_ready("chunk_index")
    275:         return await _check_overlay_chunk_readiness(blackboard, job_id, chunk_index)
    ```
    Trong `tts_worker.py`:
    ```python
    408:         readiness = await check_stage_readiness(
    409:             self._blackboard,
    410:             output.job_id,
    411:             f"overlay_chunk:{lang}" if lang != "vi" else "overlay_chunk",
    412:             chunk_index=output.chunk_index,
    413:         )
    ```
*   **Mô tả lỗi**: Khi chạy pipeline cho ngôn ngữ không phải tiếng Việt (ví dụ: `"en"`), `tts_worker` gọi `check_stage_readiness` với tên stage dạng `overlay_chunk:en`. Tuy nhiên, trong `stage_readiness.py`, không hề có nhánh kiểm tra `stage.startswith("overlay_chunk:")` giống như `final_concat` hay `publish`. Do đó, hàm trả về kết quả mặc định ở cuối file: `_not_ready("stage", reason="unknown stage: overlay_chunk:en")`. TTS worker nhận kết quả này sẽ coi như stage chưa sẵn sàng, in log `"tts_worker: overlay_chunk barrier waiting..."` và thoát mà không bao giờ đưa item vào queue `overlay_chunk`. Pipeline của ngôn ngữ đó bị kẹt vĩnh viễn.

---

### [High] Không đồng nhất về quy tắc đặt tên trường (Naming Mismatch) cho tiếng Việt (`vi`) gây block pipeline
*   **File và dòng chính xác**: `sever/core/stage_readiness.py:L355`, `L396`, `L402-L403` kết hợp với `sever/workers/overlay_chunk_worker.py:L50-L51` và `L163`.
*   **Mã nguồn liên quan**:
    Trong `stage_readiness.py`:
    ```python
    355:     audio_path_field = f"audio_path:{language}" if language else "audio_path"
    356:     duration_field = f"tts_duration_ms:{language}" if language else "tts_duration_ms"
    ...
    396:     path_field = f"overlay_chunk_path:{language}" if language else "overlay_chunk_path"
    ...
    402:         if not _done(chunk, "overlay_chunk", language=language):
    403:             state_field = f"overlay_chunk_state:{language}" if language else "overlay_chunk_state"
    ```
    Trong `overlay_chunk_worker.py`:
    ```python
    50:         audio_path_field = f"audio_path:{language}" if language != "vi" else "audio_path"
    51:         duration_field = f"tts_duration_ms:{language}" if language != "vi" else "tts_duration_ms"
    ...
    163:         path_field = f"overlay_chunk_path:{lang}" if lang != "vi" else "overlay_chunk_path"
    ```
*   **Mô tả lỗi**: Các worker trong sever áp dụng quy tắc: **nếu ngôn ngữ là tiếng Việt (`vi`), không sử dụng hậu tố `:vi`** (coi tiếng Việt là mặc định). Do đó, `overlay_chunk_worker` và `tts_worker` sẽ đọc/ghi vào các trường `audio_path`, `tts_duration_ms`, `overlay_chunk_path`, và `overlay_chunk_state` trên Blackboard.
    Ngược lại, `stage_readiness.py` khi nhận tham số `language="vi"` (được truyền khi chạy các stage kế tiếp dạng `overlay_chunk:vi` hoặc `final_concat:vi`) lại xây dựng tên trường có hậu tố `:vi` (ví dụ: `audio_path:vi`, `tts_duration_ms:vi`, `overlay_chunk_path:vi`, `overlay_chunk_state:vi`). Do các trường này không có trên Blackboard, checker sẽ trả về `_not_ready` và pipeline tiếng Việt bị chặn lại tại barrier.

---

### [High] Bug logic gán nhầm index trong `StageWorkerBase.handle_controlled_error` làm sai lệch retry_count
*   **File và dòng chính xác**: `sever/core/stage_worker_base.py:L286` kết hợp với `sever/core/blackboard.py:L628`.
*   **Mã nguồn liên quan**:
    Trong `stage_worker_base.py`:
    ```python
    286:             gap_index: int | None = _parse_segment_index(item)
    287:             if gap_index is not None:
    288:                 new_retry = await self._increment_retry_count(
    289:                     job_id,
    290:                     chunk_index=chunk_index,
    291:                     segment_index=segment_index,
    292:                     gap_index=gap_index,
    293:                 )
    ```
    Trong `blackboard.py` (`increment_retry_count`):
    ```python
    628:         if gap_index is not None and chunk_index is not None:
    629:             key = gap_key(job_id, chunk_index, gap_index)
    630:         elif segment_index is not None and chunk_index is not None:
    631:             key = segment_key(job_id, chunk_index, segment_index)
    ```
*   **Mô tả lỗi**: Khi một segment worker (ví dụ: TTS) xảy ra lỗi được kiểm soát, hệ thống sẽ tính toán và tăng `retry_count`.
    1. Hàm `_parse_segment_index` được gọi để lấy `gap_index` tại dòng 286. Hàm này ưu tiên kiểm tra và trả về `segment_index` từ item.
    2. Do `segment_index` tồn tại trong item của TTS, `gap_index` được gán bằng giá trị của `segment_index` (khác `None`).
    3. Cả `segment_index` và `gap_index` đều được truyền vào `_increment_retry_count`.
    4. Trong `BlackboardClient.increment_retry_count`, điều kiện `if gap_index is not None` được ưu tiên trước. Do đó, key được chọn để tăng retry là `gap_key` (tức là `job:{job_id}:chunk:{chunk_index}:gap:{segment_index}`) thay vì `segment_key`.
    5. Hậu quả: `retry_count` trên segment hash thực tế luôn bằng 0, trong khi các khóa rác `gap` liên tục được tạo ra trên Redis. Mặc dù worker vẫn có thể chạy lại do `new_retry` tăng lên và requeue, việc giám sát lỗi (error tracking/dashboard/recovery) đối với segment đó sẽ không chính xác vì Redis segment hash không ghi nhận đúng số lần retry.

---

### [Medium] Trim Sorted Set trong `MetricsAdapter` làm méo mó dữ liệu Percentile
*   **File và dòng chính xác**: `sever/core/metrics.py:L116-L118`.
*   **Mã nguồn liên quan**:
    ```python
    110:         key = latency_key(stage)
    111:         now = datetime.now(tz=timezone.utc).isoformat()
    112:         await self._redis.zadd(key, {now: duration_ms})
    ...
    115:         count = await self._redis.zcard(key)
    116:         if count > 1000:
    117:             # Remove oldest entries (lowest timestamps)
    118:             await self._redis.zremrangebyrank(key, 0, count - 1001)
    ```
*   **Mô tả lỗi**: Tác giả sử dụng Sorted Set để lưu latency của các stage.
    - `zadd` nhận mapping `{timestamp: duration_ms}`. Tức là `duration_ms` (độ trễ) là **score**, và `timestamp` là **member**.
    - Sorted Set sẽ sắp xếp các phần tử tăng dần theo **score** (từ latency thấp đến latency cao).
    - Khi số lượng vượt quá 1000, lệnh `zremrangebyrank(key, 0, count - 1001)` được gọi để trim. Rank 0 đại diện cho phần tử có score (latency) nhỏ nhất.
    - Hậu quả: Lệnh này sẽ **xóa các mẫu có latency nhỏ nhất**, chứ KHÔNG xóa các mẫu cũ nhất theo thời gian như mô tả ở comment. Theo thời gian, Sorted Set sẽ chỉ còn giữ lại các latency lớn (các spike). Điều này khiến việc tính toán các chỉ số `p50`, `p95`, `p99` ở API bị méo mó và cao hơn thực tế rất nhiều.

---

### [Medium] Lỗi AttributeError tiềm ẩn khi xóa Job Cascade
*   **File và dòng chính xác**: `sever/core/blackboard.py:L744`.
*   **Mã nguồn liên quan**:
    ```python
    744:             series_key_val = (await self._redis.hget(job_key(job_id), "series_key") or b"").decode()
    ```
*   **Mô tả lỗi**: Nếu driver `redis-py` được cấu hình để tự động giải mã kết quả (auto-decode bytes to str), phương thức `hget` sẽ trả về một đối tượng `str` thay vì `bytes`. Gọi `.decode()` trên một đối tượng `str` sẽ ném ra lỗi `AttributeError: 'str' object has no attribute 'decode'` và làm sập tiến trình xóa job cascade. Lẽ ra nên dùng cách an toàn hơn giống các hàm khác: `val.decode() if isinstance(val, bytes) else val`.

---

### [Medium] Sự không nhất quán và kém hiệu năng trong cơ chế Enqueue
*   **File và dòng chính xác**: `sever/core/queue_consumer.py:L141-L145` so với `sever/core/blackboard.py:L645` & `LUA_ENQUEUE_DEDUP` tại `sever/core/lua_scripts.py:L38-L43`.
*   **Mã nguồn liên quan**:
    Trong `queue_consumer.py`:
    ```python
    141:         async with self._redis.pipeline(transaction=True) as pipe:
    142:             for variant in _legacy_queue_item_variants(stage, item):
    143:                 pipe.lrem(queue_name, 0, json.dumps(variant, sort_keys=True))
    144:             pipe.rpush(queue_name, serialised)
    145:             await pipe.execute()
    ```
*   **Mô tả lỗi**: `QueueConsumerBase.enqueue` (được gọi ở mỗi worker) tự chạy một Redis transaction gồm nhiều lệnh `LREM` O(N) và `RPUSH` để loại bỏ các legacy variant bị trùng lặp. Khi queue có hàng ngàn item (như queue TTS tích lũy), việc chạy pipeline transaction chứa nhiều lệnh `LREM` O(N) tuần tự từ các worker khác nhau sẽ gây lock Redis và tăng vọt CPU sử dụng.
    Trong khi đó, `BlackboardClient.enqueue_stage_item` sử dụng Lua script `LUA_ENQUEUE_DEDUP` gọn gàng hơn. Hai cơ chế enqueue này không nhất quán và `QueueConsumerBase` đang nợ kỹ thuật khi không tối ưu hóa bằng cách tái sử dụng script Lua.

---

### [Low] Rò rỉ key index khi xóa Playlist Source
*   **File và dòng chính xác**: `sever/core/watcher_state.py:L96-L108`.
*   **Mã nguồn liên quan**:
    ```python
    205:     async def mark_watcher_job(self, source_id: str, job_id: str) -> None:
    206:         """Track a job_id for a watcher source."""
    207:         await self._redis.sadd(watcher_source_jobs_key(source_id), job_id)
    ```
*   **Mô tả lỗi**: Khi một job được tạo bởi watcher, hệ thống gọi `mark_watcher_job` để lưu vết trong set index `watcher:source:{source_id}:jobs`. Tuy nhiên, trong phương thức `delete_source`, key index này hoàn toàn bị bỏ quên và không được xóa. Theo thời gian, điều này gây rò rỉ key không cần thiết trên Redis.

---

### [Optimization] Đếm chunk/segment của Job bằng lệnh SCAN tốn kém hiệu năng
*   **File và dòng chính xác**: `sever/core/blackboard.py:L815-L845`.
*   **Mã nguồn liên quan**:
    ```python
    821:         count = 0
    822:         cursor = 0
    823:         pattern = f"job:{job_id}:chunk:*"
    824:         while True:
    825:             cursor, keys = await self._redis.scan(cursor=cursor, match=pattern, count=100)
    ```
*   **Mô tả lỗi**: Để đếm số lượng chunk hoặc segment của một job, hệ thống sử dụng lệnh `SCAN` chạy trong vòng lặp vô hạn cho đến khi cursor về 0. Trên một hệ thống Redis lớn có hàng trăm ngàn keys, lệnh `SCAN` này có độ phức tạp O(N) (trong đó N là tổng số keys trong Redis) và chạy rất chậm, gây quá tải cho Redis.
*   **Đề xuất**: Số lượng chunk/segment nên được lưu trực tiếp dưới dạng trường số nguyên (ví dụ: `total_chunks`, `total_segments`) trong hash của job ngay khi chia nhỏ video ở stage `audio_chunk` để các stage sau truy vấn nhanh trong O(1).

---

### [Optimization / Liveness] Nguy cơ block event loop làm chết Heartbeat của worker
*   **File và dòng chính xác**: `sever/core/heartbeat.py:L196` và `sever/core/stage_worker_base.py:L367-L399`.
*   **Mô tả**: TTL của worker key trên Redis được đặt ngắn (`self._interval * 6` - khoảng 60 giây). Nếu các worker thực hiện các tác vụ CPU-bound nặng đồng bộ (như xử lý tính toán TTS/STT hoặc FFmpeg mà quên chạy trong executor/thread tách biệt), event loop của asyncio sẽ bị chặn (block). Khi đó, background task renew heartbeat không thể chạy, dẫn đến việc key worker bị expire trên Redis. Observer/Recovery worker kiểm tra thấy key biến mất sẽ tưởng worker đã chết và tiến hành orphan adoption sai lầm.

---

## 2. Chuỗi lập luận (Logic Chain)

1.  **Về lỗi Critical trong Stage Readiness**:
    *   *Quan sát*: `tts_worker.py:L411` gọi `check_stage_readiness(..., f"overlay_chunk:{lang}" if lang != "vi" else "overlay_chunk")`. Khi `lang = "en"`, giá trị truyền vào là `"overlay_chunk:en"`.
    *   *Lập luận*: Trong `stage_readiness.py:L190`, hàm `check_stage_readiness` thực hiện so khớp exact match: `if stage == "overlay_chunk"`. Giá trị `"overlay_chunk:en"` không khớp với bất kỳ điều kiện `if` nào và rơi xuống nhánh trả về lỗi `unknown stage: overlay_chunk:en`.
    *   *Kết luận*: Pipeline đa ngôn ngữ bị kẹt tại TTS vì checker luôn trả về `ready=False`.

2.  **Về lỗi Naming Mismatch tiếng Việt (`vi`)**:
    *   *Quan sát*: `overlay_chunk_worker.py:L50` cấu hình: `audio_path_field = f"audio_path:{language}" if language != "vi" else "audio_path"`. Do đó, khi `language == "vi"`, trường ghi nhận là `"audio_path"`.
    *   *Lập luận*: Trong `stage_readiness.py:L355` lại xây dựng: `audio_path_field = f"audio_path:{language}" if language else "audio_path"`. Khi `language == "vi"`, giá trị này sẽ thành `"audio_path:vi"`.
    *   *Kết luận*: Checker cố gắng kiểm tra sự tồn tại của trường `"audio_path:vi"`, trong khi worker thực tế ghi vào `"audio_path"`. Do đó checker luôn báo lỗi thiếu trường và chặn pipeline tiếng Việt.

3.  **Về lỗi gán nhầm gap_index**:
    *   *Quan sát*: Trong `stage_worker_base.py:L286`, `gap_index` lấy từ `_parse_segment_index(item)` vốn trả về `segment_index` nếu có.
    *   *Lập luận*: Khi TTS segment worker bị lỗi, item có `segment_index=0`. Do đó `gap_index` cũng được gán bằng `0`. Phương thức `_increment_retry_count` được gọi với cả `segment_index=0` và `gap_index=0`.
    *   *Lập luận tiếp theo*: `increment_retry_count` trong `blackboard.py:L628` kiểm tra `if gap_index is not None` trước và chọn tăng retry trên `gap_key`.
    *   *Kết luận*: `retry_count` trên segment key thực tế không đổi (bằng 0), trong khi các khóa rác `gap` liên tục được tạo ra.

4.  **Về lỗi Percentile trong Sorted Set**:
    *   *Quan sát*: `MetricsAdapter` lưu latency với score là `duration_ms`.
    *   *Lập luận*: Sorted Set sắp xếp các phần tử theo score tăng dần (từ latency thấp đến cao). Rank 0 là latency thấp nhất.
    *   *Lập luận tiếp theo*: `zremrangebyrank(key, 0, count - 1001)` xóa các phần tử từ index 0 (latency thấp nhất).
    *   *Kết luận*: Lệnh xóa này trực tiếp loại bỏ các latency tốt của hệ thống, chỉ giữ lại latency xấu, dẫn đến chỉ số percentile bị tăng vọt.

---

## 3. Điểm lưu ý & Giả định (Caveats)

*   **Giả định về môi trường Single-Node**: Việc sử dụng `Path(path).exists()` trực tiếp trên Blackboard state checker giả định rằng toàn bộ các worker và API đều chạy trên cùng một máy chủ hoặc chia sẻ một thư mục chung qua mạng (NFS/GlusterFS). Nếu hệ thống mở rộng sang mô hình phân tán thực thụ (multi-node không chung ổ đĩa), các kiểm tra này sẽ bị fail hoàn toàn vì worker A tạo file trên node A nhưng node B gọi checker không thấy file.
*   **Bypass Validation**: Recovery executor hiện tại đang bypass hoàn toàn transition matrix bằng cách gọi trực tiếp các lệnh ghi đè `set_job_fields` thay vì `set_job_status` / `set_stage_state` để tránh lỗi `InvalidTransitionError`. Điều này cho thấy transition matrix hiện tại quá cứng nhắc và chưa phản ánh hết nhu cầu thực tế của hệ thống (ví dụ: cần reset từ `FAILED` về `PENDING` để retry).

---

## 4. Kết luận

Thư mục `sever/core/` chứa các thành phần quản lý trạng thái rất cốt lõi của dự án. Mặc dù có kiến trúc phân tách khá rõ ràng (BlackboardClient quản lý workflow, WatcherStateClient quản lý playlist, StageWorkerBase điều phối vòng đời), mã nguồn hiện tại đang tồn tại một số **lỗi logic nghiêm trọng (Critical)** liên quan đến cơ chế đa ngôn ngữ (multi-language channel) và quy tắc đặt tên trường cho tiếng Việt (`vi`), cùng với các lỗi thiết kế về hiệu năng khi sử dụng Redis (SCAN, LREM O(N)). 

---

## 5. Phương pháp xác minh (Verification Method)

### Xác minh lỗi Stage Readiness của `overlay_chunk:en`
1.  Khởi chạy test integration hoặc test stage readiness cho một job đa ngôn ngữ (ví dụ tiếng Anh):
    ```bash
    pytest sever/tests/test_stage_readiness.py
    ```
2.  Tạo dữ liệu giả lập cho segment có `tts_state=done` và gọi `check_stage_readiness` với stage `"overlay_chunk:en"`. Kiểm tra xem nó có ném ra lỗi `unknown stage: overlay_chunk:en` không.

### Xác minh lỗi Naming Mismatch tiếng Việt (`vi`)
1.  Xem các test case trong `sever/tests/test_stage_readiness.py`.
2.  Kiểm tra xem các test case có truyền explicit `language="vi"` vào checker cho `overlay_chunk` hoặc `final_concat` không. Nếu có, các trường kiểm tra sẽ là `audio_path:vi` thay vì `audio_path`, và các test case sẽ bị fail nếu dữ liệu thực tế được ghi bởi worker (chỉ có `audio_path`).

### Xác minh lỗi gán nhầm gap_index khi TTS worker fail
1.  Chạy test lỗi cho TTS worker và kiểm tra khóa Redis được tạo ra:
    ```bash
    # Chạy kiểm thử TTS worker lỗi
    pytest sever/tests/test_tts_worker.py
    ```
2.  Xem logs hoặc truy vấn Redis sau khi TTS worker bị fail: kiểm tra xem có xuất hiện key dạng `job:*:chunk:*:gap:*` chứa trường `retry_count` tăng dần hay không, và segment key tương ứng có bị giữ nguyên `retry_count` ở mức 0 hay không.
