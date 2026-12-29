"""Local pgrust crash/restart and concurrent FFmpeg queue acceptance. No external DSN."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import resource
import select
import signal
import subprocess
import sys
import tempfile
import threading
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
from verify_pgrust_recovery import (MEDIA_STAGES, TWO_LANE_TASKS, control_plane, init,
                                    media_worker, request, require,
                                    require_ready, run, server, sql, verify, wait_for)
from python_worker_sdk.client import ControlPlaneClient, LeaseConflictError
from python_worker_sdk.models import WorkerConfig
from python_worker_sdk.runner import WorkerRunner


def psql(engine, port):
    return [engine / "psql", "-h", "127.0.0.1", "-p", str(port), "-U", "postgres", "-d", "postgres",
            "-XqAt", "-v", "ON_ERROR_STOP=1"]


def dsn(port):
    return f"postgres://postgres@127.0.0.1:{port}/postgres?sslmode=disable"


def client(api):
    return ControlPlaneClient(f"http://127.0.0.1:{api[0]}", auth_token=api[3])


def intake(api, job, chunks, lanes):
    request(api[0], "POST", "/v1/jobs", {"job_id": job, "source_url": "silent.mp4", "title": "committed",
            "workflow_mode": "subtitle_only", "num_chunks": chunks, "target_languages": lanes}, token=api[2])


def crash_cluster(args, root, data, work, sources):
    engine = args.engine_bin
    with server(engine, root, data, crash_test=True) as (port, db):
        for migration in sorted((Path(__file__).resolve().parents[1] / "migrations").glob("*.sql")):
            run([*psql(engine, port), "-f", migration], stdout=subprocess.DEVNULL)
        for setting in ("fsync", "synchronous_commit", "full_page_writes"):
            require(sql(engine, port, f"SHOW {setting}") == "on", f"non-durable lab setting: {setting}")
        # Recovery must replay work written after the last explicit checkpoint.
        sql(engine, port, "CHECKPOINT")
        with control_plane(args.control_plane, root, dsn(port), artifact_root=work) as api:
            intake(api, "db_crash", 2, ["vi", "en"])
            worker = media_worker(work, sources)
            sdk = client(api)
            require(WorkerRunner(client=sdk, config=WorkerConfig("init", ["job_init"]),
                                 handler=worker).run_once(), "job_init not claimed")
            receipt = json.loads(sql(engine, port, "SELECT row_to_json(r) FROM completion_receipts r"))
            lost, = sdk.claim(worker_id="interrupted", node_id="lab", stages=["audio_chunk"], lease_ttl_secs=8)
            require(sql(engine, port, "SELECT count(*) FROM stage_leases") == "1", "lease not committed")
            with subprocess.Popen(psql(engine, port), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE) as tx:
                tx.stdin.write(b"BEGIN;\nUPDATE jobs SET title = 'uncommitted' WHERE job_id = 'db_crash';\n"
                               b"SELECT title FROM jobs WHERE job_id = 'db_crash';\n")
                tx.stdin.flush()
                try:
                    require(select.select([tx.stdout], [], [], 10)[0] and tx.stdout.readline() == b"uncommitted\n",
                            "transaction did not reach uncommitted write")
                    require(db.poll() is None, "DB exited before deliberate kill")
                    os.killpg(db.pid, signal.SIGKILL)
                    require(db.wait(timeout=10) == -signal.SIGKILL, "DB was not killed")
                finally:
                    if tx.poll() is None:
                        tx.kill()
                    tx.wait(timeout=5)
    return receipt, lost


def recovered(args, port, api, work, sources, receipt, lost):
    engine = args.engine_bin
    require(sql(engine, port, "SELECT title FROM jobs WHERE job_id = 'db_crash'") == "committed",
            "uncommitted title survived, or committed job lost")
    require(json.loads(sql(engine, port, "SELECT row_to_json(r) FROM completion_receipts r")) == receipt,
            "committed receipt changed across restart")
    _, replay = request(api[0], "POST", "/internal/workers/commit", receipt["request"], token=api[3])
    require(replay == receipt["response"], "replay response differs after restart")
    sdk = client(api)
    runner = WorkerRunner(client=sdk, config=WorkerConfig("db-resume", list(MEDIA_STAGES)),
                          handler=media_worker(work, sources))

    def finish():
        runner.run_once()
        _, rows = request(api[0], "GET", "/jobs/progress", token=api[2])
        row, = rows
        return row if row["thumbnail_state"] == "done" and row["status"] == "ready_local" else None

    require_ready(wait_for(finish, "job after database crash", 60), TWO_LANE_TASKS)
    try:
        sdk.commit(task_id=lost.task_id, lease_id=lost.lease_id, fencing_token=lost.fencing_token)
    except LeaseConflictError:
        pass
    else:
        raise RuntimeError("stale completion accepted after DB restart")
    attempts = sql(engine, port, f"SELECT status || ':' || fencing_token FROM task_attempts "
                   f"WHERE task_id = {lost.task_id} ORDER BY attempt_id").splitlines()
    require(attempts == [f"expired:{lost.fencing_token}", f"succeeded:{lost.fencing_token + 1}"],
            f"unexpected attempt history: {attempts}")
    print("DB crash PASS: committed receipt replayed; uncommitted write rolled back; lease expired and reissued; stale commit HTTP 409", flush=True)


def soak(api, work, sources):
    expected = {"db_crash": TWO_LANE_TASKS}
    expected_finals = 2
    queue = [(f"load_{i:02}", 1 + i % 3, ["vi"] if i % 2 else ["vi", "en"]) for i in range(60)]
    for job, chunks, lanes in queue:
        intake(api, job, chunks, lanes)
        expected[job] = 4 + 2 * chunks + len(lanes) * (chunks + 1)
        expected_finals += len(lanes)
    stop = threading.Event()
    start = time.monotonic()
    rss_peak = 0

    def loop(i):
        runner = WorkerRunner(client=client(api), config=WorkerConfig(f"soak-{i}", list(MEDIA_STAGES)),
                              handler=media_worker(work, sources))
        while not stop.is_set():
            if not runner.run_once():
                stop.wait(0.1)

    with ThreadPoolExecutor(max_workers=6) as threads:
        workers = [threads.submit(loop, i) for i in range(6)]
        try:
            while time.monotonic() - start < 240:
                for worker in workers:
                    if worker.done():
                        worker.result()
                _, rows = request(api[0], "GET", "/jobs/progress", token=api[2])
                _, health = request(api[0], "GET", "/health")
                require(not any(r["failed_tasks"] for r in rows), "unexpected task failure during load")
                rss_peak = max(rss_peak, sum(int(line[1]) for line in (
                    p.split() for p in subprocess.check_output(["ps", "-e", "-o", "comm=,rss="], text=True,
                                                                stderr=subprocess.DEVNULL).splitlines())
                    if line[0] == "postgres"))
                if len(rows) == len(expected) and not (health["pending_tasks"] or health["leased_tasks"]):
                    for row in rows:
                        require_ready(row, expected[row["job_id"]])
                        require(row["thumbnail_state"] == "done", "missing thumbnail")
                    break
                time.sleep(0.4)
            else:
                raise RuntimeError(f"queue did not drain: {health}")
        finally:
            stop.set()
    elapsed = time.monotonic() - start
    print(f"Queue drained: 60 added jobs, {sum(expected.values()) - TWO_LANE_TASKS} added tasks, 6 workers, "
          f"{elapsed:.2f}s, sampled postgres RSS sum={rss_peak / 1024:.1f} MiB (shared pages may overlap)", flush=True)
    return expected, expected_finals


def verify_queue(engine, port, work, expected, finals):
    counts = sql(engine, port, "SELECT count(*), count(*) FILTER (WHERE status <> 'done'), "
                 "(SELECT count(*) FROM completion_receipts), (SELECT count(*) FROM stage_leases) FROM stage_tasks")
    total = sum(expected.values())
    require(counts == f"{total}|0|{total}|0", f"task, receipt, lease counts differ: {counts}")
    issues = sql(engine, port, "SELECT count(*) FROM (SELECT t.id FROM stage_tasks t LEFT JOIN task_attempts a "
                 "ON a.task_id=t.id GROUP BY t.id HAVING count(*) FILTER (WHERE a.status='succeeded') <> 1) bad")
    require(issues == "0", "task missing success or committed twice")
    manifest = [json.loads(row) for row in sql(engine, port, "SELECT json_build_object('path',storage_key,"
                "'size_bytes',size_bytes,'sha256',encode(sha256,'hex')) FROM v_current_artifacts").splitlines()]
    stages = dict(row.split("|") for row in sql(engine, port,
        "SELECT stage, count(*) FROM v_current_artifacts GROUP BY stage").splitlines())
    require(int(stages["final_concat"]) == finals and int(stages["thumbnail"]) == len(expected), "output coverage")
    inline = 2 * len(expected) + int(stages["audio_chunk"])  # metadata, watermark and one STT per chunk
    require(len(manifest) == total - inline and not verify(work, manifest), "artifact mismatch")
    outputs = sql(engine, port, "SELECT storage_key FROM v_current_artifacts WHERE stage='final_concat'").splitlines()
    with ThreadPoolExecutor(max_workers=4) as threads:
        list(threads.map(lambda path: run(["ffmpeg", "-v", "error", "-xerror", "-threads", "1", "-i",
                                         work / path, "-f", "null", "-"]), outputs))
    print(f"Durable load PASS: {len(expected)} total jobs, {total} receipts, {finals} decoded finals, "
          f"{len(manifest)} verified files ({sum(r['size_bytes'] for r in manifest) / 1024**2:.1f} MiB), 0 stuck leases", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("engine-bin", "control-plane"):
        parser.add_argument(f"--{name}", type=lambda p: Path(p).resolve(strict=True), required=True)
    args = parser.parse_args()
    for key in tuple(os.environ):
        if key.startswith("PG") or key.lower().endswith("_proxy"):
            del os.environ[key]
    resource.setrlimit(resource.RLIMIT_STACK, (65520 * 1024, resource.getrlimit(resource.RLIMIT_STACK)[1]))
    with tempfile.TemporaryDirectory(prefix="autoreup-queue-", dir="/tmp") as tmp:
        root = Path(tmp)
        data, work, sources = (root / name for name in ("data", "artifacts", "sources"))
        work.mkdir()
        sources.mkdir()
        run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=320x180:r=24:d=4",
             "-c:v", "libx264", "-threads", "1", "-pix_fmt", "yuv420p", sources / "silent.mp4"])
        init(args.engine_bin, data)
        receipt, lost = crash_cluster(args, root, data, work, sources)
        with server(args.engine_bin, root, data) as port:
            with control_plane(args.control_plane, root, dsn(port), artifact_root=work) as api:
                recovered(args, port, api, work, sources, receipt, lost)
                expected, finals = soak(api, work, sources)
            verify_queue(args.engine_bin, port, work, expected, finals)


if __name__ == "__main__":
    main()
