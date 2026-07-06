# BRIEFING — 2026-06-24T23:14:01+07:00

## Mission
Đánh giá toàn diện mã nguồn và logic của thư mục sever/workers/, các file sever/adapters_*.py, sever/runtime.py và ghi nhận lỗi vào handoff.md.

## 🔒 My Identity
- Archetype: Explorer
- Roles: Explorer
- Working directory: /media/reup/Data_sv3/SVRV/sever_v2/.agents/teamwork_preview_explorer_workers_3
- Original parent: 37fbb436-2921-41b3-8a94-785270d54633
- Milestone: Review workers, adapters and runtime logic.

## 🔒 Key Constraints
- Read-only investigation — do NOT implement
- Tuân thủ quy tắc đa ngôn ngữ: TikTok TTS + gTTS = CHỈ cho tiếng Việt. Khi job có bất kỳ channel non-Việt nào, chỉ hiển thị/cho phép dùng remote_tts.
- Quản lý luồng, tài nguyên phụ, cleanup.
- Tìm kiếm các bugs, nợ kỹ thuật, lỗi logic, race condition, vấn đề hiệu năng, rò rỉ tài nguyên, hoặc sự không nhất quán liên quan đến quy trình xử lý của worker và tích hợp với Redis.

## Current Parent
- Conversation ID: 37fbb436-2921-41b3-8a94-785270d54633
- Updated: 2026-06-24T23:14:01+07:00

## Investigation State
- **Explored paths**: `sever/workers/`, `sever/adapters_*.py`, `sever/runtime.py`
- **Key findings**: Phát hiện lỗi treo luồng đa ngôn ngữ (A1), lỗi xuất bản sai ngôn ngữ (B1, B2), rò rỉ tiến trình con zombie (B3), lỗi race condition xóa file trung gian (B4), kẹt queue item in-memory backoff (B5), rò rỉ key Redis (B6) và nuốt lỗi watcher (B7).
- **Unexplored areas**: None

## Key Decisions Made
- Hoàn thành báo cáo phân tích toàn diện mã nguồn và ghi nhận tại `handoff.md`.

## Artifact Index
- /media/reup/Data_sv3/SVRV/sever_v2/.agents/teamwork_preview_explorer_workers_3/handoff.md — Báo cáo phân tích và phát hiện.
