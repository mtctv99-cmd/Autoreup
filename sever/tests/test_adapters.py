from __future__ import annotations

import asyncio
from pathlib import Path
from types import ModuleType
from typing import Callable
import sys

import pytest

from sever.adapters import (
    AudioChunkAdapter,
    DownloadAdapter,
    DynamicConfigAdapter,
    INTENDED_ADAPTER_EXPORTS,
    LegacyWatcherAdapter,
    QCAdapter,
    TEMPORARY_BRIDGE_EXPORTS,
    VideoClipAdapter,
    SegmentRenderAdapter,
    STTAdapter,
    TEMPORARY_COMPATIBILITY_EXCEPTIONS,
    MetadataAdapter,
    MergeAdapter,
    MergeConcatResult,
    TTSAdapter,
    TranslateAdapter,
)
from sever.workers.publish_bridge import (
    PublishBridgeAdapter,
    TEMPORARY_COMPATIBILITY_EXCEPTIONS as PUBLISH_TEMPORARY_COMPATIBILITY_EXCEPTIONS,
)


def _public_methods(cls: type) -> set[str]:
    return {
        name
        for name, value in cls.__dict__.items()
        if callable(value) and not name.startswith("_")
    }


def _worker_source(relative_path: str) -> str:
    root = Path(__file__).resolve().parents[1]
    return (root / relative_path).read_text()


def test_dynamic_config_adapter_public_surface_stays_read_only() -> None:
    assert _public_methods(DynamicConfigAdapter) == {
        "get_render_profile_config",
        "get_shared_translate_tiers",
    }


def test_dynamic_config_adapter_lives_in_focused_module() -> None:
    assert DynamicConfigAdapter.__module__ == "sever.adapters_dynamic_config"


def test_adapters_module_only_exposes_intended_adapters_plus_legacy_watcher_bridge() -> None:
    assert _public_methods(LegacyWatcherAdapter) == {
        "drip_feed_queues",
        "periodic_scan_for_new_videos",
        "scan_all_sources",
        "scan_single_source",
    }


def test_publish_bridge_module_public_surface_stays_narrow() -> None:
    assert _public_methods(PublishBridgeAdapter) == {
        "create_publish_manifest",
        "get_upload_target",
        "write_publish_manifest",
    }


@pytest.mark.asyncio
async def test_publish_bridge_resolves_upload_target_from_runtime_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    from sever.workers import publish_bridge

    async def fake_runtime_settings() -> dict:
        return {
            "publish": {
                "channels": {
                    "yt-main": {
                        "enabled": True,
                        "platform": "youtube",
                        "channel_name": "YouTube Main",
                        "profile_path": "/profiles/youtube-main",
                        "upload_window": {"start": "19:00", "end": "23:00", "timezone": "Asia/Ho_Chi_Minh"},
                    },
                    "disabled": {"enabled": False, "platform": "youtube"},
                }
            }
        }

    monkeypatch.setattr(publish_bridge, "get_runtime_settings", fake_runtime_settings)

    assert publish_bridge.get_upload_target("yt-main") == {
        "enabled": True,
        "platform": "youtube",
        "channel_name": "YouTube Main",
        "profile_path": "/profiles/youtube-main",
        "upload_window": {"start": "19:00", "end": "23:00", "timezone": "Asia/Ho_Chi_Minh"},
    }
    assert publish_bridge.get_upload_target("disabled") is None
    assert publish_bridge.get_upload_target("missing") is None


def test_publish_bridge_module_temporary_exception_stays_explicit_and_narrow() -> None:
    assert PUBLISH_TEMPORARY_COMPATIBILITY_EXCEPTIONS == {
        "PublishBridgeAdapter": {
            "scope": "legacy/external publish infrastructure",
            "why": "Preserves current manifest + upload-target integration during migration.",
            "limit": "Boundary translation only; no publish policy or config authority.",
        },
    }


def test_publish_bridge_module_exports_stay_narrow() -> None:
    assert tuple(PublishBridgeAdapter.__module__ for _ in [0]) == (
        "sever.workers.publish_bridge",
    )
    assert set(getattr(__import__("sever.workers.publish_bridge", fromlist=["__all__"]), "__all__")) == {
        "PublishBridgeAdapter",
        "TEMPORARY_COMPATIBILITY_EXCEPTIONS",
        "create_publish_manifest",
        "get_upload_target",
        "write_publish_manifest",
    }


def test_metadata_adapter_public_surface_stays_single_purpose() -> None:
    assert _public_methods(MetadataAdapter) == {"prepare_metadata"}


def test_metadata_adapter_lives_in_focused_module() -> None:
    assert MetadataAdapter.__module__ == "sever.adapters_metadata"


def test_qc_adapter_public_surface_stays_single_purpose() -> None:
    assert _public_methods(QCAdapter) == {"evaluate_audio"}


