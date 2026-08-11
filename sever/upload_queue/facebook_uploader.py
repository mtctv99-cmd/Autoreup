from __future__ import annotations

import logging
import shutil
import subprocess
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from playwright.sync_api import sync_playwright, Page, Browser

from sever.upload_queue.facebook_upload_helpers import FacebookUploadHelpers

logger = logging.getLogger(__name__)

CAPTION_LIMIT = 2200
CDP_SELENIUM_UPLOAD_THRESHOLD_BYTES = 50 * 1024 * 1024

BUSINESS_REELS_COMPOSER_URL = "https://business.facebook.com/latest/reels_composer/"


class FacebookManifestUploader(FacebookUploadHelpers):
    def __init__(self, profile_path: str, log: logging.Logger | None = None, *, devtools_port: int | None = None) -> None:
        self.profile_path = Path(profile_path)
        self.logger = log or logger
        self._devtools_port = devtools_port
        self._playwright: Any = None
        self._browser: Browser | None = None
        self._context: Any = None
        self._page: Page | None = None

    # ── public entrypoint ──────────────────────────────────────────────────

    def upload(self, video_path: str, metadata: dict[str, Any]) -> dict[str, Any]:
        try:
            path = Path(video_path)
            if not path.is_file():
                raise FileNotFoundError(f"Upload video missing: {video_path}")
            page_target = str(metadata.get("page_target") or "").strip()
            if not page_target:
                raise RuntimeError("Facebook Page Target is required for fanpage upload")

            self._ensure_page()

            if not self._navigate_composer(page_target):
                self._screenshot("composer_unavailable")
                raise RuntimeError("Facebook fanpage upload page is not available or account is not logged in")

            # Step 1 — upload video file; only skip when the draft preview
            # already matches the current manifest video
            if not self._current_video_matches(str(path.resolve())):
                if not self._upload_file(str(path.resolve())):
                    raise RuntimeError("Facebook file chooser did not accept the upload video")
            self._wait_upload_ready()

            # Step 2 — fill caption
            self._fill_caption(_caption_text(metadata))

            # Step 3 — upload thumbnail if provided
            thumbnail_path = str(metadata.get("thumbnail_path") or "").strip()
            if thumbnail_path and Path(thumbnail_path).is_file():
                self._upload_thumbnail(thumbnail_path)

            # Step 4 — click "Chia sẻ" step indicator (skip 2 unreliable Next buttons)
            if not self._click_share_tab():
                self._screenshot("share_tab_stuck")
                raise RuntimeError("Facebook Share tab not reachable")

            # Step 5 — toggle "Chia sẻ lên tin của bạn" ON
            self._ensure_share_to_feed_enabled()

            # Step 6 — click blue "Chia sẻ" publish button
            if not self._click_blue_publish_button():
                self._screenshot("publish_button_not_found")
                raise RuntimeError("Facebook share/publish button not found or not clickable")

            # Step 6.1 — wait for publish to actually process before closing tab.
            # Publish success requires a REAL post URL or leaving the composer;
            # in-flight markers ("đang xử lý", "bản nháp đã được lưu", ...) are not proof.
            published_url = self._wait_publish_success(page_target, timeout_seconds=15)

            # Step 7 — dismiss non-cancelling popups (never auto-closes the
            # publish confirmation dialog — that would cancel the publish)
            self._dismiss_processing_notification()

            # If no post URL was extracted yet, wait 20s and retry extraction
            # Facebook sometimes needs extra time before the post URL appears in the page
            if not published_url:
                self.logger.info("facebook_uploader: no post URL yet, waiting 20s before retrying...")
                time.sleep(20)
                published_url = self._extract_post_url(page_target)
                if published_url:
                    self.logger.info("facebook_uploader: post URL found after 20s wait: %s", published_url)

            if not published_url:
                raise RuntimeError("Facebook publish could not be confirmed")

            return {
                "ok": True,
                "platform": "facebook",
                "status": "published",
                "url": published_url,
                "page_target": page_target,
                "timestamp": datetime.now().isoformat(),
            }
        except Exception as exc:
            self.logger.error("Facebook upload failed: %s", exc, exc_info=True)
            return {
                "ok": False,
                "platform": "facebook",
                "status": "failed",
                "error": str(exc),
                "timestamp": datetime.now().isoformat(),
            }
        finally:
            self._disconnect()

    # ── Playwright connect / disconnect ─────────────────────────────────────

    def _ensure_page(self) -> None:
        pw = sync_playwright().start()
        self._playwright = pw
        if self._devtools_port is None:
            self._context = pw.chromium.launch_persistent_context(
                user_data_dir=str(self.profile_path),
                channel="chrome",
                headless=False,
                args=["--disable-blink-features=AutomationControlled"],
            )
            self._page = self._context.new_page()
            return
        cdp_url = f"http://127.0.0.1:{self._devtools_port}"
        self._browser = pw.chromium.connect_over_cdp(cdp_url)
        contexts = self._browser.contexts
        self._context = contexts[0] if contexts else self._browser.new_context()
        self._page = self._context.new_page()

    def _disconnect(self) -> None:
        if self._page is not None:
            try:
                self._page.close()
            except Exception:
                pass
            self._page = None
        if self._context is not None:
            try:
                self._context.close()
            except Exception:
                pass
            self._context = None
        if self._browser is not None:
            try:
                disconnect = getattr(self._browser, "disconnect", None)
                if disconnect is not None:
                    disconnect()
            except Exception:
                pass
            self._browser = None
        if self._playwright is not None:
            try:
                self._playwright.stop()
            except Exception:
                pass
            self._playwright = None

    # ── composer navigation ─────────────────────────────────────────────────

    def _navigate_composer(self, page_target: str) -> bool:
        """Navigate to FB Reels composer. Returns True if composer is usable."""
        assert self._page is not None
        page = self._page

        if self._devtools_port is not None:
            if not self._verify_fb_session():
                self.logger.info("facebook_uploader: refreshing Facebook session...")
                page.goto("https://www.facebook.com", timeout=20000, wait_until="domcontentloaded")
                self._wait_page_load()
                time.sleep(3)
                if not self._verify_fb_session():
                    self.logger.warning("facebook_uploader: Facebook session expired, cannot recover")
                    return False
                self.logger.info("facebook_uploader: Facebook session refreshed")

        url = self._upload_url(page_target)
        page.goto(url, timeout=30000, wait_until="domcontentloaded")
        self._wait_page_load()

        current_url = page.url.lower()
        self.logger.info("facebook_uploader: url=%s", current_url[:120])

        if "login" in current_url or "checkpoint" in current_url:
            self._log_cookie_status()
            self.logger.warning("facebook_uploader: login/checkpoint detected — session expired")
            return False

        self._dismiss_all_popups()
        self._dismiss_create_popup_if_present()

        # Wait for either: "Thêm video" button (clean composer) OR video preview (draft with existing upload)
        deadline = time.time() + 60
        while time.time() < deadline:
            if self._find_button("Thêm video", "Add video", "Upload video") is not None:
                return True

            if self._has_video_preview():
                self.logger.info("facebook_uploader: draft page with existing video")
                return True

            if int(time.time()) % 5 == 0:
                self._dismiss_all_popups()
                self._dismiss_create_popup_if_present()
            time.sleep(1)

        self._screenshot("upload_button_timeout")
        self.logger.warning("facebook_uploader: timeout waiting for composer (60s)")
        return False

    def _verify_fb_session(self) -> bool:
        assert self._page is not None
        try:
            cookies = self._page.context.cookies(["https://www.facebook.com"])
            if any(cookie.get("name") == "c_user" and cookie.get("value") for cookie in cookies):
                return True
        except Exception:
            pass
        try:
            cookies_str = self._page.evaluate("() => document.cookie")
            return "c_user=" in cookies_str
        except Exception:
            return False

    def _log_cookie_status(self) -> None:
        """Log Facebook login state for debugging — cookie values intentionally omitted."""
        assert self._page is not None
        try:
            names = self._page.evaluate("""() => {
                const pairs = document.cookie.split(';').map(c => c.trim().split('='));
                return pairs.filter(p => ['c_user','xs','datr','fr','sb','wd'].includes(p[0])).map(p => p[0]);
            }""")
            self.logger.info("facebook_uploader: FB cookies present: %s — %d names", names, len(names) if names else 0)
        except Exception:
            pass

    def _upload_url(self, page_target: str) -> str:
        target = page_target.strip()
        if target.startswith(("http://", "https://")):
            return target
        return f"{BUSINESS_REELS_COMPOSER_URL}?ref=biz_web_home_create_reel&page_id={target}&context_ref=HOME"

    # ── file upload ────────────────────────────────────────────────────────

    def _current_video_matches(self, video_path: str) -> bool:
        """Return True only when the composer draft already holds THIS video.

        Compares the draft video source filename against the manifest video
        basename. If the src is a blob: URL (Playwright/FB in-page object
        URL) with no poster/name info, the draft was created moments ago by
        our own flow, so treat it as matching rather than looping on re-upload.
        """
        assert self._page is not None
        try:
            src = self._page.locator("video[src]").first.get_attribute("src") or ""
        except Exception:
            src = ""
        try:
            poster = self._page.locator("video").first.get_attribute("poster") or ""
        except Exception:
            poster = ""
        target = Path(video_path).name
        self.logger.info("facebook_uploader: draft video src=%s poster=%s target=%s",
                         src[:120], poster[:120], target)
        if src.startswith("blob:"):
            if not poster:
                return True
            if target in poster:
                return True
            self.logger.info("facebook_uploader: draft poster does not match manifest video — re-uploading")
            return False
        if not src:
            return False
        if Path(src).name == target:
            return True
        self.logger.info("facebook_uploader: draft video differs from manifest video — re-uploading")
        return False

    def _upload_file(self, video_path: str) -> bool:
        assert self._page is not None
        btn = self._find_button("Thêm video", "Add video", "Upload video")
        if btn is None:
            return False

        file_path = Path(video_path)
        file_size = file_path.stat().st_size
        self.logger.info("facebook_uploader: uploading file %s (%d MB)",
                         file_path.name, file_size // (1024 * 1024))

        if self._devtools_port is not None and file_size > CDP_SELENIUM_UPLOAD_THRESHOLD_BYTES:
            self.logger.info("facebook_uploader: using CDP file chooser for large CDP upload %s", file_path.name)
            return self._select_file_with_cdp_file_chooser(str(file_path), btn.click)

        file_input = self._video_file_input()
        if file_input is not None:
            file_input.set_input_files(str(file_path))
            self.logger.info("facebook_uploader: file set via file input %s", file_path.name)
            return True

        with self._page.expect_file_chooser(timeout=10000) as fc_info:
            btn.click()
        try:
            fc_info.value.set_files(str(file_path))
        except Exception as exc:
            if "Cannot transfer files larger than 50Mb" not in str(exc):
                raise
            return self._upload_file_with_selenium(str(file_path))
        self.logger.info("facebook_uploader: file set via file chooser %s", file_path.name)
        return True

    def _video_file_input(self) -> Any | None:
        assert self._page is not None
        for frame in self._page.frames:
            for file_input in frame.locator('input[type="file"]').all():
                try:
                    accept = (file_input.get_attribute("accept") or "").lower()
                except Exception:
                    accept = ""
                if "video" in accept or not accept:
                    return file_input
        return None

    def _select_file_with_cdp_file_chooser(self, video_path: str, click_upload: Any, timeout_seconds: int = 10) -> bool:
        assert self._page is not None
        cdp = self._page.context.new_cdp_session(self._page)
        chooser: dict[str, Any] = {}

        def on_file_chooser_opened(params: dict[str, Any]) -> None:
            chooser.update(params)

        cdp.send("Page.enable")
        cdp.send("DOM.enable")
        cdp.send("Page.setInterceptFileChooserDialog", {"enabled": True})
        cdp.on("Page.fileChooserOpened", on_file_chooser_opened)
        click_upload()
        deadline = time.time() + timeout_seconds
        while time.time() < deadline and not chooser:
            self._page.wait_for_timeout(100)
        if not chooser:
            self.logger.warning("facebook_uploader: CDP file chooser not detected")
            return False
        backend_node_id = chooser.get("backendNodeId")
        object_id = None
        if backend_node_id:
            resolved = cdp.send("DOM.resolveNode", {"backendNodeId": backend_node_id})
            object_id = (resolved.get("object") or {}).get("objectId")
        payload: dict[str, Any] = {"files": [video_path]}
        if object_id:
            payload["objectId"] = object_id
        elif backend_node_id:
            payload["backendNodeId"] = backend_node_id
        else:
            self.logger.warning("facebook_uploader: CDP file chooser missing node id")
            return False
        cdp.send("DOM.setFileInputFiles", payload)
        self.logger.info("facebook_uploader: file selected via CDP chooser %s", Path(video_path).name)
        return True

    def _select_file_with_native_chooser(self, video_path: str, timeout_seconds: int = 10) -> bool:
        xdotool = shutil.which("xdotool")
        if xdotool is None:
            raise RuntimeError("xdotool is required for Facebook native file chooser upload")
        deadline = time.time() + timeout_seconds
        window_id = ""
        while time.time() < deadline:
            result = subprocess.run(
                [xdotool, "search", "--name", "Open|Upload|File|Chọn|Mở|Select"],
                capture_output=True,
                text=True,
                timeout=2,
                check=False,
            )
            window_id = next((line.strip() for line in result.stdout.splitlines() if line.strip()), "")
            if window_id:
                break
            time.sleep(0.2)
        if not window_id:
            self.logger.warning("facebook_uploader: native file chooser not detected")
            return False
        subprocess.run([xdotool, "windowactivate", "--sync", window_id], check=True, timeout=5)
        subprocess.run([xdotool, "type", "--delay", "0", video_path], check=True, timeout=10)
        subprocess.run([xdotool, "key", "Return"], check=True, timeout=5)
        self.logger.info("facebook_uploader: file selected via native chooser %s", Path(video_path).name)
        return True

    def _upload_file_with_selenium(self, video_path: str) -> bool:
        if self._devtools_port is None:
            raise RuntimeError("Facebook Selenium upload requires devtools port")
        from selenium import webdriver
        from selenium.webdriver.chrome.options import Options
        from selenium.webdriver.common.by import By

        options = Options()
        options.debugger_address = f"127.0.0.1:{self._devtools_port}"
        driver = webdriver.Chrome(options=options)
        try:
            selected_url = ""
            for handle in driver.window_handles:
                driver.switch_to.window(handle)
                self.logger.info("facebook_uploader: selenium handle url=%s", driver.current_url)
                if "business.facebook.com/latest/reels_composer" in driver.current_url:
                    selected_url = driver.current_url
                    break
            self.logger.info("facebook_uploader: selenium selected url=%s", selected_url or driver.current_url)
            buttons = driver.find_elements(By.XPATH, "//*[self::div or self::span or self::button][contains(., 'Thêm video') or contains(., 'Add video') or contains(., 'Upload video')]")
            for button in buttons:
                try:
                    if button.is_displayed():
                        button.click()
                        self.logger.info("facebook_uploader: selenium clicked upload button")
                        break
                except Exception as exc:
                    self.logger.debug("facebook_uploader: selenium upload button click failed: %s", exc)
            deadline = time.time() + 15
            while time.time() < deadline:
                inputs = driver.find_elements(By.CSS_SELECTOR, 'input[type="file"]')
                self.logger.info("facebook_uploader: selenium file inputs=%d", len(inputs))
                for file_input in inputs:
                    accept = (file_input.get_attribute("accept") or "").lower()
                    self.logger.info("facebook_uploader: selenium file input accept=%s", accept)
                    if "video" in accept or not accept:
                        try:
                            file_input.send_keys(video_path)
                        except Exception as exc:
                            self.logger.warning("facebook_uploader: selenium send_keys failed: %s", exc)
                            continue
                        self.logger.info("facebook_uploader: file set via selenium %s", Path(video_path).name)
                        return True
                time.sleep(0.5)
        finally:
            driver.quit()
        return False

    def _wait_upload_ready(self, timeout_seconds: int = 10 * 60) -> None:
        assert self._page is not None
        page = self._page
        deadline = time.time() + timeout_seconds
        logged_minute = 0
        while time.time() < deadline:
            # Method 1: video preview element
            video = page.locator("video").first
            try:
                if video.is_visible() and video.bounding_box() and video.bounding_box()["width"] > 100:
                    self.logger.info("facebook_uploader: upload complete — video preview detected")
                    return
            except Exception:
                pass

            # Method 2: progressbar at 100% with no active uploads
            if self._upload_progress_100():
                self.logger.info("facebook_uploader: upload ready — progress 100%")
                time.sleep(3)
                return

            # Method 3: Next button + preview
            if self._find_button("Tiếp", "Next") is not None and self._has_video_preview():
                self.logger.info("facebook_uploader: upload ready — Next + preview")
                return

            elapsed = int(time.time() - (deadline - timeout_seconds))
            if elapsed // 60 > logged_minute:
                logged_minute = elapsed // 60
                self.logger.info("facebook_uploader: waiting for upload... %d min elapsed", logged_minute)

            time.sleep(2)

        raise RuntimeError("Facebook video upload did not complete in time")


    # ── caption ────────────────────────────────────────────────────────────

    def _fill_caption(self, caption: str) -> None:
        if not caption.strip():
            return
        assert self._page is not None
        try:
            box = self._page.locator('[contenteditable="true"][role="textbox"]').first
            box.click()
            box.fill(caption[:CAPTION_LIMIT])
            self.logger.info("facebook_uploader: caption filled (%d chars)", len(caption[:CAPTION_LIMIT]))
        except Exception as exc:
            self.logger.warning("facebook_uploader: caption fill failed: %s", exc)

    # ── thumbnail ──────────────────────────────────────────────────────────

    def _upload_thumbnail(self, thumbnail_path: str) -> None:
        assert self._page is not None
        uploaded = False
        try:
            inputs = self._page.locator('input[type="file"]').all()
            if len(inputs) >= 2:
                inputs[1].set_input_files(thumbnail_path)
                time.sleep(0.5)
                uploaded = True
                self.logger.info("facebook_uploader: thumbnail uploaded via direct input")
                return
        except Exception:
            pass

        # Fallback: click cover button first
        try:
            btn = self._find_button("Ảnh bìa", "Cover", "Chọn ảnh bìa", "Upload cover")
            if btn is not None:
                btn.click()
                time.sleep(1.5)
                self._page.locator('input[type="file"]').first.set_input_files(thumbnail_path)
                time.sleep(0.5)
                uploaded = True
                self.logger.info("facebook_uploader: thumbnail uploaded via cover button")
        except Exception as exc:
            self.logger.warning("facebook_uploader: thumbnail upload failed: %s", exc)
        finally:
            if not uploaded:
                self.logger.warning("facebook_uploader: thumbnail not uploaded — no suitable input found")

    # ── share tab navigation ───────────────────────────────────────────────

    def _click_share_tab(self) -> bool:
        """Click direktno na step indicator 'Chia sẻ' — skip 2 'Tiếp' unreliable buttons."""
        assert self._page is not None
        page = self._page
        deadline = time.time() + 180
        while time.time() < deadline:
            current_url = page.url.lower()
            if "reels_composer" not in current_url:
                self.logger.warning("facebook_uploader: left composer, recovering...")
                page.goto(self._upload_url(self._page_target_from_url(current_url)), timeout=30000, wait_until="domcontentloaded")
                time.sleep(3)
                continue

            self._dismiss_all_popups()

            if self._is_on_share_tab():
                self.logger.info("facebook_uploader: already on Share tab")
                return True

            clicked = self._click_share_step_indicator()
            if clicked:
                self.logger.info("facebook_uploader: clicked Share step indicator, verifying...")
                for _ in range(10):
                    time.sleep(1)
                    if self._is_on_share_tab():
                        self.logger.info("facebook_uploader: confirmed on Share tab")
                        return True
                self.logger.info("facebook_uploader: transition not confirmed, retrying")

            time.sleep(3)

        self.logger.warning("facebook_uploader: Share tab not reachable after 180s")
        return False

    def _page_target_from_url(self, url: str) -> str:
        from urllib.parse import urlparse, parse_qs
        try:
            qs = parse_qs(urlparse(url).query)
            return qs.get("page_id", [""])[0] or qs.get("asset_id", [""])[0] or ""
        except Exception:
            return ""

    def _click_share_step_indicator(self) -> bool:
        assert self._page is not None
        page = self._page
        try:
            # Strategy: find div[tabindex] with exact text "Chia sẻ" / "Share"
            el = page.locator('div[tabindex]').filter(has_text="Chia sẻ").first
            el_share = page.locator('div[tabindex]').filter(has_text="Share").first
            try:
                if el.is_visible():
                    el.click()
                    return True
            except Exception:
                pass
            try:
                if el_share.is_visible():
                    el_share.click()
                    return True
            except Exception:
                pass
            return False
        except Exception:
            return False

    # ── publish actions ─────────────────────────────────────────────────────

    def _ensure_share_to_feed_enabled(self) -> None:
        assert self._page is not None
        try:
            switches = self._page.locator('[role="switch"]').all()
            for sw in switches:
                try:
                    label = (sw.get_attribute("aria-label") or "").lower()
                    text = (sw.inner_text() or "").lower()
                    if "chia sẻ lên tin" in text or "chia sẻ lên tin" in label or \
                       "share to feed" in text or "share to feed" in label:
                        if sw.get_attribute("aria-checked") == "false":
                            sw.click()
                            self.logger.info("facebook_uploader: share-to-feed toggled ON")
                            time.sleep(1)
                            return
                        self.logger.info("facebook_uploader: share-to-feed already ON")
                        return
                except Exception:
                    continue
            self.logger.info("facebook_uploader: share-to-feed switch not found")
        except Exception as exc:
            self.logger.info("facebook_uploader: share-to-feed check failed: %s", exc)

    def _click_blue_publish_button(self) -> bool:
        """Find and click the publish button on the Share tab. Uses JS to find any
        visible button/menuitem whose text matches known FB publish labels and whose
        computed background-color is a blue shade (FB frequently tweaks the exact
        hex, so we match a range)."""
        assert self._page is not None
        page = self._page
        deadline = time.time() + 60
        while time.time() < deadline:
            self._dismiss_all_popups(allow_publish_cancel=False)
            try:
                clicked = page.evaluate("""() => {
                  const candidates = document.querySelectorAll(
                    'div[role="button"], div[tabindex], button, [role="button"], [role="menuitem"], span'
                  );
                  const labelSet = new Set(['chia sẻ','đăng','share','publish','đăng lên','chia sẻ ngay','share now']);
                  for (const el of candidates) {
                    const text = (el.innerText || '').trim().toLowerCase();
                    if (!labelSet.has(text)) continue;
                    const bg = getComputedStyle(el).backgroundColor;
                    const match = bg.match(/^rgb\\((\\d+),\\s*(\\d+),\\s*(\\d+)\\)$/);
                    if (!match) continue;
                    const r = parseInt(match[1]), g = parseInt(match[2]), b = parseInt(match[3]);
                    if (!(b > 150 && b > g + 30 && b > r + 30)) continue;
                    const rect = el.getBoundingClientRect();
                    if (rect.width === 0 || rect.height === 0) continue;
                    el.scrollIntoView({block: 'center', behavior: 'instant'});
                    const cx = rect.left + rect.width / 2;
                    const cy = rect.top + rect.height / 2;
                    const opts = {bubbles: true, cancelable: true, clientX: cx, clientY: cy, view: window};
                    el.dispatchEvent(new PointerEvent('pointerover', opts));
                    el.dispatchEvent(new PointerEvent('pointerenter', opts));
                    el.dispatchEvent(new PointerEvent('pointerdown', opts));
                    el.dispatchEvent(new MouseEvent('mousedown', opts));
                    el.dispatchEvent(new PointerEvent('pointerup', opts));
                    el.dispatchEvent(new MouseEvent('mouseup', opts));
                    el.dispatchEvent(new MouseEvent('click', opts));
                    try { el.focus(); } catch(e2) {}
                    try { el.click(); } catch(e2) {}
                    return true;
                  }
                  return false;
                }""")
                if clicked:
                    self.logger.info("facebook_uploader: clicked blue publish button")
                    return True
            except Exception:
                pass
            time.sleep(2)

        self.logger.warning("facebook_uploader: blue publish button not found after 60s")
        return False

    # ── dismiss / cleanup ──────────────────────────────────────────────────


    def _dismiss_create_popup_if_present(self) -> None:
        btn = self._find_button("Tạo", "Create")
        if btn is None:
            return
        try:
            btn.click()
            self.logger.info("facebook_uploader: dismissed 'Tạo thước phim' popup")
        except Exception:
            try:
                btn.click(force=True)
            except Exception:
                pass


    # ── helpers ─────────────────────────────────────────────────────────────

    def _find_button(self, *labels: str):
        """Find a visible button by text. Returns Playwright Locator or None."""
        assert self._page is not None
        for label in labels:
            try:
                loc = self._page.get_by_role("button", name=label).first
                if loc.is_visible():
                    return loc
            except Exception:
                pass
            try:
                loc = self._page.locator(f'[role="button"]').filter(has_text=label).first
                if loc.is_visible():
                    return loc
            except Exception:
                pass
            try:
                loc = self._page.locator("button").filter(has_text=label).first
                if loc.is_visible():
                    return loc
            except Exception:
                pass
        return None


def _caption_text(metadata: dict[str, Any]) -> str:
    caption = str(metadata.get("caption") or metadata.get("title") or "").strip()
    hashtags = metadata.get("hashtags") or metadata.get("tags") or []
    if not isinstance(hashtags, list):
        hashtags = [hashtags]
    tags = [f"#{str(tag).lstrip('#').strip()}" for tag in hashtags if str(tag).strip()]
    return " ".join(part for part in [caption] + tags if part).strip()
