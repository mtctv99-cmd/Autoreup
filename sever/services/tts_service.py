from __future__ import annotations

import asyncio
import base64
import hashlib
import logging
import os
import random
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from collections.abc import Callable
from typing import Any, Optional

from sever.config.static import (
    get_f5_tts_device,
    get_f5_tts_model,
    get_f5_tts_nfe_step,
    get_f5_tts_root,
    get_f5_tts_voice,
    get_omnivoice_device,
    get_omnivoice_guidance_scale,
    get_omnivoice_model,
    get_omnivoice_num_step,
    get_omnivoice_root,
    get_omnivoice_speed,
    get_project_root,
    resolve_ffmpeg_path,
)

import aiohttp
from sever.data.db import BrowserProfilesDB, TikTokAccountDB
from sever.services.browser_profile_sessions import (
    browser_profile_devtools_port,
    read_tiktok_session_from_browser_profile,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class TikTokSessionLease:
    session_id: str
    token: str


class TikTokSessionPool:
    COUNTER_KEY = "tts:tiktok:session_rr_counter"
    LEASE_KEY_PREFIX = "tts:tiktok:session_lease:"
    COOLDOWN_KEY_PREFIX = "tts:tiktok:session_cooldown:"

    def __init__(self, *, redis: Any | None, lease_ttl_seconds: int = 30, cooldown_seconds: int = 300) -> None:
        self._redis = redis
        self._lease_ttl_seconds = lease_ttl_seconds
        self._cooldown_seconds = cooldown_seconds
        self._local_counter = 0

    def lease_key(self, session_id: str) -> str:
        return f"{self.LEASE_KEY_PREFIX}{self._session_key_id(session_id)}"

    def cooldown_key(self, session_id: str) -> str:
        return f"{self.COOLDOWN_KEY_PREFIX}{self._session_key_id(session_id)}"

    def _session_key_id(self, session_id: str) -> str:
        return hashlib.sha256(session_id.encode("utf-8")).hexdigest()

    async def acquire(self, session_ids: list[str]) -> TikTokSessionLease | None:
        candidates = [session_id for session_id in session_ids if session_id]
        if not candidates:
            return TikTokSessionLease(session_id="", token="guest")

        start_index = await self._next_start_index(len(candidates))
        for offset in range(len(candidates)):
            session_id = candidates[(start_index + offset) % len(candidates)]
            if await self._is_cooled_down(session_id):
                continue
            lease = await self._try_lease(session_id)
            if lease is not None:
                return lease
        return None

    async def release(self, lease: TikTokSessionLease) -> None:
        if not lease.session_id or self._redis is None:
            return
        try:
            current_token = await self._redis.get(self.lease_key(lease.session_id))
            if self._decode(current_token) == lease.token:
                await self._redis.delete(self.lease_key(lease.session_id))
        except Exception:
            logger.warning("tiktok_tts: failed to release session lease", exc_info=True)

    async def cooldown(self, lease: TikTokSessionLease) -> None:
        if not lease.session_id or self._redis is None:
            return
        try:
            await self._redis.set(
                self.cooldown_key(lease.session_id),
                "1",
                ex=self._cooldown_seconds,
            )
        except Exception:
            logger.warning("tiktok_tts: failed to set session cooldown", exc_info=True)

    async def _next_start_index(self, size: int) -> int:
        if self._redis is None:
            index = self._local_counter
            self._local_counter += 1
            return index % size
        try:
            counter = await self._redis.incr(self.COUNTER_KEY)
            return (int(counter) - 1) % size
        except Exception:
            logger.warning("tiktok_tts: global round-robin failed; using local counter", exc_info=True)
            index = self._local_counter
            self._local_counter += 1
            return index % size

    async def _is_cooled_down(self, session_id: str) -> bool:
        if self._redis is None:
            return False
        try:
            return await self._redis.get(self.cooldown_key(session_id)) is not None
        except Exception:
            logger.warning("tiktok_tts: cooldown check failed", exc_info=True)
            return False

    async def _try_lease(self, session_id: str) -> TikTokSessionLease | None:
        token = str(random.getrandbits(64))
        if self._redis is None:
            return TikTokSessionLease(session_id=session_id, token=token)
        try:
            acquired = await self._redis.set(
                self.lease_key(session_id),
                token,
                ex=self._lease_ttl_seconds,
                nx=True,
            )
        except Exception:
            logger.warning("tiktok_tts: session lease failed", exc_info=True)
            return None
        if not acquired:
            return None
        return TikTokSessionLease(session_id=session_id, token=token)

    def _decode(self, value: Any) -> str | None:
        if value is None:
            return None
        if isinstance(value, bytes):
            return value.decode()
        return str(value)


# --- TikTok TTS Engine --------------------------------------------------------

class TikTokRateLimitedError(RuntimeError):
    pass


class TikTokTTSEngine:
    """TikTok TTS engine with request-level session leasing and retry logic."""

    MAX_TEXT_CHARS = 700
    MAX_TEXT_BYTES = 300
    API_ENDPOINTS = [
        "https://api16-normal-c-useast1a.tiktokv.com/media/api/text/speech/invoke/",
        "https://api16-normal-useast5.us.tiktokv.com/media/api/text/speech/invoke/",
        "https://api16-normal-v6.tiktokv.com/media/api/text/speech/invoke/",
        "https://api22-core-c-alisg.tiktokv.com/media/api/text/speech/invoke/",
    ]

    def __init__(self, *, redis: Any | None = None) -> None:
        self._session_pool = TikTokSessionPool(redis=redis)

    async def generate(self, text: str, voice_id: str, output_path: str) -> bool:
        parts = self._split_text(text)
        if len(parts) == 1:
            return await self._generate_part(parts[0], voice_id, output_path)

        temp_paths = [str(Path(tempfile.gettempdir()) / f"sever-tts-{uuid.uuid4().hex}.mp3") for _ in parts]
        try:
            for part, temp_path in zip(parts, temp_paths):
                if not await self._generate_part(part, voice_id, temp_path):
                    return False
            with open(output_path, "wb") as out_file:
                for temp_path in temp_paths:
                    out_file.write(Path(temp_path).read_bytes())
            return Path(output_path).exists()
        finally:
            for temp_path in temp_paths:
                path = Path(temp_path)
                if path.exists():
                    path.unlink()

    async def _generate_part(self, text: str, voice_id: str, output_path: str) -> bool:
        session_ids = self._session_ids()
        if not session_ids:
            logger.warning("tiktok_tts: no alive sessions in pool; using guest request")

        max_attempts = max(len(session_ids), 3)

        attempt = 0
        while attempt < max_attempts:
            lease = await self._session_pool.acquire(session_ids)
            if lease is None:
                logger.warning("tiktok_tts: no available session lease; waiting before retry")
                await asyncio.sleep(1)
                continue

            current_voice = voice_id
            endpoint = self.API_ENDPOINTS[attempt % len(self.API_ENDPOINTS)]
            session_label = lease.session_id[:8] if lease.session_id else "guest"
            logger.info(
                "tiktok_tts: attempt %d/%d using voice %s and session %s...",
                attempt + 1,
                max_attempts,
                current_voice,
                session_label,
            )

            try:
                success = await self._run_request(text, current_voice, lease.session_id, endpoint, output_path)
                if success:
                    return True
            except TikTokRateLimitedError:
                await self._session_pool.cooldown(lease)
                logger.warning("tiktok_tts: session %s cooled down for rate limit", session_label)
            finally:
                await self._session_pool.release(lease)

            attempt += 1
            await asyncio.sleep(0.5)

        return False

    def _split_text(self, text: str) -> list[str]:
        words = text.split()
        if not words:
            return [text]
        parts: list[str] = []
        current = ""
        for word in words:
            candidate = f"{current} {word}".strip()
            if self._within_text_limit(candidate):
                current = candidate
                continue
            if current:
                parts.append(current)
                current = ""
            if self._within_text_limit(word):
                current = word
            else:
                parts.extend(self._split_oversized_token(word))
        if current:
            parts.append(current)
        return parts

    def _split_oversized_token(self, text: str) -> list[str]:
        parts: list[str] = []
        current = ""
        for char in text:
            candidate = f"{current}{char}"
            if self._within_text_limit(candidate):
                current = candidate
                continue
            if current:
                parts.append(current)
            current = char
        if current:
            parts.append(current)
        return parts

    def _within_text_limit(self, text: str) -> bool:
        return len(text) <= self.MAX_TEXT_CHARS and len(text.encode("utf-8")) <= self.MAX_TEXT_BYTES

    def _session_ids(self) -> list[str]:
        sessions = TikTokAccountDB.list(group_name="tts_pool")
        alive_sessions = [s for s in sessions if s["status"] == "alive"]
        session_ids = []
        for session in alive_sessions:
            data = dict(session.get("data") or {})
            session_id = data.get("sessionid") or data.get("session_id")
            if not session_id:
                session_id = self._sync_browser_profile_session(session, data)
            if session_id:
                session_ids.append(session_id)
        return list(dict.fromkeys(session_ids))

    def _sync_browser_profile_session(self, session: dict[str, Any], data: dict[str, Any]) -> str | None:
        profile_id = data.get("browser_profile_id")
        if not profile_id:
            return None
        profile = BrowserProfilesDB.get(str(profile_id))
        if profile is None:
            return None
        config = profile.get("config") if isinstance(profile.get("config"), dict) else {}
        profile_path = config.get("profile_path") or config.get("path")
        if not profile_path:
            return None
        session_id = read_tiktok_session_from_browser_profile(
            str(profile_path),
            devtools_port=browser_profile_devtools_port(str(profile_id)),
        )
        if not session_id:
            return None
        updated = dict(data)
        updated["sessionid"] = session_id
        TikTokAccountDB.update_data(int(session["id"]), updated)
        return session_id

    async def _run_request(self, text: str, voice_id: str, session_id: str, endpoint: str, output_path: str) -> bool:
        headers = {
            "User-Agent": "com.zhiliaoapp.musically/2022600030 (Linux; U; Android 10; en_US; SM-G981B; Build/QP1A.190711.020;tt-ok/3.12.13.1)",
            "Cookie": f"sessionid={session_id}" if session_id else "",
            "Accept-Encoding": "identity",
            "Content-Type": "application/x-www-form-urlencoded",
        }
        params = {
            "text_speaker": voice_id,
            "req_text": text,
            "speaker_map_type": 0,
            "aid": 1233
        }
        
        try:
            async with aiohttp.ClientSession() as session:
                async with session.post(endpoint, headers=headers, data=params, timeout=15) as resp:
                    if resp.status == 200:
                        data = await resp.json()
                        if data.get("message") == "success" or data.get("status_msg") == "success":
                            v_str = data.get("data", {}).get("v_str")
                            if v_str:
                                audio_data = base64.b64decode(v_str)
                                with open(output_path, "wb") as f:
                                    f.write(audio_data)
                                return True
                        
                        error_msg = data.get("message") or data.get("status_msg")
                        logger.warning("tiktok_tts: API error: %s", error_msg)
                        if self._is_rate_limit_error(error_msg, resp.status):
                            raise TikTokRateLimitedError(str(error_msg or resp.status))

                    else:
                        if resp.status == 429:
                            raise TikTokRateLimitedError("http_429")
                        logger.warning("tiktok_tts: HTTP error %d", resp.status)
        except TikTokRateLimitedError:
            raise
        except Exception as e:
            logger.error("tiktok_tts: connection error: %s", e)

        return False

    def _is_rate_limit_error(self, error_msg: Any, status: int) -> bool:
        normalized = str(error_msg or "").lower()
        return status == 429 or "rate limit" in normalized or "too many" in normalized or "blocked" in normalized

# --- Edge TTS Engine ----------------------------------------------------------

class EdgeTTSEngine:
    """Edge TTS engine using edge-tts library."""
    
    async def generate(self, text: str, voice_id: str, output_path: str) -> bool:
        import edge_tts
        
        if not voice_id.startswith(("vi-", "en-")):
            voice_id = "vi-VN-NamMinhNeural"
            
        try:
            await asyncio.sleep(random.uniform(0.5, 1.5))
            
            communicate = edge_tts.Communicate(text, voice_id)
            await communicate.save(output_path)
            return Path(output_path).exists()
        except Exception as e:
            logger.error("edge_tts: error: %s", e)
            return False

# --- gTTS Engine --------------------------------------------------------------

class GTTSEngine:
    async def generate(self, text: str, voice_id: str, output_path: str) -> bool:
        language = self._language_from_voice(voice_id)
        return await self._generate_audio(text, language, output_path)

    async def _generate_audio(self, text: str, language: str, output_path: str) -> bool:
        from gtts import gTTS

        tts = gTTS(text=text, lang=language)
        tts.save(output_path)
        return Path(output_path).exists()

    def _language_from_voice(self, voice_id: str) -> str:
        normalized = (voice_id or "vi").lower()
        if normalized.startswith("en"):
            return "en"
        if normalized.startswith("zh") or normalized.startswith("cn"):
            return "zh-CN"
        return "vi"

# --- F5 TTS Engine ------------------------------------------------------------

def _import_f5_tts_class() -> Any:
    from f5_tts.api import F5TTS

    return F5TTS


class F5TTSEngine:
    LOCK_KEY = "tts:f5:gpu_lock"
    LOCK_TTL_SECONDS = 900

    def __init__(self, *, redis: Any | None = None) -> None:
        self._redis = redis
        self._model: Any | None = None
        self._local_lock = asyncio.Lock()

    async def generate(self, text: str, voice_id: str, output_path: str) -> bool:
        async with self._local_lock:
            token = await self._acquire_redis_lock()
            try:
                wav_path = await asyncio.to_thread(self._generate_sync, text, voice_id or "ngoc_huyen")
                try:
                    return await self._convert_wav_to_output(wav_path, Path(output_path))
                finally:
                    wav_path.unlink(missing_ok=True)
            finally:
                if token is not None:
                    await self._release_redis_lock(token)

    def _generate_sync(self, text: str, voice_id: str) -> Path:
        paths = self._resolve_paths(voice_id)
        model = self._get_model(paths)
        with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as temp_file:
            wav_path = Path(temp_file.name)
        try:
            model.infer(
                ref_file=str(paths["ref_wav"]),
                ref_text=paths["ref_txt"].read_text(encoding="utf-8").strip(),
                gen_text=text,
                file_wave=str(wav_path),
                seed=None,
                nfe_step=get_f5_tts_nfe_step(),
                remove_silence=False,
            )
            return wav_path
        except BaseException:
            wav_path.unlink(missing_ok=True)
            raise

    @staticmethod
    async def _convert_wav_to_output(wav_path: Path, output_path: Path) -> None:
        from sever.config.static import resolve_ffmpeg_path
        ffmpeg = resolve_ffmpeg_path()
        proc = await asyncio.create_subprocess_exec(
            ffmpeg,
            "-y", "-i", str(wav_path),
            "-codec:a", "libmp3lame",
            "-q:a", "2",
            str(output_path),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=300)
        except (TimeoutError, asyncio.TimeoutError):
            logger.warning("f5_tts: ffmpeg conversion timed out after 300s, killing process")
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            await proc.wait()
            raise
        if proc.returncode != 0:
            raise subprocess.CalledProcessError(proc.returncode, ffmpeg, output=stdout, stderr=stderr)

    def _get_model(self, paths: dict[str, Path]) -> Any:
        if self._model is not None:
            return self._model
        try:
            f5_tts_class = _import_f5_tts_class()
        except ModuleNotFoundError as exc:
            raise RuntimeError(
                "F5-TTS dependency is not installed. Install f5-tts, torch, torchaudio, and vocos in the backend environment."
            ) from exc
        self._model = f5_tts_class(
            model=get_f5_tts_model(),
            ckpt_file=str(paths["ckpt"]),
            vocab_file=str(paths["vocab"]),
            vocoder_local_path=str(paths["vocos"]),
            device=get_f5_tts_device(),
        )
        return self._model

    def _resolve_paths(self, voice_id: str) -> dict[str, Path]:
        root = Path(get_f5_tts_root())
        voice = get_f5_tts_voice() or voice_id or "ngoc_huyen"
        paths = {
            "ckpt": root / "model" / "model_last.pt",
            "vocab": root / "model" / "vocab.txt",
            "vocos": root / "vocos-mel-24khz",
            "ref_wav": root / "f5_voice_refs" / voice / "ref.wav",
            "ref_txt": root / "f5_voice_refs" / voice / "ref.txt",
        }
        missing = [str(path) for path in paths.values() if not path.exists()]
        if missing:
            raise RuntimeError(f"F5-TTS assets missing: {', '.join(missing)}")
        return paths

    async def _acquire_redis_lock(self) -> str | None:
        if self._redis is None:
            return None
        token = uuid.uuid4().hex
        deadline = time.monotonic() + 30.0
        delay = 0.1
        while time.monotonic() < deadline:
            acquired = await self._redis.set(self.LOCK_KEY, token, nx=True, ex=self.LOCK_TTL_SECONDS)
            if acquired:
                return token
            await asyncio.sleep(delay)
            delay = min(delay * 2, 2.0)
        logger.warning("f5_tts: failed to acquire GPU lock within 30s timeout")
        return None

    async def _release_redis_lock(self, token: str) -> None:
        if self._redis is None:
            return
        current = await self._redis.get(self.LOCK_KEY)
        if isinstance(current, bytes):
            current = current.decode()
        if current == token:
            await self._redis.delete(self.LOCK_KEY)

# --- TTSService Orchestrator --------------------------------------------------

class TTSService:
    """Orchestrates multiple TTS engines."""

    def __init__(self, *, redis: Any | None = None):
        self._tiktok = TikTokTTSEngine(redis=redis)
        self._edge = EdgeTTSEngine()
        self._gtts = GTTSEngine()
        self._f5 = F5TTSEngine(redis=redis)
        self._omnivoice = OmniVoiceTTSEngine(redis=redis)

    async def generate(self, text: str, voice_id: str, engine: str, output_path: str) -> bool:
        logger.info("tts_service: generating speech using engine [%s], voice [%s]", engine, voice_id)
        resolver = self._engine_resolvers().get(engine)
        if resolver is None:
            logger.error("tts_service: unknown engine [%s]", engine)
            return False
        return await resolver(text, voice_id, output_path)

    def _engine_resolvers(self) -> dict[str, Callable[[str, str, str], Any]]:
        return {
            "tiktok": self._tiktok.generate,
            "edge": self._edge.generate,
            "gtts": self._gtts.generate,
            "f5": self._f5.generate,
            "omnivoice": self._omnivoice.generate,
        }


class OmniVoiceTTSEngine:
    """OmniVoice Studio zero-shot voice cloning engine (persistent mode)."""

    LOCK_KEY = "tts:omnivoice:gpu_lock"
    LOCK_TTL_SECONDS = 900

    def __init__(self, *, redis: Any | None = None) -> None:
        self._redis = redis
        self._local_lock = asyncio.Lock()
        self._model: Any | None = None
        self._model_key: tuple[str, str, str] | None = None

    async def generate(self, text: str, voice_id: str, output_path: str, language: str | None = None) -> bool:
        async with self._local_lock:
            token = await self._acquire_redis_lock()
            try:
                return await self._generate_locked(text, voice_id, output_path, language=language)
            finally:
                if token is not None:
                    await self._release_redis_lock(token)

    async def _generate_locked(self, text: str, voice_id: str, output_path: str, language: str | None = None) -> bool:
        root = Path(get_omnivoice_root()).resolve()
        ref_dir = root / "voice_refs" / voice_id
        ref_audio = ref_dir / "ref.wav"
        ref_text = ref_dir / "ref.txt"
        if not root.exists():
            raise RuntimeError(f"OmniVoice Studio root not found: {root}")
        if not ref_audio.exists():
            raise RuntimeError(f"OmniVoice reference audio missing: {ref_audio}")
        if not ref_text.exists():
            raise RuntimeError(f"OmniVoice reference text missing: {ref_text}")

        try:
            tmp_wav = await asyncio.to_thread(
                self._generate_infer_sync,
                text,
                language,
                ref_audio,
                ref_text,
            )
            tmp_wav_path = Path(output_path).with_suffix(".omnivoice.wav")
            tmp_wav_path.parent.mkdir(parents=True, exist_ok=True)
            tmp_wav_path.write_bytes(tmp_wav)
            try:
                await F5TTSEngine._convert_wav_to_output(tmp_wav_path, Path(output_path))
                return Path(output_path).exists()
            finally:
                tmp_wav_path.unlink(missing_ok=True)
        except ModuleNotFoundError as exc:
            if exc.name in {"omnivoice", "torchaudio", "torch", "soundfile"}:
                raise RuntimeError(
                    f"OmniVoice dependency missing: {exc.name}. Install OmniVoice runtime dependencies in backend environment."
                ) from exc
            raise

    def _generate_infer_sync(
        self,
        text: str,
        language: str | None,
        ref_audio: Path,
        ref_text: Path,
    ) -> bytes:
        import soundfile as sf
        import torch
        from omnivoice.models.omnivoice import OmniVoice

        start = time.perf_counter()
        model = self._get_model(OmniVoice, torch)
        load_done = time.perf_counter()
        audios = model.generate(
            text=text,
            language=language,
            ref_audio=str(ref_audio),
            ref_text=ref_text.read_text(encoding="utf-8").strip(),
            num_step=get_omnivoice_num_step(),
            guidance_scale=get_omnivoice_guidance_scale(),
            speed=get_omnivoice_speed(),
            denoise=True,
            postprocess_output=True,
        )
        infer_done = time.perf_counter()
        audio = audios[0].detach().cpu()
        if audio.ndim == 2:
            audio = audio.squeeze(0)

        with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tmp:
            tmp_wav_path = Path(tmp.name)
        try:
            sf.write(str(tmp_wav_path), audio.numpy(), int(model.sampling_rate))
            convert_done = time.perf_counter()
            logger.info(
                "omnivoice: inference in %.2fs (load/cache %.2fs, infer %.2fs, write %.2fs)",
                convert_done - start,
                load_done - start,
                infer_done - load_done,
                convert_done - infer_done,
            )
            return tmp_wav_path.read_bytes()
        finally:
            tmp_wav_path.unlink(missing_ok=True)

    def _get_model(self, omnivoice_class: Any, torch_module: Any) -> Any:
        device = self._resolve_device(torch_module)
        model_name = get_omnivoice_model()
        model_key = (model_name, device, "float16")
        if self._model is not None and self._model_key == model_key:
            return self._model
        logger.info("omnivoice: loading model %s on %s", model_name, device)
        self._model = omnivoice_class.from_pretrained(model_name, device_map=device, dtype=torch_module.float16)
        self._model_key = model_key
        return self._model

    def _resolve_device(self, torch_module: Any) -> str:
        device = get_omnivoice_device().strip().lower()
        if device and device != "auto":
            return device
        if torch_module.cuda.is_available():
            return "cuda"
        if torch_module.backends.mps.is_available():
            return "mps"
        return "cpu"

    async def _acquire_redis_lock(self) -> str | None:
        if self._redis is None:
            return None
        token = uuid.uuid4().hex
        deadline = time.monotonic() + 30.0
        delay = 0.1
        while time.monotonic() < deadline:
            acquired = await self._redis.set(self.LOCK_KEY, token, nx=True, ex=self.LOCK_TTL_SECONDS)
            if acquired:
                return token
            await asyncio.sleep(delay)
            delay = min(delay * 2, 2.0)
        logger.warning("omnivoice: failed to acquire GPU lock within 30s timeout")
        return None

    async def _release_redis_lock(self, token: str) -> None:
        if self._redis is None:
            return
        current = await self._redis.get(self.LOCK_KEY)
        if isinstance(current, bytes):
            current = current.decode()
        if current == token:
            await self._redis.delete(self.LOCK_KEY)

# Singleton
_TTS_SERVICE: Optional[TTSService] = None
_TTS_LOCK = threading.Lock()

def get_tts_service(*, redis: Any | None = None) -> TTSService:
    global _TTS_SERVICE
    if redis is not None:
        return TTSService(redis=redis)
    if _TTS_SERVICE is None:
        with _TTS_LOCK:
            if _TTS_SERVICE is None:
                _TTS_SERVICE = TTSService()
    return _TTS_SERVICE
