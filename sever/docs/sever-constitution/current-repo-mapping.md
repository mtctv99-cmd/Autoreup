# sever Current Repo Mapping

> **[TRẠNG THÁI TÀI LIỆU — CẬP NHẬT 2026-12-22]:** Tài liệu lịch sử dưới đây được giữ nguyên để tham chiếu, nhưng **nhiều đánh giá và tên module đã lỗi thời (`docDrift`)** so với mã nguồn hiện tại và kết quả kiểm toán đại tu:
> - Các module/worker cũ nêu bên dưới (`adapters_video_clip.py`, `adapters_segment_render.py`, `adapters_merge.py`, `adapters_dynamic_config.py`, `VideoClipWorker`, `SegmentRenderWorker`, `QCWorker`, `MergeWorker`) không còn tồn tại (đã hợp nhất vào `overlay_chunk_worker.py` và `final_concat_worker.py` theo `sever/core/contracts.py:53-56` và `sever/control/factory.py:36-48`).
> - Các service API đã bỏ tiền tố `v2_` (`jobs.py`, `workers.py`, `metrics.py`, `system.py`, `actions.py` thay cho `v2_*.py`).
> - Đánh giá `đúng` cho `core/`, `recovery/`, `observer/`, `startup/`, và `Stage worker implementations` không còn phản ánh thực tế vận hành: `JobInitWorker` tự quản lý `pipeline:active_jobs` & slot, `ObserverWorker` ghi trực tiếp `runtime_status="dead"` và xóa đĩa, `RecoveryWorker` + `tts_gap_reconciler` + `stuck_job_sweeper` + `series_doctor` thực hiện healing/điều phối trực tiếp, `FinalConcatWorker` ghi SQLite trực tiếp, còn `ThumbnailWorker` chạy ngoài `StageWorkerBase`.
> - **Chỉ dẫn mới:** Xem bộ tài liệu chuẩn bị đại tu tại `sever/docs/overhaul/`:
>   - `sever/docs/overhaul/00-OVERHAUL-MASTER-AUDIT.md` (Kiểm toán tổng thể & `docDrift`)
>   - `sever/docs/overhaul/01-RELATED-REPOS-ECOSYSTEM.md` (Hệ sinh thái repo liên quan)
>   - `sever/docs/overhaul/02-PGRUST-TARGET-ARCHITECTURE.md` (Kiến trúc mục tiêu Postgres + Rust + Python Media Workers)
>   - `sever/docs/overhaul/03-STRANGLER-MIGRATION-PLAN.md` (Lộ trình chuyển đổi Strangler Fig)

This document maps the current codebase against the `sever` constitution.

## Rating scale

- **đúng** — aligned with the constitution in its current form
- **cần siết** — basically aligned, but needs tighter boundaries or clearer enforcement
- **cần refactor** — structurally workable, but should be reshaped to fit the constitution
- **lệch kiến trúc** — materially conflicts with the constitution and should be treated as architectural drift

## Module mapping

### `runtime.py`
- Rating: **đúng** (improved from cần siết)
- Why: Entry modes are clean and operationally useful, supervisor cadence invariants are validated before startup and at `SupervisorLoop` construction, bootstrap env reads now use shared static-config helpers, and supervisor explicit-config evidence closes the earlier runtime-default authority concern. Future runtime changes are guarded by runtime-entrypoint/config architecture tests rather than relying on entrypoint discipline.

### `api/`
- Rating: **đúng** (improved from cần siết)
- Why: 57+ refactor passes plus closure audits have made route handlers read as HTTP/model adapters. Action handling lives in `v2_actions.py`, query assembly lives in focused service modules (`v2_jobs.py`, `v2_workers.py`, `v2_metrics.py`, `v2_system.py`), response-model construction moved to service helpers, and `api/services/v2_runtime.py` is guarded as a compatibility re-export surface. Remaining work is compatibility cleanup, not route-thinness drift.

### `control/`
- Rating: **đúng**
- Why: Registry, runtime management, and reconcile concepts are already explicit and align well with the constitution's control-plane direction. Desired-state persistence now goes through validated parsers.

### `core/`
- Rating: **đúng**
- Why: This is the strongest constitutional region in the repo. Contracts, state transitions, worker base logic, blackboard ideas, and runtime primitives are already present. State authority is now guarded by test_state_authority_architecture.py.

### `startup/`
- Rating: **đúng**
- Why: Startup sanitize and resume behavior match the stability-first operating model and reinforce the blackboard runtime philosophy. Transitions now use declared state values instead of open-coded literals.

### `recovery/`
- Rating: **đúng** (improved from cần siết)
- Why: Recovery is now policy-driven with explicit models (RecoveryCandidate, RecoveryAction, QueueState, RuntimeState), audit persistence through blackboard helpers, and queue contracts through validate_queue_item. Architectural invariants guarded by test_recovery_architecture.py.

