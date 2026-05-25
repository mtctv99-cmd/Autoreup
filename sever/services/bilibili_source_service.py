import logging
import re
import httpx
import asyncio
import json
from typing import List, Dict, Optional

from sever.config.runtime_settings import get_bilibili_tier_config
from sever.services.bilibili_scraper_service import BilibiliScraperService
from sever.services.bilibili_service import BilibiliService

logger = logging.getLogger(__name__)

class BilibiliSourceService:
    """
    Service xử lý tìm kiếm và khám phá video từ Bilibili.
    Sử dụng chiến lược Tier:
    - Tier 0: HTML __INITIAL_STATE__ (nhanh, không cần cookie, không bị block)
    - Tier 1: Raw API (httpx) - Pagelist cho multi-part
    - Tier 2: Browser Scraper (Vạn bất đắc dĩ)
    """

    def __init__(self):
        self.scraper = BilibiliScraperService()
        self._bili_service = BilibiliService()
        self.headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
            "Referer": "https://www.bilibili.com/"
        }

    async def resolve_source_context(self, url: str) -> Dict:
        """
        Phân tích URL để xác định loại nguồn.
        """
        ctx = {
            "type": "unknown",
            "bvid": None,
            "sid": None,
            "mid": None,
            "url": url,
            "is_multi_part": False
        }

        # 1. Detect BVID
        bv_match = re.search(r"BV[a-zA-Z0-9]{10}", url)
        if bv_match:
            ctx["bvid"] = bv_match.group(0)
            ctx["type"] = "video"

        # 2. Detect Series/Collection ID (sid)
        sid_match = re.search(r"(?:sid=|/lists/|/series/)(\d+)", url)
        if sid_match:
            ctx["sid"] = sid_match.group(1)
            ctx["type"] = "playlist"

        # 3. Detect User Space (mid) - Giữ lại mid để metadata nhưng không coi là playlist
        mid_match = re.search(r"space\.bilibili\.com/(\d+)", url)
        if mid_match:
            ctx["mid"] = mid_match.group(1)

        # 4. Kiểm tra đặc tính Video (Multi-part vs Season) qua API
        if ctx["bvid"]:
            try:
                async with httpx.AsyncClient(headers=self.headers, timeout=10) as client:
                    resp = await client.get(f"https://api.bilibili.com/x/web-interface/view?bvid={ctx['bvid']}")
                    if resp.status_code == 200:
                        data = resp.json().get("data", {})
                        ctx["mid"] = str(data.get("owner", {}).get("mid"))

                        # Check UGC Season
                        ugc_season = data.get("ugc_season", {})
                        if ugc_season:
                            ctx["sid"] = str(ugc_season.get("id"))
                            ctx["type"] = "playlist"

                        # Check Multi-part
                        if data.get("videos", 1) > 1:
                            ctx["is_multi_part"] = True
                            if ctx["type"] == "video":
                                ctx["type"] = "playlist"
            except Exception as e:
                logger.warning("Failed to resolve API context for %s: %s", ctx["bvid"], e)

        return ctx

    async def get_videos_from_html(self, url: str) -> List[Dict]:
        """
        TIER 0: Trích xuất video từ window.__INITIAL_STATE__ trong HTML trang.
        Hỗ trợ:
        - ugc_season (Tuyển tập/Bộ phim): episodes trong sections
        - Multi-part: pages trong videoData
        Không cần Cookie, không bị block API.
        """
        try:
            tier_config = await get_bilibili_tier_config()
            account = await self._bili_service.get_account_for_task(min_tier=tier_config["source_scan"])
            cookies = {}
            if account:
                data = account.get("data")
                if isinstance(data, dict):
                    # Expecting 'cookie' string in data
                    cookie_str = data.get("cookie", "")
                    if cookie_str:
                        cookies = {c.split("=")[0].strip(): c.split("=")[1].strip() for c in cookie_str.split(";") if "=" in c}

            async with httpx.AsyncClient(headers=self.headers, cookies=cookies, timeout=15, follow_redirects=True) as client:
                resp = await client.get(url)
                html = resp.text

            match = re.search(r'window\.__INITIAL_STATE__\s*=\s*(\{.*?\});', html, re.DOTALL)
            if not match:
                logger.warning("Tier 0: INITIAL_STATE not found in page HTML")
                return []

            state = json.loads(match.group(1))
            video_data = state.get("videoData", {})

            # Case A: UGC Season (Bộ phim/Tuyển tập)
            ugc_season = video_data.get("ugc_season", {})
            if ugc_season:
                sections = ugc_season.get("sections", [])
                videos = []
                ep_num = 1
                for section in sections:
                    for ep in section.get("episodes", []):
                        bvid = ep.get("bvid")
                        if not bvid:
                            continue
                        videos.append({
                            "bvid": bvid,
                            "title": ep.get("title", ""),
                            "url": f"https://www.bilibili.com/video/{bvid}",
                            "episode": ep_num,
                            "identity": bvid,
                            "thumbnail": ep.get("arc", {}).get("pic", ""),
                        })
                        ep_num += 1
                if videos:
                    logger.info("✅ Tier 0 HTML ugc_season: found %d episodes", len(videos))
                    return videos

            # Case B: Multi-part (Nhiều P trong 1 BVID)
            pages = video_data.get("pages", [])
            if len(pages) > 1:
                bvid = video_data.get("bvid")
                videos = []
                for pg in pages:
                    p_num = pg.get("page", len(videos) + 1)
                    videos.append({
                        "bvid": bvid,
                        "title": pg.get("part", f"P{p_num}"),
                        "url": f"https://www.bilibili.com/video/{bvid}?p={p_num}",
                        "episode": p_num,
                        "identity": f"{bvid}?p={p_num}",
                    })
                if videos:
                    logger.info("✅ Tier 0 HTML multi-part: found %d pages", len(videos))
                    return videos

        except Exception as e:
            logger.warning("Tier 0 HTML extraction failed for %s: %s", url, e)

        return []


    async def get_multi_part_videos(self, bvid: str) -> List[Dict]:
        """
        TIER 1: Lấy danh sách các tập (P) qua pagelist API.
        """
        videos = []
        try:
            async with httpx.AsyncClient(headers=self.headers, timeout=10) as client:
                resp = await client.get(f"https://api.bilibili.com/x/player/pagelist?bvid={bvid}")
                if resp.status_code == 200:
                    data = resp.json().get("data", [])
                    for i, item in enumerate(data):
                        p_num = item.get("page", i + 1)
                        part_title = item.get("part", f"P{p_num}")
                        videos.append({
                            "bvid": bvid,
                            "title": part_title,
                            "url": f"https://www.bilibili.com/video/{bvid}?p={p_num}",
                            "episode": p_num,
                            "identity": f"{bvid}?p={p_num}" if len(data) > 1 else bvid
                        })
            if videos:
                logger.info("✅ Tier 1 pagelist API: found %d parts for %s", len(videos), bvid)
        except Exception as e:
            logger.warning("Tier 1 pagelist API failed for %s: %s", bvid, e)
        return videos

    async def discover_videos(self, url: str) -> List[Dict]:
        """
        Quy trình khám phá video theo chiến lược Tier:
        - Tier 0: HTML INITIAL_STATE (bao phủ ugc_season + multi-part)
        - Tier 1: pagelist API (chỉ multi-part đơn thuần)
        - Tier 2: Browser Scraper fallback
        """
        ctx = await self.resolve_source_context(url)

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
        raw_videos = await asyncio.to_thread(self.scraper.get_playlist_videos, url)
        for v in raw_videos:
            if "identity" not in v:
                v["identity"] = v.get("bvid")
        return raw_videos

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
