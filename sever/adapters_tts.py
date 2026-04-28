from __future__ import annotations

from collections.abc import Callable
from typing import Any

from sever.services.tts_service import get_tts_service


class TTSAdapter:
    def __init__(self, *, redis: Any | None = None) -> None:
        self._redis = redis

    async def generate_audio(self, *, text: str, voice_id: str, output_path: str, engine: str) -> bool:
        generator, resolved_voice = self._resolve_generator(engine, voice_id)
        return await generator.generate(text, resolved_voice, output_path)

    async def _get_profile_tts_config(self, profile_id: str) -> dict[str, Any]:
        from sever.config.runtime_settings import get_profile

        profile = await get_profile(profile_id)
        if not profile:
            return {"voice_id": "vi-VN-NamMinhNeural", "engine": "edge"}

        tts_cfg = profile.get("tts", {})
        return {
            "voice_id": tts_cfg.get("voice_id") or "vi-VN-NamMinhNeural",
            "engine": tts_cfg.get("engine") or "edge",
        }

    def _engine_resolvers(self) -> dict[str, Callable[[str], tuple[Any, str]]]:
        return {
            "tiktok": self._resolve_tiktok,
            "edge": self._resolve_edge,
            "gtts": self._resolve_gtts,
            "f5": self._resolve_f5,
        }

    def _resolve_generator(self, engine: str, voice_id: str) -> tuple[Any, str]:
        resolver = self._engine_resolvers().get(engine)
        if resolver is None:
            raise ValueError(f"Unknown TTS engine: {engine}")
        return resolver(voice_id)

    def _resolve_tiktok(self, voice_id: str) -> tuple[Any, str]:
        return get_tts_service(redis=self._redis)._tiktok, voice_id

    def _resolve_edge(self, voice_id: str) -> tuple[Any, str]:
        try:
            from workers.tts.edge_tts_worker import EdgeTTSWorker  # type: ignore
        except ImportError:
            return get_tts_service()._edge, voice_id
        return EdgeTTSWorker(), voice_id

    def _resolve_gtts(self, voice_id: str) -> tuple[Any, str]:
        language = self._gtts_language_from_voice(voice_id)
        try:
            from workers.tts.gtts_worker import GTTSWorker  # type: ignore
        except ImportError:
            return get_tts_service()._gtts, language
        return GTTSWorker(), language

    def _resolve_f5(self, voice_id: str) -> tuple[Any, str]:
        try:
            from workers.tts.f5_tts_vietnamese import F5TTSVietnamese  # type: ignore
        except ImportError as exc:
            raise RuntimeError(f"F5-TTS not available for voice '{voice_id}'") from exc
        return F5TTSVietnamese(voice_id), voice_id

    def _gtts_language_from_voice(self, voice_id: str) -> str:
        normalized = (voice_id or "vi").lower()
        if normalized.startswith("en"):
            return "en"
        if normalized.startswith("zh") or normalized.startswith("cn"):
            return "zh-CN"
        return "vi"
