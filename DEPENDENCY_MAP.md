# sever/ Dependency Map & Logic Flow

**Generated:** 2026-06-20 | **198 files** | **~61k lines**

---

## 1. Layer Architecture & Import Direction

```
┌─────────────────────────────────────────────────────────────────┐
│                        ENTRYPOINTS                              │
│  runtime.py ──→ api/app.py (FastAPI)                           │
│              ──→ control/reconciler.py (supervisor)             │
│              ──→ workers/* (single worker mode)                 │
└───────┬───────────────────┬──────────────────┬─────────────────┘
        │                   │                  │
        ▼                   ▼                  ▼
┌──────────────┐  ┌────────────────┐  ┌──────────────────┐
│  api/routes/ │  │  api/services/ │  │  control/         │
│  api.py      │──│  jobs.py       │  │  factory.py       │
│  crud.py     │  │  profiles.py   │  │  reconciler.py    │
│  jobs.py     │  │  settings.py   │  │  runtime.py       │
│  workers.py  │  │  actions.py    │  │  process_manager  │
│  metrics.py  │  │  system.py     │  │  registry.py      │
│  short_films │  │  watcher.py    │  └──────────────────┘
└───────┬──────┘  │  metrics.py    │          │
        │         │  logs.py       │          │
        │         │  artifacts.py  │          │
        │         └───────┬────────┘          │
        │                 │                   │
        ▼                 ▼                   ▼
┌─────────────────────────────────────────────────────────────────┐
│                      services/ (mid-layer)                      │
│  translation_service  tts_service  publish_service              │
│  metadata_service     watcher      overlay_render_service       │
│  bilibili_service     audio_chunk_service  qc_service           │
│  thumbnail_service    render_service  upload_schedule           │
│  admin_config         bilibili_source_service                   │
│  browser_profile_sessions  watermark_vision_service             │
└───────────────────────────────┬─────────────────────────────────┘
                                │
                                ▼
┌─────────────────────────────────────────────────────────────────┐
│                    adapters/ (thin wrappers)                     │
│  adapters.py → adapters_metadata.py                             │
│             → adapters_download.py                              │
│             → adapters_audio_chunk.py                           │
│             → adapters_stt.py                                   │
│             → adapters_translate.py                             │
│             → adapters_tts.py                                   │
└───────────────────────────────┬─────────────────────────────────┘
                                │
                                ▼
┌─────────────────────────────────────────────────────────────────┐
│                      core/ (foundation)                          │
│  blackboard.py   ←── contracts.py   ←── enums.py               │
│  transitions.py     stage_worker_base.py                        │
│  queue_consumer.py  stage_readiness.py                          │
│  inflight.py        heartbeat.py                                │
│  event_emitter.py   events.py                                   │
│  metrics.py         keys.py                                     │
│  ffmpeg.py          exceptions.py                               │
│  worker_runtime.py  redis_utils.py                              │
└───────────────────────────────┬─────────────────────────────────┘
                                │
                                ▼
┌─────────────────────────────────────────────────────────────────┐
│                    data/ (persistence)                           │
│  db.py — SQLite DAO: 8 classes, 28 importers                    │
│  sever.db — SQLite database file                                │
└───────────────────────────────┬─────────────────────────────────┘
                                │
                                ▼
┌─────────────────────────────────────────────────────────────────┐
│                  config/ (env var authority)                     │
│  static.py      — hardcoded env vars (FFMPEG_PATH, REDIS, etc)  │
│  dynamic.py     — runtime-configured settings (from Redis/DB)   │
│  runtime_settings.py — cached settings with TTL                 │
│  activation.py  — CAS-based config activation history           │
│  schemas.py     — business validation rules                     │
└─────────────────────────────────────────────────────────────────┘
```

---

## 2. Core Module Dependency Graph (Who Imports Whom)

### Blackboard (the hub — most-imported module)

```
blackboard.py  ◄── core/inflight.py
             ◄── core/stage_worker_base.py
             ◄── core/stage_readiness.py
             ◄── control/factory.py
             ◄── api/app.py
             ◄── api/routes/api.py (via get_redis)
             ◄── api/services/actions.py
             ◄── api/services/jobs.py
             ◄── recovery/candidate_builder.py
             ◄── recovery/recovery_executor.py
             ◄── recovery/recovery_worker.py
             ◄── recovery/snapshot.py
             ◄── services/watcher.py
             ◄── services/audio_chunk_service.py
             ◄── upload_queue/worker.py
             ◄── startup/resume.py
```

**blackboard.py imports from:**
- `core/contracts.py` — QUEUE_ITEM_SCHEMAS, validate_queue_item
- `core/enums.py` — JobStatus, StageState
- `core/events.py` — AuditTrailRecord
- `core/keys.py` — key builders
- `core/transitions.py` — validate_job_transition, validate_stage_transition

### Contracts (second most-imported)

```
contracts.py  ◄── blackboard.py
            ◄── stage_worker_base.py
            ◄── stage_readiness.py
            ◄── queue_consumer.py
            ◄── recovery/candidate_builder.py
            ◄── recovery/classifier.py
            ◄── recovery/recovery_executor.py
            ◄── recovery/recovery_worker.py
            ◄── recovery/snapshot.py
            ◄── startup/resume.py
            ◄── startup/sanitize.py
            ◄── api/services/actions.py
            ◄── api/services/jobs.py
            ◄── api/services/metrics.py
```

### Enums (leaf — imports nothing)

```
enums.py  ◄── contracts.py
        ◄── transitions.py
        ◄── blackboard.py
        ◄── heartbeat.py
        ◄── stage_worker_base.py
        ◄── stage_readiness.py
        ◄── recovery/classifier.py
        ◄── recovery/candidate_builder.py
        ◄── recovery/recovery_executor.py
        ◄── recovery/snapshot.py
        ◄── startup/resume.py
        ◄── upload_queue/worker.py
        ◄── api/services/actions.py
        ◄── api/services/jobs.py
```

