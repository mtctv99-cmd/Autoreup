import asyncio
import json
import os
import re
import shutil
import tempfile
from urllib.parse import parse_qs, urlparse
from typing import Dict, Optional

from sever.workers.downloader.utils import calculate_tier_timeouts, find_video_file, monitor_process, sanitize_filename
from sever.workers.downloader.strategies.base import BaseDownloadStrategy


def _normalize_bilibili_url(video_url: str) -> tuple[str, str | None]:
    parsed = urlparse(video_url)
    query = parse_qs(parsed.query)
    bvid = None
    for key in ("bvid", "BV"):
        vals = query.get(key, [])
        if vals:
            bvid = vals[0]
            break
    if not bvid:
        m = re.search(r"\b(BV[0-9A-Za-z]+)", video_url)
        if m:
            bvid = m.group(1)
    if bvid and not re.search(r"/video/BV", video_url):
        page = "1"
        for key in ("p", "page"):
            if key in query and query[key][0].strip().isdigit():
                page = query[key][0].strip()
                break
        oid = query.get("oid", [None])[0]
        fragment = f"?p={page}"
        if oid:
            fragment += f"&oid={oid}"
        normalized = f"https://www.bilibili.com/video/{bvid}{fragment}"
        return normalized, None
    return video_url, None


def _select_page_for_direct_video(video_url: str) -> str | None:
    if not re.search(r"/video/BV|\bBV[0-9A-Za-z]+", video_url):
        return None
    query = parse_qs(urlparse(video_url).query)
    page_values = query.get("p") or query.get("page")
    if page_values:
        page = page_values[0].strip()
        if page.isdigit() and int(page) > 0:
            return page
    return "1"



def _to_cookie_header(cookie_path: str) -> str:
    """Convert Netscape/JSON cookie file to Cookie header string for BBDown -c."""
    if not cookie_path or not os.path.exists(cookie_path):
        return ""

    try:
        with open(cookie_path, "r", encoding="utf-8") as f:
            raw = f.read().strip()
    except Exception:
        logger.debug("bbdown: failed to read cookie file")
        return ""

    if not raw:
        return ""

    cookie_map: Dict[str, str] = {}

    # 1) Try JSON cookies first
    try:
        payload = json.loads(raw)
        if isinstance(payload, dict) and isinstance(payload.get("cookies"), list):
            payload = payload.get("cookies", [])

        if isinstance(payload, list):
            for item in payload:
                if not isinstance(item, dict):
                    continue
                name = str(item.get("name", "")).strip()
                if not name:
                    continue
                cookie_map[name] = str(item.get("value", ""))
    except json.JSONDecodeError:
        pass

    # 2) Fallback Netscape format
    if not cookie_map:
        for line in raw.splitlines():
            text = line.strip()
            if not text or text.startswith("#"):
                continue
            parts = text.split("\t")
            if len(parts) >= 7:
                name = parts[5].strip()
                value = parts[6].strip()
                if name:
                    cookie_map[name] = value

    return "; ".join([f"{k}={v}" for k, v in cookie_map.items()])


