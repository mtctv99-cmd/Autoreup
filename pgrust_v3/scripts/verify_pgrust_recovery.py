"""WSL2 lab: kill a leased media worker, then verify backup/restore on pgrust.

Only starts new loopback instances in private temp directories. No DSN input.
"""
import argparse
from contextlib import contextmanager
import json
import os
from pathlib import Path
import resource
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
from local_demo import control_plane, request, require_ready
from shadow_specialized.schema import migrations as registered_migrations
from verify_artifact_backup import verify
from python_worker_sdk.client import ControlPlaneClient, LeaseConflictError
from python_worker_sdk.models import CommitResult, WorkerConfig
from python_worker_sdk.runner import WorkerRunner
from python_worker_sdk.speech_media import LocalSpeechWorker, SPEECH_STAGES


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def run(argv, **kwargs):
    return subprocess.run(argv, check=True, timeout=90, **kwargs)


def wait_for(predicate, label, seconds=25):
    until = time.monotonic() + seconds
    while time.monotonic() < until:
        if value := predicate():
            return value
        time.sleep(0.2)
    raise RuntimeError(f"timed out: {label}")


def sql(engine, port, statement):
    return run([engine / "psql", "-h", "127.0.0.1", "-p", str(port), "-U", "postgres",
                "-d", "postgres", "-XqAt", "-v", "ON_ERROR_STOP=1", "-c", statement],
               capture_output=True, text=True).stdout.strip()


def init(engine, data):
    run([engine / "initdb", "-D", data, "--no-locale", "--encoding", "UTF8", "-U", "postgres"],
        stdout=subprocess.DEVNULL)


@contextmanager
def server(engine, root, data, *, crash_test=False):
    with socket.socket() as reserve:
        reserve.bind(("127.0.0.1", 0))
        port = reserve.getsockname()[1]
    with (root / f"db-{port}.log").open("w+") as log:
        proc = subprocess.Popen([engine / "postgres", "-D", data, "-h", "127.0.0.1", "-k", root,
                                 "-p", str(port), "-c", "io_method=sync", "-c", "max_stack_depth=60000"],
                                stdout=log, stderr=log, start_new_session=True,
                                env={**os.environ, "RUST_MIN_STACK": "33554432"})
        try:
            def ready():
                if proc.poll() is not None:
                    log.seek(0)
                    raise RuntimeError(log.read()[-3000:])
                try:
                    return sql(engine, port, "SELECT version()")
                except subprocess.CalledProcessError:
                    return None

            version = wait_for(ready, "pgrust startup")
            require("pgrust 0.4-beta, build 20911cc" in version, f"wrong engine: {version}")
            print(version, flush=True)
            yield (port, proc) if crash_test else port
        finally:
            if proc.poll() is None:
                proc.send_signal(signal.SIGINT)
                try:
                    proc.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=5)
                    raise RuntimeError("pgrust failed clean shutdown")
            expected = (0, -signal.SIGKILL) if crash_test else (0,)
            require(proc.returncode in expected, f"pgrust shutdown exit {proc.returncode}")


MEDIA_STAGES = (*SPEECH_STAGES, "metadata", "watermark")
TWO_LANE_TASKS = 14  # init, metadata, watermark, thumbnail, 2 audio, 2 STT, 4 overlays, 2 finals


def media_worker(work, sources):
    def unexpected_stt(_):
        raise RuntimeError("silent fixture should not invoke a model")
    speech = LocalSpeechWorker(work, source_root=sources, source_path="silent.mp4", recognize=unexpected_stt)

    def handle(task, ctx):
        # Inline side results for the generated, watermark-free local clip.
        if task.stage == "metadata":
            duration = task.payload["duration_ms"]
            require(type(duration) is int and duration > 0, "invalid probe duration")
            return CommitResult(artifacts={"kind": "metadata", "duration_ms": duration})
        if task.stage == "watermark":
            return CommitResult(artifacts={"kind": "watermark_plan", "regions": []})
        return speech(task, ctx)

    return handle


