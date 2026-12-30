#!/usr/bin/env python3
"""Explicit, fail-closed launcher for the packaged upload worker."""
import argparse
import json
import os
from pathlib import Path
import sys


def absolute_file(value):
    path = Path(value)
    if not path.is_absolute() or not path.is_file():
        raise ValueError("expected an absolute existing file")
    return path


def executable(value):
    path = absolute_file(value)
    if os.name != "nt" and not os.access(path, os.X_OK):
        raise ValueError("executable permission required")
    return path


def outside(path, root):
    if path.resolve().is_relative_to(root.resolve()):
        raise ValueError("configuration and ledger must be outside artifact root")


def command(env, once=False):
    mode = env.get("PGRUST_UPLOAD_MODE", "disabled")
    if mode not in ("disabled", "dry-run", "live"):
        raise ValueError("invalid upload mode")
    if mode == "disabled":
        return mode, []
    root = Path(__file__).resolve().parents[1]
    worker = executable(env.get("PGRUST_UPLOAD_WORKER_BIN", str(root / "bin/upload_worker")))
    if not env.get("PGRUST_DATABASE_URL", "").startswith(("postgres://", "postgresql://")):
        raise ValueError("database URL required")
    args = [str(worker)]
    operator_only = env.get("PGRUST_UPLOAD_OPERATOR_ONLY", "false")
    if operator_only not in ("true", "false"):
        raise ValueError("invalid operator-only setting")
    if operator_only == "true":
        args.append("--operator-only")
    if once:
        args.append("--once")
    if mode == "dry-run":
        return mode, args + ["--dry-run"]
    if env.get("PGRUST_UPLOAD_LIVE_CONFIRM") != "I_ACCEPT_LIVE_UPLOAD":
        raise ValueError("explicit live confirmation required")
    config = absolute_file(env.get("PGRUST_SEVER_CONFIG", ""))
    artifacts = Path(env.get("PGRUST_ARTIFACT_ROOT", ""))
    if not artifacts.is_absolute() or not artifacts.is_dir():
        raise ValueError("artifact root required")
    outside(config, artifacts)
    data = json.loads(config.read_text(encoding="utf-8"))
    if data.get("enabled") is not True or type(data.get("port")) is not int or not 1 <= data["port"] <= 65535:
        raise ValueError("enabled gateway configuration required")
    ledger = Path(data.get("ledger", ""))
    if not ledger.is_absolute() or not ledger.parent.is_dir():
        raise ValueError("absolute ledger with existing parent required")
    outside(ledger, artifacts)
    if not env.get("SEVER_API_KEY"):
        raise ValueError("gateway credential required")
    timeout = int(env.get("PGRUST_UPLOAD_ADAPTER_TIMEOUT", "300"))
    ttl = int(env.get("PGRUST_PROFILE_LEASE_TTL", "420"))
    if not 5 <= timeout <= 3600 or ttl < timeout + 60:
        raise ValueError("invalid adapter timeout or profile lease TTL")
    python = executable(env.get("PGRUST_UPLOAD_PYTHON", sys.executable))
    bridge = absolute_file(str(root / "crates/delivery/sever_upload.py"))
    return mode, args + ["--live", "--adapter-cmd", str(python), "--adapter-arg", str(bridge),
                         "--adapter-timeout", str(timeout), "--profile-lease-ttl", str(ttl)]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--once", action="store_true")
    options = parser.parse_args()
    try:
        mode, args = command(os.environ, options.once)
    except (ValueError, OSError, TypeError):
        print("upload launcher preflight failed; check deployment settings", file=sys.stderr)
        return 2
    print(json.dumps({"mode": mode, "check": options.check}), flush=True)
    if options.check or not args:
        return 0
    os.environ.pop("PGRUST_SEVER_WORKER_LIVE", None)
    os.execv(args[0], args)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
