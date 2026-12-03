"""iQIYI provider — ported from the standalone iqiyi_tool.py prototype.

All protocol work lives inside the repo: no import of the prototype at runtime.
Network/browser calls run off the event loop; ffmpeg/ffprobe are subprocesses.
No DRM circumvention: encrypted playlists are skipped, not decrypted.
"""

from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import json
import logging
import re
import shutil
import socket
import subprocess
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

APP_VERSION = "13.062.22175"
SECRET_KEY = "howcuteitis"
PLAYLIST_URL = "https://mesh.if.iqiyi.com/tvg/v2/lw/base_info"
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/135.0.0.0 Safari/537.36"
)
REFERER = "https://www.iqiyi.com/"
_IQIYI_HOSTS = ("iqiyi.com", "qiyi.com", "qy.net", "iqiyi.cn")


def validate_public_url(url: str) -> None:
    """Reject non-http schemes, missing hosts and private/loopback addresses."""
    parts = urllib.parse.urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValueError("Invalid HTTP URL")
    for info in socket.getaddrinfo(
        parts.hostname, parts.port or (443 if parts.scheme == "https" else 80),
        type=socket.SOCK_STREAM,
    ):
        # Real getaddrinfo returns a 5-tuple with a sockaddr at [4]; accept a
        # plain address there too so fakes/proxies cannot bypass the guard.
        sockaddr = info[4]
        address = sockaddr[0] if isinstance(sockaddr, (tuple, list)) else sockaddr
        if not ipaddress.ip_address(address).is_global:
            raise ValueError("Non-public address not allowed")


class SafeRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        validate_public_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _open_url(url: str, headers: dict[str, str], timeout: int = 25) -> bytes:
    validate_public_url(url)
    request = urllib.request.Request(url, headers=headers)
    with urllib.request.build_opener(SafeRedirect()).open(request, timeout=timeout) as response:
        return response.read(8000000)


def _sign(params: dict[str, Any]) -> str:
    query = "&".join(f"{key}={params[key]}" for key in sorted(params))
    return hashlib.md5((query + "&secret_key=" + SECRET_KEY).encode()).hexdigest().upper()


def album_identity(album_id: str) -> str:
    return f"iqiyi:album:{album_id}"


def episode_identity(album_id: str, episode: int) -> str:
    return f"iqiyi:album:{album_id}:ep:{episode}"


def detect_source_provider(url: str, explicit: str | None = None) -> str:
    """Single provider detector used by download and metadata paths.

    Domain wins over substrings: an iQIYI URL containing ``BV`` in a path or
    query must never leak into the BBDown/Bilibili API branch.
    """
    if explicit:
        value = getattr(explicit, "value", explicit)
        value = str(value).strip().lower()
        if value in ("iqiyi", "qiyi"):
            return "iqiyi"
        if value in ("bilibili", "bili"):
            return "bilibili"
        if value and value != "none":
            return value
    if IqiyiSourceService.is_iqiyi_url(url):
        return "iqiyi"
    if "bilibili.com" in url or "b23.tv" in url or "BV" in url:
        return "bilibili"
    return "unknown"


