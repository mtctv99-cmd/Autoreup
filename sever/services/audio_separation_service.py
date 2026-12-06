from __future__ import annotations

import argparse
import hashlib
import asyncio
import contextlib
import logging
import os
import signal
import subprocess
import sys
import tempfile
import uuid
import wave
from pathlib import Path

from sever.config.static import resolve_ffmpeg_path, resolve_ffprobe_path

logger = logging.getLogger(__name__)

_INPROC_LOCKS: dict[int, asyncio.Lock] = {}
_SAMPLE_RATE = 44100
_CHANNELS = 2


def _get_inproc_lock(gpu_index: int) -> asyncio.Lock:
    lock = _INPROC_LOCKS.get(gpu_index)
    if lock is None:
        lock = asyncio.Lock()
        _INPROC_LOCKS[gpu_index] = lock
    return lock


@contextlib.asynccontextmanager
async def _cross_process_gpu_lock(gpu_index: int):
    """Poll a nonblocking file lock so waiting is cancellable and deadline-bound."""
    lock_path = Path(tempfile.gettempdir()) / f"sever_demucs_gpu{gpu_index}.lock"
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o666)
    locked = False
    try:
        if os.name == "nt":
            import msvcrt
            if os.fstat(fd).st_size == 0:
                os.write(fd, b"0")
            def acquire():
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            def release():
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            def acquire():
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            def release():
                fcntl.flock(fd, fcntl.LOCK_UN)
        while not locked:
            try:
                acquire()
                locked = True
            except (BlockingIOError, PermissionError):
                await asyncio.sleep(0.1)
        yield
    finally:
        if locked:
            release()
        os.close(fd)


def _has_audio_stream(source_path: str) -> bool:
    if not source_path or not Path(source_path).is_file():
        return False
    cmd = [
        resolve_ffprobe_path(),
        "-v", "error",
        "-select_streams", "a:0",
        "-show_entries", "stream=codec_type",
        "-of", "csv=p=0",
        source_path,
    ]
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=20, check=False)
        return bool(res.stdout.strip())
    except Exception:
        return True


def _decode_stereo_f32(source_path: str):
    import numpy as np

    cmd = [
        resolve_ffmpeg_path(),
        "-hide_banner", "-loglevel", "error",
        "-i", source_path,
        "-vn",
        "-f", "f32le",
        "-acodec", "pcm_f32le",
        "-ar", str(_SAMPLE_RATE),
        "-ac", str(_CHANNELS),
        "pipe:1",
    ]
    proc = subprocess.run(cmd, capture_output=True, timeout=180, check=False)
    if proc.returncode != 0 or not proc.stdout:
        return None
    pcm = np.frombuffer(proc.stdout, dtype=np.float32)
    usable = (len(pcm) // _CHANNELS) * _CHANNELS
    if usable <= 0:
        return None
    return pcm[:usable].reshape(-1, _CHANNELS).T.copy()


def _write_wav_int16(path: Path, audio_np) -> None:
    import numpy as np

    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f".{path.stem}.{uuid.uuid4().hex[:8]}.part.wav")
    clipped = np.clip(audio_np.T, -1.0, 1.0)
    int16_data = (clipped * 32767.0).astype("<i2")
    try:
        with wave.open(str(tmp_path), "wb") as wf:
            wf.setnchannels(_CHANNELS)
            wf.setsampwidth(2)
            wf.setframerate(_SAMPLE_RATE)
            wf.writeframes(int16_data.tobytes())
        os.replace(tmp_path, path)
    finally:
        tmp_path.unlink(missing_ok=True)


def separate_no_vocals_sync(
    source_path: str,
    output_path: str,
    *,
    model_name: str = "htdemucs",
    segment: int = 7,
    stem: str = "no_vocals",
) -> str | None:
    """Separate music/SFX (`no_vocals`) from a media chunk using Demucs."""
    if stem not in {"vocals", "no_vocals"}:
        raise ValueError(f"Unsupported stem: {stem}")
    out = Path(output_path)
    if out.is_file() and out.stat().st_size > 44:
        return str(out)
    if not _has_audio_stream(source_path):
        return None

    wav_np = _decode_stereo_f32(source_path)
    if wav_np is None or wav_np.shape[1] == 0:
        return None

    import torch
    from demucs.apply import apply_model
    from demucs.pretrained import get_model

    model = get_model(model_name)
    model.eval()
    device = "cuda:0" if torch.cuda.is_available() else "cpu"
    model.to(device)

    tensor = torch.from_numpy(wav_np)
    if getattr(model, "samplerate", _SAMPLE_RATE) != _SAMPLE_RATE:
        import torchaudio
        tensor = torchaudio.functional.resample(tensor, _SAMPLE_RATE, model.samplerate)

    ref = tensor.mean(0)
    std = ref.std()
    norm = (tensor - ref.mean()) / (std + 1e-8)

    with torch.no_grad():
        sources = apply_model(
            model,
            norm[None],
            device=device,
            shifts=0,
            split=True,
            segment=segment,
            overlap=0.25,
            progress=False,
        )[0]
    sources = sources * (std + 1e-8) + ref.mean()

    vocals_idx = model.sources.index("vocals")
    selected = sources[vocals_idx] if stem == "vocals" else sum(
        sources[i] for i in range(len(model.sources)) if i != vocals_idx
    )
    _write_wav_int16(out, selected.cpu().numpy())
    return str(out)


