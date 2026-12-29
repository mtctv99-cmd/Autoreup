#!/usr/bin/env python3
"""TIGER-DnR adapter for PGRUST_SEP_PRESET=tiger-onnx.

Use audiojs/tiger-dnr revision 65072a210374cac07ea2ac30a85a4a0b7c71a652,
Apache-2.0. Distribute its LICENSE and README.md with tiger.int8.onnx.
The model is by Mohan Xu, Kai Li, Guo Chen and Xiaolin Hu, exported by audiojs.
CUDA default. Use CPU torch and onnxruntime for --device cpu. No downloads at runtime.
"""
import argparse
from contextlib import contextmanager
import errno
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import time

SHA256 = '2189859ac7e89cf4d9d284c6f393e737aaa2b3233ed7ee424ad622012bce7bca'
RATE = 44100
STEP = 4 * RATE
WINDOW = 3 * STEP


CPU_MIN_AVAILABLE = (6 + 4) * 1024**3  # model plus headroom for TTS


class CpuCapacity(RuntimeError):
    """Temporary admission refusal before model startup."""


class CpuGuardError(RuntimeError):
    """CPU admission could not be verified."""


def _try_lock(handle):
    if os.name == 'nt':
        # CRT EACCES conflates permission errors and lock violations.
        import ctypes
        import msvcrt
        lock = ctypes.WinDLL('kernel32', use_last_error=True).LockFile
        lock.argtypes = [ctypes.c_void_p] + [ctypes.c_uint32] * 4
        if not lock(msvcrt.get_osfhandle(handle.fileno()), 0, 0, 1, 0):
            code = ctypes.get_last_error()
            if code == 33:  # ERROR_LOCK_VIOLATION
                raise CpuCapacity('TIGER CPU lock busy')
            raise ctypes.WinError(code)
    else:
        import fcntl
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno not in (errno.EAGAIN, errno.EWOULDBLOCK):
                raise
            raise CpuCapacity('TIGER CPU lock busy') from exc


@contextmanager
def _cpu_lock():
    # Match Rust temp_dir on Linux. Both stages must share the same filesystem.
    fallback = os.environ.get('TMPDIR', '/tmp') if sys.platform == 'linux' else tempfile.gettempdir()
    directory = Path(os.environ.get('PGRUST_GPU_LOCK_DIR', fallback))
    if not directory.is_absolute():
        raise CpuGuardError('PGRUST_GPU_LOCK_DIR must be absolute')
    # Never unlink or truncate. Close (including process death) releases the lock.
    try:
        handle = (directory / 'pgrust-tiger-cpu.lock').open('a+b')
    except OSError as exc:
        raise CpuGuardError('Cannot open TIGER CPU lock, check PGRUST_GPU_LOCK_DIR and permissions') from exc
    with handle:
        try:
            _try_lock(handle)
        except (OSError, ImportError) as exc:
            raise CpuGuardError('Cannot acquire TIGER CPU lock, check permissions and filesystem locking') from exc
        yield


def _linux_available(proc=Path('/proc'), root=Path('/sys/fs/cgroup')):
    for line in (proc / 'meminfo').read_text().splitlines():
        if line.startswith('MemAvailable:'):
            _, amount, unit = line.split()
            if unit != 'kB' or not amount.isdecimal():
                raise ValueError('invalid MemAvailable')
            available = int(amount) * 1024
            break
    else:
        raise ValueError('missing MemAvailable')

    groups = (proc / 'self/cgroup').read_text().splitlines()
    if not groups:
        raise ValueError('missing cgroup membership')
    # Hybrid hosts may list a v1 memory controller after the unified entry.
    for entry in groups:
        _, controllers, _ = entry.split(':', 2)
        if 'memory' in controllers.split(','):
            raise ValueError('unsupported cgroup v1 memory controller')
    for entry in groups:
        hierarchy, controllers, location = entry.split(':', 2)
        if not hierarchy.isdecimal() or not location.startswith('/') or (hierarchy == '0') != (controllers == ''):
            raise ValueError('invalid cgroup membership')
        if hierarchy != '0':
            continue
        path = Path(location)
        if not path.anchor or '..' in path.parts:
            raise ValueError('invalid cgroup path')
        current = root.joinpath(*path.parts[1:])
        # A parent slice can have a tighter limit than our own cgroup.
        while True:
            try:
                limit = (current / 'memory.max').read_text().strip()
            except FileNotFoundError:
                # The host hierarchy root has no memory.max.
                if current != root or not (root / 'cgroup.controllers').is_file() or (root / 'memory.current').exists():
                    raise
                break
            if limit != 'max':
                used = (current / 'memory.current').read_text().strip()
                if not limit.isdecimal() or not used.isdecimal():
                    raise ValueError('invalid cgroup memory counters')
                available = min(available, int(limit) - int(used))
            if current == root:
                break
            current = current.parent
        break
    else:
        raise ValueError('missing unified cgroup')
    return available


def _available_bytes():
    if sys.platform == 'linux':
        return _linux_available()
    if os.name == 'nt':
        import ctypes

        class MemoryStatus(ctypes.Structure):
            _fields_ = [('length', ctypes.c_uint32), ('load', ctypes.c_uint32),
                        ('total', ctypes.c_uint64), ('available', ctypes.c_uint64),
                        ('remaining', ctypes.c_uint64 * 5)]

        status = MemoryStatus(ctypes.sizeof(MemoryStatus))
        if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
            raise ctypes.WinError()
        return status.available
    raise RuntimeError('TIGER CPU memory probe unsupported')


