from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from types import ModuleType
from typing import Callable
import sys

import pytest

from sever.adapters import (
    AudioChunkAdapter,
    DownloadAdapter,
    INTENDED_ADAPTER_EXPORTS,
    TEMPORARY_BRIDGE_EXPORTS,
    STTAdapter,
    TEMPORARY_COMPATIBILITY_EXCEPTIONS,
    MetadataAdapter,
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


def test_adapters_module_has_no_legacy_watcher_bridge() -> None:
    import sever.adapters as adapters

    assert not hasattr(adapters, "LegacyWatcherAdapter")
    assert not hasattr(adapters, "build_legacy_watcher_adapter")


def test_publish_bridge_module_public_surface_stays_narrow() -> None:
    assert _public_methods(PublishBridgeAdapter) == {
        "create_publish_manifest",
        "get_upload_target",
        "write_publish_manifest",
    }


@pytest.mark.asyncio
async def test_publish_bridge_resolves_upload_target_from_browser_upload_profile(monkeypatch: pytest.MonkeyPatch) -> None:
    from sever.data.db import BrowserProfilesDB
    from sever.workers import publish_bridge
    monkeypatch.setattr(
        BrowserProfilesDB,
        "get",
        staticmethod(
            lambda profile_id: {
                "id": profile_id,
                "name": "TikTok Main",
                "platform": "tiktok",
                "type": "upload",
                "config": {
                    "profile_path": "data/browser_profiles/tiktok-main",
                    "privacy": "public",
                    "upload_window": {"mode": "weekly", "times": ["10:00"], "max_per_day": 2},
                    "tiktok_mode": "browser",
                },
            }
        ),
    )

    assert await publish_bridge.get_upload_target("tiktok-main") == {
        "enabled": True,
        "platform": "tiktok",
        "channel_name": "TikTok Main",
        "profile_path": "data/browser_profiles/tiktok-main",
        "upload_window": {
            "mode": "weekly",
            "days": ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"],
            "times": ["10:00"],
            "max_per_day": 2,
            "timezone": "Asia/Ho_Chi_Minh",
        },
        "privacy": "public",
        "tiktok_mode": "browser",
        "facebook_mode": "placeholder",
        "browser_profile_id": "tiktok-main",
        "language": "vi",
        "notes": "",
        "tags": [],
    }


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



def test_stt_adapter_public_surface_stays_single_purpose() -> None:
    assert _public_methods(STTAdapter) == {"transcribe_chunk"}


def test_stt_adapter_lives_in_focused_module() -> None:
    assert STTAdapter.__module__ == "sever.adapters_stt"


def test_translate_adapter_public_surface_stays_single_purpose() -> None:
    assert _public_methods(TranslateAdapter) == {"get_translator", "to_translation_batch"}


def test_translate_adapter_lives_in_focused_module() -> None:
    assert TranslateAdapter.__module__ == "sever.adapters_translate"


def test_tts_adapter_public_surface_stays_single_purpose() -> None:
    assert _public_methods(TTSAdapter) == {"generate_audio", "generate_batch"}


def test_tts_adapter_lives_in_focused_module() -> None:
    assert TTSAdapter.__module__ == "sever.adapters_tts"


def test_audio_chunk_adapter_lives_in_focused_module() -> None:
    assert AudioChunkAdapter.__module__ == "sever.adapters_audio_chunk"


def test_download_adapter_lives_in_focused_module() -> None:
    assert DownloadAdapter.__module__ == "sever.adapters_download"


def test_browser_download_strategy_imports_without_external_shared_package() -> None:
    from sever.workers.downloader.strategies.browser import DrissionPageNetworkStrategy

    assert DrissionPageNetworkStrategy.__name__ == "DrissionPageNetworkStrategy"


@pytest.mark.asyncio
async def test_download_browser_fallback_uses_network_strategy(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from sever import adapters_download

    calls: list[tuple[str, str]] = []

    class FakeNetworkStrategy:
        def __init__(self, project_root: str, share_dir: str, logger=None) -> None:
            calls.append((project_root, share_dir))

        async def download(self, video_url: str, output_dir: str, **kwargs) -> str:
            path = tmp_path / "video_drission.mp4"
            path.write_bytes(b"fake video content")
            return str(path)

    monkeypatch.setattr(
        adapters_download,
        "DrissionPageNetworkStrategy",
        FakeNetworkStrategy,
        raising=False,
    )

    adapter = adapters_download.DownloadAdapter()
    failures: list[str] = []

    result = await adapter._download_browser(
        video_url="https://www.bilibili.com/video/BV123",
        output_dir=str(tmp_path),
        download_type="video",
        cookie_path=None,
        profile_id=None,
        estimated_duration=120,
        failures=failures,
    )

    assert result == str(tmp_path / "video_drission.mp4")
    assert calls
    assert failures == []


def test_adapters_module_temporary_compatibility_exceptions_stay_explicit_and_narrow() -> None:
    assert TEMPORARY_COMPATIBILITY_EXCEPTIONS == {}


def test_adapter_exports_stay_partitioned_by_intended_vs_temporary_surface() -> None:
    assert INTENDED_ADAPTER_EXPORTS == (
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
        "get_render_config",
        "get_shared_translate_tiers",
    )
    assert TEMPORARY_BRIDGE_EXPORTS == (
        "TEMPORARY_COMPATIBILITY_EXCEPTIONS",
    )



@pytest.mark.parametrize(
    ("cls", "forbidden_terms"),
    [
        (PublishBridgeAdapter, {"retry", "reconcile", "policy", "config", "settings"}),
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


def test_tts_adapter_resolver_table_stays_explicit_and_narrow() -> None:
    adapter = TTSAdapter()
    resolvers = adapter._engine_resolvers()

    # Local TikTok engine removed — remote_tts and local piper are the resolvers.
    assert set(resolvers) == {"remote_tts", "piper"}
    assert all(isinstance(resolve, Callable) for resolve in resolvers.values())


def test_download_adapter_playlist_flag_table_stays_explicit_and_narrow() -> None:
    adapter = DownloadAdapter()

    assert adapter._playlist_flags() == {
        "video": "--no-playlist",
        "short_film": "--no-playlist",
        "playlist": "--yes-playlist",
    }


@pytest.mark.asyncio
async def test_download_adapter_stdout_activity_prevents_stall_kill(monkeypatch, tmp_path: Path) -> None:
    adapter = DownloadAdapter()
    output_file = tmp_path / "video.mp4"
    output_file.write_bytes(b"video")

    class FakeStream:
        def __init__(self, chunks: list[bytes]) -> None:
            self.chunks = chunks

        async def read(self, size: int) -> bytes:
            await asyncio.sleep(0.01)
            if self.chunks:
                return self.chunks.pop(0)
            return b""

    class FakeProcess:
        def __init__(self) -> None:
            self.stdout = FakeStream([b"[download] 50% ETA 00:01\n"])
            self.stderr = FakeStream([])
            self.returncode = None
            self.killed = False
            self.waits = 0

        def kill(self) -> None:
            self.killed = True
            self.returncode = -9

        async def wait(self) -> int:
            self.waits += 1
            await asyncio.sleep(0.02)
            if self.waits >= 3:
                self.returncode = 0
            return self.returncode or 0

    fake_process = FakeProcess()

    async def fake_create_subprocess_exec(*args, **kwargs):
        return fake_process

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_create_subprocess_exec)

    result = await adapter._run_ytdlp_with_monitoring(["yt-dlp"], str(tmp_path), timeout=5, stall_timeout=0.03)

    assert result == str(output_file)
    assert fake_process.killed is False

@pytest.mark.asyncio
async def test_download_adapter_duration_falls_back_to_ffmpeg_stderr(monkeypatch) -> None:
    adapter = DownloadAdapter()
    calls: list[tuple[str, ...]] = []

    class FakeProcess:
        returncode = 0

        async def communicate(self):
            return b"", b"Duration: 00:05:25.91, start: 0.000000, bitrate: 123 kb/s"

    async def fake_create_subprocess_exec(*args, **kwargs):
        calls.append(tuple(args))
        if str(args[0]).endswith("ffprobe"):
            raise FileNotFoundError("missing ffprobe")
        return FakeProcess()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_create_subprocess_exec)

    assert await adapter._get_video_duration("/tmp/video.mp4") == pytest.approx(325.91)
    assert calls[0][0].endswith("ffprobe")
    assert calls[1][0].endswith("ffmpeg")

def test_download_adapter_prefers_local_tools_ytdlp(monkeypatch, tmp_path: Path) -> None:
    adapter = DownloadAdapter()
    local_tools = tmp_path / "tools"
    local_tools.mkdir()
    local_ytdlp = local_tools / "yt-dlp"
    local_ytdlp.write_text("#!/bin/sh\n", encoding="utf-8")

    monkeypatch.setattr("sever.config.static.get_tools_dir", lambda: local_tools)

    cmd = adapter._ytdlp_command()
    assert cmd[0] == str(local_ytdlp)
    assert "--user-agent" in cmd
    assert "--add-headers" in cmd


@pytest.mark.asyncio
async def test_download_duration_ignores_attached_cover_stream_and_uses_real_video(monkeypatch) -> None:
    adapter = DownloadAdapter()

    class FakeProcess:
        returncode = 0

        async def communicate(self):
            return json.dumps({
                "streams": [
                    {"codec_type": "video", "duration": "11486.770813", "disposition": {"attached_pic": 0}},
                    {"codec_type": "audio", "duration": "14358.452766"},
                    {"codec_type": "video", "codec_name": "mjpeg", "duration": "14358.452767", "disposition": {"attached_pic": 1}},
                ],
                "format": {"duration": "14358.452766"},
            }).encode(), b""

        def kill(self):
            return None

        async def wait(self):
            return 0

    async def fake_create_subprocess_exec(*args, **kwargs):
        return FakeProcess()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_create_subprocess_exec)

    # Attached-picture streams do not mask a short moving-picture stream.
    with pytest.raises(RuntimeError, match="moving video stream shorter than container"):
        await adapter._get_video_duration("/tmp/video.mp4")


@pytest.mark.asyncio
async def test_download_duration_accepts_attached_cover_when_main_stream_matches(monkeypatch) -> None:
    adapter = DownloadAdapter()

    class FakeProcess:
        returncode = 0

        async def communicate(self):
            return json.dumps({
                "streams": [
                    {"codec_type": "video", "duration": "14358.452766", "disposition": {"attached_pic": 0}},
                    {"codec_type": "audio", "duration": "14358.452766"},
                    {"codec_type": "video", "codec_name": "mjpeg", "duration": "14358.452767", "disposition": {"attached_pic": 1}},
                ],
                "format": {"duration": "14358.452766"},
            }).encode(), b""

        def kill(self):
            return None

        async def wait(self):
            return 0

    async def fake_create_subprocess_exec(*args, **kwargs):
        return FakeProcess()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_create_subprocess_exec)

    assert await adapter._get_video_duration("/tmp/video.mp4") == pytest.approx(14358.452766)


