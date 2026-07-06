## 2026-06-24T23:06:55+07:00
Thực hiện đánh giá toàn diện mã nguồn và logic của thư mục `sever/core/` (Python backend).
Bạn làm việc trong thư mục `/media/reup/Data_sv3/SVRV/sever_v2/.agents/teamwork_preview_explorer_core_1`.
Tìm kiếm các bugs, nợ kỹ thuật, lỗi logic, race condition, vấn đề hiệu năng, hoặc sự không nhất quán liên quan đến quản lý trạng thái (state management), blackboard client (`blackboard.py`), transition logic (`transitions.py`), và base worker runtime (`stage_worker_base.py`), cùng các file khác trong `sever/core/`.

Yêu cầu đầu ra:
1. Ghi lại tất cả phát hiện vào file báo cáo `/media/reup/Data_sv3/SVRV/sever_v2/.agents/teamwork_preview_explorer_core_1/handoff.md`.
2. Phân loại các phát hiện theo mức độ nghiêm trọng: Critical, High, Medium, Low, Optimization.
3. Mỗi lỗi phát hiện PHẢI đính kèm đường dẫn file và số dòng chính xác (ví dụ: `sever/core/blackboard.py:L45`).
4. Viết báo cáo hoàn toàn bằng tiếng Việt.
5. Khi hoàn thành, gửi tin nhắn thông báo cho tôi (orchestrator).
