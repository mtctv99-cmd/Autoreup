from __future__ import annotations

import asyncio
import base64
import logging
import random
import threading
from dataclasses import dataclass
from pathlib import Path
from collections.abc import Callable
from typing import Any, Optional

import aiohttp
from sever.data.db import TikTokAccountDB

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
        return f"{self.LEASE_KEY_PREFIX}{session_id}"

    def cooldown_key(self, session_id: str) -> str:
        return f"{self.COOLDOWN_KEY_PREFIX}{session_id}"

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

    API_ENDPOINTS = [
        "https://api16-normal-c-useast1a.tiktokv.com/media/api/text/speech/invoke/",
        "https://api16-normal-useast5.us.tiktokv.com/media/api/text/speech/invoke/",
        "https://api16-normal-v6.tiktokv.com/media/api/text/speech/invoke/",
        "https://api22-core-c-alisg.tiktokv.com/media/api/text/speech/invoke/",
    ]

    def __init__(self, *, redis: Any | None = None) -> None:
        self._session_pool = TikTokSessionPool(redis=redis)

    async def generate(self, text: str, voice_id: str, output_path: str) -> bool:
        session_ids = self._session_ids()
        if not session_ids:
            logger.warning("tiktok_tts: no alive sessions in pool; using guest request")

        voice_candidates = [voice_id, "BV074_streaming", "BV075_streaming", "en_us_001"]
        max_attempts = max(len(session_ids), 3)

        attempt = 0
        while attempt < max_attempts:
            lease = await self._session_pool.acquire(session_ids)
            if lease is None:
                logger.warning("tiktok_tts: no available session lease; waiting before retry")
                await asyncio.sleep(1)
                continue

            current_voice = voice_candidates[attempt % len(voice_candidates)]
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

    def _session_ids(self) -> list[str]:
        sessions = TikTokAccountDB.list(group_name="tts_pool")
        alive_sessions = [s for s in sessions if s["status"] == "alive"]
        session_ids = []
        for session in alive_sessions:
            session_id = session["data"].get("sessionid") or session["data"].get("session_id")
            if session_id:
                session_ids.append(session_id)
        return list(dict.fromkeys(session_ids))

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

class F5TTSEngine:
    async def generate(self, text: str, voice_id: str, output_path: str) -> bool:
        raise RuntimeError("f5_tts_not_implemented")

# --- TTSService Orchestrator --------------------------------------------------

class TTSService:
    """Orchestrates multiple TTS engines."""

    def __init__(self, *, redis: Any | None = None):
        self._tiktok = TikTokTTSEngine(redis=redis)
        self._edge = EdgeTTSEngine()
        self._gtts = GTTSEngine()
        self._f5 = F5TTSEngine()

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
        }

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
