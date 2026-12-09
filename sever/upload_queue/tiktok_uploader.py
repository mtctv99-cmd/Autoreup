from __future__ import annotations

import logging
import re
import socket
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from DrissionPage import ChromiumOptions, ChromiumPage

from sever.config.static import get_browser_headless_mode, get_upload_agent_enabled
from sever.upload_queue.base_agent import BaseAgentUploader, dedup_key

logger = logging.getLogger(__name__)

# Worker parks failed entries whose last_error contains "reconcile manually":
# retrying an unconfirmed post can publish a duplicate.
RECONCILE_HINT = "reconcile manually"
_NO_AUTO_RETRY_HINT = "set no_auto_retry=true to park this entry"
_CONFIRMED_STATUSES = {"PUBLISHED", "SCHEDULED"}


def _normalize_time(value: str) -> str:
    match = re.search(r"(\d{1,2}):(\d{2})", str(value or ""))
    if not match:
        return ""
    return f"{int(match.group(1)):02d}:{match.group(2)}"


_EN_MONTH_MAP = {
    "jan": 1, "january": 1,
    "feb": 2, "february": 2,
    "mar": 3, "march": 3,
    "apr": 4, "april": 4,
    "may": 5,
    "jun": 6, "june": 6,
    "jul": 7, "july": 7,
    "aug": 8, "august": 8,
    "sep": 9, "sept": 9, "september": 9,
    "oct": 10, "october": 10,
    "nov": 11, "november": 11,
    "dec": 12, "december": 12,
}


def _normalize_date(value: str, target_date: str = "") -> str:
    """Chuẩn hóa chuỗi ngày (YYYY-MM-DD, DD/MM/YYYY, 'Dec 9, 2026', '9 Dec 2026'...) về YYYY-MM-DD."""
    raw = str(value or "").strip()
    if not raw:
        return ""
    m_iso = re.search(r"(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})", raw)
    if m_iso:
        return f"{int(m_iso.group(1)):04d}-{int(m_iso.group(2)):02d}-{int(m_iso.group(3)):02d}"
    m_dmy = re.search(r"(\d{1,2})[-/.](\d{1,2})[-/.](\d{4})", raw)
    if m_dmy:
        a, b, y = int(m_dmy.group(1)), int(m_dmy.group(2)), int(m_dmy.group(3))
        cand_dmy = f"{y:04d}-{b:02d}-{a:02d}" if 1 <= b <= 12 and 1 <= a <= 31 else ""
        cand_mdy = f"{y:04d}-{a:02d}-{b:02d}" if 1 <= a <= 12 and 1 <= b <= 31 else ""
        if target_date and target_date in (cand_dmy, cand_mdy):
            return target_date
        return cand_dmy or cand_mdy
    # Dạng chữ tiếng Anh: "Dec 9, 2026" hoặc "December 09, 2026"
    m_en1 = re.search(r"\b([A-Za-z]{3,9})\.?\s+(\d{1,2}),?\s+(\d{4})\b", raw)
    if m_en1:
        mon = _EN_MONTH_MAP.get(m_en1.group(1).lower())
        if mon:
            return f"{int(m_en1.group(3)):04d}-{mon:02d}-{int(m_en1.group(2)):02d}"
    # Dạng "9 Dec 2026"
    m_en2 = re.search(r"\b(\d{1,2})\s+([A-Za-z]{3,9})\.?,?\s+(\d{4})\b", raw)
    if m_en2:
        mon = _EN_MONTH_MAP.get(m_en2.group(2).lower())
        if mon:
            return f"{int(m_en2.group(3)):04d}-{mon:02d}-{int(m_en2.group(1)):02d}"
    return raw


def _schedule_values_match(final_date: str, final_time: str, target_date: str, target_time: str) -> bool:
    return (
        _normalize_date(final_date, target_date) == target_date
        and _normalize_time(final_time) == target_time
    )


def _calendar_matches_month_year(cal_title: str, target_month: int, target_year: int) -> bool:
    """Kiểm tra tiêu đề lịch có khớp đúng tháng & năm đích (tránh substring 'tháng 1' khớp nhầm 'tháng 10/11/12')."""
    title = str(cal_title or "").strip().lower()
    if not title or str(target_year) not in title:
        return False
    en_full = [
        "january", "february", "march", "april", "may", "june",
        "july", "august", "september", "october", "november", "december",
    ]
    en_short = ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"]
    m_full = en_full[target_month - 1]
    m_short = en_short[target_month - 1]
    if re.search(rf"\btháng\s+0?{target_month}\b", title):
        return True
    if re.search(rf"\b({m_full}|{m_short})\b", title):
        return True
    if re.search(rf"(?:{target_year}[-/.年]\s*0?{target_month}\b|\b0?{target_month}[-/.]\s*{target_year})", title):
        return True
    return False