def test_download_adapter_resolves_local_ffmpeg_tools(monkeypatch, tmp_path: Path) -> None:
    adapter = DownloadAdapter()
    local_tools = tmp_path / "tools"
    local_tools.mkdir()
    ffprobe = local_tools / "ffprobe"
    ffmpeg = local_tools / "ffmpeg"
    ffprobe.write_text("#!/bin/sh\n", encoding="utf-8")
    ffmpeg.write_text("#!/bin/sh\n", encoding="utf-8")
    monkeypatch.setattr("sever.config.static.get_tools_dir", lambda: local_tools)

    assert adapter._tool_command("ffprobe") == str(ffprobe)
    assert adapter._tool_command("ffmpeg") == str(ffmpeg)


def test_download_adapter_prepends_local_tools_to_subprocess_path(monkeypatch, tmp_path: Path) -> None:
    adapter = DownloadAdapter()
    local_tools = tmp_path / "tools"
    local_tools.mkdir()
    monkeypatch.setattr("sever.config.static.get_tools_dir", lambda: local_tools)
    monkeypatch.setenv("PATH", "/usr/bin")

    env = adapter._download_tool_env()

    assert env["PATH"].split(os.pathsep)[:2] == [str(local_tools), "/usr/bin"]


@pytest.mark.asyncio
async def test_download_adapter_records_ytdlp_failure_detail(monkeypatch, tmp_path: Path) -> None:
    adapter = DownloadAdapter()
    failures: list[str] = []

    async def fake_run_ytdlp_with_monitoring(*args, **kwargs):
        raise RuntimeError("remote end closed connection")

    monkeypatch.setattr(adapter, "_run_ytdlp_with_monitoring", fake_run_ytdlp_with_monitoring)

    result = await adapter._download_ytdlp(
        job_id="job-1",
        video_url="https://www.bilibili.com/video/BV1s1421o7a1/",
        output_dir=str(tmp_path),
        download_type="video",
        cookie_path=None,
        profile_id="1",
        estimated_duration=326,
        failures=failures,
    )

    assert result is None
    assert failures == ["yt-dlp: remote end closed connection"]


