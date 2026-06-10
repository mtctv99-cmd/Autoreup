"""FacebookUploadHelpers — Mixin with DOM/Playwright helpers.

Extracted from FacebookManifestUploader to reduce facebook_uploader.py size.
"""

from __future__ import annotations

import logging
import time
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)


class FacebookUploadHelpers:
    """Mixin providing general DOM / Playwright helpers for Facebook upload.

    Subclasses must set ``_page`` (Playwright ``Page`` or compatible),
    ``logger``, and optionally ``_devtools_port`` before calling helpers.
    """

    _page: Any = None
    logger: logging.Logger = logger
    _devtools_port: int | None = None

    # ── button finding ───────────────────────────────────────────────────────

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
                loc = self._page.locator('[role="button"]').filter(
                    has_text=label
                ).first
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

    # ── popup management ─────────────────────────────────────────────────────

    def _dismiss_all_popups(self) -> None:
        """Dismiss generic dialogs with close/done/skip buttons."""
        assert self._page is not None
        try:
            self._page.evaluate(
                """() => {
              document.querySelectorAll('[role="dialog"] [role="button"], [role="dialog"] button').forEach(el => {
                const t = (el.innerText || '').trim();
                if (t === 'Xong' || t === 'Đóng' || t === 'Close' || t === 'Done' ||
                    t === 'Bỏ qua' || t === 'Skip' || t === 'Để sau' || t === 'Later') {
                  try { el.click(); } catch(e) {}
                }
              });
            }"""
            )
        except Exception:
            pass
        time.sleep(0.3)

    def _dismiss_create_popup_if_present(self) -> None:
        """Dismiss the 'Tao'/'Create' popup overlay if visible."""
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
        """Dismiss post-publish notification popup."""
        self._dismiss_all_popups()
        time.sleep(1)
        for label in ("Xong", "Đóng", "Close", "Done"):
            btn = self._find_button(label)
            if btn is not None:
                try:
                    btn.click()
                    self.logger.info(
                        "facebook_uploader: dismissed post-publish popup: %s", label
                    )
                    return
                except Exception:
                    pass
        # JS fallback
        try:
            assert self._page is not None
            self._page.evaluate(
                """() => {
              document.querySelectorAll('[role="dialog"] [role="button"], [role="dialog"] button').forEach(el => {
                const t = (el.innerText || '').trim();
                if (t === 'Xong' || t === 'Đóng' || t === 'Done' || t === 'Close') {
                  try { el.click(); } catch(e) {}
                }
              });
            }"""
            )
        except Exception:
            pass
        self._dismiss_all_popups()

    # ── upload progress wait helpers ─────────────────────────────────────────

    def _wait_publish_success(
        self, page_target: str, timeout_seconds: int = 15
    ) -> str | None:
        """Wait for Facebook to confirm the publish action completed.

        Returns the published post URL if detected, otherwise None.
        """
        page = self._page
        if page is None:
            return None
        deadline = time.time() + timeout_seconds
        logged_wait = False

        while time.time() < deadline:
            current_url = page.url.lower()

            if (
                "reels_composer" not in current_url
                and "business.facebook.com" in current_url
            ):
                if not logged_wait:
                    self.logger.info(
                        "facebook_uploader: publish confirmed — left composer page"
                    )
                    logged_wait = True
                return self._extract_post_url(page_target) or current_url

            try:
                body = page.locator("body").inner_text() or ""
                lower_body = body.lower()
                success_markers = [
                    "đã đăng",
                    "đã chia sẻ",
                    "đang xử lý",
                    "đang tải lên",
                    "published",
                    "shared",
                    "processing",
                    "uploaded successfully",
                    "bản nháp đã được lưu",
                    "draft saved",
                ]
                if any(marker in lower_body for marker in success_markers):
                    if not logged_wait:
                        self.logger.info(
                            "facebook_uploader: publish confirmed via body text marker"
                        )
                        logged_wait = True
                    return self._extract_post_url(page_target)
            except Exception:
                pass

            try:
                has_publish_btn = (
                    self._find_button(
                        "Đăng lên",
                        "Đăng",
                        "Chia sẻ ngay",
                        "Publish",
                        "Share now",
                    )
                    is not None
                )
                if not has_publish_btn and "reels_composer" in current_url:
                    if not logged_wait:
                        self.logger.info(
                            "facebook_uploader: publish button disappeared — processing"
                        )
                        logged_wait = True
            except Exception:
                pass

            time.sleep(1)

        self.logger.warning(
            "facebook_uploader: publish wait timeout (%ds) — proceeding anyway",
            timeout_seconds,
        )
        return None

    # ── preview / upload state checks ────────────────────────────────────────

    def _has_video_preview(self) -> bool:
        """Detect whether FB composer already has a video (draft or completed upload)."""
        assert self._page is not None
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
        if (
            self._upload_progress_100()
            and self._find_button("Tiếp", "Next") is not None
        ):
            return True
        try:
            body = self._page.locator("body").inner_text() or ""
            if any(
                phrase in body
                for phrase in (
                    "đã tải lên",
                    "video đã chọn",
                    "video uploaded",
                    "video added",
                    "upload complete",
                )
            ):
                return True
        except Exception:
            pass
        return False

    def _upload_progress_100(self) -> bool:
        """Check upload progress bars — all at 100% with no active ones."""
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

    # ── page navigation / content helpers ────────────────────────────────────

    def _is_on_share_tab(self) -> bool:
        """Check whether the composer is on the Share tab."""
        assert self._page is not None
        try:
            url = self._page.url.lower()
            if "reels_composer" not in url:
                return False
            has_publish = (
                self._find_button(
                    "Đăng lên", "Đăng", "Chia sẻ ngay", "Publish", "Share now"
                )
                is not None
            )
            has_next = self._find_button("Tiếp", "Next") is not None
            if has_publish and not has_next:
                return True
            body = self._body_text().lower()
            if any(m in body for m in ("chia sẻ ngay", "lên lịch", "lưu làm bản nháp")):
                return True
        except Exception:
            pass
        return False

    def _body_text(self) -> str:
        """Return the page body text, or empty string on error."""
        assert self._page is not None
        try:
            return self._page.locator("body").inner_text() or ""
        except Exception:
            return ""

    def _wait_page_load(self, timeout: float = 15) -> None:
        """Wait for ``domcontentloaded`` load state."""
        assert self._page is not None
        try:
            self._page.wait_for_load_state("domcontentloaded", timeout=timeout * 1000)
        except Exception:
            pass

    def _screenshot(self, label: str) -> None:
        """Save a screenshot for debugging."""
        assert self._page is not None
        try:
            import tempfile

            path = Path(tempfile.gettempdir()) / f"facebook_{label}.png"
            self._page.screenshot(path=str(path))
            self.logger.info(
                "facebook_uploader: screenshot saved to %s (url=%s)",
                path,
                self._page.url,
            )
        except Exception as exc:
            self.logger.debug("facebook_uploader: screenshot failed: %s", exc)

    def _extract_post_url(self, page_target: str) -> str | None:
        """Extract the published post/reel URL from the page."""
        if self._page is None:
            return None
        try:
            current_url = self._page.url
            if (
                "/posts/" in current_url
                or "/reel/" in current_url
                or "/videos/" in current_url
            ):
                return current_url.split("?")[0] if "?" in current_url else current_url
        except Exception:
            pass
        try:
            page = self._page
            anchors = page.locator("a").all()
            for a in anchors:
                try:
                    href = a.get_attribute("href") or ""
                    if href and (
                        "/posts/" in href
                        or "/reel/" in href
                        or "/videos/" in href
                    ):
                        if href.startswith("http"):
                            return href.split("?")[0] if "?" in href else href
                        if href.startswith("/"):
                            return (
                                f"https://www.facebook.com"
                                f"{href.split('?')[0] if '?' in href else href}"
                            )
                except Exception:
                    continue
        except Exception:
            pass
        return None
