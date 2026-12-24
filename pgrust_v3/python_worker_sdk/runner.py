from __future__ import annotations

import os
import signal
import subprocess
import threading
import time
from typing import Callable

from .client import ControlPlaneClient, LeaseConflictError
from .models import (
    ClaimedTask,
    CommitResult,
    GpuOomError,
    GpuSlotAllocation,
    NvencCapacityError,
    PermanentTaskError,
    WorkerConfig,
)


class LocalDeadlineWatchdog:
    """Monitors lease deadline & fencing conflict; terminates child processes on expiry."""

    def __init__(
        self,
        lease_ttl_secs: float,
        safety_margin_secs: float = 5.0,
        *,
        on_abort: Callable[[str], None] | None = None,
        check_interval_secs: float = 0.25,
    ) -> None:
        effective_ttl = max(0.05, float(lease_ttl_secs) - float(safety_margin_secs))
        self._deadline = time.monotonic() + effective_ttl
        self._stop_event = threading.Event()
        self._abort_event = threading.Event()
        self._abort_reason: str | None = None
        self._lock = threading.Lock()
        self._processes: list[subprocess.Popen[bytes]] = []
        self._on_abort = on_abort
        self._check_interval = check_interval_secs
        self._thread: threading.Thread | None = None

    @property
    def aborted(self) -> bool:
        return self._abort_event.is_set()

    @property
    def abort_reason(self) -> str | None:
        return self._abort_reason

    def extend(self, new_ttl_secs: float, safety_margin_secs: float = 5.0) -> None:
        effective = max(0.05, float(new_ttl_secs) - float(safety_margin_secs))
        with self._lock:
            self._deadline = max(self._deadline, time.monotonic() + effective)

    def register_process(self, proc: subprocess.Popen[bytes]) -> None:
        with self._lock:
            self._processes.append(proc)
        if self._abort_event.is_set():
            self._kill_proc(proc)

    def trigger_abort(self, reason: str) -> None:
        with self._lock:
            if self._abort_event.is_set():
                return
            self._abort_reason = reason
            self._abort_event.set()
            procs = list(self._processes)

        for proc in procs:
            self._kill_proc(proc)
        if self._on_abort is not None:
            self._on_abort(reason)

    @staticmethod
    def _kill_proc(proc: subprocess.Popen[bytes]) -> None:
        if proc.poll() is not None:
            return
        try:
            if os.name == "posix":
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            else:
                proc.kill()
        except OSError:
            pass

    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(target=self._run, name="pgrust-watchdog", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)

    def _run(self) -> None:
        while not self._stop_event.is_set():
            with self._lock:
                expired = time.monotonic() >= self._deadline
            if expired:
                self.trigger_abort("local_lease_deadline_exceeded")
                return
            self._stop_event.wait(self._check_interval)


class TaskContext:
    """Execution context passed to stateless media handlers."""

    def __init__(
        self,
        client: ControlPlaneClient,
        worker_id: str,
        task: ClaimedTask,
        watchdog: LocalDeadlineWatchdog,
    ) -> None:
        self._client = client
        self._worker_id = worker_id
        self._task = task
        self._watchdog = watchdog
        self._gpu_held = False

    @property
    def is_aborted(self) -> bool:
        return self._watchdog.aborted

    @property
    def abort_reason(self) -> str | None:
        return self._watchdog.abort_reason

    def register_process(self, proc: subprocess.Popen[bytes]) -> None:
        self._watchdog.register_process(proc)

    def heartbeat(self, progress_pct: float = 0.0) -> None:
        try:
            self._client.heartbeat(
                task_id=self._task.task_id,
                lease_id=self._task.lease_id,
                fencing_token=self._task.fencing_token,
                progress_pct=progress_pct,
                lease_ttl_secs=self._task.lease_ttl_secs,
            )
            self._watchdog.extend(self._task.lease_ttl_secs)
        except LeaseConflictError as exc:
            self._watchdog.trigger_abort(f"fencing_conflict:{exc.message}")
            raise

    def acquire_gpu(
        self,
        slot_kind: str = "nvenc",
        preferred_gpu: int | None = None,
    ) -> GpuSlotAllocation:
        alloc = self._client.gpu_acquire(
            task_id=self._task.task_id,
            lease_id=self._task.lease_id,
            fencing_token=self._task.fencing_token,
            worker_id=self._worker_id,
            slot_kind=slot_kind,
            preferred_gpu=preferred_gpu,
            lease_ttl_secs=self._task.lease_ttl_secs,
        )
        self._gpu_held = True
        return alloc

    def release_gpu(self) -> int:
        if not self._gpu_held:
            return 0
        self._gpu_held = False
        return self._client.gpu_release(
            task_id=self._task.task_id,
            lease_id=self._task.lease_id,
            fencing_token=self._task.fencing_token,
        )


