from __future__ import annotations

import json
import logging
import os
import re
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from DrissionPage import ChromiumOptions, ChromiumPage

logger = logging.getLogger(__name__)

YOUTUBE_CONFIRM_TIMEOUT_SECONDS = 30 * 60
YOUTUBE_PROCESSING_FALLBACK_SECONDS = 60
YOUTUBE_VIDEOS_PAGE_POLL_SECONDS = 60
# YouTube shows the "Bạn đã có quyền sử dụng tính năng này rồi / Hãy thử làm
# mới trang" trust-tiers wizard (which silently drops the upload) when the
# video file is attached before the uploads dialog has finished initializing.
# Letting the dialog settle for a few seconds before sending avoids the race.
YOUTUBE_UPLOAD_DIALOG_SETTLE_SECONDS = 8
YOUTUBE_UPLOAD_MAX_ATTEMPTS = 4


class YouTubeManifestUploader:
    studio_url = "https://studio.youtube.com"

    def __init__(self, profile_path: str, log: logging.Logger | None = None) -> None:
        self.profile_path = Path(profile_path)
        self.logger = log or logger
        self.page: ChromiumPage | None = None

    def upload(self, video_path: str, metadata: dict[str, Any]) -> dict[str, Any]:
        try:
            path = Path(video_path)
            if not path.is_file():
                raise FileNotFoundError(f"Upload video missing: {video_path}")
            self._open_page()
            if not self._open_studio():
                raise RuntimeError("YouTube Studio is not available or account is not logged in")
            if not self._open_upload_dialog():
                raise RuntimeError("YouTube upload dialog could not be opened")
            if not self._upload_file(str(path.resolve())):
                raise RuntimeError("YouTube file input was not found or upload did not start")
            self._fill_details(metadata)
            if not self._advance_to_visibility():
                raise RuntimeError("YouTube upload did not reach visibility step")
            privacy = self._normalize_privacy(metadata.get("privacy"))
            if not self._set_visibility(privacy):
                raise RuntimeError("YouTube visibility could not be selected")
            video_url = self._publish_and_confirm() or self._wait_videos_page_url(timeout=YOUTUBE_CONFIRM_TIMEOUT_SECONDS)
            if not video_url:
                raise RuntimeError("YouTube upload could not be confirmed")
            return {
                "ok": True,
                "platform": "youtube",
                "status": "published",
                "url": video_url,
                "privacy": privacy,
                "timestamp": datetime.now().isoformat(),
            }
        except Exception as exc:
            self.logger.error("YouTube upload failed: %s", exc, exc_info=True)
            return {
                "ok": False,
                "platform": "youtube",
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
        if os.getenv("YOUTUBE_HEADLESS", "").strip().lower() in {"1", "true", "yes", "on"}:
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
        deadline = time.time() + 30
        while time.time() < deadline:
            current_url = str(getattr(self.page, "url", "") or "").lower()
            if "accounts.google.com" in current_url or "signin" in current_url:
                return False
            if self._find(("ytcp-button#create-icon", "#create-icon", "@aria-label=Create", "@aria-label=Tạo", "@aria-label=Tải lên"), timeout=1):
                return True
            time.sleep(1)
        return False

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
            "xpath:/html/body/ytcp-app/ytcp-entity-page/div/ytcp-header/header/div/div/ytcp-button",
            "@aria-label=Tạo",
            "@aria-label=Create",
            "ytcp-button#create-icon",
            "#create-icon",
        )
        upload_selectors = (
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
            if self._find(editor_selectors, timeout=1):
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
            self._input(desc_box, description, "description")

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

    def _find_title_box(self):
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
        """Close the "you already have access — please refresh" popup.

        YouTube Studio sometimes flashes this banner after a fast upload,
        which obscures the metadata editor and stops the title textbox
        from being found. Try several strategies in order:

        1. Click any visible close/dismiss button on the dialog.
        2. Send Escape to dismiss generic dialogs.
        3. As a last resort, run JS to forcibly remove the popup DOM
           overlay so the underlying editor becomes interactive again.

        Refresh is intentionally NOT used — refreshing drops the upload.
        Returns True when this routine ran, False when no popup was
        detected.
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
        self.logger.info("YouTube already-granted popup detected — attempting in-page dismiss")
        # Try to close the dialog without losing the upload session.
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
        # If the popup still occludes the editor, force-remove the
        # blocking overlay nodes via JS so the metadata editor becomes
        # interactive again. The upload itself stays in the same page
        # session — only the visual blocker is removed.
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
        # Wait briefly for the editor to render before the caller retries.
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

    def _dump_dom_for_debug(self, label: str) -> None:
        """Persist current page HTML for offline inspection when title fill fails."""
        if self.page is None:
            return
        try:
            html = self.page.html or ""
        except Exception:
            return
        try:
            from datetime import datetime
            ts = datetime.utcnow().strftime("%Y%m%dT%H%M%S")
            out = Path("data/wm_preview") / f"yt_dom_{label}_{ts}.html"
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(html[:500000], encoding="utf-8")
            self.logger.info("YouTube uploader: dumped DOM to %s", out)
        except Exception:
            pass

    def _set_not_for_kids(self) -> bool:
        if self._click_first((
            "xpath://tp-yt-paper-radio-button[@name='VIDEO_MADE_FOR_KIDS_NOT_MFK']",
            "xpath://tp-yt-paper-radio-button[contains(., \"Không, nội dung này không dành cho trẻ em\")]",
            "xpath://tp-yt-paper-radio-button[contains(., \"No, it's not made for kids\")]",
        ), "not for kids"):
            return True
        return self._click_not_for_kids_by_js()

    def _click_not_for_kids_by_js(self) -> bool:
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
        if not tags:
            return
        if not isinstance(tags, list):
            tags = [str(tags)]
        self._click_first(("#toggle-button", "text:Show more", "text:Hiện thêm"), "show more")
        tag_input = self._find(("@aria-label=Tags", "@aria-label=Thẻ", "input[placeholder='Add tag']", "input[placeholder='Thêm thẻ']"), timeout=3)
        self._input(tag_input, ",".join(str(tag) for tag in tags), "tags")

    def _advance_to_visibility(self) -> bool:
        for _ in range(3):
            if self._on_visibility_step():
                return True
            if not self._click_first(("#next-button", "text:Next", "text:Tiếp"), "next"):
                return False
            time.sleep(3)
        deadline = time.time() + 30
        while time.time() < deadline:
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
        absolute_xpaths = {
            "private": "xpath:/html/body/ytcp-uploads-dialog/tp-yt-paper-dialog/div/ytcp-animatable[1]/ytcp-uploads-review/div[2]/div[1]/ytcp-video-visibility-select/div[2]/tp-yt-paper-radio-group/tp-yt-paper-radio-button[1]",
            "unlisted": "xpath:/html/body/ytcp-uploads-dialog/tp-yt-paper-dialog/div/ytcp-animatable[1]/ytcp-uploads-review/div[2]/div[1]/ytcp-video-visibility-select/div[2]/tp-yt-paper-radio-group/tp-yt-paper-radio-button[2]",
            "public": "xpath:/html/body/ytcp-uploads-dialog/tp-yt-paper-dialog/div/ytcp-animatable[1]/ytcp-uploads-review/div[2]/div[1]/ytcp-video-visibility-select/div[2]/tp-yt-paper-radio-group/tp-yt-paper-radio-button[3]",
        }
        labels = {
            "private": (absolute_xpaths["private"], "xpath://tp-yt-paper-radio-button[contains(., 'Private') or contains(., 'Riêng tư')]", "text:Private", "text:Riêng tư"),
            "unlisted": (absolute_xpaths["unlisted"], "xpath://tp-yt-paper-radio-button[contains(., 'Unlisted') or contains(., 'Không công khai')]", "text:Unlisted", "text:Không công khai"),
            "public": (absolute_xpaths["public"], "xpath://tp-yt-paper-radio-button[contains(., 'Public') or contains(., 'Công khai')]", "text:Public", "text:Công khai"),
        }
        if self._click_first(labels[privacy], privacy):
            return True
        if self._click_visibility_by_elements(privacy):
            return True
        return self._click_visibility_by_js(privacy)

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
        if not self._click_first(("#done-button", "text:Publish", "text:Xuất bản"), "publish"):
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
            if self._upload_is_still_processing() and time.time() - started_at >= YOUTUBE_PROCESSING_FALLBACK_SECONDS:
                self._close_upload_dialog_if_present()
                return None
            if self._upload_is_still_draft() or self._upload_is_still_processing() or self._upload_dialog_is_open():
                time.sleep(1)
                continue
            url = self._visible_video_url()
            if url:
                return url
            if not self._find(("ytcp-uploads-dialog",), timeout=0.3):
                return None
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
            const match = text.match(/https?:\/\/(?:www\.)?(?:youtube\.com\/(?:watch\?v=|shorts\/)[\w-]+|youtu\.be\/[\w-]+)/);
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
        try:
            self.page.get(f"{self.studio_url}/channel/UC8BcVS2yxmvRVlSZjxzKMOA/videos/", timeout=30)
            time.sleep(5)
            url = self.page.run_js(r"""
            return (() => {
                const anchors = Array.from(document.querySelectorAll('a#video-title, a[href*="/video/"]'));
                for (const anchor of anchors) {
                    const href = (anchor.href || '').trim();
                    const match = href.match(/studio\.youtube\.com\/video\/([^/?]+)/);
                    if (match) return `https://youtu.be/${match[1]}`;
                    if (href.includes('youtu.be') || href.includes('youtube.com/watch')) return href;
                }
                const text = document.body?.innerText || '';
                const match = text.match(/https?:\/\/(youtu\.be\/[\w-]+|www\.youtube\.com\/watch\?v=[\w-]+)/);
                return match ? match[0] : null;
            })()
            """)
        except Exception:
            return None
        return str(url).strip() if url else None

    def _find(self, selectors: tuple[str, ...], timeout: float = 5):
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
        return self._find(selectors, timeout=timeout) is not None

    def _click_first(self, selectors: tuple[str, ...], name: str) -> bool:
        return self._click(self._find(selectors, timeout=8), name)

    def _click(self, element: Any, name: str) -> bool:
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

    def _input(self, element: Any, value: str, name: str) -> bool:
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

    def _normalize_privacy(self, value: Any) -> str:
        privacy = str(value or "public").strip().lower()
        return privacy if privacy in {"private", "unlisted", "public"} else "public"
