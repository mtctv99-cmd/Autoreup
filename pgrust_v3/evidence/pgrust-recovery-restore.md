# Worker recovery and backup/restore on the selected pgrust engine

WSL2 local lab, 2026-12-23. Source and restore target both reported `PostgreSQL 18.6 (pgrust 0.4-beta, build 20911cc)`; original cluster applied migrations `0001`–`0015`. Official generic Linux release archive SHA-256 verified against its release manifest: `9a53fdc039ca338808702641369b0ac7d6c163124f76f2bfd21860b0be9fb7bb`. `pg_dump` and `pg_restore` 18.7 were client tools only, not the DB engine.

- **Worker recovery:** `SIGKILL` after FFmpeg wrote an overlay file and before its completion commit. Worker replacement finished both `vi` and `en` lanes of a 4-second silent fixture plus its independent thumbnail. The same task recorded `expired:1` and `succeeded:2`; stale completion got HTTP 409. Two final MP4s, full MP4 decode, 10 current artifact hashes verified and zero active leases.
- **Backup/restore:** With writes stopped, copied the artifact workspace and ran `pg_dump -Fc`. `pg_restore --exit-on-error --single-transaction` restored to a fresh `initdb` cluster. Seven tables matched row-for-row (jobs, lanes, tasks, attempts, receipts, events, and artifacts); all 10 referenced files matched size and SHA-256. Ran another two-lane job and thumbnail on the restored cluster: 20 artifacts verified, zero active leases.
- The first combined run reached `ready_local` before the independent thumbnail finished. Updated the rehearsal to wait for both signals. The final run exited `0` with all checks enabled.

Re-run from WSL2 using a local engine release directory, Linux `control_plane` binary built with `cargo build --locked -p control_plane --bin control_plane`, and matching PostgreSQL 18 client binaries:

```sh
python3 -I -B scripts/verify_pgrust_recovery.py \
  --engine-bin /path/to/pgrust/bin \
  --control-plane /path/to/control_plane \
  --pg-client-bin /path/to/pg18/bin
```

This test owns both loopback instances, uses synthetic media, and removes temporary clusters on exit. No production access or uploads. Does not prove DB crash/WAL recovery, point-in-time recovery, live-write backups, long-running throughput, AI quality, or frontend parity.
