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

from sever.services.iqiyi_source_service import IqiyiSourceService, detect_source_provider

logger = logging.getLogger(__name__)

class BilibiliContentBlockedError(RuntimeError):
    """Source URL is provably not the full requested video (preview/paid/multi-part ambiguity)."""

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
        tvid: Optional[str] = None,
        source_provider: Optional[str] = None,
        series_identity: Optional[str] = None,
        episode_number: Optional[int] = None,
    ):
        self.title = title
        self.video_id = video_id
        self.webpage_url = webpage_url
        self.duration = duration
        self.description = description
        self.uploader = uploader
        self.thumbnail = thumbnail
        self.error = error
        self.tvid = tvid
        self.source_provider = source_provider
        self.series_identity = series_identity
        self.episode_number = episode_number


async def resolve_bilibili_url(video_url: str) -> str:
    """Follow b23.tv / bili2233.cn short links to the canonical Bilibili URL.

    Telegram/Bilibili share links use b23.tv codes with no BV id, so every
    metadata/source parser must resolve the redirect first.
    """
    if not video_url:
        return video_url
    host = (urlparse_lib.urlparse(video_url).hostname or "").lower()
    if not any(host == suffix or host.endswith("." + suffix) for suffix in ("b23.tv", "bili2233.cn", "bili2233.com")):
        return video_url
    try:
        import httpx

        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
            "Referer": "https://www.bilibili.com/",
        }
        async with httpx.AsyncClient(headers=headers, follow_redirects=True, timeout=10) as client:
            resp = await client.head(video_url)
            resolved = str(resp.url)
            if resolved and resolved != video_url:
                logger.info("metadata: resolved short link %s -> %s", video_url, resolved)
                return resolved
    except Exception as exc:
        logger.warning("metadata: failed to resolve short link %s: %s", video_url, exc)
    return video_url


async def fetch_metadata(
    video_url: str,
    cookie_path: Optional[str] = None,
    proxy: Optional[str] = None,
    source_provider: Optional[str] = None,
    **extra: Any,
) -> Optional[MetadataResult]:
    """Fetch metadata theo provider: iQIYI CLI, 3 tầng Bili, rồi yt-dlp/Browser."""
    provider = detect_source_provider(video_url, source_provider)
    if provider == "iqiyi":
        return await _try_iqiyi(video_url)
    if provider == "bilibili":
        video_url = await resolve_bilibili_url(video_url)

    # Tầng 1: Bilibili API
    if provider == "bilibili":
        result = await _try_bilibili_api(video_url, cookie_path)
        if result:
            return result
        # Tầng 1b: Cào HTML __INITIAL_STATE__ (vượt qua lỗi HTTP 412 của API)
        result = await _try_bilibili_html(video_url, cookie_path)
        if result:
            return result
        # Tầng 1c: BBDown --only-show-info
        result = await _try_bbdown_info(video_url, cookie_path)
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


async def _try_iqiyi(video_url: str) -> Optional[MetadataResult]:
    """Metadata iQIYI từ API đã ký của provider (không đi Bili API hay yt-dlp)."""
    try:
        info = await IqiyiSourceService().get_metadata(video_url)
    except ImportError as exc:
        logger.warning("metadata: iQIYI provider dependency missing: %s", exc)
        return None
    except Exception as exc:
        logger.warning("metadata: iQIYI lookup failed for %s: %s", video_url, exc)
        return None
    if not info.get("title"):
        return None
    return MetadataResult(
        title=info["title"],
        video_id=info["identity"],
        webpage_url=info["page_url"] or info["url"] or video_url,
        duration=info.get("duration") or 0,
        description=info.get("series_title", ""),
        uploader=info.get("album_id", ""),
        thumbnail="",
        tvid=info.get("tvid"),
        source_provider="iqiyi",
        series_identity=info.get("series_identity"),
        episode_number=info.get("episode"),
    )


