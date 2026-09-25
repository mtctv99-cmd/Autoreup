import asyncio
import json
import logging
import os
import random
import shutil
import socket
from typing import Dict, List, Optional

import requests

from sever.workers.downloader.utils import calculate_tier_timeouts, monitor_process
from sever.workers.downloader.strategies.base import BaseDownloadStrategy

try:
    import psutil
except Exception:  # pragma: no cover - optional runtime dependency
    psutil = None


def _to_int(value) -> int:
    try:
        return int(float(value))
    except Exception:
        logger.debug("browser: _to_int conversion failed")
        return 0


def _load_cookies_from_path(cookie_path: Optional[str], logger: logging.Logger) -> List[Dict]:
    """Load cookies from JSON list or Netscape txt format."""
    if not cookie_path or not os.path.exists(cookie_path):
        return []

    try:
        with open(cookie_path, "r", encoding="utf-8") as f:
            raw = f.read().strip()
    except Exception:
        logger.error(f"  ⚠️ Failed to read cookie file {cookie_path}", exc_info=True)
        return []

    if not raw:
        return []

    cookies: List[Dict] = []

    # Try JSON format first
    try:
        payload = json.loads(raw)
        if isinstance(payload, dict) and isinstance(payload.get("cookies"), list):
            payload = payload.get("cookies", [])

        if isinstance(payload, list):
            for item in payload:
                if not isinstance(item, dict):
                    continue

                name = str(item.get("name", "")).strip()
                value = str(item.get("value", ""))
                if not name:
                    continue

                cookies.append({
                    "domain": str(item.get("domain", "")).strip(),
                    "path": str(item.get("path", "/")).strip() or "/",
                    "secure": bool(item.get("secure", False)),
                    "expiry": _to_int(item.get("expiry", item.get("expires", 0))),
                    "name": name,
                    "value": value,
                })
    except json.JSONDecodeError:
        pass

    # Fallback: Netscape format
    if not cookies:
        for line in raw.splitlines():
            text = line.strip()
            if not text or text.startswith("#"):
                continue
            parts = text.split("\t")
            if len(parts) < 7:
                continue

            cookies.append({
                "domain": parts[0].strip(),
                "path": parts[2].strip() or "/",
                "secure": parts[3].strip().upper() == "TRUE",
                "expiry": _to_int(parts[4].strip()),
                "name": parts[5].strip(),
                "value": parts[6].strip(),
            })

    if cookies:
        logger.info(f"  🍪 Loaded {len(cookies)} cookies from {os.path.basename(cookie_path)}")

    return cookies


def _build_cookie_header(cookies: List[Dict]) -> str:
    cookie_map: Dict[str, str] = {}
    for cookie in cookies:
        name = str(cookie.get("name", "")).strip()
        if not name:
            continue
        cookie_map[name] = str(cookie.get("value", ""))

    return "; ".join([f"{k}={v}" for k, v in cookie_map.items()])


def _inject_cookies_to_page(page, cookies: List[Dict], logger: logging.Logger) -> None:
    if not page or not cookies:
        return

    try:
        page.set.cookies(cookies)
        logger.info(f"  🍪 Injected {len(cookies)} cookies into browser session")
        return
    except Exception:
        logger.debug("browser: failed to inject cookies in bulk, trying individually")

    injected = 0
    for cookie in cookies:
        try:
            page.set.cookies(cookie)
            injected += 1
        except Exception:
            logger.debug("browser: failed to inject individual cookie")
            continue

    if injected > 0:
        logger.info(f"  🍪 Injected {injected} cookies into browser session")


def _find_available_debug_port(start: int = 9222, end: int = 9999, exclude: Optional[set[int]] = None) -> int:
    """Pick a free localhost port for Chrome remote debugging."""
    exclude = exclude or set()
    ports = list(range(start, end + 1))
    random.shuffle(ports)
    for port in ports:
        if port in exclude:
            continue
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            if s.connect_ex(("127.0.0.1", port)) != 0:
                return port
    raise RuntimeError(f"No free debug port available in range {start}-{end}")


