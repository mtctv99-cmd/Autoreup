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

from sever.upload_queue.base_agent import BaseAgentUploader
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


class YouTubeManifestUploader(BaseAgentUploader, YouTubeUploadHelpers):
    studio_url = "https://studio.youtube.com"

    def __init__(self, profile_path: str, log: logging.Logger | None = None, job_id: str | None = None) -> None:
        BaseAgentUploader.__init__(
            self,
            platform="youtube",
            profile_path=profile_path,
            log=log or logger,
            job_id=job_id,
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

            # AI Gate 1: Check Channel
            expected_channel = str(metadata.get("channel_name") or "").strip()
            if expected_channel and self.page:
                page_text = self._page_body_text()
                chan_check = self.ai_verify_channel(expected_channel, page_text=page_text)
                if not chan_check.get("matched", True) and chan_check.get("confidence", 0) > 0.85:
                    self.logger.warning("AI Sentinel YouTube channel mismatch: detected=%s, expected=%s",
                                        chan_check.get("detected_channel"), expected_channel)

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

    def _step_open_studio(self) -> None:
        self._open_page()
        if not self._open_studio():
            raise RuntimeError("YouTube Studio is not available or account is not logged in")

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
        # YouTube Studio rejects "HeadlessChrome" user-agent with an "Unsupported Browser" blocking page.
        # Mask UA to regular Linux Chrome so YouTube Studio renders normally in headless mode.
        options.set_user_agent("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/150.0.0.0 Safari/537.36")
        # Chrome ≥150 + DrissionPage 4.x: use set_local_port for CDP discovery.
        # NOT options.auto_port() — that would override set_user_data_path with a temp dir.
        options.set_local_port(_find_free_port())
        if get_youtube_headless_mode():
            options.headless(True)
            options.set_argument("--headless=new")
        self.page = ChromiumPage(options)

    def _close_page(self) -> None:
        if self.page is None:
            return
        try:
            self.page.quit()
        except Exception as exc:
            self.logger.debug("YouTube browser cleanup failed: %s", exc)
        finally:
            self.page = None

    def _open_studio(self) -> bool:
        assert self.page is not None
        self.page.get(self.studio_url, timeout=30)
        time.sleep(2)
        deadline = time.time() + 30
        while time.time() < deadline:
            current_url = str(getattr(self.page, "url", "") or "").lower()
            if "accounts.google.com" in current_url or "signin" in current_url:
                time.sleep(1.5)
                current_url = str(getattr(self.page, "url", "") or "").lower()
                if "accounts.google.com" in current_url or "signin" in current_url:
                    self.logger.error("YouTube profile session expired or redirected to sign-in: %s", current_url)
                    return False
            signin_btn = self._find(("xpath://a[contains(@href, 'accounts.google.com') and (contains(., 'Đăng nhập') or contains(., 'Sign in'))]",), timeout=0.5)
            if signin_btn and getattr(getattr(signin_btn, "states", None), "is_displayed", False):
                self.logger.error("YouTube Studio shows sign-in button — profile session is logged out")
                return False
            # Dismiss onboarding / welcome modal ("Chào mừng bạn đến với YouTube Studio") if present
            self._dismiss_welcome_popup()
            create_btn = self._find(("ytcp-button#create-icon", "#create-icon", "@aria-label=Create", "@aria-label=Tạo", "@aria-label=Tải lên"), timeout=1)
            if create_btn and getattr(getattr(create_btn, "states", None), "is_displayed", True):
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
        # Let the list render, then search the exact title within ytcp-video rows.
        script = r"""
        return (() => {
            const title = arguments[0];
            let row = null;
            for (const node of document.querySelectorAll('ytcp-video-row, ytcp-video, ytcp-video-list-item')) {
                const text = (node.innerText || node.textContent || '');
                if (text.includes(title)) { row = node; break; }
            }
            if (!row) return null;
            const match = (row.innerText || '').match(/(?:https?:\/\/)?(?:www\.)?(?:youtube\.com\/watch\?v=([\w-]+)|youtu\.be\/([\w-]+))/);
            return match ? `https://youtu.be/${match[1] || match[2]}` : 'row';
        })()
        """
        try:
            found = self.page.run_js(script, title)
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
            "xpath://button[@aria-label='Tạo' or @aria-label='Create']",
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
            present = self.page.run_js(
                r"""
                return (() => {
                    if (document.querySelector('yt-trust-tiers-wizard-dialog')) return true;
                    const text = document.body ? document.body.innerText || '' : '';
                    return text.includes('Bạn đã có quyền sử dụng tính năng này rồi')
                        || text.includes('Hãy thử làm mới trang')
                        || text.includes('You already have access');
                })()
                """
            )
        except Exception:
            return False
        return bool(present)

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

                # Set time input in #time-of-day-container
                script_time = f"""
                return (() => {{
                    const dialog = document.querySelector('ytcp-uploads-dialog') || document.body;
                    const container = dialog.querySelector('#time-of-day-container');
                    const input = container ? container.querySelector('input') : null;
                    if (!input) return false;
                    input.focus();
                    input.value = '{time_str}';
                    input.dispatchEvent(new Event('input', {{ bubbles: true, composed: true }}));
                    input.dispatchEvent(new Event('change', {{ bubbles: true, composed: true }}));
                    input.dispatchEvent(new KeyboardEvent('keydown', {{key: 'Enter', code: 'Enter', keyCode: 13, which: 13, bubbles: true}}));
                    return true;
                }})()
                """
                try:
                    res_time = self.page.run_js(script_time)
                    self.logger.info("YouTube schedule: set time '%s' success=%s", time_str, res_time)
                except Exception as exc:
                    self.logger.warning("YouTube schedule: set time failed: %s", exc)

                time.sleep(0.5)

                # Set date in datepicker if target date differs from current default
                date_str_vi = f"{day} thg {month}, {year}"
                script_date = f"""
                return (() => {{
                    const dialog = document.querySelector('ytcp-uploads-dialog') || document.body;
                    const trigger = dialog.querySelector('#datepicker-trigger');
                    if (trigger) {{
                        const cur = (trigger.innerText || '').trim();
                        if (cur.includes('{day}') && cur.includes('{month}')) {{
                            return 'already_set';
                        }}
                        trigger.click();
                    }}
                    const pickerInput = document.querySelector('ytcp-date-picker tp-yt-paper-input#textbox input')
                                      || document.querySelector('ytcp-date-picker input');
                    if (pickerInput) {{
                        pickerInput.focus();
                        pickerInput.value = '{date_str_vi}';
                        pickerInput.dispatchEvent(new Event('input', {{ bubbles: true, composed: true }}));
                        pickerInput.dispatchEvent(new Event('change', {{ bubbles: true, composed: true }}));
                        pickerInput.dispatchEvent(new KeyboardEvent('keydown', {{key: 'Enter', code: 'Enter', keyCode: 13, which: 13, bubbles: true}}));
                        return 'date_typed';
                    }}
                    return 'date_not_found';
                }})()
                """
                try:
                    res_date = self.page.run_js(script_date)
                    self.logger.info("YouTube schedule: set date '%s' result=%s", date_str_vi, res_date)
                    time.sleep(1)
                    # Close datepicker popup if open
                    self.page.run_js("document.querySelector('ytcp-date-picker #dialog')?.dispatchEvent(new KeyboardEvent('keydown', {key: 'Escape', code: 'Escape', bubbles: true}))")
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