TaskHandler = Callable[[ClaimedTask, TaskContext], CommitResult]


class WorkerRunner:
    """Stateless worker loop wrapping pure media services from sever/services/."""

    def __init__(
        self,
        *,
        client: ControlPlaneClient,
        config: WorkerConfig,
        handler: TaskHandler,
    ) -> None:
        self.client = client
        self.config = config
        self.handler = handler
        self._stop_requested = threading.Event()

    def stop(self) -> None:
        self._stop_requested.set()

    def run_once(self) -> bool:
        """Claims and executes at most `max_tasks` tasks. Returns True if any task ran."""
        tasks = self.client.claim(
            worker_id=self.config.worker_id,
            node_id=self.config.node_id,
            stages=self.config.stages,
            stt_profile=self.config.stt_profile,
            max_tasks=self.config.max_tasks,
            lease_ttl_secs=self.config.lease_ttl_secs,
        )
        if not tasks:
            return False

        for task in tasks:
            self._execute_task(task)
        return True

    def run_forever(self) -> None:
        while not self._stop_requested.is_set():
            did_work = self.run_once()
            if not did_work:
                self._stop_requested.wait(self.config.poll_interval_secs)

    def _execute_task(self, task: ClaimedTask) -> None:
        watchdog = LocalDeadlineWatchdog(
            lease_ttl_secs=task.lease_ttl_secs,
            safety_margin_secs=self.config.safety_margin_secs,
        )
        ctx = TaskContext(self.client, self.config.worker_id, task, watchdog)
        hb_stop = threading.Event()

        def _hb_loop() -> None:
            interval = max(0.05, float(self.config.heartbeat_interval_secs))
            while not hb_stop.wait(interval):
                if watchdog.aborted:
                    return
                try:
                    ctx.heartbeat()
                except LeaseConflictError:
                    return
                except Exception:
                    # Keep running until local deadline catches persistent disconnect.
                    pass

        watchdog.start()
        hb_thread = threading.Thread(target=_hb_loop, name="pgrust-heartbeat", daemon=True)
        hb_thread.start()

        try:
            result = self.handler(task, ctx)
            if watchdog.aborted:
                return
            self.client.commit(
                task_id=task.task_id,
                lease_id=task.lease_id,
                fencing_token=task.fencing_token,
                worker_id=self.config.worker_id,
                artifacts=result.artifacts,
                next_items=result.next_items,
                set_remaining_chunks=result.set_remaining_chunks,
                set_job_status=result.set_job_status,
            )
        except LeaseConflictError:
            watchdog.trigger_abort("lease_conflict_during_execution")
        except GpuOomError as exc:
            self._safe_fail(task, "gpu_oom", exc, gpu_index=exc.gpu_index)
        except NvencCapacityError as exc:
            self._safe_fail(task, "nvenc_capacity", exc)
        except PermanentTaskError as exc:
            self._safe_fail(task, "permanent", exc)
        except Exception as exc:
            if not watchdog.aborted:
                self._safe_fail(task, "transient", exc)
        finally:
            hb_stop.set()
            hb_thread.join(timeout=1.0)
            watchdog.stop()
            try:
                ctx.release_gpu()
            except Exception:
                pass

    def _safe_fail(
        self,
        task: ClaimedTask,
        error_kind: str,
        exc: Exception,
        *,
        gpu_index: int | None = None,
    ) -> None:
        try:
            self.client.fail(
                task_id=task.task_id,
                lease_id=task.lease_id,
                fencing_token=task.fencing_token,
                error_kind=error_kind,
                error_code=type(exc).__name__,
                error_message=str(exc),
                gpu_index=gpu_index,
            )
        except LeaseConflictError:
            pass
