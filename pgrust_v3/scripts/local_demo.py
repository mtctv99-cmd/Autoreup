"""Run and time PgRust's local graph against the same FFmpeg work without a scheduler."""

import argparse
import contextlib
import http.client
import json
import math
import os
from pathlib import Path
import re
import secrets
import shutil
import socket
import statistics
import subprocess
import sys
import tempfile
import time
from uuid import uuid4


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def require_ready(progress, expected_tasks):
    if (progress.get("status") != "ready_local" or progress.get("done_tasks") != expected_tasks
            or any(progress.get(key) != 0 for key in ("pending_tasks", "leased_tasks", "failed_tasks"))):
        raise RuntimeError(f"Job did not finish cleanly: {progress}")


def require_same_media(first, second):
    if first != second:
        raise RuntimeError("Benchmark outputs differ in metadata or decoded media")


def request(port, method, path, payload=None, *, token=None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        headers = {"Content-Type": "application/json"} if payload is not None else {}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        conn.request(method, path, json.dumps(payload) if payload is not None else None, headers)
        res = conn.getresponse()
        raw = res.read(1_000_001)
        if len(raw) > 1_000_000 or res.status not in (200, 201, 204):
            raise RuntimeError(f"{method} {path} returned {res.status}: {raw[:500]!r}")
        return res.status, json.loads(raw) if raw else None
    finally:
        conn.close()


@contextlib.contextmanager
def control_plane(binary, scratch, database_url=None, *, artifact_root=None, allow_loopback=None):
    env = {k: v for k, v in os.environ.items() if k in {"SYSTEMROOT", "WINDIR", "PATH", "TEMP", "TMP"}}
    env["PGRUST_BIND"] = "127.0.0.1:0"
    operator = worker = None
    if database_url is not None:
        operator, worker = secrets.token_hex(32), secrets.token_hex(32)
        env.update(PGRUST_OPERATOR_TOKEN=operator, PGRUST_WORKER_TOKEN=worker)
        env["PGRUST_DATABASE_URL"] = database_url
        env["PGRUST_ARTIFACT_ROOT"] = str(artifact_root or scratch)
    else:
        env["PGRUST_STORE"] = "memory"
    with (scratch / "control.log").open("w+b") as log:
        proc = subprocess.Popen([str(binary)], cwd=scratch, env=env, stdout=log, stderr=log)
        try:
            match = None
            for _ in range(200):
                log.seek(0)
                text = log.read(1024).decode(errors="replace")
                match = re.search(r"control_plane \((memory|postgres)\) listening on http://127\.0\.0\.1:(\d+)", text)
                if match or proc.poll() is not None:
                    break
                time.sleep(0.05)
            if match is None or int(match[2]) == 0:
                raise RuntimeError(f"Control plane failed to bind: {text[:500]}")
            port = int(match[2])
            if allow_loopback is not None:
                allow_loopback.add(("127.0.0.1", port))
            request(port, "GET", "/health")
            yield port, match[1], operator, worker
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)


class DirectContext:
    is_aborted = False

    def register_process(self, proc):
        pass


def direct(worker, chunks):
    from python_worker_sdk.models import ClaimedTask

    def run(task_id, stage, chunk, payload):
        task = ClaimedTask(task_id, "fixture", stage, "vi" if task_id > 1 else "", chunk, None,
                           str(task_id), 0, str(uuid4()), 1, 60, 0, 0, payload)
        return worker(task, DirectContext()).artifacts

    source = {"source_path": "fixture.mp4", "num_chunks": chunks}
    run(1, "job_init", None, source)
    inputs = [run(i + 2, "overlay_chunk", i, source)["path"] for i in range(chunks)]
    return run(chunks + 2, "final_concat", None, {"inputs": inputs})["path"]


def scheduled(port, worker, chunks, operator_token, worker_token):
    from python_worker_sdk.client import ControlPlaneClient
    from python_worker_sdk.local_media import LOCAL_STAGES
    from python_worker_sdk.models import WorkerConfig
    from python_worker_sdk.runner import WorkerRunner

    class Client(ControlPlaneClient):
        def __init__(self):
            super().__init__(f"http://127.0.0.1:{port}")
            self.final = None
            self.stages = []

        def _post_json(self, path, payload):
            status, response = request(port, "POST", path, payload, token=worker_token)
            if path == "/internal/workers/claim":
                self.stages.extend(t["stage"] for t in (response or {}).get("tasks", []))
            if path == "/internal/workers/commit" and payload["artifacts"].get("kind") == "finalized":
                self.final = payload["artifacts"]["path"]
            return status, response or {}

    job = "demo-" + uuid4().hex
    status, _ = request(port, "POST", "/v1/jobs", {
        "job_id": job, "source_url": "fixture.mp4", "target_languages": ["vi"], "num_chunks": chunks,
    }, token=operator_token)
    if status != 201:
        raise RuntimeError("Job intake did not return 201")
    client = Client()
    runner = WorkerRunner(client=client, config=WorkerConfig("local-demo", list(LOCAL_STAGES)), handler=worker)
    for _ in range(chunks + 3):
        if not runner.run_once():
            break
    _, progress = request(port, "GET", "/jobs/progress", token=operator_token)
    require_ready(next((r for r in progress if r["job_id"] == job), {}), chunks + 2)
    if client.stages != ["job_init", *(["overlay_chunk"] * chunks), "final_concat"] or not client.final:
        raise RuntimeError(f"Unexpected local graph: {client.stages}")
    return client.final