def test_qc_adapter_lives_in_focused_module() -> None:
    assert QCAdapter.__module__ == "sever.adapters_qc"


def test_merge_adapter_public_surface_stays_single_purpose() -> None:
    assert _public_methods(MergeAdapter) == {"final_video_path", "merge_videos"}


def test_merge_adapter_lives_in_focused_module() -> None:
    assert MergeAdapter.__module__ == "sever.adapters_merge"


def test_video_clip_adapter_public_surface_stays_single_purpose() -> None:
    assert _public_methods(VideoClipAdapter) == {"create_clips"}


def test_video_clip_adapter_lives_in_focused_module() -> None:
    assert VideoClipAdapter.__module__ == "sever.adapters_video_clip"


def test_segment_render_adapter_public_surface_stays_single_purpose() -> None:
    assert _public_methods(SegmentRenderAdapter) == {"render_segment"}


def test_segment_render_adapter_lives_in_focused_module() -> None:
    assert SegmentRenderAdapter.__module__ == "sever.adapters_segment_render"


def test_stt_adapter_public_surface_stays_single_purpose() -> None:
    assert _public_methods(STTAdapter) == {"transcribe_chunk"}


def test_stt_adapter_lives_in_focused_module() -> None:
    assert STTAdapter.__module__ == "sever.adapters_stt"


def test_translate_adapter_public_surface_stays_single_purpose() -> None:
    assert _public_methods(TranslateAdapter) == {"get_translator", "to_translation_batch"}


def test_translate_adapter_lives_in_focused_module() -> None:
    assert TranslateAdapter.__module__ == "sever.adapters_translate"


def test_tts_adapter_public_surface_stays_single_purpose() -> None:
    assert _public_methods(TTSAdapter) == {"generate_audio"}


def test_tts_adapter_lives_in_focused_module() -> None:
    assert TTSAdapter.__module__ == "sever.adapters_tts"


def test_audio_chunk_adapter_lives_in_focused_module() -> None:
    assert AudioChunkAdapter.__module__ == "sever.adapters_audio_chunk"


def test_download_adapter_lives_in_focused_module() -> None:
    assert DownloadAdapter.__module__ == "sever.adapters_download"


def test_adapters_module_temporary_compatibility_exceptions_stay_explicit_and_narrow() -> None:
    assert TEMPORARY_COMPATIBILITY_EXCEPTIONS == {
        "LegacyWatcherAdapter": {
            "scope": "legacy watcher backend",
            "why": "Preserves current watcher backend behavior during migration.",
            "limit": "Watcher-backend delegation only; not target long-term watcher architecture.",
        },
    }


def test_adapter_exports_stay_partitioned_by_intended_vs_temporary_surface() -> None:
    assert INTENDED_ADAPTER_EXPORTS == (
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
    assert TEMPORARY_BRIDGE_EXPORTS == (
        "LegacyWatcherAdapter",
        "TEMPORARY_COMPATIBILITY_EXCEPTIONS",
        "build_legacy_watcher_adapter",
    )



def test_merge_adapter_escapes_single_quotes_in_concat_list(monkeypatch, tmp_path) -> None:
    captured: dict[str, str] = {}

    class _Process:
        returncode = 0

        async def communicate(self):
            return b"", b""

    async def _create_subprocess_exec(*args, **kwargs):
        list_file = args[args.index("-i") + 1]
        captured["concat_list"] = Path(list_file).read_text()
        Path(args[-1]).write_bytes(b"merged")
        return _Process()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _create_subprocess_exec)

    input_path = tmp_path / "clip's.mp4"
    output_path = tmp_path / "out.mp4"
    input_path.write_bytes(b"clip")

    result = asyncio.run(
        MergeAdapter().merge_videos([str(input_path), str(input_path)], str(output_path), timeout=1)
    )

    assert result == MergeConcatResult(video_path=str(output_path))
    assert captured["concat_list"] == (
        f"file '{str(input_path).replace(chr(39), chr(39) + chr(92) + chr(39) + chr(39))}'\n"
        f"file '{str(input_path).replace(chr(39), chr(39) + chr(92) + chr(39) + chr(39))}'\n"
    )


def test_temporary_bridge_entrypoints_stay_confined_to_publish_bridge_and_watcher_paths() -> None:
    publish_source = _worker_source("workers/publish_worker.py")
    publish_bridge_source = _worker_source("workers/publish_bridge.py")
    watcher_source = _worker_source("workers/watcher_worker.py")
    translate_source = _worker_source("workers/translate_worker.py")
    render_source = _worker_source("workers/segment_render_worker.py")
    tts_source = _worker_source("workers/tts_worker.py")
    adapters_source = _worker_source("adapters.py")

    assert "from sever.workers.publish_bridge import" in publish_source
    assert "create_publish_manifest" in publish_bridge_source
    assert "get_upload_target" in publish_bridge_source
    assert "write_publish_manifest" in publish_bridge_source
    assert "build_legacy_watcher_adapter" in watcher_source
    assert "create_publish_manifest" not in adapters_source
    assert "get_upload_target" not in adapters_source
    assert "write_publish_manifest" not in adapters_source

    other_sources = (translate_source, render_source, tts_source)
    for temporary_export in (
        "build_legacy_watcher_adapter",
        "create_publish_manifest",
        "get_upload_target",
        "write_publish_manifest",
    ):
        assert all(temporary_export not in source for source in other_sources)