def separate(model, source, destination, device=None):
    started = time.monotonic()
    if device is None:
        device = os.environ.get('PGRUST_SEP_DEVICE', '0')
    if device == 'cpu':
        with _cpu_lock():
            try:
                available = _available_bytes()
            except (OSError, ValueError, RuntimeError) as exc:
                hint = ('check memory probe permissions' if isinstance(exc, PermissionError)
                        else 'check system memory counters and Linux cgroup v2 support')
                raise CpuGuardError(f'TIGER CPU available RAM unknown, {hint}') from exc
            if available < CPU_MIN_AVAILABLE:
                raise CpuCapacity('TIGER CPU needs 10 GiB available RAM (6 GiB model + 4 GiB reserve)')
            return _run(model, source, destination, device, started)
    return _run(model, source, destination, device, started)


def _run(model, source, destination, device, started):
    if hashlib.sha256(model.read_bytes()).hexdigest() != SHA256:
        raise ValueError('TIGER-DnR checkpoint SHA-256 mismatch')
    cpu = device == 'cpu'
    if cpu:
        # Limit native pools before numerical imports in this single-use CLI.
        for key in ('OMP_NUM_THREADS', 'MKL_NUM_THREADS', 'OPENBLAS_NUM_THREADS'):
            os.environ[key] = '1'
    else:
        device = int(device)

    import numpy as np
    import torch
    import onnxruntime as ort
    import soundfile as sf

    if cpu:
        if 'CPUExecutionProvider' not in ort.get_available_providers():
            raise RuntimeError('CPUExecutionProvider unavailable')
        torch.set_num_threads(1)
        torch.set_num_interop_threads(1)
        providers = ['CPUExecutionProvider']
    else:
        if not 0 <= device < torch.cuda.device_count() or 'CUDAExecutionProvider' not in ort.get_available_providers():
            raise RuntimeError('TIGER-DnR requires a CUDA device and onnxruntime-gpu')
        providers = [('CUDAExecutionProvider', {'device_id': device, 'cudnn_conv_algo_search': 'HEURISTIC'})]
    opts = ort.SessionOptions()
    opts.intra_op_num_threads = 1
    opts.log_severity_level = 3
    if cpu:
        opts.inter_op_num_threads = 1
        opts.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
    session = ort.InferenceSession(str(model), sess_options=opts, providers=providers)
    session.disable_fallback()
    active = session.get_providers()
    if cpu:
        if active != ['CPUExecutionProvider']:
            raise RuntimeError('expected CPUExecutionProvider only')
    elif active[:1] != ['CUDAExecutionProvider']:
        raise RuntimeError('CUDA initialization failed')
    hann = torch.hann_window(2048)
    count = 0
    if not cpu:
        torch.set_num_threads(2)
    destination.mkdir(parents=True, exist_ok=True)
    with sf.SoundFile(source) as src, sf.SoundFile(destination / 'no_vocals.wav', 'w',
            RATE, 2, subtype='FLOAT') as dst:
        if src.samplerate != RATE or src.channels != 2 or not len(src):
            raise ValueError('expected nonempty stereo 44100 Hz WAV')
        # The reference model takes 12 s mono windows, at 4 s intervals.
        # Average exactly three predictions per sample, streaming in bounded RAM.
        mixed = np.zeros((WINDOW, 2), dtype=np.float32)
        added = np.zeros_like(mixed)
        for start in range(-2 * STEP, len(src), STEP):
            mixed[:-STEP] = mixed[STEP:]
            mixed[-STEP:] = src.read(STEP, dtype='float32', fill_value=0)
            for ch in range(2):
                if ch == 1 and np.array_equal(mixed[:, 0], mixed[:, 1]):
                    added[:, ch] += audio
                    continue
                spec = torch.stft(torch.from_numpy(mixed[:, ch]), 2048, 512,
                                  window=hann, return_complex=True)
                x = torch.view_as_real(spec).permute(2, 0, 1).unsqueeze(0).contiguous()
                stems = session.run(['stems_spec'], {'mix_spec': x.numpy()})[0][0]
                count += 1
                bg = torch.from_numpy(stems[2:4] + stems[4:6])
                audio = torch.istft(torch.complex(bg[0], bg[1]), 2048, 512,
                                    window=hann, length=WINDOW).numpy()
                if not np.isfinite(audio).all():
                    raise ValueError('TIGER-DnR produced invalid samples')
                added[:, ch] += audio
            if start >= 0:
                dst.write(added[:min(STEP, len(src) - start)] / 3)
            added[:-STEP] = added[STEP:]
            added[-STEP:] = 0
    print(json.dumps(dict(ok=True, engine='tiger-onnx', gpu=None if cpu else device, inferences=count,
                          elapsed_ms=round((time.monotonic() - started) * 1000))))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    for name in ('model', 'source', 'destination'):
        parser.add_argument(name, type=Path)
    parser.add_argument('--tiger-onnx', action='store_true', required=True)
    parser.add_argument('--device', help='cpu or CUDA index (default PGRUST_SEP_DEVICE or 0)')
    args = parser.parse_args(argv)
    separate(args.model, args.source, args.destination, args.device)


def cli(argv=None):
    try:
        main(argv)
    except CpuCapacity:
        print('PGRUST_TIGER_CPU_BUSY', file=sys.stderr)
        return 75  # EX_TEMPFAIL, including Windows
    except CpuGuardError as exc:
        print(str(exc), file=sys.stderr)
        return 78  # EX_CONFIG
    return 0


if __name__ == '__main__':
    sys.exit(cli())
