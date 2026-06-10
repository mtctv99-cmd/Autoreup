from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from typing import Any

from sever.services.tts_service import get_tts_service

logger = logging.getLogger(__name__)


class RemoteTTSEngine:
    """Connect to any OpenAI-compatible TTS server via URL + API key.

    Supports both single-segment and batch generation.  The ``provider_id``
    column in ``tts_voices`` links each voice to its provider row (which holds
    ``base_url`` and ``api_key``).  Provider voice-ids are formatted as
    ``remote:{provider_id}:{voice_name}`` so resolvers can route back.

    Batch mode: ``generate_batch()`` accepts a list of text/voice/output_path
    tuples and fans out parallel HTTP requests, reducing connection overhead
    for large jobs.
    """

    _global_cache: dict[int, tuple[str, str]] = {}
    _global_cache_lock = asyncio.Lock()

    def __init__(self, *, redis: Any | None = None) -> None:
        self._redis = redis

    async def generate(
        self, text: str, voice_id: str, output_path: str, language: str | None = None,
    ) -> bool:
        """Generate TTS audio for a single text segment via remote HTTP API."""
        provider_id, remote_voice = self._parse_voice_id(voice_id)
        base_url, api_key = await self._get_provider(provider_id)
        if not base_url:
            logger.error("remote_tts: no base_url for provider %s", provider_id)
            return False

        url = f"{base_url.rstrip('/')}/v1/audio/speech"
        headers = {"Content-Type": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"

        payload: dict[str, Any] = {
            "model": "tts-1",
            "input": text,
            "voice": remote_voice,
            "response_format": "mp3",
        }

        try:
            async with aiohttp.ClientSession() as session:
                async with session.post(url, json=payload, headers=headers, timeout=60) as resp:
                    if resp.status != 200:
                        body = await resp.text()
                        logger.error(
                            "remote_tts: HTTP %d for voice %s: %s",
                            resp.status, voice_id, body,
                        )
                        return False
                    with open(output_path, "wb") as f:
                        f.write(await resp.read())
                    return Path(output_path).exists()
        except Exception as e:
            logger.error("remote_tts: request failed for voice %s: %s", voice_id, e)
            return False

    async def generate_batch(
        self,
        segments: list[tuple[str, str, str]],  # (text, voice_id, output_path)
        *,
        max_concurrency: int = 5,
    ) -> list[bool]:
        """Generate TTS audio for multiple segments concurrently.

        Args:
            segments: List of ``(text, voice_id, output_path)`` tuples.
            max_concurrency: Max parallel HTTP requests.

        Returns:
            List of booleans, one per segment, in the same order.
        """
        sem = asyncio.Semaphore(max_concurrency)

        async def _one(text: str, voice_id: str, output_path: str) -> bool:
            async with sem:
                return await self.generate(text, voice_id, output_path)

        tasks = [_one(text, v_id, path) for text, v_id, path in segments]
        return await asyncio.gather(*tasks, return_exceptions=True)

    def _parse_voice_id(self, voice_id: str) -> tuple[int, str]:
        """Extract provider_id and remote voice name from ``remote:{provider_id}:{voice_name}``."""
        if not voice_id or not voice_id.startswith("remote:"):
            # Direct API fallback: voice_id IS the remote voice name, provider=1
            return 1, voice_id
        parts = voice_id.split(":", 2)
        if len(parts) >= 3:
            return int(parts[1]), parts[2]
        return 1, voice_id

    async def _get_provider(self, provider_id: int) -> tuple[str, str]:
        """Return ``(base_url, api_key)`` for *provider_id*."""
        async with self._global_cache_lock:
            if provider_id in self._global_cache:
                return self._global_cache[provider_id]
            from sever.data.db import ProvidersDB
            provider = await asyncio.to_thread(ProvidersDB.get, provider_id)
            if provider is None:
                return ("", "")
            base_url = provider.get("base_url") or ""
            api_key = provider.get("api_key") or ""
            self._global_cache[provider_id] = (base_url, api_key)
            return (base_url, api_key)

    @classmethod
    def clear_cache(cls) -> None:
        """Clear the provider config cache (called after provider CRUD)."""
        cls._global_cache.clear()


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

    async def generate_batch(
        self,
        *,
        items: list[tuple[str, str, str, str]],  # (text, voice_id, engine, output_path)
    ) -> list[bool]:
        """Generate TTS audio for multiple items, batching by engine type.

        This enables downstream workers to collect multiple segments and send
        them to batch-capable engines (``remote_tts``) in parallel, while
        single-segment engines fall through to individual calls.
        """
        results: list[bool] = []
        from sever.services.tts_service import TTSService

        remote_segments: list[tuple[str, str, str]] = []  # (text, voice_id, output_path)
        remote_indices: list[int] = []

        for idx, (text, voice_id, engine, output_path) in enumerate(items):
            if engine == "remote_tts":
                remote_segments.append((text, voice_id, output_path))
                remote_indices.append(idx)
            else:
                ok = await self.generate_audio(
                    text=text, voice_id=voice_id, engine=engine, output_path=output_path,
                )
                results.append((idx, ok))

        if remote_segments:
            remote_ok = await self._tts_service()._remote_tts.generate_batch(remote_segments)
            results.extend(zip(remote_indices, remote_ok))

        results.sort(key=lambda x: x[0])
        return [ok for _, ok in results]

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
            "omnivoice": self._resolve_omnivoice,
            "remote_tts": self._resolve_remote_tts,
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

    def _resolve_omnivoice(self, voice_id: str) -> tuple[Any, str]:
        return self._tts_service()._omnivoice, voice_id

    def _resolve_remote_tts(self, voice_id: str) -> tuple[Any, str]:
        return self._tts_service()._remote_tts, voice_id

    def _gtts_language_from_voice(self, voice_id: str) -> str:
        normalized = (voice_id or "vi").lower()
        if normalized.startswith("en"):
            return "en"
        if normalized.startswith("zh") or normalized.startswith("cn"):
            return "zh-CN"
        return "vi"


async def invalidate_provider_cache() -> None:
    """Clear RemoteTTSEngine global provider cache (called after provider CRUD)."""
    RemoteTTSEngine._global_cache.clear()
