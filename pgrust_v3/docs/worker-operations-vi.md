# Vận hành worker PgRust v3 trên một máy (0.1.43, schema 22)

Tài liệu mô tả mã nguồn và cấu hình mẫu `specialized-24`. Chưa xác nhận triển khai thực tế. Đường dẫn dưới đây tính từ `pgrust_v3/`. Các tệp SQL và Rust về PostgreSQL nằm trong `crates/control_plane/src/store/postgres/`.

**Thử nghiệm không đăng (skip-upload).** Dùng dữ liệu và kho tệp cô lập, tắt `autoreup-upload` và mọi công cụ đăng ngoài. Duyệt tệp cục bộ. Trong lab, controller từ chối tạo tác vụ `Publish`. Chỉ thử `dry-run` riêng khi cần kiểm tra luồng giao. Không dùng máy chủ TTS đang phục vụ để thử tải.

## Theo dõi một nguồn từ lúc nhận đến lúc duyệt

Ở bản Python, `../sever/workers/job_init_worker.py` kiểm tra đủ tệp cuối của từng ngôn ngữ khi khôi phục. `../sever/core/language_routing.py` đưa phần thiếu vào hàng đợi Redis theo ngôn ngữ, dùng `final_concat` cho vi và `final_concat:en` cho en. Bản v3 lưu tác vụ, phụ thuộc, phiên bản và quyền xử lý có thời hạn (lease) trong PostgreSQL. Hãy tra theo cả mã job và mã nhánh (`lane`), vì một ngôn ngữ có thể có nhiều bản dựng.

1. **Kiểm tra đầu vào.** Với `graph_v1` có `workflow_mode` và đi qua v2 hoặc có `source_id`, hệ thống lưu danh sách đích trong `intake_request.outputs`. Ngôn ngữ được chuẩn hóa, bỏ trùng, mặc định vi. Kênh thiếu ngôn ngữ nhận mục đầu tiên. Kênh không tồn tại hoặc khai báo ngôn ngữ ngoài danh sách sẽ bị từ chối. Ngôn ngữ chưa có kênh vẫn có một đầu ra riêng.
2. **Theo dõi phần dùng chung.** Nguồn cần tải đi qua `download`. Với tệp cục bộ, `job_init` đọc thông tin video và xác định các đoạn. Sau đó có thể chạy song song nhánh metadata và ảnh bìa, nhận diện watermark, cắt âm thanh và nhận dạng lời nói (STT). STT chạy theo đoạn nguồn. Khi cần tách giọng, các kênh có thể dùng chung kết quả `separate_audio`.
3. **Đối chiếu bản dịch và giọng.** Ví dụ A và B dùng vi, C dùng en. Với `tts_dubbed`, mỗi đoạn cần hai bản dịch. A và B dùng chung TTS nếu cùng giọng. Khác giọng thì có hai nhánh TTS tiếng Việt. `voice_id` chỉ định ở job được ưu tiên trước giọng kênh. `subtitle_translated` và `original_vocals` dùng bản dịch, còn `subtitle_only` dùng trực tiếp STT.
4. **Kiểm tra hình ảnh.** Cấu hình dựng lấy mặc định, áp dụng zoom theo nền tảng rồi ghi đè theo kênh. Zoom hợp lệ từ 1 đến 3, `final_speed` từ 0,5 đến 2. Các kênh kể cả khác tiếng dùng chung đoạn đã làm sạch khi trùng `remove_sub`, `remove_watermark`, `inpaint_engine` và `inpaint_regions`. Bỏ qua bước này nếu tắt cả hai tùy chọn xóa hoặc chọn `skip`.
5. **Duyệt từng đích.** Khi tạo job, A và B có thể dùng chung overlay nếu cùng tiếng, cùng nhánh và trạng thái làm sạch, cùng cấu hình hình ảnh sau khi bỏ `final_speed`. Khác tốc độ cuối hoặc giọng TTS có thể tạo hai nhánh ghép cuối dù vẫn chung overlay. Đổi zoom có thể tách cả overlay. Với loạt phim, kiểm tra thêm các tập tham gia. Mỗi kênh vẫn có bản ghi giao riêng. Kiểm tra đúng tệp, tiếng, đồng bộ lời, vùng xóa và ảnh bìa trước khi chuyển sang khâu đăng bên ngoài. `ready_local` có thể còn việc metadata, watermark hoặc ảnh bìa. `planned` chưa chứng minh đã đăng.

### Một nguồn trong cùng một job

Đối chiếu các kênh trong `intake_request.outputs`. Hai job cùng URL vẫn tải riêng, không có bộ đệm tải nguồn xuyên job.

| Công đoạn | Phạm vi dùng chung |
|---|---|
| Tải nếu cần, khởi tạo, watermark, metadata và ảnh bìa | Theo nguồn, chung mọi kênh và ngôn ngữ |
| Cắt âm thanh, STT | Theo đoạn nguồn |
| Dịch / TTS | Theo đoạn và tiếng đích. TTS còn phải trùng giọng hiệu lực |
| Làm sạch | Theo đoạn và cấu hình xóa, có thể khác tiếng |
| Overlay | Cùng tiếng, nhánh và trạng thái làm sạch, cấu hình hình ảnh trừ `final_speed` |
| Ghép cuối | Cùng tiếng, cấu hình dựng kể cả tốc độ, cách làm sạch và tách giọng, cùng nhánh TTS nếu lồng tiếng. Mỗi kênh vẫn có bản giao riêng |

