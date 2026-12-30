# AutoReup V2 0.1.47

- Thêm [hướng dẫn vận hành hàng đợi đăng video](deploy/EXTERNAL_UPLOAD_RUNTIME.md) với gateway nội bộ và tiến trình xử lý riêng cho V2. Giữ nguyên hàng đợi cũ.
- Bổ sung kiểm tra quyền khi duyệt đăng thủ công. Worker có chế độ chỉ nhận tác vụ đã được người vận hành duyệt.

# AutoReup V2 0.1.46

- Cung cấp đường khởi chạy FunASR rõ ràng trong [hướng dẫn FunASR](deploy/FUNASR.md), với cấu hình worker riêng và warm service STT trên cổng 18181. Service chỉ sẵn sàng sau khi nạp model và xác nhận engine, model, thiết lập cùng thư mục artifact khớp cấu hình. Backend sai hoặc thiếu model gây lỗi rõ ràng, không tự chuyển engine hay tải model.
- Giữ VAD, punctuation, sentence timestamp và cấu hình phân đoạn của FunASR. Warm service vẫn dùng Python và các model bên ngoài gói phát hành, với một model process và concurrency inference bằng 1. TTS hiện hữu giữ nguyên.
- Thêm hai profile pool cố định, chỉ bật khi chọn tường minh. Profile 5 slot gồm cpu=1, stt=1, render_group=1, clean=1 và download=1. Profile 6 slot giữ clean=2 và cần ít nhất hai thiết bị LaMa hợp lệ đã được cấu hình trên host. Không tự mở rộng danh sách thiết bị hoặc đổi ordinal GPU.
- Role render_group gồm watermark, overlay_chunk và final_concat, tách khỏi STT. Profile 5 slot dành cho thử nghiệm cô lập. Giảm clean từ 2 xuống 1 chưa chứng minh tăng throughput. Giữ nguyên pool mặc định và capacity production.
- Tối ưu đường LaMa fused GPU để giảm thời gian xử lý. Inference trên đường này vẫn chạy bằng Python, cần runtime và model ngoài gói. Không coi đây là chuyển toàn bộ AI sang Rust.
- Không tự khởi động dịch vụ mới hoặc chuyển production sang profile mới. Môi trường live và TTS không thay đổi trong đợt chuẩn bị release này.

Metadata được đồng bộ lên 0.1.46. Việc build, xác minh gói phân phối và sao chép release cần có biên nhận riêng trước khi xác nhận bàn giao.

# AutoReup V2 0.1.43

- Chọn specialized-24 trên một máy, dùng một manager và điều chỉnh thủ công với PGRUST_AUTOSCALE=0. Ban đầu có 24 worker xử lý nội dung và một Discovery riêng. Giữ dịch vụ đăng tải tắt.
- Giữ nguyên máy chủ TTS đang chạy. Với mẫu dùng chung GPU, worker cần đo được ít nhất 6.144 MiB VRAM trống và lấy được khóa GPU. Khóa chỉ điều phối các worker cùng dùng khóa. TTS vẫn có thể cấp phát thêm bộ nhớ.
- TIGER dùng GPU 0 theo mẫu. Muốn chạy CPU, chọn rõ PGRUST_SEP_DEVICE=cpu với tiger-onnx. Khi khóa bận, RAM khả dụng dưới 10 GiB hoặc không đo được RAM, worker báo tiger_cpu_busy và hệ thống hoãn tác vụ 30 giây.
- Khi phải lên lịch lại tác vụ dịch vì hạn mức, bộ định tuyến chọn thời gian chờ còn lại dài nhất trong các chỉ dẫn còn hiệu lực của nhà cung cấp, giới hạn từ 1 đến 300 giây.
- Giữ nguyên cách xử lý hình và tiếng mặc định. Chỉ tách giọng khi kênh yêu cầu. Các thử nghiệm làm sạch video và tách âm thanh không tự bật.
- Schema 22 bắt buộc kể cả khi tắt sửa kho phim. Sau khi rút việc và sao lưu, từ schema 20 chạy 0021_worker_admission.sql rồi 0022_series_archive_repair.sql. Từ 21 chỉ chạy 0022. Xác nhận phiên bản 22 trước khi bật controller.

