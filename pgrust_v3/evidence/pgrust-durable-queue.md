# pgrust as the V2 job queue: DB crash and concurrent media load

2026-12-23, WSL2. Both server starts reported `pgrust 0.4-beta, build 20911cc` (PostgreSQL 18.6 protocol). Fresh isolated loopback cluster with migrations 0001–0015, `fsync=on`, `synchronous_commit=on`, `full_page_writes=on`. No Redis connection or production access.

| Check | Measured result |
|---|---|
| DB crash during a write | Explicit checkpoint, then job/source commit and audio lease. A separate open transaction changed the job title without committing. Sent `SIGKILL` to the isolated DB process group and restarted the same data directory without restoring a backup. Committed title and receipt survived; uncommitted title did not. Replaying the original commit returned its original response. The interrupted lease expired, a replacement finished the job, and a stale commit returned 409. |
| Concurrent queue | 60 additional 4-second synthetic silent MP4 jobs with 1–3 chunks and 1–2 lanes, 6 concurrent Python workers running actual FFmpeg stages. Drained 630 new tasks in 20.95 s (excludes intake and output verification). Sampled aggregate PostgreSQL process RSS peaked at 538.1 MiB; shared pages may be counted more than once. |
| Final integrity | Including the recovered job: 61 jobs, 642 tasks and matching receipts, exactly one successful attempt per task, 92 fully decoded final videos, 61 thumbnails, 520 registered files matched by size and SHA-256 (37.3 MiB), zero pending/failed/leased tasks. |

First run found an engine compatibility bug: `/jobs/progress` returned HTTP 501 (`gravity` planner `D1108`) under load with the per-job LATERAL view. Replaced the list query with a single grouped task aggregate, preserving effective revision filters and legacy counts. Unchanged DB schema; full rerun exited 0. Formatting and 19 Windows HTTP tests passed. The offline PostgreSQL 16 comparison gate passed in 75.41 s: 83 Rust tests (including 30 DB integration tests) and 5 Python SDK tests.

```sh
cargo build --locked -p control_plane --bin control_plane
python3 -I -B scripts/verify_pgrust_queue.py \
  --engine-bin /path/to/pgrust/bin \
  --control-plane /path/to/control_plane
```

**Decision:** pgrust can replace Redis for the tested V2 queue, leases, stage progress and completion receipts. This is not a drop-in replacement for the production Redis deployment. The test is a short throughput run, not an hours-long soak; silent fixtures do not call STT/translation/TTS providers. No comparative throughput claim versus Redis. Production parity still needs an extended mixed workload with real speech/provider failures, watcher/quota/delivery state coverage, and frontend acceptance. Process-crash recovery is not proof of power-loss or storage failure recovery.