def verify_media(path, ffmpeg, ffprobe, *, captions_expected=True):
    probe = subprocess.run([ffprobe, "-v", "error", "-show_entries",
                            "format=duration:stream=codec_name,codec_type,width,height,r_frame_rate",
                            "-of", "json", str(path)], capture_output=True, text=True, check=True, timeout=20)
    info = json.loads(probe.stdout)
    streams = info["streams"]
    duration = float(info["format"]["duration"])
    video = streams[0] if streams else {}
    if ([s["codec_type"] for s in streams] != ["video", "audio"] + (["subtitle"] if captions_expected else [])
            or [s["codec_name"] for s in streams] != ["h264", "aac"] + (["mov_text"] if captions_expected else [])
            or (video.get("width"), video.get("height"), video.get("r_frame_rate")) != (320, 180, "24/1")
            or not math.isfinite(duration) or abs(duration - 4) > 0.15):
        raise RuntimeError(f"Unexpected final video: {info}")
    hashes = subprocess.run([ffmpeg, "-v", "error", "-xerror", "-i", str(path), "-map", "0:v:0",
                             "-map", "0:a:0", "-f", "streamhash", "-hash", "sha256", "-"],
                            capture_output=True, text=True, check=True, timeout=20).stdout.strip().splitlines()
    if len(hashes) != 2 or not all(re.search(r"SHA256=[\da-f]{64}$", h) for h in hashes):
        raise RuntimeError("Full decode did not return both stream hashes")
    captions = ""
    if captions_expected:
        captions = subprocess.check_output([ffmpeg, "-v", "error", "-xerror", "-i", str(path),
                                            "-map", "0:s:0", "-f", "srt", "-"], text=True, timeout=20).strip()
        if not captions:
            raise RuntimeError("Final subtitle stream has no cues")
    return {"duration": duration, "streams": streams, "video": hashes[0], "audio": hashes[1], "captions": captions}


def benchmark(args, published):
    from python_worker_sdk.local_media import LocalMediaWorker

    times = {"direct": [], "pgrust": []}
    reference = None
    with tempfile.TemporaryDirectory(prefix="pgrust-demo-") as temporary:
        scratch = Path(temporary).resolve()
        database_url = (f"postgres://demo:local_fixture_only@127.0.0.1:{args.fixture_postgres_port}/demo"
                        if args.fixture_postgres_port else None)
        artifact_root = scratch / "scheduled"
        artifact_root.mkdir()
        with control_plane(args.binary.resolve(strict=True), scratch, database_url, artifact_root=artifact_root) as (port, backend, operator, worker_token):
            if database_url and backend != "postgres":
                raise RuntimeError("Fixture database did not start in durable mode")
            for run in range(args.repeat + 1):
                order = ("direct", "pgrust") if run % 2 == 0 else ("pgrust", "direct")
                for arm in order:
                    work = artifact_root if arm == "pgrust" else scratch / f"{run}-direct"
                    work.mkdir(exist_ok=True)
                    worker = LocalMediaWorker(work, ffmpeg=args.ffmpeg, ffprobe=args.ffprobe, threads=1)
                    start = time.perf_counter()
                    relpath = scheduled(port, worker, args.chunks, operator, worker_token) if arm == "pgrust" else direct(worker, args.chunks)
                    elapsed = time.perf_counter() - start
                    path = (work / relpath).resolve(strict=True)
                    if not path.is_relative_to(work):
                        raise RuntimeError("Artifact points outside demo workspace")
                    info = verify_media(path, args.ffmpeg, args.ffprobe)
                    if reference is None:
                        reference = info
                    require_same_media(reference, info)
                    if run:
                        times[arm].append(round(elapsed, 6))
                    if arm == "pgrust" and run == args.repeat:
                        shutil.copyfile(path, published / "video.mp4")
    require_same_media(reference, verify_media(published / "video.mp4", args.ffmpeg, args.ffprobe))
    return {"baseline": "direct_same_handler_not_sever_v2", "backend": backend, "runtime": sys.platform,
            "ffmpeg": subprocess.check_output([args.ffmpeg, "-version"], text=True, timeout=5).splitlines()[0],
            "fixture": {"mode": "synthetic_fixture", "chunks": args.chunks, "lanes": ["vi"], "threads": 1},
            "warmups_per_arm": 1, "seconds": times, "median_seconds": {k: statistics.median(v) for k, v in times.items()},
            "media": reference, "pgrust_status": "ready_local"}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True, help="New directory for verified video and report")
    parser.add_argument("--repeat", type=int, default=5, choices=range(3, 21), metavar="3..20")
    parser.add_argument("--chunks", type=int, default=3, choices=range(1, 9), metavar="1..8")
    parser.add_argument("--ffmpeg", default="ffmpeg")
    parser.add_argument("--ffprobe", default="ffprobe")
    parser.add_argument("--fixture-postgres-port", type=int, help="Disposable demo DB inside a loopback-only namespace")
    args = parser.parse_args()
    if args.fixture_postgres_port is not None:
        if not 1024 <= args.fixture_postgres_port <= 65535 or not hasattr(socket, "if_nameindex"):
            parser.error("Fixture PostgreSQL requires a high port in a loopback-only namespace")
        if {name for _, name in socket.if_nameindex()} != {"lo"}:
            parser.error("Fixture PostgreSQL requires a loopback-only namespace")
    args.out = args.out.resolve()
    args.out.parent.mkdir(parents=True, exist_ok=True)
    if args.out.exists():
        parser.error("--out must not exist")
    with tempfile.TemporaryDirectory(prefix=".demo-", dir=args.out.parent) as staging:
        published = Path(staging) / "verified"
        published.mkdir()
        result = benchmark(args, published)
        rendered = json.dumps(result, indent=2, ensure_ascii=False)
        (published / "benchmark.json").write_text(rendered + "\n", encoding="utf-8")
        published.rename(args.out)
    print(rendered)
    print(args.out / "video.mp4")


if __name__ == "__main__":
    main()
