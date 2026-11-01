"""FacebookUploadHelpers — Mixin with DOM/Playwright helpers.

Extracted from FacebookManifestUploader to reduce facebook_uploader.py size.
"""

from __future__ import annotations

import logging
import time
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

_STORY_DIALOG_MARKERS = (
    "Chia sẻ lên tin trên Facebook",
    "Share to your story on Facebook",
    "Luôn chia sẻ tin",
)

# Pure-JS scan+click for the story-share dialog. Uses el.click() directly so
# overlay coverage / React re-render timing can't block it the way Playwright
# actionability checks (loc.click without force) can.
_STORY_DIALOG_CLICK_JS = """() => {
  const markers = ['chia sẻ lên tin trên facebook', 'share to your story on facebook', 'luôn chia sẻ tin'];
  const confirmLabels = ['confirm', 'xác nhận'];
  const out = {dialogFound: false, buttons: [], clicked: null};
  const dialogs = document.querySelectorAll('[role="dialog"], [role="presentation"], [aria-modal="true"]');
  for (const dlg of dialogs) {
    const dt = (dlg.innerText || '').toLowerCase();
    let isStory = false;
    for (const m of markers) { if (dt.includes(m)) { isStory = true; break; } }
    if (!isStory) continue;
    out.dialogFound = true;
    const btns = dlg.querySelectorAll('div[role="button"], button, [role="button"]');
    for (const el of btns) {
      const t = (el.innerText || '').trim();
      const rect = el.getBoundingClientRect();
      if (rect.width === 0 || rect.height === 0) continue;
      out.buttons.push(t);
      const tl = t.toLowerCase();
      let isConfirm = false;
      for (const c of confirmLabels) { if (tl === c) { isConfirm = true; break; } }
      if (!isConfirm) continue;
      try { el.scrollIntoView({block: 'center'}); } catch (e) {}
      try { el.click(); } catch (e) {}
      out.clicked = t;
      break;
    }
    break;
  }
  return out;
}"""

