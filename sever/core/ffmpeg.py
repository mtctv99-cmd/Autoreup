from __future__ import annotations

import asyncio
import logging
import math
import os
import platform
import re
import shutil
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from sever.config.static import (
    get_allow_ffmpeg_cpu_fallback,
    get_apply_speed_max_timeout,
    get_hwaccel_mode,
    get_max_nvenc_sessions,
    get_nvenc_alt_gpu_wait_seconds,
    get_nvenc_final_wait_seconds,
    get_nvenc_oom_cooldown_seconds,
    get_nvenc_oom_wait_cap_seconds,
    get_nvenc_slot_min_ttl_seconds,
    get_nvenc_slot_ttl_cap_seconds,
    get_nvenc_slot_wait_seconds,
    get_render_gpu,
    get_scratch_dir,
    resolve_ffmpeg_path,
    resolve_ffprobe_path,
)
from sever.core.exceptions import FFmpegError, FFmpegTimeoutError, NVENCCapacityError
from sever.core.hwaccel import build_encode_flags, detect_hwaccel, get_nvenc_candidate_gpus, normalize_preset, pick_best_nvenc_gpu

logger = logging.getLogger(__name__)

# Hard ceiling for derived ffmpeg timeouts. duration*2 for 6-8h sources would
# otherwise pin workers/GPU for half a day; jobs longer than this need manual
# handling, not silent multi-hour occupation after a retry storm.
_FFMPEG_MAX_TIMEOUT = 7200  # 2h
# apply_speed re-encodes the WHOLE source at 0.9x, so a 5h+ drama legitimately
# needs more than the generic ceiling: NVENC runs ~0.4x realtime, i.e. ~2h for
# a 5h source and ~4.5h for a 10h one. A 2h cap killed those jobs right after a
# successful BBDown download (FFmpegTimeoutError after 7200s).
_APPLY_SPEED_MAX_TIMEOUT = get_apply_speed_max_timeout()  # 12h by default
# Per-process cap on concurrent full-file speed renders. Cross-process
# bounding is via download worker scale; this stops one worker stacking
# overlapping apply_speed runs against itself.
_APPLY_SPEED_SEMA = asyncio.Semaphore(2)


class _FFmpegProgressTracker:
    """Parse complete CR/LF records, counting only increasing encode counters."""

    def __init__(self) -> None:
        self.pending = b""
        self.counters: dict[str, float] = {}

    def feed(self, chunk: bytes) -> bool:
        records = re.split(rb"[\r\n]", self.pending + chunk)
        # A log line without a terminator must not grow the parser indefinitely.
        self.pending = records.pop()[-8192:]
        advanced = False
        for raw in records:
            line = raw.decode("ascii", errors="ignore").strip()
            values: dict[str, float] = {}
            if re.match(r"^(?:frame|size|Lsize)\s*=", line):
                frame = re.search(r"\bframe\s*=\s*(\d+)(?:\s|$)", line)
                if frame:
                    values["frame"] = float(frame[1])
                timestamp = re.search(r"\btime=\s*(\d+):(\d+):(\d+(?:\.\d+)?)(?:\s|$)", line)
                if timestamp:
                    values["time"] = int(timestamp[1]) * 3600 + int(timestamp[2]) * 60 + float(timestamp[3])
                size = re.search(r"\b(?:Lsize|size)=\s*(\d+(?:\.\d+)?)([kKMGT]?)i?B(?:\s|$)", line)
                if size:
                    values["bytes"] = float(size[1]) * 1024 ** ("KMGT".find(size[2].upper()) + 1 if size[2] else 0)
            counter = re.fullmatch(r"(out_time_us|out_time_ms|total_size|frame)=(\d+)", line)
            if counter:
                metric = "time" if counter[1].startswith("out_time_") else ("bytes" if counter[1] == "total_size" else "frame")
                values[metric] = float(counter[2]) / (1_000_000 if metric == "time" else 1)
            timestamp = re.fullmatch(r"out_time=(\d+):(\d+):(\d+(?:\.\d+)?)", line)
            if timestamp:
                values["time"] = int(timestamp[1]) * 3600 + int(timestamp[2]) * 60 + float(timestamp[3])
            for metric, value in values.items():
                if value > self.counters.get(metric, 0):
                    self.counters[metric] = value
                    advanced = True
        return advanced


