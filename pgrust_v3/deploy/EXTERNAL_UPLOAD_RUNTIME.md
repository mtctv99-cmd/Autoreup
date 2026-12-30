# Dịch vụ đăng video V2 trên máy 117

Dùng tài khoản dịch vụ hiện tại. Đặt quyền hàng đợi và thư mục tạm là 0700, đặt UMask=0077. Chỉ chạy một consumer. Dừng consumer trước khi thay phiên bản.

## Cấu hình chung

Đặt OVERLAY thành đường dẫn tuyệt đối tới thư mục chứa gói sever đã ghép. Gói phải có đầy đủ cây module, gồm các __init__.py cũ. Liên kết các tệp chưa thay đổi về bản cài hiện có, đặc biệt là sever/data (SQLite), .env và .env.youtube_oauth tại gốc. Giữ nguyên nguồn bí mật, không đưa nội dung vào gói phát hành hay nhật ký. Các tệp chạy cập nhật trong sever gồm version.py, external_upload.py, config/static.py, api/routes/external_upload.py, services/publish_service.py, upload_queue/oauth_tokens.py và upload_queue/worker.py.

Chạy đoạn sau trong môi trường của từng dịch vụ sau khi đặt OVERLAY và nạp cấu hình bảo mật hiện hành.

~~~sh
set -eu
umask 077
S=/media/reup/Data_sv4/SVRV/sever_v2
cd "$S"
export PYTHONPATH="${OVERLAY:?Set OVERLAY to the merged release directory}:$S"
export SEVER_EXTERNAL_UPLOAD_QUEUE_DIR=/media/reup/Data_sv4/SVRV/autoreup_v2/workspace/external-upload-v2
export SEVER_EXTERNAL_UPLOAD_ENABLED=false
~~~

Cổng cần SEVER_API_KEY và chỉ lắng nghe tại 127.0.0.1:18093.

~~~sh
exec "$S/.venv/bin/python" -P -m sever.external_upload gateway
~~~

Kiểm tra GET /api/v2/external/channels bằng X-API-Key từ kho bí mật. Yêu cầu thiếu khóa phải trả 401. YouTube cần YOUTUBE_OAUTH_CLIENT_ID, YOUTUBE_OAUTH_CLIENT_SECRET và YOUTUBE_OAUTH_ENCRYPTION_KEY hợp lệ với token SQLite giải mã được và đúng kênh. TikTok và Facebook dùng phiên trình duyệt cũ. Chỉ kiểm tra đọc khi thử triển khai.

Consumer mặc định thoát trước khi kết nối Redis. Chỉ đặt biến thành true trong dịch vụ này khi sẵn sàng đăng thật và đã kiểm tra hàng đợi.

~~~sh
export SEVER_EXTERNAL_UPLOAD_ENABLED=true
exec "$S/.venv/bin/python" -P -m sever.external_upload consumer
~~~

Không trỏ sang hàng đợi lịch sử. Consumer bỏ qua cờ drain, ack và tác vụ dọn dẹp cũ. Khi kết quả đăng chưa rõ, đối chiếu trên nền tảng trước khi xử lý thủ công. Không chép lại mục này vào pending. Để dừng, ngắt nguồn gửi mới, gửi SIGTERM cho consumer, đợi tiến trình thoát rồi dừng cổng. Giữ nguyên hàng đợi khi đổi bản.

## Duyệt thủ công

Dùng quyền vận hành trong hàng đợi tải lên → Duyệt đăng thủ công. Chọn tài khoản rồi bật tạo bản nháp. Cài đặt áp dụng cho công việc hoàn tất sau đó, không tạo lại bản nháp cho video cũ. Tắt tạo nháp không hủy mục đã duyệt. Kiểm tra nền tảng, tài khoản, mã công việc, tiêu đề, phiên bản, tệp và SHA-256 trước khi xác nhận. Thao tác duyệt có thể đăng video công khai qua dịch vụ đang chạy. Phản hồi duyệt chỉ xác nhận trạng thái xử lý. Xem thêm [SEVER_UPLOAD.md](../crates/delivery/SEVER_UPLOAD.md) để cấu hình tiến trình Rust.
