import asyncio
import logging
import os
from pathlib import Path
from typing import Optional, Tuple

from .monitor import StallMonitor
from .monitor import sanitize_filename as strict_sanitize

logger = logging.getLogger(__name__)


async def monitor_process(process, stall_timeout=30, total_timeout=None, log_prefix="", check_path=None, check_dir=None):
    """
    Wrapper for StallMonitor to maintain backward compatibility.
    """
    target = check_path or check_dir
    monitor = StallMonitor(logger)
    return await monitor.monitor(process, stall_timeout, total_timeout, log_prefix, check_path=target)


def sanitize_filename(name: str) -> str:
    """Wrapper for strict sanitization"""
    return strict_sanitize(name, max_length=50)


async def get_video_duration(video_path: str) -> float:
    """Get video duration in seconds using ffprobe"""
    try:
        cmd = [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "format=duration",
            "-of",
            "default=noprint_wrappers=1:nokey=1",
            video_path,
        ]
        process = await asyncio.create_subprocess_exec(
            *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
        )
        # 10s timeout for probe
        stdout, _ = await asyncio.wait_for(process.communicate(), timeout=10)
        return float(stdout.decode().strip())
    except Exception:
        logger.debug("downloader: duration probe failed for %s", video_path, exc_info=True)
        return 0.0


async def normalize_video_to_cfr(video_path: str, target_fps: int = 30) -> str:
    """
    Convert VFR (Variable Frame Rate) video to CFR (Constant Frame Rate).
    This fixes jitter/lag issues caused by VFR videos from YouTube/TikTok/Bilibili.
    """
    try:
        output_path = video_path.replace(".mp4", "_cfr.mp4")

        logger.info(f"  🎬 Normalizing video to CFR {target_fps}fps...")

        cmd = [
            "ffmpeg",
            "-y",
            "-fflags",
            "+genpts",  # Regenerate timestamps for clean sync
            "-i",
            video_path,
            "-vf",
            f"fps={target_fps}",  # Force constant frame rate
            "-c:v",
            "libx264",
            "-crf",
            "18",
            "-preset",
            "fast",
            "-c:a",
            "copy",  # Keep audio as-is
            output_path,
        ]

        process = await asyncio.create_subprocess_exec(
            *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
        )

        # Wait with timeout (2 minutes per 10 mins of video)
        try:
            _, stderr = await asyncio.wait_for(process.communicate(), timeout=600)
        except asyncio.TimeoutError:
            process.kill()
            logger.warning("  ⚠️ CFR conversion timeout, using original")
            return video_path

        if process.returncode == 0 and os.path.exists(output_path):
            # Get sizes for logging
            orig_size = os.path.getsize(video_path) / (1024 * 1024)
            new_size = os.path.getsize(output_path) / (1024 * 1024)

            # Replace original with CFR version
            try:
                if os.path.exists(video_path):
                    os.remove(video_path)
                os.rename(output_path, video_path)
                logger.info(
                    f"  ✅ Normalized to CFR {target_fps}fps ({orig_size:.1f}MB → {new_size:.1f}MB)"
                )
                return video_path
            except OSError as e:
                logger.warning(f"  ⚠️ Rename failed ({e}), using CFR file as is")
                return output_path
        else:
            logger.warning("  ⚠️ CFR conversion failed, using original")
            if os.path.exists(output_path):
                try:
                    os.remove(output_path)
                except Exception:
                    logger.debug("downloader: failed to cleanup temp file %s", output_path)
            return video_path

    except Exception as e:
        logger.warning(f"  ⚠️ CFR normalization error: {e}, using original")
        return video_path


def find_video_files(directory: str):
    """Find ALL video files in directory (supports special chars in path)."""
    extensions = {".mp4", ".mkv", ".flv", ".webm"}
    root = Path(directory)

    if not root.exists():
        return []

    candidates = [
        str(path)
        for path in root.rglob("*")
        if path.is_file() and path.suffix.lower() in extensions
    ]

    # Sort by creation time (oldest first usually preserves playlist order if downloaded sequentially)
    candidates.sort(key=os.path.getctime)
    return candidates


def find_video_file(directory: str):
    """Find latest video file (Legacy support)"""
    files = find_video_files(directory)
    if not files:
        return None
    return files[-1]  # Return newest


def calculate_download_timeout(
    estimated_duration: Optional[float] = None,
    timeout_base: int = 120,
    timeout_per_minute: int = 60,
    timeout_min: int = 300,
    timeout_max: int = 3600,
) -> int:
    """
    Calculate smart download timeout based on video duration.

    Args:
        estimated_duration: Video duration in seconds (None for default)
        timeout_base: Base timeout in seconds
        timeout_per_minute: Additional timeout per minute of video
        timeout_min: Minimum timeout
        timeout_max: Maximum timeout

    Returns:
        Timeout in seconds

    Formula: base + (duration_minutes * per_minute), clamped to [min, max]
    """
    if estimated_duration is None or estimated_duration <= 0:
        # Default: 10 minutes if unknown
        estimated_duration = 600

    duration_minutes = estimated_duration / 60.0
    timeout = timeout_base + (duration_minutes * timeout_per_minute)
    timeout = max(timeout_min, min(timeout_max, int(timeout)))

    return timeout


def calculate_tier_timeouts(
    strategy_name: str,
    estimated_duration: Optional[float],
    packet_count: Optional[int] = None,
) -> Tuple[int, int]:
    """
    Calculate adaptive (total_timeout, stall_timeout) per strategy tier.

    Uses calculate_download_timeout as the baseline and applies bounded per-tier
    multipliers/caps so long videos have enough total time while stall detection
    still stops dead processes quickly.
    """
    base_timeout = calculate_download_timeout(estimated_duration)
    key = (strategy_name or "").lower().strip()

    # Defaults
    total_timeout = base_timeout
    stall_timeout = 60
    min_total = 300
    max_total = 3600

    if key in {"bbdown", "bbdownstrategy"}:
        total_timeout = int(base_timeout * 1.0)
        stall_timeout = 120
        min_total = 300
        max_total = 7200
    elif key in {"ytdlp", "yt-dlp", "ytdlpstrategy"}:
        total_timeout = int(base_timeout * 1.5)
        stall_timeout = 60
        min_total = 300
        max_total = 5400
    elif key in {"drission_sniff", "drissionpage", "drissionpagestrategy"}:
        total_timeout = int(base_timeout * 1.4)
        stall_timeout = 60
        min_total = 900
        max_total = 5400
    elif key in {"drission_network", "drissionpagenetwork", "drissionpagenetworkstrategy", "playwrightstrategy"}:
        total_timeout = int(base_timeout * 1.4)
        stall_timeout = 60
        min_total = 900
        max_total = 5400
    elif key in {"lux", "luxstrategy"}:
        total_timeout = int(base_timeout * 1.2)
        stall_timeout = 90
        min_total = 420
        max_total = 4800

    # Optional mild extension when we already know many packets/chunks are active.
    if packet_count and packet_count > 50:
        total_timeout = int(total_timeout * 1.1)

    total_timeout = max(min_total, min(max_total, int(total_timeout)))
    stall_timeout = max(30, min(300, int(stall_timeout)))

    return total_timeout, stall_timeout
