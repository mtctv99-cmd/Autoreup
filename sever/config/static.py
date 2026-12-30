"""Static config for sever without app-layer re-exports."""

from __future__ import annotations

import json
import logging
import os
import shutil
import tempfile
import time
import uuid
from pathlib import Path
from types import SimpleNamespace

from sever.core.exceptions import ConfigError

try:
    from dotenv import load_dotenv

    _project_root = Path(__file__).resolve().parents[2]
    # .env.youtube_oauth keeps the OAuth client secret and token encryption key
    # out of .env (mode 0600, git-ignored); load it after .env so an explicit
    # .env value still wins (override=False).
    for _candidate in (
        _project_root / ".env",
        Path.cwd() / ".env",
        _project_root / ".env.youtube_oauth",
    ):
        if _candidate.is_file():
            load_dotenv(_candidate, override=False)
except ImportError:
    pass

logger = logging.getLogger(__name__)

_TRUE_ENV_VALUES = {"true", "1", "yes", "on"}
_FALSE_ENV_VALUES = {"false", "0", "no", "off"}

_DEFAULT_REDIS_HOST = "127.0.0.1"
_DEFAULT_REDIS_PORT = 6379
_DEFAULT_REDIS_DB = 0
_DEFAULT_RENDER_TIMEOUT = 600
_DEFAULT_MERGE_TIMEOUT = 1800
_ALLOWED_STT_DEVICES = {"cpu", "cuda"}
_ALLOWED_LOG_LEVELS = {"CRITICAL", "ERROR", "WARNING", "INFO", "DEBUG", "NOTSET"}


def get_compat_fallback_env(name: str, default: str) -> str:
    return _get_str_env(name, default)


def get_fail_fast_env(name: str) -> str:
    raw = os.getenv(name)
    if raw is None:
        raise ValueError(f"Missing required {name}")
    value = raw.strip()
    if not value:
        raise ValueError(f"Invalid {name}: expected non-blank value")
    return value


def _get_str_env(name: str, default: str) -> str:
    raw = os.getenv(name)
    if raw is None:
        return default
    value = raw.strip()
    if not value:
        logger.warning("blank %s; falling back to %r", name, default)
        return default
    return value