### Keys (leaf — imports nothing)

```
keys.py  ◄── blackboard.py
       ◄── heartbeat.py
       ◄── metrics.py
       ◄── observer_worker.py
       ◄── stage_readiness.py
       ◄── control/reconciler.py
       ◄── api/services/actions.py
       ◄── api/services/jobs.py
       ◄── api/services/logs.py
       ◄── api/services/metrics.py
       ◄── api/services/profiles.py
       ◄── recovery/candidate_builder.py
       ◄── recovery/recovery_executor.py
       ◄── recovery/snapshot.py
       ◄── services/watcher.py
       ◄── startup/resume.py
       ◄── startup/sanitize.py
       ◄── upload_queue/worker.py
       ◄── api/routes/crud.py
       ◄── api/routes/short_films.py
```

---

## 3. Pipeline Stage Logic Flow

```
                    ┌──────────────────────────────────────────┐
                    │         JOB CREATION                     │
                    │  API route → create_job_payload()        │
                    │  → BlackboardClient.create_job_record()  │
                    │  → Redis HSET job:<id>                   │
                    │  → BlackboardClient.enqueue(queue, item) │
                    └──────────────┬───────────────────────────┘
                                   │
                                   ▼
┌──────────────────────────────────────────────────────────────────────┐
│  STAGE: job_init                                                     │
│  Worker: JobInitWorker (queue: queue:job_init)                       │
│  Reads: Redis queue → pop item                                       │
│  Does:  set_job_status(RUNNING) ← BUG: CAS fails for PENDING        │
│         build_stage_payload() from metadata                          │
│         enqueue next stages (metadata, download, etc.)              │
│  Emits: PipelineEvent → EventEmitter → Redis streams                │
│  Done:  _mark_stage_done() → set_chunk_stage_state(DONE)            │
└──────────────────────┬───────────────────────────────────────────────┘
                       │
                       ▼
┌──────────────────────────────────────────────────────────────────────┐
│  STAGE: metadata                                                     │
│  Worker: MetadataWorker (queue: queue:metadata)                      │
│  Adapter: adapters_metadata.py → services/metadata_service.py        │
│  Reads: HTTP (yt-dlp/bilibili API)                                   │
│  Does:  fetch_metadata(), download_thumbnail(), translate_title()    │
│  Writes: Redis chunk:<id> (thumbnail_url, title_translated, etc.)   │
│  Ready: stage_readiness.check_stage_readiness()                      │
└──────────────────────┬───────────────────────────────────────────────┘
                       │
                       ▼
┌──────────────────────────────────────────────────────────────────────┐
│  STAGE: download                                                     │
│  Worker: DownloadWorker (queue: queue:download)                      │
│  Adapter: adapters_download.py                                       │
│  Strategies: bbdown.py, browser.py (DrissionPage)                    │
│  Reads: source_url from chunk:<id>                                   │
│  Does:  Download video → output/<job_id>/video.mp4                   │
│  Writes: Redis chunk:<id> (local_video_path)                         │
└──────────────────────┬───────────────────────────────────────────────┘
                       │
                       ▼
┌──────────────────────────────────────────────────────────────────────┐
│  STAGE: audio_chunk                                                  │
│  Worker: AudioChunkWorker (queue: queue:audio_chunk)                 │
│  Adapter: adapters_audio_chunk.py → services/audio_chunk_service.py  │
│  Reads: local_video_path from chunk:<id>                             │
│  Does:  FFmpeg extract + silence detection → split segments          │
│  Writes: Redis segment:<id> per segment (audio_path, start, end)    │
└──────────────────────┬───────────────────────────────────────────────┘
                       │
                       ▼
┌──────────────────────────────────────────────────────────────────────┐
│  STAGE: stt                                                          │
│  Worker: STTWorker (queue: queue:stt)                                │
│  Adapter: adapters_stt.py → FunASR AutoModel                         │
│  Reads: segment:<id> audio_path                                      │
│  Does:  Speech-to-text → word timestamps                             │
│  Writes: Redis segment:<id> (transcript, words)                      │
└──────────────────────┬───────────────────────────────────────────────┘
                       │
                       ▼
┌──────────────────────────────────────────────────────────────────────┐
│  STAGE: translate  (per-language)                                    │
│  Worker: TranslateWorker (queue: queue:translate:<lang>)             │
│  Adapter: adapters_translate.py → services/translation_service.py    │
│  Reads: segment:<id> transcript                                      │
│  Does:  LLM/Google translate with Hán Việt + Tien Hiep rules        │
│  Writes: Redis segment:<id> (translation:<lang>)                     │
└──────────────────────┬───────────────────────────────────────────────┘
                       │
                       ▼
┌──────────────────────────────────────────────────────────────────────┐
│  STAGE: tts  (per-language)                                          │
│  Worker: TTSWorker (queue: queue:tts:<lang>)                         │
│  Adapter: adapters_tts.py → services/tts_service.py                  │
│  Engines: tiktok (default), edge, gtts, remote_tts, f5             │
│  Reads: segment:<id> translation:<lang>                              │
│  Does:  Text-to-speech → WAV audio per segment                       │
│  Writes: Redis segment:<id> (tts_audio:<lang>)                      │
└──────────────────────┬───────────────────────────────────────────────┘
                       │
                       ▼
┌──────────────────────────────────────────────────────────────────────┐
│  STAGE: overlay_chunk                                                │
│  Worker: OverlayChunkWorker (queue: queue:overlay_chunk)             │
│  Service: services/overlay_render_service.py → core/ffmpeg.py        │
│  Reads: segment:<id> (video, subtitle, tts_audio)                    │
│  Does:  FFmpeg overlay render → subtitle + audio on video           │
│  Writes: Redis segment:<id> (rendered_chunk_path)                   │
└──────────────────────┬───────────────────────────────────────────────┘
                       │
                       ▼
┌──────────────────────────────────────────────────────────────────────┐
│  STAGE: final_concat                                                 │
│  Worker: FinalConcatWorker (queue: queue:final_concat)              │
│  Reads: segment:<id> rendered_chunk_paths                            │
│  Does:  FFmpeg concat all segments → final_video.mp4                │
│  Writes: Redis job:<id> (final_video_path)                          │
└──────────────────────┬───────────────────────────────────────────────┘
                       │
                       ▼
┌──────────────────────────────────────────────────────────────────────┐
│  STAGE: publish                                                      │
│  Worker: PublishWorker (queue: queue:publish)                        │
│  Bridge: workers/publish_bridge.py → get_upload_target()             │
│  Reads: final_video_path + target_channels from job:<id>            │
│  Does:  Write manifest to upload_queue/, update job status          │
│  → UploadQueueWorker picks up and drives FB/YT/TT upload            │
│  Done:  set_job_status(COMPLETED)                                   │
└──────────────────────────────────────────────────────────────────────┘
```

