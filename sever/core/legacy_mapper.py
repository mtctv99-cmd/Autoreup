"""Legacy state compatibility mapper for sever pipeline.

Maps old state string values from the previous system to the new enum values.
Logs a warning whenever a legacy value is encountered so migration progress
can be tracked.
"""

from __future__ import annotations

import logging

logger = logging.getLogger(__name__)

LEGACY_STATE_MAP: dict[str, str] = {
    "processing": "running",
    "BUSY": "running",              # stage context; worker context → "busy"
    "DONE": "done",
    "PASSED": "done",
    "FAILED": "failed",
    "pending_retry": "retry_scheduled",
    "STT_DONE": "done",             # context: stt_state
    "VIDEO_CLIPS_DONE": "done",     # context: video_clip_state
    "downloaded": "done",
    "preparing": "running",
    "queued": "pending",
    "cancelled": "cancelled",
    "interrupted": "interrupted",
}

LEGACY_VALUES: set[str] = set(LEGACY_STATE_MAP.keys())


def map_legacy_state(value: str, context: str = "") -> str:
    """Return the canonical state string for *value*.

    If *value* is a known legacy string, log a warning and return the mapped
    canonical value. Otherwise return *value* unchanged.

    Args:
        value: The state string to inspect.
        context: Optional context hint (e.g. field name) for the log message.
    """
    if value in LEGACY_STATE_MAP:
        ctx_hint = f" (context: {context})" if context else ""
        logger.warning(
            "Legacy state value %r encountered%s — mapped to %r. "
            "Please migrate to the new enum values.",
            value, ctx_hint, LEGACY_STATE_MAP[value],
        )
        return LEGACY_STATE_MAP[value]
    return value


def validate_no_legacy_write(value: str) -> None:
    """Raise ValueError if *value* is a legacy state and strict mode is active.

    Args:
        value: The state string about to be written to Redis.

    Raises:
        ValueError: If strict mode is enabled and *value* is a legacy string.
    """
    from sever.core.feature_flags import flags  # noqa: PLC0415

    if flags.strict_state_enum and value in LEGACY_VALUES:
        raise ValueError(
            f"Legacy state value {value!r} is not allowed when WORKFLOW_STRICT_STATE_ENUM=True"
        )
