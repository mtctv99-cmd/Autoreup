"""Static config for sever without app-layer re-exports."""

from __future__ import annotations

import logging
import os
from pathlib import Path
from types import SimpleNamespace

from sever.core.exceptions import ConfigError

logger = logging.getLogger(__name__)

_TRUE_ENV_VALUES = {"true", "1", "yes", "on"}
_FALSE_ENV_VALUES = {"false", "0", "no", "off"}

_DEFAULT_REDIS_HOST = "localhost"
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


def get_output_dir() -> Path:
    return get_project_root() / "output"


def get_models_dir() -> Path:
    return get_data_dir() / "models"


def get_tools_dir() -> Path:
    return get_data_dir() / "tools"


def use_docker_browsers() -> bool:
    return get_bool_env("USE_DOCKER_BROWSERS", False)


def get_bilibili_profile_name() -> str:
    return _get_str_env("BILIBILI_PROFILE_NAME", "default")


def get_browser_headless_mode() -> bool:
    return get_bool_env("HEADLESS_MODE", True)


def get_stt_device() -> str:
    device = os.getenv("STT_DEVICE", "cpu").strip().lower()
    if device not in _ALLOWED_STT_DEVICES:
        raise ValueError(f"Invalid STT_DEVICE={device!r}; expected one of {sorted(_ALLOWED_STT_DEVICES)}")
    return device


def get_render_timeout() -> int:
    return _get_positive_int_env("R1_RENDER_TIMEOUT", _DEFAULT_RENDER_TIMEOUT)


def get_runtime_log_level() -> str:
    level = _get_str_env("LOG_LEVEL", "INFO").upper()
    if level not in _ALLOWED_LOG_LEVELS:
        raise ValueError(f"Invalid LOG_LEVEL={level!r}; expected one of {sorted(_ALLOWED_LOG_LEVELS)}")
    return level


def get_merge_timeout() -> int:
    return _get_positive_int_env("R2_MERGE_TIMEOUT", _DEFAULT_MERGE_TIMEOUT)


# --- Worker signal handling (env override for stack/supervisor mode) ---

def get_worker_signal_handlers_raw() -> str | None:
    """Read raw SEVER_WORKER_INSTALL_SIGNAL_HANDLERS value (or None if unset)."""
    return os.getenv("SEVER_WORKER_INSTALL_SIGNAL_HANDLERS")


def worker_should_install_signal_handlers() -> bool:
    """Workers install their own signal handlers unless explicitly disabled."""
    return get_bool_env("SEVER_WORKER_INSTALL_SIGNAL_HANDLERS", True)


# --- Thumbnail font ---

def get_youtube_headless_mode() -> bool:
    return get_bool_env("YOUTUBE_HEADLESS", False)


def get_thumbnail_font_path() -> str:
    return _get_str_env("SEVER_THUMBNAIL_FONT", "")


# --- F5-TTS config ---

def get_f5_tts_root() -> str:
    return _get_str_env("SEVER_F5_TTS_ROOT", "data/tools/f5-vivoice")


def get_f5_tts_model() -> str:
    return _get_str_env("SEVER_F5_TTS_MODEL", "F5TTS_v1_Base")


def get_f5_tts_device() -> str | None:
    raw = os.getenv("SEVER_F5_TTS_DEVICE")
    return raw.strip() if raw else None


def get_f5_tts_nfe_step() -> int:
    return _get_positive_int_env("SEVER_F5_TTS_NFE_STEP", 32)


def get_f5_tts_voice() -> str:
    return _get_str_env("SEVER_F5_TTS_VOICE", "ngoc_huyen")


def get_omnivoice_root() -> str:
    return _get_str_env("SEVER_OMNIVOICE_ROOT", "data/tools/OmniVoice-Studio")


def get_omnivoice_model() -> str:
    return _get_str_env("SEVER_OMNIVOICE_MODEL", "k2-fsa/OmniVoice")


def get_omnivoice_device() -> str:
    return _get_str_env("SEVER_OMNIVOICE_DEVICE", "auto")


def get_omnivoice_timeout_seconds() -> int:
    return _get_positive_int_env("SEVER_OMNIVOICE_TIMEOUT_SECONDS", 900)


def get_omnivoice_num_step() -> int:
    return _get_positive_int_env("SEVER_OMNIVOICE_NUM_STEP", 16)


def get_omnivoice_guidance_scale() -> float:
    return _get_positive_float_env("SEVER_OMNIVOICE_GUIDANCE_SCALE", 2.0)


def get_omnivoice_speed() -> float:
    return _get_positive_float_env("SEVER_OMNIVOICE_SPEED", 1.0)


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


def get_sever_api_key() -> str:
    """Read the required API key for request authentication.

    Raises ConfigError if SEVER_API_KEY is not set at startup.
    """
    raw = os.getenv("SEVER_API_KEY")
    if raw is None:
        raise ConfigError("SEVER_API_KEY must be set at startup")
    value = raw.strip()
    if not value:
        raise ConfigError("SEVER_API_KEY must be set at startup")
    return value
