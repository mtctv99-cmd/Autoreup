import logging
import re
import time
import httpx
import asyncio
import json
from typing import List, Dict, Optional

from sever.config.runtime_settings import get_bilibili_tier_config
from sever.services.bilibili_scraper_service import BilibiliScraperService, ScraperUnavailableError
from sever.services.bilibili_service import BilibiliService

logger = logging.getLogger(__name__)

class BilibiliRateLimiter:
    """Rate limiter for Bilibili API requests.

    Uses ``asyncio.Semaphore(3)`` and 300ms delay between requests.
    On 429 response, applies exponential backoff (1s, 2s, 4s, max 8s).
    """

    def __init__(self) -> None:
        self._semaphore = asyncio.Semaphore(3)
        self._last_request_time: float = 0.0
        self._min_delay = 0.3

    async def acquire(self) -> None:
        await self._semaphore.acquire()
        now = time.monotonic()
        elapsed = now - self._last_request_time
        if elapsed < self._min_delay:
            await asyncio.sleep(self._min_delay - elapsed)
        self._last_request_time = time.monotonic()

    def release(self) -> None:
        self._semaphore.release()

    async def wait_on_429(self, attempt: int) -> None:
        delay = min(2 ** attempt, 8)
        logger.warning("bilibili rate limit (429): backing off %ds", delay)
        await asyncio.sleep(delay)