---

## 4. Cross-Layer Dependency Violations

### 4a. services/ → api/services/ (REVERSE DEPENDENCY)

```
services/watcher.py ──→ api/services/profiles.py    (ProfileService)
                    ──→ api/services/jobs.py        (STAGES, delete_job_payload)
                    ──→ workers/watcher_worker.py   (encode/decode helpers)

services/admin_config.py ──→ api/services/profiles.py  (flatten_browser_profile)
```

**Fix:** Move `ProfileService`, `STAGES`, `flatten_browser_profile`, `delete_job_payload` down to `services/` or `core/`.

### 4b. workers/ → api/services/ (REVERSE DEPENDENCY)

```
workers/publish_bridge.py ──→ api/services/profiles.py  (upload_target_from_browser_profile)
api/services/jobs.py      ──→ workers/publish_bridge.py  (get_upload_target) ← CIRCULAR via lazy import
```

**Fix:** Move `upload_target_from_browser_profile` to `services/` as shared utility.

### 4c. api/services/ → workers/ (REVERSE DEPENDENCY)

```
api/services/jobs.py ──→ workers/publish_bridge.py  (get_upload_target) [lazy]
```

**Fix:** Same as 4b — shared utility in `services/`.

---

## 5. data/db.py Coupling Map (28 importers)

```
                        ┌─── adapters/adapters_download.py ─── BilibiliAccountDB
                        ├─── adapters/adapters_metadata.py ── BilibiliAccountDB
                        ├─── adapters/adapters_tts.py ─────── ProvidersDB
                        ├─── api/routes/crud.py ───────────── BilibiliAccountDB, PlaylistsDB,
                        │                                      ProvidersDB, RenderProfilesDB,
                        │                                      SettingsDB, TikTokAccountDB,
                        │                                      TTSVoicesDB, get_db
                        ├─── api/routes/short_films.py ────── get_db
                        ├─── api/services/profiles.py ─────── BrowserProfilesDB, TTSVoicesDB
                        ├─── api/services/settings.py ─────── ProvidersDB, RenderProfilesDB, SettingsDB
                        ├─── api/services/upload_queue.py ─── BrowserProfilesDB
data/db.py  ◄──────────├─── config/dynamic.py ─────────────── SettingsDB
                        ├─── config/runtime_settings.py ───── RenderProfilesDB, TTSVoicesDB
                        ├─── recovery/recovery_executor.py ── (none, but candidate_builder uses FFmpeg)
                        ├─── services/admin_config.py ─────── BrowserProfilesDB, RenderProfilesDB, SettingsDB
                        ├─── services/bilibili_profile_service.py ── BilibiliAccountDB
                        ├─── services/bilibili_service.py ─── BilibiliAccountDB
                        ├─── services/tts_service.py ──────── BrowserProfilesDB, TikTokAccountDB
                        └─── upload_queue/worker.py ───────── BrowserProfilesDB
```

**8 DAO classes, 28 import sites, across ALL layers.**

---

## 6. Control Flow: Worker Lifecycle

```
┌──────────────────────────────────────────────────────────────┐
│                    STARTUP SEQUENCE                           │
│                                                              │
│  runtime.py                                                 │
│    ├─→ api/app.py:initialize_runtime()                      │
│    │     ├─→ Redis client init                              │
│    │     ├─→ BlackboardClient.init(redis)                   │
│    │     ├─→ startup_sanitize() — delete ephemeral keys     │
│    │     ├─→ startup_resume() — resume stuck stages         │
│    │     └─→ adopt_orphan_workers()                         │
│    │                                                         │
│    ├─→ reconciler.py:WorkerControlReconciler                │
│    │     ├─→ Read control:worker:<type> from Redis          │
│    │     ├─→ Compare desired vs actual (WorkerRuntimeManager)│
│    │     └─→ factory.py:build_worker_runtime()              │
│    │           ├─→ WorkerRuntimeBase.__init__()             │
│    │           ├─→ EventEmitter.__init__(redis)             │
│    │           ├─→ HeartbeatService.__init__(redis)         │
│    │           ├─→ InflightService.__init__(blackboard)     │
│    │           └─→ MetricsAdapter.__init__(redis)           │
│    │                                                         │
│    └─→ stack mode: both API + reconciler in one process     │
└──────────────────────────────────────────────────────────────┘

┌──────────────────────────────────────────────────────────────┐
│                    WORKER LOOP                                │
│                                                              │
│  stage_worker_base.py:StageWorkerBase._process_loop()       │
│    ├─→ queue_consumer.py:QueueConsumerBase._consume_loop()  │
│    │     ├─→ Redis LPOP queue:<stage>                        │
│    │     ├─→ validate_queue_item(payload)                    │
│    │     └─→ return validated payload                        │
│    │                                                         │
│    ├─→ inflight.py:InflightService.claim_inflight()         │
│    │     ├─→ Redis SET inflight:<key> with TTL               │
│    │     └─→ Lua CAS check (no double-claim)                 │
│    │                                                         │
│    ├─→ stage_worker_base.py:process(payload)                │
│    │     ├─→ set_stage_state(RUNNING) via CAS                │
│    │     ├─→ subclass._process_item(payload)                 │
│    │     ├─→ set_stage_state(DONE) via CAS                   │
│    │     └─→ emit_next() — enqueue downstream stages         │
│    │                                                         │
│    ├─→ heartbeat.py:HeartbeatService.update()               │
│    │     └─→ Redis SET worker:<id> with heartbeat data      │
│    │                                                         │
│    ├─→ metrics.py:MetricsAdapter.record()                   │
│    │     └─→ Redis HINCRBY metrics:<stage>                  │
│    │                                                         │
│    └─→ inflight.py:InflightService.release_inflight()       │
│          └─→ Redis DEL inflight:<key>                        │
└──────────────────────────────────────────────────────────────┘
```

