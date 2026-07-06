# BÁO CÁO ĐÁNH GIÁ TOÀN DIỆN MÃ NGUỒN VÀ LOGIC - THƯ MỤC `sever/core/`

Báo cáo này tài liệu hóa các phát hiện từ cuộc điều tra và đánh giá mã nguồn thư mục `sever/core/` cùng các phần liên quan của Python backend trong hệ thống SEVER.

---

## 1. PHÁT HIỆN (OBSERVATIONS)

Dưới đây là các lỗi logic, race condition, vấn đề hiệu năng và nợ kỹ thuật được phát hiện trong quá trình kiểm tra mã nguồn, phân loại theo mức độ nghiêm trọng.

### [CRITICAL] Phát hiện 1: Manual Retry Bị Vô Hiệu Hóa Hoàn Toàn Khi Job Đã Failed/Cancelled
* **File và Dòng chính xác**:
  * `sever/api/services/actions.py:L21` (Hàm `enqueue_manual_retry`)
  * `sever/core/transitions.py:L68-L70` (Ma trận `VALID_JOB_TRANSITIONS` cho trạng thái terminal)
  * `sever/core/stage_worker_base.py:L469-L478` (Kiểm tra `_job_is_terminal` ở đầu worker process)
* **Mô tả**:
  Khi người dùng kích hoạt "Retry" thủ công một job bị lỗi (status = `failed`) hoặc bị hủy (`cancelled`) qua route `/jobs/{job_id}/retry`:
  1. API gọi `enqueue_manual_retry` để chuyển trạng thái stage liên quan sang `RETRY_SCHEDULED` và push item vào hàng đợi. Tuy nhiên, hàm này **hoàn toàn không cập nhật trạng thái của Job** quay trở lại `running` hay `pending` mà giữ nguyên trạng thái `failed`/`cancelled`.
  2. Ma trận chuyển đổi trạng thái `VALID_JOB_TRANSITIONS` chặn đứng mọi nỗ lực chuyển từ `FAILED` hoặc `CANCELLED` sang `RUNNING` (outgoing transition set rỗng). Do đó, API cũng không thể dùng `set_job_status` được nếu không sửa ma trận này.
  3. Khi Stage Worker lấy item đó ra khỏi queue để xử lý, dòng check đầu tiên:
     ```python
     if await self._job_is_terminal(job_id):
         # Skip and drop item immediately!
     ```
     sẽ trả về `True` (vì status của job vẫn là `failed` / terminal). Worker sẽ lặng lẽ drop item đó mà không thực hiện bất kỳ xử lý nào. Tính năng Manual Retry bị liệt hoàn toàn cho các job đã thất bại.

### [HIGH] Phát hiện 2: Lỗi Định Tuyến Sai Key Cho Gap và No-Transcript Khi Cập Nhật Retry
* **File và Dòng chính xác**:
  * `sever/core/stage_worker_base.py:L653-L666` (Hàm `_mark_stage_retry_scheduled`)
  * `sever/core/blackboard.py:L157-L172` (Hàm `get_stage_state`) và `L1018-L1040` (Hàm `_stage_state_key_field`)
* **Mô tả**:
  Khi một worker chạy gặp lỗi có kiểm soát, nó sẽ tự động lập lịch retry bằng cách gọi `_mark_stage_retry_scheduled`.
  1. Hàm này gọi:
     ```python
     current = await self._blackboard.get_stage_state(job_id, self.stage, chunk_index=chunk_index, segment_index=segment_index)
     ```
     Trong đó `segment_index` được parse thông qua `_parse_segment_index(item)`, có thể là `gap_index` hoặc `no_transcript_index`.
  2. Tuy nhiên, `get_stage_state` và `set_stage_state` trong `BlackboardClient` chỉ hỗ trợ phân định 3 scope: `JOB_STAGE_FIELDS`, `CHUNK_STAGE_FIELDS`, và `SEGMENT_STAGE_FIELDS`. Khi thấy `segment_index` có giá trị, nó mặc định sinh ra `segment_key(job_id, chunk_index, segment_index)` mà hoàn toàn không biết đến `gap_key` hay `no_transcript_key`.
  3. Hậu quả là trạng thái `tts_state` của gap / no-transcript bị đọc/ghi sai vào `segment_key` thay vì `gap_key` hay `no_transcript_key`.
  4. Ở lượt xử lý tiếp theo, hàm check CAS `_mark_stage_running` gọi `cas_stage_state_for_item` (hàm này định tuyến đúng key dựa trên `item`). Nó check `gap_key` xem có phải `RETRY_SCHEDULED` không. Do `gap_key` không được cập nhật trạng thái (mà ghi nhầm vào `segment_key`), CAS check thất bại, worker in log `"skipping stale queue item"` và bỏ qua task đó, khiến tiến trình bị kẹt mãi mãi.

