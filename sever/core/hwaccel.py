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

from sever.config.static import (
    get_max_nvenc_sessions,
    get_nvenc_probe_timeout_seconds,
    get_nvenc_vram_floor_mb,
    get_render_gpu,
)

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


def get_nvenc_candidate_gpus(fallback: int | None = None, *, exclude: set[int] | None = None) -> list[int]:
    """Return healthy, ordered NVENC GPUs, respecting an explicit render pin."""
    raw = get_render_gpu()
    if raw != "auto":
        try:
            pinned = int(raw.split(",", 1)[0].strip())
            return [] if exclude and pinned in exclude else [pinned]
        except ValueError:
            logger.warning("hwaccel: invalid SEVER_RENDER_GPU=%r; using auto selection", raw)

    try:
        proc = subprocess.run(
            ["nvidia-smi", "--query-gpu=index,memory.free,utilization.encoder", "--format=csv,noheader,nounits"],
            capture_output=True,
            text=True,
            timeout=get_nvenc_probe_timeout_seconds(),
        )
        if proc.returncode != 0:
            if fallback is not None and (not exclude or fallback not in exclude):
                return [fallback]
            return []
        candidates: list[tuple[int, float, float]] = []
        for line in proc.stdout.strip().splitlines():
            parts = [p.strip() for p in line.split(",")]
            if len(parts) < 3:
                continue
            try:
                candidates.append((int(parts[0]), float(parts[1]), float(parts[2])))
            except ValueError:
                continue
        # Keep safe headroom for TTS/Xorg on GPU 0 and STT on GPU 1.
        eligible = [
            c for c in candidates
            if c[0] not in (exclude or set())
            and c[1] >= get_nvenc_vram_floor_mb(c[0])
        ]
        # Prefer the GPU with the lowest encoder load, then the most free
        # VRAM. Ties go to GPU 0 (x16 on this host), so a busy or narrow-link
        # GPU 1 does not keep attracting new sessions.
        eligible.sort(key=lambda c: (c[2], -c[1], 0 if c[0] == 0 else 1))
        res = [c[0] for c in eligible]
        if not res and fallback is not None and (not exclude or fallback not in exclude):
            return [fallback]
        return res
    except Exception as exc:
        logger.debug("hwaccel: get_nvenc_candidate_gpus failed (%s)", exc)
        if fallback is not None and (not exclude or fallback not in exclude):
            return [fallback]
        return []


def pick_best_nvenc_gpu(fallback: int = 1) -> int:
    """Pick the least-loaded eligible NVENC GPU.

    The candidate list is already ordered by encoder load and free VRAM;
    ties keep that order (GPU 0 first). Without the slot check every render
    pins one GPU even when its slot pool is full.
    """
    candidates = get_nvenc_candidate_gpus()
    if not candidates:
        return fallback
    if len(candidates) == 1:
        return candidates[0]
    try:
        import redis

        client = redis.Redis(host='127.0.0.1', port=6379, decode_responses=True, socket_timeout=1.0)
        max_slots = get_max_nvenc_sessions()
        best_gpu, best_used = candidates[0], None
        used_map = {}
        for gpu in candidates:
            pipe = client.pipeline(transaction=False)
            for slot in range(1, max_slots + 1):
                pipe.exists(f"ffmpeg_nvenc:slot:gpu{gpu}:{slot}")
            used = sum(1 for hit in pipe.execute() if hit)
            used_map[gpu] = used
            # Least-loaded GPU; ties keep the candidate order.
            if best_used is None or used < best_used:
                best_gpu, best_used = gpu, used
        logger.info("NVENC picker: candidates=%s used=%s picked=%s", candidates, used_map, best_gpu)
        return best_gpu
    except Exception:
        pass
    return candidates[0]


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
        # Never fall back to GPU 0: it is reserved for TTS/STT and has no VRAM
        # headroom for NVENC, so encoding there fails with session errors.
        return pick_best_nvenc_gpu(fallback=1)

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

