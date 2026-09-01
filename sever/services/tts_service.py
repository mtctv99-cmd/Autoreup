from __future__ import annotations

import logging
import os
import tempfile
import threading
from collections.abc import Callable
from typing import Any, Optional

from sever.config.static import (
    get_scratch_dir,
)

logger = logging.getLogger(__name__)

# ponytail: fallback voice id must exist in tts_voices with provider 'remote:*';
# if the remote provider is re-seeded, update this constant.
DEFAULT_REMOTE_TTS_VOICE = "remote:160115:ngoc_huyen"

# Local TikTok TTS engine removed (ops switched to remote provider).
# Voices still carrying the legacy 'tiktok'/'gtts' provider must be re-pointed
# at a remote: voice; TTSService.generate() logs an operator-facing error.

# --- TTSService Orchestrator --------------------------------------------------

class TTSService:
    """Orchestrates multiple TTS engines."""

    def __init__(self, *, redis: Any | None = None):
        from sever.adapters_tts import PiperEngine, RemoteTTSEngine  # lazy import to avoid circular

        self._remote_tts = RemoteTTSEngine(redis=redis)
        self._piper = PiperEngine()

    async def generate(self, text: str, voice_id: str, engine: str, output_path: str) -> bool:
        logger.info("tts_service: generating speech using engine [%s], voice [%s]", engine, voice_id)
        if engine in ("tiktok", "gtts"):
            logger.error(
                "tts_service: local TTS engines ('%s') were removed; re-point the voice "
                "'%s' at a remote: provider voice (tts_voices.provider LIKE 'remote:%%')",
                engine,
                voice_id,
            )
            return False
        resolver = self._engine_resolvers().get(engine)
        if resolver is None:
            logger.error("tts_service: unknown engine [%s]", engine)
            return False
        return await resolver(text, voice_id, output_path)

    async def generate_preview(self, text: str, voice_config: dict[str, Any]) -> bytes:
        voice_id = voice_config.get("voice_id") or DEFAULT_REMOTE_TTS_VOICE
        engine = voice_config.get("engine", "remote_tts")

        # If remote_tts, it handles generation via task polling directly in RemoteTTSEngine
        with tempfile.NamedTemporaryFile(dir=str(get_scratch_dir()), suffix=".mp3", delete=False) as tmp:
            tmp_path = tmp.name
        
        try:
            success = await self.generate(text, voice_id, engine, tmp_path)
            if not success:
                raise Exception("TTS generation failed")
            with open(tmp_path, "rb") as f:
                return f.read()
        finally:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)


    def _engine_resolvers(self) -> dict[str, Callable[[str, str, str], Any]]:
        return {
            "remote_tts": self._remote_tts.generate,
            "piper": self._piper.generate,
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