---

## 7. State Machine Transitions

### Job Status Transitions

```
                      ┌─────────────┐
          create_job  │             │  recoverable
         ──────────→  │   PENDING   │ ←──── rollback
                      │             │
                      └──────┬──────┘
                             │ set_job_status (BUG: CAS fail)
                             ▼
                      ┌─────────────┐
                      │             │  cancel
              ┌──────→│   RUNNING   │──────────→ CANCELLED
              │       │             │
              │       └──────┬──────┘
              │              │
              │         ┌────┴────┐
              │         │         │
              │         ▼         ▼
        retry  │  ┌──────────┐  ┌───────────┐
        rollback│  │ COMPLETED│  │  FAILED    │
              └──│          │  │           │
                 └──────────┘  └───────────┘
```

### Stage State Transitions

```
  PENDING ──→ RUNNING ──→ DONE
              │   │
              │   └──→ FAILED ──→ RETRY_SCHEDULED ──→ RUNNING (requeue)
              │
              └──→ STALLED (no inflight, not done)
```

---

## 8. Redis Key Ownership Map

```
┌─────────────────────────────────────────────────────────────┐
│  KEY PATTERN                  │  OWNER          │  LIFECYCLE │
├───────────────────────────────┼─────────────────┼────────────┤
│  job:<id>                     │  blackboard     │  create → delete
│  chunk:<id>                   │  blackboard     │  create → delete
│  segment:<id>                 │  blackboard     │  create → delete
│  queue:<stage>                │  blackboard     │  enqueue → LPOP
│  queue:<stage>:<lang>         │  blackboard     │  per-language
│  inflight:<key>               │  inflight       │  claim → TTL expire → release
│  worker:<id>                  │  heartbeat      │  register → periodic update → delete
│  control:worker:<type>        │  reconciler     │  desired state
│  metrics:<stage>              │  metrics        │  append-only counters
│  latency:<stage>              │  metrics        │  latency tracking
│  audit:<job_id>               │  blackboard     │  append-only
│  recovery_lock                │  recovery       │  distributed lock
│  watcher:queue                │  watcher_state  │  video items
│  playlist:source:*            │  watcher_state  │  source data
│  browser:profiles:all         │  profiles       │  profile list
│  browser:profile:<id>         │  profiles       │  profile data
│  browser:reserved_by          │  upload_queue   │  profile reservation
│  tts:voices:all               │  profiles       │  voice list
│  system:logs                  │  logs           │  log entries
│  settings:history             │  settings       │  config versions
└───────────────────────────────┴─────────────────┴────────────┘
```

---

## 9. Config Authority Chain

```
os.environ
    │
    ▼
sever/config/static.py  ──────→ hardcoded vars (FFMPEG_PATH, REDIS_*, STT_DEVICE, etc.)
    │                           env var getters with defaults
    ▼
sever/config/runtime_settings.py ──→ cached settings (get_runtime_settings())
    │                                get_profile(), get_worker_setting()
    │                                TTL-based cache, reads from:
    ▼                                    ├── SettingsDB (SQLite)
sever/config/dynamic.py ─────────────────├── RenderProfilesDB (SQLite)
    │                                    └── Redis (fallback)
    ▼
sever/config/activation.py ──→ CAS activation history
    │                          activate_config(), rollback_config()
    ▼
sever/config/schemas.py ──→ business validation
                             validate_business_settings()
```

---

## 10. Adapter Layer (Thin Wrappers → Services)

```
adapters.py (facade)
    │
    ├── adapters_metadata.py ──→ services/metadata_service.py  (fetch_metadata, download_thumbnail)
    │                        ──→ services/translation_service.py (translate_title)
    │                        ──→ services/bilibili_service.py   (cookie resolution)
    │
    ├── adapters_download.py ──→ workers/downloader/strategies/bbdown.py   (BBDownStrategy)
    │                        ──→ workers/downloader/strategies/browser.py  (DrissionPageNetworkStrategy)
    │                        ──→ services/bilibili_service.py   (account resolution)
    │
    ├── adapters_audio_chunk.py ──→ services/audio_chunk_service.py  (FFmpeg + silence detection)
    │
    ├── adapters_stt.py ──→ FunASR AutoModel (torch, pydub)
    │
    ├── adapters_translate.py ──→ services/translation_service.py  (LLM/Google translate)
    │
    └── adapters_tts.py ──→ services/tts_service.py  (tiktok/edge/gtts/remote/f5 engines)
```

