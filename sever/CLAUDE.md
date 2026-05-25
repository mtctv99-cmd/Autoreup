# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Development commands

This repository is a Python package named `sever` with tests under `tests/`.

- Run the full test suite: `pytest`
- Run a single test file: `pytest tests/test_runtime_entrypoint.py`
- Run a single test: `pytest tests/test_runtime_entrypoint.py -k reconcile_from_control_state`
- Start the API only: `python -m sever.runtime api`
- Start the supervisor only: `python -m sever.runtime supervisor`
- Run one supervisor reconcile pass: `python -m sever.runtime supervisor --once`
- Run API + supervisor together: `python -m sever.runtime stack`
- Override Redis for local/dev runs: `REDIS_URL=redis://localhost:6379 python -m sever.runtime stack`

Default API bind is `0.0.0.0:8001`. Supervisor reconcile interval is configurable with `--interval`.

## Architecture overview

`runtime.py` is the top-level entrypoint. It exposes three modes:
- `api`: serves FastAPI from `api/app.py`
- `supervisor`: periodically reads desired worker scale from Redis control hashes and reconciles in-process workers
- `stack`: runs both together in one process

### Core runtime model

The system is a Redis-backed media-processing pipeline. Redis is the source of truth for:
- durable job / chunk / segment state hashes
- per-stage queues
- worker heartbeat/runtime keys
- inflight claim keys used for deduplication
- audit trail records and metrics

`api/app.py` creates the shared runtime objects:
- Redis client
- `BlackboardClient` for reading/writing durable pipeline state
- `WorkerRuntimeManager` for starting/stopping worker runtimes in-process

On startup, the API/runtime performs two hygiene steps before serving traffic:
1. `startup/sanitize.py` deletes ephemeral keys only (`worker:*`, `inflight:*`, `recovery_lock:*`)
2. `startup/resume.py` scans durable job/chunk/segment hashes for stages left in `running` without a live inflight key, marks them `retry_scheduled`, and requeues them onto the correct stage queue

That startup behavior is controlled by:
- `SEVER_STARTUP_SANITIZE` (default `true`)
- `SEVER_STARTUP_RESUME` (default `true`)

### Pipeline layout

The ordered pipeline stages appear repeatedly across the codebase and are load-bearing:
`job_init -> metadata -> download -> audio_chunk -> stt -> translate -> tts -> overlay_chunk -> final_concat -> publish`

Worker types are registered centrally in `control/registry.py`. In addition to pipeline stages, there are control-plane workers:
- `watcher`
- `observer`
- `recovery`

`control/runtime.py` owns the in-process worker fleet. `WorkerRuntimeManager` starts worker runtimes built by `control/factory.py`, tracks active instances, and scales each worker type to the desired count.

The supervisor loop in `runtime.py` reads desired counts from Redis hashes named `sv2:worker-control:{worker_name}` and calls `WorkerRuntimeManager.reconcile_all(...)` for every registered worker type.

### State and contracts

The heart of the system is the state machine under `core/`:
- `core/contracts.py` defines stage scope groupings and queue item schemas
- `core/transitions.py` defines allowed job/stage transitions
- `core/blackboard.py` encapsulates writes to durable Redis state
- `core/stage_worker_base.py` implements the shared stage-worker lifecycle
- `core/inflight.py`, `core/heartbeat.py`, and `core/queue_consumer.py` support claiming work, liveness, and queue consumption
- `core/events.py` and `core/event_emitter.py` define pipeline/audit event structures

When changing queue payloads, stage names, or stage-state transitions, update the corresponding contracts/tests together. Resume/recovery behavior depends on those invariants.

### API surface

There are two API generations mounted in `api/app.py`:
- legacy routes in `api/routes/jobs.py` and `api/routes/workers.py`
- newer control/inspection routes in `api/routes/api.py`, mounted under `/api/v2`

Important route groups:
- `/jobs` creates jobs and reads job/audit state from Redis
- `/workers` exposes raw worker runtime hashes
- `/api/v2` adds richer job listing/detail, worker control, metrics, logs, settings, playlists, and system status endpoints

`api/routes/api.py` is the main v2 control-plane surface: it delegates business logic to `api/services/*`, reads and writes worker desired state through `WorkerControlReconciler`, inspects worker heartbeats, and surfaces queue/metrics snapshots.

### Watcher flow

`WatcherStateClient.send_command()` writes JSON command envelopes to the watcher queue. Existing sources are rescanned with `SCAN`; discovered videos are stored as JSON records in per-source queues so order, identity, URL, title, render profile, voice, and upload target metadata survive reorder/remove operations. A user-supplied URL is stored as `anchor_url`, while `source_url` is the canonical source/list URL used for future scans; drip feed creates pipeline jobs from queued videos in source order. The legacy watcher backend bridge has been removed from the production watcher path.

Publish readiness requires a final video and a non-empty `target_channels` list. Watcher-created jobs must carry render/upload config before they enter the publish stage.

### Recovery and observability

Recovery logic lives in `recovery/`. `recovery/recovery_worker.py` contains the retry/rollback policy for failed stages, including special handling for stages like `tts`.

Operational behavior is strongly test-driven in this repository. The tests are the fastest way to understand intended semantics:
- `tests/test_runtime_entrypoint.py` covers supervisor reconciliation defaults
- `tests/test_api_routes.py` and `tests/test_api_v2_routes.py` cover API contracts
- `tests/test_integration.py` captures the end-to-end pipeline contract, restart/resume semantics, recovery matrix, and deduplication expectations
- `tests/test_resume_recovery_runtime.py` and `tests/test_recovery_runtime.py` cover restart and recovery-specific runtime behavior

Many tests use fake/in-memory Redis doubles rather than a live Redis server, so `pytest` is the primary validation command for most changes.

### Worker test conventions

Worker tests that use `__new__` to bypass `__init__` must manually set `_heartbeat` and `queue_name` attributes, or `_process_item()` will fail with `AttributeError`. See `test_audio_chunk_worker.py:_worker()` for the correct pattern:

```python
worker._heartbeat = AsyncMock()
worker.queue_name = "queue:<stage>"
```
