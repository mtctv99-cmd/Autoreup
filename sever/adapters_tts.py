from __future__ import annotations

import asyncio
import base64
import json
import logging
import subprocess
import tempfile
import threading
import httpx
from collections.abc import Callable
from typing import Any

from sever.services.tts_service import DEFAULT_REMOTE_TTS_VOICE, get_tts_service

logger = logging.getLogger(__name__)


from pathlib import Path

def _resolve_tts_model(remote_voice: str) -> str:
    if remote_voice.startswith("tiktok:") or remote_voice.startswith("piper:"):
        return remote_voice
    if remote_voice in ("BV074_streaming", "BV075_streaming", "vi_male") or "bv07" in remote_voice.lower() or "tiktok" in remote_voice.lower():
        return f"tiktok:{remote_voice}"
    return f"piper:{remote_voice}"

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

        base = base_url.rstrip("/")
        headers = {"Content-Type": "application/json"}
        if api_key:
            headers["X-API-Key"] = api_key
            headers["Authorization"] = f"Bearer {api_key}"

        payload: dict[str, Any] = {
            "text": text,
            "voice_id": remote_voice,
            "language": language or "vi",
        }

        # 1. Fast path: Direct OpenAI-compatible synchronous audio/speech endpoint
        # Returns binary audio directly in <0.5s without creating DB jobs or sleep loops
        model = _resolve_tts_model(remote_voice)

        speech_url = f"{base}/v1/audio/speech" if not base.endswith("/v1") else f"{base}/audio/speech"
        speech_payload = {
            "model": model,
            "voice": remote_voice,
            "input": text,
        }

        try:
            async with httpx.AsyncClient(timeout=45.0) as client:
                speech_resp = await client.post(speech_url, json=speech_payload, headers=headers)
                if speech_resp.status_code == 200 and len(speech_resp.content) >= 128:
                    Path(output_path).parent.mkdir(parents=True, exist_ok=True)
                    with open(output_path, "wb") as f:
                        f.write(speech_resp.content)
                    return True
        except Exception as exc:
            logger.debug("remote_tts: direct speech failed or unsupported (%s), trying fallback", exc)

        retry_count = 0
        max_retries = 3
        while retry_count < max_retries:
            try:
                async with httpx.AsyncClient(timeout=120.0) as client:
                    # OmniVoice / Gateway: POST /api/tts/generate returns job_id for polling
                    resp = await client.post(
                        f"{base}/api/tts/generate", json=payload, headers=headers
                    )

                    if resp.status_code == 404:
                        # Fallback to TTS Sever v1 API (/v1/jobs)
                        v1_payload = {
                            "text": text,
                            "voice_path": remote_voice,
                            "language": language or "vi",
                            "quality": "thuong",
                        }
                        resp = await client.post(
                            f"{base}/v1/jobs", json=v1_payload, headers=headers
                        )

                    if resp.status_code in (503, 500):
                        retry_count += 1
                        wait = 2 ** retry_count
                        logger.warning(f"remote_tts: server busy ({resp.status_code}), retrying in {wait}s...")
                        await asyncio.sleep(wait)
                        continue

                    if resp.status_code not in (200, 201, 202):
                        logger.error(f"remote_tts: job creation failed {resp.status_code}: {resp.text}")
                        return False

                    body = resp.json()
                    job_id = body.get("job_id") or body.get("ID")
                    if not job_id:
                        logger.error(f"remote_tts: no job_id in response: {body}")
                        return False

                    status_url = body.get("status_url") or body.get("StatusURL") or f"/api/tts/jobs/{job_id}"
                    audio_url = body.get("audio_url") or body.get("AudioURL") or f"/api/tts/jobs/{job_id}/audio"

                    from urllib.parse import urljoin
                    base_prefix = base.rstrip('/') + '/'
                    status_full_url = status_url if status_url.startswith(("http://", "https://")) else urljoin(base_prefix, status_url.lstrip('/'))

                    # Poll for completion
                    for attempt in range(60):
                        await asyncio.sleep(2)
                        status_resp = await client.get(
                            status_full_url, headers=headers
                        )
                        if status_resp.status_code != 200:
                            continue

                        task_data = status_resp.json()
                        status = str(task_data.get("status") or task_data.get("Status") or "").upper()

                        if status in ("SUCCESS", "COMPLETED", "DONE", "READY"):
                            task_audio_url = task_data.get("audio_url") or task_data.get("AudioURL")
                            if not task_audio_url and "ResultJSON" in task_data:
                                try:
                                    rjson = json.loads(task_data["ResultJSON"])
                                    task_audio_url = rjson.get("audio_url")
                                except Exception:
                                    pass
                            target_audio_url = task_audio_url or audio_url
                            audio_full_url = target_audio_url if target_audio_url.startswith(("http://", "https://")) else urljoin(base_prefix, target_audio_url.lstrip('/'))

                            audio_resp = await client.get(
                                audio_full_url, headers=headers
                            )
                            if audio_resp.status_code == 200:
                                with open(output_path, "wb") as f:
                                    f.write(audio_resp.content)
                                return True
                            return False
                        elif status in ("FAILED", "ERROR"):
                            logger.error(f"remote_tts: job {job_id} failed: {task_data.get('error') or task_data.get('Error') or 'unknown'}")
                            return False

                    logger.error(f"remote_tts: polling timeout for job {job_id}")
                    return False

            except httpx.HTTPError:
                retry_count += 1
                wait = 2 ** retry_count
                logger.warning(f"remote_tts: connection error, retrying in {wait}s...")
                await asyncio.sleep(wait)
        return False


    async def generate_batch(
        self,
        segments: list[tuple[str, str, str, str]],  # (text, voice_id, output_path, language)
        *,
        max_concurrency: int = 5,
    ) -> list[bool]:
        """Generate TTS audio for multiple segments.

        Tries batch endpoint POST /v1/audio/speech/batch first (in chunks of up to 25 items).
        Falls back to concurrent single-segment generation for any failed items.
        """
        if not segments:
            return []

        all_results: list[bool] = [False] * len(segments)

        # 1. Try batch endpoint if items target remote_tts
        try:
            # Group segments by provider and voice
            voice_groups: dict[tuple[int, str], list[tuple[int, tuple[str, str, str, str]]]] = {}
            for idx, seg in enumerate(segments):
                v_id = seg[1]
                pid, r_voice = self._parse_voice_id(v_id)
                voice_groups.setdefault((pid, r_voice), []).append((idx, seg))

            async with httpx.AsyncClient(timeout=120.0) as client:
                for (provider_id, remote_voice), group_items in voice_groups.items():
                    base_url, api_key = await self._get_provider(provider_id)
                    if not base_url:
                        continue
                    base = base_url.rstrip("/")
                    batch_url = f"{base}/v1/audio/speech/batch" if not base.endswith("/v1") else f"{base}/audio/speech/batch"
                    headers = {"Content-Type": "application/json"}
                    if api_key:
                        headers["X-API-Key"] = api_key
                        headers["Authorization"] = f"Bearer {api_key}"

                    model = _resolve_tts_model(remote_voice)

                    # Sub-batch in chunks of 25 to respect gateway MaxBatchSize (46)
                    for chunk_start in range(0, len(group_items), 25):
                        sub_chunk = group_items[chunk_start:chunk_start + 25]
                        inputs = [item[1][0] for item in sub_chunk]
                        payload = {
                            "model": model,
                            "voice": remote_voice,
                            "inputs": inputs,
                        }
                        try:
                            resp = await client.post(batch_url, json=payload, headers=headers)
                            if resp.status_code == 200:
                                data = resp.json()
                                items_out = data.get("results", data) if isinstance(data, dict) else data
                                if isinstance(items_out, list):
                                    for item_res in items_out:
                                        idx_in_sub = item_res.get("index")
                                        status = str(item_res.get("status", "")).lower()
                                        b64 = item_res.get("audio_base64")
                                        if (
                                            idx_in_sub is not None
                                            and idx_in_sub < len(sub_chunk)
                                            and status in ("ok", "success")
                                            and b64
                                        ):
                                            try:
                                                audio_bytes = base64.b64decode(b64.strip())
                                                if len(audio_bytes) >= 128:
                                                    orig_idx, orig_seg = sub_chunk[idx_in_sub]
                                                    out_p = orig_seg[2]
                                                    Path(out_p).parent.mkdir(parents=True, exist_ok=True)
                                                    with open(out_p, "wb") as f:
                                                        f.write(audio_bytes)
                                                    all_results[orig_idx] = True
                                            except Exception:
                                                pass
                        except Exception as exc:
                            logger.warning("remote_tts: batch request error for %s: %s", remote_voice, exc)

            if all(all_results):
                return all_results
        except Exception as exc:
            logger.warning("remote_tts: batch endpoint failed (%s), falling back to concurrent single", exc)

        # Fallback for remaining ungenerated items: concurrent individual requests
        remaining_indices = [i for i, ok in enumerate(all_results) if not ok]
        if not remaining_indices:
            return all_results

        sem = asyncio.Semaphore(max_concurrency)

        async def _one(idx: int) -> None:
            text, v_id, path, lang = segments[idx]
            async with sem:
                ok = await self.generate(text, v_id, path, language=lang)
                all_results[idx] = ok

        tasks = [_one(i) for i in remaining_indices]
        await asyncio.gather(*tasks, return_exceptions=True)
        return all_results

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
            from sever.config.static import get_omni_tts_api_key, get_omni_tts_base_url
            from sever.data.db import ProvidersDB
            provider = await asyncio.to_thread(ProvidersDB.get, provider_id)
            if provider is None:
                base_url = get_omni_tts_base_url()
                api_key = get_omni_tts_api_key()
            else:
                base_url = provider.get("base_url") or get_omni_tts_base_url()
                api_key = provider.get("api_key") or get_omni_tts_api_key()
            self._global_cache[provider_id] = (base_url, api_key)
            return (base_url, api_key)

    @classmethod
    def clear_cache(cls) -> None:
        """Clear the provider config cache (called after provider CRUD)."""
        cls._global_cache.clear()