class BilibiliSourceService:
    """
    Service xử lý tìm kiếm và khám phá video từ Bilibili.
    Sử dụng chiến lược Tier:
    - Tier 0: HTML __INITIAL_STATE__ (nhanh, không cần cookie, không bị block)
    - Tier 1: Raw API (httpx) - Pagelist cho multi-part
    - Tier 2: Browser Scraper (Vạn bất đắc dĩ)
    """

    def __init__(self):
        self._bili_service = BilibiliService()
        self._rate_limiter = BilibiliRateLimiter()
        self.headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
            "Referer": "https://www.bilibili.com/"
        }

    @staticmethod
    def sanitize_bilibili_url(url: str) -> str:
        """Làm sạch URL Bilibili: loại bỏ các query param tracking (spm_id_from, vd_source...),
        nhưng giữ lại `p` (số tập multi-part) hoặc `sid` (series id) nếu có.
        """
        if not url:
            return ""
        from urllib.parse import urlparse, parse_qs, urlencode, urlunparse
        try:
            parsed = urlparse(url)
            if "bilibili.com" not in parsed.netloc and "b23.tv" not in parsed.netloc:
                return url
            query_params = parse_qs(parsed.query)
            keep_params = {}
            for k in ["p", "sid", "pn"]:
                if k in query_params:
                    keep_params[k] = query_params[k][0]
            new_query = urlencode(keep_params)
            # Remove trailing slash from path if any before query
            clean_path = parsed.path.rstrip("/") if parsed.path != "/" else "/"
            return urlunparse((parsed.scheme, parsed.netloc, clean_path, parsed.params, new_query, ""))
        except Exception:
            return url

    async def resolve_source_context(self, url: str) -> Dict:
        """
        Phân tích URL để xác định loại nguồn.
        """
        if any(host in (url or "") for host in ("b23.tv", "bili2233.cn", "bili2233.com")):
            from sever.services.metadata_service import resolve_bilibili_url
            url = await resolve_bilibili_url(url)
        clean_url = self.sanitize_bilibili_url(url)
        ctx = {
            "type": "unknown",
            "bvid": None,
            "sid": None,
            "mid": None,
            "url": clean_url or url,
            "is_multi_part": False
        }

        # 1. Detect BVID
        bv_match = re.search(r"BV[a-zA-Z0-9]{10}", clean_url or url)
        if bv_match:
            ctx["bvid"] = bv_match.group(0)
            ctx["type"] = "video"

        # 2. Detect Series/Collection ID (sid) từ explicit URL patterns
        sid_match = re.search(r"(?:[?&]sid=|/lists/|/series/)(\d+)", clean_url or url)
        if sid_match:
            ctx["sid"] = sid_match.group(1)
            ctx["type"] = "playlist"

        # 3. Detect User Space (mid) - Giữ lại mid để metadata nhưng không coi là playlist
        mid_match = re.search(r"space\.bilibili\.com/(?:[a-z]{2}/)?(\d+)", clean_url or url)
        if mid_match:
            ctx["mid"] = mid_match.group(1)

        # 4. Kiểm tra đặc tính Video (Multi-part vs Season) qua API
        if ctx["bvid"]:
            try:
                await self._rate_limiter.acquire()
                try:
                    async with httpx.AsyncClient(headers=self.headers, timeout=10) as client:
                        resp = await client.get(f"https://api.bilibili.com/x/web-interface/view?bvid={ctx['bvid']}")
                        if resp.status_code == 429:
                            logger.warning("bilibili rate limit during source context resolution")
                            # Continue with partial context
                        elif resp.status_code == 200:
                            data = resp.json().get("data", {})
                            ctx["mid"] = str(data.get("owner", {}).get("mid"))

                            # Check UGC Season info (chỉ ghi nhận metadata, không ép ctx['type'] thành playlist nếu là link BV đơn)
                            ugc_season = data.get("ugc_season", {})
                            if ugc_season:
                                ctx["sid"] = str(ugc_season.get("id"))
                                if not ctx["bvid"]:
                                    ctx["type"] = "playlist"

                            # Check Multi-part
                            if data.get("videos", 1) > 1:
                                ctx["is_multi_part"] = True
                finally:
                    self._rate_limiter.release()
            except Exception as e:
                logger.warning("Failed to resolve API context for %s: %s", ctx["bvid"], e)

        return ctx

    async def get_videos_from_html(self, url: str) -> List[Dict]:
        """
        TIER 0: Trích xuất video từ window.__INITIAL_STATE__ trong HTML trang.
        Hỗ trợ:
        - ugc_season (Tuyển tập/Bộ phim): episodes trong sections
        - Multi-part: pages trong videoData
        Phát hiện phân trang qua ``page`` param, loop fetch tất cả các trang.
        Không cần Cookie, không bị block API.
        """
        try:
            tier_config = await get_bilibili_tier_config()
            account = await self._bili_service.get_account_for_task(min_tier=tier_config["source_scan"])
            cookies = {}
            if account:
                data = account.get("data")
                if isinstance(data, dict):
                    cookies = {str(k): str(v) for k, v in data.items() if k and v}

            seen_bvids: set = set()
            all_videos: List[Dict] = []
            page_num = 1
            max_pages = 50

            while page_num <= max_pages:
                page_url = f"{url}&pn={page_num}" if "?" in url else f"{url}?pn={page_num}" if page_num > 1 else url

                async with httpx.AsyncClient(headers=self.headers, cookies=cookies, timeout=15, follow_redirects=True) as client:
                    resp = await client.get(page_url if page_num > 1 else url)
                    html = resp.text

                match = re.search(r'window\.__INITIAL_STATE__\s*=\s*(\{.*?\});', html, re.DOTALL)
                if not match:
                    if page_num == 1:
                        logger.warning("Tier 0: INITIAL_STATE not found in page HTML")
                        return []
                    break  # No more pages

                state = json.loads(match.group(1))
                state_err = state.get("error")
                if isinstance(state_err, dict) and state_err.get("trueCode") in {-404, 62002}:
                    raise ScraperUnavailableError(f"Bilibili source unavailable (code={state_err['trueCode']})")
                video_data = state.get("videoData", {})

                # Case A: UGC Season (Bộ phim/Tuyển tập)
                ugc_season = video_data.get("ugc_season", {})
                if ugc_season:
                    season_title = ugc_season.get("title") or video_data.get("title", "")
                    sections = ugc_season.get("sections", [])
                    ep_num = len(all_videos) + 1
                    new_count = 0
                    for section in sections:
                        for ep in section.get("episodes", []):
                            bvid = ep.get("bvid")
                            if not bvid or bvid in seen_bvids:
                                continue
                            seen_bvids.add(bvid)
                            arc = ep.get("arc", {}) or {}
                            page = ep.get("page", {}) or {}
                            dur = int(page.get("duration") or arc.get("duration") or 0)
                            all_videos.append({
                                "bvid": bvid,
                                "title": ep.get("title", "") or arc.get("title", ""),
                                "series_title": season_title,
                                "url": f"https://www.bilibili.com/video/{bvid}",
                                "episode": ep_num,
                                "identity": bvid,
                                "duration": dur,
                                "thumbnail": arc.get("pic", ""),
                            })
                            ep_num += 1
                            new_count += 1
                    # UGC season sections usually contain all episodes in one page
                    if all_videos:
                        logger.info("Tier 0 HTML ugc_season: found %d episodes", len(all_videos))
                        return all_videos

                # Case B: Multi-part (Nhiều P trong 1 BVID)
                pages = video_data.get("pages", [])
                if pages:
                    bvid = video_data.get("bvid")
                    main_title = video_data.get("title", "")
                    new_count = 0
                    for pg in pages:
                        p_num = pg.get("page", len(all_videos) + 1)
                        # Chuẩn hoá identity: bare BVID và dạng ?p=1 trỏ cùng bare BVID
                        identity = f"{bvid}?p={p_num}" if (len(pages) > 1 and p_num > 1) else bvid
                        if identity in seen_bvids:
                            continue
                        seen_bvids.add(identity)
                        dur = int(pg.get("duration") or 0)
                        all_videos.append({
                            "bvid": bvid,
                            "title": pg.get("part", f"P{p_num}"),
                            "series_title": main_title,
                            "url": f"https://www.bilibili.com/video/{bvid}?p={p_num}",
                            "episode": p_num,
                            "identity": identity,
                            "duration": dur,
                        })
                        new_count += 1
                    if new_count == 0:
                        break  # No new videos on this page, stop

                # Check for pagination: look for "page" info or has_more in state
                page_info = state.get("page", {}) or {}
                has_more = state.get("has_more") or page_info.get("has_more")
                if not has_more:
                    break

                page_num += 1

            if all_videos:
                logger.info("Tier 0 HTML paginated: found %d videos across %d pages", len(all_videos), page_num)
                return all_videos

        except ScraperUnavailableError:
            raise
        except Exception as e:
            logger.warning("Tier 0 HTML extraction failed for %s: %s", url, e)

        return []


    async def get_multi_part_videos(self, bvid: str) -> List[Dict]:
        """
        TIER 1: Lấy danh sách các tập (P) qua pagelist API.
        """
        videos = []
        try:
            await self._rate_limiter.acquire()
            try:
                async with httpx.AsyncClient(headers=self.headers, timeout=10) as client:
                    resp = await client.get(f"https://api.bilibili.com/x/player/pagelist?bvid={bvid}")
                    if resp.status_code == 429:
                        logger.warning("bilibili rate limit during pagelist fetch")
                        return videos
                    if resp.status_code == 200:
                        data = resp.json().get("data", [])
                        for i, item in enumerate(data):
                            p_num = item.get("page", i + 1)
                            part_title = item.get("part", f"P{p_num}")
                            dur = int(item.get("duration") or 0)
                            videos.append({
                                "bvid": bvid,
                                "title": part_title,
                                "url": f"https://www.bilibili.com/video/{bvid}?p={p_num}",
                                "episode": p_num,
                                "identity": f"{bvid}?p={p_num}" if (len(data) > 1 and p_num > 1) else bvid,
                                "duration": dur,
                            })
                if videos:
                    logger.info("Tier 1 pagelist API: found %d parts for %s", len(videos), bvid)
            finally:
                self._rate_limiter.release()
        except Exception as e:
            logger.warning("Tier 1 pagelist API failed for %s: %s", bvid, e)
        return videos

    async def _get_space_list_videos(self, mid: str, sid: str) -> List[Dict] | None:
        """Fetch episodes from a Bilibili space list (season or series)."""
        season_url = "https://api.bilibili.com/x/polymer/web-space/seasons_archives_list"
        series_url = "https://api.bilibili.com/x/polymer/web-space/series_archives_list"
        is_season = True
        confirmed_empty = False
        async with httpx.AsyncClient(headers=self.headers, timeout=15) as client:
            for attempt in range(2):
                endpoint = season_url if is_season else series_url
                id_key = "season_id" if is_season else "series_id"
                videos: List[Dict] = []
                page_num = 1
                page_size = 30
                total = None
                while page_num <= 50:
                    params = {
                        "mid": mid,
                        id_key: sid,
                        "page_num": page_num,
                        "page_size": page_size,
                        "sort_reverse": "false",
                    }
                    try:
                        resp = await client.get(endpoint, params=params)
                    except Exception as exc:
                        logger.warning("Bilibili space list API request failed: %s", exc)
                        break
                    if resp.status_code == 429:
                        await self._rate_limiter.wait_on_429(attempt)
                        continue
                    if resp.status_code != 200:
                        break
                    payload = resp.json()
                    if payload.get("code") != 0:
                        logger.info(
                            "Bilibili %s list %s unavailable: %s",
                            "season" if is_season else "series", sid, payload.get("message"),
                        )
                        break
                    data = payload.get("data") or {}
                    archives = data.get("archives")
                    if not isinstance(archives, list):
                        break
                    if page_num == 1 and not archives:
                        confirmed_empty = True
                    page = data.get("page") or {}
                    total = int(page.get("total") or 0) or None
                    series_title = (data.get("meta") or {}).get("title") or ""
                    for arc in archives:
                        bvid = arc.get("bvid")
                        if not bvid:
                            continue
                        videos.append({
                            "bvid": bvid,
                            "title": arc.get("title") or "",
                            "series_title": series_title,
                            "url": f"https://www.bilibili.com/video/{bvid}",
                            "episode": len(videos) + 1,
                            "identity": bvid,
                            "duration": int(arc.get("duration") or 0),
                            "thumbnail": arc.get("pic") or "",
                        })
                    if not archives or (total is not None and len(videos) >= total) or len(archives) < page_size:
                        break
                    page_num += 1
                if videos:
                    logger.info("Bilibili space list %s: found %d episodes", sid, len(videos))
                    return videos
                if is_season:
                    is_season = False
                    continue
                break
        return [] if confirmed_empty else None

    async def discover_videos(self, url: str) -> List[Dict]:
        """
        Quy trình khám phá video theo chiến lược Tier:
        - Tier 0: HTML INITIAL_STATE (bao phủ ugc_season + multi-part)
        - Tier 1: pagelist API (chỉ multi-part đơn thuần)
        - Tier 2: Browser Scraper fallback
        """
        ctx = await self.resolve_source_context(url)

        # Space list pages do not expose INITIAL_STATE; query the public API.
        if re.search(r"space\.bilibili\.com/(?:[a-z]{2}/)?\d+/lists(?:/|\?|$)", url or "") and ctx.get("sid") and ctx.get("mid"):
            space_videos = await self._get_space_list_videos(ctx["mid"], ctx["sid"])
            if space_videos is not None:
                return space_videos

        # --- TIER 0: HTML INITIAL_STATE (Nhanh nhất, không bị block) ---
        videos = await self.get_videos_from_html(url)
        if videos:
            return videos

        # 1. Fallback cho Multi-part
        if ctx["is_multi_part"] and ctx["bvid"]:
            videos = await self.get_multi_part_videos(ctx["bvid"])
            if videos:
                return videos

        # --- TIER 2: Browser Scraper (Vạn bất đắc dĩ) ---
        logger.info("Falling back to Tier 2 Browser Scraper for URL: %s", url)
        try:
            # One browser instance per fallback: a timed-out thread must not
            # share its browser/profile with the next source.
            scraper = BilibiliScraperService()
            raw_videos = await asyncio.wait_for(asyncio.to_thread(scraper.get_playlist_videos, url), timeout=60)
            for v in raw_videos:
                ident = v.get("identity") or v.get("bvid")
                if ident:
                    v["identity"] = re.sub(r"\?p=1$", "", str(ident))
                else:
                    v["identity"] = v.get("bvid")
            return raw_videos
        except ScraperUnavailableError:
            # A broken page is not an empty source. Let the watcher record a
            # source error and retry instead of updating last_scan.
            raise
        except Exception as exc:
            raise ScraperUnavailableError(f"Browser playlist scan failed ({type(exc).__name__})") from exc

    def _url_requests_series(self, url: str) -> bool:
        return bool(re.search(r"(?:[?&]sid=|/lists/|/series/)", url))

    def _single_bv_video(self, videos: List[Dict], bvid: str) -> List[Dict]:
        for video in videos:
            if video.get("bvid") == bvid:
                selected = dict(video)
                selected["episode"] = 1
                selected["identity"] = selected.get("identity") or bvid
                return [selected]
        return [{"bvid": bvid, "title": "", "url": f"https://www.bilibili.com/video/{bvid}", "episode": 1, "identity": bvid}]