async def _stop_separation_process(proc) -> None:
    """Reap the child and stop its decoder descendants before releasing the GPU.

    POSIX children are launched in a new session whose group is exactly their
    PID. Windows retains direct-child cleanup (production runs on Linux).
    """
    if os.name == "posix" and getattr(proc, "pid", None):
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)
    elif proc.returncode is None:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
    await proc.wait()


async def _separate_stem(
    source_path: str,
    output_path: str,
    *,
    gpu_index: int = 0,
    timeout: float = 300.0,
    stem: str = "no_vocals",
) -> str | None:
    """Run Demucs separation in a bounded, GPU-serialized subprocess."""
    out = Path(output_path)
    if out.is_file() and out.stat().st_size > 44:
        return str(out)
    if not source_path or not Path(source_path).is_file():
        return None
    async def run() -> str | None:
        # The probe is an async child too; cancellation must not leave work behind.
        probe = await asyncio.create_subprocess_exec(
            resolve_ffprobe_path(), "-v", "error", "-select_streams", "a:0",
            "-show_entries", "stream=codec_type", "-of", "csv=p=0", source_path,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout, _ = await probe.communicate()
        finally:
            if probe.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    probe.kill()
                await probe.wait()
        if not stdout.strip():
            return None
        async with _get_inproc_lock(gpu_index):
            async with _cross_process_gpu_lock(gpu_index):
                if out.is_file() and out.stat().st_size > 44:
                    return str(out)
                env = os.environ.copy()
                if gpu_index >= 0:
                    env["CUDA_VISIBLE_DEVICES"] = str(gpu_index)
                # Use a unique target: cancelled or failed output never becomes cache.
                temporary = out.with_name(f".{out.stem}.{uuid.uuid4().hex}.wav")
                proc = None
                try:
                    proc = await asyncio.create_subprocess_exec(
                        sys.executable, "-m", "sever.services.audio_separation_service",
                        "--input", source_path, "--output", str(temporary), "--stem", stem, env=env,
                        start_new_session=(os.name == "posix"),
                        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                    )
                    stdout, stderr = await proc.communicate()
                    if proc.returncode == 0 and temporary.is_file() and temporary.stat().st_size > 44:
                        os.replace(temporary, out)
                        return str(out)
                    logger.warning("demucs separation failed for %s: %s", source_path,
                                   (stderr or stdout or b"")[-400:].decode(errors="replace"))
                    return None
                finally:
                    if proc is not None:
                        await _stop_separation_process(proc)
                    temporary.unlink(missing_ok=True)

    try:
        return await asyncio.wait_for(run(), timeout=timeout)
    except asyncio.TimeoutError:
        logger.warning("demucs separation timed out after %.0fs for %s", timeout, source_path)
        return None
    except Exception as exc:
        logger.warning("demucs separation error for %s: %s", source_path, exc)
        return None


async def separate_no_vocals(source_path: str, output_path: str, *, gpu_index: int = 0,
                             timeout: float = 300.0) -> str | None:
    """Compatibility entry point for the existing background-music policy."""
    return await _separate_stem(source_path, output_path, gpu_index=gpu_index, timeout=timeout)


def _vocals_cache_path(source_path: str, output_path: str) -> Path:
    # Hash bytes, not mutable timestamps: retries and shared language outputs
    # can reuse only the exact source, model, stem and decoding contract.
    digest = hashlib.sha256(b"htdemucs:vocals:44100:stereo:segment7:v1")
    with open(source_path, "rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(block)
    target = Path(output_path)
    return target.with_name(f"{target.stem}.{digest.hexdigest()}.wav")


async def separate_vocals(source_path: str, output_path: str, *, gpu_index: int = 0,
                          timeout: float = 300.0) -> str | None:
    """Return an atomic content-addressed original-vocals stem, or fail explicitly.

    Callers must treat None as a stage failure, never substitute source music.
    Cache names encode source bytes and separator configuration; the shared
    subprocess path serializes GPU use and removes partial output on cancel.
    """
    if not source_path or not Path(source_path).is_file():
        return None
    target = await asyncio.to_thread(_vocals_cache_path, source_path, output_path)
    return await _separate_stem(source_path, str(target), gpu_index=gpu_index,
                                timeout=timeout, stem="vocals")


def main() -> int:
    parser = argparse.ArgumentParser(description="Separate no_vocals stem using Demucs")
    parser.add_argument("--input", required=True)
    parser.add_argument("--output", required=True)
    parser.add_argument("--model", default="htdemucs")
    parser.add_argument("--segment", type=int, default=7)
    parser.add_argument("--stem", choices=("no_vocals", "vocals"), default="no_vocals")
    args = parser.parse_args()

    res = separate_no_vocals_sync(
        args.input,
        args.output,
        model_name=args.model,
        segment=args.segment,
        stem=args.stem,
    )
    return 0 if res else 1


if __name__ == "__main__":
    raise SystemExit(main())
