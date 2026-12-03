from __future__ import annotations

import logging
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path
from dataclasses import dataclass, field
from typing import IO, Any

import psutil

from sever.control.registry import WORKER_TYPE_NAMES, get_worker_type_definition

_HAS_XDOTOOL: bool = shutil.which("xdotool") is not None

SEVER_SESSION_TAG = "sever_v2_worker"
_HAS_WMCTRL: bool = shutil.which("wmctrl") is not None

logger = logging.getLogger(__name__)

_KILL_TIMEOUT = 5
_MAX_TERMINATE_AGE = 15
_DEFAULT_LOG_MAX_BYTES = 10 * 1024 * 1024  # 10 MB limit per worker log
_DEFAULT_LOG_BACKUP_COUNT = 3


def _rotate_worker_log_if_needed(
    log_path: str,
    max_bytes: int = _DEFAULT_LOG_MAX_BYTES,
    backup_count: int = _DEFAULT_LOG_BACKUP_COUNT,
) -> None:
    """Rotate log file if it exceeds max_bytes to prevent unbounded disk growth."""
    try:
        if not os.path.exists(log_path) or os.path.getsize(log_path) < max_bytes:
            return
        for i in range(backup_count - 1, 0, -1):
            sfn = f"{log_path}.{i}"
            dfn = f"{log_path}.{i + 1}"
            if os.path.exists(sfn):
                if os.path.exists(dfn):
                    os.remove(dfn)
                os.rename(sfn, dfn)
        dfn = f"{log_path}.1"
        if os.path.exists(dfn):
            os.remove(dfn)
        os.rename(log_path, dfn)
    except (OSError, PermissionError) as exc:
        logger.warning("Failed to rotate worker log %s: %s", log_path, exc)


def _is_terminal_mode() -> bool:
    return os.environ.get("SEVER_WORKER_CONSOLE", "").lower() in ("true", "1", "yes")


@dataclass
class ManagedProcess:
    worker_name: str
    instance_id: str
    process: subprocess.Popen
    log_file: IO[Any] | None
    log_path: str
    started_at: float = field(default_factory=time.monotonic)
    terminating_since: float | None = None


def _same_project_process(proc: psutil.Process, project_root: str) -> bool:
    """Fail closed when cwd cannot prove ownership of this exact checkout."""
    try:
        cwd = proc.info.get("cwd") or proc.cwd()
        return os.path.normcase(str(Path(cwd).resolve())) == os.path.normcase(str(Path(project_root).resolve()))
    except (psutil.NoSuchProcess, psutil.AccessDenied, OSError, TypeError):
        return False


def _signal_owned_process(proc: psutil.Process, sig: signal.Signals) -> None:
    # Only a group leader owns its entire group. An external worker launched
    # from a shell must never cause that shell or siblings to receive signals.
    try:
        if hasattr(os, "getpgid") and os.getpgid(proc.pid) == proc.pid:
            os.killpg(proc.pid, sig)
        elif sig == getattr(signal, "SIGKILL", 9):
            proc.kill()
        else:
            proc.terminate()
    except (psutil.NoSuchProcess, psutil.AccessDenied, ProcessLookupError, PermissionError, OSError):
        pass


def adopt_orphan_workers() -> int:
    """Stop tagged orphan workers belonging only to this resolved checkout.

    Match cwd before reading a candidate environment. Other checkouts and
    inaccessible processes are never adopted, even with identical tags.
    """
    tagged: list[psutil.Process] = []
    project_root = str(Path.cwd().resolve())
    try:
        for proc in psutil.process_iter(["pid", "cwd", "cmdline"]):
            try:
                if proc.pid == os.getpid() or not _same_project_process(proc, project_root):
                    continue
                cmdline = proc.info.get("cmdline") or []
                if not any(cmdline[i:i+3] == ["-m", "sever.runtime", "worker"] for i in range(len(cmdline)-2)):
                    continue
                # Environment is inspected only after exact checkout/worker match.
                if proc.environ().get("SEVER_SESSION_TAG") != SEVER_SESSION_TAG:
                    continue
                tagged.append(proc)
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
    except Exception:
        logger.warning("adopt_orphan_workers: process inspection failed", exc_info=True)
        return 0
    if not tagged:
        return 0
    logger.warning("Adopting %d worker(s) in %s: %s", len(tagged), project_root, [p.pid for p in tagged])
    for proc in tagged:
        _signal_owned_process(proc, signal.SIGTERM)
    time.sleep(1)
    for proc in tagged:
        try:
            if proc.is_running():
                _signal_owned_process(proc, getattr(signal, "SIGKILL", 9))
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            pass
    return len(tagged)