class PiperEngine:
    """Local Piper TTS engine (``piper-tts`` package) — fast CPU inference.

    Voices are referenced as ``piper:{model_name}``; the model resolves under
    ``get_piper_voices_dir()`` as ``{name}/{name}.onnx`` or ``{name}.onnx``.
    Models stay loaded in-process across segments (no per-call reload), and
    synthesis runs in a worker thread serialized per engine so the event loop
    never blocks and the onnx session is never used concurrently.  Piper emits
    WAV, which is transcoded to the pipeline's mp3 expectation via ffmpeg.
    """

    def __init__(self) -> None:
        self._voices: dict[str, Any] = {}
        self._load_lock = threading.Lock()
        self._synth_lock = threading.Lock()

    @staticmethod
    def _parse_voice_id(voice_id: str) -> str:
        """Strip the ``piper:`` prefix to get the model name."""
        return voice_id.split(":", 1)[1] if voice_id.startswith("piper:") else voice_id

    @staticmethod
    def _resolve_model_path(name: str) -> Path:
        from sever.config.static import get_piper_voices_dir

        base = Path(get_piper_voices_dir())
        for candidate in (base / name / f"{name}.onnx", base / f"{name}.onnx"):
            if candidate.exists():
                return candidate
        raise FileNotFoundError(
            f"piper: no model for voice '{name}' in {base} "
            f"(looked for {name}/{name}.onnx and {name}.onnx)"
        )

    def _load_voice(self, name: str) -> Any:
        with self._load_lock:
            voice = self._voices.get(name)
            if voice is None:
                from piper import PiperVoice

                model_path = self._resolve_model_path(name)
                logger.info("piper: loading model %s", model_path)
                voice = PiperVoice.load(str(model_path))
                self._voices[name] = voice
            return voice

    def _synthesize_to_file(self, voice: Any, text: str, output_path: str) -> None:
        import wave

        from sever.config.static import resolve_ffmpeg_path

        with self._synth_lock:
            with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tmp:
                wav_path = tmp.name
            try:
                with wave.open(wav_path, "wb") as wav_file:
                    voice.synthesize_wav(text, wav_file)
                proc = subprocess.run(
                    [
                        resolve_ffmpeg_path(), "-y", "-v", "error",
                        "-i", wav_path,
                        "-codec:a", "libmp3lame", "-qscale:a", "4",
                        output_path,
                    ],
                    capture_output=True,
                    timeout=120,
                )
                if proc.returncode != 0:
                    raise RuntimeError(
                        f"piper: ffmpeg transcode failed: {proc.stderr.decode(errors='replace')}"
                    )
            finally:
                Path(wav_path).unlink(missing_ok=True)

    async def generate(
        self, text: str, voice_id: str, output_path: str, language: str = "vi"
    ) -> bool:
        try:
            voice = await asyncio.to_thread(self._load_voice, self._parse_voice_id(voice_id))
            await asyncio.to_thread(self._synthesize_to_file, voice, text, output_path)
            return True
        except Exception:
            logger.exception("piper: synthesis failed for voice %s", voice_id)
            return False


