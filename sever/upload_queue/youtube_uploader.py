from __future__ import annotations

import json
import logging
import re
import socket
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from DrissionPage import ChromiumOptions, ChromiumPage
from sever.config.static import get_youtube_headless_mode

from sever.upload_queue.base_agent import BaseAgentUploader, dedup_key
from sever.upload_queue.youtube_upload_helpers import YouTubeUploadHelpers

logger = logging.getLogger(__name__)


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(('127.0.0.1', 0))
        return s.getsockname()[1]


YOUTUBE_CONFIRM_TIMEOUT_SECONDS = 30 * 60
YOUTUBE_PROCESSING_FALLBACK_SECONDS = 1800
YOUTUBE_VIDEOS_PAGE_POLL_SECONDS = 60
YOUTUBE_UPLOAD_DIALOG_SETTLE_SECONDS = 8
YOUTUBE_UPLOAD_MAX_ATTEMPTS = 4

KNOWN_CHANNEL_UCIDS: dict[str, str] = {
    "0e171cb6": "UC8BcVS2yxmvRVlSZjxzKMOA",  # ReviewSinhTồn_chu.maitv99 -> Maika Studio
    "3655bff1": "UC_pkAcS6rSbDY5DcvHBaquA",  # Tutiên_Truyện Cực Hay _ chu.maitv99 -> Truyện Cực Hay
    "a24cb036": "UC9l7kbkMt4bEFo8oa4cFupA",  # Thailan_tutien
    "545d2f1e": "UC9l7kbkMt4bEFo8oa4cFupA",  # Maika Studio api1
    "385c2cd1": "UCPdifdyWjvxl7EbRBwR6hzg",  # Maika_api2 -> Maika_Bili
    "04a12416": "UC3lpO0y_vyaj6SYRViw_hVw",  # MK_Studio_Bili_api3 -> MK_Studio_Bili
    "5f227fbc": "UCX-vlfW_n0RecUMd2XD9cdg",  # Manhua_Recap
    "5b876ec3": "UCWLDj0Tm5c78pxevFogUvKA",  # MTC Studio _ zihuty0 -> MTC Studio
    "yt-default": "UC4Xp5YRPBLYJX5xtjKkXUgA", # MTC ST (@mtcanime1403)
}

CHANNEL_NAME_ALIASES: dict[str, list[str]] = {
    "UC8BcVS2yxmvRVlSZjxzKMOA": ["Maika Studio", "@MaikaStudio1126", "ReviewSinhTồn_chu.maitv99", "ReviewSinhTồn", "0e171cb6"],
    "UC_pkAcS6rSbDY5DcvHBaquA": ["Truyện Cực Hay", "@TruyệnCựcHay24", "Tutiên_Truyện Cực Hay _ chu.maitv99", "Tutiên", "3655bff1"],
    "UCPdifdyWjvxl7EbRBwR6hzg": ["Maika_Bili", "@Maika_Bili", "Maika_api2", "385c2cd1"],
    "UC3lpO0y_vyaj6SYRViw_hVw": ["MK_Studio_Bili", "@MK_Studio_Bili", "MK_Studio_Bili_api3", "04a12416"],
    "UCX-vlfW_n0RecUMd2XD9cdg": ["Manhua_Recap", "@Manhua_Recap", "Manhua", "5f227fbc"],
    "UCWLDj0Tm5c78pxevFogUvKA": ["MTC Studio", "@MTCStudio", "MTC Studio _ zihuty0", "5b876ec3"],
    "UC4Xp5YRPBLYJX5xtjKkXUgA": ["MTC ST", "@mtcanime1403", "YouTube Default", "yt-default"],
    "UCj8qO1UEuT1SShhb-mem1hA": ["MTC Vietsub", "@MTCVietsub", "MTC ST", "yt-default"],
    "UC9l7kbkMt4bEFo8oa4cFupA": ["Maika Studio", "@Maika_Studio", "Thailan_tutien", "Maika Studio api1", "a24cb036", "545d2f1e"],
}


