"""Provider boundary: iQIYI never borrows Bilibili accounts/headers; merge is video."""
from __future__ import annotations

import asyncio
import inspect
from pathlib import Path
from typing import Any

import pytest

from sever.tests.test_iqiyi_source_service import ALBUM_ID, ALBUM_LINK, SHORT_LINK

_SOURCES = Path(__file__).resolve().parents[1]


def _source(*parts: str) -> str:
    return (_SOURCES.joinpath(*parts)).read_text(encoding="utf-8")


def _fail_if_called(name: str) -> Any:
    def fail(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError(f"iQIYI path must not call {name}")

    return fail


def test_iqiyi_provider_has_no_bilibili_account_pool_or_headers() -> None:
    source = _source("services", "iqiyi_source_service.py")

    for forbidden in (
        "BilibiliService",
        "BilibiliAccountDB",
        "get_account_for_task",
        "api.bilibili.com",
        "cookies_bilibili",
        "Referer: https://www.bilibili.com/",
    ):
        assert forbidden not in source


def test_provider_detector_uses_domain_not_bv_substring() -> None:
    from sever.services.iqiyi_source_service import detect_source_provider

    assert detect_source_provider(SHORT_LINK) == "iqiyi"
    assert detect_source_provider(f"{ALBUM_LINK}?track=BV1234567890") == "iqiyi"
    assert detect_source_provider("https://www.bilibili.com/video/BV1234567890") == "bilibili"
    assert detect_source_provider(SHORT_LINK, "iqiyi") == "iqiyi"


@pytest.mark.asyncio
async def test_iqiyi_download_avoids_bilibili_accounts_and_strategies(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from sever.adapters_download import DownloadAdapter
    from sever.services.iqiyi_source_service import IqiyiSourceService, episode_identity

    identity = episode_identity(ALBUM_ID, 1)
    episode = {"episode": 1, "identity": identity, "tvid": "8938233232180200",
               "page_url": "https://www.iqiyi.com/v_2fv8yd50rk4.html"}
    target = tmp_path / "ep001.mp4"
    target.write_bytes(b"fixture")

    async def fake_episodes(_self: Any, _url: str) -> list[dict[str, Any]]:
        return [episode]

    async def fake_episode_download(
        _self: Any, _episode: dict[str, Any], _output_dir: str
    ) -> dict[str, Any]:
        return {"file": str(target), "duration_s": 120.0}

    monkeypatch.setattr(IqiyiSourceService, "discover_videos", fake_episodes)
    monkeypatch.setattr(IqiyiSourceService, "download_episode", fake_episode_download)
    monkeypatch.setattr("sever.data.db.BilibiliAccountDB.list", _fail_if_called("BilibiliAccountDB.list"))
    monkeypatch.setattr(DownloadAdapter, "_download_bbdown", _fail_if_called("BBDown"))
    monkeypatch.setattr(DownloadAdapter, "_download_browser", _fail_if_called("browser"))
    monkeypatch.setattr(DownloadAdapter, "_download_ytdlp", _fail_if_called("yt-dlp"))

    result = await DownloadAdapter().download_and_validate(
        job_id="job-iqiyi",
        video_url=ALBUM_LINK,
        output_dir=str(tmp_path),
        download_type="video",
        cookie_path=None,
        profile_id=None,
        estimated_duration=None,
        video_identity=identity,
    )

    assert result.video_path == str(target)
    assert result.duration == 120.0


@pytest.mark.asyncio
async def test_merge_downloads_raw_episodes_then_concats_before_watermark(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from sever.services.iqiyi_source_service import IqiyiSourceService, episode_identity

    episodes = [
        {"episode": n, "identity": episode_identity(ALBUM_ID, n), "tvid": str(9000 + n),
         "page_url": f"https://www.iqiyi.com/v_ep{n}.html"}
        for n in (1, 2, 3)
    ]
    series = {"album_id": ALBUM_ID, "identity": f"iqiyi:album:{ALBUM_ID}", "episodes": episodes}
    events: list[Any] = []
    commands: list[list[str]] = []

    async def fake_get_series(_url: str) -> dict[str, Any]:
        return series

    async def fake_download_episode(_self: Any, item: dict[str, Any], output_dir: str) -> dict[str, Any]:
        events.append(("download", item["episode"]))
        path = Path(output_dir) / f"ep{item['episode']:03d}.mp4"
        path.write_bytes(b"raw")
        return {"file": str(path), "duration_s": 10.0}

    class _FakeProcess:
        returncode = 0

        async def communicate(self) -> tuple[bytes, bytes]:
            events.append(("concat",))
            return b"", b""

    async def fake_create_process(*command: str, **_kwargs: Any) -> _FakeProcess:
        commands.append(list(command))
        return _FakeProcess()

    def fake_validate(path: str, playlist_duration: float | None) -> dict[str, Any]:
        return {"file": path, "duration_s": playlist_duration or 30.0}

    monkeypatch.setattr(IqiyiSourceService, "get_series", staticmethod(fake_get_series))
    monkeypatch.setattr(IqiyiSourceService, "download_episode", fake_download_episode)
    monkeypatch.setattr(IqiyiSourceService, "_validate_output", staticmethod(fake_validate))
    monkeypatch.setattr(IqiyiSourceService, "_tool", staticmethod(lambda name: name))
    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_create_process)

    result = await IqiyiSourceService().download_series(ALBUM_LINK, str(tmp_path), series_mode="merge")

    assert [event for event in events if event[0] == "download"] == [
        ("download", 1), ("download", 2), ("download", 3),
    ]
    assert events[-1] == ("concat",)
    assert result["series_mode"] == "merge"
    assert result["episodes"] == 3
    assert result["series_identity"] == f"iqiyi:album:{ALBUM_ID}"
    assert result["file"] == str(tmp_path / f"iqiyi_series_{ALBUM_ID}.mp4")

    assert len(commands) == 1
    command = commands[0]
    assert command[0] == "ffmpeg" and "-f" in command and "concat" in command
    assert "-c" in command and "copy" in command
    assert not any("watermark" in part or "blur" in part for part in command)
    concat_list = tmp_path / ".iqiyi_parts" / "concat.txt"
    assert concat_list.read_text(encoding="utf-8").count("file '") == 3


@pytest.mark.asyncio
async def test_adapter_merge_keeps_download_type_video_and_skips_account_pool(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from sever.adapters_download import DownloadAdapter
    from sever.services.iqiyi_source_service import IqiyiSourceService

    target = tmp_path / "merged.mp4"
    target.write_bytes(b"fixture")
    calls: list[Any] = []

    async def fake_download_series(_self: Any, url: str, output_dir: str, **kwargs: Any) -> dict[str, Any]:
        calls.append((url, output_dir, kwargs))
        return {"file": str(target), "duration_s": 300.0, "series_mode": "merge"}

    async def fake_get_series(_url: str) -> dict[str, Any]:
        return {"album_id": ALBUM_ID, "identity": f"iqiyi:album:{ALBUM_ID}", "episodes": []}

    monkeypatch.setattr(IqiyiSourceService, "download_series", fake_download_series)
    monkeypatch.setattr(IqiyiSourceService, "get_series", staticmethod(fake_get_series))
    monkeypatch.setattr("sever.data.db.BilibiliAccountDB.list", _fail_if_called("BilibiliAccountDB.list"))
    monkeypatch.setattr(DownloadAdapter, "_download_bbdown", _fail_if_called("BBDown"))
    monkeypatch.setattr(DownloadAdapter, "_download_browser", _fail_if_called("browser"))
    monkeypatch.setattr(DownloadAdapter, "_download_ytdlp", _fail_if_called("yt-dlp"))

    result = await DownloadAdapter().download_and_validate(
        job_id="job-merge",
        video_url=ALBUM_LINK,
        output_dir=str(tmp_path),
        download_type="video",
        cookie_path=None,
        profile_id=None,
        estimated_duration=None,
        series_mode="merge",
    )

    assert result.video_path == str(target)
    assert result.duration == 300.0
    assert calls == [(ALBUM_LINK, str(tmp_path), {"series_mode": "merge"})]

    signature = inspect.signature(DownloadAdapter.download_and_validate)
    assert signature.parameters["download_type"].default is inspect.Parameter.empty
    assert "series_mode" in signature.parameters
    source = _source("adapters_download.py")
    assert source.index("detect_source_provider(video_url, source_provider)") < source.index(
        "BilibiliAccountDB.list()"
    )


@pytest.mark.asyncio
async def test_iqiyi_merge_job_fields_use_album_identity_and_video_type(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from sever.api.services.jobs import prepare_iqiyi_job_fields
    from sever.services.iqiyi_source_service import IqiyiSourceService, album_identity, episode_identity

    episodes = [
        {"episode": n, "identity": episode_identity(ALBUM_ID, n), "tvid": str(9000 + n),
         "page_url": f"https://www.iqiyi.com/v_ep{n}.html", "title": f"第{n}集"}
        for n in (1, 2)
    ]
    calls: list[Any] = []

    async def fake_get_series(_url: str) -> dict[str, Any]:
        return {"title": "fixture", "album_id": ALBUM_ID,
                "identity": album_identity(ALBUM_ID), "episodes": episodes}

    async def fake_download_series(
        _self: Any, _url: str, output_dir: str, **kwargs: Any
    ) -> dict[str, Any]:
        calls.append(kwargs)
        target = Path(output_dir) / "merged.mp4"
        target.write_bytes(b"fixture")
        return {"file": str(target), "duration_s": 240.0}

    monkeypatch.setattr(IqiyiSourceService, "get_series", staticmethod(fake_get_series))
    monkeypatch.setattr(IqiyiSourceService, "download_series", fake_download_series)
    monkeypatch.setattr("sever.config.static.allocate_job_output_dir", lambda _name: tmp_path)

    merged = await prepare_iqiyi_job_fields("job-merge", ALBUM_LINK, "merge")
    assert merged["video_identity"] == album_identity(ALBUM_ID)
    assert merged["series_key"] == album_identity(ALBUM_ID)
    assert merged["series_mode"] == "merge"
    assert merged["episode_number"] == "0"
    assert merged["source_type"] == "iqiyi"
    assert calls == [{"series_mode": "merge", "episodes": episodes}]

    async def fake_download_episode(
        _self: Any, episode: dict[str, Any], output_dir: str
    ) -> dict[str, Any]:
        target = Path(output_dir) / "ep.mp4"
        target.write_bytes(b"fixture")
        return {"file": str(target), "duration_s": 120.0}

    monkeypatch.setattr(IqiyiSourceService, "download_episode", fake_download_episode)
    single = await prepare_iqiyi_job_fields("job-ep", ALBUM_LINK, None)
    assert single["video_identity"] == episode_identity(ALBUM_ID, 1)
    assert single["series_mode"] == "episode"
    assert "iqiyi_merge" not in single.values()


@pytest.mark.asyncio
async def test_iqiyi_metadata_never_calls_bilibili_helpers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from sever.services import metadata_service

    class _Sentinel:
        source_provider = "iqiyi"
        title = "Tập 1"

    sentinel = _Sentinel()

    async def fake_iqiyi(_url: str) -> _Sentinel:
        return sentinel

    monkeypatch.setattr(metadata_service, "_try_iqiyi", fake_iqiyi)
    for name in (
        "_try_bilibili_api", "_try_bilibili_html", "_try_bbdown_info",
        "_try_ytdlp", "_try_browser_scraper",
    ):
        monkeypatch.setattr(metadata_service, name, _fail_if_called(name))

    result = await metadata_service.fetch_metadata(f"{ALBUM_LINK}?track=BV1234567890")

    assert result is sentinel
    assert result.source_provider == "iqiyi"


def test_thumbnail_headers_for_iqiyi_are_not_bilibili_headers() -> None:
    from sever.services.metadata_service import _thumbnail_headers

    headers = _thumbnail_headers("https://img.iqiyi.com/cover.jpg")
    assert headers["Referer"] == "https://www.iqiyi.com/"
    assert "bilibili.com" not in str(headers)


def test_no_new_iqiyi_merge_download_type_anywhere() -> None:
    for path in (
        _SOURCES / "adapters_download.py",
        _SOURCES / "services" / "iqiyi_source_service.py",
        _SOURCES / "services" / "metadata_service.py",
    ):
        assert "iqiyi_merge" not in path.read_text(encoding="utf-8")