Với loạt mới, các đích tương đương trong từng tập cũng có thể chung nhánh. `series.rs::series_sharing_tx` kiểm tra kế hoạch cũ. Nếu tập tham gia từng tách các đích đáng lẽ gộp được, hệ thống giữ cách tách khi lập kế hoạch mới. Tập đã loại không ép các tập còn lại tách nhánh. Tra `intake_request.outputs` từng tập để xác định kênh dùng chung.

Nếu thêm, loại, đổi thứ tự tập, rollback tập trước, đổi đường dẫn hoặc nội dung tệp trong lúc ghép, hệ thống có thể từ chối kết quả cũ. Chờ các tập liên quan hoàn tất rồi kiểm tra lại bản tổng hợp, nhóm kênh, tiếng đích và từng bản giao. Xem `crates/control_plane/tests/support/series_reuse_qa.rs`, [làm sạch video](video-cleaning-vi.md) và [so sánh âm thanh](audio-comparison-vi.md).

**Khi khởi động lại**, đối chiếu job cũ trước khi tạo mới. Ca kiểm thử `crates/control_plane/tests/support/reuse_qa.rs` giữ ba đích với hai tệp cuối đã xác minh, không cấp lại overlay hoặc ghép cuối sau khi mở lại. Lease hết hạn trước khi ghi nhận kết quả vẫn có thể khiến chạy lại, kể cả gọi nhà cung cấp lần nữa. Job khác cùng URL có thể lặp cả xử lý nguồn lẫn dựng phim. Không dựa vào bộ nhớ đệm xuyên job.

Đối chiếu `graph.rs`, `leases.rs::resolve_render_config_for_channel` và `crates/control_plane/src/store/local_graph.rs` (`plan_outputs`, `share_render_lanes`, `retain_producers`).

## Vì sao job sau chạy trước?

Cả hai đời worker đều tự lấy việc. Python lấy từ hàng Redis theo công đoạn và ngôn ngữ. Trong v3, manager quản lý số tiến trình. Mỗi worker media hỏi controller lấy một lease, xử lý xong mới hỏi tiếp. Nhiều worker có thể cùng xử lý các đoạn của A hoặc xen kẽ A và B.

**Playlist.** `compat_sources.rs::compat_source_reorder_pg` chỉ cập nhật `discovery_items.payload.order_index`. Kéo B lên trước A không đổi `enqueue_seq` của job đã tạo. Kiểm tra riêng thứ tự đăng bên ngoài.

PostgreSQL chọn việc đủ điều kiện theo `enqueue_seq` tăng dần, rồi điểm giảm dần, sau đó `run_after`, thời điểm tạo và ID. Điểm có xét công đoạn, tuổi tác vụ, tiến độ, số lease và `priority_boost`. Tăng điểm không đẩy video mới vượt video cũ đủ điều kiện. Worker dịch có thể nhận video B trong khi A đang ghép. FIFO không đảm bảo thứ tự hoàn thành.

Nếu đầu hàng bị tạm dừng, đang rút việc (drain), chưa đến hạn, thiếu phụ thuộc, sai hồ sơ STT hoặc sai công đoạn, worker có thể lấy việc sau. Khi gặp khóa hoặc điều kiện thay đổi, vòng cấp việc tiếp tục tìm ứng viên chưa xét. Phim ngắn cùng loạt còn chặn ghép đồng thời trên cùng nhánh. Nếu hết suất mở job, bỏ qua đầu hàng cũng không tạo thêm suất.

| Biến cấu hình | Mặc định | Tác động |
|---|---:|---|
| `PGRUST_MAX_ACTIVE_JOBS` | 16 | Giới hạn job hoạt động, gồm cả job chờ thử lại hoặc gián đoạn. Job tạm dừng hoặc drain còn giữ suất khi còn lease. Sau khi nhả hết, cần được cấp suất lại. |
| `PGRUST_MAX_PENDING_TTS_TASKS` | 500 | Từ ngưỡng này, chặn khởi tạo, tải và dịch cấp việc cho TTS. |
| `PGRUST_TTS_RESUME_WATERMARK` | 350 | Khi đã chặn, chỉ mở lại khi hàng TTS xuống dưới 350. |
| `PGRUST_MAX_PENDING_OVERLAY_CHUNKS` | 200 | Tính chung clean và overlay. Khi đầy, chặn khởi tạo, tải, TTS, STT của subtitle_only và dịch của subtitle_translated hoặc original_vocals. |

