"""Feature flags for sever pipeline.

Reads configuration from environment variables. All flags are boolean.
Falsy env values: "false", "0", "no" (case-insensitive) → False.
Everything else (including unset) → default value.
"""

from __future__ import annotations

from sever.config.static import get_bool_env


def _parse_bool(env_var: str, default: bool) -> bool:
    """Read an env var and convert to bool."""
    return get_bool_env(env_var, default)


class FeatureFlags:
    """DEPRECATED: Runtime feature flags read from environment variables.

    All WORKFLOW_* env vars are unused in production code. Kept only for
    backward compatibility in tests. Remove once test coverage for the
    underlying _parse_bool / get_bool_env authority is ported elsewhere.
    """

    @property
    def use_event_pipeline(self) -> bool:
        """WORKFLOW_USE_EVENT_PIPELINE — default True."""
        return _parse_bool("WORKFLOW_USE_EVENT_PIPELINE", default=True)

    @property
    def use_recovery_worker(self) -> bool:
        """WORKFLOW_USE_RECOVERY_WORKER — default True."""
        return _parse_bool("WORKFLOW_USE_RECOVERY_WORKER", default=True)

    @property
    def use_startup_resume(self) -> bool:
        """WORKFLOW_USE_STARTUP_RESUME — default True."""
        return _parse_bool("WORKFLOW_USE_STARTUP_RESUME", default=True)

    @property
    def strict_state_enum(self) -> bool:
        """WORKFLOW_STRICT_STATE_ENUM — default False."""
        return _parse_bool("WORKFLOW_STRICT_STATE_ENUM", default=False)


# Module-level singleton
flags = FeatureFlags()
