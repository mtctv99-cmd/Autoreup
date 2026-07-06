# BRIEFING — 2026-06-24T23:26:00+07:00

## Mission
Đánh giá toàn diện mã nguồn và logic của `sever/workers/`, `sever/adapters_*.py`, `sever/runtime.py` nhằm phát hiện các bug, nợ kỹ thuật, race condition, vấn đề hiệu năng, rò rỉ tài nguyên liên quan đến pipeline xử lý của worker và Redis, tuân thủ các quy tắc trong AGENTS.md.

## 🔒 My Identity
- Archetype: explorer
- Roles: Read-only investigation: analyze problems, synthesize findings, produce structured reports.
- Working directory: /media/reup/Data_sv3/SVRV/sever_v2/.agents/teamwork_preview_explorer_workers_2
- Original parent: 37fbb436-2921-41b3-8a94-785270d54633
- Milestone: Worker and Adapter Code Review

## 🔒 Key Constraints
- Read-only investigation — do NOT implement
- Do NOT modify the source code, tests or data files outside of `.agents/teamwork_preview_explorer_workers_2`

## Current Parent
- Conversation ID: 37fbb436-2921-41b3-8a94-785270d54633
- Updated: 2026-06-24T23:26:00+07:00

## Investigation State
- **Explored paths**:
  - `sever/runtime.py`
  - `sever/workers/job_init_worker.py`
  - `sever/workers/metadata_worker.py`
  - `sever/adapters_metadata.py`
  - `sever/workers/download_worker.py`
  - `sever/adapters_download.py`
  - `sever/workers/downloader/strategies/browser.py`
  - `sever/workers/watermark_worker.py`
  - `sever/workers/audio_chunk_worker.py`
  - `sever/adapters_audio_chunk.py`
  - `sever/workers/stt_worker.py`
  - `sever/adapters_stt.py`
  - `sever/workers/translate_worker.py`
  - `sever/adapters_translate.py`
  - `sever/workers/tts_worker.py`
  - `sever/adapters_tts.py`
  - `sever/workers/overlay_chunk_worker.py`
  - `sever/workers/final_concat_worker.py`
  - `sever/workers/publish_worker.py`
  - `sever/workers/publish_bridge.py`
  - `sever/workers/watcher_worker.py`
  - `sever/workers/watcher_command_handler.py`
- **Key findings**:
  - Bug critical về lock trong `adapters_stt.py` gây sập STT.
  - Bug high về nhầm lẫn `profile_id` và `render_profile_id` trong `download_worker.py` làm sai lệch tốc độ video.
  - Vi phạm quy tắc đa ngôn ngữ ở `tts_worker.py` khi tự động ghi đè voice remote mà không check engine.
  - Lỗi `UnboundLocalError` tiềm ẩn trong `browser.py`.
  - Vấn đề hiệu năng Redis CPU spike trong `watcher_worker.py`.
- **Unexplored areas**: None.

## Key Decisions Made
- Lập báo cáo chi tiết phân loại theo mức độ nghiêm trọng.

## Artifact Index
- /media/reup/Data_sv3/SVRV/sever_v2/.agents/teamwork_preview_explorer_workers_2/handoff.md — Báo cáo đánh giá chi tiết
- /media/reup/Data_sv3/SVRV/sever_v2/.agents/teamwork_preview_explorer_workers_2/progress.md — Cập nhật tiến độ điều tra