### [HIGH] Phát hiện 3: Recovery Worker Bỏ Qua Hoàn Toàn Việc Phục Hồi Các Gap Và No-Transcript
* **File và Dòng chính xác**:
  * `sever/recovery/candidate_builder.py:L420-L436` (Hàm `build_candidate`) và `L47-L49` (Định nghĩa regex)
* **Mô tả**:
  Trong class `CandidateBuilder` dùng để quét các keys Redis tìm kiếm ứng viên cần recovery:
  1. File có định nghĩa regex cho gap key: `_GAP_KEY_RE` ở dòng L47.
  2. Tuy nhiên, trong hàm `build_candidate`, logic parse key chỉ so khớp với `_SEGMENT_KEY_RE`, `_CHUNK_KEY_RE`, và `_JOB_KEY_RE`. Nó **hoàn toàn bỏ qua** `_GAP_KEY_RE` và không hề định nghĩa hay so khớp `_NO_TRANSCRIPT_KEY_RE`.
  3. Kết quả là mọi key dạng `job:*:chunk:*:gap:*` và `job:*:chunk:*:no_transcript:*` khi quét qua scan loop của Recovery Worker đều bị trả về `None` (bị skip).
  4. Nếu một segment dạng gap hoặc no_transcript bị crash hoặc lỗi mà không tự phục hồi được, Recovery Worker sẽ không bao giờ nhìn thấy để cứu (requeue/rollback), khiến job bị treo vĩnh viễn.

### [HIGH] Phát hiện 4: Lưu Trữ Latency Sai Logic Trong Redis Sorted Set (ZSET)
* **File và Dòng chính xác**:
  * `sever/core/metrics.py:L110-L119` (Hàm `record_stage_latency`)
* **Mô tả**:
  Trong Redis Sorted Set (ZSET), dữ liệu được lưu dưới dạng cặp `(member, score)` và được sắp xếp tự động theo `score` từ thấp đến cao.
  1. Trong `record_stage_latency`, code lưu như sau:
     ```python
     await self._redis.zadd(key, {now: duration_ms})
     ```
     Điều này nghĩa là `member` = `now` (timestamp ISO string), và `score` = `duration_ms` (thời gian chạy - latency). Do đó, Sorted Set được sắp xếp theo **thời gian chạy tăng dần**, chứ không phải theo thời gian ghi nhận (timestamp).
  2. Khi số lượng mẫu vượt quá 1000, code thực hiện dọn dẹp bằng cách:
     ```python
     await self._redis.zremrangebyrank(key, 0, count - 1001)
     ```
     Rank 0 đến `count-1001` trong ZSET này tương ứng với các mẫu có **score nhỏ nhất (duration_ms ngắn nhất)**. Lệnh này vô tình **xóa sạch các mẫu chạy nhanh nhất** của hệ thống, chỉ giữ lại các mẫu chạy chậm nhất.
  3. Hệ quả: Việc tính toán percentile latency (p50, p95, p99) ở hàm `get_stage_latency_percentiles` sẽ bị sai lệch nghiêm trọng, các chỉ số latency hiển thị trên dashboard sẽ bị thổi phồng giả tạo do các mẫu tốt đã bị xóa bỏ.
  4. Ngoài ra, việc dùng `now` (đến microsecond) làm member vẫn có nguy cơ bị trùng nếu hệ thống xử lý song song nhiều task cực nhanh trong cùng một microsecond, dẫn đến ghi đè và mất mẫu metric.

