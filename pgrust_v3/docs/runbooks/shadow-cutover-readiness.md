# Shadow & Cutover Readiness Report (`pgrust_v3`)

Date: 2026-12-23
Target: Autoreup V2 (`pgrust_v3/`)
Production Deployment Status: **NOT DEPLOYED** (requires explicit operator authorization; `192.168.1.117` untouched).

## 1. Readiness Gates Verified in Local Lab
- **Schema & Migrations (`0001`..`0015`)**: Verified on PostgreSQL 16 (both local Docker PG and isolated `--network=none` P0 Linux container) with SHA-256 `schema_migrations` checksums and `v_pgrust_schema_version = 15`.
- **Legacy Migration Dry-Run (`T20`)**: `scripts/migrate_legacy_to_pg.py` verified against `Autoreup/sever/data/sever.db` (`tts_voices=4`, `providers=0`, `jobs=0`) and synthetic SQLite/manifest fixtures with automatic secret scrubbing.
- **Correctness & Durability**: `83/83` Rust workspace tests + `25` Windows Python tests + `5` Python SDK tests + `2` WSL2 OpenCV/STT tests passed.
- **Safety Boundaries**:
  - `Publish` & live upload adapters are disabled / dry-run only (`DryRunUploadAdapter`).
  - `192.168.1.117` (`:18080`, `:20128`, DB, Redis) never contacted.
  - SSRF, path traversal, auth role separation, and secret redaction verified (`T19`).

## 2. Recommended Shadow Rollout Sequence (Blocked Pending Local Gates)
1. Keep PostgreSQL 16 as the comparison baseline. On `malisper/pgrust` v0.4-beta build `20911cc`, local runs cover [render worker death and logical backup/restore](../../evidence/pgrust-recovery-restore.md) and [DB process death and a 60-job durable queue load](../../evidence/pgrust-durable-queue.md). These runs do not replace extended mixed-workload acceptance or testing more worker failure points. Do not run `migrate_legacy_to_pg.py --apply` on a deployed instance during this phase.
2. In the local lab, compare `sever_v2` snapshot `b79b545` and V2 on the same authorized fixtures. Require acceptable transcript/cue timing, native frame and A/V output, and no missing or duplicate work across worker/DB restarts. Verify actual frontend screens and run 50–100 mixed jobs with durable leases, media workers, and scripted provider failures. Measure per-stage wait/run time, throughput, RSS/VRAM, and disk pressure. Only after those gates and separate approval, consider read-only shadow alongside production.
3. Compare job progress, transcript/translation/TTS outputs, and rendered final artifacts (`ffprobe` + decode validation + duration/audio-level checks) on a shadow batch.
4. Enable dry-run delivery planning (`delivery_items` + `outbox`) and verify `Unknown` reconciliation before enabling live uploaders one channel at a time.

## 3. Rollback Procedure
- Stop V2 workers cleanly via `POST /agent/drain` (`draining_all=true`), leaving legacy Python workers untouched.
- Retain PostgreSQL `pg_dump` and `attempts/` artifacts until shadow/cutover validation concludes.
