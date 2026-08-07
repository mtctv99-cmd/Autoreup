import logging
import time
import re
import json
import os
from typing import List, Dict, Optional
from DrissionPage import ChromiumOptions, ChromiumPage
from pathlib import Path

logger = logging.getLogger(__name__)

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
        co.set_argument('--headless=new')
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
        self._init_browser()
        try:
            videos = []

            logger.info("Scraping playlist with UI-JSON hybrid logic: %s", url)
            self.page.get(url)
            time.sleep(5)
            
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
                    container = self.page.ele(selector, timeout=10)
                    if container:
                        logger.info("Found playlist container: %s", selector)
                        break
                except Exception:
                    logger.debug("bilibili_scraper: selector %s not found", selector)
                    continue

            if not container:
                logger.error("Could not find playlist container after timeout.")
                return []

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
                return []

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
                    
        except Exception as e:
            logger.error("Scraping error: %s", e)
            videos = []
        finally:
            self.close()
        return videos