### [MEDIUM] Phát hiện 5: Race Condition Giữa `emit_next` và `_mark_stage_done` trong Base Worker
* **File và Dòng chính xác**:
  * `sever/core/stage_worker_base.py:L490-L493` (Hàm `_process_item` của StageWorkerBase)
* **Mô tả**:
  Thứ tự thực thi khi một stage worker xử lý xong một item thành công:
  ```python
  output = await self.execute_stage(stage_input)
  await self.persist_done(output)
  await self.emit_next(output)  # Đẩy item sang stage tiếp theo
  await self._mark_stage_done(item)  # Cập nhật trạng thái stage hiện tại thành DONE
  ```
  1. `emit_next` đẩy item đi tiếp sang hàng đợi của stage sau TRƯỚC KHI stage hiện tại được đánh dấu là `DONE`.
  2. Nếu sau đó `_mark_stage_done` thực hiện CAS cập nhật trạng thái thất bại (ví dụ: do Recovery Worker đã can thiệp reset state trước đó vì tưởng worker bị treo), thì stage hiện tại vẫn mang trạng thái lỗi/chưa xong.
  3. Lúc này, stage sau đã nhận được item và bắt đầu xử lý, trong khi Recovery Worker lại tiếp tục quét và phát hiện stage hiện tại chưa DONE nên lại trigger retry lại. Kết quả là xảy ra duplicate work nghiêm trọng và làm đảo lộn thứ tự thực thi của pipeline.
  4. Đúng ra, stage hiện tại phải chuyển sang `DONE` thành công (CAS check pass) thì mới được phép kích hoạt `emit_next` để đi tiếp.

### [MEDIUM] Phát hiện 6: Race Condition và Thiết Kế Không An Toàn Trong Distributed Lock
* **File và Dòng chính xác**:
  * `sever/core/blackboard.py:L866-L896` (Hàm `renew_lock` và `release_lock`)
* **Mô tả**:
  1. Hàm `renew_lock` thực hiện kiểm tra ownership của lock bằng cách `get` sau đó mới gọi `expire` một cách không nguyên tử (non-atomic). Nếu lock bị expire ngay trước khi gọi `expire` và một worker khác đã kịp acquire lock đó, worker hiện tại sẽ gia hạn nhầm TTL cho lock của worker khác.
  2. Hàm `release_lock` gọi `delete` vô điều kiện trên key lock mà không hề check xem ai đang nắm giữ lock hiện tại. Một worker chạy chậm sau khi hết hạn lock có thể vô tình giải phóng lock mà worker khác đang nắm giữ hợp lệ.
  3. Mặc dù đây là các lỗi thiết kế kinh điển của distributed lock, hiện tại các lock helper này chưa được gọi ở bất kỳ worker nào trong mã nguồn (chỉ có trong test case), đóng vai trò như code chết (dead code) hoặc nợ kỹ thuật.

### [OPTIMIZATION] Phát hiện 7: Hiệu Năng Kém Khi Dùng `SCAN` Toàn Bộ Keyspace Để Xóa Cascade
* **File và Dòng chính xác**:
  * `sever/core/blackboard.py:L753-L762` (Hàm `delete_job_cascade`)
* **Mô tả**:
  Khi xóa một job cùng toàn bộ chunk và segment của nó, `delete_job_cascade` sử dụng lệnh `SCAN` để quét qua toàn bộ keyspace của Redis tìm các key khớp với pattern `job:{job_id}:*`.
  Trong môi trường production có hàng triệu keys, việc quét toàn bộ keyspace bằng `SCAN` tuy không block Redis (vì dùng cursor phân trang) nhưng vẫn cực kỳ tốn tài nguyên CPU của Redis.
  **Đề xuất**: Lưu danh sách các key liên quan đến job vào một Redis Set (`job:{job_id}:keys`) lúc tạo hoặc cập nhật, khi xóa cascade chỉ cần đọc Set này ra và xóa trực tiếp. Độ phức tạp giảm từ $O(M)$ (M là tổng số key trong Redis) xuống $O(N)$ (N là số key của riêng job đó).

