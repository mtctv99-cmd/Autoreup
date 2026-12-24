from __future__ import annotations

import json
import sys
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

# Ensure pgrust_v3/ is importable regardless of working directory when unittest runs.
_PGRUST_ROOT = Path(__file__).resolve().parents[2]
if str(_PGRUST_ROOT) not in sys.path:
    sys.path.insert(0, str(_PGRUST_ROOT))

from python_worker_sdk import (  # noqa: E402
    ClaimedTask,
    CommitResult,
    ControlPlaneClient,
    GpuOomError,
    LeaseConflictError,
    LocalDeadlineWatchdog,
    NextStageItem,
    NvencCapacityError,
    TaskContext,
    WorkerConfig,
    WorkerRunner,
)


class _MockState:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.queued_tasks: list[dict[str, Any]] = []
        self.commits: list[dict[str, Any]] = []
        self.fails: list[dict[str, Any]] = []
        self.heartbeats: list[dict[str, Any]] = []
        self.gpu_acquires: list[dict[str, Any]] = []
        self.gpu_releases: list[dict[str, Any]] = []
        self.force_heartbeat_conflict = False


def _start_mock_server(state: _MockState) -> tuple[ThreadingHTTPServer, str]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _read_json(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length) if length else b"{}"
            return json.loads(raw.decode("utf-8"))

        def _send_json(self, code: int, payload: dict[str, Any] | None = None) -> None:
            if code == 204 or payload is None:
                self.send_response(204)
                self.end_headers()
                return
            body = json.dumps(payload).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self) -> None:  # noqa: N802
            req = self._read_json()
            with state.lock:
                if self.path == "/internal/workers/claim":
                    if not state.queued_tasks:
                        self._send_json(204)
                        return
                    task = state.queued_tasks.pop(0)
                    self._send_json(200, {"tasks": [task]})
                    return

                if self.path == "/internal/workers/heartbeat":
                    state.heartbeats.append(req)
                    if state.force_heartbeat_conflict:
                        self._send_json(409, {"error": "stale fencing_token"})
                        return
                    self._send_json(200, {"lease_expires_at_ms": 9999999, "renewed_gpu_slots": 0})
                    return

                if self.path == "/internal/workers/gpu/acquire":
                    state.gpu_acquires.append(req)
                    self._send_json(
                        200,
                        {
                            "gpu_index": 0,
                            "slot_kind": req.get("slot_kind", "nvenc"),
                            "slot_no": 0,
                            "expires_at_ms": 9999999,
                        },
                    )
                    return

                if self.path == "/internal/workers/gpu/release":
                    state.gpu_releases.append(req)
                    self._send_json(200, {"released": 1})
                    return

                if self.path == "/internal/workers/commit":
                    state.commits.append(req)
                    self._send_json(200, {"committed_task_id": req["task_id"], "enqueued_task_ids": [2]})
                    return

                if self.path == "/internal/workers/fail":
                    state.fails.append(req)
                    self._send_json(200, {"task_id": req["task_id"], "status": "pending", "retry_count": 1})
                    return

                self._send_json(404, {"error": "unknown route"})

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address
    return server, f"http://{host}:{port}"


def _sample_task(task_id: int = 1, stage: str = "overlay_chunk") -> dict[str, Any]:
    return {
        "task_id": task_id,
        "job_id": "job-1",
        "stage": stage,
        "language": "vi",
        "chunk_index": 0,
        "segment_index": None,
        "item_key": "job-1:c0:vi",
        "task_revision": 0,
        "lease_id": "11111111-1111-1111-1111-111111111111",
        "fencing_token": 1,
        "lease_ttl_secs": 30,
        "lease_expires_at_ms": 9999999,
        "priority_score": 900.0,
        "payload": {"chunk_path": "vol://scratch/c0.mp4"},
    }