Các ngưỡng hàng đợi đếm việc đủ điều kiện, không phải mọi dòng pending. Xem `GET /api/scheduler/status`, so sánh `active_jobs`, `tts_throttled`, `overlay_full`, `low_disk`, hàng đợi và suất tài nguyên. Nếu overlay đầy, kiểm tra clean và tốc độ dựng trước khi tăng dịch. Nếu TTS đầy, kiểm tra giới hạn nhà cung cấp trước khi tăng số cuộc gọi. Nguồn đối chiếu gồm `sql.rs`, `leases.rs::claim_tasks_pg` và `crates/domain/src/backpressure.rs`.

## Cấu hình 24 + 1 và giới hạn tài nguyên

Mẫu `specialized-24` có 24 tiến trình media ban đầu, cộng một Discovery độc lập để phát hiện nguồn. Mỗi nhóm media có mức tối thiểu 0. Tổng các trần là 46 media, cộng Discovery là 47. Đây là giới hạn cấu hình, không đảm bảo máy đủ tải. Mặc định khi không chọn mẫu chuyên biệt là nhóm mixed và download với cơ chế bổ sung clean của manager.

| Nhóm | Ban đầu | Tối đa | Việc cần theo dõi |
|---|---:|---:|---|
| job_init | 1 | 2 | Khởi tạo và metadata dùng chung nhóm |
| download | 2 | 4 | Tải nguồn, băng thông và đĩa |
| watermark | 2 | 4 | Xác định vùng cần xử lý |
| audio_chunk | 2 | 4 | Cắt âm thanh theo đoạn |
| stt | 2 | 4 | Nhận dạng lời nói |
| translate | 6 | 12 | Dịch theo tiếng đích |
| tts | 3 | 6 | Tổng hợp giọng qua nhà cung cấp |
| clean_chunk | 1 | 1 | Xóa chữ và watermark |
| separate_audio | 1 | 1 | Tách âm thanh bằng TIGER |
| overlay_chunk | 2 | 4 | Dựng hình và phụ đề từng đoạn |
| final_concat | 1 | 2 | Ghép các đoạn và hoàn tất âm thanh |
| thumbnail | 1 | 2 | Tạo ảnh bìa |

Mẫu yêu cầu `PGRUST_AUTOSCALE=0` và `PGRUST_POOLS` trống. Chỉ áp dụng trên một máy. Tự co giãn cho mẫu này và triển khai nhiều máy để sau. Publish nằm ngoài nhóm.

Mẫu dùng CPU cho STT và LaMa, libx264 cho video, GPU số 0 cho TIGER. Kiểm tra chương trình và mô hình tương ứng trước khi bật. Các worker phải thấy cùng thứ tự GPU, cùng thư mục khóa có quyền ghi. Bộ kiểm tra GPU cần đọc được thông số, lấy được khóa theo UUID và thấy ít nhất 6.144 MiB trống (2.048 + 4.096 dự phòng). Khóa không ngăn máy chủ TTS bên ngoài cấp phát VRAM trên cùng GPU. Dự phòng là ngưỡng kiểm tra khi nhận việc. TTS ngoài vẫn có thể cấp phát thêm VRAM sau đó.

Nếu chạy TIGER trên CPU Linux, làm theo [hướng dẫn cài đặt](../deploy/specialized-24.md). Đặt `PGRUST_SEP_DEVICE=cpu`, dùng `tiger-onnx` và đường dẫn tuyệt đối đến `sep_tiger.py`. Chạy `chmod +x` cho tệp đã cài và kiểm tra quyền thực thi bằng tài khoản worker. Các lần chạy dùng chung `pgrust-tiger-cpu.lock` loại trừ nhau. Nếu khóa bận, chương trình báo lỗi ngay. Cần ít nhất 10 GiB RAM khả dụng, kể cả trong giới hạn cgroup.

- Khóa bận hoặc thiếu RAM trả mã 75. Chỉ khi TIGER chạy CPU trả đúng 75 và stderr sau khi bỏ khoảng trắng là `PGRUST_TIGER_CPU_BUSY`, worker mới báo `tiger_cpu_busy`. Controller hẹn lại sau 30 giây như `gpu_busy`, không tăng bộ đếm lỗi.
- Không xác định được RAM hoặc không mở được khóa thì bộ kiểm tra dừng với mã 78. Kiểm tra cgroup, đường dẫn và quyền trước khi chạy lại. Cặp preset và chương trình CPU không khớp có thể bị từ chối với `sep_unconfigured`. Không tự chuyển sang GPU.

### Điều chỉnh thủ công

Chọn đúng máy và vai trò. Ví dụ, tăng `translate` từ 6 lên 7 nếu hàng dịch tích lại, nhà cung cấp còn hạn mức và TTS chưa nghẽn. Giữ các nhóm khác ở mức ban đầu thì mục tiêu thành 25 media + 1 Discovery. Trần 46 + 1 không tăng giới hạn mặc định 16 job hoạt động. Xem `worker counts` trong nhật ký manager. `desired` là mục tiêu, `active` gồm cả tiến trình vừa khởi động, `draining` đang chờ thoát. Khi drain toàn hệ thống, mục tiêu có thể là null và manager hoãn điều chỉnh. Tăng lại số lượng không hủy tín hiệu dừng đã gửi.

### Bảo vệ máy chủ TTS dùng chung GPU