class ProcessWorkerManager:
    """Spawn and manage worker processes as separate OS processes.

    Each worker runs as ``python -m sever.runtime worker <name>`` in its own
    process, giving true parallelism (no GIL contention between workers).
    The supervisor reconciles desired vs actual scale on each tick, reaping
    dead processes and spawning new ones as needed.

    When ``SEVER_WORKER_CONSOLE=true`` is set, workers open in separate
    terminal windows via ``gnome-terminal`` (or the detected terminal
    emulator), similar to the legacy server behaviour.  In terminal mode the
    tracked process is the **actual Python worker** (not the terminal
    emulator), so liveness detection works correctly.
    """

    def __init__(self, *, redis_url: str | None = None) -> None:
        self._project_root = str(Path.cwd().resolve())
        self._redis_url = redis_url or os.environ.get("REDIS_URL", "")
        self._workers: dict[str, list[ManagedProcess]] = {}
        self._log_dir = os.path.join(os.getcwd(), "logs")
        os.makedirs(self._log_dir, exist_ok=True)
        self._instance_counter: dict[str, int] = {}
        # Window title patterns for terminal viewers — closed via xdotool/wmctrl on shutdown
        self._terminal_identifiers: set[str] = set()
        # Terminal emulator Popen handles — killed directly when xdotool/wmctrl unavailable
        self._terminal_processes: list[subprocess.Popen] = []

    def list_managed(self, worker_name: str) -> list[ManagedProcess]:
        return list(self._workers.get(worker_name, []))

    def _build_env(self) -> dict[str, str]:
        env = os.environ.copy()
        if self._redis_url:
            env["REDIS_URL"] = self._redis_url
        project_root = self._project_root
        existing_pythonpath = env.get("PYTHONPATH", "")
        if project_root not in existing_pythonpath.split(os.pathsep):
            env["PYTHONPATH"] = f"{project_root}{os.pathsep}{existing_pythonpath}" if existing_pythonpath else project_root
        env.pop("SEVER_WORKER_CONSOLE", None)
        env["SEVER_SESSION_TAG"] = SEVER_SESSION_TAG
        env["SEVER_PROJECT_ROOT"] = self._project_root
        return env

    def _detect_terminal_emulator(self) -> str | None:
        for candidate in ("gnome-terminal", "konsole", "xfce4-terminal", "mate-terminal", "lxterminal", "alacritty", "kitty"):
            if shutil.which(candidate):
                return candidate
        return None

    @staticmethod
    def _resolve_python() -> str:
        """Return the Python executable path, preferring venv over system Python.

        If the current process is already inside a venv (sys.prefix != sys.base_prefix),
        use sys.executable directly. Otherwise, look for a .venv/bin/python relative
        to the project root and use it if found. Falls back to sys.executable.
        """
        if sys.prefix != sys.base_prefix:
            return sys.executable
        project_root = os.getcwd()
        venv_python = os.path.join(project_root, ".venv", "bin", "python")
        if os.path.isfile(venv_python):
            return venv_python
        return sys.executable

    def start_worker(self, worker_name: str) -> ManagedProcess:
        definition = get_worker_type_definition(worker_name)
        if definition is None:
            raise ValueError(f"Unknown worker type: {worker_name}")

        count = self._instance_counter.get(worker_name, 0)
        self._instance_counter[worker_name] = count + 1
        instance_id = f"{worker_name}-{count}"
        log_path = os.path.join(self._log_dir, f"worker_{worker_name}_{count}.log")

        env = self._build_env()
        # Enable NVENC hardware acceleration and dynamic GPU picking across both GPUs.
        # hwaccel.py dynamically queries the least loaded GPU (RTX 3080 / RTX 3060 Ti)
        # at render-time instead of rigid static round-robin pinning.
        if worker_name == "overlay_chunk":
            # Enable NVENC hardware acceleration and dynamic GPU picking across both GPUs.
            # hwaccel.py dynamically queries the least loaded GPU (RTX 3080 / RTX 3060 Ti)
            # at render-time instead of rigid static pinning to GPU 0.
            env["SEVER_HWACCEL"] = "nvenc"
            env["SEVER_RENDER_GPU"] = os.getenv("SEVER_RENDER_GPU", "auto")
            env.setdefault("SEVER_FFMPEG_PATH", "/usr/bin/ffmpeg")
        elif worker_name in ("final_concat", "watermark", "audio_chunk", "download"):
            env["SEVER_RENDER_GPU"] = os.getenv("SEVER_RENDER_GPU", "auto")
            env.setdefault("SEVER_HWACCEL", "nvenc")
            env.setdefault("SEVER_FFMPEG_PATH", "/usr/bin/ffmpeg")
        elif worker_name == "stt":
            # Run STT on CPU by default to keep GPU 1 100% dedicated to NVENC video encoding
            env["STT_DEVICE"] = os.getenv("STT_DEVICE", "cpu")

        python_bin = self._resolve_python()
        cmd = [python_bin, "-m", "sever.runtime", "worker", worker_name]

        # 1. Spawn the ACTUAL worker as a tracked background process with log rotation
        _rotate_worker_log_if_needed(log_path)
        log_file = open(log_path, "a")
        worker_process = subprocess.Popen(
            cmd,
            stdout=log_file,
            stderr=log_file,
            env=env,
            cwd=self._project_root,
            preexec_fn=getattr(os, "setsid", None),
        )

        managed = ManagedProcess(
            worker_name=worker_name,
            instance_id=instance_id,
            process=worker_process,
            log_file=log_file,
            log_path=log_path,
        )
        self._workers.setdefault(worker_name, []).append(managed)

        # 2. Optionally open a terminal window showing worker log
        if _is_terminal_mode():
            terminal = self._detect_terminal_emulator()
            if terminal is not None:
                self._open_terminal_viewer(terminal, worker_name, log_path, env, worker_pid=worker_process.pid)

        logger.info(
            "Started worker process %s (instance=%s, pid=%d, log=%s)",
            worker_name, instance_id, worker_process.pid, log_path,
        )
        return managed

    def _open_terminal_viewer(
        self,
        terminal: str,
        worker_name: str,
        log_path: str,
        env: dict[str, str],
        worker_pid: int | None = None,
    ) -> None:
        title = f"sever:{worker_name}:{os.getpid()}"
        pid_flag = f"--pid={worker_pid} " if worker_pid else ""
        bash_code = (
            f"echo -ne '\\033]0;{title}\\007'; "
            f"echo '=== {worker_name} worker ==='; "
            f"tail {pid_flag}-f -n 20 {log_path}"
        )

        if terminal == "gnome-terminal":
            term_cmd = [terminal, f"--title={title}", "--", "bash", "-c", bash_code]
        elif terminal == "konsole":
            term_cmd = [terminal, f"--title={title}", "-e", "bash", "-c", bash_code]
        elif terminal in ("xfce4-terminal", "mate-terminal", "lxterminal"):
            term_cmd = [terminal, "--title", title, "-e", f"bash -c '{bash_code}'"]
        elif terminal == "alacritty":
            term_cmd = [terminal, "-t", title, "-e", "bash", "-c", bash_code]
        elif terminal == "kitty":
            term_cmd = [terminal, "-T", title, "bash", "-c", bash_code]
        else:
            return

        try:
            term_proc = subprocess.Popen(term_cmd, env=env, preexec_fn=getattr(os, "setsid", None),
                                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            self._terminal_identifiers.add(title)
            self._terminal_processes.append(term_proc)
            logger.info("Opened terminal viewer for %s (title=%s)", worker_name, title)
        except Exception:
            logger.exception("Failed to open terminal viewer for %s", worker_name)

    def stop_one(self, worker_name: str) -> bool:
        managed_list = self._workers.get(worker_name, [])
        if not managed_list:
            return False
        managed = managed_list[-1]
        return self._terminate_and_remove(managed, worker_name)

    def reconcile(self, worker_name: str, desired_scale: int) -> dict[str, int | str]:
        defn = get_worker_type_definition(worker_name)
        if defn is None:
            raise ValueError(f"Unknown worker type: {worker_name}")

        # Singleton invariant — last line of defence after reconciler/API. We
        # clamp instead of raise so an out-of-band write to the control hash
        # cannot wedge reconcile_all().
        if defn.singleton and desired_scale > 1:
            logger.warning(
                "Singleton clamp: %s requested desired_scale=%d, forcing 1",
                worker_name,
                desired_scale,
            )
            desired_scale = 1

        self._reap_dead(worker_name)
        self._kill_terminating(worker_name)

        current = self._actual_worker_process_count(worker_name)
        while current < desired_scale:
            self.start_worker(worker_name)
            current += 1
        while current > desired_scale:
            stopped = self._stop_external_worker(worker_name)
            if not stopped:
                stopped = self.stop_one(worker_name)
            if not stopped:
                break
            current -= 1
        return {"worker_name": worker_name, "actual_scale": current, "desired_scale": desired_scale}

    def reconcile_all(self, desired_map: dict[str, int]) -> list[dict[str, int | str]]:
        results = []
        for worker_name in WORKER_TYPE_NAMES:
            desired_scale = desired_map.get(worker_name, 0)
            results.append(self.reconcile(worker_name, desired_scale))
        return results

    def shutdown(self) -> None:
        # Phase 1: close terminal viewers first (tail -f still running, title still set)
        self._kill_all_terminals()

        # Phase 2: batch SIGTERM all workers
        all_managed: list[ManagedProcess] = []
        for worker_name in list(self._workers.keys()):
            all_managed.extend(self._workers.get(worker_name, []))

        for managed in all_managed:
            if managed.process.poll() is not None:
                continue
            logger.info("Shutdown: sending SIGTERM to %s (pgid=%d)", managed.worker_name, managed.process.pid)
            self._kill_process_group(managed, signal.SIGTERM)
            managed.terminating_since = time.monotonic()

        # Phase 3: wait for graceful exit, SIGKILL stragglers
        for managed in all_managed:
            try:
                managed.process.wait(timeout=_KILL_TIMEOUT)
            except subprocess.TimeoutExpired:
                logger.warning(
                    "Shutdown: %s (pgid=%d) still alive after %ds, sending SIGKILL",
                    managed.worker_name, managed.process.pid, _KILL_TIMEOUT,
                )
                self._kill_process_group(managed, signal.SIGKILL)
                try:
                    managed.process.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    pass
            finally:
                try:
                    if managed.log_file is not None:
                        managed.log_file.close()
                except Exception:
                    logger.debug("process_manager: failed to close log file during cleanup")

        self._workers.clear()

    def _kill_all_terminals(self) -> None:
        if self._terminal_identifiers:
            for title in self._terminal_identifiers:
                self._close_windows_by_title(title)
            self._terminal_identifiers.clear()
        # Fallback: kill terminal emulator processes directly when xdotool/wmctrl
        # are unavailable or missed some windows
        for proc in self._terminal_processes:
            if proc.poll() is None:
                try:
                    os.killpg(proc.pid, signal.SIGTERM)
                except (ProcessLookupError, PermissionError, OSError):
                    pass
        self._terminal_processes.clear()

    @staticmethod
    def _close_windows_by_title(title: str) -> None:
        if _HAS_XDOTOOL:
            try:
                result = subprocess.run(
                    ["xdotool", "search", "--name", title],
                    capture_output=True, text=True, timeout=5,
                )
                if result.returncode == 0:
                    for wid in result.stdout.strip().split():
                        if wid:
                            subprocess.run(
                                ["xdotool", "windowclose", wid],
                                capture_output=True, timeout=3,
                            )
                return
            except (subprocess.TimeoutExpired, OSError):
                pass

        if _HAS_WMCTRL:
            try:
                result = subprocess.run(
                    ["wmctrl", "-l"], capture_output=True, text=True, timeout=5,
                )
                if result.returncode == 0:
                    for line in result.stdout.splitlines():
                        if title in line:
                            parts = line.split(maxsplit=3)
                            if parts:
                                subprocess.run(
                                    ["wmctrl", "-ic", parts[0]],
                                    capture_output=True, timeout=3,
                                )
            except (subprocess.TimeoutExpired, OSError):
                pass

    def count_alive(self, worker_name: str) -> int:
        self._reap_dead(worker_name)
        return self._actual_worker_process_count(worker_name)

    def _actual_worker_process_count(self, worker_name: str) -> int:
        return max(len(self._workers.get(worker_name, [])), len(self._external_worker_processes(worker_name)))

    def _external_worker_processes(self, worker_name: str) -> list[psutil.Process]:
        matches: list[psutil.Process] = []
        target = ["-m", "sever.runtime", "worker", worker_name]
        target_len = len(target)
        for proc in psutil.process_iter(["pid", "cmdline", "status", "cwd"]):
            try:
                if not _same_project_process(proc, self._project_root):
                    continue
                cmdline = proc.info.get("cmdline") or []
                if not cmdline or proc.pid == os.getpid():
                    continue
                if proc.status() == psutil.STATUS_ZOMBIE:
                    continue
                exe = os.path.basename(cmdline[0]).lower()
                if "python" not in exe:
                    continue
                for i in range(len(cmdline) - target_len + 1):
                    if cmdline[i : i + target_len] == target:
                        matches.append(proc)
                        break
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
        return matches

    def _stop_external_worker(self, worker_name: str) -> bool:
        managed_pids = {mp.process.pid for mp in self._workers.get(worker_name, [])}
        candidates = [proc for proc in self._external_worker_processes(worker_name) if proc.pid not in managed_pids]
        if not candidates:
            return False
        proc = sorted(candidates, key=lambda p: p.create_time(), reverse=True)[0]
        logger.warning("Stopping unmanaged worker %s pid=%d", worker_name, proc.pid)
        _signal_owned_process(proc, signal.SIGTERM)
        try:
            proc.wait(timeout=_KILL_TIMEOUT)
        except (psutil.TimeoutExpired, psutil.NoSuchProcess):
            _signal_owned_process(proc, getattr(signal, "SIGKILL", 9))
        return True

    def _kill_process_group(self, managed: ManagedProcess, sig: signal.Signals) -> None:
        pid = managed.process.pid
        try:
            os.killpg(pid, sig)
        except (ProcessLookupError, PermissionError, OSError):
            pass

    def _terminate_and_remove(self, managed: ManagedProcess, worker_name: str) -> bool:
        process = managed.process
        pid = process.pid

        if process.poll() is not None:
            logger.info(
                "Worker %s (instance=%s, pid=%d) already exited with code %d",
                worker_name, managed.instance_id, pid, process.returncode,
            )
            self._remove_managed(managed, worker_name)
            return True

        logger.info("Stopping worker %s (instance=%s, pid=%d)", worker_name, managed.instance_id, pid)
        managed.terminating_since = time.monotonic()

        self._kill_process_group(managed, signal.SIGTERM)

        try:
            process.wait(timeout=_KILL_TIMEOUT)
        except subprocess.TimeoutExpired:
            logger.warning(
                "Worker %s (pgid=%d) did not terminate within %ds, sending SIGKILL to group",
                worker_name, pid, _KILL_TIMEOUT,
            )
            self._kill_process_group(managed, signal.SIGKILL)
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                logger.error("Worker %s (pgid=%d) did not die after SIGKILL", worker_name, pid)

        self._remove_managed(managed, worker_name)
        return True

    def _remove_managed(self, managed: ManagedProcess, worker_name: str) -> None:
        try:
            if managed.log_file is not None:
                managed.log_file.close()
        except Exception:
            pass
        managed_list = self._workers.get(worker_name, [])
        if managed in managed_list:
            managed_list.remove(managed)

    def _reap_dead(self, worker_name: str) -> None:
        if hasattr(os, "WNOHANG"):
            try:
                while True:
                    reaped_pid, _ = os.waitpid(-1, os.WNOHANG)
                    if reaped_pid == 0:
                        break
            except (ChildProcessError, OSError):
                pass

        managed_list = self._workers.get(worker_name, [])
        still_alive = []
        for managed in managed_list:
            if managed.process.poll() is None:
                still_alive.append(managed)
            else:
                logger.warning(
                    "Worker %s (instance=%s, pid=%d) exited with code %d, reaping",
                    worker_name, managed.instance_id, managed.process.pid, managed.process.returncode,
                )
                try:
                    if managed.log_file is not None:
                        managed.log_file.close()
                except Exception:
                    logger.debug("process_manager: failed to close log file during cleanup")
        self._workers[worker_name] = still_alive

    def _kill_terminating(self, worker_name: str) -> None:
        now = time.monotonic()
        managed_list = self._workers.get(worker_name, [])
        for managed in managed_list:
            if managed.terminating_since is not None:
                age = now - managed.terminating_since
                if age > _MAX_TERMINATE_AGE:
                    logger.warning(
                        "Worker %s (pgid=%d) still alive %0.1fs after SIGTERM, sending SIGKILL to group",
                        worker_name, managed.process.pid, age,
                    )
                    self._kill_process_group(managed, signal.SIGKILL)