class FFmpegRunner:
    """Core FFmpeg operations wrapper with GPU support."""

    def __init__(self, ffmpeg_path: str | None = None, ffprobe_path: str | None = None, redis: Any | None = None):
        self.ffmpeg_path = ffmpeg_path or self._default_binary("ffmpeg")
        self.ffprobe_path = ffprobe_path or self._default_binary("ffprobe")
        self.hwaccel = detect_hwaccel(self.ffmpeg_path, get_hwaccel_mode())
        self.encoder = self.hwaccel.encoder
        self.use_gpu = self.hwaccel.use_gpu
        self._redis = redis

    async def _get_redis(self) -> Any:
        if self._redis is not None:
            return self._redis
        try:
            import redis.asyncio as aioredis
            from sever.config.static import get_redis_url
            self._redis = aioredis.from_url(get_redis_url(), decode_responses=True)
            return self._redis
        except Exception:
            return None

    async def _acquire_nvenc_slot(
        self, ttl: int = 1800, max_wait: float = 30.0, gpu_index: int | None = None
    ) -> tuple[int | None, str | None]:
        redis = await self._get_redis()
        if redis is None:
            return None, None

        max_slots = get_max_nvenc_sessions()
        my_pid = os.getpid()
        token = f"{my_pid}:{uuid.uuid4().hex}"
        start_time = time.time()
        gpu_prefix = f"gpu{gpu_index}:" if gpu_index is not None else ""
        safe_ttl = min(get_nvenc_slot_ttl_cap_seconds(), max(get_nvenc_slot_min_ttl_seconds(), ttl))

        while time.time() - start_time < max_wait:
            for slot_id in range(1, max_slots + 1):
                key = f"ffmpeg_nvenc:slot:{gpu_prefix}{slot_id}"
                try:
                    acquired = await redis.set(key, token, nx=True, ex=safe_ttl)
                    if acquired:
                        return slot_id, token
                    # ponytail: wait for TTL after a worker crash; its FFmpeg
                    # child may still encode. Reclaim early only with child ownership.
                except Exception as exc:
                    logger.warning("Redis NVENC lock acquire error: %s", exc)
                    return None, None
            await asyncio.sleep(0.5)

        return None, None

    async def _release_nvenc_slot(
        self, slot_id: int | None, token: str | None, gpu_index: int | None = None
    ) -> None:
        if slot_id is None or token is None:
            return
        redis = await self._get_redis()
        if redis is None:
            return
        gpu_prefix = f"gpu{gpu_index}:" if gpu_index is not None else ""
        key = f"ffmpeg_nvenc:slot:{gpu_prefix}{slot_id}"
        lua = """
        if redis.call('get', KEYS[1]) == ARGV[1] then
            return redis.call('del', KEYS[1])
        else
            return 0
        end
        """
        try:
            await redis.eval(lua, 1, key, token)
        except Exception as exc:
            logger.warning("Redis NVENC lock release error for slot %s (GPU %s): %s", slot_id, gpu_index, exc)

    _NVENC_OOM_COOLDOWN_KEY = "ffmpeg:nvenc:oom_cooldown"

    async def _set_nvenc_oom_cooldown(self, seconds: int) -> None:
        try:
            redis = await self._get_redis()
        except Exception:
            return
        if redis is None:
            return
        try:
            await redis.set(self._NVENC_OOM_COOLDOWN_KEY, "1", ex=seconds)
        except Exception as exc:
            logger.debug("Redis NVENC OOM cooldown write failed: %s", exc)

    async def _wait_nvenc_oom_cooldown(self) -> None:
        try:
            redis = await self._get_redis()
        except Exception:
            return
        if redis is None:
            return
        try:
            ttl = await redis.ttl(self._NVENC_OOM_COOLDOWN_KEY)
        except Exception:
            return
        if ttl and ttl > 0:
            wait = min(float(ttl), get_nvenc_oom_wait_cap_seconds())
            logger.info("NVENC OOM cooldown active; waiting %.1fs before encoding", wait)
            await asyncio.sleep(wait)

    @staticmethod
    def _default_binary(name: str) -> str:
        """Resolve the ffmpeg/ffprobe binary.

        Honors SEVER_FFMPEG_PATH / SEVER_FFPROBE_PATH (via static config),
        then the repo-local tools dir, then PATH.
        """
        resolved = resolve_ffmpeg_path() if name == "ffmpeg" else resolve_ffprobe_path()
        path = Path(resolved)
        if path.is_file():
            return str(path.resolve())
        return name

    @staticmethod
    def _set_or_insert_nvenc_gpu(cmd: List[str], gpu: int) -> List[str]:
        """Ensure -gpu <gpu_index> is passed as an output/encoding option, never before -i."""
        new_cmd = list(cmd)
        if "-gpu" in new_cmd:
            idx = new_cmd.index("-gpu")
            if "-i" in new_cmd and idx < new_cmd.index("-i"):
                if idx + 1 < len(new_cmd):
                    new_cmd.pop(idx + 1)
                new_cmd.pop(idx)
            else:
                if idx + 1 < len(new_cmd):
                    new_cmd[idx + 1] = str(gpu)
                    return new_cmd
                new_cmd.pop(idx)
        for opt in ("-c:v", "-vcodec"):
            if opt in new_cmd:
                idx = new_cmd.index(opt) + 2
                new_cmd[idx:idx] = ["-gpu", str(gpu)]
                return new_cmd
        if len(new_cmd) > 1:
            insert_at = len(new_cmd) - 1
            new_cmd[insert_at:insert_at] = ["-gpu", str(gpu)]
        else:
            new_cmd.extend(["-gpu", str(gpu)])
        return new_cmd

    async def _count_active_nvenc_slots(self, gpu_indices: list[int]) -> dict[int, int]:
        if not gpu_indices:
            return {}
        try:
            redis = await self._get_redis()
        except Exception:
            return {}
        if redis is None or not hasattr(redis, "mget"):
            return {}
        max_slots = max(1, get_max_nvenc_sessions())
        keys = [f"ffmpeg_nvenc:slot:gpu{gpu}:{slot_id}" for gpu in gpu_indices for slot_id in range(1, max_slots + 1)]
        try:
            values = await redis.mget(keys)
        except Exception:
            return {}
        counts: dict[int, int] = {}
        idx = 0
        for gpu in gpu_indices:
            counts[gpu] = sum(1 for v in values[idx : idx + max_slots] if v is not None)
            idx += max_slots
        return counts

    async def _run_command(
        self,
        cmd: List[str],
        timeout: Optional[float] = None,
        stall_timeout: Optional[float] = None,
        **kwargs: Any,
    ) -> Tuple[bytes, bytes]:
        """Run an FFmpeg/FFprobe command with smart stall detection and CPU fallback.

        Monitors output file growth during execution. If the output file size
        stops growing and no stream activity occurs for `stall_timeout` seconds,
        the process is considered stalled and terminated.
        """
        nvenc_failover_attempted = bool(kwargs.pop("_nvenc_failover_attempted", False))
        session_failure = kwargs.pop('_nvenc_session_failure', None)
        explicitly_pinned_gpu = False
        if "-gpu" in cmd:
            try:
                gpu_idx = cmd.index("-gpu")
                if "-i" not in cmd or gpu_idx > cmd.index("-i"):
                    explicitly_pinned_gpu = True
            except ValueError:
                pass
        gpu_pinned = get_render_gpu() != "auto" or (explicitly_pinned_gpu and not nvenc_failover_attempted)
        # If NVENC encoder is used in cmd, cap concurrency via per-GPU Redis slot lock.
        is_nvenc = any(c in cmd for c in ("h264_nvenc", "hevc_nvenc", "nvenc"))
        slot_id = None
        token = None
        target_gpu = None
        if is_nvenc:
            await self._wait_nvenc_oom_cooldown()
            if not explicitly_pinned_gpu:
                initial_candidates = get_nvenc_candidate_gpus()
                if initial_candidates:
                    active_slots = await self._count_active_nvenc_slots(initial_candidates)
                    ordered = (
                        get_nvenc_candidate_gpus(active_slots=active_slots)
                        if active_slots else initial_candidates
                    )
                    target_gpu = ordered[0] if ordered else initial_candidates[0]
                    cmd = self._set_or_insert_nvenc_gpu(cmd, target_gpu)
            if "-gpu" in cmd:
                try:
                    target_gpu = int(cmd[cmd.index("-gpu") + 1])
                except (ValueError, IndexError):
                    pass
            # Keep the slot for the whole encode. A long speed/sticker job
            # outlives a 30-minute lease; expiring it made the picker think
            # the GPU was free and over-subscribe it.
            ttl = max(1800, int(timeout or _FFMPEG_MAX_TIMEOUT) + 60)
            # Wait for a slot so worker yields to GPU queue rather than instantly dropping to CPU
            slot_id, token = await self._acquire_nvenc_slot(
                ttl=ttl, max_wait=get_nvenc_slot_wait_seconds(), gpu_index=target_gpu
            )
            if slot_id is None and token is None:
                # If the command pins a GPU explicitly, don't silently move it.
                # Otherwise reserve and try each healthy GPU before considering CPU.
                if not gpu_pinned and not nvenc_failover_attempted:
                    for candidate_gpu in get_nvenc_candidate_gpus(exclude={target_gpu} if target_gpu is not None else None):
                        slot_id, token = await self._acquire_nvenc_slot(
                            ttl=ttl, max_wait=get_nvenc_alt_gpu_wait_seconds(), gpu_index=candidate_gpu,
                        )
                        if slot_id is not None:
                            target_gpu = candidate_gpu
                            cmd = self._set_or_insert_nvenc_gpu(cmd, candidate_gpu)
                            logger.info("NVENC capacity: selected GPU %d after initial slot was unavailable", candidate_gpu)
                            break
                if slot_id is None and token is None:
                    allow_cpu = get_allow_ffmpeg_cpu_fallback()
                    if not allow_cpu:
                        # With CPU fallback disabled, failing here only burns stage
                        # retry budget while the GPU is legitimately busy. Wait for
                        # a slot like a queue instead of erroring out.
                        slot_id, token = await self._acquire_nvenc_slot(
                            ttl=ttl, max_wait=get_nvenc_final_wait_seconds(), gpu_index=target_gpu,
                        )
                        if slot_id is None and token is None:
                            if session_failure is not None:
                                raise session_failure
                            redis = await self._get_redis()
                            prefix = f'gpu{target_gpu}:' if target_gpu is not None else ''
                            keys = [f'ffmpeg_nvenc:slot:{prefix}{i}' for i in range(1, get_max_nvenc_sessions() + 1)]
                            if redis is not None and keys:
                                try:
                                    busy = await redis.exists(*keys) == len(keys)
                                except Exception:
                                    busy = False
                                if busy:
                                    raise NVENCCapacityError('NVENC capacity limit reached (all eligible GPU slots busy)')
                            raise FFmpegError('NVENC reservation unavailable and CPU fallback disabled')
                    else:
                        logger.warning(
                            "NVENC capacity limit reached or no GPU slot available. Falling back to CPU libx264 encoding.",
                        )
                        cpu_cmd = self._rewrite_to_cpu_cmd(cmd)
                        return await self._run_command(cpu_cmd, timeout=timeout, stall_timeout=stall_timeout, **kwargs)

        try:
            try:
                return await self._execute_subprocess(cmd, timeout=timeout, stall_timeout=stall_timeout, **kwargs)
            except FFmpegTimeoutError:
                # A stalled graph or exhausted deadline must reach its caller;
                # switching GPUs would restart the same work and timeout budget.
                raise
            except FFmpegError as exc:
                message = str(exc).lower()
                oom = any(marker in message for marker in (
                    "out of memory", "outofmemory", "cu_ctxcreate", "cuda_error_out_of_memory",
                ))
                if is_nvenc and oom and not nvenc_failover_attempted:
                    # VRAM was exhausted (usually another stage's model or too
                    # many sessions). Retrying immediately just reproduces the
                    # OOM and burns the job's retry budget, so cool the whole
                    # host down first and retry the same GPU once.
                    cooldown = get_nvenc_oom_cooldown_seconds()
                    await self._set_nvenc_oom_cooldown(cooldown)
                    logger.warning("FFmpeg NVENC out of memory; cooling down %ss before retry: %s", cooldown, exc)
                    if slot_id is not None and token is not None:
                        await self._release_nvenc_slot(slot_id, token, gpu_index=target_gpu)
                        slot_id = token = None
                    return await self._run_command(
                        cmd,
                        timeout=timeout,
                        stall_timeout=stall_timeout,
                        _nvenc_failover_attempted=True,
                        **kwargs,
                    )
                session_error = any(marker in message for marker in (
                    "openencodesessionex", "incompatible client key", "nvenc encoder session",
                    "hardware encoder failed", "unsupported device", "no nvenc capable devices",
                ))
                if is_nvenc and session_error and not nvenc_failover_attempted and not gpu_pinned:
                    failed_gpu = target_gpu
                    for candidate_gpu in get_nvenc_candidate_gpus(exclude={failed_gpu} if failed_gpu is not None else None):
                        retry_cmd = self._set_or_insert_nvenc_gpu(cmd, candidate_gpu)
                        logger.warning("FFmpeg encode failed on GPU %s; retrying once on eligible GPU %s: %s", failed_gpu, candidate_gpu, exc)
                        if slot_id is not None and token is not None:
                            await self._release_nvenc_slot(slot_id, token, gpu_index=target_gpu)
                            slot_id = token = None
                        return await self._run_command(
                            retry_cmd,
                            timeout=timeout,
                            stall_timeout=stall_timeout,
                            _nvenc_failover_attempted=True,
                            _nvenc_session_failure=exc,
                            **kwargs,
                        )
                raise
        finally:
            if slot_id is not None and token is not None:
                await self._release_nvenc_slot(slot_id, token, gpu_index=target_gpu)

    async def _execute_subprocess(
        self,
        cmd: List[str],
        timeout: Optional[float] = None,
        stall_timeout: Optional[float] = None,
        **kwargs: Any,
    ) -> Tuple[bytes, bytes]:
        resolved_stall_timeout = stall_timeout if stall_timeout is not None else 90.0
        output_path: Optional[Path] = None
        if len(cmd) > 1 and not cmd[-1].startswith("-") and cmd[-1] != "-":
            try:
                candidate = Path(cmd[-1])
                output_path = candidate
            except Exception:
                output_path = None

        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )

        loop = asyncio.get_running_loop()
        start_time = loop.time()
        last_activity = start_time
        last_size = 0
        if output_path and output_path.exists():
            try:
                last_size = output_path.stat().st_size
            except OSError:
                last_size = 0

        stdout_chunks: list[bytes] = []
        stderr_chunks: list[bytes] = []
        # Raw stdout is progress only when the command explicitly writes media
        # there. A -progress pipe:1 stream must pass counter parsing instead.
        stdout_media = bool(cmd and cmd[-1] in {"-", "pipe:1", "pipe:"})
        if any(cmd[i] == "-progress" and cmd[i + 1] in {"-", "pipe:1", "pipe:"}
               for i in range(len(cmd) - 1)):
            stdout_media = False

        async def _read_stream(reader: asyncio.StreamReader, accumulator: list[bytes], *, media: bool = False) -> None:
            nonlocal last_activity
            progress = _FFmpegProgressTracker()
            while True:
                chunk = await reader.read(4096)
                if not chunk:
                    break
                accumulator.append(chunk)
                if media or progress.feed(chunk):
                    last_activity = loop.time()

        stdout_task = asyncio.create_task(_read_stream(proc.stdout, stdout_chunks, media=stdout_media))
        stderr_task = asyncio.create_task(_read_stream(proc.stderr, stderr_chunks))

        try:
            while True:
                try:
                    poll_interval = min(1.0, max(0.01, resolved_stall_timeout / 2))
                    if timeout is not None:
                        poll_interval = min(poll_interval, max(0.01, timeout / 2))
                    await asyncio.wait_for(proc.wait(), timeout=poll_interval)
                    break
                except asyncio.TimeoutError:
                    pass

                now = loop.time()

                # Check output file size growth
                if output_path and output_path.exists():
                    try:
                        current_size = output_path.stat().st_size
                        if current_size > last_size:
                            last_activity = now
                            last_size = current_size
                    except OSError:
                        pass

                # Diagnostic chatter does not establish encoding progress.
                if now - last_activity > resolved_stall_timeout:
                    proc.kill()
                    await proc.wait()
                    cmd_str = " ".join(str(c) for c in cmd)
                    logger.error("FFmpeg stalled (%0.1fs without encode progress or file growth): %s", resolved_stall_timeout, cmd_str)
                    raise FFmpegTimeoutError(f"FFmpeg stalled after {resolved_stall_timeout}s without encode progress or file growth")

                # Total timeout check
                if timeout is not None and (now - start_time > timeout):
                    proc.kill()
                    await proc.wait()
                    cmd_str = " ".join(str(c) for c in cmd)
                    logger.error("FFmpeg command timed out (%0.1fs): %s", timeout, cmd_str)
                    raise FFmpegTimeoutError(f"FFmpeg timed out after {timeout}s")

            await asyncio.gather(stdout_task, stderr_task, return_exceptions=True)
            await proc.wait()
        except (asyncio.CancelledError, FFmpegTimeoutError):
            try:
                proc.kill()
            except Exception:
                pass
            # Keep readers alive until EOF: cancelling them before wait() can
            # leave full pipe transports paused and prevent process reaping.
            await asyncio.gather(stdout_task, stderr_task, proc.wait(), return_exceptions=True)
            raise
        except Exception as e:
            try:
                proc.kill()
            except Exception:
                pass
            await asyncio.gather(stdout_task, stderr_task, proc.wait(), return_exceptions=True)
            cmd_str = " ".join(str(c) for c in cmd)
            logger.exception("FFmpeg execution error: %s", cmd_str)
            raise FFmpegError(f"FFmpeg execution error: {e}")

        stdout = b"".join(stdout_chunks)
        stderr = b"".join(stderr_chunks)

        if proc.returncode != 0:
            cmd_str = " ".join(str(c) for c in cmd)
            err_msg = stderr.decode(errors="replace").strip()
            # If a hardware encoder failed (NVENC/VAAPI/CUDA/QSV session error), retry automatically with CPU libx264
            hw_error_markers = (
                "h264_nvenc",
                "OpenEncodeSessionEx",
                "Error while opening encoder",
                "incompatible client key",
                "Cannot load libcuda.so",
                "Device creation failed",
                "Failed to initialise VAAPI connection",
                "Failed to create a VAAPI device",
                "No VA display found",
                "Cannot open DRM device",
                "vaInitialize",
                "vaDeriveImage",
                "No NVENC capable devices found",
                "out of memory",
                "Error initializing filter 'hwupload'",
                "No such file or directory",
                "Impossible to convert between the formats",
                "Error opening filters",
                "Function not implemented",
                "Invalid device",
            )
            if any(marker.lower() in err_msg.lower() for marker in hw_error_markers) and any(c in cmd for c in ("h264_nvenc", "h264_vaapi", "h264_qsv", "-hwaccel")):
                allow_cpu = get_allow_ffmpeg_cpu_fallback()
                if not allow_cpu:
                    logger.error("FFmpeg hardware encoder error (NVENC/HW OOM or session limit). CPU fallback disabled by policy to prevent host starvation:\n%s", err_msg)
                    raise FFmpegError(f"Hardware encoder failed ({err_msg}). CPU fallback disabled; deferring for GPU retry.")
                logger.warning(
                    "FFmpeg hardware encoder error detected. Retrying with CPU libx264 fallback:\n%s",
                    err_msg,
                )
                cpu_cmd = self._rewrite_to_cpu_cmd(cmd)
                return await self._run_command(cpu_cmd, timeout=timeout)

            logger.error("FFmpeg command failed: %s\nstderr: %s", cmd_str, err_msg)
            raise FFmpegError(f"FFmpeg failed with exit code {proc.returncode}: {err_msg}")
        return stdout, stderr

    def _rewrite_to_cpu_cmd(self, cmd: List[str]) -> List[str]:
        """Convert a hardware-accelerated FFmpeg command to CPU libx264 software encoding."""
        new_cmd = []
        skip_next = False
        for i, token in enumerate(cmd):
            if skip_next:
                skip_next = False
                continue
            if token in ("-hwaccel", "-filter_hw_device", "-gpu", "-init_hw_device", "-extra_hw_frames", "-hwaccel_device", "-hwaccel_output_format"):
                skip_next = True
                continue
            if token in ("-rc:v", "-spatial-aq", "-temporal-aq"):
                skip_next = True
                continue
            if token == "-global_quality":
                if i + 1 < len(cmd):
                    new_cmd.extend(["-crf", cmd[i + 1]])
                    skip_next = True
                    continue
            if token == "-cq":
                # Convert NVENC -cq to libx264 -crf
                if i + 1 < len(cmd):
                    new_cmd.extend(["-crf", cmd[i + 1]])
                    skip_next = True
                    continue
            if token == "-preset":
                if i + 1 < len(cmd):
                    val = cmd[i + 1]
                    norm_preset = normalize_preset("libx264", val)
                    new_cmd.extend([token, norm_preset])
                    skip_next = True
                    continue
            if token in ("h264_nvenc", "h264_vaapi", "h264_qsv"):
                new_cmd.append("libx264")
                continue
            if token in ("-filter:v", "-vf", "-filter_complex"):
                if i + 1 < len(cmd):
                    val = cmd[i + 1]
                    # strip hwupload and nv12 conversions if present
                    val = (
                        val.replace(",format=nv12,hwupload", "")
                        .replace("format=nv12,hwupload,", "")
                        .replace("format=nv12,hwupload", "null")
                        .replace(",hwupload", "")
                        .replace("hwupload,", "")
                        .replace("hwupload", "null")
                    )
                    new_cmd.extend([token, val])
                    skip_next = True
                    continue
            new_cmd.append(token)
        # Cap CPU threads to 4 so software encode does not pin all host cores
        if "-threads" not in new_cmd:
            new_cmd.extend(["-threads", "4"])
        else:
            t_idx = new_cmd.index("-threads")
            if t_idx + 1 < len(new_cmd):
                new_cmd[t_idx + 1] = "4"
        return new_cmd

    async def get_duration(self, path: str) -> float:
        """Get media duration."""
        cmd = [self.ffprobe_path, "-v", "error", "-show_entries", "format=duration", "-of", "default=noprint_wrappers=1:nokey=1", path]
        try:
            stdout, _ = await self._run_command(cmd, timeout=30)
            return float(stdout.decode().strip())
        except Exception as e:
            logger.warning("Failed to get duration with ffprobe for %s: %s", path, e)
            return await self._get_duration_with_ffmpeg(path)

    async def get_video_stream_duration(self, path: str) -> float:
        """Get video stream duration (excludes audio-only tail)."""
        cmd = [
            self.ffprobe_path, "-v", "error",
            "-select_streams", "v:0",
            "-show_entries", "stream=duration",
            "-of", "default=noprint_wrappers=1:nokey=1",
            path,
        ]
        try:
            stdout, _ = await self._run_command(cmd, timeout=30)
            value = stdout.decode(errors="replace").strip()
            return float(value) if value else 0.0
        except Exception as e:
            logger.warning("Failed to get video stream duration for %s: %s", path, e)
            return await self.get_duration(path)

    async def get_dimensions(self, path: str) -> Tuple[int, int]:
        """Return ``(width, height)`` of the first video stream, or ``(0, 0)``."""
        cmd = [
            self.ffprobe_path, "-v", "error",
            "-select_streams", "v:0",
            "-show_entries", "stream=width,height",
            "-of", "csv=s=x:p=0",
            path,
        ]
        try:
            stdout, _ = await self._run_command(cmd, timeout=30)
            value = stdout.decode(errors="replace").strip()
            if "x" in value:
                width_str, height_str = value.split("x", 1)
                return int(width_str), int(height_str)
            return 0, 0
        except Exception as e:
            logger.warning("Failed to get dimensions for %s: %s", path, e)
            return 0, 0

    async def _get_duration_with_ffmpeg(self, path: str) -> float:
        proc = await asyncio.create_subprocess_exec(
            self.ffmpeg_path,
            "-i",
            path,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            _stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=30)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            logger.warning("FFmpeg duration probe timed out for %s", path)
            return 0.0
        except Exception as e:
            proc.kill()
            await proc.wait()
            logger.warning("Failed to get duration with ffmpeg for %s: %s", path, e)
            return 0.0

        match = re.search(r"Duration: (\d+):(\d+):(\d+(?:\.\d+)?)", stderr.decode(errors="replace"))
        if not match:
            return 0.0
        hours, minutes, seconds = match.groups()
        return int(hours) * 3600 + int(minutes) * 60 + float(seconds)

    async def has_stream(self, path: str, stream_selector: str) -> bool:
        """Return whether a media file contains the requested stream."""
        if not path or not Path(path).exists():
            return False
        cmd = [
            self.ffprobe_path,
            "-v",
            "error",
            "-select_streams",
            stream_selector,
            "-show_entries",
            "stream=codec_type",
            "-of",
            "csv=p=0",
            path,
        ]
        try:
            stdout, _ = await self._run_command(cmd, timeout=30)
            return bool(stdout.decode(errors="replace").strip())
        except Exception as e:
            logger.warning("Failed to probe stream %s for %s: %s", stream_selector, path, e)
            return False

    async def has_video_stream(self, path: str) -> bool:
        return await self.has_stream(path, "v:0")

    async def has_audio_stream(self, path: str) -> bool:
        return await self.has_stream(path, "a:0")

    async def detect_edge_silence(
        self,
        path: str,
        *,
        noise_threshold: int = -30,
        min_duration: float = 0.2,
    ) -> tuple[float, float]:
        try:
            from pydub import AudioSegment
            from pydub.silence import detect_silence
        except ImportError:
            return 0.0, 0.0

        temp_audio = ""
        try:
            source_path = path
            if Path(path).suffix.lower() == ".mp4":
                temp_audio = str(Path(get_scratch_dir()) / f"sever-silence-{uuid.uuid4().hex}.wav")
                cmd = [self.ffmpeg_path, "-y", "-i", path, "-vn", "-acodec", "pcm_s16le", "-ar", "44100", "-ac", "2", temp_audio]
                await self._run_command(cmd, timeout=60)
                source_path = temp_audio

            audio = AudioSegment.from_file(source_path)
            silences = detect_silence(
                audio,
                min_silence_len=int(min_duration * 1000),
                silence_thresh=noise_threshold,
            )
            if not silences:
                return 0.0, 0.0

            start = silences[0][1] / 1000.0 if silences[0][0] == 0 else 0.0
            end = (silences[-1][1] - silences[-1][0]) / 1000.0 if silences[-1][1] >= len(audio) - 100 else 0.0
            return start, end
        except Exception as e:
            logger.warning("Failed to detect edge silence for %s: %s", path, e)
            return 0.0, 0.0
        finally:
            if temp_audio and Path(temp_audio).exists():
                Path(temp_audio).unlink()

    def _hw_encoder(self) -> str:
        """Return the active hardware encoder when it is NVENC, else libx264.

        QSV/VAAPI need device init + hwupload plumbing that only the main
        overlay render path wires up; legacy helpers stay NVENC-or-CPU.
        """
        if self.use_gpu and "nvenc" in self.encoder:
            return self.encoder
        return "libx264"

    def _hw_encode_options(self, filter_v: str | None = None) -> tuple[list[str], str | None, str]:
        """Return ``(pre_flags, filter-with-hwupload, encoder)`` for the active encoder.

        NVENC accepts CPU frames directly; QSV/VAAPI need device init flags
        plus a ``hwupload`` in the filter chain before their encoder can run.
        CPU returns the input untouched with libx264.
        """
        if not self.use_gpu:
            return [], filter_v, "libx264"
        if "nvenc" in self.encoder:
            return [], filter_v, self.encoder
        suffix = self.hwaccel.filter_suffix  # ",format=nv12,hwupload"
        if filter_v and filter_v.endswith("]"):
            # filter_v is a link label like "[v]": the suffix must not start
            # with a comma, or ffmpeg parses an empty filter name and fails
            # with "No such filter: ''".
            fv = filter_v + suffix.lstrip(",")
        else:
            fv = filter_v + suffix if filter_v else suffix.lstrip(",")
        return list(self.hwaccel.pre_flags), fv, self.encoder

    async def extract_segment(self, input_path: str, output_path: str, start_s: float, duration_s: float) -> bool:
        """Frame-accurate segment extraction via re-encode.

        Stream copy (``-c copy``) can only cut at keyframes: the extracted
        chunk starts up to one GOP before the requested point and runs long,
        drifting out of sync with the sample-accurately cut audio chunk and
        scrambling chunk boundaries in the final concat. Re-encoding keeps the
        fast input-side ``-ss`` seek but discards decoded frames up to the
        exact timestamp, so the chunk starts precisely at ``start_s``.
        """
        pre_flags, filter_v, encoder = self._hw_encode_options()
        preset = normalize_preset(encoder, "veryfast")
        cmd = [self.ffmpeg_path, "-hide_banner", "-y"]
        cmd.extend(pre_flags)
        cmd.extend(["-ss", f"{start_s:.3f}", "-i", input_path, "-t", f"{duration_s:.3f}"])
        if filter_v:
            cmd.extend(["-vf", filter_v])
        else:
            cmd.extend(["-pix_fmt", "yuv420p"])
        cmd.extend(["-c:v", encoder, *build_encode_flags(encoder, preset, "19", gpu_index=self.hwaccel.gpu_index if self.use_gpu else None)])
        cmd.extend([
            "-c:a", "aac",
            "-b:a", "192k",
            "-avoid_negative_ts", "make_zero",
            output_path,
        ])
        await self._run_command(cmd, timeout=600)
        return True

    async def convert_to_cfr(self, input_path: str, output_path: str, fps: int = 30) -> bool:
        """Convert variable frame rate to constant frame rate."""
        pre_flags, filter_v, encoder = self._hw_encode_options()
        cmd = [self.ffmpeg_path, "-y"]
        cmd.extend(pre_flags)
        cmd.extend(["-i", input_path, "-vsync", "cfr", "-r", str(fps)])
        if filter_v:
            cmd.extend(["-vf", filter_v])
        cmd.extend(["-c:v", encoder, "-c:a", "copy", output_path])
        await self._run_command(cmd, timeout=300)
        return True

    async def apply_speed(self, input_path: str, speed: float, output_path: str, start_time: float = 0.0) -> bool:
        """Apply speed factor to both video and audio, optionally seeking to start_time."""
        # Audio filter (handle nesting for speeds > 2.0 or < 0.5)
        # Standard atempo is [0.5, 2.0]
        a_filter = []
        curr_s = speed
        while curr_s > 2.0:
            a_filter.append("atempo=2.0")
            curr_s /= 2.0
        while curr_s < 0.5:
            a_filter.append("atempo=0.5")
            curr_s /= 0.5
        a_filter.append(f"atempo={curr_s}")

        pre_flags, filter_v, encoder = self._hw_encode_options(
            f"setpts=(PTS-STARTPTS)*{1/speed}"
        )
        has_second_audio = await self.has_stream(input_path, "a:1")
        a_filter_str = ",".join(a_filter)
        cmd = [self.ffmpeg_path, "-y"]
        if start_time > 0:
            cmd.extend(["-ss", f"{start_time:.3f}"])
        cmd.extend([*pre_flags, "-i", input_path])
        if has_second_audio:
            filter_complex = f"[0:v]{filter_v}[vout];[0:a:0]{a_filter_str}[a0];[0:a:1]{a_filter_str}[a1]"
            cmd.extend(["-filter_complex", filter_complex])
            cmd.extend(["-map", "[vout]", "-map", "[a0]", "-map", "[a1]"])
        else:
            cmd.extend(["-filter:v", filter_v])
            cmd.extend(["-filter:a", a_filter_str])
        # Render to a side file and rename on success: a killed encode would
        # otherwise leave a moov-less mp4 at output_path that later retries
        # reuse, so audio_chunk/STT fail forever on a duration-0 file.
        tmp_output = f"{output_path}.part{Path(output_path).suffix}"
        cmd.extend(["-c:v", encoder, "-c:a", "aac", "-b:a", "160k", "-ar", "44100", "-ac", "2", tmp_output])

        duration = await self.get_duration(input_path)
        calc_timeout = max(600, int(duration * 2.0)) if duration > 0 else 1800
        calc_timeout = min(calc_timeout, _APPLY_SPEED_MAX_TIMEOUT)
        try:
            async with _APPLY_SPEED_SEMA:
                await self._run_command(cmd, timeout=calc_timeout)
        except BaseException:
            # A killed encode must not leave a moov-less side file behind for
            # a later retry to mistake for a usable artifact.
            try:
                os.unlink(tmp_output)
            except OSError:
                pass
            raise
        if os.path.exists(tmp_output):
            os.replace(tmp_output, output_path)
        return True

    @staticmethod
    def sticker_filter(
        width: int, position: str, margin: int, key_color: str = "0xFFFFFF",
        similarity: float = 0.30, blend: float = 0.10,
    ) -> tuple[str, str]:
        """Return ``(filter_complex, overlay_xy)`` for a looping GIF sticker.

        The source GIF has no alpha channel (white background baked into
        pixels), so the white is keyed out before scaling.
        """
        if position == "top-left":
            xy = f"{margin}:{margin}"
        elif position == "top-right":
            xy = f"W-w-{margin}:{margin}"
        elif position == "bottom-left":
            xy = f"{margin}:H-h-{margin}"
        elif position == "bottom-right":
            xy = f"W-w-{margin}:H-h-{margin}"
        else:
            xy = f"W-w-{margin}:{margin}"
        filt = (
            f"[1:v]colorkey={key_color}:{similarity}:{blend},"
            f"scale={width}:-2[sticker];"
            f"[0:v][sticker]overlay={xy}:format=auto[vout]"
        )
        return filt, xy

    @staticmethod
    def full_frame_chroma_filter(
        target_w: int,
        target_h: int,
        position: str = "bottom",
        margin: int = 0,
        key_color: str = "0x00FF00",
        similarity: float = 0.12,
        blend: float = 0.06,
    ) -> str:
        """Fit a chroma source inside the frame, key it, overlay across the frame."""
        if position == "top":
            xy = f"(W-w)/2:{margin}"
        elif position == "center":
            xy = f"(W-w)/2:(H-h)/2"
        elif position == "top-right":
            xy = f"W-w-{margin}:{margin}"
        elif position == "bottom-right":
            xy = f"W-w-{margin}:H-h-{margin}"
        else:
            xy = f"(W-w)/2:H-h-{margin}"
        return (
            f"[1:v]scale={target_w}:{target_h}:force_original_aspect_ratio=decrease:flags=lanczos,"
            f"chromakey={key_color}:{similarity}:{blend},format=rgba[sticker];"
            f"[0:v][sticker]overlay={xy}:format=auto[vout]"
        )

    async def overlay_full_frame_chroma(
        self,
        input_path: str,
        video_path: str,
        output_path: str,
        *,
        width_ratio: float = 0.8,
        position: str = "bottom",
        margin: int = 0,
        key_color: str = "0x00FF00",
        similarity: float = 0.12,
        blend: float = 0.06,
    ) -> bool:
        """Overlay a looping chroma video across the whole frame, keeping audio."""
        src_w, src_h = await self.get_dimensions(input_path)
        if src_w <= 0 or src_h <= 0:
            logger.error("overlay_full_frame_chroma: cannot read dimensions of %s", input_path)
            return False
        ratio = max(0.05, min(float(width_ratio), 1.0))
        target_w = max(2, int(src_w * ratio))
        target_h = max(2, int(src_h * ratio))
        filter_complex = self.full_frame_chroma_filter(
            target_w, target_h, position, margin,
            key_color=key_color, similarity=similarity, blend=blend,
        )
        encoder = self._hw_encoder()
        duration = await self.get_duration(input_path)
        tmp_output = f"{output_path}.part{Path(output_path).suffix}"
        cmd = [
            self.ffmpeg_path, "-y", "-i", input_path,
            "-stream_loop", "-1", "-i", video_path,
            "-filter_complex", filter_complex,
            "-map", "[vout]", "-map", "0:a?",
            "-c:v", encoder, "-pix_fmt", "yuv420p", "-c:a", "copy",
        ]
        if duration > 0:
            cmd.extend(["-t", f"{duration:.3f}"])
        cmd.append(tmp_output)
        timeout = max(600, int(duration * 2.0)) if duration > 0 else 1800
        try:
            await self._run_command(cmd, timeout=timeout)
        except Exception as exc:
            logger.error("overlay_full_frame_chroma: ffmpeg failed for %s: %s", input_path, exc)
            try:
                Path(tmp_output).unlink(missing_ok=True)
            except OSError:
                pass
            return False
        if not Path(tmp_output).exists() or Path(tmp_output).stat().st_size == 0:
            logger.error("overlay_full_frame_chroma: no output produced for %s", input_path)
            return False
        os.replace(tmp_output, output_path)
        return True

    @staticmethod
    def _resolve_ticker_font_path(font_path: str = "") -> str:
        candidates = []
        if font_path and str(font_path).strip():
            candidates.append(str(font_path).strip())
        candidates.extend([
            "/usr/share/fonts/truetype/noto/NotoSans-Bold.ttf",
            "/usr/share/fonts/truetype/noto/NotoSans-SemiBold.ttf",
            "/usr/share/fonts/truetype/noto/NotoSans-Regular.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
            "C:/Windows/Fonts/arialbd.ttf",
            "C:/Windows/Fonts/segoeuib.ttf",
            "C:/Windows/Fonts/tahomabd.ttf",
        ])
        for candidate in candidates:
            if candidate and Path(candidate).is_file():
                return candidate
        raise FileNotFoundError("No usable bold TrueType font found for AI ticker overlay")

    @staticmethod
    def _parse_hex_rgba(hex_color: str, alpha: int = 255) -> tuple[int, int, int, int]:
        cleaned = str(hex_color or "").strip().lstrip("#")
        if len(cleaned) == 6:
            try:
                return (
                    int(cleaned[0:2], 16),
                    int(cleaned[2:4], 16),
                    int(cleaned[4:6], 16),
                    alpha,
                )
            except ValueError:
                pass
        return (217, 31, 38, alpha)

    @classmethod
    def _build_ai_ticker_assets(
        cls,
        frame_w: int,
        frame_h: int,
        scratch_dir: str,
        *,
        text: str,
        badge_prefix: str = "WARN",
        badge_text: str = "AI",
        badge_color: str = "#0066FF",
        bg_opacity: float = 0.0,
        bar_height_1080: int = 34,
        box_width_ratio: float = 0.24,
        margin_x_1080: int = 18,
        margin_y_1080: int = 18,
        font_path: str = "",
    ) -> tuple[str, str, int, int, int, int, int, int]:
        from PIL import Image, ImageDraw, ImageFont

        font_file = cls._resolve_ticker_font_path(font_path)
        short_side = min(frame_w, frame_h)
        effective_scale = 0.65 * (short_side / 1080.0) + 0.35 * (frame_h / 1080.0)
        bar_h = max(24, round(int(bar_height_1080) * effective_scale))
        if bar_h % 2:
            bar_h += 1

        corner_scale = short_side / 1080.0
        margin_x = max(8, round(int(margin_x_1080) * corner_scale))
        margin_y = max(8, round(int(margin_y_1080) * corner_scale))

        ratio = float(box_width_ratio)
        if frame_w < frame_h:
            ratio = max(ratio, 0.48)
        raw_box_w = round(frame_w * ratio)
        box_w = max(260, min(frame_w - margin_x * 2, raw_box_w))
        if box_w % 2:
            box_w += 1
        box_w = min(box_w, max(2, frame_w - margin_x))

        font_size = max(13, round(bar_h * 0.50))
        badge_font_size = max(13, round(bar_h * 0.52))
        font = ImageFont.truetype(font_file, font_size)
        badge_font = ImageFont.truetype(font_file, badge_font_size)

        prefix_label = str(badge_prefix or "").strip()
        badge_label = str(badge_text or "AI").strip() or "AI"
        tmp_img = Image.new("RGBA", (16, 16), (0, 0, 0, 0))
        tmp_draw = ImageDraw.Draw(tmp_img)

        pad_x = max(6, round(bar_h * 0.24))
        inner_pad = max(4, round(bar_h * 0.16))
        pill_inset_y = max(2, round(bar_h * 0.10))
        pill_r = max(4, round((bar_h - pill_inset_y * 2) * 0.22))

        ai_bbox = tmp_draw.textbbox((0, 0), badge_label, font=badge_font)
        ai_text_w = max(1, ai_bbox[2] - ai_bbox[0])
        pill_w = ai_text_w + pad_x * 2

        if prefix_label:
            pref_bbox = tmp_draw.textbbox((0, 0), prefix_label, font=badge_font)
            pref_text_w = max(1, pref_bbox[2] - pref_bbox[0])
            prefix_w = pref_text_w + pad_x + inner_pad
        else:
            prefix_w = 0

        gap_after_badge = max(6, round(bar_h * 0.24))
        badge_box_w = prefix_w + pill_w + (inner_pad if prefix_label else 0)
        ai_w = badge_box_w + gap_after_badge
        if ai_w % 2:
            ai_w += 1
        ai_w = min(ai_w, max(2, (box_w // 2) & ~1))
        content_w = max(2, box_w - ai_w)

        bg_alpha = max(0, min(255, int(round(255.0 * float(bg_opacity)))))
        badge_rgba = cls._parse_hex_rgba(badge_color, 255)

        bar_bg = Image.new("RGBA", (box_w, bar_h), (0, 0, 0, bg_alpha))
        bg_draw = ImageDraw.Draw(bar_bg)
        outer_r = max(4, round(bar_h * 0.20))
        if prefix_label:
            bg_draw.rounded_rectangle(
                [0, 0, badge_box_w - 1, bar_h - 1],
                radius=outer_r,
                fill=(14, 14, 14, 235),
            )
            bg_draw.text(
                (pad_x + (prefix_w - pad_x - inner_pad) / 2.0, bar_h / 2.0),
                prefix_label,
                font=badge_font,
                fill=(255, 255, 255, 255),
                anchor="mm",
            )
            pill_x0 = prefix_w
            pill_x1 = badge_box_w - 1 - inner_pad
        else:
            pill_x0 = 0
            pill_x1 = badge_box_w - 1

        bg_draw.rounded_rectangle(
            [pill_x0, pill_inset_y if prefix_label else 0, pill_x1, bar_h - 1 - (pill_inset_y if prefix_label else 0)],
            radius=pill_r,
            fill=badge_rgba,
        )
        bg_draw.text(
            ((pill_x0 + pill_x1) / 2.0, bar_h / 2.0),
            badge_label,
            font=badge_font,
            fill=(255, 255, 255, 255),
            anchor="mm",
        )

        clean_text = str(text or "").strip() or (
            "VIDEO ĐƯỢC TẠO BẰNG AI • HÌNH ẢNH VÀ NHÂN VẬT ĐƯỢC MÔ PHỎNG • "
            "KHÔNG PHẢI CẢNH QUAY THỰC TẾ • AI GENERATED CONTENT"
        )
        unit = f"  {clean_text}   •   "
        unit_w = max(1, int(math.ceil(font.getlength(unit))))
        repeats = max(1, math.ceil(content_w / unit_w))
        loop_text = unit * repeats
        loop_w = max(1, int(math.ceil(font.getlength(loop_text))))
        strip_w = loop_w + content_w + 32

        stroke_w = max(1, round(font_size * 0.11))
        strip = Image.new("RGBA", (strip_w, bar_h), (0, 0, 0, 0))
        strip_draw = ImageDraw.Draw(strip)
        x_cursor = 0
        while x_cursor < strip_w:
            strip_draw.text(
                (x_cursor, bar_h / 2.0),
                loop_text,
                font=font,
                fill=(255, 255, 255, 255),
                anchor="lm",
                stroke_width=stroke_w,
                stroke_fill=(0, 0, 0, 225),
            )
            x_cursor += loop_w

        token = uuid.uuid4().hex[:8]
        bg_path = str(Path(scratch_dir) / f"sever-ai-ticker-bg-{token}.png")
        strip_path = str(Path(scratch_dir) / f"sever-ai-ticker-strip-{token}.png")
        bar_bg.save(bg_path, "PNG")
        strip.save(strip_path, "PNG")
        return bg_path, strip_path, bar_h, ai_w, content_w, loop_w, margin_x, margin_y

    @classmethod
    def _build_ai_badge_asset(
        cls,
        frame_w: int,
        frame_h: int,
        scratch_dir: str,
        *,
        text: str = "Nội dung được tạo bởi AI",
        badge_prefix: str = "",
        badge_text: str = "AI",
        badge_color: str = "#0066FF",
        bg_opacity: float = 0.0,
        bar_height_1080: int = 34,
        margin_x_1080: int = 18,
        margin_y_1080: int = 18,
        font_path: str = "",
    ) -> tuple[str, int, int, int]:
        from PIL import Image, ImageDraw, ImageFont

        font_file = cls._resolve_ticker_font_path(font_path)
        short_side = min(frame_w, frame_h)
        effective_scale = 0.65 * (short_side / 1080.0) + 0.35 * (frame_h / 1080.0)
        bar_h = max(24, round(int(bar_height_1080) * effective_scale))
        if bar_h % 2:
            bar_h += 1

        corner_scale = short_side / 1080.0
        margin_x = max(8, round(int(margin_x_1080) * corner_scale))
        margin_y = max(8, round(int(margin_y_1080) * corner_scale))

        font_size = max(13, round(bar_h * 0.52))
        badge_font_size = max(13, round(bar_h * 0.54))
        font = ImageFont.truetype(font_file, font_size)
        badge_font = ImageFont.truetype(font_file, badge_font_size)

        prefix_label = str(badge_prefix or "").strip()
        badge_label = str(badge_text or "AI").strip() or "AI"
        clean_text = str(text or "").strip() or "Nội dung được tạo bởi AI"

        tmp_img = Image.new("RGBA", (16, 16), (0, 0, 0, 0))
        tmp_draw = ImageDraw.Draw(tmp_img)
        pad_x = max(7, round(bar_h * 0.28))
        inner_pad = max(4, round(bar_h * 0.16))
        pill_inset_y = max(2, round(bar_h * 0.08))
        pill_r = max(5, round((bar_h - pill_inset_y * 2) * 0.24))

        ai_bbox = tmp_draw.textbbox((0, 0), badge_label, font=badge_font)
        ai_text_w = max(1, ai_bbox[2] - ai_bbox[0])
        pill_w = ai_text_w + pad_x * 2

        if prefix_label:
            pref_bbox = tmp_draw.textbbox((0, 0), prefix_label, font=badge_font)
            pref_text_w = max(1, pref_bbox[2] - pref_bbox[0])
            prefix_w = pref_text_w + pad_x + inner_pad
            badge_box_w = prefix_w + pill_w + inner_pad
        else:
            prefix_w = 0
            badge_box_w = pill_w

        stroke_w = max(1, round(font_size * 0.12))
        text_w = max(1, int(math.ceil(font.getlength(clean_text))) + stroke_w * 2)
        gap = max(8, round(bar_h * 0.26))
        total_w = min(frame_w - margin_x * 2, badge_box_w + gap + text_w + 4)
        if total_w % 2:
            total_w += 1

        bg_alpha = max(0, min(255, int(round(255.0 * float(bg_opacity)))))
        badge_rgba = cls._parse_hex_rgba(badge_color, 255)
        img = Image.new("RGBA", (total_w, bar_h), (0, 0, 0, bg_alpha))
        draw = ImageDraw.Draw(img)

        if prefix_label:
            outer_r = max(5, round(bar_h * 0.22))
            draw.rounded_rectangle([0, 0, badge_box_w - 1, bar_h - 1], radius=outer_r, fill=(14, 14, 14, 235))
            draw.text(
                (pad_x + (prefix_w - pad_x - inner_pad) / 2.0, bar_h / 2.0),
                prefix_label,
                font=badge_font,
                fill=(255, 255, 255, 255),
                anchor="mm",
            )
            pill_x0, pill_x1 = prefix_w, badge_box_w - 1 - inner_pad
            pill_y0, pill_y1 = pill_inset_y, bar_h - 1 - pill_inset_y
        else:
            pill_x0, pill_x1 = 0, badge_box_w - 1
            pill_y0, pill_y1 = pill_inset_y, bar_h - 1 - pill_inset_y

        draw.rounded_rectangle([pill_x0, pill_y0, pill_x1, pill_y1], radius=pill_r, fill=badge_rgba)
        draw.text(
            ((pill_x0 + pill_x1) / 2.0, (pill_y0 + pill_y1) / 2.0),
            badge_label,
            font=badge_font,
            fill=(255, 255, 255, 255),
            anchor="mm",
        )
        draw.text(
            (badge_box_w + gap, bar_h / 2.0),
            clean_text,
            font=font,
            fill=(255, 255, 255, 255),
            anchor="lm",
            stroke_width=stroke_w,
            stroke_fill=(0, 0, 0, 225),
        )

        badge_path = str(Path(scratch_dir) / f"sever-ai-badge-{uuid.uuid4().hex[:8]}.png")
        img.save(badge_path, "PNG")
        return badge_path, bar_h, margin_x, margin_y

    @staticmethod
    def ai_ticker_filter(
        bar_h: int,
        ai_w: int,
        content_w: int,
        loop_w: int,
        cycle_seconds: float = 13.5,
        margin_x: int = 18,
        margin_y: int = 18,
    ) -> str:
        """Build filter_complex for compact bottom-left AI badge + continuous R-to-L ticker."""
        cycle = max(4.0, float(cycle_seconds))
        y_offset = bar_h + margin_y
        return (
            f"[0:v][1:v]overlay={margin_x}:H-{y_offset}:format=auto[bg];"
            f"[2:v]format=rgba,crop=w={content_w}:h={bar_h}:x='mod(t*{loop_w}/{cycle:.3f},{loop_w})':y=0[tick];"
            f"[bg][tick]overlay=x={margin_x + ai_w}:y=H-{y_offset}:format=auto[vout]"
        )

    async def overlay_ai_ticker(
        self,
        input_path: str,
        output_path: str,
        *,
        text: str,
        badge_prefix: str = "",
        badge_text: str = "AI",
        badge_color: str = "#0066FF",
        bg_opacity: float = 0.0,
        bar_height: int = 34,
        box_width_ratio: float = 0.24,
        margin_x: int = 18,
        margin_y: int = 18,
        scroll: bool = False,
        cycle_seconds: float = 13.5,
        font_path: str = "",
    ) -> bool:
        """Overlay bottom-left AI warning badge (static or scrolling), keeping audio untouched."""
        duration = await self.get_duration(input_path)
        if duration <= 0:
            logger.error("overlay_ai_ticker: invalid duration for %s", input_path)
            return False
        frame_w, frame_h = await self.get_dimensions(input_path)
        if frame_w <= 0 or frame_h <= 0:
            logger.error("overlay_ai_ticker: invalid dimensions for %s", input_path)
            return False

        scratch_dir = get_scratch_dir()
        Path(scratch_dir).mkdir(parents=True, exist_ok=True)
        bg_path = ""
        strip_path = ""
        tmp_output = f"{output_path}.part{Path(output_path).suffix}"
        try:
            if scroll:
                bg_path, strip_path, bar_h, ai_w, content_w, loop_w, resolved_mx, resolved_my = self._build_ai_ticker_assets(
                    frame_w,
                    frame_h,
                    scratch_dir,
                    text=text,
                    badge_prefix=badge_prefix,
                    badge_text=badge_text,
                    badge_color=badge_color,
                    bg_opacity=bg_opacity,
                    bar_height_1080=bar_height,
                    box_width_ratio=box_width_ratio,
                    margin_x_1080=margin_x,
                    margin_y_1080=margin_y,
                    font_path=font_path,
                )
                filter_complex = self.ai_ticker_filter(
                    bar_h=bar_h,
                    ai_w=ai_w,
                    content_w=content_w,
                    loop_w=loop_w,
                    cycle_seconds=cycle_seconds,
                    margin_x=resolved_mx,
                    margin_y=resolved_my,
                )
            else:
                bg_path, bar_h, resolved_mx, resolved_my = self._build_ai_badge_asset(
                    frame_w,
                    frame_h,
                    scratch_dir,
                    text=text,
                    badge_prefix=badge_prefix,
                    badge_text=badge_text,
                    badge_color=badge_color,
                    bg_opacity=bg_opacity,
                    bar_height_1080=bar_height,
                    margin_x_1080=margin_x,
                    margin_y_1080=margin_y,
                    font_path=font_path,
                )
                filter_complex = f"[0:v][1:v]overlay={resolved_mx}:H-{bar_h + resolved_my}:format=auto[vout]"
            encoder = self._hw_encoder()

            def _build_cmd(video_encoder: str) -> list[str]:
                built = [self.ffmpeg_path, "-y", "-i", input_path]
                if scroll:
                    built.extend([
                        "-loop", "1", "-framerate", "30", "-i", bg_path,
                        "-loop", "1", "-framerate", "30", "-i", strip_path,
                    ])
                else:
                    built.extend(["-i", bg_path])
                built.extend([
                    "-filter_complex", filter_complex,
                    "-map", "[vout]", "-map", "0:a?",
                    "-c:v", video_encoder, "-pix_fmt", "yuv420p", "-c:a", "copy",
                    "-t", f"{duration:.3f}",
                ])
                if video_encoder == "libx264":
                    built.extend(["-threads", "4"])
                built.append(tmp_output)
                return built

            timeout = max(600, int(duration * 2.0))
            try:
                await self._run_command(_build_cmd(encoder), timeout=timeout)
            except (asyncio.CancelledError, FFmpegTimeoutError):
                raise
            except Exception as exc:
                try:
                    Path(tmp_output).unlink(missing_ok=True)
                except OSError:
                    pass
                if encoder != "libx264" and get_allow_ffmpeg_cpu_fallback():
                    logger.warning(
                        "overlay_ai_ticker: %s failed for %s (%s); retrying once with libx264",
                        encoder,
                        input_path,
                        exc,
                    )
                    try:
                        await self._run_command(_build_cmd("libx264"), timeout=timeout)
                    except (asyncio.CancelledError, FFmpegTimeoutError):
                        raise
                    except Exception as cpu_exc:
                        logger.error("overlay_ai_ticker: cpu fallback failed for %s: %s", input_path, cpu_exc)
                        return False
                else:
                    logger.error("overlay_ai_ticker: ffmpeg failed for %s: %s", input_path, exc)
                    return False

            if not Path(tmp_output).is_file() or Path(tmp_output).stat().st_size == 0:
                logger.error("overlay_ai_ticker: no output produced for %s", input_path)
                return False
            os.replace(tmp_output, output_path)
            return True
        finally:
            for p in (bg_path, strip_path, tmp_output):
                if p:
                    try:
                        Path(p).unlink(missing_ok=True)
                    except OSError:
                        pass

    @staticmethod
    def sprite_trucks_filter(
        count: int = 4,
        sprite_height: int = 56,
        spacing_seconds: float = 4.0,
        travel_seconds: float = 6.0,
        output_label: str = "[vout]",
    ) -> str:
        """Four sprite copies traverse the full width, spaced by seconds."""
        count = max(1, int(count))
        height = max(2, int(sprite_height) - (int(sprite_height) % 2))
        spacing = max(0.1, float(spacing_seconds))
        travel = max(0.5, float(travel_seconds))
        split_labels = "".join(f"[s{i}]" for i in range(count))
        chain = (
            f"[1:v]scale=-2:{height}:flags=lanczos,format=rgba,"
            f"split={count}{split_labels};"
        )
        prev = "[0:v]"
        for i in range(count):
            start = i * spacing
            x_expr = (
                f"if(lt(t,{start:.3f}),-w,"
                f"-w+(W+w)*(t-{start:.3f})/{travel:.3f})"
            )
            out = output_label if i == count - 1 else f"[o{i}]"
            chain += (
                f"{prev}[s{i}]overlay=x='{x_expr}':y=H-h:"
                f"enable='gte(t,{start:.3f})':eval=frame{out};"
            )
            prev = out
        return chain.rstrip(";")

    async def overlay_sprite_trucks(
        self,
        input_path: str,
        sprite_path: str,
        output_path: str,
        *,
        count: int = 4,
        sprite_height: int = 56,
        spacing_seconds: float = 4.0,
        travel_seconds: float = 6.0,
        ai_badge: dict[str, Any] | None = None,
    ) -> bool:
        """Render sprites, then copy every original audio track into the result."""
        duration = await self.get_duration(input_path)
        if duration <= 0:
            logger.error("overlay_sprite_trucks: invalid duration for %s", input_path)
            return False

        ai_inputs: list[str] = []
        cleanup_paths: list[str] = []
        if isinstance(ai_badge, dict) and ai_badge.get("enabled", True):
            frame_w, frame_h = await self.get_dimensions(input_path)
            if frame_w <= 0 or frame_h <= 0:
                logger.error("overlay_sprite_trucks: invalid dimensions for AI badge on %s", input_path)
                return False
            scratch_dir = get_scratch_dir()
            Path(scratch_dir).mkdir(parents=True, exist_ok=True)
            filter_complex = self.sprite_trucks_filter(
                count=count,
                sprite_height=sprite_height,
                spacing_seconds=spacing_seconds,
                travel_seconds=travel_seconds,
                output_label="[vtrucks]",
            )
            if bool(ai_badge.get("scroll", False)):
                bg_path, strip_path, bar_h, ai_w, content_w, loop_w, resolved_mx, resolved_my = self._build_ai_ticker_assets(
                    frame_w,
                    frame_h,
                    scratch_dir,
                    text=str(ai_badge.get("text") or "Nội dung được tạo bởi AI"),
                    badge_prefix=str(ai_badge.get("badge_prefix", "")),
                    badge_text=str(ai_badge.get("badge_text") or "AI"),
                    badge_color=str(ai_badge.get("badge_color") or "#0066FF"),
                    bg_opacity=float(ai_badge.get("bg_opacity", 0.0)),
                    bar_height_1080=int(ai_badge.get("bar_height") or 34),
                    box_width_ratio=float(ai_badge.get("box_width_ratio", 0.24)),
                    margin_x_1080=int(ai_badge.get("margin_x", 18) or 18),
                    margin_y_1080=int(ai_badge.get("margin_y", 18) or 18),
                    font_path=str(ai_badge.get("font_path") or ""),
                )
                cleanup_paths.extend([bg_path, strip_path])
                ai_inputs.extend(["-loop", "1", "-framerate", "30", "-i", bg_path, "-loop", "1", "-framerate", "30", "-i", strip_path])
                cycle = max(4.0, float(ai_badge.get("cycle_seconds", 13.5)))
                y_offset = bar_h + resolved_my
                filter_complex += (
                    f";[vtrucks][2:v]overlay={resolved_mx}:H-{y_offset}:format=auto[bg];"
                    f"[3:v]format=rgba,crop=w={content_w}:h={bar_h}:x='mod(t*{loop_w}/{cycle:.3f},{loop_w})':y=0[tick];"
                    f"[bg][tick]overlay=x={resolved_mx + ai_w}:y=H-{y_offset}:format=auto[vout]"
                )
            else:
                badge_path, bar_h, resolved_mx, resolved_my = self._build_ai_badge_asset(
                    frame_w,
                    frame_h,
                    scratch_dir,
                    text=str(ai_badge.get("text") or "Nội dung được tạo bởi AI"),
                    badge_prefix=str(ai_badge.get("badge_prefix", "")),
                    badge_text=str(ai_badge.get("badge_text") or "AI"),
                    badge_color=str(ai_badge.get("badge_color") or "#0066FF"),
                    bg_opacity=float(ai_badge.get("bg_opacity", 0.0)),
                    bar_height_1080=int(ai_badge.get("bar_height") or 34),
                    margin_x_1080=int(ai_badge.get("margin_x", 18) or 18),
                    margin_y_1080=int(ai_badge.get("margin_y", 18) or 18),
                    font_path=str(ai_badge.get("font_path") or ""),
                )
                cleanup_paths.append(badge_path)
                ai_inputs.extend(["-i", badge_path])
                filter_complex += f";[vtrucks][2:v]overlay={resolved_mx}:H-{bar_h + resolved_my}:format=auto[vout]"
        else:
            filter_complex = self.sprite_trucks_filter(
                count=count,
                sprite_height=sprite_height,
                spacing_seconds=spacing_seconds,
                travel_seconds=travel_seconds,
            )

        encoder = self._hw_encoder()
        tmp_output = f"{output_path}.part{Path(output_path).suffix}"
        # FFmpeg 6.1 can buffer video without bound when this infinite-image
        # graph shares an output with copied audio tracks of different lengths.
        # Isolate the graph from audio EOF scheduling, then remux without
        # decoding or dropping any audio tracks. Publish only the remuxed file.
        tmp_video = f"{output_path}.sprite-{uuid.uuid4().hex}.video{Path(output_path).suffix}"
        def _build_cmd(video_encoder: str) -> list[str]:
            built = [
                self.ffmpeg_path, "-y", "-i", input_path,
                "-loop", "1", "-framerate", "30", "-i", sprite_path,
                *ai_inputs,
                "-filter_complex", filter_complex,
                "-map", "[vout]", "-an",
                "-c:v", video_encoder, "-pix_fmt", "yuv420p",
                "-t", f"{duration:.3f}",
            ]
            if video_encoder == "libx264":
                built.extend(["-threads", "4"])
            built.append(tmp_video)
            return built
        timeout = max(600, int(duration * 2.0))
        try:
            try:
                await self._run_command(_build_cmd(encoder), timeout=timeout)
            except (asyncio.CancelledError, FFmpegTimeoutError):
                raise
            except Exception as exc:
                try:
                    Path(tmp_video).unlink(missing_ok=True)
                except OSError:
                    pass
                if encoder != "libx264" and get_allow_ffmpeg_cpu_fallback():
                    logger.warning("overlay_sprite_trucks: %s failed for %s (%s); retrying once with libx264", encoder, input_path, exc)
                    try:
                        await self._run_command(_build_cmd("libx264"), timeout=timeout)
                    except (asyncio.CancelledError, FFmpegTimeoutError):
                        raise
                    except Exception as cpu_exc:
                        logger.error("overlay_sprite_trucks: cpu fallback failed for %s: %s", input_path, cpu_exc)
                        return False
                else:
                    logger.error("overlay_sprite_trucks: ffmpeg failed for %s: %s", input_path, exc)
                    return False
            if not Path(tmp_video).is_file() or Path(tmp_video).stat().st_size == 0:
                logger.error("overlay_sprite_trucks: no output produced for %s", input_path)
                return False
            try:
                await self._run_command([
                    self.ffmpeg_path, "-y", "-i", tmp_video, "-i", input_path,
                    "-map", "0:v:0", "-map", "1:a?", "-c", "copy",
                    "-t", f"{duration:.3f}", tmp_output,
                ], timeout=timeout)
            except (asyncio.CancelledError, FFmpegTimeoutError):
                raise
            except Exception as exc:
                logger.error("overlay_sprite_trucks: audio remux failed for %s: %s", input_path, exc)
                return False
            if not Path(tmp_output).is_file() or Path(tmp_output).stat().st_size == 0:
                logger.error("overlay_sprite_trucks: audio remux produced no output for %s", input_path)
                return False
            os.replace(tmp_output, output_path)
            return True
        finally:
            for p in [*cleanup_paths, tmp_video, tmp_output]:
                if p:
                    try:
                        Path(p).unlink(missing_ok=True)
                    except OSError:
                        pass

    async def overlay_looping_gif(
        self,
        input_path: str,
        gif_path: str,
        output_path: str,
        *,
        height_ratio: float = 0.25,
        position: str = "top-left",
        margin: int = 0,
        key_color: str = "0xFFFFFF",
        similarity: float = 0.30,
        blend: float = 0.10,
    ) -> bool:
        """Overlay a GIF (looped for the whole video) and copy audio untouched."""
        src_w, src_h = await self.get_dimensions(input_path)
        if src_w <= 0 or src_h <= 0:
            logger.error("overlay_looping_gif: cannot read dimensions of %s", input_path)
            return False
        width = int(round(src_h * float(height_ratio)))
        width -= width % 2
        if width < 2:
            return False
        filter_complex, _ = self.sticker_filter(
            width, position, margin, key_color=key_color, similarity=similarity, blend=blend
        )
        encoder = self._hw_encoder()
        duration = await self.get_duration(input_path)
        tmp_output = f"{output_path}.part{Path(output_path).suffix}"
        cmd = [
            self.ffmpeg_path, "-y", "-i", input_path,
            "-stream_loop", "-1", "-i", gif_path,
            "-filter_complex", filter_complex,
            "-map", "[vout]", "-map", "0:a?",
            "-c:v", encoder, "-pix_fmt", "yuv420p", "-c:a", "copy",
        ]
        if duration > 0:
            cmd.extend(["-t", f"{duration:.3f}"])
        cmd.append(tmp_output)
        timeout = max(600, int(duration * 2.0)) if duration > 0 else 1800
        try:
            await self._run_command(cmd, timeout=timeout)
        except Exception as exc:
            logger.error("overlay_looping_gif: ffmpeg failed for %s: %s", input_path, exc)
            try:
                Path(tmp_output).unlink(missing_ok=True)
            except OSError:
                pass
            return False
        if not Path(tmp_output).exists() or Path(tmp_output).stat().st_size == 0:
            logger.error("overlay_looping_gif: no output produced for %s", input_path)
            return False
        os.replace(tmp_output, output_path)
        return True

    async def apply_video_speed(self, input_path: str, output_path: str, speed: float, start_time: float = 0.0) -> bool:
        """Apply speed factor to both video and audio (alias for apply_speed with different arg order)."""
        return await self.apply_speed(input_path, speed, output_path, start_time=start_time)

    async def concat_videos(self, paths: List[str], output_path: str, reencode: bool = False) -> bool:
        if not paths:
            logger.error("concat_videos: no input paths")
            return False
        if reencode:
            pre_flags, video_out_filter, encoder = self._hw_encode_options("[v]")
            cmd = [self.ffmpeg_path, "-y"]
            cmd.extend(pre_flags)

            for path in paths:
                cmd.extend(["-i", path])

            width, height = await self.get_dimensions(paths[0])
            scale_filter = ""
            if width and height:
                scale_filter = (
                    f",scale={width}:{height}:force_original_aspect_ratio=decrease,"
                    f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2,setsar=1"
                )

            filter_parts = []
            concat_inputs = []
            for index in range(len(paths)):
                filter_parts.append(f"[{index}:v]setpts=PTS-STARTPTS,fps=30{scale_filter}[v{index}]")
                filter_parts.append(f"[{index}:a]asetpts=PTS-STARTPTS[a{index}]")
                concat_inputs.append(f"[v{index}][a{index}]")
            filter_parts.append(f"{''.join(concat_inputs)}concat=n={len(paths)}:v=1:a=1[v][a]")

            filter_parts.append("[a]loudnorm=I=-16:LRA=11:TP=-1.5[anorm]")

            if "," in video_out_filter:
                filter_parts.append(f"{video_out_filter}[vout]")
                map_v = "[vout]"
            else:
                map_v = "[v]"

            cmd.extend([
                "-filter_complex", ";".join(filter_parts),
                "-map", map_v,
                "-map", "[anorm]",
                "-c:v", encoder,
                "-c:a", "aac", "-b:a", "160k", "-ar", "44100", "-ac", "2",
            ])
            if not self.use_gpu or "nvenc" in self.encoder:
                cmd.extend(["-pix_fmt", "yuv420p"])

            cmd.extend([
                "-force_key_frames", "expr:gte(t,n_forced*2)",
                "-max_muxing_queue_size", "9999",
            ])
            if self.use_gpu and "nvenc" in self.encoder:
                if self.hwaccel.gpu_index is not None:
                    cmd.extend(["-gpu", str(self.hwaccel.gpu_index)])
                cmd.extend(["-preset", "p4", "-cq", "26"])
            elif self.use_gpu and ("qsv" in self.encoder or "vaapi" in self.encoder):
                cmd.extend(["-preset", "veryfast", "-global_quality", "26"])
            else:
                cmd.extend(["-preset", "veryfast", "-crf", "26"])
            cmd.append(output_path)
            await self._run_command(cmd, timeout=1800)
            # Run faststart separately to avoid "Unable to re-open" bug with
            # static FFmpeg builds when the output path contains non-ASCII
            # characters (Vietnamese, CJK).  The in-band -movflags +faststart
            # flag fails because it needs to re-open the file after encoding.
            await self._faststart(output_path)
            return True

        list_file = Path(get_scratch_dir()) / f"sever-concat-{uuid.uuid4().hex}.txt"
        try:
            await self._concat_stream_copy(paths, output_path, list_file)
        except Exception as exc:
            logger.warning("concat stream-copy failed (%s); falling back to re-encode", exc)
            return await self.concat_videos(paths, output_path, reencode=True)
        finally:
            if list_file.exists():
                list_file.unlink()

        # Stream copy silently produces broken output when chunk codecs/params
        # differ; verify the merged duration before accepting it.
        try:
            expected = 0.0
            for path in paths:
                duration = await self.get_duration(path)
                if duration <= 0:
                    raise ValueError(f"cannot read duration for {path}")
                expected += duration
            actual = await self.get_duration(output_path)
            if actual <= 0 or abs(actual - expected) / expected > 0.02:
                raise ValueError(f"duration mismatch actual={actual:.2f}s expected={expected:.2f}s")
        except Exception as exc:
            logger.warning("concat duration verification failed (%s); falling back to re-encode", exc)
            return await self.concat_videos(paths, output_path, reencode=True)

        await self._faststart(output_path)
        return True

    async def _concat_stream_copy(
        self,
        paths: List[str],
        output_path: str,
        list_file: Path,
    ) -> None:
        """Concatenate already-identical chunks with stream copy (no re-encode)."""
        with list_file.open("w") as f:
            for p in paths:
                f.write(f"file '{self._escape_concat_path(str(Path(p).resolve()))}'\n")
        cmd = [
            self.ffmpeg_path, "-y", "-f", "concat", "-safe", "0",
            "-i", str(list_file),
            "-map", "0",
            "-c:v", "copy",
            "-c:a", "copy",
            output_path,
        ]
        calc_timeout = 600
        try:
            total_dur = 0.0
            for p in paths:
                d = await self.get_duration(p)
                if d > 0:
                    total_dur += d
            if total_dur > 0:
                calc_timeout = max(600, int(total_dur * 1.5))
        except Exception:
            calc_timeout = 1800
        calc_timeout = min(calc_timeout, _FFMPEG_MAX_TIMEOUT)
        await self._run_command(cmd, timeout=calc_timeout)

    async def _faststart(self, path: str) -> None:
        """Move moov atom to file head so it can be streamed.

        The in-band ``-movflags +faststart`` re-opens the output after encoding,
        which fails on static FFmpeg builds when the path contains non-ASCII
        characters (e.g. Vietnamese / CJK titles).  We work around by encoding
        without +faststart then moving moov with ``qt-faststart`` (bundled with
        static FFmpeg builds) or FFmpeg's own stream-copy loopback.
        """
        # Try qt-faststart first (ships with static FFmpeg builds).
        qt_fs = Path(self.ffmpeg_path).parent / "qt-faststart"
        if qt_fs.exists():
            proc = await asyncio.create_subprocess_exec(
                str(qt_fs), path, path + ".tmp",
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            try:
                rc = await asyncio.wait_for(proc.wait(), timeout=120)
                if rc == 0 and os.path.exists(path + ".tmp"):
                    shutil.move(path + ".tmp", path)
                    return
            except (asyncio.TimeoutError, Exception):
                try:
                    proc.kill()
                    await proc.wait()
                except Exception:
                    pass
            # qt-faststart failed — remove residue
            Path(path + ".tmp").unlink(missing_ok=True)

        # Fallback: ffmpeg -i out -c copy -movflags +faststart via temp file.
        tmp = path + ".faststart.mp4"
        cmd = [self.ffmpeg_path, "-y", "-i", path, "-c", "copy", "-movflags", "+faststart", tmp]
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            rc = await asyncio.wait_for(proc.wait(), timeout=180)
            if rc == 0 and os.path.exists(tmp):
                shutil.move(tmp, path)
            else:
                Path(tmp).unlink(missing_ok=True)
        except (asyncio.TimeoutError, Exception):
            try:
                proc.kill()
                await proc.wait()
            except Exception:
                pass
            Path(tmp).unlink(missing_ok=True)

    @staticmethod
    def _escape_concat_path(path: str) -> str:
        return path.replace("'", "'\\''")