@pytest.mark.parametrize(
    ("cls", "forbidden_terms"),
    [
        (DynamicConfigAdapter, {"set", "update", "write", "delete", "retry", "reconcile"}),
        (PublishBridgeAdapter, {"retry", "reconcile", "policy", "config", "settings"}),
        (LegacyWatcherAdapter, {"retry", "reconcile", "policy", "config", "settings"}),
        (TTSAdapter, {"retry", "reconcile", "policy", "config", "settings"}),
    ],
)
def test_adapter_public_surfaces_do_not_gain_policy_or_authority_methods(
    cls: type,
    forbidden_terms: set[str],
) -> None:
    for method_name in _public_methods(cls):
        assert all(term not in method_name for term in forbidden_terms)


class _AsyncGenerator:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, str]] = []

    async def generate(self, text: str, voice_or_lang: str, output_path: str) -> bool:
        self.calls.append((text, voice_or_lang, output_path))
        return True


@pytest.mark.asyncio
async def test_tts_adapter_gtts_maps_voice_to_language() -> None:
    adapter = TTSAdapter()
    generator = _AsyncGenerator()
    module = ModuleType("workers.tts.gtts_worker")
    module.GTTSWorker = lambda: generator  # type: ignore[attr-defined]
    original = sys.modules.get("workers.tts.gtts_worker")
    sys.modules["workers.tts.gtts_worker"] = module

    try:
        result = await adapter.generate_audio(
            text="xin chao",
            voice_id="vi_female_1",
            output_path="/tmp/out.mp3",
            engine="gtts",
        )
    finally:
        if original is None:
            sys.modules.pop("workers.tts.gtts_worker", None)
        else:
            sys.modules["workers.tts.gtts_worker"] = original

    assert result is True
    assert generator.calls == [("xin chao", "vi", "/tmp/out.mp3")]


@pytest.mark.asyncio
async def test_tts_adapter_edge_passes_voice_id_through() -> None:
    adapter = TTSAdapter()
    generator = _AsyncGenerator()
    module = ModuleType("workers.tts.edge_tts_worker")
    module.EdgeTTSWorker = lambda: generator  # type: ignore[attr-defined]
    original = sys.modules.get("workers.tts.edge_tts_worker")
    sys.modules["workers.tts.edge_tts_worker"] = module

    try:
        result = await adapter.generate_audio(
            text="hello",
            voice_id="en-US-AriaNeural",
            output_path="/tmp/out.mp3",
            engine="edge",
        )
    finally:
        if original is None:
            sys.modules.pop("workers.tts.edge_tts_worker", None)
        else:
            sys.modules["workers.tts.edge_tts_worker"] = original

    assert result is True
    assert generator.calls == [("hello", "en-US-AriaNeural", "/tmp/out.mp3")]


def test_tts_adapter_resolver_table_stays_explicit_and_narrow() -> None:
    adapter = TTSAdapter()
    resolvers = adapter._engine_resolvers()

    assert set(resolvers) == {"tiktok", "edge", "gtts", "f5"}
    assert all(isinstance(resolve, Callable) for resolve in resolvers.values())


def test_download_adapter_playlist_flag_table_stays_explicit_and_narrow() -> None:
    adapter = DownloadAdapter()

    assert adapter._playlist_flags() == {
        "video": "--no-playlist",
        "short_film": "--no-playlist",
        "playlist": "--yes-playlist",
    }


def test_tts_adapter_unknown_engine_raises_value_error() -> None:
    adapter = TTSAdapter()

    with pytest.raises(ValueError, match="Unknown TTS engine"):
        adapter._resolve_generator("unknown", "voice-1")


def test_tts_adapter_f5_missing_dependency_raises_runtime_error(monkeypatch) -> None:
    adapter = TTSAdapter()

    original_import = __import__

    def fake_import(name, globals=None, locals=None, fromlist=(), level=0):
        if name == "workers.tts.f5_tts_vietnamese":
            raise ImportError("missing f5")
        return original_import(name, globals, locals, fromlist, level)

    monkeypatch.setattr("builtins.__import__", fake_import)

    with pytest.raises(RuntimeError, match="F5-TTS not available for voice 'voice-1'"):
        adapter._resolve_generator("f5", "voice-1")
