from __future__ import annotations

from typing import Any

from sever.adapters_audio_chunk import AudioChunkAdapter, AudioChunkResult
from sever.adapters_download import DownloadAdapter, DownloadResult
from sever.adapters_dynamic_config import DynamicConfigAdapter
from sever.adapters_merge import MergeAdapter, MergeConcatResult
from sever.adapters_metadata import MetadataAdapter, MetadataResult
from sever.adapters_qc import QCAdapter, QCResult
from sever.adapters_segment_render import SegmentRenderAdapter, SegmentRenderResult
from sever.adapters_stt import STTAdapter, STTResult
from sever.adapters_translate import TranslateAdapter
from sever.adapters_tts import TTSAdapter
from sever.adapters_video_clip import VideoClipAdapter, VideoClipResult


TEMPORARY_COMPATIBILITY_EXCEPTIONS: dict[str, dict[str, str]] = {
    "LegacyWatcherAdapter": {
        "scope": "legacy watcher backend",
        "why": "Preserves current watcher backend behavior during migration.",
        "limit": "Watcher-backend delegation only; not target long-term watcher architecture.",
    },
}

INTENDED_ADAPTER_EXPORTS: tuple[str, ...] = (
    "AudioChunkAdapter",
    "AudioChunkResult",
    "DownloadAdapter",
    "DownloadResult",
    "DynamicConfigAdapter",
    "MetadataAdapter",
    "MetadataResult",
    "MergeAdapter",
    "MergeConcatResult",
    "QCAdapter",
    "QCResult",
    "SegmentRenderAdapter",
    "SegmentRenderResult",
    "STTAdapter",
    "STTResult",
    "TranslateAdapter",
    "TTSAdapter",
    "VideoClipAdapter",
    "VideoClipResult",
    "generate_tts_audio",
    "get_render_profile_config",
    "get_shared_translate_tiers",
)

TEMPORARY_BRIDGE_EXPORTS: tuple[str, ...] = (
    "LegacyWatcherAdapter",
    "TEMPORARY_COMPATIBILITY_EXCEPTIONS",
    "build_legacy_watcher_adapter",
)


class LegacyWatcherAdapter:
    """Temporary compatibility bridge to the legacy watcher backend.

    This exists to preserve current watcher behavior during migration. It is an
    explicit exception path, not the intended long-term watcher architecture.
    """
    def __init__(self, redis: Any) -> None:
        from sever.workers.watcher.main import PlaylistWatcherWorker  # type: ignore

        worker = PlaylistWatcherWorker()
        worker.redis = redis
        self._worker = worker

    async def scan_all_sources(self, *, force: bool) -> None:
        await self._worker.scan_all_playlist_groups(force=force)

    async def scan_single_source(self, source_id: str, *, force: bool) -> bool:
        channels = self._worker.config.get("channels", [])
        target = next(
            (c for c in channels if c.get("id") == source_id or c.get("uid") == source_id),
            None,
        )
        if target is None:
            return False
        await self._worker.check_playlist_group(target, force=force)
        return True

    async def drip_feed_queues(self) -> None:
        await self._worker.process_playlist_queues()

    async def periodic_scan_for_new_videos(self) -> None:
        await self._worker.periodic_scan_for_new_videos()


_DYNAMIC_CONFIG = DynamicConfigAdapter()
_TTS = TTSAdapter()


async def get_shared_translate_tiers() -> list[dict[str, Any]]:
    return await _DYNAMIC_CONFIG.get_shared_translate_tiers()


async def get_render_profile_config(profile_id: str) -> dict[str, Any]:
    return await _DYNAMIC_CONFIG.get_render_profile_config(profile_id)


async def generate_tts_audio(*, text: str, voice_id: str, output_path: str, engine: str) -> bool:
    return await _TTS.generate_audio(
        text=text,
        voice_id=voice_id,
        output_path=output_path,
        engine=engine,
    )


async def build_legacy_watcher_adapter(redis: Any) -> LegacyWatcherAdapter:
    return LegacyWatcherAdapter(redis)


__all__ = [
    *INTENDED_ADAPTER_EXPORTS,
    *TEMPORARY_BRIDGE_EXPORTS,
]
