from __future__ import annotations

import argparse
import asyncio
import contextlib
import logging
import os
import subprocess
import sys
import tempfile
import uuid
import wave
from pathlib import Path
from typing import Iterator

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


@contextlib.contextmanager
def _cross_process_gpu_lock(gpu_index: int) -> Iterator[None]:
    """Serialize Demucs GPU usage across worker processes on Linux."""
    lock_path = Path(tempfile.gettempdir()) / f"sever_demucs_gpu{gpu_index}.lock"
    try:
        import fcntl
    except ImportError:
        yield
        return

    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o666)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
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
) -> str | None:
    """Separate music/SFX (`no_vocals`) from a media chunk using Demucs."""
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
    no_vocals = sum(sources[i] for i in range(len(model.sources)) if i != vocals_idx).cpu().numpy()
    _write_wav_int16(out, no_vocals)
    return str(out)


async def separate_no_vocals(
    source_path: str,
    output_path: str,
    *,
    gpu_index: int = 0,
    timeout: float = 300.0,
) -> str | None:
    """Run Demucs separation in a bounded, GPU-serialized subprocess."""
    out = Path(output_path)
    if out.is_file() and out.stat().st_size > 44:
        return str(out)
    if not source_path or not Path(source_path).is_file():
        return None
    if not await asyncio.to_thread(_has_audio_stream, source_path):
        return None

    async with _get_inproc_lock(gpu_index):
        if out.is_file() and out.stat().st_size > 44:
            return str(out)

        def _run_locked() -> int:
            env = os.environ.copy()
            if gpu_index >= 0:
                env["CUDA_VISIBLE_DEVICES"] = str(gpu_index)
            cmd = [
                sys.executable,
                "-m",
                "sever.services.audio_separation_service",
                "--input", source_path,
                "--output", str(out),
            ]
            with _cross_process_gpu_lock(gpu_index):
                if out.is_file() and out.stat().st_size > 44:
                    return 0
                proc = subprocess.run(
                    cmd,
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=timeout,
                    check=False,
                )
                if proc.returncode != 0:
                    logger.warning(
                        "demucs separation failed (rc=%s) for %s: %s",
                        proc.returncode,
                        source_path,
                        (proc.stderr or proc.stdout or "")[-400:],
                    )
                return proc.returncode

        try:
            rc = await asyncio.to_thread(_run_locked)
        except subprocess.TimeoutExpired:
            logger.warning("demucs separation timed out after %.0fs for %s", timeout, source_path)
            return None
        except Exception as exc:
            logger.warning("demucs separation error for %s: %s", source_path, exc)
            return None

        if rc == 0 and out.is_file() and out.stat().st_size > 44:
            return str(out)
        return None


def main() -> int:
    parser = argparse.ArgumentParser(description="Separate no_vocals stem using Demucs")
    parser.add_argument("--input", required=True)
    parser.add_argument("--output", required=True)
    parser.add_argument("--model", default="htdemucs")
    parser.add_argument("--segment", type=int, default=7)
    args = parser.parse_args()

    res = separate_no_vocals_sync(
        args.input,
        args.output,
        model_name=args.model,
        segment=args.segment,
    )
    return 0 if res else 1


if __name__ == "__main__":
    raise SystemExit(main())
