# BRIEFING — 2026-06-24T23:06:55+07:00

## Mission
Đánh giá toàn diện mã nguồn và logic của thư mục `sever/core/` (Python backend) để tìm các bugs, nợ kỹ thuật, lỗi logic, race condition, vấn đề hiệu năng, hoặc sự không nhất quán.

## 🔒 My Identity
- Archetype: Explorer
- Roles: Read-only investigator
- Working directory: /media/reup/Data_sv3/SVRV/sever_v2/.agents/teamwork_preview_explorer_core_1
- Original parent: 37fbb436-2921-41b3-8a94-785270d54633
- Milestone: Core Logic Audit

## 🔒 Key Constraints
- Read-only investigation — do NOT implement.
- Báo cáo bằng tiếng Việt.
- Đính kèm chính xác đường dẫn file và số dòng.

## Current Parent
- Conversation ID: 37fbb436-2921-41b3-8a94-785270d54633
- Updated: not yet

## Investigation State
- **Explored paths**: `sever/core/blackboard.py`, `sever/core/stage_worker_base.py`, `sever/core/transitions.py`, `sever/core/contracts.py`, `sever/core/keys.py`, `sever/core/metrics.py`, `sever/core/queue_consumer.py`, `sever/core/event_emitter.py`, `sever/core/events.py`, `sever/core/watcher_state.py`, `sever/core/worker_runtime.py`, `sever/core/exceptions.py`, `sever/core/ffmpeg.py`, `sever/core/redis_utils.py`, `sever/core/url_utils.py`, `sever/core/heartbeat.py`, `sever/core/inflight.py`, `sever/recovery/candidate_builder.py`, `sever/recovery/snapshot.py`, `sever/api/services/actions.py`, `sever/api/routes/api.py`.
- **Key findings**: Phát hiện 7 lỗi nghiêm trọng bao gồm lỗi manual retry bị liệt cho job terminal, lỗi định tuyến sai key cho gap/no_transcript khi retry, lỗi recovery worker bỏ qua hoàn toàn gap/no_transcript, lỗi logic ZSET latency metrics, race condition giữa emit_next và _mark_stage_done trong worker base, race condition trong distributed lock, và vấn đề hiệu năng SCAN khi delete_job_cascade.
- **Unexplored areas**: Không có. Phân tích tĩnh cho thư mục `sever/core/` và các module liên quan đã hoàn tất.

## Key Decisions Made
- Đã thực hiện kiểm tra toàn bộ file trong `sever/core/` và tìm ra các điểm bất hợp lý, race condition và bugs.
- Tổng hợp toàn bộ phát hiện vào `handoff.md`.

## Artifact Index
- /media/reup/Data_sv3/SVRV/sever_v2/.agents/teamwork_preview_explorer_core_1/handoff.md — Báo cáo phân tích cuối cùng
