from __future__ import annotations

import logging
from typing import Any, Dict, List

from sever.services.translation_service import (
    TranslatedSegment,
    TranslationBatch,
    TranslationSegment,
    TranslationService,
)

logger = logging.getLogger(__name__)

class TranslateAdapter:
    """Adapter for translation services using dynamic shared tiers."""

    async def get_translator(self) -> TranslationService:
        """Build TranslationService using shared tier configs from Web UI."""
        from sever.adapters import get_shared_translate_tiers
        from sever.config.dynamic import _get_dynamic_redis

        tier_configs = await get_shared_translate_tiers()
        if not tier_configs:
            logger.warning("translate_adapter: no shared translation tiers configured, using Google Translate fallback")
            tier_configs = [{"provider": "google", "name": "google-fallback", "batch_size": 50}]

        return TranslationService(tier_configs=tier_configs, redis=_get_dynamic_redis())

    def to_translation_batch(
        self,
        segments: List[Dict[str, Any]],
        history: List[Dict[str, Any]],
        context: str | None = None,
        glossary: Dict[str, str] | None = None,
        neighbor_context: List[TranslationSegment] | None = None,
    ) -> TranslationBatch:
        """Convert raw Redis data into TranslationBatch."""
        
        input_segments = [
            TranslationSegment(
                index=i,
                text=seg.get("text", ""),
                start=float(seg.get("start", 0)),
                end=float(seg.get("end", 0)),
            )
            for i, seg in enumerate(segments)
        ]

        # Use last 12 segments for context
        history_segments = [
            TranslatedSegment(
                index=h.get("index", 0),
                text=h.get("text", ""),
                translated=h.get("translated", "."),
                start=float(h.get("start", 0)),
                end=float(h.get("end", 0)),
            )
            for h in history[-12:]
        ] if history else None

        return TranslationBatch(
            segments=input_segments,
            history=history_segments,
            context=context,
            glossary=dict(glossary or {}),
            neighbor_context=list(neighbor_context or []),
        )
