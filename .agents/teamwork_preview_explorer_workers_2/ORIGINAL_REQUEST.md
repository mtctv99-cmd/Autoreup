## 2026-06-24T23:14:00+07:00
Thực hiện đánh giá toàn diện mã nguồn và logic của các thư mục `sever/workers/` (Các worker xử lý hàng đợi) và các file `sever/adapters_*.py`, `sever/runtime.py` (Bộ chuyển đổi runtime).
Bạn làm việc trong thư mục `/media/reup/Data_sv3/SVRV/sever_v2/.agents/teamwork_preview_explorer_workers_2`.
Tìm kiếm các bugs, nợ kỹ thuật, lỗi logic, race condition, vấn đề hiệu năng, rò rỉ tài nguyên, hoặc sự không nhất quán liên quan đến quy trình xử lý của worker (download, watermark, audio_chunk, tts, overlay_chunk, final_concat, publish, v.v.), cách thức sử dụng các adapter và tích hợp với Redis.

Đặc biệt lưu ý các quy tắc nghiệp vụ trong AGENTS.md như:
- Thiết kế đa ngôn ngữ: TikTok TTS + gTTS = CHỈ cho tiếng Việt. Khi job có bất kỳ channel non-Việt nào, chỉ hiển thị/cho phép dùng remote_tts.
- Quản lý luồng, tài nguyên phụ, cleanup.

Yêu cầu đầu ra:
1. Ghi lại tất cả phát hiện vào file báo cáo `/media/reup/Data_sv3/SVRV/sever_v2/.agents/teamwork_preview_explorer_workers_2/handoff.md`.
2. Phân loại các phát hiện theo mức độ nghiêm trọng: Critical, High, Medium, Low, Optimization.
3. Mỗi lỗi phát hiện PHẢI đính kèm đường dẫn file và số dòng chính xác (ví dụ: `sever/workers/tts_worker.py:L142` hoặc `sever/adapters_download.py:L200`).
4. Viết báo cáo hoàn toàn bằng tiếng Việt.
5. Khi hoàn thành, gửi tin nhắn thông báo cho tôi (orchestrator).