def _cleanup_zombie_browser_for_port(port: int, logger: logging.Logger) -> int:
    """
    Kill stale browser processes that still reserve a specific remote-debugging port.
    """
    if psutil is None:
        return 0
    killed = 0
    for proc in psutil.process_iter(["pid", "name", "cmdline"]):
        try:
            cmd = " ".join(proc.info.get("cmdline") or [])
            if f"--remote-debugging-port={port}" not in cmd:
                continue
            proc.terminate()
            try:
                proc.wait(timeout=2)
            except psutil.TimeoutExpired:
                proc.kill()
            killed += 1
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess, OSError):
            continue
    if killed:
        logger.warning(f"  🧹 Killed {killed} stale browser process(es) on debug port {port}")
    return killed


def resolve_browser_path(logger: logging.Logger | None = None) -> str | None:
    candidates = [
        os.environ.get("SEVER_BROWSER_PATH"),
        os.environ.get("CHROME_PATH"),
        os.environ.get("CHROMIUM_PATH"),
        shutil.which("google-chrome"),
        shutil.which("google-chrome-stable"),
        shutil.which("chromium"),
        shutil.which("chromium-browser"),
    ]
    for candidate in candidates:
        if candidate and os.path.exists(candidate):
            return candidate
    if logger:
        logger.info("No explicit Chrome/Chromium executable found; using DrissionPage default browser resolution")
    return None


