"""MetadataService — fetch video metadata từ multiple sources.

Tách ra từ metadata_worker.py để tuân thủ constitution:
- Worker chỉ nhận input, execute (delegate), persist, emit
- Business logic delegate sang service
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from pathlib import Path
from urllib import parse as urlparse_lib
from typing import Any, Optional

logger = logging.getLogger(__name__)

_PROJECT_ROOT = Path(__file__).resolve().parents[2]
_OUTPUT_DIR = _PROJECT_ROOT / "output"
_COOKIES_DIR = _PROJECT_ROOT / "data" / "cookies"


class MetadataResult:
    """Kết quả fetch metadata."""

    def __init__(
        self,
        title: str,
        video_id: str,
        webpage_url: str,
        duration: int,
        description: str,
        uploader: str,
        thumbnail: str,
        error: Optional[str] = None,
    ):
        self.title = title
        self.video_id = video_id
        self.webpage_url = webpage_url
        self.duration = duration
        self.description = description
        self.uploader = uploader
        self.thumbnail = thumbnail
        self.error = error


async def fetch_metadata(
    video_url: str, cookie_path: Optional[str] = None, proxy: Optional[str] = None
) -> Optional[MetadataResult]:
    """Fetch metadata qua 3 tầng: Bilibili API → yt-dlp → Browser.

    Args:
        video_url: URL video cần fetch
        cookie_path: Path tới cookie file (optional)
        proxy: Proxy URL (optional)

    Returns:
        MetadataResult nếu thành công, None nếu thất bại
    """
    # Tầng 1: Bilibili API
    if "bilibili.com" in video_url or "BV" in video_url:
        result = await _try_bilibili_api(video_url)
        if result:
            return result

    # Tầng 2: yt-dlp
    result = await _try_ytdlp(video_url, cookie_path, proxy)
    if result:
        return result

    # Tầng 3: Browser scraper
    result = await _try_browser_scraper(video_url)
    if result:
        return result

    return None


async def _try_bilibili_api(video_url: str) -> Optional[MetadataResult]:
    """Thử Bilibili public API."""
    bvid = _extract_bvid(video_url)
    if not bvid:
        return None

    api_url = "https://api.bilibili.com/x/web-interface/view?" + urlparse_lib.urlencode({"bvid": bvid})
    try:
        import aiohttp

        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
            "Referer": "https://www.bilibili.com/",
        }
        async with aiohttp.ClientSession(headers=headers) as session:
            async with session.get(api_url, timeout=15) as resp:
                if resp.status != 200:
                    logger.warning("metadata: Bilibili API HTTP %s for bvid=%s", resp.status, bvid)
                    return None
                payload = await resp.json(content_type=None)
    except Exception as exc:
        logger.warning("metadata: Bilibili API failed: %s", exc)
        return None

    api_code = payload.get("code", 0)
    if api_code in (-101, -403):
        logger.warning("Bilibili API returned auth error code=%s — cookies may be expired", api_code)
    if api_code != 0 or not isinstance(payload.get("data"), dict):
        logger.warning("metadata: Bilibili API returned code=%s message=%s", api_code, payload.get("message"))
        return None

    info = payload["data"]
    logger.info("metadata: Bilibili API success bvid=%s", bvid)

    # Resolve per-page duration for multi-part URLs (e.g. ?p=3).
    # Bilibili API returns series-level duration; the per-episode duration
    # lives in the pages[] array keyed by page/order number.
    duration = int(info.get("duration") or 0)
    if "?p=" in video_url or "&p=" in video_url:
        qs = urlparse_lib.parse_qs(urlparse_lib.urlparse(video_url).query)
        page_number = int((qs.get("p") or ["0"])[0])
        pages = info.get("pages") or []
        for page in pages:
            if int(page.get("page", 0)) == page_number:
                page_dur = page.get("duration")
                if page_dur is not None and int(page_dur) > 0:
                    duration = int(page_dur)
                break

    return MetadataResult(
        title=info.get("title", ""),
        video_id=bvid,
        webpage_url=video_url,
        duration=duration,
        description=info.get("desc", ""),
        uploader=(info.get("owner") or {}).get("name", ""),
        thumbnail=info.get("pic", ""),
    )


def _extract_bvid(video_url: str) -> str | None:
    if "bilibili.com/video/" in video_url:
        candidate = video_url.split("/video/", 1)[1].split("/", 1)[0].split("?", 1)[0]
        if candidate.startswith("BV"):
            return candidate
    match = re.search(r"BV[0-9A-Za-z]+", video_url)
    return match.group(0) if match else None


async def _try_ytdlp(
    video_url: str, cookie_path: Optional[str], proxy: Optional[str]
) -> Optional[MetadataResult]:
    """Thử yt-dlp."""
    from sever.config.static import get_tools_dir
    local_ytdlp = get_tools_dir() / "yt-dlp"
    bin_path = str(local_ytdlp) if local_ytdlp.exists() else "yt-dlp"
    cmd = [bin_path, "--dump-json", "--no-playlist"]
    if cookie_path and Path(cookie_path).exists():
        cmd.extend(["--cookies", cookie_path])
    if proxy:
        cmd.extend(["--proxy", proxy])
    cmd.append(video_url)

    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=30)
        except Exception:
            if proc.returncode is None:
                try:
                    proc.kill()
                    await proc.wait()
                except Exception:
                    pass
            raise
        finally:
            if proc.returncode is None:
                try:
                    proc.kill()
                    await proc.wait()
                except Exception:
                    pass
        if proc.returncode == 0 and stdout:
            output_str = stdout.decode().strip().split("\n")[0]
            data = json.loads(output_str)
            return MetadataResult(
                title=data.get("title", ""),
                video_id=data.get("id", ""),
                webpage_url=video_url,
                duration=data.get("duration", 0),
                description=data.get("description", ""),
                uploader=data.get("uploader", ""),
                thumbnail=data.get("thumbnail", ""),
            )
        logger.warning("metadata: yt-dlp failed rc=%s", proc.returncode)
    except asyncio.TimeoutError:
        logger.warning("metadata: yt-dlp timeout")
    except Exception as exc:
        logger.warning("metadata: yt-dlp error: %s", exc)
    return None


async def _try_browser_scraper(video_url: str) -> Optional[MetadataResult]:
    """Thử Browser scraper fallback.

    Lưu ý: ``shared.bilibili_scraper`` thuộc repo ``sever_desktop`` (legacy)
    và không có sẵn trong Python path của sever_v2. Import bên trong khối
    ``try`` chỉ để giữ tính tương thích khi chạy trong monorepo, nhưng
    trong production (sever_v2 độc lập) import luôn ném ``ModuleNotFoundError``
    và được nuốt trong except. Trả về ``None`` ngay để caller tự xử lý.
    """
    try:
        from shared.bilibili_scraper import BilibiliScraper  # noqa: F401
        profile_dir = str(_PROJECT_ROOT / "workers" / "browser_profiles" / "bilibili" / "default")
        scraper = BilibiliScraper(profile_dir=profile_dir, port=9251)
        metadata = await asyncio.to_thread(scraper.get_video_metadata, video_url)
        if metadata and metadata.get("title"):
            logger.info("metadata: Browser scraper success")
            return MetadataResult(
                title=metadata.get("title", ""),
                video_id=video_url.split("/")[-1].split("?")[0],
                webpage_url=video_url,
                duration=0,
                description=metadata.get("description", ""),
                uploader=metadata.get("uploader", ""),
                thumbnail=metadata.get("thumbnail", ""),
            )
    except (ImportError, ModuleNotFoundError):
        # shared module not present in sever_v2 deployment — skip silently
        return None
    except Exception as exc:
        logger.warning("metadata: Browser scraper failed: %s", exc)
    return None


def resolve_cookie_path(platform: str, profile_name: str) -> Optional[str]:
    """Tìm cookie file theo platform và profile.

    Args:
        platform: Platform (bilibili, youtube, etc)
        profile_name: Profile name

    Returns:
        Path tới cookie file hoặc None
    """
    candidates = [
        _COOKIES_DIR / f"cookies_{platform}_{profile_name}.txt",
        _COOKIES_DIR / f"cookies_{platform}.txt",
        _COOKIES_DIR / f"cookies_{platform}.json",
    ]
    for path in candidates:
        if path.exists():
            logger.debug("metadata: using cookie file %s", path)
            return str(path)
    logger.warning("metadata: no cookie for platform=%s profile=%s", platform, profile_name)
    return None


async def download_thumbnail(thumbnail_url: str, output_dir: str) -> Optional[str]:
    """Download thumbnail về output_dir/cover.jpg.

    Args:
        thumbnail_url: URL thumbnail
        output_dir: Thư mục output

    Returns:
        Path tới thumbnail hoặc None
    """
    if not thumbnail_url:
        return None

    if thumbnail_url.startswith("//"):
        thumbnail_url = "https:" + thumbnail_url

    thumbnail_path = str(Path(output_dir) / "cover.jpg")
    try:
        import aiohttp

        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
            "Referer": "https://www.bilibili.com/",
        }
        async with aiohttp.ClientSession() as session:
            async with session.get(
                thumbnail_url, headers=headers, timeout=aiohttp.ClientTimeout(total=15)
            ) as resp:
                if resp.status == 200:
                    content = await resp.read()
                    with open(thumbnail_path, "wb") as f:
                        f.write(content)
                    logger.info("metadata: thumbnail saved to %s", thumbnail_path)
                    return thumbnail_path
    except Exception as exc:
        logger.warning("metadata: thumbnail download failed: %s", exc)
    return None