class TestPythonWorkerSdk(unittest.TestCase):
    def setUp(self) -> None:
        self.state = _MockState()
        self.server, self.base_url = _start_mock_server(self.state)
        self.client = ControlPlaneClient(self.base_url)

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    def test_idle_claim_returns_empty_list(self) -> None:
        runner = WorkerRunner(
            client=self.client,
            config=WorkerConfig(worker_id="w1", stages=["tts"]),
            handler=lambda _t, _c: CommitResult(),
        )
        self.assertFalse(runner.run_once())

    def test_two_phase_gpu_acquire_release_and_commit(self) -> None:
        self.state.queued_tasks.append(_sample_task())

        def handle(task: ClaimedTask, ctx: TaskContext) -> CommitResult:
            alloc = ctx.acquire_gpu(slot_kind="nvenc")
            self.assertEqual(alloc.gpu_index, 0)
            ctx.heartbeat(progress_pct=50.0)
            ctx.release_gpu()
            return CommitResult(
                artifacts={"overlay_rel_path": f"vol://out/{task.job_id}/c0.mp4"},
                next_items=[NextStageItem(stage="final_concat", language=task.language)],
                set_remaining_chunks=0,
            )

        runner = WorkerRunner(
            client=self.client,
            config=WorkerConfig(worker_id="w1", stages=["overlay_chunk"]),
            handler=handle,
        )
        self.assertTrue(runner.run_once())
        self.assertEqual(len(self.state.gpu_acquires), 1)
        self.assertEqual(len(self.state.gpu_releases), 1)
        self.assertEqual(len(self.state.heartbeats), 1)
        self.assertEqual(len(self.state.commits), 1)
        self.assertEqual(self.state.commits[0]["next_items"][0]["stage"], "final_concat")

    def test_fail_classification_for_gpu_oom_and_nvenc_capacity(self) -> None:
        self.state.queued_tasks.append(_sample_task(task_id=10))
        self.state.queued_tasks.append(_sample_task(task_id=11))

        def fail_oom(_t: ClaimedTask, _c: TaskContext) -> CommitResult:
            raise GpuOomError("CUDA OOM", gpu_index=1)

        def fail_cap(_t: ClaimedTask, _c: TaskContext) -> CommitResult:
            raise NvencCapacityError("NVENC full")

        r1 = WorkerRunner(
            client=self.client,
            config=WorkerConfig(worker_id="w1", stages=["overlay_chunk"]),
            handler=fail_oom,
        )
        r2 = WorkerRunner(
            client=self.client,
            config=WorkerConfig(worker_id="w1", stages=["overlay_chunk"]),
            handler=fail_cap,
        )
        self.assertTrue(r1.run_once())
        self.assertTrue(r2.run_once())

        self.assertEqual(self.state.fails[0]["error_kind"], "gpu_oom")
        self.assertEqual(self.state.fails[0]["gpu_index"], 1)
        self.assertEqual(self.state.fails[1]["error_kind"], "nvenc_capacity")

    def test_heartbeat_conflict_aborts_task_context(self) -> None:
        self.state.queued_tasks.append(_sample_task(task_id=20))
        self.state.force_heartbeat_conflict = True
        aborted_in_handler = False

        def handle(_t: ClaimedTask, ctx: TaskContext) -> CommitResult:
            nonlocal aborted_in_handler
            with self.assertRaises(LeaseConflictError):
                ctx.heartbeat(progress_pct=10.0)
            aborted_in_handler = ctx.is_aborted
            return CommitResult()

        runner = WorkerRunner(
            client=self.client,
            config=WorkerConfig(worker_id="w1", stages=["overlay_chunk"]),
            handler=handle,
        )
        runner.run_once()
        self.assertTrue(aborted_in_handler)
        self.assertEqual(len(self.state.commits), 0)

    def test_local_deadline_watchdog_triggers_abort_on_expiry(self) -> None:
        reasons: list[str] = []
        wd = LocalDeadlineWatchdog(
            lease_ttl_secs=0.2,
            safety_margin_secs=0.05,
            on_abort=reasons.append,
            check_interval_secs=0.02,
        )
        wd.start()
        try:
            deadline = time.monotonic() + 1.0
            while not wd.aborted and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertTrue(wd.aborted)
            self.assertEqual(reasons, ["local_lease_deadline_exceeded"])
        finally:
            wd.stop()


if __name__ == "__main__":
    unittest.main()
