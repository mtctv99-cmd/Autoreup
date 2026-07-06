## 2026-06-24T16:09:30Z
Thực hiện đánh giá toàn diện mã nguồn và logic của các thư mục `sever/api/` (FastAPI backend endpoints, routes, schemas) và `sever/services/` (Các service nghiệp vụ nền tảng).
Bạn làm việc trong thư mục `/media/reup/Data_sv3/SVRV/sever_v2/.agents/teamwork_preview_explorer_api_3`.
Tìm kiếm các bugs, nợ kỹ thuật, lỗi logic, lỗ hổng bảo mật, lỗi phân quyền, race condition, vấn đề hiệu năng, rò rỉ session hoặc xử lý ngoại lệ kém trong các API route và các service.

Yêu cầu đầu ra:
1. Ghi lại tất cả phát hiện vào file báo cáo `/media/reup/Data_sv3/SVRV/sever_v2/.agents/teamwork_preview_explorer_api_3/handoff.md`.
2. Phân loại các phát hiện theo mức độ nghiêm trọng: Critical, High, Medium, Low, Optimization.
3. Mỗi lỗi phát hiện PHẢI đính kèm đường dẫn file và số dòng chính xác (ví dụ: `sever/api/routes/api.py:L142` hoặc `sever/services/tts_service.py:L200`).
4. Viết báo cáo hoàn toàn bằng tiếng Việt.
5. Khi hoàn thành, gửi tin nhắn thông báo cho tôi (orchestrator).
