"""YouTubeUploadHelpers — Mixin with general DOM helpers for YouTube upload.

Extracted from YouTubeManifestUploader to reduce youtube_uploader.py size.
"""

from __future__ import annotations

import logging
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from DrissionPage import ChromiumPage

logger = logging.getLogger(__name__)


class YouTubeUploadHelpers:
    """Mixin providing general DOM / DrissionPage helpers.

    Subclasses must set ``page`` (ChromiumPage) and ``logger`` before calling
    helpers.
    """

    page: ChromiumPage
    logger: logging.Logger = logger

    # ── element finding ─────────────────────────────────────────────────────

    def _find(self, selectors: tuple[str, ...], timeout: float = 5):
        """Find the first matching element across ordered selectors."""
        assert self.page is not None
        deadline = time.time() + timeout
        while time.time() < deadline:
            for selector in selectors:
                try:
                    element = self.page.ele(selector, timeout=0.3)
                    if element:
                        return element
                except Exception:
                    continue
            time.sleep(0.3)
        return None

    def _wait_for(self, selectors: tuple[str, ...], timeout: float) -> bool:
        """Wait until any selector matches, or timeout elapses."""
        return self._find(selectors, timeout=timeout) is not None

    # ── click helpers ────────────────────────────────────────────────────────

    def _click_first(self, selectors: tuple[str, ...], name: str) -> bool:
        """Find first matching element and click it."""
        return self._click(self._find(selectors, timeout=8), name)

    def _click(self, element: Any, name: str) -> bool:
        """Click an element with fallback."""
        if not element:
            return False
        try:
            element.scroll.to_see()
        except Exception:
            pass
        try:
            element.click()
            return True
        except Exception:
            pass
        try:
            element.click(by_js=True)
            return True
        except Exception:
            self.logger.debug("YouTube click failed: %s", name)
            return False

    # ── input helper (multi-strategy) ────────────────────────────────────────

    def _input(self, element: Any, value: str, name: str) -> bool:
        """Fill a form element with value, trying multiple strategies."""
        if not element:
            return False
        try:
            element.scroll.to_see()
        except Exception:
            pass
        try:
            element.click(by_js=True)
        except Exception:
            pass
        try:
            element.input(value, clear=True)
            return True
        except Exception:
            pass
        try:
            element.clear()
            element.input(value)
            return True
        except Exception:
            pass
        try:
            script = """
            const element = this;
            const value = arguments[0];
            element.focus();
            if (element.isContentEditable) {
                element.textContent = '';
                element.dispatchEvent(new InputEvent('input', {bubbles: true, inputType: 'deleteContentBackward'}));
                element.textContent = value;
                element.dispatchEvent(new InputEvent('input', {bubbles: true, data: value, inputType: 'insertText'}));
                element.dispatchEvent(new Event('change', {bubbles: true}));
                return true;
            }
            if ('value' in element) {
                element.value = value;
                element.dispatchEvent(new Event('input', {bubbles: true}));
                element.dispatchEvent(new Event('change', {bubbles: true}));
                return true;
            }
            return false;
            """
            return bool(element.run_js(script, value))
        except Exception:
            self.logger.debug("YouTube input failed: %s", name)
            return False

    # ── visibility check ─────────────────────────────────────────────────────

    def _element_visible(self, element: Any) -> bool:
        """Check whether a DrissionPage element is visible."""
        try:
            return element.states.is_displayed
        except Exception:
            pass
        try:
            return element.attr("hidden") is None
        except Exception:
            return True

    # ── privacy normalisation ───────────────────────────────────────────────

    def _normalize_privacy(self, value: Any, scheduled_time: Any = None) -> str:
        """Normalise a privacy value to 'private', 'unlisted', 'public', or 'schedule'."""
        if scheduled_time:
            return "schedule"
        privacy = str(value or "public").strip().lower()
        if privacy in {"schedule", "scheduled", "lên lịch", "len_lich"}:
            return "schedule"
        return privacy if privacy in {"private", "unlisted", "public"} else "public"

    # ── metadata-editor sub-methods extracted from _fill_details ─────────────

    def _find_title_box(self):
        """Find the title input textbox in the upload dialog."""
        return self._find(
            (
                "xpath://ytcp-social-suggestions-textbox//div[@id='textbox']",
                "xpath://ytcp-video-metadata-editor-basics//div[@id='textbox']",
                "xpath://ytcp-uploads-dialog//div[@id='textbox']",
                "xpath://div[@id='title-description-container']//div[@id='textbox']",
                "@aria-label=Add a title that describes your video",
                "@aria-label=Thêm tiêu đề để mô tả video của bạn (nhập ký tự @ để đề cập tên một kênh)",
                "#textbox",
            ),
            timeout=8,
        )

    def _dismiss_already_granted_popup(self) -> bool:
        """Close the 'you already have access — please refresh' popup.

        Returns True when the popup was detected and handled, False otherwise.
        """
        if self.page is None:
            return False
        try:
            body = self.page.ele("tag:body", timeout=0.3)
            text = (body.text or "") if body else ""
        except Exception:
            text = ""
        markers = (
            "Bạn đã có quyền sử dụng tính năng này rồi",
            "Hãy thử làm mới trang",
            "You already have access",
            "please refresh",
        )
        if not any(marker in text for marker in markers):
            return False
        self.logger.info(
            "YouTube already-granted popup detected — attempting in-page dismiss"
        )
        dismiss_attempts = (
            "xpath://ytcp-dialog//ytcp-button[@id='dismiss-button']",
            "xpath://ytcp-dialog//ytcp-button[contains(., 'Đóng')]",
            "xpath://ytcp-dialog//ytcp-button[contains(., 'Close')]",
            "xpath://ytcp-dialog//tp-yt-paper-dialog//iron-icon[@icon='close']",
            "xpath://*[@aria-label='Close']",
            "xpath://*[@aria-label='Đóng']",
            "tp-yt-paper-icon-button#close-button",
        )
        if self._click_first(dismiss_attempts, "dismiss popup"):
            time.sleep(1)
        else:
            try:
                self.page.actions.key_down("Escape").key_up("Escape")
            except Exception:
                pass
            time.sleep(2)
        try:
            self.page.run_js(
                """
                (() => {
                    const markers = [
                        'Bạn đã có quyền sử dụng',
                        'Hãy thử làm mới trang',
                        'You already have access',
                        'please refresh',
                    ];
                    const all = document.querySelectorAll('ytcp-dialog, tp-yt-paper-dialog, ytcp-confirmation-dialog, ytcp-banner');
                    let removed = 0;
                    all.forEach((node) => {
                        const text = (node.innerText || node.textContent || '');
                        if (markers.some((m) => text.includes(m))) {
                            node.remove();
                            removed++;
                        }
                    });
                    document.querySelectorAll('tp-yt-iron-overlay-backdrop, .backdrop, .modal-backdrop').forEach((n) => n.remove());
                    return removed;
                })();
                """
            )
        except Exception:
            pass
        time.sleep(1)
        self._wait_for(
            (
                "xpath://ytcp-uploads-dialog//div[@id='textbox']",
                "xpath://ytcp-video-metadata-editor",
                "ytcp-video-metadata-editor",
                "ytcp-video-metadata-editor-basics",
            ),
            timeout=15,
        )
        return True

    def _dismiss_welcome_popup(self) -> bool:
        """Dismiss the 'Welcome to YouTube Studio' / 'Chào mừng bạn đến với YouTube Studio' modal."""
        if self.page is None:
            return False
        try:
            body = self.page.ele("tag:body", timeout=0.2)
            text = (body.text or "") if body else ""
        except Exception:
            text = ""
        markers = ("Chào mừng bạn đến với YouTube Studio", "Welcome to YouTube Studio")
        if not any(m in text for m in markers):
            return False
        self.logger.info("YouTube welcome popup detected — dismissing")
        dismiss_selectors = (
            "xpath://tp-yt-paper-dialog//ytcp-button[contains(., 'Tiếp tục') or contains(., 'Continue')]",
            "xpath://tp-yt-paper-dialog//button[contains(., 'Tiếp tục') or contains(., 'Continue')]",
            "xpath://tp-yt-paper-dialog//ytcp-button[contains(., 'Đóng') or contains(., 'Close')]",
            "xpath://tp-yt-paper-dialog//button[contains(., 'Đóng') or contains(., 'Close')]",
            "xpath://tp-yt-paper-dialog//*[@aria-label='Close' or @aria-label='Đóng']",
        )
        if self._click_first(dismiss_selectors, "dismiss welcome popup"):
            time.sleep(1)
        try:
            self.page.run_js(
                """
                (() => {
                    const markers = ['Chào mừng bạn đến với YouTube Studio', 'Welcome to YouTube Studio'];
                    document.querySelectorAll('tp-yt-paper-dialog, ytcp-dialog').forEach((node) => {
                        const t = (node.innerText || node.textContent || '');
                        if (markers.some((m) => t.includes(m))) {
                            node.remove();
                        }
                    });
                    document.querySelectorAll('tp-yt-iron-overlay-backdrop').forEach((n) => n.remove());
                })();
                """
            )
        except Exception:
            pass
        time.sleep(0.5)
        return True

    def _dump_dom_for_debug(self, label: str) -> None:
        """Persist current page HTML for offline inspection."""
        if self.page is None:
            return
        try:
            html = self.page.html or ""
        except Exception:
            return
        try:
            ts = datetime.utcnow().strftime("%Y%m%dT%H%M%S")
            out = Path("data/wm_preview") / f"yt_dom_{label}_{ts}.html"
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(html[:500000], encoding="utf-8")
            self.logger.info("YouTube uploader: dumped DOM to %s", out)
        except Exception:
            pass

    def _page_body_text(self) -> str:
        """Extract body text for AI inspection and diagnostics."""
        if not self.page:
            return ""
        try:
            body = self.page.ele("tag:body", timeout=0.5)
            return body.text if body else ""
        except Exception:
            return ""

    def _dismiss_popup_by_text(self, button_text: str) -> bool:
        """Find and click a button matching text to dismiss an obstacle."""
        if not self.page or not button_text:
            return False
        # Do not auto-click dismiss/cancel on auth, sign-in, or account verification dialogs
        current_url = str(getattr(self.page, "url", "") or "").lower()
        if "accounts.google.com" in current_url:
            self.logger.warning("YouTube: refusing to dismiss '%s' on accounts.google.com auth screen", button_text)
            return False
        body_text = self._page_body_text().lower()
        auth_signals = ("đã đăng xuất", "đăng nhập", "xác minh danh tính", "xóa tài khoản", "xoá tài khoản", "verify it's you", "sign in")
        if any(s in body_text for s in auth_signals) and button_text.strip().lower() in ("hủy", "huỷ", "cancel", "close", "đóng"):
            self.logger.warning("YouTube: refusing to dismiss '%s' on auth/verification screen", button_text)
            return False
        try:
            btn = self.page.ele(f"text:{button_text}", timeout=1.0)
            if btn:
                btn.click()
                return True
            btn = self.page.ele(f"xpath://button[contains(., '{button_text}')] | //ytcp-button[contains(., '{button_text}')]", timeout=1.0)
            if btn:
                btn.click()
                return True
        except Exception:
            pass
        return False


    def _set_not_for_kids(self) -> bool:
        """Select 'Not made for kids' radio."""
        if self._click_first(
            (
                "xpath://tp-yt-paper-radio-button[@name='VIDEO_MADE_FOR_KIDS_NOT_MFK']",
                "xpath://tp-yt-paper-radio-button[contains(., \"Không, nội dung này không dành cho trẻ em\")]",
                "xpath://tp-yt-paper-radio-button[contains(., \"No, it's not made for kids\")]",
            ),
            "not for kids",
        ):
            return True
        return self._click_not_for_kids_by_js()

    def _click_not_for_kids_by_js(self) -> bool:
        """Fallback: click 'Not made for kids' via JS."""
        assert self.page is not None
        script = r"""
        return (() => {
            const radios = Array.from(document.querySelectorAll('tp-yt-paper-radio-button'));
            const radio = radios.find((node) => node.getAttribute('name') === 'VIDEO_MADE_FOR_KIDS_NOT_MFK') || radios.find((node) => (node.innerText || node.textContent || '').includes('Không, nội dung này không dành cho trẻ em'));
            if (!radio) return false;
            radio.scrollIntoView({block: 'center', inline: 'center'});
            radio.click();
            for (const type of ['pointerdown', 'mousedown', 'pointerup', 'mouseup', 'click']) {
                radio.dispatchEvent(new MouseEvent(type, {bubbles: true, composed: true}));
            }
            return radio.getAttribute('aria-checked') === 'true' || radio.hasAttribute('checked') || radio.classList.contains('iron-selected');
        })()
        """
        try:
            return bool(self.page.run_js(script))
        except Exception:
            return False

    def _fill_tags(self, tags: Any) -> None:
        """Fill video tags."""
        if not tags:
            return
        if not isinstance(tags, list):
            tags = [str(tags)]
        self._click_first(
            ("#toggle-button", "text:Show more", "text:Hiện thêm"),
            "show more",
        )
        tag_input = self._find(
            (
                "@aria-label=Tags",
                "@aria-label=Thẻ",
                "input[placeholder='Add tag']",
                "input[placeholder='Thêm thẻ']",
            ),
            timeout=3,
        )
        if not self._input(tag_input, ",".join(str(tag) for tag in tags), "tags"):
            self.logger.warning("YouTube tags input not found — tags not filled")