def _requested_page_number(video_url: str) -> int | None:
    qs = urlparse_lib.parse_qs(urlparse_lib.urlparse(video_url).query)
    raw = (qs.get("p") or [None])[0]
    if raw is None or str(raw).strip() == "":
        return None
    try:
        page_number = int(raw)
    except (TypeError, ValueError) as exc:
        raise BilibiliContentBlockedError(
            f"Bilibili page ?p={raw!r} is invalid"
        ) from exc
    if page_number < 1:
        raise BilibiliContentBlockedError(
            f"Bilibili page ?p={page_number} is invalid — must be >= 1"
        )
    return page_number


def _validate_bilibili_info(info: dict[str, Any], video_url: str, bvid: str) -> int | None:
    """Reject preview/paywalled videos and ambiguous multi-part collection links.

    A bare multi-part BV URL defaults to P1 in BBDown/yt-dlp while metadata
    duration describes the whole collection, producing short partial uploads.
    Require an explicit ``?p=N`` so the selected page is unambiguous.
    """
    if (
        info.get("is_upower_exclusive")
        or info.get("is_upower_preview")
        or info.get("is_upower_play")
        or info.get("is_chargeable_season")
    ):
        raise BilibiliContentBlockedError(
            f"Bilibili upower exclusive/preview video is not downloadable: {bvid}"
        )
    rights = info.get("rights") or {}
    if any(rights.get(key, 0) for key in ("pay", "ugc_pay", "arc_pay", "ugc_pay_preview")):
        raise BilibiliContentBlockedError(
            f"Bilibili paid/restricted video is not downloadable: {bvid}"
        )

    pages = info.get("pages") or []
    page_number = _requested_page_number(video_url)
    if len(pages) > 1 and page_number is None:
        raise BilibiliContentBlockedError(
            f"Bilibili multi-part URL requires explicit ?p=N (1-{len(pages)}): {bvid}"
        )
    if page_number is not None:
        if pages and page_number > len(pages):
            raise BilibiliContentBlockedError(
                f"Bilibili page ?p={page_number} is out of range (1-{len(pages)}): {bvid}"
            )
        return page_number
    return None


def _resolve_bilibili_duration(info: dict[str, Any], page_number: int | None) -> int:
    pages = info.get("pages") or []
    duration = int(info.get("duration") or 0)
    if page_number is not None:
        for page in pages:
            if int(page.get("page", 0)) == page_number:
                page_dur = page.get("duration")
                if page_dur is not None and int(page_dur) > 0:
                    return int(page_dur)
                break
    if not duration and len(pages) == 1:
        return int(pages[0].get("duration") or 0)
    return duration


async def _try_bilibili_api(video_url: str, cookie_path: Optional[str] = None) -> Optional[MetadataResult]:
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
        cookies = _parse_cookie_file(cookie_path)
        if cookies:
            headers["Cookie"] = "; ".join(f"{k}={v}" for k, v in cookies.items())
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

    page_number = _validate_bilibili_info(info, video_url, bvid)
    duration = _resolve_bilibili_duration(info, page_number)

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


def _parse_cookie_file(cookie_path: Optional[str]) -> dict[str, str]:
    if not cookie_path or not Path(cookie_path).exists():
        return {}
    cookies = {}
    try:
        content = Path(cookie_path).read_text(encoding="utf-8")
        try:
            payload = json.loads(content)
            if isinstance(payload, list):
                for item in payload:
                    if isinstance(item, dict) and item.get("name"):
                        cookies[item["name"]] = str(item.get("value", ""))
            elif isinstance(payload, dict) and isinstance(payload.get("cookies"), list):
                for item in payload["cookies"]:
                    if isinstance(item, dict) and item.get("name"):
                        cookies[item["name"]] = str(item.get("value", ""))
        except json.JSONDecodeError:
            pass
        if not cookies:
            for line in content.splitlines():
                if line.startswith("#") or not line.strip():
                    continue
                parts = line.strip().split("\t")
                if len(parts) >= 7 and parts[5]:
                    cookies[parts[5]] = parts[6]
    except Exception:
        pass
    return cookies


