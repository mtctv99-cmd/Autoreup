# Project: Sever Code Review and Audit

## Architecture
Dự án backend `sever` là một hệ thống xử lý video/audio multi-stage chạy bằng Python. Nó giao tiếp với Redis để quản lý hàng đợi và trạng thái, và giao tiếp với frontend qua FastAPI.
Các thành phần chính bao gồm:
- **api**: Cung cấp REST API (FastAPI) và WebSocket để quản lý job, worker, và metrics.
- **core**: Định nghĩa các contract trạng thái, blackboard clients, transition logic, và các stage của pipeline.
- **workers**: Runtime của các worker xử lý từng stage riêng biệt trong pipeline (ví dụ: download, watermark, tts, overlay_chunk, v.v.).
- **control**: Registry của các worker, quản lý scaling, định cấu hình hệ thống.
- **recovery**: Xử lý logic khôi phục sau sự cố, khôi phục từ trạng thái blackboard, startup sanitization.

## Milestones
| # | Name | Scope | Dependencies | Status |
|---|---|---|-------------|--------|
| 1 | Lập kế hoạch & Khảo sát | `sever/` | none | DONE |
| 2 | Review sever/core | `sever/core/` | M1 | DONE |
| 3 | Review sever/api | `sever/api/` | M1 | DONE |
| 4 | Review sever/workers | `sever/workers/` | M1 | DONE |
| 5 | Review sever/control & recovery | `sever/control/`, `sever/recovery/` | M1 | IN_PROGRESS |
| 6 | Tổng hợp Báo cáo | Workspace root | M2, M3, M4, M5 | PLANNED |

## Code Layout
- `sever/api/`: Các endpoint API, websocket routers, dependencies, và config app.
- `sever/core/`: `contracts.py` (payload schemas), `blackboard.py` (durable state writes), `transitions.py` (state updates).
- `sever/workers/`: Runtime cho worker và các module xử lý cụ thể.
- `sever/control/`: `registry.py` (định nghĩa worker, scaling limits).
- `sever/recovery/`: Logic khôi phục và dọn dẹp lúc startup.
