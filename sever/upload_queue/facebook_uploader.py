from __future__ import annotations

import logging
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from playwright.sync_api import sync_playwright, Page, Browser

logger = logging.getLogger(__name__)

CAPTION_LIMIT = 2200

BUSINESS_REELS_COMPOSER_URL = "https://business.facebook.com/latest/reels_composer/"


class FacebookManifestUploader:
    def __init__(self, profile_path: str, log: logging.Logger | None = None, *, devtools_port: int | None = None) -> None:
        self.profile_path = Path(profile_path)
        self.logger = log or logger
        self._devtools_port = devtools_port
        self._playwright: Any = None
        self._browser: Browser | None = None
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

            # Step 1 — upload video file if not already present (draft page)
            if self._has_video_preview():
                self.logger.info("facebook_uploader: video already present, skipping file upload")
            elif not self._upload_file(str(path.resolve())):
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

            # Step 7 — dismiss post-publish notification popup
            self._dismiss_processing_notification()

            return {
                "ok": True,
                "platform": "facebook",
                "status": "published",
                "url": self._upload_url(page_target),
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
        cdp_url = f"http://127.0.0.1:{self._devtools_port}"
        self._browser = pw.chromium.connect_over_cdp(cdp_url)
        # Reuse existing context if any, else fresh context
        contexts = self._browser.contexts
        context = contexts[0] if contexts else self._browser.new_context()
        self._page = context.new_page()

    def _disconnect(self) -> None:
        if self._page is not None:
            try:
                self._page.close()
            except Exception:
                pass
            self._page = None
        if self._browser is not None:
            try:
                self._browser.disconnect()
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

        # Keep-alive: visit facebook.com first to refresh session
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
        """Check if Facebook session is alive via c_user cookie."""
        assert self._page is not None
        try:
            cookies_str = self._page.evaluate("() => document.cookie")
            return "c_user=" in cookies_str
        except Exception:
            return False

    def _log_cookie_status(self) -> None:
        """Log Facebook cookie state for debugging."""
        assert self._page is not None
        try:
            cookies = self._page.evaluate("""() => {
                const pairs = document.cookie.split(';').map(c => c.trim().split('='));
                const fb = pairs.filter(p => ['c_user','xs','datr','fr','sb','wd'].includes(p[0]));
                return fb.map(p => p[0] + '=' + (p[1]||'').substring(0,12) + '...');
            }""")
            self.logger.info("facebook_uploader: FB cookies present: %s", cookies)
        except Exception:
            pass

    def _upload_url(self, page_target: str) -> str:
        target = page_target.strip()
        if target.startswith(("http://", "https://")):
            return target
        return f"{BUSINESS_REELS_COMPOSER_URL}?ref=biz_web_home_create_reel&page_id={target}&context_ref=HOME"

    # ── file upload ────────────────────────────────────────────────────────

    _CDP_MAX_FILE_BYTES = 50 * 1024 * 1024  # 50 MB

    def _upload_file(self, video_path: str) -> bool:
        """Upload video via Playwright standard file_chooser.set_files()."""
        assert self._page is not None
        page = self._page
        btn = self._find_button("Thêm video", "Add video", "Upload video")
        if btn is None:
            return False

        file_path = Path(video_path)
        file_size = file_path.stat().st_size
        if file_size > self._CDP_MAX_FILE_BYTES:
            raise RuntimeError(
                f"Video file too large for CDP: {file_size // (1024*1024)} MB "
                f"(max {self._CDP_MAX_FILE_BYTES // (1024*1024)} MB). "
                "Compress the video before uploading."
            )
        self.logger.info("facebook_uploader: uploading file %s (%d MB)",
                         file_path.name, file_size // (1024 * 1024))

        with page.expect_file_chooser(timeout=10000) as fc_info:
            btn.click()

        file_chooser = fc_info.value
        file_chooser.set_files(str(file_path))
        self.logger.info("facebook_uploader: file set via file_chooser %s", file_path.name)
        return True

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

        self.logger.warning("facebook_uploader: upload wait timeout (%d min) — proceeding anyway", timeout_seconds // 60)

    def _upload_progress_100(self) -> bool:
        assert self._page is not None
        try:
            bars = self._page.locator('[role="progressbar"]').all()
            has_complete = False
            has_active = False
            for bar in bars:
                try:
                    val_str = bar.get_attribute("aria-valuenow")
                    val = int(val_str) if val_str else None
                    if val is not None:
                        if val == 100:
                            has_complete = True
                        elif val > 0 and val < 100:
                            has_active = True
                except Exception:
                    pass
            return has_complete and not has_active
        except Exception:
            return False

    def _has_video_preview(self) -> bool:
        """Detect whether FB composer already has a video (draft page or completed upload).

        FB React composer may render previews as <video>, <canvas>, or custom
        component wrappers, so this checks multiple indicators."""
        assert self._page is not None
        # Method 1: visible <video> element with meaningful size
        try:
            videos = self._page.locator("video").all()
            for v in videos:
                try:
                    box = v.bounding_box()
                    if box is not None and box["width"] > 100 and box["height"] > 50:
                        return True
                except Exception:
                    pass
        except Exception:
            pass
        # Method 2: canvas preview (FB draft renders video frames in canvas)
        try:
            canvases = self._page.locator("canvas").all()
            for c in canvases:
                try:
                    box = c.bounding_box()
                    if box is not None and box["width"] > 200 and box["height"] > 100:
                        return True
                except Exception:
                    pass
        except Exception:
            pass
        # Method 3: upload progress 100% + "Tiếp"/Next button = upload just completed
        if self._upload_progress_100() and self._find_button("Tiếp", "Next") is not None:
            return True
        # Method 4: body text contains draft/uploaded indicators
        try:
            body = self._page.locator("body").inner_text() or ""
            if any(phrase in body for phrase in (
                "đã tải lên", "video đã chọn", "video uploaded",
                "video added", "upload complete",
            )):
                return True
        except Exception:
            pass
        return False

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
            self._dismiss_all_popups()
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

    def _dismiss_all_popups(self) -> None:
        assert self._page is not None
        try:
            self._page.evaluate("""() => {
              document.querySelectorAll('[role="dialog"] [role="button"], [role="dialog"] button').forEach(el => {
                const t = (el.innerText || '').trim();
                if (t === 'Xong' || t === 'Đóng' || t === 'Close' || t === 'Done' ||
                    t === 'Bỏ qua' || t === 'Skip' || t === 'Để sau' || t === 'Later') {
                  try { el.click(); } catch(e) {}
                }
              });
            }""")
        except Exception:
            pass
        time.sleep(0.3)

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

    def _dismiss_processing_notification(self) -> None:
        self._dismiss_all_popups()
        time.sleep(1)
        for label in ("Xong", "Đóng", "Close", "Done"):
            btn = self._find_button(label)
            if btn is not None:
                try:
                    btn.click()
                    self.logger.info("facebook_uploader: dismissed post-publish popup: %s", label)
                    return
                except Exception:
                    pass
        # JS fallback
        try:
            assert self._page is not None
            self._page.evaluate("""() => {
              document.querySelectorAll('[role="dialog"] [role="button"], [role="dialog"] button').forEach(el => {
                const t = (el.innerText || '').trim();
                if (t === 'Xong' || t === 'Đóng' || t === 'Done' || t === 'Close') {
                  try { el.click(); } catch(e) {}
                }
              });
            }""")
        except Exception:
            pass
        self._dismiss_all_popups()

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

    def _is_on_share_tab(self) -> bool:
        assert self._page is not None
        try:
            url = self._page.url.lower()
            if "reels_composer" not in url:
                return False
            # Share tab: has publish button AND no Next button
            has_publish = self._find_button("Đăng lên", "Đăng", "Chia sẻ ngay", "Publish", "Share now") is not None
            has_next = self._find_button("Tiếp", "Next") is not None
            if has_publish and not has_next:
                return True
            # Secondary: body markers
            body = self._body_text().lower()
            if any(m in body for m in ("chia sẻ ngay", "lên lịch", "lưu làm bản nháp")):
                return True
        except Exception:
            pass
        return False

    def _body_text(self) -> str:
        assert self._page is not None
        try:
            return self._page.locator("body").inner_text() or ""
        except Exception:
            return ""

    def _wait_page_load(self, timeout: float = 15) -> None:
        assert self._page is not None
        try:
            self._page.wait_for_load_state("domcontentloaded", timeout=timeout * 1000)
        except Exception:
            pass

    def _screenshot(self, label: str) -> None:
        assert self._page is not None
        try:
            import tempfile
            path = Path(tempfile.gettempdir()) / f"facebook_{label}.png"
            self._page.screenshot(path=str(path))
            self.logger.info("facebook_uploader: screenshot saved to %s (url=%s)", path, self._page.url)
        except Exception as exc:
            self.logger.debug("facebook_uploader: screenshot failed: %s", exc)


def _caption_text(metadata: dict[str, Any]) -> str:
    caption = str(metadata.get("caption") or metadata.get("title") or "").strip()
    hashtags = metadata.get("hashtags") or metadata.get("tags") or []
    if not isinstance(hashtags, list):
        hashtags = [hashtags]
    tags = [f"#{str(tag).lstrip('#').strip()}" for tag in hashtags if str(tag).strip()]
    return " ".join(part for part in [caption] + tags if part).strip()
