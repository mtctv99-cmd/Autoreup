import logging
import time
import re
import json
import os
from typing import List, Dict, Optional
from DrissionPage import ChromiumOptions, ChromiumPage
from pathlib import Path

logger = logging.getLogger(__name__)


class ScraperUnavailableError(RuntimeError):
    """The playlist page rendered but its container never appeared.

    Distinct from an empty playlist: callers must surface this as a source
    error instead of treating it as "no new videos" and postponing the scan.
    """

class BilibiliScraperService:
    """
    Tier 2 Scraper: Sử dụng trình duyệt tự động hóa để lấy danh sách video.
    Kết hợp soi giao diện (UI) và bóc tách JSON để đảm bảo độ chính xác 100%.
    """

    def __init__(self, profile_name: str = "default"):
        self.profile_name = profile_name
        self.profile_dir = None
        self.page = None

    def _init_browser(self):
        if self.page:
            return
        import tempfile
        try:
            self.profile_dir = tempfile.mkdtemp(prefix=f"bilibili_scraper_{self.profile_name}_")
        except Exception as e:
            logger.error("Failed to create temp profile dir: %s", e)
            raise
        co = ChromiumOptions()
        co.set_user_data_path(self.profile_dir)
        co.headless(True)
        co.auto_port()
        co.set_timeouts(base=5, page_load=20, script=10)
        co.set_argument('--mute-audio')
        co.set_argument('--no-sandbox')
        try:
            self.page = ChromiumPage(co)
            logger.info("Browser Scraper initialized (Headless)")
        except Exception as e:
            logger.error("Failed to init browser: %s", e)
            if self.profile_dir and os.path.exists(self.profile_dir):
                import shutil
                shutil.rmtree(self.profile_dir, ignore_errors=True)
            raise

    def close(self):
        if self.page:
            try:
                self.page.quit()
            except Exception:
                logger.debug("bilibili_scraper: page.quit() failed")
            self.page = None
        if self.profile_dir and os.path.exists(self.profile_dir):
            try:
                import shutil
                shutil.rmtree(self.profile_dir, ignore_errors=True)
            except Exception:
                pass
            self.profile_dir = None

    def get_playlist_videos(self, url: str, max_count: int = 100) -> List[Dict[str, str]]:
        """
        Quét danh sách video: Chỉ lấy những gì hiển thị trong khung Playlist chính.
        """
        try:
            self._init_browser()
            videos = []

            logger.info("Scraping playlist with UI-JSON hybrid logic: %s", url)
            self.page.get(url)
            time.sleep(5)

            # Ưu tiên bóc tách trực tiếp window.__INITIAL_STATE__ từ runtime DOM
            try:
                state_json = self.page.run_js("return window.__INITIAL_STATE__;")
                if isinstance(state_json, dict):
                    video_data = state_json.get("videoData", {}) or {}
                    title = video_data.get("title", "")
                    bvid = video_data.get("bvid", "")

                    # Case A: UGC Season
                    ugc_season = video_data.get("ugc_season", {}) or {}
                    sections = ugc_season.get("sections", []) if ugc_season else (state_json.get("sections") or [])
                    if sections:
                        all_episodes = []
                        for section in sections:
                            all_episodes.extend(section.get("episodes", []))
                        for ep in all_episodes:
                            ep_bvid = ep.get("bvid")
                            if not ep_bvid:
                                continue
                            videos.append({
                                "bvid": ep_bvid,
                                "title": ep.get("title") or title,
                                "url": f"https://www.bilibili.com/video/{ep_bvid}",
                                "identity": ep_bvid,
                            })
                            if len(videos) >= max_count:
                                break
                        if videos:
                            logger.info("Successfully extracted %d episodes from window.__INITIAL_STATE__ (UGC Season)", len(videos))
                            return videos

                    # Case B: Multi-part pages
                    pages = video_data.get("pages", [])
                    if len(pages) > 1 and bvid:
                        for p in pages:
                            p_num = p.get("page", 1)
                            videos.append({
                                "bvid": bvid,
                                "title": p.get("part", f"P{p_num}"),
                                "url": f"https://www.bilibili.com/video/{bvid}?p={p_num}",
                                "episode": p_num,
                                "identity": f"{bvid}?p={p_num}",
                            })
                            if len(videos) >= max_count:
                                break
                        if videos:
                            logger.info("Successfully extracted %d multi-part pages from window.__INITIAL_STATE__", len(videos))
                            return videos
            except Exception as e:
                logger.debug("bilibili_scraper: error extracting from window.__INITIAL_STATE__: %s", e)

            # 1. Tìm khung chứa Playlist (Container)
            container = None
            selectors = [
                '.video-pod__body', 
                '.video-pod', 
                '.video-sections-content_list', 
                '.video-episode-list',
                '.multi-page-list'
            ]
            
            for selector in selectors:
                try:
                    container = self.page.ele(selector, timeout=2)
                    if container:
                        logger.info("Found playlist container: %s", selector)
                        break
                except Exception:
                    logger.debug("bilibili_scraper: selector %s not found", selector)
                    continue

            if not container:
                logger.error("Could not find playlist container after timeout.")
                raise ScraperUnavailableError("Playlist container not found")

            # Đợi các item tải xong
            try:
                container.ele('.video-pod__item', timeout=5) or container.ele('.video-episode-card', timeout=5)
            except Exception:
                logger.debug("bilibili_scraper: container item not found")

            # 2. Lấy danh sách ID (data-key) trực tiếp từ các thẻ TRONG container
            items = container.eles('.video-pod__item') or container.eles('.video-episode-card')
            display_ids = [item.attr('data-key') or item.attr('data-cid') for item in items if item.attr('data-key') or item.attr('data-cid')]
            logger.info("UI scan confirmed %d items in playlist container", len(display_ids))
            
            if not display_ids:
                raise ScraperUnavailableError("Playlist items did not load or have no IDs")

            # 3. Bóc tách JSON window.__INITIAL_STATE__
            html = self.page.html
            state_match = re.search(r'window\.__INITIAL_STATE__\s*=\s*(\{.*?\});', html)
            if state_match:
                try:
                    state_json = json.loads(state_match.group(1))
                    sections = state_json.get("sections", []) or state_json.get("videoData", {}).get("sections", [])
                    
                    all_episodes = []
                    for section in sections:
                        all_episodes.extend(section.get("episodes", []))
                    
                    # Đối chiếu 15 ID từ giao diện với kho dữ liệu JSON
                    for cid in display_ids:
                        ep = next((e for e in all_episodes if str(e.get("id")) == str(cid) or str(e.get("cid")) == str(cid)), None)
                        if ep:
                            videos.append({
                                "bvid": ep.get("bvid"),
                                "title": ep.get("title") or f"Tập {cid}",
                                "url": f"https://www.bilibili.com/video/{ep.get('bvid')}"
                            })
                        if len(videos) >= max_count: break
                            
                    if videos:
                        logger.info("Successfully resolved %d videos from playlist", len(videos))
                        return videos
                except Exception as je:
                    logger.error("JSON parse error: %s", je)

            # 4. Fallback cuối cùng
            logger.warning("JSON match failed, falling back to href extraction")
            for item in items[:max_count]:
                try:
                    link_el = item.ele('tag:a') or item
                    href = link_el.attr('href')
                    if href:
                        bv_match = re.search(r'BV[a-zA-Z0-9]{10}', href)
                        if bv_match:
                            bvid = bv_match.group(0)
                            videos.append({
                                "bvid": bvid,
                                "title": item.text.split('\n')[0],
                                "url": f"https://www.bilibili.com/video/{bvid}"
                            })
                except Exception:
                    logger.debug("Fallback href extraction failed for item", exc_info=True)
                    
            if not videos:
                raise ScraperUnavailableError("Playlist items could not be resolved")
        except ScraperUnavailableError:
            raise
        except Exception as e:
            raise ScraperUnavailableError(f"Browser playlist scan failed ({type(e).__name__})") from e
        finally:
            self.close()
        return videos
