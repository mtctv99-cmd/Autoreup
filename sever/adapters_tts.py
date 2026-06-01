from __future__ import annotations

from collections.abc import Callable
from typing import Any

from sever.services.tts_service import get_tts_service


class TTSAdapter:
    def __init__(self, *, redis: Any | None = None) -> None:
        self._redis = redis
        self._service: Any | None = None

    def _tts_service(self) -> Any:
        """Return a per-adapter TTSService, reused across calls.

        ``get_tts_service(redis=...)`` builds a fresh service (and thus fresh
        engine instances) on every call. For GPU engines (omnivoice/f5) the
        model is cached on the engine instance, so creating a new service per
        segment reloads the multi-GB model every time and exhausts VRAM. The
        adapter lives for the worker's lifetime, so caching the service here
        keeps the engine model cache effective.
        """
        if self._service is None:
            self._service = get_tts_service(redis=self._redis)
        return self._service

    async def generate_audio(self, *, text: str, voice_id: str, output_path: str, engine: str, language: str | None = None) -> bool:
        generator, resolved_voice = self._resolve_generator(engine, voice_id)
        if language:
            return await generator.generate(text, resolved_voice, output_path, language=language)
        return await generator.generate(text, resolved_voice, output_path)

    async def _get_profile_tts_config(self, profile_id: str) -> dict[str, Any]:
        from sever.config.runtime_settings import get_profile

        profile = await get_profile(profile_id)
        if not profile:
            return {"voice_id": "BV074_streaming", "engine": "tiktok"}

        tts_cfg = profile.get("tts", {})
        return {
            "voice_id": tts_cfg.get("voice_id") or "BV074_streaming",
            "engine": tts_cfg.get("engine") or "tiktok",
        }

    def _engine_resolvers(self) -> dict[str, Callable[[str], tuple[Any, str]]]:
        return {
            "tiktok": self._resolve_tiktok,
            "edge": self._resolve_edge,
            "gtts": self._resolve_gtts,
            "f5": self._resolve_f5,
            "omnivoice": self._resolve_omnivoice,
        }

    def _resolve_generator(self, engine: str, voice_id: str) -> tuple[Any, str]:
        resolver = self._engine_resolvers().get(engine)
        if resolver is None:
            raise ValueError(f"Unknown TTS engine: {engine}")
        return resolver(voice_id)

    def _resolve_tiktok(self, voice_id: str) -> tuple[Any, str]:
        return self._tts_service()._tiktok, voice_id

    def _resolve_edge(self, voice_id: str) -> tuple[Any, str]:
        try:
            from workers.tts.edge_tts_worker import EdgeTTSWorker  # type: ignore
        except ImportError:
            return self._tts_service()._edge, voice_id
        return EdgeTTSWorker(), voice_id

    def _resolve_gtts(self, voice_id: str) -> tuple[Any, str]:
        language = self._gtts_language_from_voice(voice_id)
        try:
            from workers.tts.gtts_worker import GTTSWorker  # type: ignore
        except ImportError:
            return self._tts_service()._gtts, language
        return GTTSWorker(), language

    def _resolve_f5(self, voice_id: str) -> tuple[Any, str]:
        return self._tts_service()._f5, voice_id or "ngoc_huyen"

    def _resolve_omnivoice(self, voice_id: str) -> tuple[Any, str]:
        return self._tts_service()._omnivoice, voice_id

    def _gtts_language_from_voice(self, voice_id: str) -> str:
        normalized = (voice_id or "vi").lower()
        if normalized.startswith("en"):
            return "en"
        if normalized.startswith("zh") or normalized.startswith("cn"):
            return "zh-CN"
        return "vi"