@pytest.mark.asyncio
async def test_download_adapter_browser_fallback_missing_dependency_returns_none(monkeypatch) -> None:
    adapter = DownloadAdapter()

    def fake_import(name, *args, **kwargs):
        if name == "sever.workers.downloader.strategies.browser":
            raise ImportError("missing browser strategy")
        return original_import(name, *args, **kwargs)

    original_import = __import__
    monkeypatch.setattr("builtins.__import__", fake_import)

    result = await adapter._download_browser(
        video_url="https://www.bilibili.com/video/BV1s1421o7a1/",
        output_dir="/tmp/out",
        download_type="video",
        cookie_path=None,
        profile_id=None,
        estimated_duration=326,
        failures=[],
    )

    assert result is None


def test_tts_adapter_unknown_engine_raises_value_error() -> None:
    adapter = TTSAdapter()

    with pytest.raises(ValueError, match="Unknown TTS engine"):
        adapter._resolve_generator("unknown", "voice-1")


def test_tts_adapter_f5_uses_in_repo_service_engine() -> None:
    """f5 engine was removed from adapters; remote_tts replaced it."""
    adapter = TTSAdapter()
    generator, resolved_voice = adapter._resolve_generator("remote_tts", "ngoc_huyen")
    assert resolved_voice == "ngoc_huyen"
    assert generator is not None