### `observer/`
- Rating: **đúng** (improved from cần siết)
- Why: Observer now carries explicit non-interference invariants in module docstring and limits writes to metrics recording plus event emission. Architectural invariants guarded by test_observer_architecture.py.

### `services/`
- Rating: **đúng** (improved from cần siết)
- Why: v2_runtime.py split into focused service modules (v2_jobs.py, v2_workers.py, v2_metrics.py, v2_system.py), legacy/v2 routes now import owner services directly, and v2_runtime.py is retained only as a guarded compatibility re-export surface. Remaining work: decide whether/when to remove that compatibility shim after a separate import-usage audit.

### `config/`
- Rating: **đúng** (improved from cần siết)
- Why: Runtime/business config is unified through config/runtime_settings.py, static config through config/static.py, validation enforcement is materially stronger for nested shapes, activation records persist with version continuation/history, structured activation audit logs exist, direct env-read surfaces are bounded by architecture tests, and fallback behavior is split into explicit compatibility-fallback vs fail-fast policy helpers. Future work remains for typed schema depth and external audit/rollback integration, but config authority is no longer fragmented.

### `adapters.py`
- Rating: **đúng** (improved from cần siết)
- Why: All intended adapters now live in focused modules (adapters_stt.py, adapters_video_clip.py, adapters_segment_render.py, adapters_metadata.py, adapters_merge.py, adapters_tts.py, adapters_audio_chunk.py, adapters_download.py, adapters_dynamic_config.py). adapters.py is retained as an explicit compatibility re-export/temporary bridge surface rather than a hidden owner, publish_bridge.py moved out as a worker-scoped boundary, and adapter/worker architecture tests guard the allowed public surface. Future removal of compatibility re-exports remains a backcompat decision, not current architecture drift.
- Current bridge classification:
  - intended adapters: all adapter modules above with explicit public methods guarded by test_adapters.py
  - temporary compatibility bridges: adapters.py re-export surface, PublishBridgeAdapter in workers/publish_bridge.py
- Governance note: temporary bridges above are explicit migration exceptions, not target-architecture endpoints.
- Anti-drift guardrail: adapter tests pin allowed public surface of each adapter class.

### `tests/`
- Rating: **đúng** (improved from cần siết)
- Why: 67 anti-drift architecture tests now enforce state authority (test_state_authority_architecture.py), worker boundaries (test_worker_architecture.py), config authority (test_config_architecture.py), API non-orchestration (test_api_architecture.py), observer non-interference (test_observer_architecture.py), and recovery authority/audit (test_recovery_architecture.py).

### Stage worker implementations
- Rating: **đúng** (improved from cần siết)
- Why: Persist_done() paths flow through BlackboardClient owner helpers, hash decoders are centralized behind _read_job_fields(), _read_chunk_fields(), _read_segment_fields(), adapter delegation is explicit, worker/API imports are guarded with no exception, and current worker contracts/exceptions are documented by executable architecture tests. publish_worker still contains a publish-scoped compatibility bridge; the watcher legacy backend bridge has been removed from production watcher flow and is guarded by absence tests rather than compatibility exceptions.

## Priority correction areas (post-audit status)

1. ~~Tighten state authority so workflow and runtime state is not bypassed casually.~~ **DONE** - state authority now guarded by test_state_authority_architecture.py with explicit owner functions; runtime execution-state ownership for worker:/inflight:/recovery_lock: key patterns is now mapped and guarded in test_config_architecture.py.
2. ~~Narrow business workers back to business execution plus contract-compliant fact and state writes.~~ **DONE** - persist_done() paths flow through BlackboardClient, hash decoders centralized, adapter delegation explicit, and worker contract/exception evidence is guarded by test_worker_architecture.py plus focused watcher tests.
3. ~~Keep API and routes from becoming runtime orchestrators.~~ **DONE** - 57+ refactor passes plus closure audits, routes now HTTP/model adapters.
4. ~~Unify configuration authority across runtime, API, worker, and recovery code.~~ **DONE** - config/runtime_settings.py + config/static.py unified, durable activation evidence/history and structured activation audit logs exist, fallback behavior is explicitly classified, and direct env-read surfaces are guarded.
5. ~~Contain legacy and external bridges behind narrower adapter boundaries.~~ **DONE** - adapters split into focused modules, publish_bridge.py moved out, v2_runtime.py is a guarded API compatibility surface, and the watcher legacy backend bridge has been removed from production watcher flow. Remaining removals are backcompat/migration decisions rather than silent architecture drift.

## Remaining future hardening work

- Full config rollback payload restoration and external audit-service integration beyond the current structured activation evidence.
- Deeper typed config/schema lifecycle work beyond the currently guarded nested-shape contracts.
- Optional compatibility-surface removal/finalization for adapters.py, api/services/v2_runtime.py, and workers/publish_bridge.py after separate backcompat audits.
- Further runtime-state query facade consolidation if future changes justify hiding observer/recovery/startup Redis reads behind a single reader abstraction.
