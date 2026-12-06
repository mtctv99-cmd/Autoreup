# Bỏ nhạc, giữ giọng nói gốc

Trong **Settings → Defaults → Workflow Mode**, chọn **Bỏ nhạc, giữ giọng nói gốc** rồi lưu để dùng cho các job mới. Giá trị cấu hình là `defaults.render_config.workflow.mode = "original_vocals"`. Chế độ mặc định vẫn là `tts_dubbed`; cài đặt hoặc nâng cấp không tự chuyển job và cấu hình đang có.

Chế độ này dùng Demucs để tách phần giọng nói khỏi nhạc nền, rồi dùng phần giọng đã tách cho âm thanh video đầu ra. Ngôn ngữ và giọng người nói gốc được giữ lại; hệ thống không tạo giọng TTS thay thế. Phụ đề dịch có thể tiếp tục hiển thị theo ngôn ngữ đích.

STT vẫn nhận âm thanh nguồn gốc, trước khi tách nhạc. Bản giọng đã tách chỉ phục vụ âm thanh đầu ra, tránh để lỗi tách nhạc làm giảm chất lượng nhận dạng và phụ đề.

Tách nguồn không bảo đảm giữ toàn bộ lời nói hoặc loại bỏ hoàn toàn nhạc: nhạc có giọng hát, âm thanh chồng lấn, tiếng vang và âm thanh nguồn kém có thể làm sót nhạc hoặc mất một phần giọng nói. Cần nghe thử đầu ra trước khi xuất bản nội dung quan trọng.

Đây là lựa chọn khác với xử lý nền YouTube trước đây: bản `no_vocals` của luồng lồng tiếng giữ nhạc và hiệu ứng sau khi bỏ giọng gốc; `original_vocals` giữ phần giọng để xuất video không lồng tiếng.