---

## 2. CHUỖI LẬP LUẬN (LOGIC CHAIN)

1. **Từ Phát hiện 1 (Broken Manual Retry)**:
   * Quan sát: `actions.py:L21` nhận request retry stage cụ thể của job, enqueue stage item nhưng không thay đổi `job.status`.
   * Quan sát: `transitions.py:L68` định nghĩa các trạng thái terminal (`FAILED`, `CANCELLED`) không có ngõ ra.
   * Quan sát: `stage_worker_base.py:L469` thực hiện kiểm tra `_job_is_terminal` ngay khi lấy item ra và drop nếu job có status terminal.
   * Lập luận: Khi một job bị lỗi (chuyển sang `failed` - là trạng thái terminal), người dùng click "Retry" -> API push item vào queue của stage cần retry -> Worker lấy item ra -> Check thấy job status vẫn đang là `failed` (vì API không reset status của job) -> Worker drop item ngay lập tức.
   * Kết luận: **Chức năng Manual Retry bị liệt hoàn toàn đối với các failed/cancelled jobs.**

2. **Từ Phát hiện 2 (Wrong key routing) & Phát hiện 3 (Missing recovery scan for gaps)**:
   * Quan sát: `stage_worker_base.py` dùng `_parse_segment_index` để trích xuất cả `segment_index`, `no_transcript_index`, `gap_index` làm định danh index.
   * Quan sát: `_mark_stage_retry_scheduled` gọi `blackboard.get_stage_state` và `set_stage_state` truyền định danh index đó vào tham số `segment_index`.
   * Quan sát: `get_stage_state` chỉ kiểm tra scope `SEGMENT_STAGE_FIELDS` và sinh ra `segment_key(job_id, chunk_index, segment_index)`. Nó không phân biệt `gap_key` hay `no_transcript_key`.
   * Lập luận: Trạng thái `tts_state` của các gap / no-transcript segment bị đẩy sang lưu trữ ở `segment_key` tương ứng. Do đó, key thực của chúng (`gap_key`/`no_transcript_key`) không bao giờ được cập nhật lên `RETRY_SCHEDULED`. Khi worker retry lấy item ra check CAS trên key thực, nó sẽ thấy mismatch và skip.
   * Quan sát: `candidate_builder.py` định nghĩa regex `_GAP_KEY_RE` nhưng không dùng trong `build_candidate` để so khớp. Đồng thời không định nghĩa hay so khớp regex cho no-transcript.
   * Lập luận: Khi quét DB tìm candidate lỗi cần recovery, builder bỏ qua hoàn toàn các key chứa `:gap:` và `:no_transcript:`. Do đó, nếu các segment này bị lỗi hoặc treo, Recovery Worker sẽ không bao giờ phát hiện và xử lý.
   * Kết luận: **Mọi lỗi xảy ra ở các đoạn gap hoặc no-transcript segment (ví dụ lỗi TTS) sẽ không thể tự phục hồi bởi Recovery Worker và sẽ bị worker skip khi retry, dẫn đến treo job vĩnh viễn.**

3. **Từ Phát hiện 4 (ZSET Latency Bug)**:
   * Quan sát: `metrics.py:L112` gọi `zadd(key, {now: duration_ms})`.
   * Lập luận: Redis `ZADD` lưu trữ `member` làm key, `score` làm trọng số để sắp xếp. Ở đây, `now` (timestamp string) là member, `duration_ms` (latency float) là score. ZSET được sắp xếp tăng dần theo score (latency).
   * Quan sát: `metrics.py:L118` dọn dẹp bằng `zremrangebyrank(key, 0, count - 1001)`.
   * Lập luận: Rank 0 là rank có score nhỏ nhất. Lệnh này sẽ xóa các phần tử có score nhỏ nhất (tức các task chạy nhanh nhất) thay vì xóa các timestamp cũ nhất như comment code mô tả.
   * Kết luận: **Số liệu latency percentile (p50, p95, p99) bị sai lệch nghiêm trọng và bị thổi phồng giả tạo trên dashboard.**

