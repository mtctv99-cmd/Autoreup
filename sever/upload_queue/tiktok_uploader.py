from __future__ import annotations

import logging
import socket
import tempfile
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from DrissionPage import ChromiumOptions, ChromiumPage

from sever.config.static import get_upload_agent_enabled
from sever.upload_queue.base_agent import BaseAgentUploader

logger = logging.getLogger(__name__)


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(('127.0.0.1', 0))
        return s.getsockname()[1]


class TikTokManifestUploader(BaseAgentUploader):
    upload_url = "https://www.tiktok.com/tiktokstudio/upload"

    def __init__(self, profile_path: str, log: logging.Logger | None = None, job_id: str | None = None) -> None:
        super().__init__(
            platform="tiktok",
            profile_path=profile_path,
            log=log or logger,
            job_id=job_id,
        )
        self.page: ChromiumPage | None = None

    def upload(self, video_path: str, metadata: dict[str, Any]) -> dict[str, Any]:
        # Pre-check validation before opening browser
        check_err = self.pre_check(video_path, metadata)
        if check_err:
            self.write_failure_report(
                failed_step="pre_check",
                error_code=check_err.get("error_code", "PRE_CHECK_FAILED"),
                ui_error_text=check_err.get("error"),
                suggested_fix="Fix input video file or caption length before upload.",
            )
            return check_err

        try:
            caption = str(metadata.get("caption") or metadata.get("title") or "").strip()

            # Step 1: Open Page & Verify Auth
            try:
                self.execute_step(
                    1,
                    "open_studio",
                    action=self._step_open_studio,
                    take_screenshot=self._take_screenshot,
                    expected_goal="Open TikTok Studio upload page and verify session",
                    page_text_provider=self._page_body_text,
                    heal_callback=self._dismiss_popup_by_text,
                )
            except Exception:
                raise

            # AI Gate 1: Check Channel / Account
            expected_channel = str(metadata.get("channel_name") or metadata.get("channel_id") or "").strip()
            if expected_channel and self.page:
                page_text = self._page_body_text()
                chan_check = self.ai_verify_channel(expected_channel, page_text=page_text)
                if not chan_check.get("matched", True) and chan_check.get("confidence", 0) > 0.85:
                    self.logger.warning("AI Sentinel TikTok channel mismatch: detected=%s, expected=%s",
                                        chan_check.get("detected_channel"), expected_channel)

            # Check if post already uploaded
            if caption and self._post_already_uploaded(caption):
                self.logger.info("TikTok upload: post already uploaded — skipping re-upload")
                return {
                    "ok": True,
                    "platform": "tiktok",
                    "status": "published",
                    "url": "https://www.tiktok.com/tiktokstudio/content",
                    "note": "already-uploaded",
                    "timestamp": datetime.now().isoformat(),
                }

            # Step 2: Upload File
            self.execute_step(
                2,
                "upload_file",
                action=lambda: self._step_upload_file(video_path),
                take_screenshot=self._take_screenshot,
                expected_goal="Select video file and begin upload",
                page_text_provider=self._page_body_text,
                heal_callback=self._dismiss_popup_by_text,
            )

            # Step 3: Wait Processing
            self.execute_step(
                3,
                "wait_processing",
                action=self._step_wait_processing,
                take_screenshot=self._take_screenshot,
                expected_goal="Wait for video processing and copyright check to complete",
                page_text_provider=self._page_body_text,
                heal_callback=self._dismiss_popup_by_text,
            )

            # Step 4: Fill Caption
            self.execute_step(
                4,
                "fill_caption",
                action=lambda: self._step_fill_caption(caption),
                take_screenshot=self._take_screenshot,
                expected_goal="Fill video caption and hashtags",
                page_text_provider=self._page_body_text,
                heal_callback=self._dismiss_popup_by_text,
            )

            # Step 5: Click Post & Confirm
            self.execute_step(
                5,
                "click_post",
                action=self._step_click_post,
                take_screenshot=self._take_screenshot,
                expected_goal="Click Post button and verify submission confirmation",
                page_text_provider=self._page_body_text,
                heal_callback=self._dismiss_popup_by_text,
            )

            # AI Gate 3: Final confirmation
            if self.page:
                page_text = self._page_body_text()
                current_url = getattr(self.page, "url", "")
                done_check = self.ai_verify_upload_done(page_text=page_text, current_url=current_url)
                self.logger.info("AI Sentinel TikTok final verification: is_done=%s, status=%s",
                                 done_check.get("is_done"), done_check.get("status"))


            return {
                "ok": True,
                "platform": "tiktok",
                "status": "published",
                "url": "https://www.tiktok.com/tiktokstudio/content",
                "timestamp": datetime.now().isoformat(),
            }

        except Exception as exc:
            self.logger.error("TikTok upload failed: %s", exc, exc_info=True)
            ui_err = self._scrape_ui_error_text()
            last_failed_step = self.step_history[-1]["name"] if self.step_history else "unknown"
            self.write_failure_report(
                failed_step=last_failed_step,
                error_code="UPLOAD_STEP_FAILED",
                ui_error_text=ui_err or str(exc),
                suggested_fix="Check failure screenshot and UI alert text in log folder.",
            )
            return {
                "ok": False,
                "platform": "tiktok",
                "status": "failed",
                "error": str(exc),
                "ui_error": ui_err,
                "timestamp": datetime.now().isoformat(),
            }
        finally:
            self._close_page()

    def _take_screenshot(self, target_path: Path) -> bool:
        if self.page is None:
            return False
        try:
            target_path.parent.mkdir(parents=True, exist_ok=True)
            self.page.get_screenshot(save_path=str(target_path))
            return True
        except Exception:
            return False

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
        try:
            btn = self.page.ele(f"text:{button_text}", timeout=1.0)
            if btn:
                btn.click()
                return True
            btn = self.page.ele(f"xpath://button[contains(., '{button_text}')]", timeout=1.0)
            if btn:
                btn.click()
                return True
        except Exception:
            pass
        return False


    def _scrape_ui_error_text(self) -> str | None:
        if self.page is None:
            return None
        target = self._target()
        for sel in (
            "xpath://div[contains(@class, 'error')]",
            "xpath://div[contains(@class, 'modal')]//div[contains(@class, 'content')]",
            "xpath://div[contains(@class, 'toast')]",
            "xpath://span[contains(@class, 'error')]",
        ):
            try:
                el = target.ele(sel, timeout=0.5)
                if el and el.text.strip():
                    return el.text.strip()
            except Exception:
                continue
        return None

    def _step_open_studio(self) -> None:
        self._open_page()
        if not self._ensure_upload_page():
            raise RuntimeError("TikTok upload page is not available or account is not logged in")

    def _step_upload_file(self, video_path: str) -> None:
        if not self._upload_file(video_path):
            raise RuntimeError("TikTok file input was not found or upload did not start")

    def _step_wait_processing(self) -> None:
        if not self._wait_until_post_ready():
            raise RuntimeError("TikTok upload did not become ready to post")

    def _step_fill_caption(self, caption: str) -> None:
        self._fill_caption(caption)

    def _step_click_post(self) -> None:
        if not self._click_post():
            raise RuntimeError("TikTok post button could not be clicked or confirmed")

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
        options.set_argument("--password-store=basic")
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

        # Check Redis dynamic selector cache first
        cached = self.get_cached_selector("file_input")
        if cached:
            try:
                element = target.ele(cached, timeout=1)
                if element:
                    return element
            except Exception:
                pass

        for selector in (
            "tag:input@type=file",
            "@type=file",
            "xpath://input[@type='file']",
            ".upload-btn-input",
        ):
            try:
                element = target.ele(selector, timeout=1)
                if element:
                    self.save_cached_selector("file_input", selector)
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

        cached = self.get_cached_selector("caption_box")
        if cached:
            try:
                element = target.ele(cached, timeout=1)
                if element:
                    return element
            except Exception:
                pass

        for selector in (
            "xpath://div[@data-e2e='caption_container']//div[@contenteditable='true']",
            "xpath://div[@data-e2e='video_title']//div[@contenteditable='true']",
            "[contenteditable=true]",
            ".public-DraftEditor-content",
        ):
            try:
                element = target.ele(selector, timeout=1)
                if element:
                    self.save_cached_selector("caption_box", selector)
                    return element
            except Exception:
                continue
        return None

    def _post_already_uploaded(self, caption: str) -> bool:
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
        already_exists = False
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
                if text and (text == caption or caption in text):
                    already_exists = True
                    break
            if already_exists:
                break

        # If not uploaded yet, navigate back to upload page so subsequent upload steps succeed!
        if not already_exists:
            try:
                self.page.get(self.upload_url)
                time.sleep(3)
            except Exception:
                pass

        return already_exists

    def _fill_caption(self, caption: str) -> None:
        if not caption.strip():
            return
        box = self._caption_box()
        if box is None:
            self._dismiss_all_popups()
            time.sleep(3)
            box = self._caption_box()
        if box is None:
            self.logger.warning("TikTok caption box not found — caption not filled (cosmetic)")
            return
        safe_caption = caption[:2200]
        box.click()
        try:
            box.run_js("this.focus(); document.execCommand('selectAll', false); document.execCommand('delete', false);")
            box.run_js("this.focus(); document.execCommand('insertText', false, arguments[0]);", safe_caption)
        except Exception:
            box.input(safe_caption)

    def _post_button(self):
        target = self._target()

        cached = self.get_cached_selector("post_button")
        if cached:
            try:
                button = target.ele(cached, timeout=0.5)
                if button:
                    return button
            except Exception:
                pass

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
                    self.save_cached_selector("post_button", selector)
                    return button
            except Exception:
                continue
        return None

    def _click_post(self) -> bool:
        button = self._post_button()
        if button is None:
            self.logger.warning("TikTok post button not found")
            return False

        deadline = time.time() + 60
        while not button.states.is_enabled:
            if time.time() > deadline:
                self.logger.warning("TikTok post button not enabled after 60s")
                self._dismiss_all_popups()
                if button.states.is_enabled:
                    break
                return False
            self._dismiss_all_popups()
            time.sleep(2)

        self._dismiss_all_popups()
        time.sleep(1)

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
                if self._post_button() is None or not self._post_button().states.is_enabled:
                    continue
            except Exception:
                continue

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

        return self._confirm_post_started_or_done()

    def _dismiss_all_popups(self) -> None:
        assert self.page is not None
        self._accept_native_alert_if_present()

        for selector in (
            "xpath://div[@role='dialog']//button[contains(text(), 'Xác nhận')]",
            "xpath://div[@role='dialog']//button[contains(text(), 'Confirm')]",
            "xpath://div[@role='dialog']//button[contains(text(), 'Tiếp tục')]",
            "xpath://div[@role='dialog']//button[contains(text(), 'Continue')]",
            "xpath://div[@role='dialog']//button[contains(text(), 'Review')]",
            "xpath://div[@role='dialog']//button[contains(text(), 'Check')]",
            "xpath://div[@role='dialog']//button[contains(text(), 'OK')]",
            "xpath://div[@role='dialog']//button[contains(text(), 'Got it')]",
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