def test_tts_adapter_piper_resolves_to_local_engine() -> None:
    adapter = TTSAdapter()
    generator, resolved_voice = adapter._resolve_generator("piper", "piper:ngoc_huyen")
    assert resolved_voice == "piper:ngoc_huyen"
    assert generator is not None


def test_piper_engine_strips_voice_prefix() -> None:
    from sever.adapters_tts import PiperEngine

    assert PiperEngine._parse_voice_id("piper:ngoc_huyen") == "ngoc_huyen"
    assert PiperEngine._parse_voice_id("ngoc_huyen") == "ngoc_huyen"


def test_piper_engine_resolves_nested_and_flat_model_paths(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from sever.adapters_tts import PiperEngine

    monkeypatch.setenv("PIPER_VOICES_DIR", str(tmp_path))

    nested = tmp_path / "voice_a"
    nested.mkdir()
    (nested / "voice_a.onnx").write_bytes(b"model")
    (tmp_path / "voice_b.onnx").write_bytes(b"model")

    assert PiperEngine._resolve_model_path("voice_a") == nested / "voice_a.onnx"
    assert PiperEngine._resolve_model_path("voice_b") == tmp_path / "voice_b.onnx"

    with pytest.raises(FileNotFoundError):
        PiperEngine._resolve_model_path("missing_voice")

def test_tts_adapter_reuses_single_tts_service_across_resolves(monkeypatch: pytest.MonkeyPatch) -> None:
    """Regression: a fresh TTSService per call reloads GPU models every segment.

    The adapter must build the service once and reuse it so engine-level model
    caches (f5/f5) survive across segments instead of reloading multi-GB
    weights and exhausting VRAM.
    """
    import sever.adapters_tts as adapters_tts

    calls = {"count": 0}

    class _FakeService:
        def __init__(self) -> None:
            self._remote_tts = object()

    def _fake_get_tts_service(*, redis=None):
        calls["count"] += 1
        return _FakeService()

    monkeypatch.setattr(adapters_tts, "get_tts_service", _fake_get_tts_service)
    adapter = TTSAdapter()

    # Local tiktok engine removed — reuse is proven across remote voices now.
    first = adapter._resolve_generator("remote_tts", "remote:some_id:voice_a")[0]
    second = adapter._resolve_generator("remote_tts", "remote:some_id:voice_b")[0]

    assert calls["count"] == 1
    assert first is second
