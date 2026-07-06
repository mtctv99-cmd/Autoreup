# BRIEFING — 2026-06-24T23:14:00+07:00

## Mission
Đánh giá toàn diện mã nguồn và logic của sever/workers/ và sever/adapters_*.py, sever/runtime.py.

## 🔒 My Identity
- Archetype: explorer
- Roles: Teamwork explorer, Read-only investigator
- Working directory: /media/reup/Data_sv3/SVRV/sever_v2/.agents/teamwork_preview_explorer_workers_1
- Original parent: 37fbb436-2921-41b3-8a94-785270d54633
- Milestone: workers-investigation

## 🔒 Key Constraints
- Read-only investigation — do NOT implement
- Tìm kiếm các bugs, nợ kỹ thuật, lỗi logic, race condition, vấn đề hiệu năng, rò rỉ tài nguyên, hoặc sự không nhất quán liên quan đến quy trình xử lý của worker.
- Đặc biệt lưu ý các quy tắc nghiệp vụ trong AGENTS.md như: Thiết kế đa ngôn ngữ (TikTok TTS + gTTS = CHỈ cho tiếng Việt), quản lý luồng, tài nguyên phụ, cleanup.

## Current Parent
- Conversation ID: 37fbb436-2921-41b3-8a94-785270d54633
- Updated: not yet

## Investigation State
- **Explored paths**: `sever/workers/*`, `sever/adapters_*.py`, `sever/runtime.py`
- **Key findings**: Phát hiện lỗi Critical (deadlock logic trong publish_worker.py), lỗi High (rò rỉ đĩa khi delete job, lỗi TTS đa ngôn ngữ, không recreate TTS khi dịch lại), lỗi Medium (event loop không an toàn trong publish_bridge.py, rò rỉ video gốc, rò rỉ Redis key trong watcher).
- **Unexplored areas**: Không có.

## Key Decisions Made
- Đã hoàn thành đánh giá toàn diện mã nguồn và logic theo yêu cầu.
- Ghi lại tất cả phát hiện vào file handoff.md và phân loại mức độ nghiêm trọng.
- Gửi tin nhắn hoàn thành nhiệm vụ cho orchestrator.

## Artifact Index
- /media/reup/Data_sv3/SVRV/sever_v2/.agents/teamwork_preview_explorer_workers_1/handoff.md — Handoff report