Chỉ khởi chạy thử trong môi trường cô lập với DB riêng, dữ liệu mẫu và TTS giả lập. Giữ luồng sản xuất trên hệ thống hiện tại. Chưa xác nhận sức tải trên máy đích hoặc khả năng chạy nhiều máy. Xem [hướng dẫn triển khai](deploy/specialized-24.md).

## Dùng chung hình và tiếng

Trong cùng job, các đích cùng ngôn ngữ, nhánh làm sạch và lựa chọn bỏ qua làm sạch có thể dùng chung overlay nếu cấu hình hình ảnh trùng sau khi bỏ `final_speed`. Hệ thống so sánh cấu hình lúc nhận việc, không đo từng pixel. Đổi zoom, lật hình hoặc kiểu phụ đề có thể tạo overlay riêng. TTS dùng chung theo ngôn ngữ và `voice_id`. Hai giọng khác nhau vẫn có thể chung hình nhưng lồng tiếng riêng. Hai tốc độ cuối khác nhau có thể chung cả hình và giọng nhưng phải ghép cuối riêng. Khi cấu hình, nhánh làm sạch, tùy chọn tách âm và giọng lồng tiếng đều khớp, nhiều đích có thể trỏ tới một bản dựng cuối. Vẫn kiểm tra từng đích giao.

## Điều khiển và khôi phục

Xem `GET /api/scheduler/status` trước khi gọi `PUT /api/scheduler/scale`. Chọn đúng `stage` và `node_id`. Đặt `desired=0` để rút nhóm hoặc `desired=-1` để bỏ ghi đè trên node. Chờ hết lease trước khi bảo trì. Trong `GET /api/v2/maintenance` chỉ chọn tác vụ có `can_retry=true`. Sau khi sửa nguyên nhân, gửi `POST /api/v2/maintenance/retry` với `task_id`, `revision` vừa đọc và `delay_seconds` từ 0 đến 604800. Nếu dữ liệu đã đổi, đọc lại. Mỗi lần chỉ cấp thêm một lượt, giữ lịch sử. Kiểm tra `run_after` và `remaining_blockers`.

Kiểm tra đúng volume trước khi khởi động vì controller PostgreSQL có thể lên lịch tạo lại kết quả hỏng. Sai mount khiến khởi động dừng. Khi nhiều tệp hỏng hoặc thiếu căn cứ phục hồi, kiểm tra thủ công. Trong lần thử cô lập trước, một đầu vào job_init đủ điều kiện được xếp lại một lần, lần kiểm tra kế tiếp không sửa thêm. Thử khởi động lại worker cũng kiểm tra việc từ chối lease cũ và cách ly tài nguyên. Kết quả chỉ áp dụng cho mẫu đã thử.

## TTS dùng chung và kho phim

Với specialized-24, giữ `PGRUST_AUTOSCALE=0` và `PGRUST_TTS_MAX_IN_FLIGHT=1`. Mặc định `PGRUST_TTS_SHARED_MAX_IN_FLIGHT=1` cho cả ba tiến trình TTS. Tăng số worker thủ công không tăng giới hạn chung. Dùng cùng tài khoản và thư mục cục bộ `PGRUST_TTS_SHARED_LOCK_DIR=/var/lib/autoreup-worker/tts` do worker sở hữu, quyền 0700. Rút việc và dừng mọi tiến trình dùng chung trước khi đổi giới hạn (1 đến 6) hoặc thư mục. Không xóa khóa đang dùng. Sau tối đa 120 giây chờ suất, lỗi `tts_capacity_busy` ở `tts` hoặc `final_concat` có thời gian hoãn mặc định 30 giây. Khóa không giới hạn máy khác hoặc ứng dụng ngoài nhóm. Pool cũ không tự bật giới hạn chung.

