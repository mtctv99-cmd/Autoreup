"""Facebook page scanning via Playwright.

Drives a real Chromium session against the profile directory (the same
browser the uploader later uses) and auto-navigates the two canonical
"your pages" surfaces — mbasic.pages and desktop `?category=your_pages` —
instead of depending on whatever tab the user happens to have open.
"""

from __future__ import annotations

import logging
from typing import Any

from sever.services.browser_profile_sessions import COOKIE_BACKEND_ARG

logger = logging.getLogger(__name__)

_SKIP_NAMES = {
    "Tạo Trang", "Lời mời", "Trang thích", "Xem thêm", "Cài đặt", "Trợ giúp",
    "Đăng xuất", "Tìm kiếm Trang", "Trang của bạn", "Trang", "Khám phá",
    "Trang đã thích", "Tạo Trang mới",
}


def _normalize_fb_url(href: str) -> str | None:
    """Return a canonical facebook page URL (drop tracking, keep page id)."""
    href = str(href or "").strip()
    if not href or "facebook.com" not in href:
        return None
    if "/pages/" not in href and "profile.php?id=" not in href:
        return None
    url = href
    if url.startswith("/"):
        url = "https://www.facebook.com" + url
    else:
        url = url.replace("mbasic.facebook.com", "www.facebook.com").replace("m.facebook.com", "www.facebook.com")
    if "?" in url:
        if "profile.php" in url:
            parts = url.split("?")
            id_part = [qp for qp in parts[1].split("&") if qp.startswith("id=")]
            if id_part:
                url = parts[0] + "?" + id_part[0]
        else:
            url = url.split("?")[0]
    return url.rstrip("/")


async def _scan_mbasic(page: Any) -> list[dict[str, str]]:
    await page.goto("https://mbasic.facebook.com/pages/", wait_until="networkidle", timeout=25000)
    if "login" in page.url:
        return []
    found: list[dict[str, str]] = []
    seen: set[str] = set()
    links = await page.query_selector_all("a")
    for link in links:
        href = await link.get_attribute("href")
        name = (await link.inner_text()).strip()
        url = _normalize_fb_url(href) if href else None
        if not url or not name or name in _SKIP_NAMES or len(name) < 2:
            continue
        if url not in seen:
            seen.add(url)
            found.append({"name": name, "url": url})
    logger.info("facebook_playwright: mbasic scan found %d pages", len(found))
    return found


async def _scan_desktop(page: Any) -> list[dict[str, str]]:
    await page.goto(
        "https://www.facebook.com/pages/?category=your_pages",
        wait_until="networkidle",
        timeout=35000,
    )
    await page.wait_for_timeout(4000)
    found: list[dict[str, str]] = []
    seen: set[str] = set()
    for link in await page.query_selector_all("div[role='main'] a[href], a[href*='/pages/']"):
        href = await link.get_attribute("href")
        name = (await link.inner_text()).strip()
        url = _normalize_fb_url(href) if href else None
        if not url or not name or name in _SKIP_NAMES:
            continue
        if url not in seen:
            seen.add(url)
            found.append({"name": name, "url": url})
    logger.info("facebook_playwright: desktop scan found %d pages", len(found))
    return found


async def scan_facebook_pages_with_playwright(
    profile_path: str,
    *,
    headless: bool = True,
    executable_path: str | None = None,
) -> list[dict[str, str]]:
    """Scan Facebook pages owned by the logged-in profile.

    Auto-navigates mbasic + desktop "your pages". Returns deduped
    candidates as ``[{name, url}, ...]`` or ``[]`` when the profile is
    not logged in / browser unavailable.
    """
    try:
        from playwright.async_api import async_playwright
    except ImportError:
        logger.warning("facebook_playwright: playwright not installed")
        return []

    if not profile_path:
        return []

    pages_found: list[dict[str, str]] = []
    try:
        async with async_playwright() as p:
            kwargs: dict[str, Any] = {
                "user_data_dir": profile_path,
                "headless": headless,
                "viewport": {"width": 1280, "height": 720},
                "args": [COOKIE_BACKEND_ARG],
            }
            if executable_path:
                kwargs["executable_path"] = executable_path
            context = await p.chromium.launch_persistent_context(**kwargs)
            try:
                page = context.pages[0] if context.pages else await context.new_page()
                mbasic = await _scan_mbasic(page)
                if not mbasic:
                    logger.info("facebook_playwright: mbasic redirects to login — profile not logged in")
                    return []
                pages_found.extend(mbasic)
                pages_found.extend(await _scan_desktop(page))
            finally:
                await context.close()
    except Exception as exc:
        logger.warning("facebook_playwright: scan failed: %s", exc)
        return []

    seen: set[str] = set()
    deduped: list[dict[str, str]] = []
    for candidate in pages_found:
        if candidate["url"] not in seen:
            seen.add(candidate["url"])
            deduped.append(candidate)
    return deduped