async def _try_bilibili_html(video_url: str, cookie_path: Optional[str] = None) -> Optional[MetadataResult]:
    """Cào metadata trực tiếp từ window.__INITIAL_STATE__ trong trang web HTML Bilibili.

    Vượt qua lỗi HTTP 412 (Precondition Failed) của public API.
    """
    bvid = _extract_bvid(video_url)
    if not bvid:
        return None

    html_url = f"https://www.bilibili.com/video/{bvid}/"
    cookies = _parse_cookie_file(cookie_path)
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        "Referer": "https://www.bilibili.com/",
    }
    try:
        import httpx
        async with httpx.AsyncClient(headers=headers, cookies=cookies, follow_redirects=True, timeout=15) as client:
            resp = await client.get(html_url)
            if resp.status_code != 200:
                logger.warning("metadata: Bilibili HTML HTTP %s for bvid=%s", resp.status_code, bvid)
                return None
            html = resp.text

        match = re.search(r'window\.__INITIAL_STATE__\s*=\s*(\{.*?\});', html, re.DOTALL)
        if not match:
            logger.warning("metadata: Bilibili HTML missing __INITIAL_STATE__ for bvid=%s", bvid)
            return None

        state = json.loads(match.group(1))
        error = state.get("error") or {}
        if error:
            logger.warning(
                "metadata: Bilibili HTML error code=%s trueCode=%s message=%s for bvid=%s",
                error.get("code"), error.get("trueCode"), error.get("message"), bvid,
            )
            return None
        info = state.get("videoData")
        if not isinstance(info, dict) or not info.get("title"):
            logger.warning("metadata: Bilibili HTML missing videoData/title for bvid=%s", bvid)
            return None

        page_number = _validate_bilibili_info(info, video_url, bvid)
        duration = _resolve_bilibili_duration(info, page_number)
        title = info.get("title", "")

        # Resolve multi-part title for the explicitly selected page (?p=...).
        if page_number is not None:
            pages = info.get("pages") or []
            for page in pages:
                if int(page.get("page", 0)) == page_number:
                    part_title = page.get("part")
                    if part_title and len(pages) > 1:
                        title = f"{title} - {part_title}"
                    break

        logger.info("metadata: Bilibili HTML __INITIAL_STATE__ success bvid=%s title=%s duration=%s", bvid, title, duration)
        return MetadataResult(
            title=title,
            video_id=bvid,
            webpage_url=video_url,
            duration=duration,
            description=info.get("desc", ""),
            uploader=(info.get("owner") or {}).get("name", ""),
            thumbnail=info.get("pic", ""),
        )
    except BilibiliContentBlockedError:
        raise
    except Exception as exc:
        logger.warning("metadata: Bilibili HTML scraping failed for bvid=%s: %s", bvid, exc)
        return None


