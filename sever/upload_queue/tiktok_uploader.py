from __future__ import annotations

import logging
import socket
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from DrissionPage import ChromiumOptions, ChromiumPage

logger = logging.getLogger(__name__)


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(('127.0.0.1', 0))
        return s.getsockname()[1]


class TikTokManifestUploader:
    upload_url = "https://www.tiktok.com/tiktokstudio/upload"

    def __init__(self, profile_path: str, log: logging.Logger | None = None) -> None:
        self.profile_path = Path(profile_path)
        self.logger = log or logger
        self.page: ChromiumPage | None = None

    def upload(self, video_path: str, metadata: dict[str, Any]) -> dict[str, Any]:
        try:
            caption = str(metadata.get("caption") or metadata.get("title") or "").strip()
            self._open_page()
            if not self._ensure_upload_page():
                raise RuntimeError("TikTok upload page is not available or account is not logged in")
            if caption:
                existing = self._post_already_uploaded(caption)
                if existing:
                    self.logger.info("TikTok upload: post already uploaded — skipping re-upload")
                    return {
                        "ok": True,
                        "platform": "tiktok",
                        "status": "published",
                        "url": "https://www.tiktok.com/tiktokstudio/content",
                        "note": "already-uploaded",
                        "timestamp": datetime.now().isoformat(),
                    }
            if not self._upload_file(video_path):
                raise RuntimeError("TikTok file input was not found or upload did not start")
            if not self._wait_until_post_ready():
                raise RuntimeError("TikTok upload did not become ready to post")
            self._fill_caption(str(metadata.get("caption") or metadata.get("title") or ""))
            if not self._click_post():
                raise RuntimeError("TikTok post button could not be clicked or confirmed")
            return {
                "ok": True,
                "platform": "tiktok",
                "status": "published",
                "url": "https://www.tiktok.com/tiktokstudio/content",
                "timestamp": datetime.now().isoformat(),
            }
        except Exception as exc:
            self.logger.error("TikTok upload failed: %s", exc, exc_info=True)
            return {
                "ok": False,
                "platform": "tiktok",
                "status": "failed",
                "error": str(exc),
                "timestamp": datetime.now().isoformat(),
            }
        finally:
            self._close_page()

    def _open_page(self) -> None:
        if not self.profile_path.is_dir():
            raise FileNotFoundError(f"Browser profile path not found: {self.profile_path}")
        if not (self.profile_path / "Default").is_dir():
            raise FileNotFoundError(f"Browser profile Default directory not found: {self.profile_path}")
        options = ChromiumOptions(read_file=False)
        options.set_user_data_path(str(self.profile_path))
        options.set_argument("--disable-blink-features=AutomationControlled")
        options.set_argument("--disable-infobars")
        options.set_argument("--no-first-run")
        options.set_argument("--no-default-browser-check")
        options.set_argument("--no-sandbox")
        options.set_argument("--disable-dev-shm-usage")
        # Chrome ≥150 + DrissionPage 4.x: use set_local_port for CDP discovery.
        # NOT options.auto_port() — that would override set_user_data_path with a temp dir.
        options.set_local_port(_find_free_port())
        self.page = ChromiumPage(options)

    def _close_page(self) -> None:
        if self.page is None:
            return
        try:
            self.page.quit()
        except Exception as exc:
            self.logger.debug("TikTok browser cleanup failed: %s", exc)
        finally:
            self.page = None

    def _ensure_upload_page(self) -> bool:
        assert self.page is not None
        for _ in range(2):
            self.page.get(self.upload_url)
            time.sleep(5)
            self._dismiss_all_popups()
            if self._file_input() is not None:
                return True
            current_url = str(getattr(self.page, "url", "") or "").lower()
            if "login" in current_url or "signin" in current_url:
                return False
        return "tiktokstudio/upload" in str(getattr(self.page, "url", "") or "").lower()

    def _target(self):
        assert self.page is not None
        try:
            frame = self.page.get_frame("@src^https://www.tiktok.com/tiktokstudio")
            if frame:
                return frame
        except Exception:
            pass
        return self.page

    def _file_input(self):
        target = self._target()
        for selector in (
            "xpath://input[@type='file']",
            "input[type=file]",
            "input[accept*='video']",
            ".upload-btn-input",
        ):
            try:
                element = target.ele(selector, timeout=1)
                if element:
                    return element
            except Exception:
                continue
        return None

    def _upload_file(self, video_path: str) -> bool:
        path = Path(video_path)
        if not path.is_file():
            raise FileNotFoundError(f"Upload video missing: {video_path}")
        file_input = self._file_input()
        if file_input is None:
            return False
        file_input.input(str(path.resolve()))
        time.sleep(5)
        return True

    def _wait_until_post_ready(self, timeout_seconds: int = 20 * 60) -> bool:
        start = time.time()
        while time.time() - start < timeout_seconds:
            self._dismiss_all_popups()
            target = self._target()
            post_button = self._post_button()
            if post_button and post_button.states.is_enabled:
                uploading = target.ele("text:Uploading", timeout=0.1) or target.ele("text:Đang tải lên", timeout=0.1)
                if not uploading:
                    return True
            for selector in ("text:Manage your posts", "text:Quản lý bài đăng của bạn", "text:Upload another video", "text:Tải lên video khác"):
                if target.ele(selector, timeout=0.1):
                    return True
            time.sleep(3)
        return False

    def _caption_box(self):
        target = self._target()
        for selector in (
            "xpath://div[@data-e2e='caption_container']//div[@contenteditable='true']",
            "xpath://div[@data-e2e='video_title']//div[@contenteditable='true']",
            "[contenteditable=true]",
            ".public-DraftEditor-content",
        ):
            try:
                element = target.ele(selector, timeout=1)
                if element:
                    return element
            except Exception:
                continue
        return None

    def _post_already_uploaded(self, caption: str) -> bool:
        """Best-effort dedup: check the content list for a post with this caption.

        Makes retries idempotent after a publish succeeded but confirmation
        timed out. Best-effort: any failure (network, DOM drift) returns False
        and the upload proceeds.
        """
        if self.page is None:
            return False
        try:
            self.page.get("https://www.tiktok.com/tiktokstudio/content")
        except Exception:
            self.logger.debug("TikTok dedup: could not navigate to content list")
            return False
        time.sleep(5)
        self._dismiss_all_popups()
        target = self._target()
        for selector in (
            "xpath://div[@data-e2e='video-card']//span[contains(@data-e2e, 'video_desc')]",
            "xpath://span[@data-e2e='video_desc']",
            "xpath://div[contains(@data-e2e, 'video_desc')]",
        ):
            try:
                items = target.eles(selector, timeout=2)
            except Exception:
                continue
            if not items:
                continue
            for item in items:
                try:
                    text = str(getattr(item, "text", "") or "").strip()
                except Exception:
                    continue
                if text and text == caption:
                    return True
                if caption and caption in text:
                    return True
        return False

    def _fill_caption(self, caption: str) -> None:
        if not caption.strip():
            return
        box = self._caption_box()
        if box is None:
            # One retry after popups: a dialog can cover the caption box.
            self._dismiss_all_popups()
            time.sleep(3)
            box = self._caption_box()
        if box is None:
            self.logger.warning("TikTok caption box not found — caption not filled (cosmetic)")
            return
        safe_caption = caption[:4000]
        box.click()
        try:
            box.run_js("this.focus(); document.execCommand('selectAll', false); document.execCommand('delete', false);")
            box.run_js("this.focus(); document.execCommand('insertText', false, arguments[0]);", safe_caption)
        except Exception:
            box.input(safe_caption)

    def _post_button(self):
        target = self._target()
        for selector in (
            "xpath://button[@data-e2e='post_video_button']",
            "xpath://div[@data-e2e='post_video_button']",
            "xpath://button[contains(text(), 'Đăng')]",
            "xpath://button[contains(text(), 'Post')]",
            "css:button[class*='btn-post']",
        ):
            try:
                button = target.ele(selector, timeout=0.5)
                if button:
                    return button
            except Exception:
                continue
        return None

    def _click_post(self) -> bool:
        button = self._post_button()
        if button is None:
            self.logger.warning("TikTok post button not found")
            self._screenshot("post_button_missing")
            return False

        deadline = time.time() + 60
        while not button.states.is_enabled:
            if time.time() > deadline:
                self.logger.warning("TikTok post button not enabled after 60s")
                self._dismiss_all_popups()
                # One more try after dismiss
                if button.states.is_enabled:
                    break
                self._screenshot("post_button_disabled")
                return False
            self._dismiss_all_popups()
            time.sleep(2)

        # Dismiss any popups before clicking
        self._dismiss_all_popups()
        time.sleep(1)

        # Try clicking (multiple approaches)
        for click_fn in (
            lambda: button.click(),
            lambda: self.page.run_js("arguments[0].click()", button),
            lambda: button.click.left(),
            lambda: self.page.run_js(
                "arguments[0].dispatchEvent(new MouseEvent('click', {bubbles:true}))",
                button,
            ),
        ):
            try:
                click_fn()
                time.sleep(2)
                self._dismiss_all_popups()
                if self._confirm_post_started_or_done():
                    return True
                # Check if a new dialog appeared
                if self._post_button() is None or not self._post_button().states.is_enabled:
                    continue
            except Exception:
                continue

        # After all click attempts, handle "Post now" dialog + wait for confirmation
        for _ in range(12):
            if self._confirm_post_started_or_done():
                return True
            self._dismiss_all_popups()
            for sel in (
                "xpath:/html/body/div[6]/div/div/div[3]/button[2]",
                "xpath://button[contains(text(), 'Post now')]",
                "xpath://button[contains(text(), 'Đăng ngay')]",
                "xpath://span[text()='Post now']/..",
                "xpath://span[text()='Đăng ngay']/..",
                "xpath://div[contains(text(), 'Post now')]",
                "xpath://div[contains(text(), 'Đăng ngay')]",
                "xpath://div[contains(@class, 'modal')]//button[contains(text(), 'Post')]",
                "xpath://div[contains(@class, 'modal')]//button[contains(text(), 'Đăng')]",
            ):
                try:
                    btn = self._target().ele(sel, timeout=0.3)
                    if btn and btn.states.is_enabled:
                        btn.click()
                        time.sleep(1)
                except Exception:
                    continue
            time.sleep(2)

        self._screenshot("post_failed")
        return self._confirm_post_started_or_done()

    def _dismiss_all_popups(self) -> None:
        assert self.page is not None
        # Native browser alerts
        self._accept_native_alert_if_present()

        # Role=dialog popups (confirmation, warning, notification)
        for selector in (
            "xpath://div[@role='dialog']//button[contains(text(), 'Xác nhận')]",
            "xpath://div[@role='dialog']//button[contains(text(), 'Confirm')]",
            "xpath://div[@role='dialog']//button[contains(text(), 'Tiếp tục')]",
            "xpath://div[@role='dialog']//button[contains(text(), 'Continue')]",
            "xpath://div[@role='dialog']//button[contains(text(), 'Review')]",
            "xpath://div[@role='dialog']//button[contains(text(), 'Check')]",
            "xpath://div[@role='dialog']//button[contains(text(), 'OK')]",
            "xpath://div[@role='dialog']//button[contains(text(), 'Got it')]",
            # NOTE: publish-confirm buttons (Đăng/Post/Post now/Đăng ngay) are
            # deliberately NOT here — clicking them would confirm the publish.
            # The explicit confirm-loop in _click_post handles them.
            "xpath://div[@role='dialog']//button[contains(text(), 'Đồng ý')]",
            "xpath://div[@role='dialog']//button[contains(text(), 'Agree')]",
        ):
            try:
                btn = self.page.ele(selector, timeout=0.3)
                if btn and btn.states.is_enabled:
                    btn.click()
                    time.sleep(0.3)
            except Exception:
                continue

        # Toast/notification close buttons
        for selector in (
            "xpath://div[contains(@class, 'toast')]//button",
            "xpath://div[contains(@class, 'notification')]//button",
            "xpath://button[@aria-label='Close']",
            "xpath://button[@aria-label='close']",
            "xpath://span[@class='close']",
            "xpath://div[contains(@class, 'close')]",
        ):
            try:
                btn = self.page.ele(selector, timeout=0.3)
                if btn and btn.states.is_enabled:
                    btn.click()
                    time.sleep(0.3)
            except Exception:
                continue

    def _screenshot(self, label: str) -> None:
        assert self.page is not None
        try:
            import tempfile
            path = Path(tempfile.gettempdir()) / f"tiktok_{label}.png"
            self.page.get_screenshot(save_path=str(path))
            self.logger.info("TikTok screenshot saved to %s (url=%s)", path, self.page.url)
        except Exception as exc:
            self.logger.debug("TikTok screenshot failed: %s", exc)

    def _accept_native_alert_if_present(self) -> None:
        assert self.page is not None
        try:
            self.page.handle_alert(accept=True, timeout=1)
        except Exception:
            return

    def _confirm_post_started_or_done(self) -> bool:
        assert self.page is not None
        deadline = time.time() + 45
        while time.time() < deadline:
            current_url = str(getattr(self.page, "url", "") or "").lower()
            if "/tiktokstudio/content" in current_url:
                return True
            target = self._target()
            for selector in (
                "text:Manage your posts", "text:Quản lý bài đăng của bạn",
                "text:Upload another video", "text:Tải lên video khác",
                "text:Posted", "text:Đã đăng",
                "text:Đăng thành công", "text:Posted successfully",
            ):
                if target.ele(selector, timeout=0.1):
                    return True
            self._dismiss_all_popups()
            time.sleep(1)
        return False
