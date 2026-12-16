#!/usr/bin/env python3
"""Online SQLite + Redis RDB backup with restore verification.

Usage:
  python scripts/ops_backup.py backup [--keep 7]
  python scripts/ops_backup.py verify [--backup-dir DIR]
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

import redis

ROOT = Path.cwd() if (Path.cwd() / "sever").is_dir() else Path(__file__).resolve().parents[1]
def _default_db_path() -> Path:
    explicit = os.environ.get("SEVER_DB_PATH")
    if explicit:
        return Path(explicit)
    for rel in ("sever/data/sever.db", "data/sever.db"):
        candidate = ROOT / rel
        if candidate.is_file() and candidate.stat().st_size > 0:
            return candidate
    return ROOT / "sever/data/sever.db"

DB_PATH = _default_db_path()
BACKUP_ROOT = Path(os.environ.get("SEVER_BACKUP_DIR", ROOT.parent / "backups" / "automated"))


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _redis_client() -> redis.Redis:
    return redis.from_url(os.environ.get("REDIS_URL", "redis://127.0.0.1:6379/0"))


def backup(keep: int = 7) -> Path:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    dest_dir = BACKUP_ROOT / stamp
    dest_dir.mkdir(parents=True, exist_ok=False)
    manifest: dict[str, object] = {"created_at": datetime.now(timezone.utc).isoformat(), "files": {}}

    # SQLite online backup (WAL-safe) then integrity check.
    if DB_PATH.is_file():
        db_dest = dest_dir / "sever.db"
        src = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)
        dst = sqlite3.connect(db_dest)
        with dst:
            src.backup(dst)
        src.close()
        integrity = dst.execute("PRAGMA integrity_check").fetchone()[0]
        dst.close()
        if integrity != "ok":
            raise RuntimeError(f"SQLite backup integrity_check={integrity}")
        manifest["files"]["sever.db"] = {"size": db_dest.stat().st_size, "sha256": _sha256(db_dest), "integrity": integrity}
    else:
        manifest["sqlite_skipped"] = f"missing {DB_PATH}"

    # Redis RDB: export over the Redis protocol (works even when /var/lib/redis is unreadable by this user).
    rdb_dest = dest_dir / "dump.rdb"
    cli = shutil.which("redis-cli")
    if not cli:
        raise RuntimeError("redis-cli unavailable for RDB export")
    proc = subprocess.run(
        [cli, "-h", os.environ.get("REDIS_HOST", "127.0.0.1"),
         "-p", os.environ.get("REDIS_PORT", "6379"), "--rdb", str(rdb_dest)],
        capture_output=True, text=True, timeout=300,
    )
    if proc.returncode != 0 or not rdb_dest.is_file() or rdb_dest.stat().st_size == 0:
        raise RuntimeError(f"redis-cli --rdb failed: {proc.stderr[:200]}")
    manifest["files"]["dump.rdb"] = {"size": rdb_dest.stat().st_size, "sha256": _sha256(rdb_dest)}
    (dest_dir / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    verify(dest_dir)

    dirs = sorted(p for p in BACKUP_ROOT.iterdir() if p.is_dir() and (p / "manifest.json").is_file())
    for old in dirs[:-keep] if keep > 0 else []:
        shutil.rmtree(old, ignore_errors=True)
    print(f"BACKUP_OK {dest_dir}")
    return dest_dir


def verify(backup_dir: Path | None = None) -> None:
    if backup_dir is None:
        dirs = sorted(p for p in BACKUP_ROOT.iterdir() if p.is_dir() and (p / "manifest.json").is_file())
        if not dirs:
            raise RuntimeError(f"no backup under {BACKUP_ROOT}")
        backup_dir = dirs[-1]
    manifest = json.loads((backup_dir / "manifest.json").read_text(encoding="utf-8"))
    for name, meta in (manifest.get("files") or {}).items():
        path = backup_dir / name
        if not path.is_file():
            raise RuntimeError(f"missing {path}")
        if path.stat().st_size != meta.get("size") or _sha256(path) != meta.get("sha256"):
            raise RuntimeError(f"checksum mismatch {name}")
    db_file = backup_dir / "sever.db"
    if db_file.is_file():
        with tempfile.TemporaryDirectory() as tmp:
            restored = Path(tmp) / "restored.db"
            shutil.copy2(db_file, restored)
            conn = sqlite3.connect(restored)
            ok = conn.execute("PRAGMA integrity_check").fetchone()[0]
            tables = conn.execute("SELECT count(*) FROM sqlite_master WHERE type='table'").fetchone()[0]
            conn.close()
            if ok != "ok" or tables < 1:
                raise RuntimeError(f"SQLite restore check failed integrity={ok} tables={tables}")
            print(f"SQLITE_RESTORE_OK tables={tables}")
    rdb_file = backup_dir / "dump.rdb"
    if rdb_file.is_file():
        checker = shutil.which("redis-check-rdb")
        if checker:
            proc = subprocess.run([checker, str(rdb_file)], capture_output=True, text=True, timeout=60)
            if proc.returncode != 0:
                raise RuntimeError(f"redis-check-rdb failed: {proc.stderr[:200]}")
            print("REDIS_RDB_CHECK_OK")
        else:
            print(f"REDIS_RDB_BYTES={rdb_file.stat().st_size} (redis-check-rdb not installed)")
    print(f"VERIFY_OK {backup_dir}")


def main() -> None:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("backup")
    b.add_argument("--keep", type=int, default=7)
    v = sub.add_parser("verify")
    v.add_argument("--backup-dir", type=Path)
    args = parser.parse_args()
    if args.cmd == "backup":
        backup(args.keep)
    else:
        verify(args.backup_dir)


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:  # noqa: BLE001
        print(f"BACKUP_FAILED: {exc}", file=sys.stderr)
        raise SystemExit(1)
