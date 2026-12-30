#!/usr/bin/env python3
"""Explicit offline FunASR startup and bounded readiness validation."""
import argparse
import json
import os
from pathlib import Path
import sys
import time
import urllib.request


def settings(env):
    enabled = env.get("PGRUST_FUNASR_ENABLED", "0")
    if enabled not in ("0", "1"):
        raise ValueError("PGRUST_FUNASR_ENABLED must be 0 or 1")
    if enabled == "0":
        return None
    paths = {}
    for name in ("MODEL", "VAD_MODEL", "PUNC_MODEL", "ARTIFACT_ROOT"):
        path = Path(env.get("PGRUST_FUNASR_" + name, ""))
        if not path.is_absolute() or not path.is_dir():
            raise ValueError("absolute existing directory required for " + name)
        paths[name.lower()] = str(path.resolve(strict=True))
    for name in ("model", "vad_model", "punc_model"):
        for required in ("config.yaml", "configuration.json", "model.pt"):
            if not (Path(paths[name]) / required).is_file():
                raise ValueError("incomplete local model snapshot " + name)
    python = Path(env.get("PGRUST_FUNASR_PYTHON", ""))
    if not python.is_absolute() or not python.is_file() or not os.access(python, os.X_OK):
        raise ValueError("absolute executable FunASR Python required")
    port = int(env.get("PGRUST_FUNASR_PORT", "18181"))
    ncpu = int(env.get("PGRUST_FUNASR_NCPU", "2"))
    timeout = int(env.get("PGRUST_FUNASR_START_TIMEOUT", "180"))
    if not 1 <= port <= 65535 or not 1 <= ncpu <= 64 or not 1 <= timeout <= 600:
        raise ValueError("invalid port, ncpu or readiness deadline")
    return dict(paths=paths, python=str(python), port=port, ncpu=ncpu, timeout=timeout)


def command(config):
    args = [config["python"], "-m", "python_worker_sdk.funasr_service",
            "--host", "127.0.0.1", "--port", str(config["port"]),
            "--device", "cpu", "--ncpu", str(config["ncpu"])]
    for name, value in config["paths"].items():
        args += ["--" + name.replace("_", "-"), value]
    return args


def validate_health(body, config):
    expected = dict(engine="funasr_local", ready=True, vad=True, punctuation=True,
                    sentence_timestamp=True, batch_size_s=30, device="cpu",
                    ncpu=config["ncpu"], max_concurrency=1,
                    artifact_root=config["paths"]["artifact_root"])
    if not isinstance(body, dict) or any(type(body.get(k)) is not type(v) or body.get(k) != v for k, v in expected.items()):
        raise ValueError("FunASR readiness identity mismatch")
    if body.get("models") != {k: v for k, v in config["paths"].items() if k != "artifact_root"}:
        raise ValueError("FunASR readiness model paths mismatch")


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise ValueError("FunASR readiness redirect mismatch")


def wait_ready(config):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    deadline = time.monotonic() + config["timeout"]
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ValueError("FunASR readiness deadline exceeded")
        try:
            url = "http://127.0.0.1:{}/health".format(config["port"])
            with opener.open(url, timeout=min(2, remaining)) as response:
                body = json.loads(response.read(65537))
            validate_health(body, config)
            return
        except (OSError, ValueError) as error:
            if isinstance(error, ValueError) and "mismatch" in str(error):
                raise
            time.sleep(min(0.25, max(0, deadline - time.monotonic())))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--wait-ready", action="store_true")
    args = parser.parse_args(argv)
    try:
        config = settings(os.environ)
        if config is None:
            if args.wait_ready:
                raise ValueError("FunASR is disabled")
            print("FunASR disabled")
            return 0
        if args.wait_ready:
            worker_root = os.environ.get("PGRUST_ARTIFACT_ROOT")
            if worker_root and str(Path(worker_root).resolve(strict=True)) != config["paths"]["artifact_root"]:
                raise ValueError("worker and FunASR artifact roots mismatch")
            wait_ready(config)
        else:
            os.chdir(Path(__file__).resolve().parents[1])
            os.execv(config["python"], command(config))
        return 0
    except (OSError, ValueError) as error:
        print("FunASR startup rejected " + str(error), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