class DrissionPageStrategy(BaseDownloadStrategy):
    def __init__(self, project_root: str, share_dir: str, scraper, logger=None):
        super().__init__(project_root, share_dir, logger)
        self.scraper = scraper

    async def download(self, video_url: str, output_dir: str, **kwargs) -> Optional[str]:
        """Fallback: Use Browser Sniffing (DrissionPage) to get direct stream links"""
        if not self.scraper:
            return None

        self.logger.info(f"Attempting download with DrissionPage Sniffing: {video_url}")

        estimated_duration = kwargs.get("estimated_duration")
        total_timeout, stall_timeout = calculate_tier_timeouts(
            "drission_sniff", estimated_duration
        )
        self.logger.info(
            f"  ⏱️ Timeout profile (Drission Sniff): total={total_timeout}s, stall={stall_timeout}s"
        )

        cookie_path = kwargs.get("cookie_path")
        cookie_items = _load_cookies_from_path(cookie_path, self.logger)
        cookie_header = _build_cookie_header(cookie_items)

        try:
            # 0. Fetch Metadata (Thumbnail)
            try:
                metadata = await asyncio.to_thread(
                    self.scraper.get_video_metadata,
                    video_url
                )
                if metadata and metadata.get("thumbnail"):
                    thumb_url = metadata["thumbnail"]
                    thumb_path = os.path.join(output_dir, "cover.jpg")
                    self.logger.info(f"  🖼️ Downloading thumbnail: {thumb_url}")

                    # Download thumbnail
                    resp = await asyncio.to_thread(requests.get, thumb_url, timeout=10)
                    if resp.status_code == 200:
                        with open(thumb_path, "wb") as f:
                            f.write(resp.content)
                        self.logger.info(f"  ✅ Thumbnail saved: {thumb_path}")
            except Exception as e:
                self.logger.warning(f"  ⚠️ Failed to download thumbnail: {e}")

            # 1. Sniff streams
            streams = await asyncio.to_thread(
                self.scraper.get_video_stream_url,
                video_url,
                use_proxy=False  # Force disable proxy for sniffing
            )

            if not streams:
                self.logger.warning("  ⚠️ Sniffing returned no streams")
                return None

            video_streams = streams.get("video", [])
            audio_streams = streams.get("audio", [])

            if not video_streams:
                self.logger.warning("  ⚠️ No video streams found")
                return None

            # Pick best streams (first one is best quality)
            best_video = video_streams[0]
            best_audio = audio_streams[0] if audio_streams else None

            self.logger.info(f"  Found video stream: {best_video['url'][:50]}...")
            if best_audio:
                self.logger.info(f"  Found audio stream: {best_audio['url'][:50]}...")

            # 2. Download using ffmpeg with headers

            def build_headers_str(headers, video_url):
                allowed_keys = ["user-agent", "cookie", "origin"]
                h_str = ""
                for k, v in headers.items():
                    if k.lower() in allowed_keys:
                        h_str += f"{k}: {v}\r\n"

                if cookie_header:
                    h_str += f"Cookie: {cookie_header}\r\n"

                # Force Referer
                h_str += f"Referer: {video_url}\r\n"
                return h_str

            video_headers = build_headers_str(best_video['headers'], video_url)

            output_path = os.path.join(output_dir, "video_sniffed.mp4")

            ffmpeg_exe = self.get_ffmpeg_path()
            cmd = [ffmpeg_exe, "-y"]

            # Input Video with reconnection resilience
            cmd.extend(["-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "5", "-headers", video_headers, "-i", best_video['url']])

            # Input Audio (if exists)
            if best_audio:
                audio_headers = build_headers_str(best_audio['headers'], video_url)
                cmd.extend(["-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "5", "-headers", audio_headers, "-i", best_audio['url']])

            # Map and Copy
            if best_audio:
                cmd.extend(["-c:v", "copy", "-c:a", "copy", output_path])
            else:
                cmd.extend(["-c", "copy", output_path])

            self.logger.info("  Executing FFmpeg download...")
            import subprocess
            ffmpeg_env = dict(os.environ)
            ffmpeg_env.pop("LD_LIBRARY_PATH", None)
            process = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=ffmpeg_env,
            )

            # Smart timeout for FFmpeg
            try:
                await monitor_process(
                    process,
                    stall_timeout=stall_timeout,
                    total_timeout=total_timeout,
                    log_prefix="  [FFmpeg]",
                    check_path=output_path,
                )
            except asyncio.TimeoutError:
                self.logger.warning(
                    f"  ⚠️ FFmpeg timed out (Stall: {stall_timeout}s, Total: {total_timeout}s)"
                )
                return None

            if process.returncode != 0:
                self.logger.error("  ❌ FFmpeg download failed (non-zero exit)")
                return None

            if os.path.exists(output_path) and os.path.getsize(output_path) > 1024:
                self.logger.info("  ✅ DrissionPage Download succeeded!")
                return output_path

            return None

        except Exception as e:
            self.logger.error(f"  ❌ DrissionPage Sniffing exception: {e}")
            return None
        finally:
             # ✅ FIX: Close browser after sniffing to prevent auto-play/annoyance
             if self.scraper:
                 self.logger.info("  🔒 Closing sniffing browser...")
                 self.scraper.close()


class DrissionPageNetworkStrategy(BaseDownloadStrategy):
    """
    Alternative strategy using DrissionPage network interception.
    Replaces PlaywrightStrategy with DrissionPage equivalent.
    """

    def __init__(self, project_root: str, share_dir: str, logger=None):
        super().__init__(project_root, share_dir, logger)
        self.browser_path = resolve_browser_path(logger=self.logger)
        if self.browser_path:
            self.logger.info(f"✅ Using browser executable: {self.browser_path}")

    async def download(self, video_url: str, output_dir: str, **kwargs) -> Optional[str]:
        """Fallback: Use DrissionPage to intercept network and capture video streams"""

        # 🛡️ FIX: Ensure URL is valid and has protocol
        if video_url.startswith("ilibili.com"):
            video_url = "https://www.b" + video_url
        elif video_url.startswith("bilibili.com"):
            video_url = "https://www." + video_url
        elif not video_url.startswith("http"):
            video_url = "https://" + video_url

        self.logger.info(f"Attempting download with DrissionPage Network: {video_url}")

        estimated_duration = kwargs.get("estimated_duration")
        total_timeout, stall_timeout = calculate_tier_timeouts(
            "drission_network", estimated_duration
        )
        self.logger.info(
            f"  ⏱️ Timeout profile (Drission Network): total={total_timeout}s, stall={stall_timeout}s"
        )

        cookie_path = kwargs.get("cookie_path")
        cookie_items = _load_cookies_from_path(cookie_path, self.logger)
        cookie_header = _build_cookie_header(cookie_items)

        try:
            import time

            from DrissionPage import ChromiumOptions, ChromiumPage

            video_urls = []
            audio_urls = []
            all_media_urls = []

            # Use unified shared Bilibili profile for authenticated session
            from sever.config.static import get_bilibili_profile_name, get_browser_headless_mode

            profile_name = get_bilibili_profile_name()
            profile_path = os.path.join(
                self.project_root,
                "data",
                "browser_profiles",
                "system",
                "bilibili",
                profile_name,
            )

            # Setup browser options (read_file=False avoids falling back to fixed 9222 from configs.ini)
            co = ChromiumOptions(read_file=False)
            debug_port = _find_available_debug_port()
            co.set_local_port(debug_port)
            co.set_argument("--remote-debugging-address=127.0.0.1")
            self.logger.info(f"  📍 Drission debug port: {debug_port}")

            if os.path.exists(profile_path):
                self.logger.info(f"  🍪 Using browser profile: {profile_path}")
                co.set_user_data_path(profile_path)

            if self.browser_path and os.path.exists(self.browser_path):
                co.set_browser_path(self.browser_path)

            # Control headless mode via static config authority
            headless = get_browser_headless_mode()
            co.headless(headless)

            co.set_argument('--disable-blink-features=AutomationControlled')
            co.set_argument('--mute-audio')
            co.set_argument('--no-sandbox')
            co.set_argument('--disable-dev-shm-usage')
            co.set_argument('--no-proxy-server')

            # RAM Optimization: Disable images to save RAM and bandwidth
            co.set_argument('--blink-settings=imagesEnabled=false')

            temp_profile = None
            try:
                page = ChromiumPage(co)
            except Exception as launch_err:
                self.logger.warning(f"  ⚠️ Browser launch failed on port {debug_port}: {launch_err}")
                _cleanup_zombie_browser_for_port(debug_port, self.logger)
                retry_port = _find_available_debug_port(exclude={debug_port})
                co.set_local_port(retry_port)
                import tempfile
                try:
                    temp_profile = tempfile.mkdtemp(prefix="bilibili_downloader_")
                    co.set_user_data_path(temp_profile)
                    self.logger.info(f"  🔁 Retrying browser launch on port {retry_port} with temporary profile: {temp_profile}")
                except Exception as temp_err:
                    self.logger.error(f"  Failed to create temp profile: {temp_err}")
                page = ChromiumPage(co)

            try:
                if cookie_items:
                    _inject_cookies_to_page(page, cookie_items, self.logger)

                # RAM Optimization: Block CSS, fonts, and images (leaving only video/audio and JSON)
                page.set.blocked_urls(['*.jpg', '*.png', '*.webp', '*.gif', '*.css', '*.woff2', '*danmaku*'])

                # Start listening for media
                page.listen.start(targets=['.m4s', '.mp4', '.flv', 'bilivideo'])

                # Navigate to page
                self.logger.info("  🌐 Loading page...")
                page.get(video_url)
                await asyncio.sleep(3)

                # Try to start video playback
                self.logger.info("  ▶️ Trying to start video playback...")

                # Method 1: Click play button
                try:
                    play_selectors = [
                        ".bpx-player-ctrl-play",
                        ".bilibili-player-video-btn-start",
                        ".squirtle-video-start",
                        "video"
                    ]
                    for selector in play_selectors:
                        try:
                            element = page.ele(f'css:{selector}', timeout=2)
                            if element:
                                element.click()
                                self.logger.info(f"    Clicked: {selector}")
                                break
                        except Exception:
                            logger.debug("browser: element click failed for selector %s", selector)
                except Exception as e:
                    self.logger.warning(f"    Play click failed: {e}")

                # Wait for streams to be captured
                self.logger.info("  ⏳ Waiting for video streams (15s)...")
                packets = page.listen.wait(count=10, timeout=15)

                # Stop listening
                page.listen.stop()

                # Process captured packets
                if packets:
                    for packet in packets:
                        url = packet.url
                        all_media_urls.append(url)

                        # Bilibili video/audio detection.  Bilibili mirrors are
                        # not limited to bilivideo/upos-sz; some accounts are
                        # served via akamai/upos-hz mirrors.  Do not fall back
                        # to the first captured media URL blindly because that
                        # can pick tiny preview/ad segments and produce a
                        # 4-5s "successful" file.
                        if any(x in url for x in ['bilivideo.com', 'bilivideo.cn', 'upos-', 'akamaized.net']):
                            if '.m4s' in url:
                                if any(code in url for code in ('30280', '30232', '30216', '30250', '30251')):
                                    if len(audio_urls) == 0:
                                        audio_urls.append({
                                            "url": url,
                                            "headers": {"Referer": video_url}
                                        })
                                else:
                                    video_urls.append({
                                        "url": url,
                                        "headers": {"Referer": video_url}
                                    })

            finally:
                page.quit()
                if temp_profile and os.path.exists(temp_profile):
                    import shutil
                    shutil.rmtree(temp_profile, ignore_errors=True)

            # Debug: Show captured URLs
            self.logger.info(f"  📊 Captured {len(all_media_urls)} media URLs total")
            if all_media_urls:
                safe_list = list(all_media_urls)
                max_show = 5 if len(safe_list) > 5 else len(safe_list)
                for i in range(max_show):
                    url_str = str(safe_list[i])
                    self.logger.info(f"    [{i}] {url_str[:80]}...")

            if not video_urls and not all_media_urls:
                self.logger.warning("  ⚠️ DrissionPage: No video streams captured")
                return None

            if not video_urls and all_media_urls:
                self.logger.warning("  ⚠️ Captured media URLs but could not identify a Bilibili video stream; skipping Drission fallback")
                return None

            self.logger.info(f"  📹 Using {len(video_urls)} video, {len(audio_urls)} audio streams")

            # Pick streams
            best_video = video_urls[0]
            best_audio = audio_urls[0] if audio_urls else None

            # Download with ffmpeg
            output_path = os.path.join(output_dir, "video_drission.mp4")

            ffmpeg_exe = self.get_ffmpeg_path()
            cmd = [ffmpeg_exe, "-y"]

            # Add headers and reconnection resilience
            headers_str = f"Referer: {video_url}\r\nUser-Agent: Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/120.0.0.0\r\n"
            if cookie_header:
                headers_str += f"Cookie: {cookie_header}\r\n"
            cmd.extend(["-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "5", "-headers", headers_str, "-i", best_video['url']])

            if best_audio:
                cmd.extend(["-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "5", "-headers", headers_str, "-i", best_audio['url']])
                cmd.extend(["-map", "0:v", "-map", "1:a", "-c:v", "copy", "-c:a", "copy", output_path])
            else:
                cmd.extend(["-c", "copy", output_path])

            import subprocess
            self.logger.info("  📥 Downloading with FFmpeg...")
            ffmpeg_env = dict(os.environ)
            ffmpeg_env.pop("LD_LIBRARY_PATH", None)
            process = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=ffmpeg_env,
            )

            # Smart timeout for FFmpeg
            try:
                await monitor_process(
                    process,
                    stall_timeout=stall_timeout,
                    total_timeout=total_timeout,
                    log_prefix="  [FFmpeg]",
                    check_path=output_path,
                )
            except asyncio.TimeoutError:
                self.logger.warning(
                    f"  ⚠️ FFmpeg timed out (Stall: {stall_timeout}s, Total: {total_timeout}s)"
                )
                return None

            if process.returncode != 0:
                self.logger.error("  ❌ FFmpeg failed (non-zero exit)")
                return None

            if os.path.exists(output_path) and os.path.getsize(output_path) > 10240:  # >10KB
                self.logger.info("  ✅ DrissionPage download succeeded!")
                return output_path

            return None

        except Exception as e:
            self.logger.error(f"  ❌ DrissionPage exception: {e}")
            import traceback
            self.logger.error(traceback.format_exc())
            return None


# Backward compatibility alias
PlaywrightStrategy = DrissionPageNetworkStrategy