---

## 11. Circular Import Risk Map

```
⚠️  services/watcher.py ←→ api/services/profiles.py  (via lazy imports)
⚠️  services/watcher.py ←→ api/services/jobs.py     (via lazy imports)
⚠️  services/watcher.py ←→ workers/watcher_worker.py (via lazy imports)
⚠️  api/services/jobs.py ←→ workers/publish_bridge.py (via lazy imports)
⚠️  services/translation_service.py ←→ adapters/ (via lazy imports)
⚠️  services/tts_service.py ←→ adapters_tts.py (via lazy imports)
⚠️  config/runtime_settings.py ←→ config/activation.py (via lazy imports)
```

All circular imports are currently lazy (inside functions) — no runtime import cycles. But changing any to top-level would break startup.

---

## 12. Recovery System Dependency Chain

```
recovery/recovery_worker.py
    │
    ├─→ candidate_builder.py ──→ blackboard (scan all Redis keys)
    │                        ──→ classifier.py (classify each candidate)
    │                        ──→ stage_readiness (check if stages can run)
    │                        ──→ FFmpegRunner (probe artifacts)
    │
    ├─→ classifier.py ──→ contracts (QUEUE_ITEM_SCHEMAS)
    │                  ──→ enums (TERMINAL_JOB_STATUSES, StageState)
    │
    ├─→ recovery_executor.py ──→ blackboard (write state, enqueue)
    │                        ──→ event_emitter (emit events)
    │                        ──→ stage_readiness (build queue payloads)
    │                        ──→ audit.py (write audit trail)
    │                        ──→ telemetry.client (track recovery actions)
    │
    └─→ snapshot.py ──→ blackboard (read current state)
                    ──→ stage_readiness (check readiness)
                    ──→ classifier (build ClassifierInput)
```

---

## 13. Upload Queue Flow

```
PublishWorker
    │
    ├─→ workers/publish_bridge.py:get_upload_target()
    │     └─→ api/services/profiles.py:upload_target_from_browser_profile()
    │
    ├─→ Write manifest to: <upload_dir>/<platform>/<profile>/<video>/
    │     └─ manifest.json (metadata, schedule, target_channels)
    │
    └─→ Move to: upload_queue/pending/<entry>/

UploadQueueWorker
    │
    ├─→ Read manifest from upload_queue/pending/
    ├─→ Reserve browser profile (Redis HGETALL → HSET) ← RACE CONDITION
    ├─→ Dispatch to platform uploader:
    │     ├── youtube_api_uploader.py (YouTube Data API v3)
    │     ├── facebook_uploader.py (Playwright sync)
    │     └── tiktok_uploader.py (DrissionPage)
    ├─→ Update job status on completion
    └─→ Release browser profile reservation
```

---

## 14. Most-Coupled Files (by importer count)

| Module | Imported By | Layer |
|--------|------------|-------|
| `core/blackboard.py` | 16+ files | core |
| `core/contracts.py` | 14+ files | core |
| `core/keys.py` | 20+ files | core |
| `core/enums.py` | 14+ files | core |
| `data/db.py` | 28 files | data |
| `core/stage_worker_base.py` | 10+ workers | core |
| `config/runtime_settings.py` | 8+ files | config |
| `core/event_emitter.py` | 10+ files | core |
| `api/services/profiles.py` | 5 files | api/services |
| `core/transitions.py` | 6+ files | core |

---

## 15. Lazy Import Map (Circular Dependency Breakers)

```python
# Lazy imports that break circular dependencies:
sever/services/watcher.py:
    lazy → api/services/profiles.py  (ProfileService)
    lazy → api/services/jobs.py      (delete_job_payload, STAGES)
    lazy → workers/watcher_worker.py (encode/decode helpers)

sever/services/translation_service.py:
    lazy → adapters.py (get_shared_translate_tiers)

sever/services/tts_service.py:
    lazy → adapters_tts.py (RemoteTTSEngine)

sever/adapters_tts.py:
    lazy → data/db.py (ProvidersDB)
    lazy → config/runtime_settings.py (get_profile, get_runtime_settings)

sever/adapters_translate.py:
    lazy → adapters.py (get_shared_translate_tiers)

sever/config/runtime_settings.py:
    lazy → data/db.py (RenderProfilesDB, TTSVoicesDB)
    lazy → config/activation.py (get_active_config)

sever/config/dynamic.py:
    lazy → data/db.py (SettingsDB)

sever/api/routes/api.py:
    lazy → api/app.py (get_redis, get_runtime_manager)
    lazy → adapters_tts.py (TTSAdapter)
    lazy → api/services/watcher.py (WatcherService, PlaylistCreateRequest)

sever/api/services/jobs.py:
    lazy → workers/publish_bridge.py (get_upload_target)
    lazy → api/services/actions.py (cancel_job)

sever/workers/publish_bridge.py:  ← NOTE: if this imports from api/services/, it's a circular lazy chain
    lazy → (none currently, but api/services/jobs.py imports from it)

sever/core/blackboard.py:
    lazy → config/runtime_settings.py (get_tts_voice_for_profile)
```

---

## 16. Config Setting → Worker Mapping (Thiết lập điều khiển Worker nào)

### Config Chain Overview

```
┌─────────────────────────────────────────────────────────────────────┐
│  SETTINGS SOURCES                                                   │
│                                                                     │
│  1. sever_settings.json  (file)                                    │
│  2. SettingsDB           (SQLite, runtime)                          │
│  3. RenderProfilesDB     (SQLite, per-profile)                      │
│  4. ProvidersDB          (SQLite, TTS providers)                    │
│  5. TTSVoicesDB          (SQLite, voice registry)                   │
│  6. Redis job/chunk/segment hashes (per-job)                       │
│                                                                     │
│  get_runtime_settings() merges: active_config > file > env          │
│  get_render_profile(id) merges: DB > runtime_settings > DEFAULT     │
│  get_shared_tier_configs() merges: DB > runtime_settings            │
└─────────────────────────────────────────────────────────────────────┘
```