_STORY_DIALOG_CLOSED_JS = """() => {
  const body = (document.body.innerText || '');
  return !(body.includes('Chia sẻ lên tin trên Facebook')
    || body.includes('Share to your story on Facebook')
    || body.includes('Luôn chia sẻ tin'));
}"""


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
                const skipFamily = t === 'Bỏ qua' || t === 'Skip' || t === 'Để sau' || t === 'Later'
                  || t === 'Tạm bỏ qua' || t === 'Lúc khác' || t === 'Không phải bây giờ'
                  || t === 'Skip for now' || t === 'Not now';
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

    def _confirm_story_share_dialog(self, where: str) -> bool:
        """Click Confirm on FB's 'Chia sẻ lên tin' story-share dialog.

        Returns True when the dialog is present on any page (click attempted
        or not), False when no story dialog exists. Callers should skip
        generic publish-button clicks while this returns True — scheduling
        is in flight after Confirm, and re-clicking the blue button could
        double-submit it.
        """
        pages: list[Any] = []
        primary = getattr(self, "_page", None)
        if primary is not None:
            pages.append(primary)
        try:
            ctx = getattr(self, "_context", None)
            if ctx is not None:
                for p in ctx.pages:
                    if p is not primary:
                        pages.append(p)
        except Exception:
            pass
        for pg in pages:
            try:
                res = pg.evaluate(_STORY_DIALOG_CLICK_JS)
            except Exception as exc:
                self.logger.debug(
                    "facebook_uploader: story-dialog scan failed (%s): %s", where, exc
                )
                continue
            if not res or not res.get("dialogFound"):
                continue
            buttons = res.get("buttons") or []
            self.logger.info(
                "facebook_uploader: story-share dialog present (%s), dialog buttons=%s",
                where, buttons[:10],
            )
            if res.get("clicked"):
                self.logger.info(
                    "facebook_uploader: JS-clicked '%s' on share-to-story dialog (%s)",
                    res["clicked"], where,
                )
                time.sleep(2)
                try:
                    closed = pg.evaluate(_STORY_DIALOG_CLOSED_JS)
                except Exception:
                    closed = False
                self.logger.info(
                    "facebook_uploader: story-share dialog closed=%s (%s)", closed, where
                )
                return True
            # Dialog present but JS found no clickable Confirm — force-click fallback.
            for label in ("Confirm", "Xác nhận"):
                for scope in ("dialog", "page"):
                    try:
                        if scope == "dialog":
                            loc = pg.locator('[role="dialog"]').get_by_role(
                                "button", name=label
                            ).first
                        else:
                            loc = pg.get_by_role("button", name=label).first
                        if loc.is_visible(timeout=500):
                            loc.click(timeout=3000, force=True)
                            self.logger.info(
                                "facebook_uploader: force-clicked '%s' on share-to-story dialog (%s/%s)",
                                label, where, scope,
                            )
                            time.sleep(2)
                            return True
                    except Exception as exc:
                        self.logger.debug(
                            "facebook_uploader: story force-click '%s' failed (%s/%s): %s",
                            label, where, scope, exc,
                        )
                        continue
            self.logger.warning(
                "facebook_uploader: story-share dialog present but Confirm not clickable (%s)",
                where,
            )
            return True
        return False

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
                  const dlgs = Array.from(document.querySelectorAll('[role="dialog"], [role="alert"], [aria-modal="true"]'));
                  for (const d of dlgs) {
                    const raw = d.innerText || '';
                    const body = raw.replace(/[\\u200B-\\u200D\\uFEFF\\u034F\\u2060\\u00AD]/g, '').toLowerCase();
                    if (body.includes('không hợp lệ') || body.includes('lỗi') || body.includes('error')) continue;
                    if (body.includes('đang xử lý thước phim')
                      || body.includes('sẽ đăng thước phim')
                      || body.includes('reel is being processed')
                      || body.includes('will post your reel')
                      || body.includes('thước phim đã được lên lịch')
                      || body.includes('đã được lên lịch')
                      || body.includes('bài viết đã được lên lịch')
                      || body.includes('has been scheduled')) {
                      return true;
                    }
                  }
                  return false;
                }""")
                if reel_accepted:
                    self.logger.info(
                        "facebook_uploader: reel accepted in modal dialog — dismissing"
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
                    for _ in range(8):
                        time.sleep(1)
                        if "reels_composer" not in page.url.lower():
                            return page.url
            except Exception:
                pass

            # "Chia sẻ lên tin" story-share dialog blocks publish until
            # Confirm is clicked (JS click bypasses overlay coverage).
            # Generic _dismiss_all_popups never touches it.
            self._confirm_story_share_dialog("publish-wait")

            # Check for success / processing dialog — "Bài viết của bạn đã được chia sẻ", "Video của bạn đang được xử lý"
            try:
                dlg_status = page.evaluate("""() => {
                  const dlgs = Array.from(document.querySelectorAll('[role="dialog"], [role="alert"], [aria-modal="true"]'));
                  for (const d of dlgs) {
                    const raw = d.innerText || '';
                    const body = raw.replace(/[\\u200B-\\u200D\\uFEFF\\u034F\\u2060\\u00AD]/g, '').toLowerCase();
                    if (body.includes('không hợp lệ') || body.includes('lỗi') || body.includes('error')) continue;
                    const isSuccess = body.includes('đã được chia sẻ') || body.includes('has been shared')
                      || body.includes('đã đăng') || body.includes('has been posted')
                      || body.includes('bài viết của bạn đã được đăng') || body.includes('your post is now live')
                      || body.includes('post has been published') || body.includes('bài viết đã được chia sẻ')
                      || body.includes('sẵn sàng để xem') || body.includes('ready to view')
                      || body.includes('đã được lên lịch')
                      || body.includes('has been scheduled')
                      || body.includes('thước phim đã được lên lịch') || body.includes('bài viết đã được lên lịch');
                    const isProcessing = body.includes('đang được xử lý') || body.includes('đang xử lý')
                      || body.includes('is being processed') || body.includes('is processing')
                      || body.includes('sẽ gửi thông báo') || body.includes('will notify you');
                    if (isSuccess) return 'success';
                    if (isProcessing) return 'processing';
                  }
                  return null;
                }""")
                if dlg_status:
                    self.logger.info("facebook_uploader: %s dialog detected", dlg_status)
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
                                self.logger.info("facebook_uploader: clicked '%s' button on %s dialog", label, dlg_status)
                                break
                        except Exception:
                            pass
                    if dlg_status == "success":
                        post_url = self._extract_post_url(page_target)
                        if post_url:
                            return post_url
                        return page.url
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
        """Check whether the composer is on the Share tab."""
        assert self._page is not None
        try:
            url = self._page.url.lower()
            if "reels_composer" not in url:
                return False
            body = self._body_text().lower()
            # Share tab specifically contains section headers/options like
            # 'lựa chọn lịch đăng', 'lên lịch', 'chia sẻ ngay', while step 1 only has 'tạo thước phim'.
            has_share_indicators = (
                "lựa chọn lịch đăng" in body
                or "thêm vào danh sách phát" in body
                or "chia sẻ lên nhóm" in body
                or "thêm cuộc thăm dò ý kiến" in body
                or ("chia sẻ ngay" in body and "lên lịch" in body and "lưu làm bản nháp" in body)
            )
            return bool(has_share_indicators)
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
        # Do not dismiss/cancel on login, checkpoint, or security verification screens
        current_url = str(getattr(self._page, "url", "") or "").lower()
        if any(auth_host in current_url for auth_host in ("login.php", "checkpoint", "/login/")):
            self.logger.warning("Facebook: refusing to dismiss '%s' on auth/login screen: %s", button_text, current_url)
            return False
        body_text = self._page_body_text().lower()
        auth_signals = ("checkpoint", "xác nhận danh tính", "bảo vệ tài khoản", "đăng nhập", "log in", "two-factor", "xác thực")
        if any(s in body_text for s in auth_signals) and button_text.strip().lower() in ("hủy", "huỷ", "cancel", "close", "đóng"):
            self.logger.warning("Facebook: refusing to dismiss '%s' on account auth/checkpoint screen", button_text)
            return False
        btn = self._find_button(button_text)
        if btn:
            try:
                btn.click()
                return True
            except Exception:
                pass
        return False

