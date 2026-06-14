from __future__ import annotations

import asyncio
import logging
import httpx
from collections.abc import Callable
from typing import Any

from sever.services.tts_service import get_tts_service

logger = logging.getLogger(__name__)


from pathlib import Path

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
        self, text: str, voice_id: str, output_path: str, language: str = "vi"
    ) -> bool:
        provider_id, remote_voice = self._parse_voice_id(voice_id)
        base_url, api_key = await self._get_provider(provider_id)
        if not base_url:
            logger.error("remote_tts: no provider config for provider %s", provider_id)
            return False

        headers = {"Content-Type": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"

        payload: dict[str, Any] = {
            "text": text,
            "voice_id": int(remote_voice) if remote_voice.isdigit() else 2,
            "language": language or "vi",
        }

        try:
            async with httpx.AsyncClient(timeout=60.0) as client:
                # 1. Tạo Task
                response = await client.post(f"{base_url.rstrip('/')}/api/tasks/", json=payload, headers=headers)
                if response.status_code != 200:
                    logger.error(f"remote_tts: task creation failed {response.status_code}: {response.text}")
                    return False

                task_id = response.json().get("id")
                if not task_id:
                    logger.error("remote_tts: no task_id returned from server")
                    return False

                # 2. Polling chờ kết quả
                for attempt in range(60):
                    await asyncio.sleep(5)
                    status_resp = await client.get(f"{base_url.rstrip('/')}/api/tasks/{task_id}", headers=headers)
                    if status_resp.status_code != 200:
                        continue
                    
                    task_data = status_resp.json()
                    status = task_data.get("status")
                    
                    if status == "SUCCESS":
                        # 3. Tải Audio
                        audio_resp = await client.get(f"{base_url.rstrip('/')}/api/tasks/{task_id}/audio", headers=headers)
                        if audio_resp.status_code == 200:
                            with open(output_path, "wb") as f:
                                f.write(audio_resp.content)
                            return True
                    elif status == "FAILED":
                        logger.error(f"remote_tts: task failed: {task_data.get('error_message')}")
                        return False
                
                logger.error(f"remote_tts: polling timeout for task {task_id}")
                return False
        except Exception as e:
            logger.error(f"remote_tts: unexpected error: {str(e)}")
            return False

        url = f"{base_url.rstrip('/')}/api/tasks/"
        headers = {"Content-Type": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"

        payload: dict[str, Any] = {
            "text": text,
            "voice_id": int(remote_voice) if remote_voice.isdigit() else 2, # Fallback về ID 2 nếu voice_id không hợp lệ
            "language": language or "vi",
        }

        try:
            async with httpx.AsyncClient(timeout=60.0) as client:
                # 1. Tạo Task
                response = await client.post(f"{base_url}/api/tasks/", json=payload, headers=headers)
                if response.status_code != 200:
                    logger.error(f"remote_tts: task creation failed {response.status_code}: {response.text}")
                    return False

                task_id = response.json().get("id")
                if not task_id:
                    logger.error("remote_tts: no task_id returned from server")
                    return False

                # 2. Polling chờ kết quả (max 5 phút cho các đoạn text dài)
                for attempt in range(60):
                    await asyncio.sleep(5)
                    status_resp = await client.get(f"{base_url}/api/tasks/{task_id}", headers=headers)
                    if status_resp.status_code != 200:
                        continue
                    
                    task_data = status_resp.json()
                    status = task_data.get("status")
                    
                    if status == "SUCCESS":
                        # 3. Tải Audio khi hoàn thành
                        audio_resp = await client.get(f"{base_url}/api/tasks/{task_id}/audio", headers=headers)
                        if audio_resp.status_code == 200:
                            with open(output_path, "wb") as f:
                                f.write(audio_resp.content)
                            return True
                    elif status == "FAILED":
                        logger.error(f"remote_tts: task failed on server: {task_data.get('error_message')}")
                        return False
                
                logger.error(f"remote_tts: polling timeout for task {task_id}")
                return False
        except Exception as e:
            logger.error(f"remote_tts: unexpected error: {str(e)}")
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

    async def warmup_gpu(self) -> None:
        """Pre-load GPU TTS model into memory.

        Called once at worker startup so the model is ready on GPU
        before the first segment arrives.  Non-GPU workers simply skip.
        """
        pass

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
        from sever.config.runtime_settings import get_profile, get_runtime_settings

        profile = await get_profile(profile_id)
        if not profile:
            # Check settings defaults before hardcoded fallback.
            settings = await get_runtime_settings()
            defaults = settings.get("defaults") if isinstance(settings.get("defaults"), dict) else {}
            default_voice_id = (defaults.get("voice_id") or "").strip()
            if default_voice_id:
                return {"voice_id": default_voice_id, "engine": "tiktok"}
            return {"voice_id": "BV074_streaming", "engine": "tiktok"}

        tts_cfg = profile.get("tts", {})
        voice_id = (tts_cfg.get("voice_id") or "").strip()
        engine = (tts_cfg.get("engine") or "").strip()
        if not voice_id:
            # Check settings defaults when profile has no voice_id.
            settings = await get_runtime_settings()
            defaults = settings.get("defaults") if isinstance(settings.get("defaults"), dict) else {}
            default_voice_id = (defaults.get("voice_id") or "").strip()
            if default_voice_id:
                voice_id = default_voice_id
        return {
            "voice_id": voice_id or "BV074_streaming",
            "engine": engine or "tiktok",
        }

    def _engine_resolvers(self) -> dict[str, Callable[[str], tuple[Any, str]]]:
        return {
            "tiktok": self._resolve_tiktok,
            "edge": self._resolve_edge,
            "gtts": self._resolve_gtts,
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