---

## 3. GIỚI HẠN VÀ GIẢ ĐỊNH (CAVEATS)

* **Giả định**: Các phát hiện trên dựa trên phân tích tĩnh (static analysis) mã nguồn của thư mục `sever/core/` và các module liên đới. Các test case hiện tại của hệ thống có thể chưa bao phủ các kịch bản lỗi biên này (ví dụ: kiểm tra latency percentile bằng fake/mock Redis, hoặc chưa có test case tích hợp cho việc manual retry một job đã failed hoàn toàn).
* **Giới hạn**: Không thay đổi bất kỳ mã nguồn nào trên hệ thống do vai trò Read-only Explorer.

---

## 4. KẾT LUẬN (CONCLUSION)

Mã nguồn trong `sever/core/` đã thiết kế tốt các cơ chế CAS (Compare and Swap) sử dụng Lua script để hạn chế race condition ở mức độ cơ bản. Tuy nhiên, việc quản lý trạng thái vẫn tồn tại các lỗ hổng logic nghiêm trọng ở các tính năng phụ trợ quan trọng:
1. **Recovery**: Phục hồi lỗi bị hổng hoàn toàn ở phân đoạn gap và no_transcript.
2. **Intervention**: Cơ chế Manual Retry bị broken do bất nhất giữa việc cập nhật trạng thái stage và trạng thái job (bị chặn bởi transition matrix).
3. **Observability**: Hệ thống metrics latency bị sai về mặt toán học khi sử dụng cấu trúc dữ liệu Redis ZSET.

---

## 5. PHƯƠNG PHÁP XÁC MINH (VERIFICATION METHOD)

Để xác minh các phát hiện trên một cách độc lập:

### 1. Xác minh lỗi Manual Retry (Phát hiện 1)
* **Phương pháp**:
  1. Tạo một job giả lập và set status của nó thành `failed`.
  2. Gửi một POST request đến `/api/jobs/{job_id}/retry` với body chỉ định retry stage `download`.
  3. Kiểm tra log của download worker hoặc Redis database:
     * Check xem stage state có chuyển sang `RETRY_SCHEDULED` không (Có).
     * Check xem job status có bị đổi không (Không, vẫn là `failed`).
     * Check xem worker có log ra dòng skip item do job terminal không (Có, item bị drop lặng lẽ).

### 2. Xác minh lỗi Key Routing của Gap/No_transcript (Phát hiện 2 & 3)
* **Phương pháp**:
  1. Đọc file `sever/tests/test_stage_worker_base.py` và chạy bộ test liên quan:
     ```bash
     pytest sever/tests/test_stage_worker_base.py
     ```
  2. Tạo một test case giả lập một item queue có chứa `gap_index` bị lỗi và trigger hàm `_mark_stage_retry_scheduled`.
  3. Kiểm tra Redis key: verify xem key `job:*:chunk:*:gap:*` có bị cập nhật trạng thái `RETRY_SCHEDULED` không, hay là key `job:*:chunk:*:segment:*` bị tạo ra và cập nhật nhầm.

### 3. Xác minh lỗi ZSET Latency (Phát hiện 4)
* **Phương pháp**:
  1. Ghi nhận metrics latency liên tục với các giá trị khác nhau: ví dụ: `10ms`, `50ms`, `100ms`, `500ms`, `1000ms` (quá 1000 lần).
  2. Dùng Redis CLI hoặc code python để lấy toàn bộ ZSET của stage latency:
     ```bash
     redis-cli ZRANGE latency:translate 0 -1 WITHSCORES
     ```
  3. Kiểm tra xem các mẫu có latency nhỏ (chạy nhanh) có bị biến mất hoàn toàn sau khi ZSET bị trim hay không.
