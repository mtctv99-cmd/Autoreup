# Autoreup V2 (`pgrust_v3`) Operations Runbook

## 1. Local PostgreSQL Startup & Migration Verification
- Ensure PostgreSQL 16+ is running and `DATABASE_URL` points to the target instance (never production `192.168.1.117` from local lab).
- Migrations `0001`..`0015` are embedded in `control_plane::store::postgres::migrations` and verified via `schema_migrations` SHA-256 checksums and `v_pgrust_schema_version = 15`.

## 2. Authentication & Security Boundaries
- Operator routes (`/api/v2/*`, `/v1/*`, `/agent/*`, `/internal/reaper/run`, `/internal/gc/artifacts`) require `Authorization: Bearer <64-hex>` or `X-API-Key: <64-hex>` matching the operator token.
- Worker routes (`/internal/workers/*`) require the distinct 64-hex worker token; role cross-use returns `403 Forbidden`.
- Provider secrets (`provider_configs.secret_ref`) are referenced by environment key only and scrubbed by `domain::security::redact_secrets`.

## 3. Common Operator Actions
- **Pause / Drain**: `POST /v1/jobs/pause` or `POST /agent/drain` (live leases finish or expire safely via fencing tokens; `CLAIM_TASKS_SQL` stops issuing new leases immediately).
- **Cancel Job**: `POST /v1/jobs/cancel` or `POST /api/v2/jobs/{job_id}/cancel` cancels pending/leased tasks, marks open `task_attempts` cancelled, releases held GPU/NVENC slots, and sets job `cancelled`.
- **Stage Rollback**: `POST /agent/rollback` bumps `stage_revisions` for the target lane + downstream stages only (preserving sibling language lanes) and fences out any stale in-flight workers.
- **Orphan Artifact GC**: `POST /internal/gc/artifacts` with `{"grace_period_secs": 300, "dry_run": true}` previews unreferenced files outside `v_referenced_artifact_keys` before deletion.
- **Stuck Delivery Reconciliation**: Items in `delivery_items.state = 'unknown'` are reconciled via `adapter.reconcile()` first—never blindly re-submitted.

## 4. Backup & Restore
- Stop writes to both the DB and artifact workspace, then capture `pg_dump --format=custom` and a copy of the artifact root (`attempts/`). Use PostgreSQL 18 clients for `pgrust` v0.4-beta.
- Restore into a clean cluster with `pg_restore --exit-on-error --single-transaction`. Verify the schema and compare restored files against a `v_current_artifacts` export using `scripts/verify_artifact_backup.py` before starting workers. GC dry-run finds orphan files; it does not verify referenced files.
- See [WSL2 recovery and restore evidence](../../evidence/pgrust-recovery-restore.md) for the tested procedure and limits.