Giữ `PGRUST_GPU_GUARD=1`, `PGRUST_GPU_MIN_FREE_MB=2048`, `PGRUST_GPU_RESERVE_MB=4096` và `PGRUST_GPU_LOCK_DIR=/var/lib/autoreup-worker` theo [mẫu một máy](../deploy/specialized-24.md). Dùng cùng ánh xạ `CUDA_VISIBLE_DEVICES` và `CUDA_DEVICE_ORDER=PCI_BUS_ID`. Kiểm tra `PGRUST_SEP_BIN` và `PGRUST_SEP_MODEL` trước khi tách giọng. Chỉ bật `PGRUST_STT_PROVIDER=cuda` hoặc `PGRUST_LAMA_GPU=1` khi đã kiểm tra thư viện và VRAM còn dư ở tải đỉnh. Nếu chưa biết tải đỉnh, giữ STT và LaMa trên CPU, giảm hoặc rút nhóm dùng GPU. Không dừng máy chủ TTS để giải phóng bộ nhớ.

Mẫu `specialized-24` đặt `PGRUST_TTS_MAX_IN_FLIGHT=1` mỗi tiến trình và mặc định `PGRUST_TTS_SHARED_MAX_IN_FLIGHT=1` cho cả nhóm trên máy. Tăng từ 3 lên 6 worker vẫn chỉ cho một yêu cầu qua cùng thư mục khóa tại một thời điểm. Chỉ nâng giới hạn chung (1–6) sau khi đo tải. Tính riêng các ứng dụng không dùng khóa này.

Dùng chung `PGRUST_TTS_SHARED_LOCK_DIR` (mặc định `PGRUST_GPU_LOCK_DIR/tts`, thường là `/var/lib/autoreup-worker/tts`), cùng tài khoản và cùng giới hạn. Thư mục cục bộ tuyệt đối phải thuộc worker, quyền `0700`. `--check` có thể tạo thư mục cuối nếu đã có thư mục cha. Rút việc và dừng mọi tiến trình tham gia trước khi đổi cấu hình. Không xóa khóa đang dùng hoặc đặt trên ổ mạng.

Cache đĩa mặc định tắt. Chỉ đặt `PGRUST_TTS_CACHE_DIR` ở thư mục riêng được phép lưu giọng ngoài vùng đồng bộ. Âm thanh lưu không mã hóa và không tự hết hạn theo thời gian. Khi thay mô hình hoặc giọng tại chỗ, rút việc và dừng các worker dùng chung cache, đổi `PGRUST_TTS_MODEL_REVISION` và xử lý thư mục `tts-v1` theo hướng dẫn của mẫu. Các yêu cầu trùng vẫn có thể gọi đồng thời khi cache chưa có dữ liệu.

Chưa chuyển sang production. Trên một máy dùng chung GPU với máy chủ TTS khác, chỉ chạy một manager và điều chỉnh thủ công, không tự co giãn. Manager chờ tiến trình cũ thoát trước khi dùng lại vị trí cùng node, vai trò và số thứ tự. Khi drain toàn hệ thống, manager vẫn ghi nhận tiến trình thoát nhưng hoãn thay thế và đổi số lượng đến lần đọc thành công sau khi mở lại.

Trong `slots` của scheduler, xem từng `node_id`, `device_id` và `slot_kind`. Trừ cả `busy` và `quarantined` khỏi `total` khi ước tính số suất trống. Có suất chưa đảm bảo đủ VRAM. Worker đo lại GPU sau khi lấy khóa. Nếu GPU bị chặn, công đoạn CPU vẫn có thể nhận việc.

### Discovery và hàng đợi theo hồ sơ

Đọc `discovery` riêng trong `GET /api/scheduler/status`. Dịch vụ `autoreup-discovery` chạy độc lập với nhóm media. Trên Linux, controller và Discovery dùng chung `/var/lib/autoreup-controller/discovery-status.json`. Xem `heartbeat_age_sec`, `last_success_at_ms`, `scanned` và `jobs_created`. Vòng quét gần nhất thành công hiện `fresh`, có lỗi hiện `error`. `stale` báo tín hiệu quá hạn, `stopped` báo tiến trình đã mất hoặc đổi danh tính. Với `unknown`, kiểm tra dịch vụ, quyền đọc tệp và /proc rồi đợi vòng quét đầu tiên.

Trong `profile_backlog`, xem `eligible_count` và `oldest_due_age_sec` theo cặp `stage` và `stt_profile` trên toàn hệ thống. Chỉ xét worker online có công đoạn đó.

- Với hồ sơ cụ thể, `matching_online` cần báo cáo còn hạn, có công đoạn trong `configured_stages`, có danh sách `admitted_stages` và khớp chính xác hồ sơ. `matching_admitted` còn yêu cầu công đoạn nằm trong danh sách được nhận. Worker này có thể đang bận.
- `unknown_profile` đếm trường hợp thiếu báo cáo hợp lệ hoặc thiếu tên hồ sơ khi cần. Hồ sơ đã biết nhưng khác không thuộc nhóm chưa rõ. Với job cũ có `stt_profile=null`, mọi worker online đúng công đoạn đều khớp, kể cả khi thiếu báo cáo. Hai số có thể chồng lấn.
- Nếu không có worker khớp, kiểm tra báo cáo và hồ sơ trước khi tăng số lượng. Nếu có worker khớp nhưng không nhận được việc, xem `reasons` và giới hạn tài nguyên.