### 16a. `workers.BILIBILI_TIER_CONFIG` → metadata + download workers

```json
{
  "workers": {
    "BILIBILI_TIER_CONFIG": {
      "metadata": "guest",   // ← tier level cho metadata worker
      "download": "vip",     // ← tier level cho download worker
      "source_scan": "vip"   // ← tier level cho watcher source scan
    }
  }
}
```

**Config function:** `get_bilibili_tier_config()` → `runtime_settings.py:269`

**Workers affected:**

| Worker | Config Field | How Used |
|--------|-------------|----------|
| **MetadataWorker** | `BILIBILI_TIER_CONFIG.metadata` | `bili_service.get_account_for_task(min_tier=tier_config["metadata"])` — chọn Bilibili account >= tier |
| **DownloadWorker** | `BILIBILI_TIER_CONFIG.download` | `bili_service.get_account_for_task(min_tier=tier_config["download"])` — same |
| **WatcherWorker** (source scan) | `BILIBILI_TIER_CONFIG.source_scan` | Used by bilibili_source_service for scan tasks |

**Config function:** `get_worker_bilibili_profile_override(worker_type)` → `dynamic.py:70`

| Worker | Override Key | How Used |
|--------|-------------|----------|
| **DownloadWorker** | `worker_profile_overrides.download_bilibili_profile` | Force specific browser profile for downloads |
| **MetadataWorker** | `worker_profile_overrides.metadata_bilibili_profile` | Force specific browser profile for metadata |

### 16b. `profiles.<id>` → TTS + render voice config

```json
{
  "profiles": {
    "<profile_id>": {
      "tts": {
        "voice_id": "female_soft",
        "engine": "tiktok",
        "provider": null,
        "rate": "+0%",
        "volume": "+0%",
        "pitch": "+0Hz"
      }
    }
  }
}
```

**Config functions:** `get_profile(id)`, `get_tts_voice_for_profile(id)`, `get_engine_for_voice(voice_id)` → `runtime_settings.py:282-340`

**Workers affected:**

| Worker | Config Path | How Used |
|--------|------------|----------|
| **TTSWorker** | `profiles.<id>.tts` | `_get_profile_tts_config(profile_id)` → engine, voice, rate, volume, pitch |
| **TTSWorker** | `get_engine_for_voice(voice_id)` | Maps voice_id → engine (tiktok/edge/gtts/remote_tts) from TTSVoicesDB |
| **TranslateWorker** | `get_render_profile(id)` | Gets render_profile for language rules |

### 16c. `render_profiles.<id>` → overlay, subtitle, encoder, workflow config

```json
{
  "render_profiles": {
    "<profile_id>": {
      "config": {
        "sync": { "pre_slow_ratio": 0.95, "max_additional_speed": 2.0, ... },
        "subtitle": { "font_family": "Arial", "font_size": 48, ... },
        "encoder": { "use_gpu": false, "preset": "p4", "crf": 26, ... },
        "background_audio": { "enabled": true, "volume": "-30dB" },
        "output_scale": 480,
        "orientation": "horizontal",
        "zoom": 1.0,
        "background_blur": true,
        "logo": { "enabled": true, "path": "data/assets/logo.png", ... },
        "workflow": { "mode": "tts_dubbed" },
        "render_engine": "legacy_concat",
        "overlay": { "max_atempo": 1.15, "mute_original_in_speech": true, ... },
        "final_speed": 1.0,
        "lip_sync": { "enabled": false }
      }
    }
  }
}
```

**Config function:** `get_render_profile(profile_id)` → `runtime_settings.py:447` (DB → settings → default fallback chain)

**Workers affected:**

| Worker | Config Field | How Used |
|--------|-------------|----------|
| **OverlayChunkWorker** | `render_profile.subtitle.*` | ASS subtitle generation (font, size, color, position) |
| **OverlayChunkWorker** | `render_profile.overlay.*` | FFmpeg overlay: mute original, gap handling, atempo |
| **OverlayChunkWorker** | `render_profile.output_scale`, `orientation`, `zoom`, `flip` | Video scaling and layout |
| **OverlayChunkWorker** | `render_profile.background_blur`, `blur_regions` | Background blur effect |
| **OverlayChunkWorker** | `render_profile.logo.*` | Logo overlay (enabled, path, scale, opacity, position) |
| **TTSWorker** | `render_profile.workflow.mode` | `tts_dubbed` → generate TTS for all segments |
| **TTSWorker** | `render_profile.background_audio.*` | Background audio mixing config |
| **FinalConcatWorker** | `render_profile.render_engine` | `legacy_concat` vs new engine |
| **FinalConcatWorker** | `render_profile.final_speed` | Final speed adjustment |
| **TranslateWorker** | `render_profile_id` (from job) | Resolves render profile to determine language rules |
| **WatchWorker** | `render_profile_id` (from source) | Each watcher source carries a render_profile_id |

### 16d. `workers.SHARED_TIER_CONFIGS` → translate + metadata adapters

```json
{
  "workers": {
    "SHARED_TIER_CONFIGS": [
      {
        "name": "free",
        "provider": "google",
        "model": "gemini-2.0-flash",
        "api_key": "sk-...",
        "base_url": "https://api.google.com"
      },
      {
        "name": "premium",
        "provider": "openai",
        "model": "gpt-4o",
        "api_key": "sk-...",
        "base_url": "https://api.openai.com"
      }
    ]
  }
}
```