def run_job(api, work, sources, root, job, crash=False):
    port, _, operator, token = api
    request(port, "POST", "/v1/jobs", {"job_id": job, "source_url": "silent.mp4",
            "workflow_mode": "subtitle_only", "target_languages": ["vi", "en"],
            "num_chunks": 2, "priority_boost": 100}, token=operator)
    client = ControlPlaneClient(f"http://127.0.0.1:{port}", auth_token=token)
    worker = media_worker(work, sources)
    runner = WorkerRunner(client=client, config=WorkerConfig("replacement", list(MEDIA_STAGES)), handler=worker)
    lost = None
    if crash:
        for stage, count in (("job_init", 1), ("metadata", 1), ("watermark", 1),
                             ("audio_chunk", 2), ("stt", 2)):
            prep = WorkerRunner(client=client, config=WorkerConfig("prep", [stage]), handler=worker)
            for _ in range(count):
                require(prep.run_once(), f"missing {stage}")
        marker = root / "leased.json"
        pid = os.fork()
        if pid == 0:
            def before_commit(task, ctx):
                result = worker(task, ctx)
                pending = marker.with_suffix(".tmp")
                pending.write_text(json.dumps({"task_id": task.task_id, "lease_id": task.lease_id,
                    "fencing_token": task.fencing_token, "artifacts": result.artifacts}))
                pending.rename(marker)
                while True:
                    signal.pause()
            try:
                WorkerRunner(client=client, config=WorkerConfig("killed", ["overlay_chunk"],
                    lease_ttl_secs=8, safety_margin_secs=1, heartbeat_interval_secs=1),
                    handler=before_commit).run_once()
            finally:
                os._exit(1)
        try:
            wait_for(marker.is_file, "worker rendering before commit")
            lost = json.loads(marker.read_text())
            require((work / lost["artifacts"]["path"]).is_file(), "worker had no rendered file")
        finally:
            os.kill(pid, signal.SIGKILL)
            _, status = os.waitpid(pid, 0)
        require(os.WIFSIGNALED(status) and os.WTERMSIG(status) == signal.SIGKILL, "worker was not killed")

    def finish():
        runner.run_once()
        _, rows = request(port, "GET", "/jobs/progress", token=operator)
        progress = next(r for r in rows if r["job_id"] == job)
        if progress["status"] == "failed" or (progress["status"] == "ready_local"
                                               and progress["thumbnail_state"] == "done"):
            return progress
        return None

    require_ready(wait_for(finish, "job ready_local", 60), TWO_LANE_TASKS)
    if lost:
        try:
            client.commit(worker_id="killed", **lost)
        except LeaseConflictError:
            print("Stale worker commit rejected: HTTP 409", flush=True)
        else:
            raise RuntimeError("stale worker commit accepted")
    return lost