class _PostOutcomeUnconfirmed(RuntimeError):
    """Post click happened (or may have) but no clear success signal exists."""


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(('127.0.0.1', 0))
        return s.getsockname()[1]


TIKTOK_ACCOUNT_ALIASES: dict[str, list[str]] = {
    "8ce8f2ac": ["thanh.ch.mai", "MTC_DO Thi_chudicanh", "chudicanh"],
    "3636ffd1": ["shortflimkhua", "Shortflim_shortflimkhua"],
    "c6674ea9": ["chumai1403", "Tu Tiên_Maika Studio _ 1", "Tu Tiên"],
    "369bc778": ["hng.bin.ngoi.ng", "HÓng"],
    "5e9b18f3": ["hongtranapi3", "Shortfilm_Đi Cảnh", "Đi Cảnh"],
    "91ea42e9": ["hongtranapi3", "Recap_hongtran"],
    "9ac08ffd": ["Maikastudio_Review"],
    "100fcb36": ["Tutiên_MTC_ST_02"],
}

class TikTokManifestUploader(BaseAgentUploader):
    upload_url = "https://www.tiktok.com/tiktokstudio/upload"

    def __init__(
        self,
        profile_path: str,
        log: logging.Logger | None = None,
        job_id: str | None = None,
        redis_client: Any = None,
    ) -> None:
        super().__init__(
            platform="tiktok",
            profile_path=profile_path,
            log=log or logger,
            job_id=job_id,
            redis_client=redis_client,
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

        post_click_attempted = False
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
            channel_id = str(metadata.get("channel_id") or "").strip()
            if expected_channel and self.page:
                page_text = self._page_body_text()
                valid_aliases = list(TIKTOK_ACCOUNT_ALIASES.get(channel_id, []))
                if expected_channel:
                    valid_aliases.append(expected_channel)
                matched_alias = any(alias.lower() in page_text.lower() for alias in valid_aliases if len(alias) >= 4)
                if not matched_alias:
                    chan_check = self.ai_verify_channel(expected_channel, page_text=page_text)
                    detected = str(chan_check.get("detected_channel") or "").strip()
                    is_real_mismatch = (
                        not chan_check.get("matched", True)
                        and chan_check.get("confidence", 0) > 0.85
                        and detected.lower() not in {"", "none", "none detected", "unknown", "null", "n/a", "not found"}
                        and "not found" not in detected.lower()
                        and "no channel" not in detected.lower()
                        and "not visible" not in detected.lower()
                        and "creator center" not in detected.lower()
                        and expected_channel.lower() not in detected.lower()
                        and detected.lower() not in expected_channel.lower()
                    )
                    if is_real_mismatch:
                        err = (
                            f"AI Sentinel TikTok channel mismatch: detected='{detected}', "
                            f"expected='{expected_channel}'. Aborted upload to prevent posting to wrong channel!"
                        )
                        self.logger.error(err)
                        raise RuntimeError(err)
                    elif not chan_check.get("matched", True):
                        self.logger.warning(
                            "AI Sentinel TikTok: channel name not visible in page text (detected='%s', expected='%s'). Proceeding with profile session.",
                            detected, expected_channel,
                        )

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

            # Guard: TikTok does not support long videos (> 10 minutes)
            try:
                import subprocess
                probe = subprocess.run(
                    ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=noprint_wrappers=1:nokey=1", video_path],
                    capture_output=True, text=True, timeout=10
                )
                v_dur = float(probe.stdout.strip()) if probe.returncode == 0 else 0.0
                if v_dur > 600.0:
                    self.logger.warning(
                        "TikTok upload: video duration %.1fs exceeds TikTok 10-minute limit — skipping upload",
                        v_dur,
                    )
                    return {
                        "ok": True,
                        "platform": "tiktok",
                        "status": "skipped",
                        "note": f"duration {v_dur:.1f}s exceeds TikTok 10m limit",
                        "timestamp": datetime.now().isoformat(),
                    }
            except Exception as probe_err:
                self.logger.debug("TikTok upload: duration probe failed: %s", probe_err)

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

            # Step 5: Schedule (if requested)
            scheduled_time = metadata.get("scheduled_time")
            if scheduled_time:
                self.execute_step(
                    5,
                    "set_schedule",
                    action=lambda: self._step_set_schedule(scheduled_time),
                    take_screenshot=self._take_screenshot,
                    expected_goal="Configure schedule date and time for video",
                    page_text_provider=self._page_body_text,
                    heal_callback=self._dismiss_popup_by_text,
                )

            # Step 6: Click Post & Confirm. From here on a failure is ambiguous:
            # the post may already exist, so never allow silent auto-retry.
            post_click_attempted = True
            self.execute_step(
                6 if scheduled_time else 5,
                "click_post",
                action=self._step_click_post,
                take_screenshot=self._take_screenshot,
                expected_goal="Click Post/Schedule button and verify submission confirmation",
                page_text_provider=self._page_body_text,
                heal_callback=self._dismiss_popup_by_text,
            )

            # AI Gate 3: Final confirmation
            if not self.page:
                raise _PostOutcomeUnconfirmed("browser page closed before final verification")
            page_text = self._page_body_text()
            current_url = getattr(self.page, "url", "")
            done_check = self.ai_verify_upload_done(page_text=page_text, current_url=current_url)
            is_done = done_check.get("is_done") is True
            status = str(done_check.get("status") or "").strip().upper()
            self.logger.info("AI Sentinel TikTok final verification: is_done=%s, status=%s", is_done, status or "unknown")
            if status == "FAILED":
                raise _PostOutcomeUnconfirmed(f"AI verification reported status={status}")
            if not (is_done and status in _CONFIRMED_STATUSES):
                # TikTok AI gate has no deterministic detector and answers
                # is_done=False/PROCESSING even for a successful post. Keep the
                # normal flow only while the page still shows a post-click
                # confirmation; otherwise park instead of risking a duplicate.
                # ponytail: no TikTok detector added in ai_sentinel; upgrade
                # when Gate 3 gains real deterministic TikTok signals.
                if not self._confirm_post_started_or_done():
                    raise _PostOutcomeUnconfirmed(
                        f"AI verification did not confirm publication "
                        f"(is_done={is_done}, status={status or 'unknown'})"
                    )

            is_scheduled = bool(scheduled_time)
            return {
                "ok": True,
                "platform": "tiktok",
                "status": "scheduled" if is_scheduled else "published",
                "scheduled_time": scheduled_time if is_scheduled else None,
                "url": "https://www.tiktok.com/tiktokstudio/content",
                "timestamp": datetime.now().isoformat(),
            }

        except Exception as exc:
            self.logger.error("TikTok upload failed: %s", exc, exc_info=True)
            ui_err = self._scrape_ui_error_text()
            last_failed_step = self.step_history[-1]["name"] if self.step_history else "unknown"
            if post_click_attempted:
                return self._unconfirmed_post_result(str(exc), ui_err)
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

    def _unconfirmed_post_result(self, reason: str, ui_error: str | None) -> dict[str, Any]:
        """Fail closed: worker parks entries carrying the reconcile marker."""
        message = (
            f"TikTok post outcome unconfirmed: {reason}; {RECONCILE_HINT}; {_NO_AUTO_RETRY_HINT}"
        )
        self.write_failure_report(
            failed_step="click_post",
            error_code="POST_OUTCOME_UNCONFIRMED",
            ui_error_text=ui_error or reason,
            suggested_fix=(
                "Open TikTok Studio content list and confirm whether the video is published "
                f"or scheduled before retrying; {_NO_AUTO_RETRY_HINT}."
            ),
        )
        return {
            "ok": False,
            "platform": "tiktok",
            "status": "failed",
            "error": message,
            "error_code": "POST_OUTCOME_UNCONFIRMED",
            "no_auto_retry": True,
            "ui_error": ui_error,
            "timestamp": datetime.now().isoformat(),
        }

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
        self._session_verified = False
        self._open_page()
        if not self._ensure_upload_page():
            raise RuntimeError("TikTok upload page is not available or account is not logged in")
        self._session_verified = True

    def _step_upload_file(self, video_path: str) -> None:
        if not self._upload_file(video_path):
            raise RuntimeError("TikTok file input was not found or upload did not start")

    def _step_wait_processing(self) -> None:
        if not self._wait_until_post_ready():
            raise RuntimeError("TikTok upload did not become ready to post")

    def _step_fill_caption(self, caption: str) -> None:
        self._fill_caption(caption)

    def _step_set_schedule(self, scheduled_time: str) -> None:
        if not self._set_schedule(scheduled_time):
            raise RuntimeError(f"Failed to configure TikTok schedule: {scheduled_time}")

    def _step_click_post(self) -> None:
        if not self._click_post():
            raise RuntimeError("TikTok post button could not be clicked or confirmed")

    def _open_page(self) -> None:
        from sever.upload_queue.base_agent import (
            prepare_browser_profile_dir,
            restore_cookies_if_invalid,
        )
        from sever.services.browser_profile_sessions import COOKIE_BACKEND_ARG
        if not self.profile_path.is_dir():
            raise FileNotFoundError(f"Browser profile path not found: {self.profile_path}")
        if not (self.profile_path / "Default").is_dir():
            raise FileNotFoundError(f"Browser profile Default directory not found: {self.profile_path}")

        prepare_browser_profile_dir(
            self.profile_path,
            self.logger,
            redis_client=self.redis_client,
            owner_hint=self.job_id,
        )
        restore_cookies_if_invalid(self.profile_path, "tiktok", self.logger)

        options = ChromiumOptions(read_file=False)
        options.set_user_data_path(str(self.profile_path))
        options.set_argument("--disable-blink-features=AutomationControlled")
        options.set_argument("--disable-infobars")
        options.set_argument("--no-first-run")
        options.set_argument("--no-default-browser-check")
        options.set_argument("--no-sandbox")
        options.set_argument("--disable-dev-shm-usage")
        # Match browser_controller's cookie encryption backend; otherwise the
        # uploader cannot decrypt sessionid and treats a live profile as logged out.
        options.set_argument(COOKIE_BACKEND_ARG)
        options.set_argument("--no-profile-picker")
        options.set_argument("--profile-directory=Default")
        options.set_local_port(_find_free_port())
        if get_browser_headless_mode():
            options.headless(True)
            options.set_argument("--headless=new")
        self.page = ChromiumPage(options)

    def _close_page(self) -> None:
        from sever.upload_queue.base_agent import cleanup_browser_profile_locks
        if self.page is None:
            return
        try:
            self.page.quit()
        except Exception as exc:
            self.logger.debug("TikTok browser cleanup failed: %s", exc)
        finally:
            self.page = None
            cleanup_browser_profile_locks(self.profile_path)
        # Snapshot only after Chrome has flushed and released the DB.
        # Only snapshot if the session was verified as working during this run
        # to prevent overwriting a valid backup when login/auth failed.
        if getattr(self, "_session_verified", False):
            try:
                from sever.services.browser_profile_sessions import backup_cookie_db_if_valid
                cookie_db = self.profile_path / "Default" / "Cookies"
                backup_db = self.profile_path / "Default" / "Cookies.last_valid.bak"
                if backup_cookie_db_if_valid(cookie_db, backup_db, "tiktok"):
                    self.logger.info("Auto-saved fresh TikTok session cookies to backup for %s", self.profile_path.name)
            except Exception:
                pass

    def _ensure_upload_page(self) -> bool:
        assert self.page is not None
        for _ in range(2):
            self.page.get(self.upload_url)
            time.sleep(5)
            self._dismiss_all_popups()
            if self._file_input() is not None:
                self._session_verified = True
                return True
            current_url = str(getattr(self.page, "url", "") or "").lower()
            if "login" in current_url or "signin" in current_url:
                return False
        if "tiktokstudio/upload" in str(getattr(self.page, "url", "") or "").lower():
            self._session_verified = True
            return True
        return False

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
            # Check if previous upload draft is still in editor and discard it
            discard_btn = self.page.ele("xpath://button[contains(text(), 'Discard') or contains(text(), 'Hủy')]", timeout=1)
            if discard_btn:
                discard_btn.click()
                time.sleep(1)
                confirm_discard = self.page.ele("xpath://div[@role='dialog']//button[contains(text(), 'Discard') or contains(text(), 'Hủy') or contains(text(), 'Confirm')]", timeout=1)
                if confirm_discard:
                    confirm_discard.click()
                    time.sleep(2)
            file_input = self._file_input()
        if file_input is None:
            return False
        file_input.input(str(path.resolve()))
        time.sleep(5)
        return True

    def _wait_until_post_ready(self, timeout_seconds: int = 40 * 60) -> bool:
        # ponytail: 40min < observer stuck threshold (>=60min,
        # observer_worker.compute_stuck_timeout) so stuck jobs alert before
        # reaping; shrink wait here only if observer baseline shrinks too.
        start = time.time()
        poll = 0
        while time.time() - start < timeout_seconds:
            poll += 1
            elapsed = time.time() - start
            if poll == 1 or poll % 20 == 0:  # ~every 60s at 3s sleep, not every poll
                self.logger.info(
                    "tiktok_uploader: wait_processing poll #%d (elapsed=%.0fs/%.0fs)",
                    poll, elapsed, timeout_seconds,
                )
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
        # Scroll so cards below the fold (and lazy-loaded descriptions) render.
        for _ in range(4):
            try:
                self.page.run_js("window.scrollBy(0, 1200)")
                time.sleep(1.2)
            except Exception:
                break
        self._dismiss_all_popups()
        # Match on a normalized prefix: cards truncate long descriptions, so
        # exact full-caption matching misses real duplicates.
        key = dedup_key(caption, 60)
        if not key:
            return False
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
                norm = " ".join(text.split()).lower()
                if norm and (norm == caption.strip().lower() or key in norm):
                    already_exists = True
                    break
            if already_exists:
                break

        if already_exists:
            self.logger.info("TikTok dedup: caption already on content list — skipping re-upload")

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

    def _set_schedule(self, scheduled_time: str | None = None) -> bool:
        # The picker occasionally renders an empty date field even though the
        # schedule radio is selected; redoing the selection is enough and is
        # cheaper than failing the whole upload.
        for attempt in range(2):
            if self._set_schedule_once(scheduled_time):
                return True
            if attempt == 0:
                self.logger.warning("tiktok_uploader: schedule picker empty — retrying selection once")
                time.sleep(2)
        return False

    def _read_schedule_fields(self, target: Any) -> dict[str, Any]:
        """Đọc giá trị ngày/giờ thực tế từ DOM (.value / innerText) bên trong .scheduled-picker (hỗ trợ Picker__trigger & 'Dec 9, 2026')."""
        res = target.run_js("""
            const root = document.querySelector('.scheduled-picker, [class*="scheduled-picker"], [class*="schedule-picker"]');
            if (!root) return { found: false, date: '', time: '', snapshot: 'no-root' };
            const dateRe = /(\\d{4}[-/.]\\d{1,2}[-/.]\\d{1,2}|\\d{1,2}[-/.]\\d{1,2}[-/.]\\d{4}|(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)[a-z]*\\.?\\s+\\d{1,2},?\\s+\\d{4}|\\d{1,2}\\s+(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)[a-z]*\\.?,?\\s+\\d{4})/i;
            const timeRe = /\\b(\\d{1,2}:\\d{2})\\b/;
            const nodes = Array.from(root.querySelectorAll('[class*="Picker__trigger"], input, [role="textbox"], [role="combobox"], button'));
            let dateVal = '';
            let timeVal = '';
            const snap = [];
            for (const el of nodes) {
                const raw = (typeof el.value === 'string' && el.value.trim())
                    ? el.value.trim()
                    : ((el.getAttribute && el.getAttribute('value')) || (el.innerText || el.textContent || '')).trim();
                const cls = typeof el.className === 'string' ? el.className.slice(0, 40) : '';
                if (snap.length < 8) snap.push(`${el.tagName.toLowerCase()}[${cls}]=${raw.slice(0, 24)}`);
                if (!dateVal && dateRe.test(raw)) dateVal = raw.match(dateRe)[1];
                else if (!timeVal && timeRe.test(raw)) timeVal = raw.match(timeRe)[1];
            }
            if (!dateVal || !timeVal) {
                const txt = (root.innerText || root.textContent || '').trim();
                if (!dateVal && dateRe.test(txt)) dateVal = txt.match(dateRe)[1];
                if (!timeVal && timeRe.test(txt)) timeVal = txt.match(timeRe)[1];
                if (!snap.length && txt) snap.push('text=' + txt.slice(0, 120));
            }
            return { found: true, date: dateVal, time: timeVal, snapshot: snap.join(' | ').slice(0, 400) };
        """)
        if isinstance(res, dict):
            return res
        return {"found": False, "date": "", "time": "", "snapshot": "js-null"}

    def _open_schedule_field(self, target: Any, kind: str) -> bool:
        """Click mở popover chọn ngày ('date') hoặc giờ ('time') theo Picker__trigger / DOM .value thực tế."""
        return bool(target.run_js("""
            const kind = arguments[0];
            const root = document.querySelector('.scheduled-picker, [class*="scheduled-picker"], [class*="schedule-picker"]');
            if (!root) return false;
            const dateRe = /(\\d{4}[-/.]\\d{1,2}[-/.]\\d{1,2}|\\d{1,2}[-/.]\\d{1,2}[-/.]\\d{4}|(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)[a-z]*\\.?\\s+\\d{1,2},?\\s+\\d{4}|\\d{1,2}\\s+(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)[a-z]*\\.?,?\\s+\\d{4})/i;
            const timeRe = /\\b(\\d{1,2}:\\d{2})\\b/;
            const matcher = kind === 'date' ? dateRe : timeRe;
            const nodes = Array.from(root.querySelectorAll('[class*="Picker__trigger"], input, [role="textbox"], [role="combobox"], button'));
            let targetEl = null;
            for (const el of nodes) {
                const raw = (typeof el.value === 'string' && el.value.trim())
                    ? el.value.trim()
                    : ((el.getAttribute && el.getAttribute('value')) || (el.innerText || el.textContent || '')).trim();
                if (matcher.test(raw)) {
                    targetEl = el;
                    break;
                }
            }
            if (!targetEl && nodes.length >= 2) {
                targetEl = kind === 'date' ? nodes[0] : nodes[1];
            } else if (!targetEl && nodes.length === 1) {
                targetEl = nodes[0];
            }
            if (!targetEl) return false;
            targetEl.scrollIntoView({ block: 'center' });
            const tCls = typeof targetEl.className === 'string' ? targetEl.className : '';
            if (tCls.includes('Picker__trigger')) {
                targetEl.click();
                return true;
            }
            let wrapper = targetEl.parentElement;
            let depth = 0;
            while (wrapper && wrapper !== root && wrapper !== document.body && depth < 5) {
                const cls = typeof wrapper.className === 'string' ? wrapper.className : '';
                if (wrapper.getAttribute('role') === 'button' || wrapper.tabIndex >= 0 || cls.includes('Picker__trigger') || cls.includes('TUX') || cls.includes('jsx-') || cls.includes('picker')) {
                    wrapper.click();
                    break;
                }
                wrapper = wrapper.parentElement;
                depth += 1;
            }
            targetEl.click();
            return true;
        """, kind))

    def _set_schedule_once(self, scheduled_time: str | None = None) -> bool:
        if not scheduled_time:
            return True
        if self.page is None:
            return False

        target = self._target()

        try:
            dt = datetime.fromisoformat(str(scheduled_time).replace("Z", "+00:00"))
        except Exception as exc:
            self.logger.warning("tiktok_uploader: could not parse scheduled_time %s: %s", scheduled_time, exc)
            return False

        # If scheduled time is in the past or < 16 min from now, fall back to post_now to avoid TikTok's 15m constraint
        now_dt = datetime.now(dt.tzinfo) if dt.tzinfo else datetime.now(timezone.utc)
        if dt < now_dt + timedelta(minutes=16):
            self.logger.warning(
                "tiktok_uploader: scheduled_time (%s) is in the past or <16m from now (%s). Falling back to 'post_now'.",
                dt.isoformat(), now_dt.isoformat()
            )
            try:
                target.run_js("""
                    const inp = document.querySelector('input[name="postSchedule"][value="post_now"]');
                    if (inp) {
                        const fKey = Object.keys(inp).find(k => k.startsWith('__reactFiber'));
                        let fiber = inp[fKey];
                        while (fiber && fiber.type?.name !== 'Radio' && fiber.type?.displayName !== 'Radio') {
                            fiber = fiber.return;
                        }
                        if (fiber && fiber.memoizedProps?.onChange) {
                            fiber.memoizedProps.onChange();
                        } else {
                            inp.click();
                        }
                    }
                """)
            except Exception as exc:
                self.logger.warning("tiktok_uploader: error selecting post_now: %s", exc)
            return True

        target_year = dt.year
        target_month = dt.month
        target_day = dt.day
        target_minute = int(round(dt.minute / 5.0) * 5)
        target_hour = dt.hour
        if target_minute >= 60:
            target_minute = 0
            target_hour = (target_hour + 1) % 24

        str_hour = f"{target_hour:02d}"
        str_minute = f"{target_minute:02d}"
        str_time = f"{str_hour}:{str_minute}"
        str_date = dt.strftime("%Y-%m-%d")

        self.logger.info("tiktok_uploader: configuring schedule date=%s, time=%s (raw=%s)", str_date, str_time, scheduled_time)

        # 1. Trigger postSchedule radio button to 'schedule'
        try:
            target.run_js("""
                const inp = document.querySelector('input[name="postSchedule"][value="schedule"]');
                if (inp) {
                    const fKey = Object.keys(inp).find(k => k.startsWith('__reactFiber'));
                    let fiber = inp[fKey];
                    while (fiber && fiber.type?.name !== 'Radio' && fiber.type?.displayName !== 'Radio') {
                        fiber = fiber.return;
                    }
                    if (fiber && fiber.memoizedProps?.onChange) {
                        fiber.memoizedProps.onChange();
                    } else {
                        inp.click();
                    }
                }
            """)
        except Exception as exc:
            self.logger.warning("tiktok_uploader: error clicking schedule radio: %s", exc)

        time.sleep(1.0)

        # 2. Check and click "Allow" / "Cho phép" modal if shown
        try:
            target.run_js("""
                const btns = Array.from(document.querySelectorAll('button'));
                const allowBtn = btns.find(b => {
                    const t = (b.innerText || '').trim().toLowerCase();
                    return t === 'allow' || t === 'cho phép' || t === 'agree' || t === 'đồng ý';
                });
                if (allowBtn) allowBtn.click();
            """)
        except Exception as exc:
            self.logger.warning("tiktok_uploader: error dismissing allow modal: %s", exc)

        time.sleep(1.5)

        # Kiểm tra container .scheduled-picker và đọc trạng thái ban đầu
        initial_state = self._read_schedule_fields(target)
        if not initial_state.get("found"):
            self.logger.warning("tiktok_uploader: .scheduled-picker container not found after selecting schedule")
            return False

        # 3. Set Date
        cur_date_val = _normalize_date(initial_state.get("date", ""), str_date)
        if cur_date_val != str_date:
            try:
                self._open_schedule_field(target, "date")
                time.sleep(1.0)

                # Điều hướng tháng/năm trên lịch (hỗ trợ cả calendar-wrapper cũ và TUX calendar mới)
                for _ in range(12):
                    cal_title = (target.run_js("""
                        const cal = document.querySelector('.calendar-wrapper, [class*="calendar-wrapper"], [class*="Calendar"], [role="dialog"]');
                        if (!cal) return '';
                        const hdr = cal.querySelector('.title-wrapper, [class*="month-title"], [class*="header"], [class*="title"]');
                        return (hdr ? hdr.innerText : cal.innerText.split('\\n')[0]) || '';
                    """) or "").strip()

                    if not cal_title:
                        break
                    if _calendar_matches_month_year(cal_title, target_month, target_year):
                        break

                    clicked_next = target.run_js("""
                        const cal = document.querySelector('.calendar-wrapper, [class*="calendar-wrapper"], [class*="Calendar"], [role="dialog"]');
                        if (!cal) return false;
                        const arrows = Array.from(cal.querySelectorAll('.arrow, [class*="arrow"], button[aria-label*="next" i], button[aria-label*="sau" i]'));
                        if (arrows.length >= 2) {
                            arrows[arrows.length - 1].click();
                            return true;
                        }
                        if (arrows.length === 1) {
                            arrows[0].click();
                            return true;
                        }
                        return false;
                    """)
                    if not clicked_next:
                        break
                    time.sleep(0.5)

                time.sleep(0.5)

                # Click đúng ngày đích trong lịch
                clicked_day = target.run_js("""
                    const targetDay = String(arguments[0]);
                    const cal = document.querySelector('.calendar-wrapper, [class*="calendar-wrapper"], [class*="Calendar"], [role="dialog"]');
                    if (!cal) return false;
                    const candidates = Array.from(cal.querySelectorAll(
                        '.day.valid, [class*="day"]:not([class*="disabled"]):not([class*="invalid"]), [role="gridcell"]:not([aria-disabled="true"]), button:not([disabled])'
                    ));
                    const match = candidates.find(el => (el.innerText || el.textContent || '').trim() === targetDay);
                    if (match) {
                        match.click();
                        return true;
                    }
                    return false;
                """, target_day)
                if not clicked_day:
                    day_ele = target.ele(
                        f'xpath://div[contains(@class, "calendar-wrapper")]//*[contains(@class, "day") and contains(@class, "valid") and text()="{target_day}"]',
                        timeout=2,
                    )
                    if day_ele:
                        day_ele.click()
                time.sleep(0.5)
            except Exception as exc:
                self.logger.warning("tiktok_uploader: error setting schedule date: %s", exc)

        # 4. Set Time
        mid_state = self._read_schedule_fields(target)
        cur_time_val = _normalize_time(mid_state.get("time", ""))
        if cur_time_val != str_time:
            try:
                self._open_schedule_field(target, "time")
                time.sleep(1.0)

                # Chọn Giờ ở cột 1 và Phút ở cột 2 (hỗ trợ cả tiktok-timepicker cũ và TUX Picker popover mới)
                time_pick_info = target.run_js("""
                    const strHour = arguments[0];
                    const strMinute = arguments[1];
                    let containers = Array.from(document.querySelectorAll('.tiktok-timepicker-time-scroll-container'));
                    if (containers.length < 2) {
                        containers = Array.from(document.querySelectorAll('[class*="timepicker"] [class*="scroll"], [class*="time-picker"] [class*="scroll"], [class*="TimePicker"] [class*="scroll"], [class*="Picker__"] [class*="column"], [class*="Picker__"] [class*="list"], [role="listbox"]'));
                    }
                    // Fallback cuối: tìm trong popover mở nổi 2 cột anh em chứa danh sách số 2 chữ số (00..23 và 00..55)
                    if (containers.length < 2) {
                        const popovers = Array.from(document.querySelectorAll('[role="dialog"], [class*="Popover"], [class*="Picker__content"], [class*="Picker__popup"], [data-floating-ui-portal]'));
                        for (const pop of popovers) {
                            const lists = Array.from(pop.querySelectorAll('ul, div')).filter(el => {
                                const kids = Array.from(el.children);
                                return kids.length >= 10 && kids.slice(0, 6).every(k => /^\\d{2}$/.test((k.innerText || '').trim()));
                            });
                            if (lists.length >= 2) {
                                containers = lists.slice(0, 2);
                                break;
                            }
                        }
                    }
                    if (containers.length < 2) {
                        const pops = Array.from(document.querySelectorAll('[role="dialog"], [class*="Popover"], [class*="Picker__"]')).slice(-3);
                        return 'no-containers:' + pops.map(p => (p.className || '').toString().slice(0, 35) + '=' + (p.innerText || '').replace(/\\s+/g, ' ').slice(0, 60)).join(' || ');
                    }

                    const pickIn = (container, val) => {
                        const items = Array.from(container.querySelectorAll('.tiktok-timepicker-option-text, [role="option"], li, button, span, div'));
                        const hit = items.find(s => (s.innerText || s.textContent || '').trim() === val);
                        if (hit) {
                            hit.scrollIntoView({ block: 'center' });
                            hit.click();
                            if (hit.parentElement && hit.parentElement !== container) hit.parentElement.click();
                            return true;
                        }
                        return false;
                    };
                    const hOk = pickIn(containers[0], strHour);
                    const mOk = pickIn(containers[1], strMinute);
                    document.body.click();
                    return `picked:h=${hOk},m=${mOk}`;
                """, str_hour, str_minute)
                if isinstance(time_pick_info, str) and not time_pick_info.startswith("picked:h=True,m=True"):
                    self.logger.info("tiktok_uploader: time picker debug: %s", time_pick_info[:300])
                time.sleep(0.5)
            except Exception as exc:
                self.logger.warning("tiktok_uploader: error setting schedule time: %s", exc)

        # Final verification
        final_state = self._read_schedule_fields(target)
        final_date = str(final_state.get("date") or "").strip()
        final_time = str(final_state.get("time") or "").strip()
        self.logger.info(
            "tiktok_uploader: schedule configured: date=%s, time=%s (target: date=%s, time=%s)",
            final_date, final_time, str_date, str_time,
        )

        if not _schedule_values_match(final_date, final_time, str_date, str_time):
            self.logger.error(
                "tiktok_uploader: schedule verification failed! Current='%s %s', Expected='%s %s' (picker_snapshot=%s)",
                final_date, final_time, str_date, str_time, final_state.get("snapshot", ""),
            )
            return False

        return True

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
            "xpath://button[contains(text(), 'Schedule')]",
            "xpath://button[contains(text(), 'Lên lịch')]",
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
                "xpath://button[contains(text(), 'Schedule')]",
                "xpath://button[contains(text(), 'Lên lịch')]",
                "xpath://div[contains(@class, 'modal')]//button[contains(text(), 'Post')]",
                "xpath://div[contains(@class, 'modal')]//button[contains(text(), 'Đăng')]",
                "xpath://div[contains(@class, 'modal')]//button[contains(text(), 'Schedule')]",
                "xpath://div[contains(@class, 'modal')]//button[contains(text(), 'Lên lịch')]",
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

        # Send Escape to dismiss modal overlays (e.g. Smart Split promo)
        try:
            self.page.run_js("document.dispatchEvent(new KeyboardEvent('keydown', {key: 'Escape', code: 'Escape', keyCode: 27, which: 27, bubbles: true}))")
        except Exception:
            pass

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
            "xpath://div[@role='dialog']//button[contains(text(), 'Allow')]",
            "xpath://div[@role='dialog']//button[contains(text(), 'Cho phép')]",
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
                "text:Scheduled", "text:Đã lên lịch",
                "text:Scheduled successfully", "text:Lên lịch thành công",
                "text:Your video has been scheduled", "text:Video của bạn đã được lên lịch",
            ):
                if target.ele(selector, timeout=0.1):
                    return True
            self._dismiss_all_popups()
            time.sleep(1)
        return False
