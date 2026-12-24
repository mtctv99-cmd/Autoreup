#!/usr/bin/env python3
"""Parallel backup: export Autoreup V2 PostgreSQL (primary) to SQLite mirror + pg_dump.gz.

Read-only against Postgres. Never stores secrets; connects via `docker exec`.
"""
from __future__ import annotations

import argparse
import gzip
import json
import sqlite3
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

TABLES = [
    "jobs",
    "job_language_states",
    "chunks",
    "chunk_language_states",
    "series",
    "discovery_cursors",
    "discovery_items",
    "provider_configs",
    "tts_voices",
    "browser_profiles",
    "config_versions",
    "active_config",
    "stage_tasks",
    "artifacts",
]


def psql_json_rows(container: str, db: str, user: str, table: str) -> list[dict]:
    sql = f"SELECT COALESCE(json_agg(t), '[]'::json) FROM (SELECT * FROM {table}) t;"
    out = subprocess.check_output(
        ["docker", "exec", "-i", container, "psql", "-U", user, "-d", db, "-Atc", sql],
        text=True,
    ).strip()
    return json.loads(out or "[]")


def write_sqlite_mirror(sqlite_path: Path, container: str, db: str, user: str) -> dict[str, int]:
    tmp = sqlite_path.with_suffix(".tmp")
    tmp.unlink(missing_ok=True)
    con = sqlite3.connect(tmp)
    counts: dict[str, int] = {}
    try:
        con.execute("PRAGMA journal_mode=WAL;")
        con.execute(
            "CREATE TABLE IF NOT EXISTS _backup_meta (table_name TEXT PRIMARY KEY, row_count INTEGER, backed_up_at TEXT)"
        )
        now = datetime.now(timezone.utc).isoformat()
        for table in TABLES:
            rows = psql_json_rows(container, db, user, table)
            counts[table] = len(rows)
            con.execute(f"DROP TABLE IF EXISTS {table}")
            if not rows:
                con.execute(f"CREATE TABLE {table} (payload_json TEXT)")
            else:
                cols = list(rows[0].keys())
                col_defs = ", ".join(f'"{c}" TEXT' for c in cols)
                con.execute(f"CREATE TABLE {table} ({col_defs})")
                placeholders = ", ".join("?" for _ in cols)
                col_names = ", ".join(f'"{c}"' for c in cols)
                values = []
                for r in rows:
                    values.append(
                        tuple(
                            None
                            if r.get(c) is None
                            else (
                                json.dumps(r[c], ensure_ascii=False)
                                if isinstance(r[c], (dict, list))
                                else str(r[c])
                            )
                            for c in cols
                        )
                    )
                con.executemany(
                    f"INSERT INTO {table} ({col_names}) VALUES ({placeholders})", values
                )
            con.execute(
                "INSERT OR REPLACE INTO _backup_meta (table_name, row_count, backed_up_at) VALUES (?, ?, ?)",
                (table, len(rows), now),
            )
        con.commit()
    finally:
        con.close()
    tmp.replace(sqlite_path)
    return counts


def write_pg_dump_gz(out_path: Path, container: str, db: str, user: str) -> int:
    tmp = out_path.with_suffix(".tmp")
    proc = subprocess.Popen(
        ["docker", "exec", container, "pg_dump", "-U", user, "-d", db, "--no-owner"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    assert proc.stdout is not None
    with gzip.open(tmp, "wb") as gz:
        while chunk := proc.stdout.read(65536):
            gz.write(chunk)
    stderr = proc.stderr.read().decode("utf-8", "replace") if proc.stderr else ""
    rc = proc.wait()
    if rc != 0:
        tmp.unlink(missing_ok=True)
        raise RuntimeError(f"pg_dump failed rc={rc}: {stderr}")
    tmp.replace(out_path)
    return out_path.stat().st_size


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--container", default="pgrust-v3-prod-pg")
    parser.add_argument("--db", default="pgrust_prod")
    parser.add_argument("--user", default="pgrust")
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=Path("/media/reup/Data_sv4/SVRV/autoreup_v2/backup/daily"),
    )
    parser.add_argument("--keep", type=int, default=7)
    args = parser.parse_args()

    args.out_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    mirror_latest = args.out_dir / "pgrust_mirror_latest.sqlite3"
    dump_file = args.out_dir / f"pgrust_{stamp}.sql.gz"

    counts = write_sqlite_mirror(mirror_latest, args.container, args.db, args.user)
    dump_bytes = write_pg_dump_gz(dump_file, args.container, args.db, args.user)

    # Rotate old pg_dump archives
    dumps = sorted(args.out_dir.glob("pgrust_*.sql.gz"))
    for old in dumps[: max(0, len(dumps) - args.keep)]:
        old.unlink(missing_ok=True)

    print(
        json.dumps(
            {
                "ok": True,
                "sqlite_mirror": str(mirror_latest),
                "sqlite_bytes": mirror_latest.stat().st_size,
                "pg_dump": str(dump_file),
                "pg_dump_bytes": dump_bytes,
                "total_rows": sum(counts.values()),
                "tables": counts,
            },
            ensure_ascii=False,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