class BBDownStrategy(BaseDownloadStrategy):
    def __init__(self, project_root: str, share_dir: str, bbdown_path: str, logger=None):
        super().__init__(project_root, share_dir, logger)
        self.bbdown_path = bbdown_path

    async def download(self, video_url: str, output_dir: str, **kwargs) -> Optional[str]:
        estimated_duration = kwargs.get("estimated_duration")
        total_timeout, stall_timeout = calculate_tier_timeouts("bbdown", estimated_duration)

        normalized_url, _ = _normalize_bilibili_url(video_url)
        if normalized_url != video_url:
            self.logger.info(f"  🔄 Normalized /list/ URL → {normalized_url}")
            video_url = normalized_url

        self.logger.info(
            f"Attempting download with BBDown: {video_url} "
            f"(Timeout total={total_timeout}s, stall={stall_timeout}s)..."
        )

        # Determine cookies path
        cookies_path = kwargs.get('cookie_path')
        if cookies_path and os.path.exists(cookies_path):
            self.logger.info(f"  🍪 Using cookies: {os.path.basename(cookies_path)}")
        else:
            self.logger.warning("  ⚠️ No valid cookie_path provided to BBDown strategy")
            return None

        # Create temp dir for BBDown (avoid path issues)
        temp_dir = tempfile.mkdtemp(prefix="bbdown_")

        try:
            # Validate video_url to prevent argument injection
            if not video_url.startswith(('http://', 'https://')):
                raise ValueError(f"Invalid video_url: {video_url!r} — must start with http:// or https://")

            cookie_file_name: str | None = None

            # BBDown command
            cmd = [
                self.bbdown_path,
                video_url,
                "--work-dir", temp_dir,
                "--file-pattern", "video",
                "--skip-ai"
            ]
            selected_page = _select_page_for_direct_video(video_url)
            if selected_page:
                cmd.extend(["--select-page", selected_page])

            # Add cookies if exist — write cookie header to temp file, pass file path to -c
            if os.path.exists(cookies_path):
                cookie_header = _to_cookie_header(cookies_path)
                if cookie_header:
                    cookie_file = tempfile.NamedTemporaryFile(mode='w', suffix='.txt', delete=False)
                    cookie_file.write(cookie_header)
                    cookie_file.close()
                    cookie_file_name = cookie_file.name
                    cmd.extend(['-c', cookie_file.name])
                else:
                    self.logger.warning("  ⚠️ Cookie file found but parsed empty, continue without cookie header")

            self.logger.info("  Executing BBDown...")
            process = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE
            )

            # Smart timeout monitoring
            try:
                rc, logs = await monitor_process(
                    process,
                    stall_timeout=stall_timeout,
                    total_timeout=total_timeout,
                    log_prefix="  [BBDown]"
                )
                
                # Check for cookie errors in logs
                log_text = "\n".join(logs)
                if "403 (Forbidden)" in log_text or "账号未登录" in log_text or "Not logged in" in log_text:
                    profile_id = kwargs.get("profile_id")
                    if profile_id:
                        from sever.core.exceptions import BilibiliProfileExpiredError
                        raise BilibiliProfileExpiredError(str(profile_id), "BBDown detected expired/blocked cookie")

            except asyncio.TimeoutError:
                self.logger.warning(
                    f"  ⚠️ BBDown timed out (Stall: {stall_timeout}s, Total: {total_timeout}s)"
                )
                return None

            if process.returncode != 0:
                self.logger.warning(f"  ⚠️ BBDown returned non-zero ({process.returncode})")

            # Find produced file in temp dir
            video_file = find_video_file(temp_dir)

            if video_file:
                # Move to output_dir with SAFE filename
                os.makedirs(output_dir, exist_ok=True)

                # Truncate filename to avoid MAX_PATH issues
                base_name = os.path.basename(video_file)
                name, ext = os.path.splitext(base_name)
                if len(name) > 50:
                    name = name[:50] + "..."

                # Sanitize filename
                name = sanitize_filename(name)
                safe_name = f"{name}{ext}"

                target = os.path.join(output_dir, safe_name)

                # Handle collision
                if os.path.exists(target):
                    import time
                    target = os.path.join(output_dir, f"{name}_{int(time.time())}{ext}")

                shutil.move(video_file, target)
                self.logger.info(f"  ✅ BBDown succeeded! Saved to: {target}")
                return target

            return None

        finally:
            # Cleanup temp dir
            try:
                if os.path.exists(temp_dir):
                    shutil.rmtree(temp_dir)
            except Exception:
                logger.debug("bbdown: temp dir cleanup failed")
            # Cleanup cookie temp file
            if cookie_file_name:
                try:
                    os.unlink(cookie_file_name)
                except Exception:
                    logger.debug("bbdown: cookie temp file unlink failed")
