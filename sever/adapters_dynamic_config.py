from __future__ import annotations

from typing import Any


class DynamicConfigAdapter:
    """Intended adapter for runtime-owned dynamic config reads.

    This is part of the target architecture as a narrow read bridge into
    configuration authority. It should stay read-only and must not grow into a
    second config authority or policy layer.
    """

    async def get_shared_translate_tiers(self) -> list[dict[str, Any]]:
        from sever.config.dynamic import get_shared_tier_configs

        return await get_shared_tier_configs()

    async def get_render_profile_config(self, profile_id: str) -> dict[str, Any]:
        from sever.config.dynamic import get_render_config

        return await get_render_config(profile_id)
