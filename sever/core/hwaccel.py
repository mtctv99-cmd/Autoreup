"""Hardware acceleration detection and FFmpeg flag construction.

Probes available H.264 encoders (NVENC -> Intel QSV -> VAAPI) and builds the
FFmpeg flags needed to offload encoding to the iGPU/GPU. Falls back to
libx264 when no hardware encoder is available or ``SEVER_HWACCEL=off``.
"""

from __future__ import annotations

import functools
import logging
import subprocess
from dataclasses import dataclass
from typing import Tuple

from sever.config.static import get_render_gpu

logger = logging.getLogger(__name__)

# Render profiles use NVENC-style p1..p7 preset names; map them onto the
# software preset vocabulary when the active encoder is not NVENC.
_NVENC_TO_SOFTWARE_PRESETS = {
    "p1": "ultrafast",
    "p2": "superfast",
    "p3": "veryfast",
    "p4": "veryfast",
    "p5": "medium",
    "p6": "slow",
    "p7": "slower",
}

# Hardware encoder probe order: NVENC takes precedence when available, followed by QSV and VAAPI.
_ENCODER_ORDER = ("h264_nvenc", "h264_vaapi", "h264_qsv")
_VAAPI_DEVICE = "/dev/dri/renderD128"


def pick_best_nvenc_gpu(fallback: int = 1) -> int:
    """Dynamically pick the least busy NVIDIA GPU for NVENC encoding.

    Checks SEVER_RENDER_GPU / CUDA_VISIBLE_DEVICES setting via static config:
    - If a specific integer is set, respects that physical GPU index.
    - If 'auto' (default), queries nvidia-smi for encoder utilization & free VRAM,
      and picks the GPU with the lowest encoder load and highest free memory.
    """
    raw = get_render_gpu()
    if raw != "auto":
        first = raw.split(",", 1)[0].strip()
        try:
            return max(0, int(first))
        except ValueError:
            pass

    try:
        proc = subprocess.run(
            [
                "nvidia-smi",
                "--query-gpu=index,memory.free,utilization.encoder",
                "--format=csv,noheader,nounits",
            ],
            capture_output=True,
            text=True,
            timeout=2.0,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            candidates: list[tuple[int, float, float]] = []
            for line in proc.stdout.strip().splitlines():
                parts = [p.strip() for p in line.split(",")]
                if len(parts) >= 3:
                    try:
                        idx = int(parts[0])
                        mem_free = float(parts[1])
                        enc_util = float(parts[2])
                        candidates.append((idx, mem_free, enc_util))
                    except ValueError:
                        continue
            # Priority allocation:
            # GPU 0 (RTX 3080 10GB) is dedicated to TTS models; require >= 2000 MB free for NVENC.
            # GPU 1 (RTX 3060 Ti 8GB) is dedicated to NVENC video encoding; require >= 1000 MB free.
            render_candidates = [
                c for c in candidates
                if (c[0] == 0 and c[1] >= 1500.0) or (c[0] == 1 and c[1] >= 1000.0)
            ]
            if render_candidates:
                # Select GPU with lowest encoder load; on tie pick highest free VRAM
                render_candidates.sort(key=lambda c: (c[2] if c[1] >= 1000.0 else c[2] + 50.0, -c[1]))
                logger.debug("hwaccel: dynamic GPU pick render_candidates=%s -> selected=%d", render_candidates, render_candidates[0][0])
                return render_candidates[0][0]
            elif candidates:
                # Pick whichever GPU has the most free memory
                best_mem = max(candidates, key=lambda c: c[1])
                logger.debug("hwaccel: low VRAM fallback to GPU %d (%.0f MB free)", best_mem[0], best_mem[1])
                return best_mem[0]
    except Exception as exc:
        logger.debug("hwaccel: dynamic GPU pick failed (%s); fallback to %d", exc, fallback)
    return fallback


def get_nvenc_candidate_gpus(fallback: int = 1) -> list[int]:
    """Return ordered list of GPU indices with sufficient free VRAM for NVENC encoding."""
    try:
        proc = subprocess.run(
            ["nvidia-smi", "--query-gpu=index,memory.free,utilization.encoder", "--format=csv,noheader,nounits"],
            capture_output=True,
            text=True,
            timeout=2.0,
        )
        if proc.returncode == 0:
            candidates: list[tuple[int, float, float]] = []
            for line in proc.stdout.strip().splitlines():
                parts = [p.strip() for p in line.split(",")]
                if len(parts) >= 3:
                    try:
                        idx = int(parts[0])
                        mem_free = float(parts[1])
                        enc_util = float(parts[2])
                        candidates.append((idx, mem_free, enc_util))
                    except ValueError:
                        continue
            render_candidates = [
                c for c in candidates
                if (c[0] == 0 and c[1] >= 2000.0) or (c[0] == 1 and c[1] >= 1000.0)
            ]
            if render_candidates:
                # Prioritize GPU 1 for NVENC encoding over GPU 0
                render_candidates.sort(key=lambda c: (0 if c[0] == 1 else 1, c[2], -c[1]))
                return [c[0] for c in render_candidates]
            elif candidates:
                best_mem = max(candidates, key=lambda c: c[1])
                return [best_mem[0]]
    except Exception as exc:
        logger.debug("hwaccel: get_nvenc_candidate_gpus failed (%s)", exc)
    return [fallback]


@dataclass(frozen=True)
class HWAccelConfig:
    """Resolved hardware-acceleration state for one FFmpeg encoder."""

    encoder: str = "libx264"
    use_gpu: bool = False
    # Flags that must appear before the first ``-i`` (device init, hwaccel).
    pre_flags: Tuple[str, ...] = ()
    # Filter-chain suffix (e.g. hwupload) appended after CPU filters.
    filter_suffix: str = ""
    # Explicit GPU index pin (None means dynamically pick via pick_best_nvenc_gpu).
    gpu_index: int | None = None

    def resolve_gpu_index(self) -> int:
        """Resolve physical GPU index, dynamically picking the best GPU if not pinned."""
        if not self.use_gpu or "nvenc" not in self.encoder:
            return 0
        if self.gpu_index is not None and self.gpu_index >= 0:
            return self.gpu_index
        return pick_best_nvenc_gpu(fallback=0)

    @classmethod
    def cpu(cls) -> "HWAccelConfig":
        return cls()

    @classmethod
    def for_encoder(cls, encoder: str, gpu_index: int | None = None) -> "HWAccelConfig":
        if encoder == "h264_nvenc":
            return cls(encoder=encoder, use_gpu=True, gpu_index=gpu_index)
        if encoder == "h264_qsv":
            return cls(
                encoder=encoder,
                use_gpu=True,
                # Encode-only offload: decode stays on CPU so arbitrary input
                # codecs keep working; hwupload moves frames to the iGPU.
                pre_flags=("-init_hw_device", "qsv=hw", "-filter_hw_device", "hw"),
                filter_suffix=",format=nv12,hwupload",
            )
        if encoder == "h264_vaapi":
            return cls(
                encoder=encoder,
                use_gpu=True,
                pre_flags=("-init_hw_device", f"vaapi=hw:{_VAAPI_DEVICE}", "-filter_hw_device", "hw"),
                filter_suffix=",format=nv12,hwupload",
            )
        return cls()


def _probe_prefix(encoder: str) -> tuple[str, ...]:
    """Device-init flags needed to actually exercise the encoder in a probe."""
    if encoder == "h264_qsv":
        return ("-init_hw_device", "qsv=hw", "-filter_hw_device", "hw")
    if encoder == "h264_vaapi":
        return ("-init_hw_device", f"vaapi=hw:{_VAAPI_DEVICE}", "-filter_hw_device", "hw")
    return ()


def _encoder_available(ffmpeg_path: str, encoder: str) -> bool:
    cmd = [
        ffmpeg_path,
        "-hide_banner",
        "-y",
        *_probe_prefix(encoder),
        "-f", "lavfi",
        "-i", "color=black:s=320x320:d=0.1",
    ]
    # QSV/VAAPI encoders require hardware frames; upload in the probe too.
    # NVENC rejects the lavfi rgb source, so convert to yuv420p for it.
    if encoder in ("h264_qsv", "h264_vaapi"):
        cmd.extend(["-vf", "format=nv12,hwupload"])
    elif encoder == "h264_nvenc":
        cmd.extend(["-pix_fmt", "yuv420p"])
    cmd.extend(["-c:v", encoder, "-f", "null", "-"])
    try:
        return subprocess.run(cmd, capture_output=True, timeout=15).returncode == 0
    except Exception:
        logger.debug("hwaccel: encoder %s probe failed", encoder)
        return False


@functools.lru_cache(maxsize=16)
def detect_hwaccel(ffmpeg_path: str = "ffmpeg", mode: str = "auto") -> HWAccelConfig:
    """Detect the best available hardware encoder.

    ``mode`` is one of ``auto``, ``off``, ``nvenc``, ``qsv``, ``vaapi``.
    Unknown modes fall back to ``auto``.
    """
    if mode == "off":
        return HWAccelConfig.cpu()
    if mode == "auto":
        order = _ENCODER_ORDER
    elif mode in _ENCODER_ORDER:
        order = (mode,)
    elif mode in ("nvenc", "qsv", "vaapi"):
        order = (f"h264_{mode}",)
    else:
        logger.warning("hwaccel: unknown mode %r; falling back to auto", mode)
        order = _ENCODER_ORDER
    for encoder in order:
        if _encoder_available(ffmpeg_path, encoder):
            logger.info("hwaccel: using %s", encoder)
            return HWAccelConfig.for_encoder(encoder)
    logger.info("hwaccel: no hardware encoder found; using libx264")
    return HWAccelConfig.cpu()


_SOFTWARE_PRESETS = {
    "ultrafast",
    "superfast",
    "veryfast",
    "faster",
    "fast",
    "medium",
    "slow",
    "slower",
    "veryslow",
}


def normalize_preset(encoder: str, preset: str) -> str:
    """Map NVENC p1..p7 preset names onto the active encoder's vocabulary."""
    if encoder == "h264_nvenc":
        return preset if preset.startswith("p") else "p4"
    if encoder == "libx264":
        if preset in _NVENC_TO_SOFTWARE_PRESETS:
            return _NVENC_TO_SOFTWARE_PRESETS[preset]
        if preset in _SOFTWARE_PRESETS:
            return preset
        return "veryfast"
    return _NVENC_TO_SOFTWARE_PRESETS.get(preset, preset)


def build_encode_flags(encoder: str, preset: str, crf: str, gpu_index: int | None = None) -> Tuple[str, ...]:
    """Build encoder-specific quality flags for the given encoder."""
    if encoder == "h264_nvenc":
        flags: list[str] = []
        if gpu_index is not None:
            flags.extend(["-gpu", str(gpu_index)])
        flags.extend([
            "-preset", preset,
            "-rc:v", "vbr",
            "-cq", str(crf),
            "-b:v", "0",
            "-spatial-aq", "1",
            "-temporal-aq", "1",
        ])
        return tuple(flags)
    if encoder in ("h264_qsv", "h264_vaapi"):
        return ("-preset", preset, "-global_quality", str(crf))
    return (
        "-preset", preset,
        "-crf", str(crf),
        "-tune", "fastdecode",
        "-threads", "0",
    )