Mặc định tắt sửa kho phim. Chỉ đặt `PGRUST_SERIES_ARCHIVE_REPAIR=1` trên controller PostgreSQL sau khi kiểm tra volume, quyền ghi, dung lượng và CPU. Tài khoản controller cần chạy được ffmpeg và ffprobe qua PATH hoặc `FFMPEG_BIN` và `FFPROBE_BIN`. Tác vụ nền có thể sao chép, kiểm tra, ghép và giải mã cả bộ phim theo ngôn ngữ. Bản cũ thiếu bằng chứng khớp đầu vào có thể phải dựng lại một lần để ghi nhận bằng chứng, kể cả khi tệp còn đọc được. Đầu vào đổi hoặc lần sửa thất bại có thể gây thêm lượt xử lý. Dừng controller trước khi sao lưu.

## Thử nghiệm ghép âm thanh

Trên mẫu 24 giây có lời và nhạc, ghép chồng có chuẩn hóa giảm bước nhảy tại điểm cắt cho Spleeter, SCNet và HQ4. Chỉ Spleeter cải thiện cả bốn chỉ số tín hiệu. HQ4 cắt thẳng đạt điểm cao nhất trên mẫu này. Chưa đánh giá bằng nghe ở phép thử này. Không tự đổi mô hình hay cách ghép mặc định.

# AutoReup V2 0.1.42

- Clean video chunks in parallel with audio and translation. The supervisor dedicates one worker per configured LaMa device. Update existing worker pools before resuming jobs.
- Optional channel vocal separation uses a cached instrumental track. Use TIGER ONNX for GPU separation. HTDemucs is for isolated research only. Keep upload_worker off. See crates/delivery/SEVER_UPLOAD.md for the optional bridge. See deploy/README.md for setup.
- Keep schema 20. Drain workers before replacing binaries and updating stage lists.

# AutoReup V2 0.1.41

- Added an optional fused CUDA runner for video LaMa with ONNX Runtime fallback. Experimental G6 reuse stays off by default due to localized differences in testing. See deploy/README.md for activation and dependencies.
- Upgrade the database to schema 20 for per-worker GPU inventory. Drain all workers before migrating.

# AutoReup V2 0.1.40

- Fixed watermark OCR on short or low-frame-rate videos when a successful FFmpeg seek produces no PNG near the end. OCR and voting now use only nonempty samples. If all regular seeks miss, the worker tries time zero once and reports a sampling failure if it still cannot obtain a frame.
- The checkout adds schema 20 to track GPU visibility per worker. Drain the existing services before migrating from schema 19 or switching binaries. Previous benchmark results still describe schema 19.

# AutoReup V2 0.1.39

- New jobs without an explicit chunk count use post-trim duration and silence-aware boundaries. Existing jobs and explicit counts retain their prior behavior. Cuts use a 300-second grid with a 30-second search radius, at least 500 ms of silence and 200 ms of quiet on either side where available. Tails under 30 seconds merge, and long inputs use at most 128 chunks. Grid fallback may split continuous speech.
- Eligible jobs run in queue order with stage priority within each job. Queue limits, resource admission, node identity, lease fencing and verified artifact recovery protect the workflow. Settings displays scheduler status and desired worker counts.
- The Linux package adds controller and worker service templates, a Python process manager and optional autoscaling. Upload remains a separate controller-side dry-run service. Review the installation and migration notes before upgrading.
# AutoReup V2 0.1.37

## Backend 0.1.37

- API `/api/v2/jobs` trả thêm `current_stage` để Pixel Office biết công việc đang ở công đoạn nào. Nếu không xác định được một công đoạn duy nhất từ các tác vụ còn hiệu lực, giá trị trả về là `null`.
- API `/api/v2/workers` cho biết công việc và công đoạn mà mỗi worker đang xử lý. Tác vụ hết hạn không được dùng để xác định vị trí camera.

## Frontend 0.1.37

- Giao diện quản trị AutoReup giữ nguyên chức năng. Tính năng camera theo công việc nằm trong gói Pixel Office 0.1.3 phát hành riêng.