def _get_non_negative_int_env(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None:
        return default
    try:
        value = int(raw)
    except ValueError:
        logger.warning("invalid %s=%r; falling back to %d", name, raw, default)
        return default
    if value < 0:
        logger.warning("negative %s=%r; falling back to %d", name, raw, default)
        return default
    return value


def _get_positive_int_env(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None:
        return default
    try:
        value = int(raw)
    except ValueError:
        logger.warning("invalid %s=%r; falling back to %d", name, raw, default)
        return default
    if value <= 0:
        logger.warning("non-positive %s=%r; falling back to %d", name, raw, default)
        return default
    return value


def _get_positive_float_env(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None:
        return default
    try:
        value = float(raw)
    except ValueError:
        logger.warning("invalid %s=%r; falling back to %.3f", name, raw, default)
        return default
    if value <= 0:
        logger.warning("non-positive %s=%r; falling back to %.3f", name, raw, default)
        return default
    return value


def get_download_speed() -> float:
    """Baseline slowdown after download; leaves room for Vietnamese TTS."""
    value = _get_positive_float_env("SEVER_DOWNLOAD_SPEED", 0.90)
    return min(1.0, max(0.5, value))


def get_subtitle_sample_cap() -> int:
    """Max OCR frames sampled per chunk when probing per-segment subtitles."""
    return _get_positive_int_env("SEVER_SUBTITLE_SAMPLE_CAP", 64)


# Stage retry budgets live here so workers/recovery never hardcode a number.
# Production can override the whole map with SEVER_STAGE_RETRY_BUDGETS='{"publish": 3, ...}'.
_DEFAULT_STAGE_RETRY_BUDGETS: dict[str, int] = {
    "download": 3,
    "watermark": 3,
    "audio_chunk": 2,
    "stt": 3,
    "translate": 3,
    "tts": 2,
    "overlay_chunk": 3,
    "final_concat": 3,
    "publish": 999,
    "job_init": 3,
    "metadata": 3,
}


# Public alias for tests/diagnostics; use get_stage_retry_budget() at runtime.
DEFAULT_STAGE_RETRY_BUDGETS = _DEFAULT_STAGE_RETRY_BUDGETS


def get_stage_retry_budget(stage: str) -> int:
    """Return same-stage retry budget; override via SEVER_STAGE_RETRY_BUDGETS JSON map."""
    default = _DEFAULT_STAGE_RETRY_BUDGETS.get(stage, 3)
    raw = _get_str_env("SEVER_STAGE_RETRY_BUDGETS", "")
    if not raw:
        return default
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            value = parsed.get(stage)
            if value is not None:
                budget = int(value)
                return budget if budget > 0 else default
    except (ValueError, TypeError, json.JSONDecodeError):
        logger.warning("invalid SEVER_STAGE_RETRY_BUDGETS=%r; using defaults", raw)
    return default


def get_recovery_item_retry_attempts() -> int:
    """Max recovery-level same-stage attempts before terminal failure."""
    return _get_positive_int_env("SEVER_RECOVERY_ITEM_RETRY_ATTEMPTS", 10)


def get_retry_attempt_ttl_seconds() -> int:
    """TTL for the Redis retry-attempt counter key."""
    return _get_positive_int_env("SEVER_RETRY_ATTEMPT_TTL_SECONDS", 86400)


def get_observer_cleanup_enabled() -> bool:
    """Allow observer output/scratch cleanup; disable for monitoring-only operation."""
    return get_bool_env("SEVER_OBSERVER_CLEANUP_ENABLED", True)


def get_observer_max_alerts() -> int:
    """Maximum number of stored pipeline alerts."""
    return _get_positive_int_env("SEVER_OBSERVER_MAX_ALERTS", 100)


def get_observer_stuck_timeout_seconds() -> float:
    """Baseline stuck-job timeout before dynamic scaling."""
    return _get_positive_float_env("SEVER_OBSERVER_STUCK_TIMEOUT_SECONDS", 3600.0)


def get_observer_alert_cooldown_seconds() -> float:
    """Minimum seconds between repeated alerts for one stuck job."""
    return _get_positive_float_env("SEVER_OBSERVER_ALERT_COOLDOWN_SECONDS", 300.0)


def get_observer_deferral_warn_threshold() -> int:
    """Deferral count above which a warn alert is emitted."""
    return _get_positive_int_env("SEVER_OBSERVER_DEFERRAL_WARN_THRESHOLD", 5)


def get_observer_deferral_critical_threshold() -> int:
    """Deferral count above which a critical alert is emitted."""
    return _get_positive_int_env("SEVER_OBSERVER_DEFERRAL_CRITICAL_THRESHOLD", 20)


def get_observer_deferral_ttl_seconds() -> int:
    """TTL for observer deferral counters."""
    return _get_positive_int_env("SEVER_OBSERVER_DEFERRAL_TTL_SECONDS", 86400)


def get_nvenc_slot_ttl_cap_seconds() -> int:
    """Upper cap for NVENC slot lease TTL."""
    return _get_positive_int_env("SEVER_NVENC_SLOT_TTL_CAP_SECONDS", 12 * 3600)


def get_nvenc_slot_min_ttl_seconds() -> int:
    """Lower bound for NVENC slot lease TTL."""
    return _get_positive_int_env("SEVER_NVENC_SLOT_MIN_TTL_SECONDS", 60)


def get_nvenc_slot_wait_seconds() -> float:
    """Initial wait for an NVENC slot before trying another GPU."""
    return _get_positive_float_env("SEVER_NVENC_SLOT_WAIT_SECONDS", 45.0)


def get_nvenc_alt_gpu_wait_seconds() -> float:
    """Wait for a slot on an alternate GPU."""
    return _get_positive_float_env("SEVER_NVENC_ALT_GPU_WAIT_SECONDS", 2.0)


def get_nvenc_final_wait_seconds() -> float:
    """Final wait for an NVENC slot when CPU fallback is disabled."""
    return _get_positive_float_env("SEVER_NVENC_FINAL_WAIT_SECONDS", 300.0)


def get_nvenc_oom_cooldown_seconds() -> int:
    """Cooldown after an NVENC OOM/session-limit error."""
    return _get_positive_int_env("SEVER_NVENC_OOM_COOLDOWN_SECONDS", 45)


def get_nvenc_oom_wait_cap_seconds() -> float:
    """Maximum time to wait for an existing OOM cooldown."""
    return _get_positive_float_env("SEVER_NVENC_OOM_WAIT_CAP_SECONDS", 60.0)


def get_nvenc_probe_timeout_seconds() -> float:
    """Timeout for the nvidia-smi probe used by the GPU picker."""
    return _get_positive_float_env("SEVER_NVENC_PROBE_TIMEOUT_SECONDS", 2.0)


def get_nvenc_vram_floor_mb(gpu_index: int) -> float:
    """Minimum free VRAM for an NVENC candidate GPU."""
    if gpu_index == 0:
        return _get_positive_float_env("SEVER_NVENC_VRAM_FLOOR_GPU0_MB", 2000.0)
    return _get_positive_float_env("SEVER_NVENC_VRAM_FLOOR_GPU1_MB", 1200.0)


def get_overlay_nvenc_wait_seconds() -> float:
    """Wait for an NVENC slot in the Telea inpaint pipeline."""
    return _get_positive_float_env("SEVER_OVERLAY_NVENC_WAIT_SECONDS", 300.0)


settings = SimpleNamespace(
    REDIS_HOST=os.getenv("REDIS_HOST", _DEFAULT_REDIS_HOST),
    REDIS_PORT=_get_positive_int_env("REDIS_PORT", _DEFAULT_REDIS_PORT),
    REDIS_PASSWORD=os.getenv("REDIS_PASSWORD"),
)

worker_settings = SimpleNamespace(
    ffmpeg=SimpleNamespace(
        binary_path=os.getenv("FFMPEG_PATH", "ffmpeg"),
        probe_path=os.getenv("FFPROBE_PATH", "ffprobe"),
    ),
    USE_DOCKER_BROWSERS=os.getenv("USE_DOCKER_BROWSERS", "false").lower() in ("true", "1", "yes"),
)

WorkerRegistry = None


def get_settings() -> SimpleNamespace:
    return settings


def get_bool_env(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    normalized = raw.strip().lower()
    if normalized in _TRUE_ENV_VALUES:
        return True
    if normalized in _FALSE_ENV_VALUES:
        return False
    logger.warning("invalid %s=%r; falling back to %s", name, raw, default)
    return default


def get_required_bool_env(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    normalized = raw.strip().lower()
    if normalized in _TRUE_ENV_VALUES:
        return True
    if normalized in _FALSE_ENV_VALUES:
        return False
    raise ValueError(f"Invalid {name}={raw!r}; expected boolean value")


def get_redis_url() -> str:
    redis_url = os.getenv("REDIS_URL")
    if redis_url is not None:
        redis_url = redis_url.strip()
    if redis_url:
        return redis_url

    host = _get_str_env("REDIS_HOST", getattr(settings, "REDIS_HOST", _DEFAULT_REDIS_HOST))
    port = _get_positive_int_env(
        "REDIS_PORT",
        int(getattr(settings, "REDIS_PORT", _DEFAULT_REDIS_PORT)),
    )
    db = _get_non_negative_int_env("REDIS_DB", _DEFAULT_REDIS_DB)
    password = os.getenv("REDIS_PASSWORD", getattr(settings, "REDIS_PASSWORD", None))
    if password is not None:
        password = password.strip()
    if password:
        return f"redis://:{password}@{host}:{port}/{db}"
    return f"redis://{host}:{port}/{db}"


def get_ffmpeg_path() -> str:
    return _get_str_env("FFMPEG_PATH", "ffmpeg")


def get_ffprobe_path() -> str:
    return _get_str_env("FFPROBE_PATH", "ffprobe")


def get_project_root() -> Path:
    return Path(__file__).resolve().parents[2]


def get_data_dir() -> Path:
    return get_project_root() / "data"


def get_cookies_dir() -> Path:
    return get_data_dir() / "cookies"


_DEFAULT_OUTPUT_DIR = "/media/reup/output2"
_DEFAULT_SPILLOVER_DIR = "/media/reup/Data_sv4/SVRV/sever_v2/output"
_DEFAULT_DISK_SPILLOVER_THRESHOLD = 0.75


def is_disk_healthy(path: Path | str | None) -> bool:
    """Return True if path exists on an active mount, is writable, and has sufficient free space."""
    if not path:
        return False
    try:
        p = Path(path)
        str_p = str(p)
        # 1. On Linux, if path is under /media/, verify it is an actual active mountpoint
        if str_p.startswith("/media/"):
            cur = p
            mounted = False
            while cur and str(cur) not in ("/", "/media", "/media/reup"):
                if os.path.ismount(str(cur)):
                    mounted = True
                    break
                cur = cur.parent
            if not mounted:
                return False

        if not p.exists():
            if str_p.startswith("/media/"):
                return False
            p.mkdir(parents=True, exist_ok=True)

        if not p.is_dir():
            return False

        # 2. Check writability with a small probe file
        probe = p / f".disk_probe_{uuid.uuid4().hex}"
        try:
            probe.write_text("probe", encoding="utf-8")
            probe.unlink(missing_ok=True)
        except (OSError, PermissionError):
            return False

        # 3. Check space: total must be > 0 and free > 1GB
        usage = shutil.disk_usage(p)
        if usage.total <= 0 or usage.free < 1024 * 1024 * 1024:
            return False

        return True
    except Exception:
        return False


def get_default_fallback_output_dir() -> Path:
    """Return the default output directory in the project root."""
    fallback = get_project_root() / "output"
    fallback.mkdir(parents=True, exist_ok=True)
    return fallback


def get_output_dir() -> Path:
    override = os.getenv("SEVER_OUTPUT_DIR", "").strip()
    if override:
        candidate = Path(override).expanduser()
        if is_disk_healthy(candidate):
            return candidate
        logger.warning("get_output_dir: SEVER_OUTPUT_DIR=%s not usable/mounted; falling back", override)

    # 1. Primary candidate
    primary = Path(_DEFAULT_OUTPUT_DIR)
    if is_disk_healthy(primary):
        return primary

    # 2. Secondary candidate (spillover drive)
    secondary = Path(_DEFAULT_SPILLOVER_DIR)
    if is_disk_healthy(secondary):
        logger.warning("get_output_dir: primary %s unavailable/unplugged; using secondary %s", primary, secondary)
        return secondary

    # 3. Old default output directory in project root
    fallback = get_default_fallback_output_dir()
    logger.warning("get_output_dir: both external output disks unavailable; falling back to default repo output %s", fallback)
    return fallback


def get_spillover_dir() -> Path:
    override = os.getenv("SEVER_SPILLOVER_DIR", "").strip()
    if override:
        candidate = Path(override).expanduser()
        if is_disk_healthy(candidate):
            return candidate

    primary = get_output_dir()
    candidate1 = Path(_DEFAULT_OUTPUT_DIR)
    candidate2 = Path(_DEFAULT_SPILLOVER_DIR)

    if primary == candidate1:
        if is_disk_healthy(candidate2):
            return candidate2
    elif primary == candidate2:
        if is_disk_healthy(candidate1):
            return candidate1

    return get_default_fallback_output_dir()


def get_disk_spillover_threshold() -> float:
    raw = os.getenv("SEVER_DISK_SPILLOVER_THRESHOLD")
    if raw is None:
        return _DEFAULT_DISK_SPILLOVER_THRESHOLD
    try:
        val = float(raw)
        if 0.0 < val <= 1.0:
            return val
    except ValueError:
        pass
    return _DEFAULT_DISK_SPILLOVER_THRESHOLD


def is_disk_full(path: Path | None = None, threshold: float | None = None) -> bool:
    target = path or get_output_dir()
    limit = threshold if threshold is not None else get_disk_spillover_threshold()
    try:
        usage = shutil.disk_usage(target)
        if usage.total <= 0:
            return True
        used_ratio = (usage.total - usage.free) / usage.total
        return used_ratio >= limit
    except OSError:
        return True


def allocate_job_output_dir(folder_name: str) -> Path:
    """Allocate an output directory for a job, spilling over to secondary disk if usage >= threshold,
    and automatically falling back to the old default output directory in the project root if
    both external disks are erroring, full, or unplugged.
    """
    primary_root = get_output_dir()
    spillover_root = get_spillover_dir()
    repo_fallback = get_default_fallback_output_dir()

    primary_target = primary_root / folder_name
    if primary_target.is_symlink() or primary_target.exists():
        return primary_target

    # 1. Primary is healthy and not full: allocate directly
    if is_disk_healthy(primary_root) and not is_disk_full(primary_root):
        try:
            primary_target.mkdir(parents=True, exist_ok=True)
            return primary_target
        except OSError as exc:
            logger.warning("allocate_job_output_dir: failed creating primary target %s (%s)", primary_target, exc)

    # 2. Primary is full (>= threshold), erroring, or failed to create.
    # Try secondary (spillover) disk
    if is_disk_healthy(spillover_root) and not is_disk_full(spillover_root) and spillover_root != primary_root:
        try:
            spillover_target = spillover_root / folder_name
            spillover_target.mkdir(parents=True, exist_ok=True)
            # If primary root is still healthy and writable, symlink primary_target -> spillover_target
            if is_disk_healthy(primary_root):
                try:
                    primary_root.mkdir(parents=True, exist_ok=True)
                    if not primary_target.is_symlink() and not primary_target.exists():
                        primary_target.symlink_to(spillover_target)
                        logger.warning(
                            "allocate_job_output_dir: primary disk >= %.0f%%; spilled over %s -> %s",
                            get_disk_spillover_threshold() * 100,
                            primary_target,
                            spillover_target,
                        )
                        return primary_target
                except (OSError, NotImplementedError):
                    pass
            return spillover_target
        except OSError as exc:
            logger.warning("allocate_job_output_dir: spillover creation failed (%s)", exc)

    # 3. Both external disks are full, erroring, or unplugged.
    # Save directly to default repo output directory
    try:
        repo_fallback.mkdir(parents=True, exist_ok=True)
        fallback_target = repo_fallback / folder_name
        fallback_target.mkdir(parents=True, exist_ok=True)
        # If primary root is still healthy, symlink from primary to fallback
        if is_disk_healthy(primary_root) and primary_root != repo_fallback:
            try:
                primary_root.mkdir(parents=True, exist_ok=True)
                if not primary_target.is_symlink() and not primary_target.exists():
                    primary_target.symlink_to(fallback_target)
                    logger.warning(
                        "allocate_job_output_dir: external disks unavailable/full; spilled over %s -> %s",
                        primary_target,
                        fallback_target,
                    )
                    return primary_target
            except (OSError, NotImplementedError):
                pass
        logger.warning(
            "allocate_job_output_dir: external disks unavailable/full; saving directly to default output %s",
            fallback_target,
        )
        return fallback_target
    except OSError as exc:
        logger.error("allocate_job_output_dir: all storage options failed (%s); forcing primary_target", exc)
        primary_target.mkdir(parents=True, exist_ok=True)
        return primary_target


def remove_job_output_dir(path: Path | str) -> None:
    """Safely remove a job output directory, handling symlinks properly."""
    p = Path(path)
    try:
        if p.is_symlink():
            target = p.resolve()
            p.unlink(missing_ok=True)
            if target.exists() and target.is_dir():
                shutil.rmtree(target, ignore_errors=True)
        elif p.exists() and p.is_dir():
            shutil.rmtree(p, ignore_errors=True)
    except OSError as exc:
        logger.warning("remove_job_output_dir: error removing %s: %s", p, exc)


def get_series_dir() -> Path:
    """Return the series output dir for full_series concat artifacts.

    Short-film full_series video is a series-level artifact (one per
    series+language), not per-episode. Keeping it under a stable
    series dir prevents the old bug where each episode's final_concat
    wrote ``{episode_output_dir}/{series}_full_series.mp4`` on different
    paths and never converged.
    """
    override = os.getenv("SEVER_SERIES_DIR", "").strip()
    if override:
        return Path(override).expanduser()
    return get_output_dir() / "_series"


def get_max_concurrent_uploads() -> int:
    """Return max concurrent uploads allowed across all channels (default 1)."""
    # ponytail: 1 browser at a time to prevent CPU/RAM starvation; upgrade to 2+ when separate worker nodes available
    val = os.getenv("SEVER_MAX_CONCURRENT_UPLOADS", "1").strip()
    try:
        return max(1, int(val))
    except (ValueError, TypeError):
        return 1


def get_sever_provider_api_key() -> str:
    return os.getenv("SEVER_PROVIDER_API_KEY", "").strip()


def get_max_concurrent_api_uploads() -> int:
    """API transfers have their own budget so a browser cannot block them."""
    try:
        return max(1, int(os.getenv("SEVER_MAX_CONCURRENT_API_UPLOADS", "1")))
    except (ValueError, TypeError):
        return 1


def get_max_concurrent_browser_uploads() -> int:
    """Preserve the legacy browser budget unless explicitly overridden."""
    try:
        return max(1, int(os.getenv("SEVER_MAX_CONCURRENT_BROWSER_UPLOADS", str(get_max_concurrent_uploads()))))
    except (ValueError, TypeError):
        return get_max_concurrent_uploads()


def get_max_active_pipeline_jobs() -> int:
    """Return max active pipeline jobs allowed concurrently (default 3)."""
    raw = os.getenv("SEVER_MAX_ACTIVE_PIPELINE_JOBS", "3").strip()
    try:
        return max(1, int(raw))
    except (ValueError, TypeError):
        return 3


def get_backpressure_chunk_threshold() -> int:
    """Return max overlay_chunk queue depth before upstream stalls (default 500)."""
    raw = os.getenv("SEVER_BACKPRESSURE_CHUNK_THRESHOLD", os.getenv("SEVER_MAX_OVERLAY_QUEUE_DEPTH", "500")).strip()
    try:
        return max(1, int(raw))
    except (ValueError, TypeError):
        return 500


def get_pipeline_job_timeout(default: int = 1800) -> int:
    """Return pipeline job timeout in seconds (default 1800)."""
    raw = os.getenv("SEVER_PIPELINE_JOB_TIMEOUT", str(default)).strip()
    try:
        return max(1, int(raw))
    except (ValueError, TypeError):
        return default


def get_models_dir() -> Path:
    return get_data_dir() / "models"


def get_tools_dir() -> Path:
    return get_data_dir() / "tools"

def get_hwaccel_mode() -> str:
    """Return SEVER_HWACCEL mode: auto|off|nvenc|qsv|vaapi (default auto)."""
    mode = os.getenv("SEVER_HWACCEL", "auto").strip().lower()
    if mode not in {"auto", "off", "nvenc", "qsv", "vaapi"}:
        logger.warning("invalid SEVER_HWACCEL=%r; falling back to auto", mode)
        return "auto"
    return mode


def get_render_gpu() -> str:
    """Return SEVER_RENDER_GPU or CUDA_VISIBLE_DEVICES setting (default 'auto')."""
    raw = os.getenv("SEVER_RENDER_GPU") or os.getenv("CUDA_VISIBLE_DEVICES", "auto")
    return raw.strip() if raw else "auto"


def get_allow_ffmpeg_cpu_fallback() -> bool:
    """Return whether FFmpeg should fallback to CPU libx264 when GPU hardware encoder fails.

    Default is False to prevent CPU starvation and 500% CPU spikes across workers.
    """
    raw = os.getenv("SEVER_ALLOW_FFMPEG_CPU_FALLBACK", "false").strip().lower()
    return raw in ("true", "1", "yes")


def get_max_nvenc_sessions() -> int:
    """Return maximum concurrent NVENC sessions allowed per GPU (env: SEVER_MAX_NVENC_SESSIONS)."""
    raw = os.getenv("SEVER_MAX_NVENC_SESSIONS", "8").strip()
    try:
        return max(1, int(raw))
    except (ValueError, TypeError):
        return 8


_SCRATCH_MIN_FREE_BYTES = 512 * 1024 * 1024
_STALE_SCRATCH_AGE_SECONDS = 3600

# Legacy RAM-disk scratch (pre-OOM-fix default). Kept only so the periodic
# cleanup can drain it; new intermediates must NOT be written here because
# /dev/shm is capped (32G on prod) and a full shm OOMs the whole box while
# _scratch_usable() flips get_scratch_dir() elsewhere, hiding the garbage.
_LEGACY_SHM_SCRATCH = Path("/dev/shm/sever_v2/tmp")


def _scratch_usable(path: Path) -> bool:
    try:
        path.mkdir(parents=True, exist_ok=True)
        if not os.access(path, os.W_OK | os.X_OK):
            return False
        return shutil.disk_usage(path).free >= _SCRATCH_MIN_FREE_BYTES
    except OSError:
        return False


def get_scratch_dir() -> Path:
    """Return the ephemeral scratch dir for intermediate media files.

    Disk-first: ``SEVER_SCRATCH_DIR`` override, else the OS temp dir (disk,
    not RAM). ``/dev/shm`` is only used when explicitly opted in via
    ``SEVER_SCRATCH_ALLOW_SHM=true`` — it capped prod at 32G and OOMed the
    box (Oct 2026: 11 stale concat/finalspeed files filled shm 100%).
    Callers must only use it for short-lived intermediates; long-lived
    artifacts stay in ``output_dir``.
    """
    override = os.getenv("SEVER_SCRATCH_DIR", "").strip()
    if override:
        candidate = Path(override).expanduser()
        if _scratch_usable(candidate):
            return candidate
        logger.warning("get_scratch_dir: SEVER_SCRATCH_DIR=%s not usable; ignoring", override)
    if get_bool_env("SEVER_SCRATCH_ALLOW_SHM", False):
        shm = _LEGACY_SHM_SCRATCH
        if _scratch_usable(shm):
            return shm
        logger.warning("get_scratch_dir: shm opt-in set but %s not usable; using disk", shm)
    fallback = Path(tempfile.gettempdir()) / "sever_v2" / "tmp"
    fallback.mkdir(parents=True, exist_ok=True)
    return fallback


def ensure_scratch_dir() -> Path:
    """Create the scratch dir and remove stale entries from previous runs."""
    scratch = get_scratch_dir()
    now = time.time()
    for entry in scratch.iterdir():
        try:
            if now - entry.stat().st_mtime > _STALE_SCRATCH_AGE_SECONDS:
                if entry.is_dir():
                    shutil.rmtree(entry, ignore_errors=True)
                else:
                    entry.unlink(missing_ok=True)
        except OSError:
            continue
    return scratch

_SCRATCH_PATTERNS = ("sever-concat-*", "sever-finalspeed-*", "sever-silence-*", "sever-tts-mix-*")
_SCRATCH_DIR_PATTERNS = ("sever-overlay-*",)


def _cleanup_scratch_dir(scratch: Path, now: float, max_age_seconds: float) -> int:
    """Remove stale files/dirs in one scratch dir; returns removed count."""
    removed = 0
    patterns = list(_SCRATCH_PATTERNS) + list(_SCRATCH_DIR_PATTERNS)
    for pattern in patterns:
        try:
            entries = list(scratch.glob(pattern))
        except OSError:
            continue
        for entry in entries:
            try:
                if now - entry.stat().st_mtime > max_age_seconds:
                    if entry.is_dir():
                        shutil.rmtree(entry, ignore_errors=True)
                    else:
                        entry.unlink(missing_ok=True)
                    removed += 1
            except OSError:
                continue
    return removed


def cleanup_stale_scratch_files(max_age_seconds: float = 7200) -> int:
    """Remove stale sever intermediate files AND overlay dirs; returns removed count.

    Always drains the legacy ``/dev/shm`` scratch too — even when it is full
    (and therefore not ``_scratch_usable``), otherwise its orphans are never
    cleaned and shm stays at 100% forever. Default TTL 2h (was 24h).
    """
    now = time.time()
    removed = 0
    seen: set[str] = set()
    candidates: list[Path] = []
    try:
        candidates.append(get_scratch_dir())
    except OSError:
        pass
    # Absolute legacy path on purpose: never resolve via get_scratch_dir(),
    # which points elsewhere exactly when shm is full.
    candidates.append(_LEGACY_SHM_SCRATCH)
    for scratch in candidates:
        key = str(scratch)
        if key in seen:
            continue
        seen.add(key)
        try:
            if not scratch.is_dir():
                continue
            removed += _cleanup_scratch_dir(scratch, now, max_age_seconds)
        except OSError:
            continue
    if removed:
        logger.info("cleanup_stale_scratch_files: removed %d stale entries", removed)
    return removed


def use_docker_browsers() -> bool:
    return get_bool_env("USE_DOCKER_BROWSERS", False)


def get_bilibili_profile_name() -> str:
    return _get_str_env("BILIBILI_PROFILE_NAME", "default")


def get_browser_headless_mode() -> bool:
    # Default to a visible browser: headless Chromium trips TikTok/Google
    # bot detection and gets stored sessions revoked (2026-10-22: all TikTok
    # profiles were logged out while their cookie backups stayed valid).
    # Set HEADLESS_MODE=true to force headless.
    return get_bool_env("HEADLESS_MODE", False)


def get_youtube_headless_mode() -> bool:
    return get_bool_env("YOUTUBE_HEADLESS_MODE", False)


def get_browser_broker_mode() -> str:
    """Profile ownership mode: "off" | "shadow" | "on".

    shadow logs what the broker would kill or heal; on enforces the lease and
    kills browsers that hold a profile without one.
    """
    raw = _get_str_env("SEVER_BROWSER_BROKER", "off").strip().lower()
    if raw not in {"off", "shadow", "on"}:
        logger.warning("invalid SEVER_BROWSER_BROKER=%r; using 'off'", raw)
        return "off"
    return raw


def get_session_refresh_enabled() -> bool:
    """Scheduled session refresh (opens a browser per profile).

    Off by default: every refresh is a fresh server-side login, which the
    platforms report to the owner as a login request. A valid on-disk cookie
    DB is trusted instead; an invalid one is surfaced as login_required.
    """
    return get_bool_env("SEVER_SESSION_REFRESH_ENABLED", False)


def get_upload_agent_enabled() -> bool:
    return get_bool_env("SEVER_UPLOAD_AGENT_ENABLED", False)


def get_stt_device() -> str:
    device = os.getenv("STT_DEVICE", "cpu").strip().lower()
    if device in _ALLOWED_STT_DEVICES or device.startswith("cuda:"):
        return device
    raise ValueError(f"Invalid STT_DEVICE={device!r}; expected 'cpu', 'cuda', or 'cuda:<id>'")


def get_render_timeout() -> int:
    return _get_positive_int_env("R1_RENDER_TIMEOUT", _DEFAULT_RENDER_TIMEOUT)


def get_apply_speed_max_timeout() -> int:
    """Ceiling for the full-file 0.9x speed re-encode.

    The generic ffmpeg ceiling (2h) is too low for 5h+ dramas: NVENC needs
    ~2h for a 5h source and ~4.5h for a 10h one, so those downloads used to
    die with FFmpegTimeoutError right after a successful BBDown fetch.
    """
    return _get_positive_int_env("SEVER_APPLY_SPEED_MAX_TIMEOUT", 43200)


def get_runtime_log_level() -> str:
    level = _get_str_env("LOG_LEVEL", "INFO").upper()
    if level not in _ALLOWED_LOG_LEVELS:
        raise ValueError(f"Invalid LOG_LEVEL={level!r}; expected one of {sorted(_ALLOWED_LOG_LEVELS)}")
    return level


def get_merge_timeout() -> int:
    return _get_positive_int_env("R2_MERGE_TIMEOUT", _DEFAULT_MERGE_TIMEOUT)


def get_overlay_chunk_workers(default: int = 4) -> int:
    if os.getenv("SEVER_OVERLAY_CHUNK_WORKERS") is None:
        return default
    raw = _get_positive_int_env("SEVER_OVERLAY_CHUNK_WORKERS", default)
    return max(1, min(raw, 8))


# --- Worker signal handling (env override for stack/supervisor mode) ---

def get_worker_signal_handlers_raw() -> str | None:
    """Read raw SEVER_WORKER_INSTALL_SIGNAL_HANDLERS value (or None if unset)."""
    return os.getenv("SEVER_WORKER_INSTALL_SIGNAL_HANDLERS")


def worker_should_install_signal_handlers() -> bool:
    """Workers install their own signal handlers unless explicitly disabled."""
    return get_bool_env("SEVER_WORKER_INSTALL_SIGNAL_HANDLERS", True)


# --- Thumbnail font ---

def get_thumbnail_font_path() -> str:
    return _get_str_env("SEVER_THUMBNAIL_FONT", "")


def get_sever_ffmpeg_path() -> str:
    return _get_str_env("SEVER_FFMPEG_PATH", "ffmpeg")


def resolve_ffmpeg_path() -> str:
    env_path = _get_str_env("SEVER_FFMPEG_PATH", "")
    if env_path:
        return env_path
    local = get_data_dir() / "tools" / "ffmpeg"
    if local.exists():
        return str(local)
    return "ffmpeg"


def resolve_ffprobe_path() -> str:
    env_path = _get_str_env("SEVER_FFPROBE_PATH", "")
    if env_path:
        return env_path
    local = get_data_dir() / "tools" / "ffprobe"
    if local.exists():
        return str(local)
    return "ffprobe"


def ensure_tools_on_path() -> None:
    _ffprobe = resolve_ffprobe_path()
    _tools_dir = str(Path(_ffprobe).resolve().parent)
    _current = os.environ.get("PATH", "")
    if _tools_dir not in _current:
        os.environ["PATH"] = f"{_tools_dir}:{_current}"


def get_sever_api_key(default: str = "") -> str:
    """Read the required API key for request authentication.

    Returns empty string (or fallback default) when SEVER_API_KEY is not set (open access for dev).
    Production deployments MUST set SEVER_API_KEY.
    """
    raw = os.getenv("SEVER_API_KEY")
    if raw is None:
        return default
    value = raw.strip().strip("'\"")
    if not value:
        return default
    return value


def get_youtube_oauth_config() -> dict[str, str]:
    """Read OAuth client settings; callback and encryption key must be explicit."""
    return {
        "client_id": _get_str_env("YOUTUBE_OAUTH_CLIENT_ID", ""),
        "client_secret": _get_str_env("YOUTUBE_OAUTH_CLIENT_SECRET", ""),
        "redirect_uri": _get_str_env("YOUTUBE_OAUTH_REDIRECT_URI", ""),
        "encryption_key": _get_str_env("YOUTUBE_OAUTH_ENCRYPTION_KEY", ""),
    }


def get_youtube_oauth_public_callback() -> str:
    """Optional registered public callback URL for desktop-to-server OAuth."""
    return _get_str_env("SEVER_YT_OAUTH_PUBLIC_CALLBACK", "")


def get_hunter_workspace() -> str:
    return os.environ.get("HUNTER_WORKSPACE") or "/home/reup/.openclaw/agents/hunter/workspace"


def get_static_frame_samples() -> int:
    return int(os.environ.get("SEVER_STATIC_FRAME_SAMPLES", "72") or 72)


def get_static_vision_config() -> tuple[str, str, str]:
    return (
        os.environ.get("SEVER_STATIC_VISION_ATTEMPTS", "").strip(),
        os.environ.get("SEVER_STATIC_VISION_API_KEY", "sk-empty"),
        os.environ.get("SEVER_STATIC_VISION_HUB_KEY", ""),
    )


def get_static_vision_enabled() -> bool:
    """Ask the local vision tier to classify slideshows from a frame montage."""
    raw = _get_str_env("SEVER_STATIC_VISION", "true").strip().lower()
    return raw in ("true", "1", "yes")


def get_skip_static_slideshow() -> bool:
    """Skip videos whose frames are static images (no motion) after download."""
    raw = _get_str_env("SEVER_SKIP_STATIC_SLIDESHOW", "true").strip().lower()
    return raw in ("true", "1", "yes")


def get_allow_tts_silent_fallback() -> bool:
    """Return whether TTS worker should generate 0.5s silent fallback audio on failure."""
    raw = os.getenv("ALLOW_TTS_SILENT_FALLBACK", "false").strip().lower()
    return raw in ("true", "1", "yes")


def get_max_escalation_count() -> int:
    """Return maximum escalation attempts allowed before terminal job failure."""
    raw = os.getenv("SEVER_MAX_ESCALATION_COUNT", "1000").strip()
    try:
        return int(raw)
    except ValueError:
        return 1000


_OMNI_TTS_DEFAULT_BASE_URL = "http://localhost:18080"


def get_omni_tts_base_url() -> str:
    """Return the fallback OmniVoice TTS base URL (env override: OMNI_TTS_BASE_URL)."""
    return os.getenv("OMNI_TTS_BASE_URL", "").strip() or _OMNI_TTS_DEFAULT_BASE_URL


def get_omni_tts_api_key() -> str:
    """Read the fallback OmniVoice TTS key from local configuration."""
    return os.getenv("OMNI_TTS_API_KEY", "").strip()


_PIPER_VOICES_DIR_DEFAULT = "/media/reup/Data_sv4/ttsoioer/models"


def get_piper_voices_dir() -> str:
    """Return the directory holding local Piper voice models (env override: PIPER_VOICES_DIR).

    Each voice resolves to ``{dir}/{name}/{name}.onnx`` or ``{dir}/{name}.onnx``.
    """
    return os.getenv("PIPER_VOICES_DIR", "").strip() or _PIPER_VOICES_DIR_DEFAULT


def get_tiktok_min_video_seconds() -> float:
    """Return the shortest render worth posting to TikTok (default 30s).

    Shorter clips are skipped for TikTok targets only; YouTube/Facebook still
    receive them. Override with SEVER_TIKTOK_MIN_VIDEO_SECONDS.
    """
    raw = _get_str_env("SEVER_TIKTOK_MIN_VIDEO_SECONDS", "30").strip()
    try:
        return max(0.0, float(raw))
    except (ValueError, TypeError):
        return 30.0


def get_tiktok_max_video_seconds() -> float:
    """Return the maximum video duration allowed for TikTok uploads.

    TikTok rejects Reels longer than 10 minutes; a render longer than this is
    skipped for that channel instead of failing the whole upload cycle.
    """
    raw = _get_str_env("SEVER_TIKTOK_MAX_VIDEO_SECONDS", "600").strip()
    try:
        return max(1.0, float(raw))
    except (ValueError, TypeError):
        return 600.0


def get_raw_audio_directory() -> Path:
    """Resolve bounded diagnostic audio storage in the config boundary."""
    return Path(os.environ.get("AUTOREUP_RAW_AUDIO_DIR") or (Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "Autoreup" / "diagnostics" / "raw-audio"))


def get_redis_job_ttl_seconds() -> int:
    """Retention for terminal job keys; nonpositive values disable expiry."""
    raw = os.getenv("SEVER_REDIS_JOB_TTL_SECONDS", "").strip()
    try:
        return int(raw) if raw else 14 * 86400
    except ValueError:
        return 14 * 86400


def get_external_upload_runtime_config() -> dict[str, str]:
    """Dedicated upload runtime configuration."""
    return {
        "queue_dir": os.getenv("SEVER_EXTERNAL_UPLOAD_QUEUE_DIR", "").strip(),
        "enabled": os.getenv("SEVER_EXTERNAL_UPLOAD_ENABLED", "false").strip().lower(),
        "api_key": get_sever_api_key().strip(),
    }
