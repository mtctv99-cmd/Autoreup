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

    def _dismiss_all_popups(self, allow_publish_cancel: bool = True) -> None:
        """Dismiss generic dialogs with close/done/skip buttons.

        When ``allow_publish_cancel`` is False (publish in flight), the
        close-family buttons (Xong/Đóng/Close/Done) are skipped — clicking
        them on the publish confirmation/processing dialog cancels the
        publish. Only skip-family buttons (Bỏ qua/Skip/Để sau/Later) are
        dismissed.
        """
        assert self._page is not None
        try:
            self._page.evaluate(
                """(allowPublishCancel) => {
              document.querySelectorAll('[role="dialog"] [role="button"], [role="dialog"] button').forEach(el => {
                const t = (el.innerText || '').trim();
                const skipFamily = t === 'Bỏ qua' || t === 'Skip' || t === 'Để sau' || t === 'Later';
                const closeFamily = t === 'Xong' || t === 'Đóng' || t === 'Close' || t === 'Done';
                if (skipFamily || (allowPublishCancel && closeFamily)) {
                  try { el.click(); } catch(e) {}
                }
              });
            }""",
                allow_publish_cancel,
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
        """Dismiss non-cancelling popups around publish.

        The publish confirmation/processing dialog carries a Đóng/Close
        button that cancels an in-flight publish, so the close-family is
        never auto-clicked here — publish success is verified separately via
        the post URL (see ``_wait_publish_success``).
        """
        self._dismiss_all_popups(allow_publish_cancel=False)

    # ── upload progress wait helpers ─────────────────────────────────────────

    def _wait_publish_success(
        self, page_target: str, timeout_seconds: int = 15
    ) -> str | None:
        """Wait for Facebook to confirm the publish action completed.

        Success requires a REAL post URL (``/posts/``, ``/reel/`` or
        ``/videos/`` path), a page leave from the reels composer to
        ``business.facebook.com``, or the reels async-publish acceptance
        dialog ("Đang xử lý thước phim … sẽ đăng thước phim") which
        guarantees publication after processing. In-flight body markers
        such as "đang tải lên"/"bản nháp đã được lưu" are NOT success —
        the post is still not published, and treating it as done deletes
        the source video with no retry possible. Returns the published
        post URL (or the composer URL for the async-acceptance case),
        otherwise None.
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
                post_url = self._extract_post_url(page_target)
                if post_url:
                    return post_url
                return current_url

            post_url = self._extract_post_url(page_target)
            if post_url:
                if not logged_wait:
                    self.logger.info(
                        "facebook_uploader: publish confirmed — post URL: %s",
                        post_url,
                    )
                    logged_wait = True
                return post_url

            # Check for reels async-publish acceptance dialog. The reels
            # composer shows "Đang xử lý thước phim — Khi xử lý xong, hệ
            # thống sẽ đăng thước phim" AFTER Facebook accepted the upload;
            # the reel is queued and WILL be published. Verified live: the
            # reel appears on the Page even though no post URL ever renders
            # in the composer. Treating this as failure caused false
            # negatives and duplicate re-uploads on retry.
            try:
                reel_accepted = page.evaluate("""() => {
                  const body = (document.body.innerText || '').toLowerCase();
                  return body.includes('đang xử lý thước phim')
                    || body.includes('sẽ đăng thước phim')
                    || body.includes('reel is being processed')
                    || body.includes('will post your reel')
                    || body.includes('đã được lên lịch')
                    || body.includes('đã lên lịch')
                    || body.includes('has been scheduled')
                    || body.includes('scheduled')
                    || body.includes('thước phim đã được lên lịch')
                    || body.includes('bài viết đã được lên lịch');
                }""")
                if reel_accepted:
                    self.logger.info(
                        "facebook_uploader: reel accepted for async publish or scheduled — treating as published"
                    )
                    for label in ("Xong", "Done", "OK", "Quản lý bài viết", "Xem bài viết"):
                        try:
                            btn = self._find_button(label)
                            if btn and btn.is_visible():
                                btn.click()
                                self.logger.info(
                                    "facebook_uploader: clicked '%s' button on reel-processing/schedule dialog", label
                                )
                                break
                        except Exception:
                            pass
                    return page.url
            except Exception:
                pass

            # Check for success / processing dialog — "Bài viết của bạn đã được chia sẻ", "Video của bạn đang được xử lý"
            try:
                success = page.evaluate("""() => {
                  const body = document.body.innerText || '';
                  return body.includes('đã được chia sẻ') || body.includes('has been shared')
                    || body.includes('đã đăng') || body.includes('has been posted')
                    || body.includes('đang được xử lý') || body.includes('đang xử lý')
                    || body.includes('is being processed') || body.includes('is processing')
                    || body.includes('sẽ gửi thông báo') || body.includes('will notify you')
                    || body.includes('sẵn sàng để xem') || body.includes('ready to view')
                    || body.includes('đã được lên lịch') || body.includes('đã lên lịch')
                    || body.includes('has been scheduled') || body.includes('scheduled');
                }""")
                if success:
                    self.logger.info("facebook_uploader: success/processing dialog detected")
                    # Dismiss the dialog with confirm-family buttons only —
                    # Đóng/Close cancels an in-flight publish (see
                    # _dismiss_publish_popups). Keep polling afterwards:
                    # "đang được xử lý" alone is NOT published, so never
                    # fabricate a URL here.
                    for label in ("Xong", "Done", "OK", "Quản lý bài viết", "Xem bài viết", "View reels", "View posts"):
                        try:
                            btn = self._find_button(label)
                            if btn and btn.is_visible():
                                btn.click()
                                self.logger.info("facebook_uploader: clicked '%s' button on success/processing dialog", label)
                                break
                        except Exception:
                            pass
                    time.sleep(2)
            except Exception:
                pass

            # Check for account verification / CAPTCHA blocking publish
            try:
                blocked = page.evaluate("""() => {
                  const body = document.body.innerText || '';
                  return body.includes('Xác minh tài khoản') || body.includes('Verify your account')
                    || body.includes('xác minh rằng bạn là người thật')
                    || body.includes('quét mã QR');
                }""")
                if blocked:
                    self.logger.error(
                        "facebook_uploader: BLOCKED — account verification required (QR scan from mobile Facebook app)"
                    )
                    return None  # Signal to caller: verification blocking publish
            except Exception:
                pass

            self._dismiss_all_popups(allow_publish_cancel=False)
            time.sleep(1)

        self.logger.warning(
            "facebook_uploader: publish wait timeout (%ds) — publish not confirmed",
            timeout_seconds,
        )
        return None

    # ── preview / upload state checks ────────────────────────────────────────

    def _has_video_preview(self) -> bool:
        """Detect whether FB composer already has a video (draft or completed upload).

        Only a real ``<video>`` element (width > 100) or a complete upload
        state (progressbar at 100% + Next button) counts. Canvas elements and
        body-text phrases are not previews — they occur on upload screens
        with no video attached.
        """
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
        if (
            self._upload_progress_100()
            and self._find_button("Tiếp", "Next") is not None
        ):
            return True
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
        """Check whether the composer is on the Share tab.

        Requires a publish button to be visible — body-text-only checks
        produce false positives from sidebar nav items (e.g. 'Chia sẻ lên tin'
        contains 'chia sẻ ngay' as a substring).
        """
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
            if has_publish:
                return True
            # Exact match only — substring "chia sẻ ngay" matches sidebar's
            # "Chia sẻ lên tin" which is NOT the Share tab content.
            body = self._body_text().lower()
            if any(m in body for m in ("đăng lên", "chia sẻ ngay", "lên lịch", "lưu làm bản nháp")):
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

    def _page_body_text(self) -> str:
        """Extract visible text from page body for AI analysis."""
        if not self._page:
            return ""
        try:
            return self._page.inner_text("body", timeout=1000)
        except Exception:
            return ""

    def _dismiss_popup_by_text(self, button_text: str) -> bool:
        """Find and click a button matching text to dismiss an obstacle."""
        if not self._page or not button_text:
            return False
        btn = self._find_button(button_text)
        if btn:
            try:
                btn.click()
                return True
            except Exception:
                pass
        return False

