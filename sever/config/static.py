"""Static config for sever without app-layer re-exports."""

from __future__ import annotations

import logging
import os
from pathlib import Path
from types import SimpleNamespace

logger = logging.getLogger(__name__)

_TRUE_ENV_VALUES = {"true", "1", "yes", "on"}
_FALSE_ENV_VALUES = {"false", "0", "no", "off"}

_DEFAULT_REDIS_HOST = "localhost"
_DEFAULT_REDIS_PORT = 6379
_DEFAULT_RENDER_TIMEOUT = 600
_DEFAULT_MERGE_TIMEOUT = 1800
_ALLOWED_STT_DEVICES = {"auto", "cpu", "cuda"}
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
    password = os.getenv("REDIS_PASSWORD", getattr(settings, "REDIS_PASSWORD", None))
    if password is not None:
        password = password.strip()
    if password:
        return f"redis://:{password}@{host}:{port}"
    return f"redis://{host}:{port}"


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
    device = os.getenv("STT_DEVICE", "auto").strip().lower()
    if device not in _ALLOWED_STT_DEVICES:
        raise ValueError(f"Invalid STT_DEVICE={device!r}; expected one of {sorted(_ALLOWED_STT_DEVICES)}")
    if device == "auto":
        try:
            import torch  # type: ignore
            return "cuda" if torch.cuda.is_available() else "cpu"
        except ImportError:
            return "cpu"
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