async def _try_bbdown_info(video_url: str, cookie_path: Optional[str] = None) -> Optional[MetadataResult]:
    """Sử dụng BBDown --only-show-info để trích xuất metadata video Bilibili."""
    bvid = _extract_bvid(video_url)
    if not bvid:
        return None

    from sever.config.static import get_tools_dir
    bbdown_path = get_tools_dir() / "BBDown"
    if not bbdown_path.exists():
        bbdown_path = get_tools_dir() / "BBDown.exe"
    if not bbdown_path.exists():
        return None

    from sever.workers.downloader.strategies.bbdown import _to_cookie_header
    cookie_file = cookie_path
    if not cookie_file or not Path(cookie_file).exists():
        default_candidate = _PROJECT_ROOT / "data" / "cookies" / "cookies_bilibili_default.txt"
        if default_candidate.exists():
            cookie_file = str(default_candidate)
    cookie_header = _to_cookie_header(cookie_file) if cookie_file else ""

    cmd = [str(bbdown_path), video_url, "--only-show-info"]
    if cookie_header:
        cmd.extend(["-c", cookie_header])

    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=30)
        if proc.returncode == 0 and stdout:
            out = stdout.decode("utf-8", errors="ignore")
            title_match = re.search(r"视频标题:\s*(.+)", out)
            title = title_match.group(1).strip() if title_match else ""
            uploader_match = re.search(r"UP主页:\s*(.+)", out)
            uploader = uploader_match.group(1).strip() if uploader_match else ""

            total_match = re.search(r"共计\s*(\d+)\s*个分P", out)
            total_pages = int(total_match.group(1)) if total_match else 0
            requested_page = _requested_page_number(video_url)
            if total_pages > 1 and requested_page is None:
                raise BilibiliContentBlockedError(
                    f"Bilibili multi-part URL requires explicit ?p=N (1-{total_pages}): {bvid}"
                )
            if requested_page is not None and total_pages and requested_page > total_pages:
                raise BilibiliContentBlockedError(
                    f"Bilibili page ?p={requested_page} is out of range (1-{total_pages}): {bvid}"
                )
            duration = 0
            page_number = requested_page or 1

            # Trích xuất duration từng part: P1: [aid] [title] [09h52m58s]
            part_pattern = rf"P{page_number}:\s*\[.*?\]\s*\[(.*?)\]\s*\[(\d+h\d+m\d+s|\d+m\d+s|\d+s)\]"
            part_match = re.search(part_pattern, out)
            if part_match:
                part_title = part_match.group(1).strip()
                time_str = part_match.group(2).strip()
                h, m, s = 0, 0, 0
                h_m = re.search(r"(\d+)h", time_str)
                m_m = re.search(r"(\d+)m", time_str)
                s_m = re.search(r"(\d+)s", time_str)
                if h_m:
                    h = int(h_m.group(1))
                if m_m:
                    m = int(m_m.group(1))
                if s_m:
                    s = int(s_m.group(1))
                duration = h * 3600 + m * 60 + s
                if part_title and part_title != str(page_number):
                    title = f"{title} - {part_title}"
                elif page_number > 1:
                    title = f"{title} - {page_number}"

            if title:
                logger.info("metadata: BBDown --only-show-info success bvid=%s title=%s duration=%s", bvid, title, duration)
                return MetadataResult(
                    title=title,
                    video_id=bvid,
                    webpage_url=video_url,
                    duration=duration,
                    description="",
                    uploader=uploader,
                    thumbnail="",
                )
    except BilibiliContentBlockedError:
        raise
    except Exception as exc:
        logger.warning("metadata: BBDown info failed for %s: %s", video_url, exc)
    return None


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
            if not data.get("title"):
                logger.warning("metadata: yt-dlp returned empty metadata for %s", video_url)
                return None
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


def _thumbnail_headers(thumbnail_url: str, source_provider: Optional[str] = None) -> dict[str, str]:
    provider = detect_source_provider(thumbnail_url, source_provider)
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    }
    if provider == "iqiyi":
        headers["Referer"] = IqiyiSourceService.REFERER
    elif provider == "bilibili":
        headers["Referer"] = "https://www.bilibili.com/"
    return headers


async def download_thumbnail(
    thumbnail_url: str, output_dir: str, source_provider: Optional[str] = None
) -> Optional[str]:
    """Download thumbnail về output_dir/cover.jpg với Referer theo nguồn."""
    if not thumbnail_url:
        return None

    if thumbnail_url.startswith("//"):
        thumbnail_url = "https:" + thumbnail_url

    thumbnail_path = str(Path(output_dir) / "cover.jpg")
    try:
        import aiohttp

        headers = _thumbnail_headers(thumbnail_url, source_provider)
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