class IqiyiSourceService:
    """Discover iQIYI episodes, resolve signed media links, download/remux."""

    # ponytail: no iQIYI cookie-file import yet; add when signed links need a
    # logged-in session. Prototype uses the browser session, as do we.
    UA = UA
    REFERER = REFERER

    @staticmethod
    def is_iqiyi_url(url: str) -> bool:
        try:
            host = (urllib.parse.urlsplit(url).hostname or "").lower().rstrip(".")
        except ValueError:
            return False
        return any(host == name or host.endswith("." + name) for name in _IQIYI_HOSTS)

    @staticmethod
    def _resolve_url(url: str) -> tuple[str, dict[str, list[str]]]:
        validate_public_url(url)
        request = urllib.request.Request(url, headers={"User-Agent": UA})
        with urllib.request.build_opener(SafeRedirect()).open(request, timeout=25) as response:
            final_url = response.url
        return final_url, urllib.parse.parse_qs(urllib.parse.urlsplit(final_url).query)

    @staticmethod
    def _fetch_base_info(tvid: str) -> dict[str, Any]:
        params: dict[str, Any] = {
            "entity_id": str(tvid),
            "device_id": hashlib.md5(str(tvid).encode()).hexdigest(),
            "auth_cookie": "",
            "pcv": APP_VERSION,
            "app_version": APP_VERSION,
            "ext": "",
            "app_mode": "standard",
            "scale": 125,
            "timestamp": int(time.time() * 1000),
            "src": "pca_tvg",
            "os": "",
            "conduit_id": "",
        }
        params["sign"] = _sign(params)
        target = PLAYLIST_URL + "?" + urllib.parse.urlencode(params)
        raw = _open_url(target, {"User-Agent": UA, "Referer": REFERER})
        return json.loads(raw.decode("utf-8", "replace"))

    @staticmethod
    def _parse_series(data: dict[str, Any]) -> dict[str, Any]:
        body = data.get("data", {}) if isinstance(data, dict) else {}
        base = body.get("base_data", {}) if isinstance(body, dict) else {}
        found: dict[int, dict[str, Any]] = {}

        def walk(node: Any) -> None:
            if isinstance(node, dict):
                order = node.get("album_order")
                if (
                    isinstance(order, int) and order > 0
                    and node.get("qipu_id") and node.get("page_url")
                ):
                    found[order] = {
                        "episode": order,
                        "tvid": str(node["qipu_id"]),
                        "page_url": node["page_url"],
                        "title": node.get("title") or node.get("subtitle") or "",
                        "url": node.get("play_url", ""),
                    }
                for value in node.values():
                    walk(value)
            elif isinstance(node, list):
                for value in node:
                    walk(value)

        walk(body.get("template", {}) if isinstance(body, dict) else {})
        album_id = str(base.get("qipu_id", ""))
        episodes = [found[key] for key in sorted(found)]
        for item in episodes:
            item["identity"] = episode_identity(album_id, item["episode"])
        return {
            "title": base.get("title", ""),
            "album_id": album_id,
            "identity": album_identity(album_id),
            "album_url": base.get("album_page_url", ""),
            "page_url": base.get("page_url", ""),
            "claimed_total": base.get("total_episode"),
            "episodes": episodes,
            "download_allowed_by_site": base.get("is_download_allowed"),
        }

    @staticmethod
    def _discover_tvid_sync(url: str) -> str:
        """Run the async Playwright probe in a thread-owned event loop."""
        return asyncio.run(IqiyiSourceService._discover_tvid(url))

    @staticmethod
    async def _discover_tvid(url: str) -> str:
        from playwright.async_api import async_playwright

        await asyncio.to_thread(validate_public_url, url)
        found: asyncio.Future[str] = asyncio.get_running_loop().create_future()

        def on_request(request: Any) -> None:
            query = urllib.parse.parse_qs(urllib.parse.urlsplit(request.url).query)
            value = (query.get("tvid") or [None])[0]
            if value and "accelerator" in request.url and not found.done():
                found.set_result(value)

        async with async_playwright() as runtime:
            browser = await runtime.chromium.launch(channel="chrome", headless=True)
            try:
                page = await browser.new_page()
                page.on("request", on_request)
                await page.goto(url, wait_until="domcontentloaded", timeout=30000)
                return await asyncio.wait_for(found, timeout=25)
            finally:
                await browser.close()

    def series_from_url_sync(self, url: str) -> dict[str, Any]:
        final_url, query = self._resolve_url(url)
        tvid = (query.get("tvid") or query.get("entity_id") or [None])[0]
        if not tvid:
            tvid = asyncio.run(self._discover_tvid(url))
        series = self._parse_series(self._fetch_base_info(str(tvid)))
        series["resolved_url"] = final_url
        series["tvid"] = str(tvid)
        return series

    async def get_series(self, url: str) -> dict[str, Any]:
        return await asyncio.to_thread(self.series_from_url_sync, url)

    async def resolve_album_id(self, url: str) -> str:
        series = await self.get_series(url)
        return str(series["album_id"])

    async def discover_videos(self, url: str) -> list[dict[str, Any]]:
        """Provider surface compatible with BilibiliSourceService.discover_videos."""
        series = await self.get_series(url)
        return [
            {
                **episode,
                "url": episode["page_url"] or episode.get("url") or url,
                "series_title": series["title"],
                "album_id": series["album_id"],
                "series_identity": series["identity"],
                "source_provider": "iqiyi",
            }
            for episode in series["episodes"]
        ]

    async def get_metadata(self, url: str) -> dict[str, Any]:
        """Metadata for the episode referenced by *url* (first episode by default)."""
        series = await self.get_series(url)
        episodes = series["episodes"]
        if not episodes:
            raise RuntimeError(f"iQIYI: no episodes found for {url}")
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
        requested_tvid = (query.get("tvid") or query.get("entity_id") or [series.get("tvid")])[0]
        episode = next((item for item in episodes if str(requested_tvid) == item["tvid"]), None)
        if episode is None:
            episode = next((item for item in episodes if url in (item.get("page_url"), item.get("url"))), None)
        if episode is None and requested_tvid and str(requested_tvid) != str(series["album_id"]):
            raise RuntimeError(f"iQIYI: requested episode {requested_tvid} is absent from album")
        if episode is None:
            episode = episodes[0]  # Album-level links intentionally start at episode one.
        duration = int(episode.get("duration") or 0)
        if not duration:
            media = await self.resolve_media(episode["page_url"], episode["tvid"])
            duration = int(media.get("duration_s") or 0)
        return {
            "title": episode["title"] or series["title"],
            "series_title": series["title"],
            "tvid": episode["tvid"],
            "page_url": episode["page_url"],
            "url": episode["page_url"],
            "duration": duration,
            "episode": episode["episode"],
            "album_id": series["album_id"],
            "identity": episode["identity"],
            "series_identity": series["identity"],
            "source_provider": "iqiyi",
        }

    @staticmethod
    def _discover_media_sync(page_url: str, tvid: str) -> dict[str, Any]:
        return asyncio.run(IqiyiSourceService._discover_media(page_url, tvid))

    @staticmethod
    async def _discover_media(page_url: str, tvid: str) -> dict[str, Any]:
        """Observe the player's signed media request; never read the M3U8 directly.

        Segments fetched from the M3U8 URL return 405, so we take the observed
        .ts response URL (already signed) and ask for the whole byte range.
        """
        from playwright.async_api import async_playwright

        await asyncio.to_thread(validate_public_url, page_url)
        found: asyncio.Future[bool] = asyncio.get_running_loop().create_future()
        selected: dict[str, Any] = {}
        tasks: set[asyncio.Task[Any]] = set()

        async def route_handler(route: Any) -> None:
            url = route.request.url
            if url.startswith(("http://", "https://")):
                try:
                    await asyncio.to_thread(validate_public_url, url)
                except (ValueError, OSError, UnicodeError):
                    logger.warning("iqiyi: blocked non-public request %s", url)
                    await route.abort()
                    return
            await route.continue_()

        async def capture(response: Any) -> None:
            parsed = urllib.parse.urlsplit(response.url)
            query = urllib.parse.parse_qs(parsed.query)
            if (query.get("qd_tvid") or [None])[0] != str(tvid) or response.status != 200:
                return
            content_type = response.headers.get("content-type", "")
            if parsed.path.endswith(".m3u8") and "json" not in content_type:
                body = (await response.body()).decode("utf-8", "replace")
                if "#EXT-X-KEY" in body:  # DRM: no bypass, skip entirely
                    return
                duration = sum(float(value) for value in re.findall(r"#EXTINF:([\d.]+)", body))
                ends = [int(value) for value in re.findall(r"[?&]end=(\d+)", body)]
                selected["duration_s"] = duration
                if ends:
                    selected["expected_bytes"] = max(ends)
                score = (duration, len(body))
                if selected.get("score") is None or score > selected["score"]:
                    selected["score"] = score
                if selected.get("media_url") and not found.done():
                    found.set_result(True)
            elif parsed.path.endswith(".ts") and "octet-stream" in content_type:
                selected["media_url"] = response.url
                if "duration_s" in selected and not found.done():
                    found.set_result(True)

        def schedule(response: Any) -> None:
            task = asyncio.create_task(capture(response))
            tasks.add(task)
            task.add_done_callback(tasks.discard)

        async with async_playwright() as runtime:
            browser = await runtime.chromium.launch(channel="chrome", headless=True)
            try:
                page = await browser.new_page(viewport={"width": 1280, "height": 720})
                await page.route("**/*", route_handler)
                page.on("response", schedule)
                await page.goto(page_url, wait_until="domcontentloaded", timeout=30000)
                try:
                    await asyncio.wait_for(asyncio.shield(found), timeout=35)
                except asyncio.TimeoutError:
                    pass
                if tasks:
                    await asyncio.wait(tasks, timeout=5)
            finally:
                await browser.close()

        media_url = selected.get("media_url")
        if not media_url:
            return {}
        expected = selected.get("expected_bytes")
        if expected:
            parts = urllib.parse.urlsplit(media_url)
            query = dict(urllib.parse.parse_qsl(parts.query, keep_blank_values=True))
            query.update(start="0", end=str(expected), contentlength=str(expected))
            media_url = urllib.parse.urlunsplit(parts._replace(query=urllib.parse.urlencode(query)))
        validate_public_url(media_url)
        return {"media_url": media_url, "duration_s": selected.get("duration_s")}

    async def resolve_media(self, page_url: str, tvid: str | None = None) -> dict[str, Any]:
        if not tvid:
            _, query = await asyncio.to_thread(self._resolve_url, page_url)
            tvid = (query.get("tvid") or query.get("entity_id") or [None])[0]
        if not tvid:
            raise RuntimeError(f"iQIYI: no tvid for {page_url}")
        try:
            return await asyncio.to_thread(self._discover_media_sync, page_url, str(tvid))
        except ImportError as exc:
            raise RuntimeError("iQIYI: playwright is required to resolve signed media links") from exc

    @staticmethod
    def _tool(name: str) -> str:
        found = shutil.which(name)
        if found:
            return found
        from sever.config.static import get_tools_dir

        local = get_tools_dir() / name
        if not local.exists():
            raise RuntimeError(f"iQIYI: {name} is required on PATH or in tools dir")
        return str(local)

    @staticmethod
    def _probe(path: str) -> dict[str, Any]:
        proc = subprocess.run(
            [IqiyiSourceService._tool("ffprobe"), "-v", "error", "-show_format",
             "-show_streams", "-of", "json", path],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30,
        )
        if proc.returncode:
            raise RuntimeError("iQIYI: ffprobe failed: " + proc.stderr[-800:])
        return json.loads(proc.stdout)

    @staticmethod
    def _validate_output(path: str, playlist_duration: float | None) -> dict[str, Any]:
        info = IqiyiSourceService._probe(path)
        actual = float(info.get("format", {}).get("duration", 0))
        videos = [s for s in info.get("streams", []) if s.get("codec_type") == "video"]
        if not videos:
            raise RuntimeError(f"iQIYI: no video stream in {path}")
        # iQIYI's own threshold — do not reuse Bilibili's 20%/600s rule.
        if actual < max(1.0, (playlist_duration or actual) * 0.8):
            raise RuntimeError(
                f"iQIYI: suspicious output duration {actual}s vs playlist {playlist_duration}s"
            )
        return {
            "file": path,
            "bytes": Path(path).stat().st_size,
            "duration_s": actual,
            "playlist_duration_s": playlist_duration,
            "video": videos[0].get("codec_name"),
            "width": videos[0].get("width"),
            "height": videos[0].get("height"),
        }

    def download_episode_sync(
        self,
        episode: dict[str, Any],
        output_dir: str,
        *,
        media_url: str | None = None,
    ) -> dict[str, Any]:
        output = Path(output_dir)
        output.mkdir(parents=True, exist_ok=True)
        if not media_url:
            # _discover_media_sync already owns its event loop in this thread.
            selected = self._discover_media_sync(str(episode["page_url"]), str(episode["tvid"]))
            media_url = selected.get("media_url")
            playlist_duration = selected.get("duration_s")
        else:
            playlist_duration = episode.get("duration_s")
        if not media_url:
            raise RuntimeError("iQIYI: no signed media link found for this episode")
        episode_number = int(episode.get("episode") or 0)
        target = output / f"ep{max(episode_number, 0):03d}.mp4"
        command = [
            self._tool("ffmpeg"), "-nostdin", "-hide_banner", "-loglevel", "warning",
            "-rw_timeout", "20000000", "-user_agent", UA,
            "-referer", str(episode.get("page_url") or REFERER),
            "-i", media_url, "-map", "0:v:0", "-map", "0:a:0?", "-c", "copy",
            "-movflags", "+faststart", "-y", str(target),
        ]
        result = subprocess.run(
            command, capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=1800,
        )
        if result.returncode:
            raise RuntimeError("iQIYI: ffmpeg failed: " + result.stderr[-1200:])
        validated = self._validate_output(str(target), playlist_duration)
        validated.update({
            "episode": episode_number,
            "identity": episode.get("identity") or "",
            "title": episode.get("title", ""),
        })
        return validated

    async def download_episode(
        self,
        episode: dict[str, Any],
        output_dir: str,
        *,
        media_url: str | None = None,
    ) -> dict[str, Any]:
        return await asyncio.to_thread(self.download_episode_sync, episode, output_dir, media_url=media_url)

    async def download_series(
        self,
        url: str,
        output_dir: str,
        *,
        series_mode: str = "merge",
        episodes: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Sequential raw downloads + concat before watermark; download_type stays 'video'."""
        if series_mode != "merge":
            raise ValueError(f"iQIYI: unsupported series_mode={series_mode!r}")
        series = await self.get_series(url)
        items = episodes or series["episodes"]
        if not items:
            raise RuntimeError("iQIYI: no episodes to merge")
        parts_dir = Path(output_dir) / ".iqiyi_parts"
        parts_dir.mkdir(parents=True, exist_ok=True)
        results: list[dict[str, Any]] = []
        for item in items:
            results.append(await self.download_episode(item, str(parts_dir)))
        if len(results) == 1:
            return results[0]
        list_file = parts_dir / "concat.txt"
        list_file.write_text(
            "".join(f"file '{str(Path(item['file']).resolve()).replace(chr(39), chr(39) * 2)}'\n"
                    for item in results),
            encoding="utf-8",
        )
        merged = Path(output_dir) / f"iqiyi_series_{series['album_id']}.mp4"
        command = [
            self._tool("ffmpeg"), "-nostdin", "-hide_banner", "-loglevel", "warning",
            "-f", "concat", "-safe", "0", "-i", str(list_file),
            "-c", "copy", "-movflags", "+faststart", "-y", str(merged),
        ]
        proc = await asyncio.create_subprocess_exec(
            *command, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        _stdout, stderr = await proc.communicate()
        if proc.returncode:
            raise RuntimeError("iQIYI: concat failed: " + stderr.decode(errors="replace")[-1200:])
        expected = sum(float(item.get("duration_s") or 0) for item in results)
        validated = await asyncio.to_thread(self._validate_output, str(merged), expected or None)
        validated.update({
            "series_identity": series["identity"],
            "album_id": series["album_id"],
            "episodes": len(results),
            "series_mode": "merge",
        })
        return validated


if __name__ == "__main__":
    _sample = {"data": {"base_data": {"qipu_id": 123, "title": "S"}, "template": [
        {"album_order": 2, "qipu_id": "t2", "page_url": "https://www.iqiyi.com/v_2.html"},
        {"album_order": 1, "qipu_id": "t1", "page_url": "https://www.iqiyi.com/v_1.html"},
    ]}}
    _series = IqiyiSourceService._parse_series(_sample)
    assert _series["identity"] == "iqiyi:album:123"
    assert [e["identity"] for e in _series["episodes"]] == [
        "iqiyi:album:123:ep:1", "iqiyi:album:123:ep:2",
    ]
    assert detect_source_provider("https://www.iqiyi.com/album/1.html?tvid=BVfake") == "iqiyi"
    assert detect_source_provider("https://www.bilibili.com/video/BV123") == "bilibili"
    print("iqiyi source self-check passed")