def snapshot(engine, port):
    manifest = [json.loads(line) for line in sql(engine, port,
        "SELECT json_build_object('path',storage_key,'size_bytes',size_bytes,'sha256',encode(sha256,'hex')) "
        "FROM v_current_artifacts ORDER BY storage_key").splitlines()]
    tables = {name: sql(engine, port, f"SELECT row_to_json(t) FROM {name} t ORDER BY row_to_json(t)::text")
              for name in ("jobs", "job_language_states", "stage_tasks", "task_attempts",
                           "completion_receipts", "stage_events", "artifacts")}
    return manifest, tables


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("engine-bin", "control-plane", "pg-client-bin"):
        parser.add_argument(f"--{name}", type=lambda p: Path(p).resolve(strict=True), required=True)
    args = parser.parse_args()
    for key in tuple(os.environ):
        if key.startswith("PG") or key.lower().endswith("_proxy"):
            del os.environ[key]
    resource.setrlimit(resource.RLIMIT_STACK, (65520 * 1024, resource.getrlimit(resource.RLIMIT_STACK)[1]))
    migrations = registered_migrations(Path(__file__).resolve().parents[1])
    with tempfile.TemporaryDirectory(prefix="autoreup-recovery-", dir="/tmp") as temp:
        root = Path(temp)
        work, sources, restored_work = (root / name for name in ("artifacts", "sources", "restored-artifacts"))
        work.mkdir()
        sources.mkdir()
        run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=320x180:r=24:d=4",
             "-c:v", "libx264", "-threads", "1", "-pix_fmt", "yuv420p", str(sources / "silent.mp4")])
        init(args.engine_bin, root / "original")
        with server(args.engine_bin, root, root / "original") as port:
            dsn = f"postgres://postgres@127.0.0.1:{port}/postgres?sslmode=disable"
            for migration in migrations:
                run([args.engine_bin / "psql", "-h", "127.0.0.1", "-p", str(port), "-U", "postgres",
                     "-d", "postgres", "-Xq", "-v", "ON_ERROR_STOP=1", "-f", migration], stdout=subprocess.DEVNULL)
            require(sql(args.engine_bin, port, "SELECT version FROM v_pgrust_schema_version") == str(len(migrations)),
                    "initial schema differs from controller registry")
            with control_plane(args.control_plane, root, dsn, artifact_root=work) as api:
                lost = run_job(api, work, sources, root, "crash_lab", crash=True)
            expected = sql(args.engine_bin, port, f"SELECT status || ':' || fencing_token FROM task_attempts "
                           f"WHERE task_id = {int(lost['task_id'])} ORDER BY attempt_id").splitlines()
            require(expected == [f"expired:{lost['fencing_token']}", f"succeeded:{lost['fencing_token'] + 1}"],
                    f"unexpected attempt history: {expected}")
            before = snapshot(args.engine_bin, port)
            require(len(before[0]) == 10 and not verify(work, before[0]), "original media snapshot mismatch")
            require(sql(args.engine_bin, port, "SELECT count(*) FROM stage_leases") == "0", "stuck leases")
            for record in before[0]:
                if record["path"].endswith(".mp4"):
                    run(["ffmpeg", "-v", "error", "-xerror", "-i", work / record["path"], "-f", "null", "-"])
            print(f"Worker recovery PASS: {expected}, 2 final videos, 10 verified artifacts, 0 active leases", flush=True)
            shutil.copytree(work, restored_work)
            env = {**os.environ, "LD_LIBRARY_PATH": str(args.pg_client_bin)}
            dump = root / "lab.dump"
            run([args.pg_client_bin / "pg_dump", "-Fc", "--no-owner", "--no-acl", "-f", dump, dsn], env=env)
        init(args.engine_bin, root / "restored")
        with server(args.engine_bin, root, root / "restored") as port:
            dsn = f"postgres://postgres@127.0.0.1:{port}/postgres?sslmode=disable"
            run([args.pg_client_bin / "pg_restore", "--exit-on-error", "--single-transaction", "--no-owner",
                 "--no-acl", "-d", dsn, dump], env=env)
            require(sql(args.engine_bin, port, "SELECT version FROM v_pgrust_schema_version") == str(len(migrations)),
                    "restored schema differs from controller registry")
            after = snapshot(args.engine_bin, port)
            require(before == after and not verify(restored_work, after[0]), "restore differs from original snapshot")
            print(f"Backup/restore PASS: {len(after[1])} tables match, {len(after[0])} artifact checksums match", flush=True)
            with control_plane(args.control_plane, root, dsn, artifact_root=restored_work) as api:
                run_job(api, restored_work, sources, root, "after_restore")
            final, _ = snapshot(args.engine_bin, port)
            require(len(final) == 20 and not verify(restored_work, final), "new job damaged restored artifacts")
            require(sql(args.engine_bin, port, "SELECT count(*) FROM stage_leases") == "0", "stuck leases after restore")
            print("Restored database processed another two-lane media job: 20 verified artifacts, 0 active leases", flush=True)


if __name__ == "__main__":
    main()