Tuổi heartbeat của Discovery tính từ lần báo tiến độ gần nhất, nếu chưa có thì tính từ lần kết thúc vòng quét hoặc lúc khởi động. Khi tiến trình còn sống, ngưỡng `stale` bằng chu kỳ thăm dò (tối đa 24 giờ) cộng 330 giây. Heartbeat mới chưa chứng minh vòng quét đã thành công.

### Đọc tín hiệu worker

Trong **Cài đặt**, xem Heartbeat và Leases trên thẻ worker. Active tasks hiển thị Stage, Task và Job (5 mục mỗi trang). Nếu còn lease nhưng thiếu `assignments`, kiểm tra sự kiện của job. Dòng Job/Stage dự phòng có thể chỉ phản ánh một phần công việc.

Trong **Bảo trì**, số worker trực tuyến đang bận theo công đoạn dựa trên phân công thực tế. Nếu số lease vượt số phân công hiển thị, chỉ suy ra công đoạn khi worker hỗ trợ đúng một công đoạn. Với worker đa nhiệm, phần thiếu chưa rõ thuộc công đoạn nào.

Đọc riêng các số **Được nhận việc**, **Bị chặn**, **Chưa rõ**. Worker bận vẫn có thể được phép nhận việc. Thiếu báo cáo, mốc thời gian không hợp lệ hoặc thiếu công đoạn trong cấu hình thì chưa rõ. Nếu có việc sẵn sàng nhưng chưa có worker được phép nhận, kiểm tra phạm vi máy, hồ sơ STT và lý do chặn trước khi tăng số lượng.

Mở **Tín hiệu worker** trên máy đã chọn, đối chiếu với `workers` trong `GET /api/scheduler/status`. PostgreSQL xét riêng hai mốc dưới 90 giây. `last_seen_ms` cho biết lần liên lạc gần nhất. `admission.observed_at_ms` cho biết lần báo khả năng nhận việc. Khi báo cáo hết hạn, backend trả `unknown`. Giao diện còn loại mốc vượt đồng hồ trình duyệt hơn 5 giây. Nếu tải lỗi, đợi dữ liệu mới và kiểm tra đồng hồ trước khi đổi số worker.

| Dấu hiệu | Cách xử lý |
|---|---|
| Vừa khởi động, chưa có dòng hoặc Chưa rõ | Kiểm tra tiến trình và kết nối, đợi báo cáo đầu tiên. Worker cũ có thể thiếu báo cáo. |
| Tín hiệu mới, Chưa rõ, vẫn giữ lease | Việc dài có thể tiếp tục gia hạn dù báo cáo nhận việc đã cũ. Xem sự kiện và tiến độ trước khi can thiệp. |
| `ready` | Có lease hiện Đang bận, không có lease hiện Sẵn sàng. Kiểm tra hàng đủ điều kiện nếu máy rảnh. |
| `partial`, Nhận một phần | So `configured_stages` với `admitted_stages`. Xem `reasons` của công đoạn bị thiếu. Các công đoạn còn lại vẫn có thể chạy. |
| `blocked` | Không nhận việc mới. Với khóa, GPU bận, thiếu VRAM, tải cao, nhiệt độ cao hoặc `retry_backoff`, chờ và theo dõi. Với `gpu_config`, `gpu_inventory`, `gpu_probe` hoặc `gpu_unavailable`, kiểm tra cấu hình, thiết bị, trình điều khiển và quyền đọc. |

Đối chiếu `migrations/0021_worker_admission.sql`, `crates/media/src/bin/runtime/admission.rs` và `../fontend_v3/src/pages/Settings/workerStatus.ts`. Khi vòng lấy việc hoạt động, báo cáo không đổi thường cách nhau ít nhất 15 giây, khi đổi trạng thái có thể báo sau 1 giây. Lỗi đăng ký có thể kéo dài thời gian chờ. Khi rảnh, worker kiểm tra điều kiện nhận việc trong vòng lấy lease. Khi bận, worker gửi lại ảnh chụp trạng thái trước đó, không đo lại tài nguyên mỗi lần gửi. Báo cáo mới không đảm bảo GPU còn trống. Dùng heartbeat của lease để kiểm tra quyền xử lý.

## Kiểm tra, rút việc và khôi phục

### Thứ tự nâng cấp PostgreSQL