**Config function:** `get_shared_tier_configs()` → `dynamic.py:31` (DB first, then runtime_settings fallback)

**Workers affected:**

| Worker | Config Path | How Used |
|--------|------------|----------|
| **TranslateWorker** | `SHARED_TIER_CONFIGS` | `get_shared_translate_tiers()` → LLM provider selection for translation |
| **MetadataWorker** | `SHARED_TIER_CONFIGS` | `translate_title()` via translation_service → title translation |
| **ThumbnailVisionService** | `SHARED_TIER_CONFIGS` | Vision API for thumbnail text detection |

### 16e. `settings.tts_voices` → TTS engine selection

**Config function:** `get_engine_for_voice(voice_id)` → `runtime_settings.py:306-340`

**Data source:** `TTSVoicesDB` SQLite table (voice_id → provider mapping)

| Worker | Config Path | How Used |
|--------|------------|----------|
| **TTSWorker** | `TTSVoicesDB[voice_id].provider` | Routes voice to correct engine: `tiktok`, `edge`, `gtts`, `remote_tts`, `f5` |
| **TTSWorker** | `TTSVoicesDB[voice_id].provider = remote:{id}` | Routes to RemoteTTSEngine with provider-specific config |

### 16f. `settings.providers` → remote TTS provider config

**Data source:** `ProvidersDB` SQLite table

| Worker | Config Path | How Used |
|--------|------------|----------|
| **TTSWorker** (via TTSAdapter) | `ProvidersDB[provider_id]` | `base_url`, `api_key`, `model` for remote TTS engine |
| **TTSAdapter** | `providersDB.get_all()` | `invalidate_provider_cache()` on settings change |

### 16g. `defaults.*` → job creation defaults

```json
{
  "defaults": {
    "render_profile_id": "",
    "voice_id": "",
    "upload_immediately": false
  }
}
```

**Workers affected:**

| Worker | Config Path | How Used |
|--------|------------|----------|
| **JobInitWorker** | `defaults.render_profile_id` | Fallback if job doesn't specify render_profile_id |
| **JobInitWorker** | `defaults.voice_id` | Fallback if job doesn't specify voice_id |
| **PublishWorker** | `defaults.upload_immediately` | Whether to skip schedule and upload immediately |

### 16h. `publish.channels` → publish routing

```json
{
  "publish": {
    "channels": {
      "<channel_id>": {
        "platform": "youtube",
        "channel_name": "My Channel",
        "upload_window": { "start": "08:00", "end": "22:00", "tz": "Asia/Ho_Chi_Minh" }
      }
    }
  }
}
```

**Workers affected:**

| Worker | Config Path | How Used |
|--------|------------|----------|
| **PublishWorker** | `publish.channels.<id>` | `get_upload_target(channel_id)` → platform, upload_window |
| **UploadQueueWorker** | Manifest `upload_window` | Scheduling: only upload within window |
| **WatcherWorker** | `target_channels` (per source) | Each source maps to publish channels |

---

## 17. Per-Worker Config Dependency Summary

```
┌─────────────────────────────────────────────────────────────────────────────┐
│  WORKER                  │ CONFIG KEYS USED                                │
├──────────────────────────┼─────────────────────────────────────────────────┤
│                          │                                                 │
│  JobInitWorker           │ defaults.render_profile_id                      │
│                          │ defaults.voice_id                               │
│                          │ job fields (target_channels, target_languages)  │
│                          │                                                 │
│  MetadataWorker          │ BILIBILI_TIER_CONFIG.metadata                   │
│                          │ worker_profile_overrides.metadata_bilibili_prof │
│                          │ SHARED_TIER_CONFIGS (title translation)         │
│                          │ job fields (target_languages)                   │
│                          │                                                 │
│  DownloadWorker          │ BILIBILI_TIER_CONFIG.download                   │
│                          │ worker_profile_overrides.download_bilibili_prof │
│                          │                                                 │
│  AudioChunkWorker        │ (none — reads from chunk hash)                  │
│                          │                                                 │
│  STTWorker               │ STT_DEVICE (env via static.py)                  │
│                          │                                                 │
│  TranslateWorker         │ render_profile_id → render_profile.*            │
│                          │ SHARED_TIER_CONFIGS → translate tiers           │
│                          │ job fields (target_languages)                   │
│                          │                                                 │
│  TTSWorker               │ render_profile_id → render_profile.workflow.*   │
│                          │ voice_id → TTSVoicesDB → engine mapping         │
│                          │ providers → ProvidersDB → remote TTS config     │
│                          │ profiles.<id>.tts → engine, rate, volume, pitch │
│                          │                                                 │
│  OverlayChunkWorker      │ render_profile_id → render_profile.*            │
│                          │   subtitle, overlay, output_scale, logo,        │
│                          │   orientation, zoom, flip, background_blur      │
│                          │                                                 │
│  FinalConcatWorker       │ render_profile_id → render_engine, final_speed  │
│                          │ keep_job_output_artifacts (dynamic.py)          │
│                          │                                                 │
│  PublishWorker           │ target_channels → publish.channels.*            │
│                          │ defaults.upload_immediately                     │
│                          │ render_profile (thumbnail path)                 │
│                          │                                                 │
│  UploadQueueWorker       │ Manifest: platform, upload_window, schedule     │
│                          │ browser:profiles (profile reservation)          │
│                          │                                                 │
│  WatcherWorker           │ BILIBILI_TIER_CONFIG.source_scan                │
│                          │ target_channels per source                      │
│                          │ render_profile_id per source                    │
│                          │ voice_id per source                             │
│                          │                                                 │
│  RecoveryWorker          │ (reads all state, no direct config)             │
│  ObserverWorker          │ (reads metrics/worker state, no direct config)  │
│  WatermarkWorker         │ render_profile_id → get_render_profile()        │
└──────────────────────────┴─────────────────────────────────────────────────┘
```