class YouTubeManifestUploader(BaseAgentUploader, YouTubeUploadHelpers):
    studio_url = "https://studio.youtube.com/?approve_browser_access=true"

    def __init__(
        self,
        profile_path: str,
        log: logging.Logger | None = None,
        job_id: str | None = None,
        redis_client: Any = None,
    ) -> None:
        BaseAgentUploader.__init__(
            self,
            platform="youtube",
            profile_path=profile_path,
            log=log or logger,
            job_id=job_id,
            redis_client=redis_client,
        )
        self.page: ChromiumPage | None = None

    def upload(self, video_path: str, metadata: dict[str, Any]) -> dict[str, Any]:
        check_err = self.pre_check(video_path, metadata)
        if check_err:
            self.write_failure_report(
                failed_step="pre_check",
                error_code=check_err.get("error_code", "PRE_CHECK_FAILED"),
                ui_error_text=check_err.get("error"),
                suggested_fix="Fix input video file, title or description length before YouTube upload.",
            )
            return check_err

        try:
            path = Path(video_path)
            scheduled_time = metadata.get("scheduled_time")
            if scheduled_time:
                privacy = "schedule"
            else:
                privacy = self._normalize_privacy(metadata.get("privacy"))
            title = str(metadata.get("title") or "").strip()

            # Resolve target YouTube channel UCID
            channel_id = str(metadata.get("channel_id") or "").strip()
            target_ucid = str(metadata.get("channel_ucid") or "").strip() or KNOWN_CHANNEL_UCIDS.get(channel_id, "")
            # Always open root studio; avoid direct /channel/UCID navigation which causes 404/Oops on brand accounts
            self.studio_url = "https://studio.youtube.com/?approve_browser_access=true"

            # Step 1: Open Studio & Verify Auth
            self.execute_step(
                1,
                "open_studio",
                action=self._step_open_studio,
                take_screenshot=self._take_screenshot,
                expected_goal="Open YouTube Studio upload portal and verify auth",
                page_text_provider=self._page_body_text,
                heal_callback=self._dismiss_popup_by_text,
            )

            # Gate 1: Check Channel Identity & Auto-Switch
            expected_channel = str(metadata.get("channel_name") or "").strip()

            # Wait for Studio URL to settle to /channel/<ucid> if needed
            if target_ucid and self.page:
                for _ in range(6):
                    current_url = str(getattr(self.page, "url", "") or "")
                    if target_ucid in current_url:
                        break
                    time.sleep(1)

            current_url = str(getattr(self.page, "url", "") or "")
            actual_ucid = ""
            if "/channel/" in current_url:
                actual_ucid = current_url.split("/channel/")[1].split("/")[0].split("?")[0]

            if target_ucid:
                if target_ucid in current_url:
                    self.logger.info("YouTube channel verified by UCID: %s", target_ucid)
                else:
                    self.logger.warning(
                        "YouTube channel mismatch (target=%s vs actual=%s). Attempting auto-switch...",
                        target_ucid, actual_ucid or "unknown"
                    )
                    switched = self._switch_youtube_channel(target_ucid, expected_channel)
                    current_url = str(getattr(self.page, "url", "") or "")
                    if target_ucid in current_url:
                        self.logger.info("YouTube channel auto-switched successfully to UCID: %s", target_ucid)
                    else:
                        err = (
                            f"YouTube channel UCID mismatch! Target is '{target_ucid}' ({expected_channel}), "
                            f"but browser studio is on '{current_url}'. Auto-switch failed. Aborted upload to prevent posting to wrong channel!"
                        )
                        self.logger.error(err)
                        raise RuntimeError(err)

            if expected_channel and self.page:
                page_text = self._page_body_text()
                # Fast alias check
                valid_aliases = list(CHANNEL_NAME_ALIASES.get(target_ucid, []))
                if expected_channel:
                    valid_aliases.append(expected_channel)
                matched_alias = any(alias.lower() in page_text.lower() for alias in valid_aliases if len(alias) >= 4)

                # AI Sentinel Channel Gate
                chan_check = self.ai_verify_channel(expected_channel, page_text=page_text)
                detected = str(chan_check.get("detected_channel") or "").strip()
                is_real_mismatch = (
                    not matched_alias
                    and not chan_check.get("matched", True)
                    and chan_check.get("confidence", 0) > 0.85
                    and detected.lower() not in {"", "none", "none detected", "unknown", "null", "n/a", "not found"}
                    and "not found" not in detected.lower()
                    and "no channel" not in detected.lower()
                    and expected_channel.lower() not in detected.lower()
                    and detected.lower() not in expected_channel.lower()
                )
                if is_real_mismatch:
                    err = (
                        f"AI Sentinel YouTube channel mismatch: detected='{detected}', "
                        f"expected='{expected_channel}'. Aborted upload to prevent posting to wrong channel!"
                    )
                    self.logger.error(err)
                    raise RuntimeError(err)
                elif not chan_check.get("matched", True) and not matched_alias:
                    self.logger.warning(
                        "AI Sentinel YouTube: channel name not visible in page text (detected='%s', expected='%s'). Proceeding with profile session.",
                        detected, expected_channel,
                    )

            if title:
                existing = self._video_already_uploaded(str(path.resolve()), title)
                if existing:
                    self.logger.info("YouTube upload: video already uploaded — skipping re-upload")
                    return {
                        **existing,
                        "platform": "youtube",
                        "privacy": privacy,
                        "timestamp": datetime.now().isoformat(),
                    }

            # Step 2: Open Dialog & Upload File
            self.execute_step(
                2,
                "upload_file",
                action=lambda: self._step_upload_file(str(path.resolve())),
                take_screenshot=self._take_screenshot,
                expected_goal="Select video file and initiate upload dialog",
                page_text_provider=self._page_body_text,
                heal_callback=self._dismiss_popup_by_text,
            )

            # Step 3: Fill Details
            self.execute_step(
                3,
                "fill_details",
                action=lambda: self._fill_details(metadata),
                take_screenshot=self._take_screenshot,
                expected_goal="Fill title, description, and thumbnail",
                page_text_provider=self._page_body_text,
                heal_callback=self._dismiss_popup_by_text,
            )

            # Step 4: Advance Visibility
            self.execute_step(
                4,
                "advance_visibility",
                action=self._step_advance_visibility,
                take_screenshot=self._take_screenshot,
                expected_goal="Click through video elements and checks to reach visibility step",
                page_text_provider=self._page_body_text,
                heal_callback=self._dismiss_popup_by_text,
            )

            # Step 5: Visibility & Publish / Schedule
            video_url = self.execute_step(
                5,
                "publish_confirm",
                action=lambda: self._step_publish_confirm(privacy, scheduled_time),
                take_screenshot=self._take_screenshot,
                expected_goal="Set visibility, submit publish/schedule, and retrieve video link",
                page_text_provider=self._page_body_text,
                heal_callback=self._dismiss_popup_by_text,
            )

            # AI Gate 3: Final confirmation
            if self.page:
                page_text = self._page_body_text()
                current_url = getattr(self.page, "url", "")
                done_check = self.ai_verify_upload_done(page_text=page_text, current_url=current_url)
                if done_check.get("published_url") and not video_url:
                    video_url = done_check["published_url"]
                self.logger.info("AI Sentinel YouTube final confirmation: is_done=%s, status=%s",
                                 done_check.get("is_done"), done_check.get("status"))


            return {
                "ok": True,
                "platform": "youtube",
                "status": "scheduled" if privacy == "schedule" else "published",
                "url": video_url,
                "privacy": privacy,
                "scheduled_time": scheduled_time if privacy == "schedule" else None,
                "timestamp": datetime.now().isoformat(),
            }
        except Exception as exc:
            self.logger.error("YouTube upload failed: %s", exc, exc_info=True)
            last_failed_step = self.step_history[-1]["name"] if self.step_history else "unknown"
            self.write_failure_report(
                failed_step=last_failed_step,
                error_code="UPLOAD_STEP_FAILED",
                ui_error_text=str(exc),
                suggested_fix="Check YouTube failure screenshot and step timeline in upload_logs.",
            )
            return {
                "ok": False,
                "platform": "youtube",
                "status": "failed",
                "error": str(exc),
                "timestamp": datetime.now().isoformat(),
            }
        finally:
            self._close_page()

    def _take_screenshot(self, target_path: Path) -> bool:
        if self.page is None:
            return False
        try:
            target_path.parent.mkdir(parents=True, exist_ok=True)
            self.page.get_screenshot(path=str(target_path.parent), name=target_path.name)
            return True
        except Exception:
            return False

    def _switch_youtube_channel(self, target_ucid: str, expected_channel: str) -> bool:
        """Switch brand channel within the same Google account using Studio UI."""
        if not self.page:
            return False

        self.logger.info("Attempting automatic YouTube channel switch to target UCID=%s (%s)", target_ucid, expected_channel)

        avatar = self._find(("#avatar-btn", "button#avatar-btn", "ytcp-icon-button#avatar-btn"), timeout=5)
        if not avatar:
            self.logger.warning("Channel switch: avatar button not found")
            return False
        try:
            avatar.click()
        except Exception as exc:
            self.logger.warning("Channel switch: clicking avatar failed: %s", exc)
            return False
        time.sleep(1.5)

        switch_btn = self._find((
            "text:Chuyển đổi tài khoản",
            "text:Switch account",
            "#switch-account-button",
        ), timeout=3)
        if not switch_btn:
            self.logger.warning("Channel switch: 'Switch account' menu option not found")
            return False
        try:
            switch_btn.click()
        except Exception as exc:
            self.logger.warning("Channel switch: clicking switch button failed: %s", exc)
            return False
        time.sleep(2)

        items = (
            self.page.eles("tag:ytd-account-item-renderer")
            or self.page.eles("tag:paper-item")
            or self.page.eles("tag:tp-yt-paper-item")
        )
        if not items:
            self.logger.warning("Channel switch: no channel items found in account list")
            return False

        aliases = list(CHANNEL_NAME_ALIASES.get(target_ucid, []))
        if expected_channel:
            aliases.append(expected_channel)

        target_item = None
        for item in items:
            item_text = " ".join((item.text or "").split()).lower()
            for alias in aliases:
                norm_alias = alias.lower().strip()
                if len(norm_alias) >= 3 and norm_alias in item_text:
                    target_item = item
                    self.logger.info("Found matching channel item for alias '%s': %s", alias, item_text[:100])
                    break
            if target_item:
                break

        if not target_item:
            available = [" ".join((it.text or "").split())[:80] for it in items]
            self.logger.error("Target channel (UCID=%s, name=%s) not found in account channels: %s", target_ucid, expected_channel, available)
            return False

        try:
            target_item.click()
        except Exception as exc:
            self.logger.error("Channel switch: failed clicking target channel item: %s", exc)
            return False

        time.sleep(6)
        return True

    def _step_open_studio(self) -> None:
        self._session_verified = False
        self._open_page()
        if not self._open_studio():
            raise RuntimeError("YouTube Studio is not available or account is not logged in")
        self._session_verified = True

    def _step_upload_file(self, resolved_video_path: str) -> None:
        if not self._open_upload_dialog():
            raise RuntimeError("YouTube upload dialog could not be opened")
        if not self._upload_file(resolved_video_path):
            raise RuntimeError("YouTube file input was not found or upload did not start")

    def _step_advance_visibility(self) -> None:
        if not self._advance_to_visibility():
            self._dump_dom_for_debug("visibility_timeout")
            raise RuntimeError("YouTube upload did not reach visibility step")

    def _step_publish_confirm(self, privacy: str, scheduled_time: str | None = None) -> str:
        if getattr(self, '_upload_completed_during_advance', False):
            self.logger.info("YouTube upload: upload completed during advance — skipping visibility and publish")
            video_url = self._wait_videos_page_url(timeout=YOUTUBE_CONFIRM_TIMEOUT_SECONDS)
            if not video_url:
                raise RuntimeError("YouTube upload completed but video URL could not be confirmed")
            return video_url

        if privacy == "schedule":
            if not self._set_schedule(scheduled_time):
                raise RuntimeError("YouTube schedule could not be selected or configured")
        else:
            if not self._set_visibility(privacy):
                raise RuntimeError("YouTube visibility could not be selected")

        video_url = self._publish_and_confirm() or self._wait_videos_page_url(timeout=YOUTUBE_CONFIRM_TIMEOUT_SECONDS)
        if not video_url:
            raise RuntimeError("YouTube upload could not be confirmed")
        return video_url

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
        restore_cookies_if_invalid(self.profile_path, "youtube", self.logger)

        options = ChromiumOptions(read_file=False)
        options.set_user_data_path(str(self.profile_path))
        options.set_argument("--disable-blink-features=AutomationControlled")
        options.set_argument("--disable-infobars")
        options.set_argument("--no-first-run")
        options.set_argument("--no-default-browser-check")
        options.set_argument("--no-sandbox")
        options.set_argument("--disable-dev-shm-usage")
        # Must match browser_controller, which creates/refreshes this profile
        # with --password-store=basic. Without it Chrome uses the OS keyring,
        # cannot decrypt the session cookies, and YouTube looks logged out while
        # the Cookies DB still holds valid rows.
        options.set_argument(COOKIE_BACKEND_ARG)
        options.set_argument("--no-profile-picker")
        options.set_argument("--profile-directory=Default")
        options.set_local_port(_find_free_port())
        if get_youtube_headless_mode():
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
            self.logger.debug("YouTube browser cleanup failed: %s", exc)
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
                if backup_cookie_db_if_valid(cookie_db, backup_db, "youtube"):
                    self.logger.info("Auto-saved fresh YouTube session cookies to backup for %s", self.profile_path.name)
            except Exception:
                pass

    def _open_studio(self) -> bool:
        assert self.page is not None
        # Warm up session with youtube.com first to activate Google SSO cookies
        try:
            self.page.get("https://www.youtube.com", timeout=20)
            time.sleep(1.5)
        except Exception as exc:
            self.logger.debug("YouTube warmup get failed: %s", exc)

        self.page.get(self.studio_url, timeout=30)
        time.sleep(2)
        deadline = time.time() + 45
        while time.time() < deadline:
            current_url = str(getattr(self.page, "url", "") or "").lower()
            # If Google is performing passive SSO handshake, wait for redirect back to Studio
            if "accounts.google.com" in current_url:
                if "passive=true" in current_url:
                    self.logger.debug("Google SSO passive handshake in progress: %s", current_url[:100])
                    time.sleep(2)
                    continue
                # Interactive login form or signed-out state displayed
                body_low = self._page_body_text().lower()
                if any(m in body_low for m in ("đã đăng xuất", "signed out", "chọn tài khoản", "choose an account", "xác minh danh tính")):
                    self.logger.error("YouTube profile session is signed out at accounts.google.com: %s", current_url)
                    return False
                login_input = self._find(("#identifierId", "input[type='email']"), timeout=1)
                if login_input and getattr(getattr(login_input, "states", None), "is_displayed", False):
                    time.sleep(2)
                    current_url = str(getattr(self.page, "url", "") or "").lower()
                    if "accounts.google.com" in current_url and "passive=true" not in current_url:
                        self.logger.error("YouTube profile session expired or redirected to sign-in: %s", current_url)
                        return False

            signin_btn = self._find(("xpath://a[contains(@href, 'accounts.google.com') and (contains(., 'Đăng nhập') or contains(., 'Sign in'))]",), timeout=0.5)
            if signin_btn and getattr(getattr(signin_btn, "states", None), "is_displayed", False):
                self.logger.error("YouTube Studio shows sign-in button — profile session is logged out")
                return False
            # Dismiss onboarding / welcome modal ("Chào mừng bạn đến với YouTube Studio") if present
            self._dismiss_welcome_popup()

            # Dismiss unsupported browser warning screen if present
            bypass_link = self._find(
                (
                    "xpath://a[contains(@href, 'approve_browser_access')]",
                    "text:Chuyển thẳng đến YouTube Studio",
                    "text:Continue to YouTube Studio",
                ),
                timeout=0.5,
            )
            if bypass_link and getattr(getattr(bypass_link, "states", None), "is_displayed", True):
                try:
                    self.logger.info("Found unsupported browser gate, clicking direct access link...")
                    bypass_link.click()
                    time.sleep(3)
                except Exception:
                    pass

            if "studio.youtube.com" in current_url:
                create_btn = self._find((
                    "ytcp-button#create-icon",
                    "#create-icon",
                    "@aria-label=Create",
                    "@aria-label=Tạo",
                    "@aria-label=Tải lên",
                    "tag:button@@aria-label=Tạo",
                    "tag:button@@aria-label=Create",
                    "xpath://button[contains(@aria-label, 'Tạo') or contains(@aria-label, 'Create') or contains(., 'Tạo') or contains(., 'Create')]",
                    "text:Tạo",
                    "text:Create",
                ), timeout=1)
                is_dashboard = (
                    "/channel/" in current_url
                    or "Trang tổng quan" in getattr(self.page, "title", "")
                    or "dashboard" in getattr(self.page, "title", "").lower()
                )
                if (create_btn and getattr(getattr(create_btn, "states", None), "is_displayed", True)) or is_dashboard:
                    self._session_verified = True
                    # Auto-save fresh valid session on successful Studio load
                    try:
                        from sever.services.browser_profile_sessions import backup_cookie_db_if_valid
                        cookie_db = self.profile_path / "Default" / "Cookies"
                        backup_db = self.profile_path / "Default" / "Cookies.last_valid.bak"
                        if backup_cookie_db_if_valid(cookie_db, backup_db, "youtube"):
                            self.logger.info("Auto-saved fresh working YouTube session cookies to backup for %s", self.profile_path.name)
                    except Exception as bkp_err:
                        self.logger.debug("Failed saving cookie backup: %s", bkp_err)
                    return True
            time.sleep(1)
        return False

    def _video_already_uploaded(self, video_path: str, title: str) -> dict[str, Any] | None:
        """Best-effort dedup: check whether a video with this title already exists.

        Makes retries idempotent after a publish succeeded but confirmation
        timed out. Best-effort: any failure (network, DOM drift) returns None
        and the upload proceeds.
        """
        if self.page is None:
            return None
        try:
            self.page.get("https://studio.youtube.com/videos", timeout=30)
        except Exception:
            self.logger.debug("YouTube dedup: could not navigate to videos list")
            return None
        # Scroll so virtualized rows below the fold render; a just-published
        # (still processing) video often sits outside the first viewport.
        for _ in range(4):
            try:
                self.page.run_js("window.scrollBy(0, 1200)")
                time.sleep(1.2)
            except Exception:
                break
        # Match on a normalized prefix: rows truncate long titles, so an
        # exact full-title match misses real duplicates.
        key = dedup_key(title, 60)
        if not key:
            return None
        # Let the list render, then search the key within ytcp-video rows.
        script = r"""
        return (() => {
            const key = arguments[0];
            let row = null;
            for (const node of document.querySelectorAll('ytcp-video-row, ytcp-video, ytcp-video-list-item')) {
                const text = (node.innerText || node.textContent || '');
                if (text.toLowerCase().includes(key)) { row = node; break; }
            }
            if (!row) {
                if ((document.body.innerText || '').toLowerCase().includes(key)) return 'page';
                return null;
            }
            const match = (row.innerText || '').match(/(?:https?:\/\/)?(?:www\.)?(?:youtube\.com\/watch\?v=([\w-]+)|youtu\.be\/([\w-]+))/);
            return match ? `https://youtu.be/${match[1] || match[2]}` : 'row';
        })()
        """
        try:
            found = self.page.run_js(script, key)
        except Exception:
            self.logger.debug("YouTube dedup: videos list check failed")
            return None
        if not found:
            try:
                self.page.get(self.studio_url, timeout=30)
                time.sleep(2)
            except Exception:
                pass
            return None
        url = found if str(found).startswith("https://") else None
        return {
            "ok": True,
            "status": "published",
            "url": url or "https://studio.youtube.com/videos",
            "note": "already-uploaded",
        }

    def _videos_page_url(self) -> str | None:
        if self.page is None:
            return None
        url = self._share_dialog_url()
        if url:
            return url
        current_url = str(getattr(self.page, "url", "") or "")
        match = re.search(r"studio\.youtube\.com/video/([^/?]+)", current_url)
        if match:
            return f"https://youtu.be/{match.group(1)}"
        return None

    def _open_upload_dialog(self) -> bool:
        assert self.page is not None
        # Prefer the in-app "Create -> Upload videos" flow. The plain URL
        # navigation to /channel/upload/videos lands on the content list (and
        # exposes no file input) whenever a draft upload already exists, so it
        # is only a last-resort fallback.
        file_input_selectors = (
            "xpath://ytcp-uploads-dialog//input[@type='file']",
            "xpath://input[@type='file']",
        )
        create_selectors = (
            "@aria-label=Tạo",
            "@aria-label=Create",
            "tag:button@@aria-label=Tạo",
            "tag:button@@aria-label=Create",
            "xpath://button[@aria-label='Tạo' or @aria-label='Create']",
            "xpath://button[contains(@aria-label, 'Tạo') or contains(@aria-label, 'Create') or contains(., 'Tạo') or contains(., 'Create')]",
            "text:Tạo",
            "text:Create",
            "ytcp-button#create-icon",
            "#create-icon",
        )
        upload_selectors = (
            "@test-id=upload",
            "tp-yt-paper-item#text-item-0",
            "xpath:/html/body/ytcp-text-menu/tp-yt-paper-dialog/div/tp-yt-paper-listbox/tp-yt-paper-item[1]/ytcp-ve/tp-yt-paper-item-body/div",
            "text:Tải video lên",
            "text:Upload videos",
            "xpath://tp-yt-paper-item[.//*[contains(text(), 'Upload') or contains(text(), 'Tải')]]",
        )
        if self._click_first(create_selectors, "Create"):
            time.sleep(1)
            if self._click_first(upload_selectors, "Upload video"):
                if self._wait_for(file_input_selectors, timeout=20):
                    return True
        # Fallback: hard-navigate to the upload page.
        try:
            self.page.get("https://studio.youtube.com/channel/upload/videos", timeout=30)
        except Exception:
            pass
        time.sleep(2)
        return self._wait_for(file_input_selectors, timeout=20)

    def _upload_file(self, video_path: str) -> bool:
        # Attaching the file too early races YouTube's dialog initialisation
        # and triggers the "Bạn đã có quyền sử dụng tính năng này rồi / Hãy
        # thử làm mới trang" trust-tiers wizard, which silently drops the
        # upload (the dialog reverts to the "Chọn tệp" picker). The fix is to
        # let the dialog settle before sending, then verify the metadata
        # editor actually rendered. If the wizard appears anyway, re-open a
        # clean upload dialog and try again.
        for attempt in range(1, YOUTUBE_UPLOAD_MAX_ATTEMPTS + 1):
            if attempt > 1 and not self._reopen_upload_dialog():
                self.logger.info("YouTube upload retry %d: could not reopen upload dialog", attempt)
                continue
            file_input = self._video_file_input()
            if not file_input:
                self.logger.info("YouTube video file input not found before upload (attempt %d)", attempt)
                continue
            try:
                self.logger.info(
                    "YouTube video file input found: type=%r name=%r accept=%r id=%r",
                    file_input.attr("type"),
                    file_input.attr("name"),
                    file_input.attr("accept"),
                    file_input.attr("id"),
                )
            except Exception:
                pass
            # Let the freshly opened dialog settle so the file is accepted
            # instead of triggering the trust-tiers wizard.
            time.sleep(YOUTUBE_UPLOAD_DIALOG_SETTLE_SECONDS)
            file_input.input(video_path)
            if self._wait_for_editor_or_wizard(timeout=90):
                return True
            self.logger.info(
                "YouTube upload attempt %d hit the trust-tiers wizard — retrying with a clean dialog",
                attempt,
            )
        return False

    def _reopen_upload_dialog(self) -> bool:
        """Reset Studio to a clean upload dialog after the trust-tiers wizard.

        The wizard leaves the uploads dialog in a dead state, so dismissing it
        in place does not recover the upload. Navigating back to Studio and
        re-opening the upload page reliably produces a fresh, working dialog.
        """
        assert self.page is not None
        try:
            self.page.get(self.studio_url, timeout=30)
        except Exception:
            pass
        time.sleep(3)
        return self._open_upload_dialog()

    def _wait_for_editor_or_wizard(self, timeout: float) -> bool:
        """Wait for the metadata editor, bailing early if the wizard appears.

        Returns True once the metadata editor is ready, False if the
        "already granted / please refresh" trust-tiers wizard is detected
        (signalling the upload was dropped) or the timeout elapses.
        """
        editor_selectors = (
            "xpath://ytcp-uploads-dialog//div[@id='textbox']",
            "xpath://ytcp-video-metadata-editor",
            "ytcp-video-metadata-editor",
            "ytcp-video-metadata-editor-basics",
        )
        deadline = time.time() + timeout
        while time.time() < deadline:
            ele = self._find(editor_selectors, timeout=1)
            if ele and getattr(getattr(ele, "states", None), "is_displayed", True):
                return True
            if self._already_granted_wizard_present():
                return False
            time.sleep(1)
        return False

    def _already_granted_wizard_present(self) -> bool:
        assert self.page is not None
        try:
            matched = self.page.run_js(
                r"""
                return (() => {
                    const el = document.querySelector('yt-trust-tiers-wizard-dialog');
                    if (el && el.offsetParent !== null && (el.innerText || '').trim().length > 0) {
                        const t = (el.innerText || '').toLowerCase();
                        return 'visible_wizard_tag:' + t.slice(0, 200).replace(/\s+/g, ' ');
                    }
                    // Only check body text if an active wizard popup is actually visible on screen
                    const popup = document.querySelector('ytcp-confirmation-dialog, ytcp-dialog');
                    if (popup && popup.offsetParent !== null) {
                        const pt = (popup.innerText || '').toLowerCase();
                        if (pt.includes('bạn đã có quyền sử dụng tính năng này rồi') || pt.includes('you already have access')) {
                            return 'visible_popup_text';
                        }
                    }
                    return null;
                })()
                """
            )
            if matched:
                self.logger.warning("YouTube upload: detected visible wizard marker: %s", matched)
                return True
            return False
        except Exception:
            return False

    def _video_file_input(self):
        assert self.page is not None
        for selector in ("xpath://ytcp-uploads-dialog//input[@type='file']", "xpath://input[@type='file']", "tag:input@type=file"):
            element = self._find((selector,), timeout=2)
            if element:
                return element
        try:
            inputs = self.page.eles("tag:input")
        except Exception:
            return None
        for element in inputs:
            try:
                if str(element.attr("type") or "").lower() == "file":
                    return element
            except Exception:
                continue
        return None

    def _fill_details(self, metadata: dict[str, Any]) -> None:
        title = str(metadata.get("title") or "").strip()
        if title:
            title_box = self._find_title_box()
            for attempt in range(3):
                if title_box is not None:
                    break
                if not self._dismiss_already_granted_popup():
                    break
                title_box = self._find_title_box()
            if title_box is None:
                self._dump_dom_for_debug("title_not_found")

        description = str(metadata.get("description") or "")[:4500]
        if description:
            desc_box = self._find((
                "xpath://div[@id='description-container']//div[@id='textbox']",
                "@aria-label=Tell viewers about your video",
                "@aria-label=Mô tả",
            ), timeout=5)
            if not desc_box and self.page is not None:
                boxes = self.page.eles("#textbox")
                if len(boxes) >= 2:
                    desc_box = boxes[1]
            if not self._input(desc_box, description, "description"):
                self.logger.warning("YouTube description box not found — description not filled (not publish-critical)")

        thumbnail_path = metadata.get("thumbnail_path")
        if thumbnail_path and Path(str(thumbnail_path)).is_file():
            thumb_input = self._find((
                "#file-loader",
                "xpath://ytcp-thumbnail-uploader//input[@type='file']",
                "xpath://ytcp-uploads-dialog//input[@type='file' and not(@name='Filedata')]",
            ), timeout=3)
            if thumb_input:
                try:
                    thumb_input.input(str(Path(str(thumbnail_path)).resolve()))
                    time.sleep(2)
                except Exception as exc:
                    self.logger.warning("YouTube thumbnail upload skipped: %s", exc)

        if title and not self._input(title_box, title[:100], "title"):
            raise RuntimeError("YouTube title could not be filled")
        if not self._set_not_for_kids():
            raise RuntimeError("YouTube audience could not be selected")
        self._fill_tags(metadata.get("tags") or [])


    def _on_studio_home(self) -> bool:
        """Check if we're back on YouTube Studio main page with NO active upload dialog."""
        assert self.page is not None
        script = """
        return (() => {
            const uploadDialog = document.querySelector('ytcp-uploads-dialog');
            if (uploadDialog && uploadDialog.offsetWidth > 0 && uploadDialog.offsetHeight > 0) {
                return false;
            }
            const currentUrl = window.location.href || '';
            const isStudio = currentUrl.includes('studio.youtube.com');
            const hasDashboardOrContent = currentUrl.includes('/channel/') || currentUrl.includes('/videos');
            return isStudio && hasDashboardOrContent && !uploadDialog;
        })()
        """
        try:
            return bool(self.page.run_js(script))
        except Exception:
            return False

    def _advance_to_visibility(self) -> bool:
        # If upload dialog closes during advance, upload completed without visibility step
        self._upload_completed_during_advance = False
        # Increase attempts to 10 to handle multiple intermediate steps (Ad Suitability, Checks, etc.)
        for i in range(10):
            # The trust-tiers wizard ("Bạn đã có quyền sử dụng tính năng này rồi")
            # silently drops the upload while the dialog closes — that is a
            # failure, not a completed upload.
            if self._already_granted_wizard_present():
                self.logger.warning("YouTube upload: already-granted wizard dropped the upload during advance")
                return False
            # If upload dialog is gone and we're on Studio home, upload is complete
            if self._on_studio_home():
                self.logger.info("YouTube upload: dialog closed, upload completed (no visibility step needed)")
                self._upload_completed_during_advance = True
                return True
            if self._on_visibility_step():
                return True
            # YouTube sometimes shows a "Features granted" popup that blocks the Next button
            self._dismiss_already_granted_popup()
            if self._click_first(("ytcp-button#next-button", "#next-button", "text:Next", "text:Tiếp"), "next"):
                self.logger.info("YouTube upload: advancing to visibility (attempt %d/10)", i + 1)
            time.sleep(6) # Increased wait for step transition
        deadline = time.time() + 30
        while time.time() < deadline:
            if self._already_granted_wizard_present():
                self.logger.warning("YouTube upload: already-granted wizard dropped the upload during advance")
                return False
            if self._on_studio_home():
                self._upload_completed_during_advance = True
                return True
            if self._on_visibility_step():
                return True
            time.sleep(1)
        return False

    def _on_visibility_step(self) -> bool:
        assert self.page is not None
        script = r"""
        return (() => {
            const text = (document.body?.innerText || '').toLowerCase();
            const hasVisibilityText = text.includes('riêng tư') || text.includes('không công khai') || text.includes('công khai') || text.includes('private') || text.includes('unlisted') || text.includes('public');
            if (!hasVisibilityText) return false;
            const dialogs = Array.from(document.querySelectorAll('ytcp-uploads-dialog, tp-yt-paper-dialog'));
            const visibleDialogs = dialogs.filter((node) => {
                const rect = node.getBoundingClientRect();
                return rect.width > 0 && rect.height > 0;
            });
            const root = visibleDialogs[0] || document.body;
            const radios = Array.from(root.querySelectorAll('tp-yt-paper-radio-button'));
            return radios.some((radio) => {
                const value = ((radio.getAttribute('name') || '') + ' ' + (radio.innerText || radio.textContent || '')).toLowerCase();
                const rect = radio.getBoundingClientRect();
                return rect.width > 0 && rect.height > 0 && (value.includes('private') || value.includes('unlisted') || value.includes('public') || value.includes('riêng tư') || value.includes('không công khai') || value.includes('công khai'));
            });
        })()
        """
        try:
            return bool(self.page.run_js(script))
        except Exception:
            return False

    def _set_visibility(self, privacy: str) -> bool:
        # Use relative XPaths for visibility options to handle dialog structure changes.
        relative_xpaths = {
            "private": "xpath://tp-yt-paper-radio-button[@name='PRIVATE']",
            "unlisted": "xpath://tp-yt-paper-radio-button[@name='UNLISTED']",
            "public": "xpath://tp-yt-paper-radio-button[@name='PUBLIC']",
        }
        labels = {
            "private": (relative_xpaths["private"], "xpath://tp-yt-paper-radio-button[contains(., 'Private') or contains(., 'Riêng tư')]", "text:Private", "text:Riêng tư"),
            "unlisted": (relative_xpaths["unlisted"], "xpath://tp-yt-paper-radio-button[contains(., 'Unlisted') or contains(., 'Không công khai')]", "text:Unlisted", "text:Không công khai"),
            "public": (relative_xpaths["public"], "xpath://tp-yt-paper-radio-button[contains(., 'Public') or contains(., 'Công khai')]", "text:Public", "text:Công khai"),
        }
        if self._click_first(labels[privacy], privacy):
            return True
        if self._click_visibility_by_elements(privacy):
            return True
        return self._click_visibility_by_js(privacy)

    def _set_schedule(self, scheduled_time: str | None = None) -> bool:
        assert self.page is not None

        # 1. Click Schedule section / accordion
        second_container = self._find((
            "#second-container",
            "xpath://div[@id='second-container']",
            "xpath://*[contains(@id, 'second-container')]",
            "xpath://tp-yt-paper-radio-button[@name='SCHEDULE']",
            "text:Lên lịch",
            "text:Schedule",
        ), timeout=5)

        clicked = False
        if second_container:
            clicked = self._click(second_container, "schedule accordion")

        if not clicked:
            script_click = """
            return (() => {
                const sc = document.querySelector('#second-container');
                if (sc) { sc.click(); return true; }
                const els = Array.from(document.querySelectorAll('tp-yt-paper-radio-button, div, p'));
                const target = els.find(r => (r.innerText || '').trim().includes('Lên lịch') || (r.innerText || '').trim().includes('Schedule'));
                if (target) { target.click(); return true; }
                return false;
            })()
            """
            try:
                clicked = bool(self.page.run_js(script_click))
            except Exception:
                pass

        if not clicked:
            self.logger.warning("YouTube: could not click schedule accordion")
            return False

        time.sleep(1.5)

        # 2. Configure date and time if scheduled_time is provided
        if scheduled_time:
            try:
                dt = datetime.fromisoformat(str(scheduled_time).replace("Z", "+00:00"))
                time_str = dt.strftime("%H:%M")
                day = dt.day
                month = dt.month
                year = dt.year

                # 2a. Set time input in #time-of-day-container via dropdown option selection
                try:
                    time_input = self.page.ele("css:#time-of-day-container input")
                    if time_input:
                        time_input.click()
                        time.sleep(0.5)

                    time_script = f"""
                    return (() => {{
                        const target = '{time_str}'.trim();
                        const dialog = document.querySelector('ytcp-uploads-dialog') || document.body;
                        const container = dialog.querySelector('#time-of-day-container') || dialog.querySelector('ytcp-time-of-day-picker');
                        const input = container ? container.querySelector('input') : null;

                        // 1. Look for exact matching option in dropdown listbox and click it
                        const items = Array.from(document.querySelectorAll('tp-yt-paper-item, ytcp-time-of-day-picker tp-yt-paper-item, [role="option"]'));
                        for (const it of items) {{
                            const txt = (it.innerText || it.textContent || '').trim();
                            if (txt === target) {{
                                it.click();
                                return {{ ok: true, method: "dropdown_click", value: input ? input.value : txt }};
                            }}
                        }}

                        // 2. Fallback: select all and insert via execCommand to trigger input mask properly
                        if (input) {{
                            input.focus();
                            input.select();
                            try {{
                                input.setSelectionRange(0, input.value.length);
                                document.execCommand('selectAll', false, null);
                                document.execCommand('delete', false, null);
                                document.execCommand('insertText', false, target);
                            }} catch (e) {{}}

                            input.value = target;
                            input.dispatchEvent(new Event('input', {{ bubbles: true, composed: true }}));
                            input.dispatchEvent(new Event('change', {{ bubbles: true, composed: true }}));
                            input.dispatchEvent(new KeyboardEvent('keydown', {{ key: 'Enter', code: 'Enter', keyCode: 13, which: 13, bubbles: true }}));
                            return {{ ok: true, method: "js_input", value: input.value }};
                        }}
                        return {{ ok: false, reason: "no_input_or_items" }};
                    }})()
                    """
                    time_res = self.page.run_js(time_script)
                    self.logger.info("YouTube schedule: set time '%s' via script: %s", time_str, time_res)
                    time.sleep(0.5)

                    # Verify displayed value in time input
                    verified_time = self.page.run_js("""
                    return (() => {
                        const dialog = document.querySelector('ytcp-uploads-dialog') || document.body;
                        const container = dialog.querySelector('#time-of-day-container') || dialog.querySelector('ytcp-time-of-day-picker');
                        const input = container ? container.querySelector('input') : null;
                        return input ? (input.value || '').trim() : '';
                    })()
                    """)
                    self.logger.info("YouTube schedule: verified time input = '%s' (expected '%s')", verified_time, time_str)
                except Exception as exc:
                    self.logger.warning("YouTube schedule: set time failed: %s", exc)

                time.sleep(0.8)

                # 2b. Set date in datepicker with regex check + native DrissionPage typing (no Escape cancel)
                date_str_vi = f"{day} thg {month}, {year}"
                try:
                    trigger_ele = self.page.ele("css:#datepicker-trigger")
                    cur_text = (trigger_ele.text if trigger_ele else "").strip()

                    # Exact check: verify whether trigger already matches target day, month, and year
                    day_pattern = rf"\b0?{day}\b"
                    has_day = bool(re.search(day_pattern, cur_text))
                    has_year = str(year) in cur_text
                    cur_lower = cur_text.lower()
                    en_months = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")
                    en_month = en_months[month - 1] if 1 <= month <= 12 else ""
                    has_month = (
                        bool(re.search(rf"(?:thg|tháng)\s*0?{month}\b", cur_lower))
                        or (bool(en_month) and en_month in cur_lower)
                        or bool(re.search(rf"[/\-. ]0?{month}[/\-. ]", cur_lower))
                    )
                    already_matches = has_day and has_month and has_year

                    if already_matches:
                        self.logger.info("YouTube schedule: trigger already displays target date: '%s'", cur_text)
                    else:
                        if trigger_ele:
                            trigger_ele.click()
                        else:
                            self.page.run_js("document.querySelector('#datepicker-trigger')?.click()")

                        time.sleep(0.8)

                        picker_input = self.page.ele("css:ytcp-date-picker tp-yt-paper-input#textbox input") or self.page.ele("css:ytcp-date-picker input")
                        if picker_input:
                            picker_input.click()
                            picker_input.input(date_str_vi, clear=True)
                            picker_input.input("\n")
                            self.logger.info("YouTube schedule: typed date '%s' via native input", date_str_vi)
                        else:
                            # Fallback to JS input
                            script_date = f"""
                            return (() => {{
                                const pickerInput = document.querySelector('ytcp-date-picker tp-yt-paper-input#textbox input')
                                                  || document.querySelector('ytcp-date-picker input');
                                if (pickerInput) {{
                                    pickerInput.focus();
                                    pickerInput.value = '{date_str_vi}';
                                    pickerInput.dispatchEvent(new Event('input', {{ bubbles: true, composed: true }}));
                                    pickerInput.dispatchEvent(new Event('change', {{ bubbles: true, composed: true }}));
                                    pickerInput.dispatchEvent(new KeyboardEvent('keydown', {{key: 'Enter', code: 'Enter', keyCode: 13, which: 13, bubbles: true}}));
                                    return true;
                                }}
                                return false;
                            }})()
                            """
                            res_js = self.page.run_js(script_date)
                            self.logger.info("YouTube schedule: typed date '%s' via JS fallback=%s", date_str_vi, res_js)

                        time.sleep(0.8)

                        # Close datepicker popup by clicking time container or dialog backdrop (DO NOT use Escape)
                        self.page.run_js("""
                            const container = document.querySelector('#time-of-day-container');
                            if (container) container.click();
                            else {
                                const d = document.querySelector('ytcp-uploads-dialog #dialog');
                                if (d) d.click();
                            }
                        """)
                        time.sleep(0.5)

                        # Verify final trigger text
                        after_text = ""
                        try:
                            after_ele = self.page.ele("css:#datepicker-trigger")
                            if after_ele:
                                after_text = (after_ele.text or "").strip()
                        except Exception:
                            pass
                        self.logger.info("YouTube schedule: datepicker after set: '%s' (expected day=%d, month=%d, year=%d)",
                                         after_text, day, month, year)

                except Exception as exc:
                    self.logger.warning("YouTube schedule: set date failed: %s", exc)

            except Exception as exc:
                self.logger.warning("YouTube schedule: failed to parse scheduled_time '%s': %s", scheduled_time, exc)
        return True

    def _click_visibility_by_elements(self, privacy: str) -> bool:
        assert self.page is not None
        expected = {
            "private": ("private", "riêng tư"),
            "unlisted": ("unlisted", "không công khai"),
            "public": ("public", "công khai"),
        }[privacy]
        try:
            radios = self.page.eles("tp-yt-paper-radio-button")
        except Exception:
            radios = []
        for radio in radios:
            try:
                text = str(getattr(radio, "text", "") or "").strip().lower()
                name = str(radio.attr("name") or "").strip().lower()
                if any(label in text or label.replace(" ", "_") in name for label in expected):
                    return self._click(radio, f"visibility {privacy}")
            except Exception:
                continue
        return False

    def _click_visibility_by_js(self, privacy: str) -> bool:
        assert self.page is not None
        index = {"private": 0, "unlisted": 1, "public": 2}[privacy]
        labels = {
            "private": ["private", "riêng tư"],
            "unlisted": ["unlisted", "không công khai"],
            "public": ["public", "công khai"],
        }[privacy]
        script = r"""
        return (() => {
            const index = arguments[0];
            const labels = arguments[1];
            const lower = (value) => (value || '').trim().toLowerCase();
            const roots = Array.from(document.querySelectorAll('ytcp-uploads-dialog, tp-yt-paper-dialog'));
            roots.push(document.body);
            const visible = (node) => {
                const rect = node.getBoundingClientRect();
                return rect.width > 0 && rect.height > 0;
            };
            const radios = [];
            for (const root of roots.filter(visible)) {
                for (const radio of root.querySelectorAll('tp-yt-paper-radio-button')) {
                    const rect = radio.getBoundingClientRect();
                    if (rect.width > 0 && rect.height > 0) radios.push(radio);
                }
            }
            const visibilityRadios = radios.filter((radio) => {
                const value = lower(`${radio.getAttribute('name') || ''} ${radio.getAttribute('aria-label') || ''} ${radio.innerText || radio.textContent || ''}`);
                return value.includes('private') || value.includes('unlisted') || value.includes('public') || value.includes('riêng tư') || value.includes('không công khai') || value.includes('công khai');
            });
            const radio = visibilityRadios.find((node) => {
                const value = lower(`${node.getAttribute('name') || ''} ${node.getAttribute('aria-label') || ''} ${node.innerText || node.textContent || ''}`);
                return labels.some(label => value.includes(label) || value.includes(label.replaceAll(' ', '_')));
            }) || visibilityRadios[index];
            if (!radio) return false;
            radio.scrollIntoView({block: 'center', inline: 'center'});
            const rect = radio.getBoundingClientRect();
            const x = rect.left + Math.min(24, Math.max(1, rect.width / 2));
            const y = rect.top + Math.max(1, rect.height / 2);
            for (const type of ['pointerdown', 'mousedown', 'pointerup', 'mouseup', 'click']) {
                radio.dispatchEvent(new MouseEvent(type, {bubbles: true, composed: true, clientX: x, clientY: y}));
            }
            radio.click();
            return radio.getAttribute('aria-checked') === 'true' || radio.hasAttribute('checked') || radio.classList.contains('iron-selected');
        })()
        """
        try:
            return bool(self.page.run_js(script, index, list(labels)))
        except Exception:
            return False

    def _publish_and_confirm(self, timeout: int = YOUTUBE_CONFIRM_TIMEOUT_SECONDS) -> str | None:
        if not self._click_first(("#done-button", "text:Schedule", "text:Lên lịch", "text:Publish", "text:Xuất bản"), "publish"):
            raise RuntimeError("YouTube publish button could not be clicked")
        # YouTube may show a prechecks-warning-dialog after publish (copyright, suitability, etc.)
        if self._dismiss_prechecks_warning():
            self.logger.info("YouTube: dismissed prechecks warning dialog")
        return self._wait_upload_success(timeout=timeout)

    def _dismiss_prechecks_warning(self) -> bool:
        """Dismiss ytcp-prechecks-warning-dialog that appears after publish click."""
        if self.page is None:
            return False
        for _ in range(10):
            try:
                dialog = self.page.ele("ytcp-prechecks-warning-dialog", timeout=1)
                if not dialog or not self._element_visible(dialog):
                    return False
                # Click the confirm/continue button — first ytcp-button in the dialog footer
                btn = (
                    dialog.ele("ytcp-button[dialog-confirm]")
                    or dialog.ele("xpath:.//ytcp-button[1]//button")
                    or dialog.ele("xpath:.//button")
                )
                if btn is not None:
                    self._click(btn, "prechecks confirm")
                    time.sleep(1)
                    return True
                return False
            except Exception:
                time.sleep(1)
        return False

    def _wait_upload_success(self, timeout: int) -> str | None:
        assert self.page is not None
        started_at = time.time()
        deadline = started_at + timeout
        while time.time() < deadline:
            url = self._share_dialog_url()
            if url:
                return url
            current_url = str(getattr(self.page, "url", "") or "")
            match = re.search(r"studio\.youtube\.com/video/([^/?]+)", current_url)
            if match:
                return f"https://youtu.be/{match.group(1)}"
            url = self._visible_video_url()
            if url:
                return url
            if self._upload_is_still_processing():
                # File upload complete, processing/checking on YT server; return video URL or fallback URL immediately
                self.logger.info("YouTube upload: file upload finished, processing on server")
                self._close_upload_dialog_if_present()
                return url or f"https://studio.youtube.com/channel/{self.profile_path.name}/videos"
            if self._upload_is_still_draft():
                time.sleep(1)
                continue
            if not self._find(("ytcp-uploads-dialog",), timeout=0.3):
                return url or f"https://studio.youtube.com/channel/{self.profile_path.name}/videos"
            time.sleep(1)
        return None

    def _upload_is_still_draft(self) -> bool:
        assert self.page is not None
        try:
            body = self.page.ele("tag:body", timeout=0.3)
            text = str(getattr(body, "text", "") or "").lower()
        except Exception:
            return False
        draft_markers = (
            "bản nháp",
            "draft",
            "tiếp tục tải lên",
            "continue upload",
        )
        return any(marker in text for marker in draft_markers)

    def _upload_is_still_processing(self) -> bool:
        assert self.page is not None
        try:
            body = self.page.ele("tag:body", timeout=0.3)
            text = str(getattr(body, "text", "") or "").lower()
        except Exception:
            return False
        processing_markers = (
            "checking",
            "checks",
            "processing",
            "copyright",
            "đang kiểm tra",
            "kiểm tra",
            "đang xử lý",
            "xử lý",
            "bản quyền",
        )
        return any(marker in text for marker in processing_markers)

    def _upload_dialog_is_open(self) -> bool:
        return self._find(("ytcp-uploads-dialog",), timeout=0.3) is not None

    def _close_upload_dialog_if_present(self) -> None:
        self._click_first(("#close-button", "#cancel-button", "ytcp-icon-button[aria-label='Close']", "@aria-label=Đóng", "@aria-label=Close"), "close upload dialog")

    def _visible_video_url(self) -> str | None:
        assert self.page is not None
        script = r"""
        return (() => {
            const text = document.body?.innerText || '';
            const match = text.match(/https?:\/\/(?:www\.)?(?:youtube\.com\/(?:watch\?v=|shorts\/)[\w-]+|youtu\.be\/[\w-]+|studio\.youtube\.com\/video\/[\w-]+)/);
            if (match) return match[0];
            for (const input of document.querySelectorAll('input')) {
                const value = (input.value || '').trim();
                if (/youtu(?:\.be|be\.com)/.test(value)) return value;
            }
            for (const anchor of document.querySelectorAll('a')) {
                const href = (anchor.href || '').trim();
                if (/youtu(?:\.be|be\.com)/.test(href) && !href.includes('/channel/')) return href;
            }
            return null;
        })()
        """
        try:
            url = self.page.run_js(script)
        except Exception:
            return None
        return str(url).strip() if url else None

    def _share_dialog_url(self) -> str | None:
        assert self.page is not None
        script = r"""
        return (() => {
            const dialog = document.querySelector('ytcp-video-share-dialog');
            if (!dialog) return null;
            for (const input of dialog.querySelectorAll('input')) {
                const value = (input.value || '').trim();
                if (value.includes('youtu.be') || value.includes('youtube.com/watch')) return value;
            }
            for (const anchor of dialog.querySelectorAll('a')) {
                const href = (anchor.href || '').trim();
                if (href.includes('youtu.be') || href.includes('youtube.com/watch')) return href;
            }
            const match = (dialog.innerText || '').match(/https?:\/\/(youtu\.be\/[\w-]+|www\.youtube\.com\/watch\?v=[\w-]+)/);
            return match ? match[0] : null;
        })()
        """
        try:
            url = self.page.run_js(script)
        except Exception:
            return None
        return str(url).strip() if url else None

    def _wait_videos_page_url(self, timeout: int) -> str | None:
        deadline = time.time() + timeout
        while time.time() < deadline:
            url = self._videos_page_url()
            if url:
                return url
            time.sleep(YOUTUBE_VIDEOS_PAGE_POLL_SECONDS)
        return None

    def _videos_page_url(self) -> str | None:
        if self.page is None:
            return None
        url = self._visible_video_url() or self._share_dialog_url()
        if url:
            return url
        current_url = str(getattr(self.page, "url", "") or "")
        match = re.search(r"studio\.youtube\.com/video/([^/?]+)", current_url)
        if match:
            return f"https://youtu.be/{match.group(1)}"
        return None


