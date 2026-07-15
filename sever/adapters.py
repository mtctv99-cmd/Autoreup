from __future__ import annotations

from typing import Any

from sever.adapters_audio_chunk import AudioChunkAdapter, AudioChunkResult
from sever.adapters_download import DownloadAdapter, DownloadResult
from sever.adapters_metadata import MetadataAdapter, MetadataResult
from sever.adapters_stt import STTAdapter, STTResult
from sever.adapters_translate import TranslateAdapter
from sever.adapters_tts import TTSAdapter
from sever.config.dynamic import get_shared_tier_configs
from sever.config.runtime_settings import get_render_profile


TEMPORARY_COMPATIBILITY_EXCEPTIONS: dict[str, dict[str, str]] = {}

INTENDED_ADAPTER_EXPORTS: tuple[str, ...] = (
    "AudioChunkAdapter",
    "AudioChunkResult",
    "DownloadAdapter",
    "DownloadResult",
    "MetadataAdapter",
    "MetadataResult",
    "STTAdapter",
    "STTResult",
    "TranslateAdapter",
    "TTSAdapter",
    "generate_tts_audio",
    "get_render_profile_config",
    "get_shared_translate_tiers",
)

TEMPORARY_BRIDGE_EXPORTS: tuple[str, ...] = (
    "TEMPORARY_COMPATIBILITY_EXCEPTIONS",
)


_TTS = TTSAdapter()


async def get_shared_translate_tiers() -> list[dict[str, Any]]:
    return await get_shared_tier_configs()


async def get_render_profile_config(profile_id: str) -> dict[str, Any]:
    return await get_render_profile(profile_id)


async def generate_tts_audio(*, text: str, voice_id: str, output_path: str, engine: str) -> bool:
    return await _TTS.generate_audio(
        text=text,
        voice_id=voice_id,
        output_path=output_path,
        engine=engine,
    )


__all__ = [
    *INTENDED_ADAPTER_EXPORTS,
    *TEMPORARY_BRIDGE_EXPORTS,
]