---

## 18. Settings Change Impact Map (Ai thay đổi → Worker nào bị ảnh hưởng)

```
┌──────────────────────────────────────────────────────────────────────────────┐
│  SETTINGS CHANGE                  │ AFFECTED WORKERS                        │
├───────────────────────────────────┼─────────────────────────────────────────┤
│  BILIBILI_TIER_CONFIG.*           │ MetadataWorker, DownloadWorker,         │
│                                   │ WatcherWorker (source scan)             │
│                                   │                                         │
│  worker_profile_overrides.*       │ MetadataWorker, DownloadWorker          │
│                                   │                                         │
│  SHARED_TIER_CONFIGS              │ TranslateWorker, MetadataWorker         │
│                                   │ (title translation), ThumbnailVision    │
│                                   │                                         │
│  render_profiles.<id>.*           │ OverlayChunkWorker, TTSWorker,          │
│                                   │ FinalConcatWorker, TranslateWorker,     │
│                                   │ WatermarkWorker, WatcherWorker          │
│                                   │                                         │
│  profiles.<id>.tts.*              │ TTSWorker (engine, voice, rate, etc.)   │
│                                   │                                         │
│  tts_voices (DB)                  │ TTSWorker (engine routing)              │
│                                   │                                         │
│  providers (DB)                   │ TTSWorker (remote TTS config)           │
│                                   │                                         │
│  defaults.*                       │ JobInitWorker, PublishWorker            │
│                                   │                                         │
│  publish.channels.*               │ PublishWorker, UploadQueueWorker        │
│                                   │                                         │
│  pipeline_output.keep_*           │ FinalConcatWorker (cleanup behavior)    │
│                                   │                                         │
│  browser profiles (DB)            │ UploadQueueWorker (reservation),        │
│                                   │ DownloadWorker (cookie),                │
│                                   │ MetadataWorker (cookie)                 │
│                                   │                                         │
│  STT_DEVICE (env)                 │ STTWorker                               │
│                                   │                                         │
│  FFMPEG_PATH / SEVER_FFMPEG_PATH │ AudioChunkWorker, OverlayChunkWorker,   │
│                                   │ FinalConcatWorker, all FFmpeg users     │
└───────────────────────────────────┴─────────────────────────────────────────┘
```

---

## 19. Job Fields → Worker Config Chain

```
┌─────────────────────────────────────────────────────────────────────────────┐
│  JOB HASH FIELDS (Redis job:<id>)                                          │
│                                                                             │
│  render_profile_id ─────→ get_render_profile(id) ──→ OverlayChunkWorker    │
│                                           │           TTSWorker             │
│                                           │           FinalConcatWorker     │
│                                           │           TranslateWorker       │
│                                           │           WatermarkWorker       │
│                                           │                                │
│  voice_id ─────────────→ get_engine_for_voice(id) ──→ TTSWorker            │
│                          (TTSVoicesDB lookup)          engine selection     │
│                                                                             │
│  target_languages ────→ TranslateWorker (which langs to translate)          │
│                        MetadataWorker (which lang suffixes to create)      │
│                        TTSWorker (per-language queue: tts:<lang>)          │
│                                                                             │
│  target_channels ─────→ PublishWorker (which platforms to upload)           │
│                        WatcherWorker (publish routing)                      │
│                                                                             │
│  source_language ─────→ TranslateWorker (STT → translation)                 │
│                         TTSWorker (voice fallback for source lang)          │
│                                                                             │
│  thumbnail_path ──────→ PublishWorker (thumbnail for upload)                │
│                         WatcherWorker (thumbnail for video item)            │
│                                                                             │
│  series_title ────────→ MetadataWorker (title dedup cache)                 │
│                         FinalConcatWorker (series ordering)                 │
│                                                                             │
│  waiting_for_job_id ──→ PublishWorker (episode ordering/blocking)           │
│  waiting_for_episode ─→ PublishWorker (episode ordering)                    │
│                                                                             │
│  upload_immediately ──→ PublishWorker (skip schedule check)                 │
│                         (defaults.upload_immediately from config)           │
│                                                                             │
│  final_video_path ────→ PublishWorker (path to upload)                      │
│  local_video_path ────→ DownloadWorker → AudioChunkWorker chain             │
│                                                                             │
└─────────────────────────────────────────────────────────────────────────────┘
```

---

## 20. Segment Fields → Worker Config Chain

```
┌─────────────────────────────────────────────────────────────────────────────┐
│  SEGMENT HASH FIELDS (Redis segment:<job_id>:<chunk_idx>:<seg_idx>)        │
│                                                                             │
│  audio_path ──────────→ STTWorker (speech-to-text input)                    │
│  transcript ──────────→ TranslateWorker (text to translate)                 │
│  translation:<lang> ──→ TTSWorker (text to synthesize per lang)             │
│  tts_audio:<lang> ────→ OverlayChunkWorker (TTS audio to overlay)          │
│  rendered_chunk_path ─→ FinalConcatWorker (final segment to concat)        │
│  words ──────────────→ OverlayChunkWorker (word-level subtitle timing)     │
│                                                                             │
│  Per-language queues:                                                       │
│  translate:<lang> ────→ TranslateWorker (per-language queue)                │
│  tts:<lang> ──────────→ TTSWorker (per-language queue)                     │
│                                                                             │
│  Segment readiness:                                                         │
│  stage_readiness.check_stage_readiness() determines when a stage can       │
│  start based on required upstream fields being present.                     │
│  Key fields checked: transcript, translation:<lang>, tts_audio:<lang>       │
└─────────────────────────────────────────────────────────────────────────────┘
```