class TTSAdapter:
    def __init__(self, *, redis: Any | None = None) -> None:
        self._redis = redis
        self._service: Any | None = None

    def _tts_service(self) -> Any:
        """Return a per-adapter TTSService, reused across calls."""
        if self._service is None:
            self._service = get_tts_service(redis=self._redis)
        return self._service

    async def generate_audio(self, *, text: str, voice_id: str, output_path: str, engine: str, language: str | None = None) -> bool:
        generator, resolved_voice = self._resolve_generator(engine, voice_id)
        if language and engine == "remote_tts":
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

        remote_segments: list[tuple[str, str, str, str]] = []  # (text, voice_id, output_path, language)
        remote_indices: list[int] = []

        for idx, item in enumerate(items):
            text, voice_id, engine, output_path = item[0], item[1], item[2], item[3]
            lang = item[4] if len(item) > 4 else "vi"
            if engine == "remote_tts":
                remote_segments.append((text, voice_id, output_path, lang))
                remote_indices.append(idx)
            else:
                ok = await self.generate_audio(
                    text=text, voice_id=voice_id, engine=engine, output_path=output_path, language=lang,
                )
                results.append((idx, ok))

        if remote_segments:
            remote_ok = await self._tts_service()._remote_tts.generate_batch(remote_segments)
            results.extend(zip(remote_indices, remote_ok))

        results.sort(key=lambda x: x[0])
        return [ok for _, ok in results]

    async def _get_profile_tts_config(self, profile_id: str) -> dict[str, Any]:
        from sever.config.runtime_settings import (
            get_engine_for_voice,
            get_profile,
            get_render_config,
            get_runtime_settings,
        )
        from sever.data.db import BrowserProfilesDB

        # 1. Check if the profile_id is a Browser Profile (Channel) in DB
        bp = BrowserProfilesDB.get(profile_id)
        if bp:
            config = bp.get("config") or {}
            voice_id = (config.get("voice_id") or "").strip()
            render_profile_id = (config.get("render_profile_id") or "").strip()

            # If channel specifies custom voice (other than auto), use it
            if voice_id and voice_id != "auto":
                engine = await get_engine_for_voice(voice_id) or "remote_tts"
                return {"voice_id": voice_id, "engine": engine}

            # If voice is auto or empty, resolve from the channel's Render Profile
            if render_profile_id:
                return await self._get_profile_tts_config(render_profile_id)

        profile = await get_profile(profile_id)
        if not profile:
            # settings.profiles is often empty (config snapshot carries no
            # per-profile entries). Fall back to the DB render profile, which is
            # the real authority for tts.voice_id/engine on each channel.
            profile = await get_render_config(profile_id)
        if not profile:
            # Check settings defaults before hardcoded fallback.
            settings = await get_runtime_settings()
            defaults = settings.get("defaults") if isinstance(settings.get("defaults"), dict) else {}
            default_voice_id = (defaults.get("voice_id") or "").strip()
            if default_voice_id:
                return {
                    "voice_id": default_voice_id,
                    "engine": await get_engine_for_voice(default_voice_id) or "remote_tts",
                }
            return {"voice_id": DEFAULT_REMOTE_TTS_VOICE, "engine": "remote_tts"}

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
        if not engine:
            # Derive engine from the voice registry so a remote: prefix voice
            # routes to remote_tts even when the profile omits engine.
            engine = await get_engine_for_voice(voice_id) or "remote_tts"
        return {
            "voice_id": voice_id or DEFAULT_REMOTE_TTS_VOICE,
            "engine": engine or "remote_tts",
        }

    def _engine_resolvers(self) -> dict[str, Callable[[str], tuple[Any, str]]]:
        return {
            "remote_tts": self._resolve_remote_tts,
            "piper": self._resolve_piper,
        }

    def _resolve_generator(self, engine: str, voice_id: str) -> tuple[Any, str]:
        resolver = self._engine_resolvers().get(engine)
        if resolver is None:
            raise ValueError(
                f"Unknown TTS engine: {engine}. Local engines ('tiktok', 'gtts') were "
                "removed — re-point this voice at a remote: or piper: provider voice."
            )
        return resolver(voice_id)

    def _resolve_remote_tts(self, voice_id: str) -> tuple[Any, str]:
        return self._tts_service()._remote_tts, voice_id

    def _resolve_piper(self, voice_id: str) -> tuple[Any, str]:
        return self._tts_service()._piper, voice_id


async def invalidate_provider_cache() -> None:
    """Clear RemoteTTSEngine global provider cache (called after provider CRUD)."""
    RemoteTTSEngine._global_cache.clear()