1. Diễn tập trên bản sao cô lập. Ngừng đầu vào và dừng Discovery riêng. Gửi `POST /agent/drain` với `drain=true`, `reason` và `idempotency_key`. Bỏ `job_id` để áp dụng toàn hệ thống, chỉ định mã để rút riêng một job. Drain chặn cấp lease media mới. Giữ controller và kho tệp hoạt động đến khi hết lease.
2. Dừng mọi dịch vụ ứng dụng, giữ DB hoạt động. Theo [lệnh sao lưu và nâng cấp](../deploy/README.md#target-database-maintenance-only), sao lưu DB và toàn bộ kho tệp cùng thời điểm, giữ cấu hình và chương trình cũ. Phục hồi thử vào DB trống cô lập, đối chiếu số bản ghi, kích thước và SHA-256 trước khi nâng. Một người thực hiện, mỗi tệp một giao dịch. Từ schema 20 (`mode=upgrade20`), chạy `0021_worker_admission.sql`, xác nhận 21 rồi chạy `0022_series_archive_repair.sql`. Từ 21 (`mode=upgrade21`), chỉ chạy 0022. Nếu lỗi sau khi 0021 đã commit, kiểm tra lại phiên bản và nguyên nhân trước khi tiếp tục từ 21. Xác nhận `v_pgrust_schema_version` trả 22, kiểm tra cả hai bảng mới dù tắt sửa bản ghép. Controller không tự nâng schema.
3. Khởi động controller mới trước, kiểm tra `GET /api/v2/system/status` và cờ `draining` trong scheduler rồi chạy manager mới. Dùng chung `PGRUST_NODE_BOOT_ID` theo UUID lần khởi động máy trong `/proc/sys/kernel/random/boot_id`. Mỗi tiến trình media tự tạo `worker_boot_id` riêng. Đổi UUID máy có thể làm hết hạn lease của cả máy. Node đã có định danh khởi động sẽ từ chối worker cũ thiếu định danh. Không trộn hai kiểu trên cùng node.
4. Kiểm tra cấu hình và mức ghi đè, mở lại cùng phạm vi với `drain=false` và khóa yêu cầu mới. Kiểm tra worker và lease sau khi manager điều chỉnh rồi mới mở lại Discovery và đầu vào. Nếu nâng cấp lỗi, giữ ứng dụng dừng. Khi hoàn nguyên, khôi phục đồng bộ chương trình, dữ liệu và tệp kết quả.

### Thao tác thường ngày

Dịch và TTS coi HTTP 402 và 429 là lỗi hạn mức. HTTP 503 chỉ thuộc nhóm này khi có `Retry-After` hợp lệ (số giây, kể cả thập phân, hoặc ngày giờ HTTP). Nếu thiếu hoặc sai, 503 là lỗi tạm thời. Khi phải hẹn lại tác vụ dịch, worker lấy thời gian chờ còn lại dài nhất trong các mức dịch (tier) còn bị giới hạn có chỉ dẫn hợp lệ. Nếu không có chỉ dẫn, controller mặc định chờ 5 giây cho lỗi hạn mức.

1. **Trước khi chuyển mẫu**, lưu cấu hình cũ, kiểm tra cả hai unit đọc `/etc/autoreup/worker-pools.env` sau cùng và khớp `PGRUST_NODE_ID`. Chạy `python3 deploy/worker_manager.py --check` bằng tài khoản worker với cấu hình đã nạp. Lệnh kiểm tra cấu hình và có thể tạo thư mục khóa TTS. Đối chiếu `pool_profile`, `pool_node_id`, `pool_bounds`, `pool_stages` và `autoscale` với số worker thực. Sai cấu hình có thể khiến manager ngừng điều chỉnh.
2. **Phân biệt còn kết nối và đang làm việc.** Khi làm việc, worker gửi heartbeat gia hạn lease mỗi 5 giây. Kiểm tra `active_leases` và sự kiện `GET /v1/jobs/{job_id}/events` cùng với `last_seen_at`. Đăng ký mới không chứng minh tác vụ đang tiến triển. Nếu mất lease, kiểm tra lần chạy hết hạn và lần cấp mới. Kết quả từ lease cũ có thể bị từ chối.
3. **Rút việc có kiểm soát.** Dùng `POST /v1/jobs/pause` cho một job hoặc `POST /agent/drain` để ngừng cấp việc theo phạm vi cần bảo trì. Với một nhóm, dùng `PUT /api/scheduler/scale` gồm `stage`, `node_id`, `desired`. Giá trị 0 yêu cầu dừng nhận việc qua SIGTERM. Đợi lease kết thúc và kiểm tra số tiến trình thực. Manager kiểm tra mỗi 15 giây. Giá trị -1 xóa ghi đè trên máy, trở về mức toàn cục rồi mới đến mức ban đầu. Kiểm tra cả hai mức trước khi mở lại.
4. **Đổi hoặc hoàn nguyên mẫu.** Sau khi rút hết việc, áp dụng tệp chung hoặc phục hồi cấu hình trước đó, bỏ tệp chung nếu trước đây không dùng. Nạp lại systemd khi đổi unit, khởi động lại controller trước rồi đến worker. Các ghi đè của mỗi mẫu được lưu riêng. Đối chiếu trạng thái, gỡ drain và theo dõi lần nhận việc đầu tiên.
5. **Phân loại lỗi.** Thiếu suất NVENC chờ 1 giây, GPU hết bộ nhớ chờ 0,5 giây, cả hai không tăng bộ đếm. Lỗi tạm thời, đầu ra không hợp lệ và lease hết hạn chờ lần lượt 2, 4, 8, 16 giây. Giới hạn tốc độ dùng `retry_after_ms` trong khoảng 1–300 giây, mặc định 5 giây. Hai nhóm có đếm này chuyển sang `dead_letter` khi bộ đếm đạt 5. Lỗi vĩnh viễn hoặc đầu vào sai chuyển thẳng sang `failed`.
6. **Thử lại có chọn lọc.** Xem `GET /api/v2/maintenance`. Với pending, kiểm tra `run_after` và chờ đến hạn. Với failed hoặc dead_letter, sửa nguyên nhân rồi chỉ khi `can_retry=true` mới gửi `POST /api/v2/maintenance/retry` gồm `task_id`, `revision` vừa đọc và `delay_seconds` từ 0 đến 604800. Thao tác này không đặt lại bộ đếm. Nếu xung đột, đọc lại. Nếu còn `remaining_blockers`, xử lý từng lỗi còn lại theo `blocked_reason`. Hẹn lại một tác vụ chưa chắc đã mở lại job.
7. **Làm lại kết quả đã hoàn tất.** Kiểm tra `GET /api/v2/jobs/{job_id}/audit` và các đích dùng chung trước khi dùng `POST /agent/rollback` với `job_id`, `stage`, `language` theo mã nhánh, `reason` và `idempotency_key`. Trong ca A/B/C ở trên, làm lại final_concat của nhánh vi chung hủy cả hai bản giao dự kiến A và B, giữ C. Kiểm tra lại các bản giao sau khi dựng xong.

Nếu A và B có hai `lane` cuối nhưng cùng `overlay_lane`, rollback `overlay_chunk` qua một trong hai nhánh sẽ tìm nhánh tạo overlay và làm mất hiệu lực cả hai kết quả cuối phụ thuộc. Rollback `final_concat` chỉ tác động nhánh cuối đã chọn và các đích dùng chung nhánh đó, giữ overlay và nhánh cuối khác. Đọc mã nhánh đã lưu trước khi chọn `language`.

Đối chiếu `deploy/specialized-24.md`, `deploy/worker_manager.py`, `crates/media/src/bin/runtime/{mod,gpu_guard}.rs`, `crates/control_plane/src/http/{mod,maintenance}.rs` và `completion.rs`, `reaper.rs`, `maintenance.rs` trong thư mục PostgreSQL.

Với `dead_letter` do `RateLimit` ở lần chạy hiện tại, thử lại thủ công không thể rút ngắn hạn chờ. Kể cả khi yêu cầu 0 giây, hãy so `requested_delay_seconds` với `delay_seconds` thực tế và xem `run_after`.

Với `pending`, đọc `wait_kind`. Giá trị `capacity` báo chờ tài nguyên (`NvencCapacity`, `GpuOom`), `retry` báo chờ thử lại. `delay_elapsed=true` chỉ cho biết đã đến hạn. Kiểm tra thêm drain, phụ thuộc, hạn mức job và công đoạn được nhận. Không gửi retry thủ công cho việc đang chờ.

### Thử lại metadata hoặc ảnh bìa

Với job `graph_v1` đã `ready_local`, dùng **Bảo trì** để thử lại trực tiếp tác vụ lỗi khi `can_retry=true`. Nếu cần tạo lại kết quả, gọi `POST /agent/rollback` với `job_id`, `stage`, `reason` và `idempotency_key`, bỏ `language`. Chọn `thumbnail` để giữ metadata hoặc `metadata` để làm lại cả hai theo thứ tự. Các tệp ghép cuối và trạng thái `ready_local` được giữ nguyên.

Kiểm tra mọi bản giao của job. Chỉ tiếp tục nếu từng bản ở `planned`, `blocked` hoặc `cancelled` và đều không có `external_id`. Kể cả bản đã hủy có mã ngoài cũng chặn thao tác. Khi gặp 409, đọc lại trạng thái và lịch sử giao trước khi thử tiếp. Xem [ca kiểm thử bảo vệ bản giao](../crates/control_plane/tests/support/metadata_maintenance.rs).

### Khi nút thử lại bị khóa

Trong **Bảo trì**, hàng đợi và lỗi có thể thuộc mọi máy. Xác nhận đúng job, nhánh và tác vụ, chọn độ trễ rồi gửi một lần. Làm mới sau khi gửi, kiểm tra `scheduled`, `run_after` và `job_state`. Khi toàn hệ thống đang drain, việc đã hẹn phải chờ mở lại. Heartbeat chỉ gia hạn lease đang giữ, không thay cho thao tác thử lại.

| `blocked_reason` | Việc cần làm |
|---|---|
| `already_scheduled` | Xem lịch hiện tại, không gửi lại. |
| `review_delivery` | Đối chiếu đầu ra, việc phía sau và lịch sử giao hoặc đăng để tránh đăng trùng. |
| `job_closed` | Xem trạng thái kết thúc và loại job, chuyển người phụ trách khôi phục nếu cần. |
| `resume_job_first` | Gỡ tạm dừng hoặc drain của job khi đã an toàn rồi tải lại. |
| `check_leases` | Kiểm tra lease còn giữ, đợi hoàn tất hoặc thu hồi theo hạn. |
| `output_exists` | Kiểm tra tệp và kết quả đã ghi, xem xét rollback nếu cần dựng lại. |
| `duplicate_task` | Đối chiếu bản trùng và phiên bản hiện hành, tránh tạo thêm việc. |
| `check_dependencies` | Kiểm tra và xử lý tác vụ tiền đề trước. |
| `repair_or_rollback_upstream_artifacts` | Khôi phục đúng tệp nguồn hoặc rollback công đoạn tạo tệp, kiểm tra các nhánh dùng chung. |
| `retry_remaining_failures` | Đọc lại các lỗi còn chặn job, xử lý từng tác vụ đủ điều kiện. |

### Khôi phục tệp và bản ghép loạt phim

Kiểm tra `.pgrust-volume-id` khớp `PGRUST_ARTIFACT_VOLUME_ID` trước khi chạy Doctor. Sai ổ thì dừng và gắn lại đúng ổ. Doctor ở chế độ báo cáo chỉ đọc. Khi khởi động hoặc yêu cầu sửa, hệ thống có thể xếp lại một công đoạn nếu xác minh được một mất mát riêng lẻ. Nhiều tệp mất, nguồn thay đổi, thiếu bản tải, đang drain, tạm dừng, còn lease hoặc chưa rõ kết quả đăng cần xử lý thủ công. Khôi phục từ bản sao đã xác minh, đối chiếu lịch sử đăng rồi kiểm tra lại theo [quy trình khôi phục](runbooks/operations.md#verified-artifact-recovery). Không dựa vào URL để tự tải lại.

Mặc định tắt sửa bản ghép nền. Chỉ đặt `PGRUST_SERIES_ARCHIVE_REPAIR=1` trên controller PostgreSQL khi ổ đã xác minh và tài khoản dịch vụ chạy được `ffmpeg`, `ffprobe` (có thể đặt `FFMPEG_BIN`, `FFPROBE_BIN` tuyệt đối). Kiểm tra nhật ký khi khởi động. Tắt bằng cách bỏ biến và khởi động lại controller trong kỳ bảo trì. Dừng controller trước khi sao lưu vì drain worker không thay thế việc dừng ghi nền.

Tác vụ rà `short_film` theo loạt và nhánh, dùng các tệp cuối hiện có. Kiểm tra tập thiếu hoặc trùng, cấu hình, luồng media và lease ghép cuối nếu chưa có bản ghép. Giới hạn 4.096 tập và tổng đầu vào 8 GiB. Dự trù dung lượng cho bản sao đầu vào và `series-repairs/<lease>/full.mp4`. Dù ghép bằng sao chép luồng, việc đọc, băm, dò và giải mã kiểm tra toàn bộ video vẫn tốn CPU và I/O. Theo dõi `last_result`, `due_at` trong `series_archive_repairs`. Tác vụ không dựng lại tập bị mất, không thay cho sao lưu và không đăng video.

## Kết quả mô phỏng ngoại tuyến

`experiments/paired_shadow/{README.md,legacy.txt,rust.txt}` ghi 60 nguồn cục bộ và một lượt nhập trùng, mỗi nguồn một đoạn, 80 đầu ra theo tiếng. Mỗi tác vụ tốn một nhịp giả lập. Overlay đóng từ nhịp 11 đến hết 16.

| Nhánh | Lượt nhận | Số nhịp | Nhịp có nhiều job và nhiều công đoạn |
|---|---:|---:|---:|
| Python với FakeRedis | 580 | 120 | 90 |
| Rust với PostgreSQL, giới hạn 1 job | 640 | 415 | 0 |
| Rust với PostgreSQL, giới hạn 16 job | 640 | 126 | 121 |

Rust có thêm 60 tác vụ ảnh bìa. Thử nghiệm không dùng tải nguồn, làm sạch hay tách âm thanh. Python chỉ chạy một số đường xử lý hàng đợi, Rust dùng kết quả giả lập. Các số này cho thấy khả năng chạy xen kẽ trong kịch bản thử. Chưa đo thời gian xử lý video thật, chất lượng, thông lượng hay độ an toàn khi chạy chung GPU với TTS.

Trong [mô phỏng Python riêng](../experiments/legacy_shadow/README.md), 100 lượt đăng đầu đều bị tập v001 chặn dù có lúc 24 lượt nhận việc chồng nhau. Sau khi mô phỏng v001 vào hàng đăng, v101 vẫn bị v002 chặn. Kịch bản tự cho thử lại theo thứ tự, không thực hiện đăng. Đây là kiểm tra điều kiện đăng của bản cũ, không chứng minh thứ tự hoàn thành của v3.

Xem [đối chiếu hai phiên bản](../experiments/paired_shadow/README.md) và [kịch bản chạy worker](../experiments/running_workers/README.md). Kịch bản sau kiểm tra lease, tiến trình giải mã, heartbeat và rút việc khi đang bận. Trước khi tăng tải thật, cần đo riêng độ trễ từng công đoạn, đỉnh VRAM khi dùng chung TTS và thời gian rút hết lease trên máy đích.
