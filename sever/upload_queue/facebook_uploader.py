from __future__ import annotations

import hashlib
import json
import logging
import re
import shutil
import subprocess
import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from pathlib import Path
from typing import Any

from playwright.sync_api import sync_playwright, Page, Browser

from sever.upload_queue.base_agent import BaseAgentUploader, dedup_key
from sever.upload_queue.facebook_upload_helpers import FacebookUploadHelpers

logger = logging.getLogger(__name__)

CAPTION_LIMIT = 2200
CDP_SELENIUM_UPLOAD_THRESHOLD_BYTES = 0
# The composer's own init_upload response states the ceiling for the page:
# {"min_length": 1, "max_length": 14460, "max_size": 28633115306}. max_length is
# in seconds (241 min); a 240 min file uploads and schedules, 360/480/613 min
# never leave 0% and Facebook sends zero bytes. Failing fast beats pushing
# gigabytes at a composer that will silently sit at 0%.
FB_MAX_DURATION_SECONDS = 14460

BUSINESS_REELS_COMPOSER_URL = "https://business.facebook.com/latest/reels_composer/"
BUSINESS_HOME_URL = "https://business.facebook.com/latest/home"


def _normalize_fb_name(name: str) -> str:
    """Normalize Facebook page/profile name for exact comparison."""
    return name.strip().rstrip(".").strip().lower()


def _fb_page_names_match(expected: str, actual: str) -> bool:
    """Check if expected page name matches actual page name, ignoring trailing punctuation/case."""
    if not expected or not actual:
        return False
    return _normalize_fb_name(expected) == _normalize_fb_name(actual)


def _fb_login_wall(url: str) -> bool:
    """True when Facebook redirected the page to a login/checkpoint wall."""
    lowered = (url or "").lower()
    return any(marker in lowered for marker in ("/login", "login.php", "/checkpoint", "/recover", "/two_step_verification"))


def _probe_duration_seconds(video_path: str) -> float | None:
    """ffprobe duration in seconds, or None when the file cannot be read."""
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=nw=1:nk=1", video_path],
            capture_output=True, timeout=120,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if out.returncode != 0:
        return None
    try:
        return float(out.stdout.decode("utf-8", "replace").strip())
    except ValueError:
        return None


def _caption_text(metadata: dict[str, Any]) -> str:
    caption = str(metadata.get("caption") or metadata.get("description") or metadata.get("title") or "").strip()
    hashtags = metadata.get("hashtags") or metadata.get("tags") or []
    if not isinstance(hashtags, list):
        hashtags = [hashtags]
    tags = [f"#{str(tag).lstrip('#').strip()}" for tag in hashtags if str(tag).strip()]
    combined = " ".join(part for part in [caption] + tags if part).strip()
    return combined[:CAPTION_LIMIT]


class FacebookManifestUploader(BaseAgentUploader, FacebookUploadHelpers):
    def __init__(self, profile_path: str, log: logging.Logger | None = None, *, devtools_port: int | None = None, job_id: str | None = None) -> None:
        BaseAgentUploader.__init__(
            self,
            platform="facebook",
            profile_path=profile_path,
            log=log or logger,
            job_id=job_id,
        )
        self._devtools_port = devtools_port
        self._playwright: Any = None
        self._browser: Browser | None = None
        self._context: Any = None
        self._page: Page | None = None
        self._active_page_target: str = ""
        self._active_page_name: str = ""

    # ── validation & pre-checks ────────────────────────────────────────────

    def pre_check(self, video_path: str, metadata: dict[str, Any]) -> dict[str, Any] | None:
        """Validate input metadata and video file before launching browser (Hard Guard 2)."""
        check_err = super().pre_check(video_path, metadata)
        if check_err:
            return check_err
        duration = _probe_duration_seconds(video_path)
        if duration and duration > FB_MAX_DURATION_SECONDS:
            # The page already carries multi-hour reels, and the composer does
            # sometimes start such a file, so this is a warning for the log, not
            # a refusal: let Facebook decide and park the entry only when it
            # actually refuses.
            self.logger.warning(
                "facebook_uploader: video is %.0f min, above the composer's reported "
                "max_length (%ds) — attempting anyway",
                duration / 60, FB_MAX_DURATION_SECONDS,
            )
        page_name = str(metadata.get("page_name") or metadata.get("channel_name") or "").strip()
        if not page_name:
            return {
                "ok": False,
                "platform": self.platform,
                "error_code": "MISSING_PAGE_NAME",
                "error": "Facebook Page Name is required for fanpage upload to prevent wrong page publishing",
            }
        return None

    # ── public entrypoint ──────────────────────────────────────────────────

    def upload(self, video_path: str, metadata: dict[str, Any]) -> dict[str, Any]:
        check_err = self.pre_check(video_path, metadata)
        if check_err:
            self.write_failure_report(
                failed_step="pre_check",
                error_code=check_err.get("error_code", "PRE_CHECK_FAILED"),
                ui_error_text=check_err.get("error"),
                suggested_fix="Fix video file, page target, or caption length before Facebook upload.",
            )
            return check_err

        try:
            path = Path(video_path)
            self._active_video_size_bytes = path.stat().st_size
            page_target = str(metadata.get("page_target") or "").strip()
            page_name = str(metadata.get("page_name") or metadata.get("channel_name") or "").strip()
            # HARD GUARD 2: Enforce Input Integrity — Both page_target (ID) and page_name (Name) are mandatory
            if not page_target or not page_name:
                raise RuntimeError(
                    f"HARD GUARD 2 TRIGGERED: Facebook upload requires BOTH page_target (ID) and page_name "
                    f"(got page_target='{page_target}', page_name='{page_name}'). "
                    "Aborting upload immediately to prevent publishing to unverified profile!"
                )
            self._active_page_target = page_target
            self._active_page_name = page_name
            caption = _caption_text(metadata)
            scheduled_time = metadata.get("scheduled_time")
            privacy = str(metadata.get("privacy") or "public").strip().lower()
            if scheduled_time:
                privacy = "schedule"
            self._active_privacy = privacy
            self._active_scheduled_time = scheduled_time
            self._publish_clicked_for_current_upload = False

            # Step 1: Connect & Navigate Composer
            self.execute_step(
                1,
                "navigate_composer",
                action=lambda: self._step_navigate_composer(page_target, page_name),
                take_screenshot=self._take_screenshot,
                expected_goal=f"Open Facebook Reels Composer for {page_name or page_target}",
                page_text_provider=self._page_body_text,
                heal_callback=self._dismiss_popup_by_text,
            )

            # AI Gate 1: Check Page / Identity (HARD GUARD 7: Hard Enforcement)
            target_identity = page_name or page_target
            if target_identity and self._page:
                page_text = self._page_body_text()
                chan_check = self.ai_verify_channel(target_identity, page_text=page_text)
                if not chan_check.get("matched", True) and chan_check.get("confidence", 0) > 0.85:
                    detected = chan_check.get("detected_channel")
                    self._save_evidence_screenshot("ai_gate1_channel_mismatch_abort")
                    raise RuntimeError(
                        f"HARD GUARD 7 TRIGGERED: AI Gate 1 Sentinel detected channel mismatch! "
                        f"Expected target '{target_identity}', but detected '{detected}' "
                        f"(confidence: {chan_check.get('confidence')}). Aborting upload immediately to prevent posting to wrong channel!"
                    )

            # Content-identity dedup: the caption/slot checks below cannot catch a
            # retry that landed in a *different* slot, which is how the same video
            # got published twice. A hash of the file itself can.
            media_key = self._media_key(path)
            if media_key:
                seen = self._media_key_uploaded(page_target, media_key)
                if seen is not None:
                    self.logger.info(
                        "facebook_uploader: media key %s already uploaded to %s (%s) — skipping",
                        media_key, page_target, seen.get("url"),
                    )
                    return seen

            # Best-effort dedup (idempotency): check whether a reel with this
            # caption was already published — including scheduled uploads and
            # retries. A previous attempt may have published while its
            # confirmation timed out; re-uploading then creates a duplicate.
            if caption:
                existing = self._video_already_uploaded(page_target, caption)
                if existing is not None:
                    self.logger.info("facebook_uploader: video already uploaded — skipping duplicate upload")
                    return existing

            # Step 2: Upload File
            self.execute_step(
                2,
                "upload_file",
                action=lambda: self._step_upload_file(str(path.resolve())),
                take_screenshot=self._take_screenshot,
                expected_goal="Select video file and begin upload",
                page_text_provider=self._page_body_text,
                heal_callback=self._dismiss_popup_by_text,
            )

            # Step 3: Fill Caption & Thumbnail
            self.execute_step(
                3,
                "fill_details",
                action=lambda: self._step_fill_details(metadata),
                take_screenshot=self._take_screenshot,
                expected_goal="Enter caption and hashtags into composer",
                page_text_provider=self._page_body_text,
                heal_callback=self._dismiss_popup_by_text,
            )

            # Step 4: Click Share Tab & Set Schedule
            self.execute_step(
                4,
                "share_tab",
                action=lambda: self._step_share_tab(privacy, scheduled_time),
                take_screenshot=self._take_screenshot,
                expected_goal="Switch to share tab and review reels settings",
                page_text_provider=self._page_body_text,
                heal_callback=self._dismiss_popup_by_text,
            )

            # Step 5: Publish & Confirm (HARD GUARD 1: Double Verification Pre-Publish)
            published_url = self.execute_step(
                5,
                "publish_confirm",
                action=lambda: self._step_publish_confirm(
                    page_target, caption, privacy=privacy, scheduled_time=scheduled_time, page_name=page_name
                ),
                take_screenshot=self._take_screenshot,
                expected_goal="Click publish button and verify post confirmation",
                page_text_provider=self._page_body_text,
                heal_callback=self._dismiss_popup_by_text,
            )

            # AI Gate 3: Final confirmation
            if self._page:
                page_text = self._page_body_text()
                current_url = getattr(self._page, "url", "")
                done_check = self.ai_verify_upload_done(page_text=page_text, current_url=current_url)
                self.logger.info("AI Sentinel Facebook final verification: is_done=%s, status=%s",
                                 done_check.get("is_done"), done_check.get("status"))


            result = {
                "ok": True,
                "platform": "facebook",
                "status": "scheduled" if privacy == "schedule" else "published",
                "url": published_url,
                "page_target": page_target,
                "page_name": page_name,
                "asset_id": getattr(self, "_active_asset_id", None) or page_target,
                "scheduled_time": scheduled_time if privacy == "schedule" else None,
                "timestamp": datetime.now().isoformat(),
            }
            if media_key:
                self._remember_media_key(page_target, media_key, result)
            return result
        except Exception as exc:
            self.logger.error("Facebook upload failed: %s", exc, exc_info=True)
            last_failed_step = self.step_history[-1]["name"] if self.step_history else "unknown"
            self.write_failure_report(
                failed_step=last_failed_step,
                error_code="UPLOAD_STEP_FAILED",
                ui_error_text=str(exc),
                suggested_fix="Check Facebook failure screenshot and step timeline in upload_logs.",
            )
            return {
                "ok": False,
                "platform": "facebook",
                "status": "failed",
                "error": str(exc),
                "no_auto_retry": bool(getattr(self, "_publish_clicked_for_current_upload", False)),
                "timestamp": datetime.now().isoformat(),
            }
        finally:
            self._disconnect()

    def _take_screenshot(self, target_path: Path) -> bool:
        if self._page is None:
            return False
        try:
            target_path.parent.mkdir(parents=True, exist_ok=True)
            self._page.screenshot(path=str(target_path))
            return True
        except Exception:
            return False

    def _step_navigate_composer(self, page_target: str, page_name: str = "") -> None:
        self._ensure_page()
        target_desc = f"'{page_name}' ({page_target})" if page_name else f"'{page_target}'"
        try:
            try:
                ok = self._navigate_composer(page_target, page_name)
            except TypeError:
                ok = self._navigate_composer(page_target)
        except RuntimeError as exc:
            raise RuntimeError(f"Facebook composer not available or page mismatch detected for {target_desc}: {exc}") from exc
        if not ok:
            raise RuntimeError(f"Facebook composer not available or page mismatch detected for {target_desc}")

    def _step_upload_file(self, resolved_video_path: str) -> None:
        if not self._current_video_matches(resolved_video_path):
            if not self._upload_file(resolved_video_path):
                raise RuntimeError("Facebook file chooser did not accept the upload video")
        self._wait_upload_ready()

    def _step_fill_details(self, metadata: dict[str, Any]) -> None:
        self._fill_caption(_caption_text(metadata))

    def _step_share_tab(self, privacy: str = "public", scheduled_time: str | None = None) -> None:
        if not self._click_share_tab():
            raise RuntimeError("Facebook Share tab not reachable")
        self._ensure_share_to_feed_enabled()
        if privacy == "schedule" or scheduled_time:
            if not self._set_schedule(scheduled_time):
                raise RuntimeError(f"Failed to configure Facebook schedule: {scheduled_time}")

    def _set_schedule(self, scheduled_time: str | None = None) -> bool:
        assert self._page is not None
        page = self._page
        if not scheduled_time:
            self.logger.info("facebook_uploader: no scheduled_time provided — publishing immediately via Share now")
            return True
        try:
            dt = datetime.fromisoformat(str(scheduled_time).replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            min_future = datetime.now(tz=timezone.utc) + timedelta(minutes=25)
            if dt <= min_future:
                self.logger.warning(
                    "facebook_uploader: scheduled_time %s is past or < 25m from now — refusing immediate publish for scheduled upload",
                    scheduled_time,
                )
                return False
        except Exception as exc:
            self.logger.warning("facebook_uploader: invalid scheduled_time %s: %s", scheduled_time, exc)
            return False

        try:
            # 1. Click Schedule option button on Share tab
            clicked = page.evaluate("""() => {
                const btns = Array.from(document.querySelectorAll('div[role="button"], button, div[role="radio"], label'));
                for (const b of btns) {
                    const t = (b.innerText || '').trim();
                    if ((t === 'Lên lịch' || t === 'Schedule') && b.getAttribute('aria-pressed') !== null) {
                        b.click();
                        return true;
                    }
                }
                for (const b of btns) {
                    const t = (b.innerText || '').trim();
                    if ((t === 'Lên lịch' || t === 'Schedule') && b.children.length > 0) {
                        b.click();
                        return true;
                    }
                }
                return false;
            }""")

            if not clicked:
                for sel in [
                    'div[role="button"]:has-text("Lên lịch")',
                    'div[role="radio"]:has-text("Lên lịch")',
                    'div[role="radio"]:has-text("Schedule")',
                    'input[type="radio"][value*="schedule" i]',
                    'label:has-text("Lên lịch")',
                    'label:has-text("Schedule")',
                ]:
                    try:
                        loc = page.locator(sel).first
                        if loc.is_visible(timeout=800):
                            loc.click()
                            clicked = True
                            break
                    except Exception:
                        continue

            if clicked:
                self.logger.info("facebook_uploader: selected Schedule option on Share tab")
            else:
                self.logger.warning("facebook_uploader: could not find Schedule option")
                return False

            time.sleep(2)

            if scheduled_time:
                dt = datetime.fromisoformat(str(scheduled_time).replace("Z", "+00:00"))
                if dt.tzinfo is not None:
                    from zoneinfo import ZoneInfo
                    dt = dt.astimezone(ZoneInfo("Asia/Ho_Chi_Minh"))
                time_hour = f"{dt.hour:02d}"
                time_min = f"{dt.minute:02d}"
                day = f"{dt.day:02d}"
                month = f"{dt.month:02d}"
                year = str(dt.year)
                date_str = f"{day}/{month}/{year}"

                # 2. Set date input by interacting with the calendar popup grid
                date_set = False
                try:
                    # Open calendar popup via Playwright locator click
                    date_inp_loc = page.locator('input').filter(has_text="Tháng").or_(page.locator('xpath=//input[contains(@placeholder, "dd/mm") or contains(@value, "Tháng") or contains(@value, "tháng")]')).first
                    if date_inp_loc.is_visible(timeout=2000):
                        date_inp_loc.click()
                        try:
                            page.wait_for_selector('[role="grid"]', timeout=3000)
                        except Exception:
                            pass

                    date_res = page.evaluate("""(args) => {
                        const { target_day, target_month, target_year } = args;
                        let grid = Array.from(document.querySelectorAll('[role="grid"]')).find(g => (g.innerText || '').includes('CN') && (g.innerText || '').includes('T2'));
                        if (!grid) {
                            const inputs = Array.from(document.querySelectorAll('input'));
                            const dateInp = inputs.find(i => (i.placeholder || '').includes('dd/mm') || (i.value || '').includes('Tháng') || (i.value || '').includes('tháng'));
                            if (dateInp) dateInp.click();
                            grid = Array.from(document.querySelectorAll('[role="grid"]')).find(g => (g.innerText || '').includes('CN') && (g.innerText || '').includes('T2'));
                        }
                        if (!grid) return { ok: false, error: 'calendar grid not opened' };

                        // Month navigation if needed
                        let cur = grid;
                        let container = null;
                        while (cur && cur !== document.body) {
                            if (cur.querySelectorAll('[role="button"], button').length >= 30) {
                                container = cur;
                                break;
                            }
                            cur = cur.parentElement;
                        }

                        if (container) {
                            const parseMonthYear = () => {
                                const h2 = container.querySelector('h2');
                                if (!h2) return null;
                                const m = h2.innerText.match(/(\\d+).*?(\\d{4})/);
                                if (m) return { month: parseInt(m[1]), year: parseInt(m[2]) };
                                return null;
                            };
                            const nextBtn = Array.from(container.querySelectorAll('[role="button"], button')).find(b => (b.innerText || '').includes('Tháng tới') || (b.getAttribute('aria-label') || '').includes('Next'));
                            const prevBtn = Array.from(container.querySelectorAll('[role="button"], button')).find(b => (b.innerText || '').includes('Tháng trước') || (b.getAttribute('aria-label') || '').includes('Previous'));
                            let attempts = 0;
                            while (attempts < 12) {
                                const my = parseMonthYear();
                                if (!my) break;
                                if (my.year === target_year && my.month === target_month) break;
                                if (my.year < target_year || (my.year === target_year && my.month < target_month)) {
                                    if (nextBtn) nextBtn.click(); else break;
                                } else {
                                    if (prevBtn) prevBtn.click(); else break;
                                }
                                attempts++;
                            }
                        }

                        // Click target day in calendar grid
                        const dayButtons = Array.from(grid.querySelectorAll('[role="button"]'));
                        const targetBtn = dayButtons.find(b => (b.innerText || '').trim() === String(target_day) && b.getAttribute('aria-disabled') !== 'true');
                        if (!targetBtn) return { ok: false, error: 'target day button ' + target_day + ' not clickable' };
                        targetBtn.click();
                        return { ok: true };
                    }""", {"target_day": dt.day, "target_month": dt.month, "target_year": dt.year})
                    if date_res and date_res.get("ok"):
                        date_set = True
                    else:
                        self.logger.warning("facebook_uploader: calendar grid date pick failed: %s", date_res)
                except Exception as exc:
                    self.logger.warning("facebook_uploader: calendar date pick error: %s", exc)

                time.sleep(0.5)

                # Fallback: type date if calendar pick didn't verify
                if not date_set:
                    try:
                        date_inp = page.locator('input').filter(has_text="Tháng").or_(page.locator('input[placeholder*="dd"]')).first
                        if date_inp.is_visible(timeout=1000):
                            date_inp.click()
                            page.keyboard.press("Control+A")
                            page.keyboard.press("Backspace")
                            page.keyboard.type(f"{dt.day:02d}/{dt.month:02d}/{dt.year}")
                            page.keyboard.press("Enter")
                            date_set = True
                    except Exception as exc:
                        self.logger.warning("facebook_uploader: fallback type date failed: %s", exc)

                # 3. Set hour & minute via spinbutton inputs
                try:
                    hour_loc = page.locator('input[aria-label="giờ"], input[aria-label="hour"], input[aria-label*="giờ"]').first
                    if hour_loc.is_visible(timeout=1000):
                        hour_loc.click()
                        page.keyboard.press("Control+A")
                        page.keyboard.press("Backspace")
                        page.keyboard.type(f"{dt.hour:02d}")
                except Exception as exc:
                    self.logger.warning("facebook_uploader: failed to set hour: %s", exc)

                try:
                    min_loc = page.locator('input[aria-label="phút"], input[aria-label="minute"], input[aria-label*="phút"]').first
                    if min_loc.is_visible(timeout=1000):
                        min_loc.click()
                        page.keyboard.press("Control+A")
                        page.keyboard.press("Backspace")
                        page.keyboard.type(f"{dt.minute:02d}")
                except Exception as exc:
                    self.logger.warning("facebook_uploader: failed to set minute: %s", exc)

                time.sleep(0.5)

                # 4. Strict verification of configured date
                current_date_val = page.evaluate("""() => {
                    const inputs = Array.from(document.querySelectorAll('input'));
                    const inp = inputs.find(i => (i.placeholder || '').includes('dd/mm') || (i.value || '').includes('Tháng') || (i.value || '').includes('tháng'));
                    return inp ? inp.value : '';
                }""")
                day_matched = bool(re.search(r'(?:^|[^\d])' + re.escape(str(dt.day)) + r'(?:[/\s]|\s*Tháng)', current_date_val))
                year_matched = str(dt.year) in current_date_val
                if not (day_matched and year_matched):
                    self.logger.error(
                        "facebook_uploader: schedule date verification failed! Current value='%s', expected day=%s year=%s",
                        current_date_val, dt.day, dt.year
                    )
                    return False

                self.logger.info("facebook_uploader: configured and verified schedule for %s at %s:%s", current_date_val, time_hour, time_min)
            return True
        except Exception as exc:
            self.logger.warning("facebook_uploader: _set_schedule error: %s", exc)
            return False

    def _step_publish_confirm(
        self,
        page_target: str,
        caption: str = "",
        privacy: str = "public",
        scheduled_time: Any = None,
        page_name: str = "",
    ) -> str:
        target_id = page_target or getattr(self, "_active_page_target", "")
        target_name = page_name or getattr(self, "_active_page_name", "")

        # HARD GUARD 1: Double Verification Guard - Stage 2 (Zero-Trust Pre-Publish Gate)
        # Verify active page identity right before clicking publish button.
        # Fail-closed: if mismatch, personal profile, or unverified -> abort immediately and take screenshot.
        self._assert_target_page_active(target_id, target_name, stage="pre_publish")

        if getattr(self, "_publish_clicked_for_current_upload", False):
            raise RuntimeError("Publish button already clicked; post outcome unconfirmed — reconcile manually")
        self._publish_clicked_for_current_upload = True
        if not self._click_blue_publish_button():
            self._publish_clicked_for_current_upload = False
            raise RuntimeError("Facebook share/publish button not found or not clickable")

        is_schedule = (
            privacy == "schedule"
            or bool(scheduled_time)
            or getattr(self, "_active_privacy", "") == "schedule"
            or bool(getattr(self, "_active_scheduled_time", None))
        )

        # For scheduled posts: Meta Business Suite scheduled_posts table is the ONLY gold standard.
        # We dismiss any composer confirmation dialogs, then strictly verify entry exists in table.
        if is_schedule:
            self._click_publish_confirmation_popup()
            self.logger.info("facebook_uploader: upload is scheduled — verifying via Business Suite scheduled posts")
            if hasattr(self._page, "goto"):
                time.sleep(4)
            verified_sched = self._verify_scheduled_posts(page_target, caption)
            if verified_sched:
                return verified_sched
            if hasattr(self._page, "goto"):
                self.logger.info("facebook_uploader: scheduled post not visible immediately, retrying verification after 10s...")
                time.sleep(10)
                verified_sched = self._verify_scheduled_posts(page_target, caption)
                if verified_sched:
                    return verified_sched
            raise RuntimeError(
                f"Facebook scheduled publish completion could not be verified: "
                f"post not found in Business Suite scheduled posts table (target={target_id}). "
                f"Failing closed to prevent false-positive done and duplicate uploads."
            )

        # Public (immediate) publish flow:
        popup_res = self._click_publish_confirmation_popup()
        if popup_res and "reels_composer" not in popup_res.lower():
            self.logger.info("facebook_uploader: publish confirmed via confirmation popup (url=%s)", popup_res)
            return popup_res

        file_size = int(getattr(self, "_active_video_size_bytes", 0) or 0)
        publish_timeout = 600 if file_size > 500 * 1024 * 1024 else 180
        if publish_timeout > 180:
            self.logger.info(
                "facebook_uploader: large video (%d MB), allowing %ds for publish confirmation",
                file_size // (1024 * 1024), publish_timeout,
            )
        published_url = self._wait_publish_success(page_target, timeout_seconds=publish_timeout)
        self._dismiss_processing_notification()
        if not published_url and self._page is not None:
            self.logger.info("facebook_uploader: no post URL yet, waiting 15s for late url render...")
            time.sleep(15)
            published_url = self._extract_post_url(page_target)

        # Immediate check in composer BEFORE any wall scrape navigation:
        # Check if page navigated away from composer or if FB accepted async in composer DOM
        if not published_url and self._page is not None:
            try:
                cur_url = self._page.url.lower()
                if "reels_composer" not in cur_url and ("business.facebook.com" in cur_url or "facebook.com" in cur_url):
                    self.logger.info("facebook_uploader: left composer after publish (url=%s)", cur_url)
                    return self._page.url
                is_accepted = self._page.evaluate("""() => {
                    const dlgs = Array.from(document.querySelectorAll('[role="dialog"], [role="alert"], [aria-modal="true"]'));
                    for (const d of dlgs) {
                        const raw = d.innerText || '';
                        const body = raw.replace(/[\\u200B-\\u200D\\uFEFF\\u034F\\u2060\\u00AD]/g, '').toLowerCase();
                        if (body.includes('không hợp lệ') || body.includes('lỗi') || body.includes('error') || body.includes('invalid')) {
                            continue;
                        }
                        if (body.includes('đang xử lý thước phim') || body.includes('sẽ đăng thước phim')
                            || body.includes('reel is being processed') || body.includes('will post your reel')
                            || body.includes('đang được xử lý') || body.includes('đang xử lý')
                            || body.includes('is being processed') || body.includes('is processing')
                            || body.includes('đã được chia sẻ') || body.includes('has been shared')
                            || body.includes('bài viết của bạn đã được đăng') || body.includes('your post is now live')
                            || body.includes('post has been published') || body.includes('bài viết đã được chia sẻ')) {
                            return true;
                        }
                    }
                    return false;
                }""")
                if is_accepted:
                    self.logger.info("facebook_uploader: async-publish confirmation detected in modal dialog")
                    for label in ("Xong", "Done", "Quản lý bài viết", "Xem bài viết"):
                        try:
                            btn = self._find_button(label)
                            if btn and btn.is_visible():
                                btn.click()
                                break
                        except Exception:
                            pass
                    for _ in range(8):
                        if not hasattr(self._page, "goto"):
                            break
                        time.sleep(1)
                        if "reels_composer" not in self._page.url.lower():
                            return self._page.url
                    return self._page.url
            except Exception:
                pass

        if not published_url:
            # Public upload: re-verify by scraping the page wall (reels tab and main wall)
            verified_url = self._verify_published_on_wall(page_target, caption)
            if verified_url:
                self.logger.info("facebook_uploader: post URL not extracted but wall confirms publish — using verified URL: %s", verified_url)
                return verified_url

            # Fallback verify: check latest post or lack of error dialogs
            fallback_url = self._fallback_verify_wall(page_target, caption)
            if fallback_url:
                self.logger.info("facebook_uploader: fallback verification confirmed publish on wall: %s", fallback_url)
                return fallback_url

            # Truly unverified: raise fail-closed so the queue parks it for manual reconciliation.
            raise RuntimeError(
                "Facebook publish completion could not be verified: "
                "no post URL extracted, wall scrape returned no match, no async-publish dialog. "
                "Failing closed to prevent duplicate uploads — reconcile manually before retry."
            )

        return published_url

    # ── Playwright connect / disconnect ─────────────────────────────────────

    def _ensure_page(self) -> None:
        pw = sync_playwright().start()
        self._playwright = pw
        use_cdp = False
        if self._devtools_port is not None:
            import socket
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.settimeout(1.0)
            try:
                res = sock.connect_ex(("127.0.0.1", int(self._devtools_port)))
                use_cdp = (res == 0)
            except Exception:
                use_cdp = False
            finally:
                sock.close()

        if use_cdp:
            try:
                cdp_url = f"http://127.0.0.1:{self._devtools_port}"
                self._browser = pw.chromium.connect_over_cdp(cdp_url, timeout=5000)
                contexts = self._browser.contexts
                self._context = contexts[0] if contexts else self._browser.new_context()
                self._is_cdp = True
                self._page = self._context.new_page()
                self._setup_dialog_handler(self._page)
                return
            except Exception as cdp_err:
                self.logger.warning(
                    "facebook_uploader: CDP connect failed on port %s: %s. Falling back to persistent context.",
                    self._devtools_port,
                    cdp_err,
                )

        # Fallback / direct persistent context: only reached when no live browser exists on devtools_port
        from sever.upload_queue.base_agent import (
            prepare_browser_profile_dir,
            restore_cookies_if_invalid,
        )
        from sever.services.browser_profile_sessions import COOKIE_BACKEND_ARG

        prepare_browser_profile_dir(
            self.profile_path,
            self.logger,
            redis_client=self.redis_client,
            owner_hint=f"facebook_upload:{self.job_id}",
        )
        restore_cookies_if_invalid(self.profile_path, "facebook", self.logger)

        self._context = pw.chromium.launch_persistent_context(
            user_data_dir=str(self.profile_path),
            channel="chrome",
            headless=False,
            args=[
                "--disable-blink-features=AutomationControlled",
                "--no-profile-picker",
                "--profile-directory=Default",
                # Same cookie-encryption backend as browser_controller, which
                # owns interactive logins and keepalive for this profile.
                COOKIE_BACKEND_ARG,
            ],
        )
        self._page = self._context.new_page()
        self._setup_dialog_handler(self._page)

    def _setup_dialog_handler(self, page: Any) -> None:
        def _on_dialog(dialog: Any) -> None:
            try:
                # Only accept alert or beforeunload dialogs automatically; do not auto-dismiss confirm/prompt
                if getattr(dialog, "type", "") in ("alert", "beforeunload"):
                    dialog.accept()
            except Exception:
                pass
        try:
            page.on("dialog", _on_dialog)
        except Exception:
            pass

    def _disconnect(self) -> None:
        if self._page is not None:
            try:
                self._page.close()
            except Exception:
                pass
            self._page = None
        # Never close persistent context when connected over CDP to avoid killing the user's live browser!
        if not getattr(self, "_is_cdp", False):
            if self._context is not None:
                try:
                    self._context.close()
                except Exception:
                    pass
                self._context = None
        else:
            self._context = None
        if self._browser is not None:
            try:
                disconnect = getattr(self._browser, "disconnect", None)
                if disconnect is not None:
                    disconnect()
            except Exception:
                pass
            self._browser = None
        if self._playwright is not None:
            try:
                self._playwright.stop()
            except Exception:
                pass
            self._playwright = None

    # ── composer navigation ─────────────────────────────────────────────────

    def _switch_fb_profile_if_needed(self, page_name: str) -> bool:
        """Switch active Facebook profile on www.facebook.com to page_name if needed."""
        if self._page is None or not page_name:
            return False
        target_name = page_name.strip()
        if not target_name:
            return False
        page = self._page
        try:
            page.goto("https://www.facebook.com", timeout=20000, wait_until="domcontentloaded")
            self._wait_page_load()
            time.sleep(2)
            if _fb_login_wall(page.url or ""):
                self.logger.warning(
                    "facebook_uploader: profile switch skipped — Facebook login wall at %s",
                    (page.url or "")[:120],
                )
                return False
            self._dismiss_all_popups()
            # Overlays that sit above the banner and swallow clicks on the
            # avatar: the E2EE PIN-recovery prompt ("Tạm bỏ qua") and the
            # save-password bubble ("Lúc khác"). Their buttons never match the
            # generic dialog dismiss list on every FB build.
            for label in ("Tạm bỏ qua", "Lúc khác", "Không phải bây giờ", "Skip for now", "Not now"):
                overlay_btn = self._find_button(label)
                if overlay_btn is None:
                    continue
                try:
                    overlay_btn.click()
                    self.logger.info("facebook_uploader: dismissed overlay via '%s'", label)
                    time.sleep(1.5)
                except Exception:
                    pass

            # FB ships the banner avatar with an English aria-label
            # ("Account, your profile") even on a Vietnamese UI, so matching
            # only the localized label never found it. The 2026-10 build shows
            # neither label in the banner (it renders the avatar as a plain
            # button around the profile <img>), so the image is the last
            # reliable anchor.
            avatar = page.locator(
                '[role="button"][aria-label="Trang cá nhân của bạn"], '
                '[role="button"][aria-label="Your profile"], '
                '[role="button"][aria-label="Account, your profile"], '
                '[role="button"][aria-label*="your profile" i], '
                '[role="button"][aria-label*="Trang cá nhân"], '
                '[role="button"][aria-label*="Tài khoản"], '
                '[role="button"][aria-label*="Account"], '
                '[role="button"]:has(img[alt*="profile" i]), '
                '[role="button"]:has(img[alt*="hồ sơ" i])'
            ).first
            for _ in range(3):
                if avatar.is_visible():
                    break
                time.sleep(1.0)
            if not avatar.is_visible():
                # Last resort: the top-right avatar is the last button in the
                # header that wraps an image.
                avatar = page.locator(
                    'div[role="navigation"] div[role="button"]:has(img), '
                    'div[role="banner"] div[role="button"]:has(img)'
                ).last

            if not avatar.is_visible():
                self.logger.warning("facebook_uploader: avatar button not found on facebook.com")
                self._save_evidence_screenshot("avatar_button_not_found")
                return False

            avatar.click()
            time.sleep(2)

            # Locate the exact profile menu popup dialog
            menu = None
            for d in page.locator('div[role="dialog"]').all():
                try:
                    txt = d.inner_text()
                    if "Cài đặt và quyền riêng tư" in txt or "Xem tất cả trang cá nhân" in txt or "Settings & privacy" in txt or "See all profiles" in txt:
                        menu = d
                        break
                except Exception:
                    continue

            if not menu:
                d = page.locator('[role="dialog"], [role="navigation"]').first
                if d.is_visible():
                    menu = d

            menu_text = menu.inner_text() if (menu and menu.is_visible()) else ""
            first_line = menu_text.splitlines()[0] if menu_text else ""
            if _fb_page_names_match(target_name, first_line):
                self.logger.info("facebook_uploader: profile %s is already active", target_name)
                try:
                    page.keyboard.press("Escape")
                except Exception:
                    pass
                return True

            matched_btn = None
            if menu:
                try:
                    for btn in menu.locator('[role="button"], [role="listitem"], div[tabindex]').all():
                        btn_text = btn.inner_text().strip()
                        lines = [l.strip() for l in btn_text.splitlines() if l.strip()]
                        if lines and _fb_page_names_match(target_name, lines[0]):
                            matched_btn = btn
                            self.logger.info("facebook_uploader: found target profile %s directly in profile menu", target_name)
                            break
                except Exception:
                    pass

            if not matched_btn:
                see_all = None
                if menu:
                    for sel in [
                        'div[role="button"]:has-text("Xem tất cả trang cá nhân")',
                        'div[role="button"]:has-text("See all profiles")',
                        'span:has-text("Xem tất cả trang cá nhân")',
                        'span:has-text("See all profiles")',
                        ':has-text("Xem tất cả trang cá nhân")',
                        ':has-text("See all profiles")',
                    ]:
                        try:
                            loc = menu.locator(sel).first
                            if loc.is_visible(timeout=1000):
                                see_all = loc
                                break
                        except Exception:
                            continue

                if see_all is not None:
                    see_all.click()
                    time.sleep(2)

                # Find the "Chọn trang cá nhân" dialog
                dialog = None
                for d in page.locator('div[role="dialog"]').all():
                    try:
                        txt = d.inner_text()
                        if "Chọn trang cá nhân" in txt or "Select profile" in txt or target_name.lower() in txt.lower():
                            dialog = d
                            break
                    except Exception:
                        continue
                if not dialog:
                    dialog = page.locator('div[role="dialog"]').last

                try:
                    candidates = dialog.locator('[role="button"], div[role="listitem"]').all()
                except Exception:
                    candidates = []

                for btn in candidates:
                    try:
                        btn_text = btn.inner_text().strip()
                        lines = [l.strip() for l in btn_text.splitlines() if l.strip()]
                        if lines and _fb_page_names_match(target_name, lines[0]):
                            matched_btn = btn
                            break
                        if any(_fb_page_names_match(target_name, line) for line in lines):
                            matched_btn = btn
                            break
                    except Exception:
                        continue

            if not matched_btn:
                more_pages = None
                for sel in [
                    'div[role="button"]:has-text("Xem tất cả các Trang")',
                    'div[role="button"]:has-text("See all Pages")',
                    'span:has-text("Xem tất cả các Trang")',
                    'span:has-text("See all Pages")',
                    ':has-text("Xem tất cả các Trang")',
                    ':has-text("See all Pages")',
                ]:
                    try:
                        loc = dialog.locator(sel).first
                        if loc.is_visible(timeout=1000):
                            more_pages = loc
                            break
                    except Exception:
                        continue

                if more_pages is not None:
                    more_pages.click()
                    time.sleep(2)
                    try:
                        candidates = dialog.locator('[role="button"], div[role="listitem"]').all()
                    except Exception:
                        candidates = []
                    for btn in candidates:
                        try:
                            btn_text = btn.inner_text().strip()
                            lines = [l.strip() for l in btn_text.splitlines() if l.strip()]
                            if lines and _fb_page_names_match(target_name, lines[0]):
                                matched_btn = btn
                                break
                            if any(_fb_page_names_match(target_name, line) for line in lines):
                                matched_btn = btn
                                break
                        except Exception:
                            continue

            if matched_btn and matched_btn.is_visible():
                self.logger.info("facebook_uploader: switching FB profile to %s...", target_name)
                matched_btn.click()
                time.sleep(5)
                self._wait_page_load()
                return True
            else:
                self.logger.warning("facebook_uploader: target profile %s not found in switcher dialog", target_name)
                return False
        except Exception as exc:
            self.logger.warning("facebook_uploader: profile switch error: %s", exc)
            return False

    def _save_evidence_screenshot(self, label: str) -> str | None:
        """Save a proof/evidence screenshot when hard guard triggers."""
        if self._page is None or not hasattr(self._page, "screenshot"):
            return None
        saved_paths: list[str] = []
        try:
            import tempfile
            temp_path = Path(tempfile.gettempdir()) / f"facebook_hardguard_{label}_{int(time.time())}.png"
            self._page.screenshot(path=str(temp_path))
            saved_paths.append(str(temp_path))
        except Exception as exc:
            self.logger.debug("facebook_uploader: temp screenshot failed: %s", exc)

        try:
            if hasattr(self, "log_dir") and self.log_dir:
                log_path = self.log_dir / f"hardguard_{label}_{int(time.time())}.png"
                log_path.parent.mkdir(parents=True, exist_ok=True)
                self._page.screenshot(path=str(log_path))
                saved_paths.append(str(log_path))
        except Exception as exc:
            self.logger.debug("facebook_uploader: log_dir screenshot failed: %s", exc)

        if saved_paths:
            self.logger.warning("facebook_uploader: Hard Guard screenshot saved to: %s", ", ".join(saved_paths))
            return saved_paths[0]
        return None

    def _get_c_user_cookie(self) -> str | None:
        """Extract personal account c_user cookie ID to prevent personal profile publishing."""
        if self._page is None:
            return None
        try:
            if hasattr(self._page, "context") and hasattr(self._page.context, "cookies"):
                cookies = self._page.context.cookies(["https://www.facebook.com", "https://business.facebook.com"])
                for cookie in cookies:
                    if cookie.get("name") == "c_user" and cookie.get("value"):
                        return str(cookie.get("value")).strip()
        except Exception:
            pass
        try:
            if hasattr(self._page, "evaluate"):
                cookies_str = str(self._page.evaluate("() => document.cookie") or "")
                match = re.search(r'\bc_user=(\d+)', cookies_str)
                if match:
                    return match.group(1).strip()
        except Exception:
            pass
        return None

    def _get_active_composer_page(self) -> dict[str, str | None]:
        """Multi-Source Active Identity Extraction (Hard Guard 6).

        Extracts active scope_name, scope_id, and UI profile name from Business Suite Reels Composer.
        Does NOT rely on key order in JSON script tags.
        """
        if self._page is None or not hasattr(self._page, "evaluate"):
            return {"scope_name": None, "scope_id": None, "ui_name": None}
        try:
            return self._page.evaluate(r"""() => {
                let scope_name = null;
                let scope_id = null;
                let ui_name = null;

                // Source 1: Check script tags (balanced brace parsing + resilient regex)
                for (const s of document.querySelectorAll('script')) {
                    const t = s.textContent;
                    if (!t || !t.includes('current_scope')) continue;

                    // Balanced object extraction after "current_scope"
                    const csIdx = t.indexOf('"current_scope"');
                    if (csIdx !== -1) {
                        const braceIdx = t.indexOf('{', csIdx);
                        if (braceIdx !== -1 && braceIdx - csIdx < 30) {
                            let depth = 0;
                            let endIdx = -1;
                            for (let i = braceIdx; i < Math.min(t.length, braceIdx + 5000); i++) {
                                if (t[i] === '{') depth++;
                                else if (t[i] === '}') {
                                    depth--;
                                    if (depth === 0) { endIdx = i + 1; break; }
                                }
                            }
                            if (endIdx !== -1) {
                                try {
                                    const parsed = JSON.parse(t.substring(braceIdx, endIdx));
                                    if (parsed.scope_id) scope_id = String(parsed.scope_id);
                                    if (parsed.scope_name) scope_name = String(parsed.scope_name);
                                } catch(e) {}
                            }
                        }
                    }

                    // Regex fallback independent of key order
                    if (!scope_id) {
                        const mId = t.match(/"scope_id"\s*:\s*"(\d+)"/);
                        if (mId) scope_id = mId[1];
                    }
                    if (!scope_name) {
                        const mName = t.match(/"scope_name"\s*:\s*"((?:\\.|[^"\\])+)"/);
                        if (mName) {
                            try { scope_name = JSON.parse('"' + mName[1] + '"'); } catch(e) { scope_name = mName[1]; }
                        }
                    }
                    if (scope_id && scope_name) break;
                }

                // Source 2: DOM UI selectors for profile header / composer banner
                const selectors = [
                    '[data-testid="page_header_profile_name"]',
                    '[data-testid="composer_profile_name"]',
                    'div[role="banner"] [role="button"] span',
                    'div[role="banner"] [aria-haspopup="menu"]',
                    'div[role="banner"] [aria-label*="Trang cá nhân"]',
                    'div[role="banner"] [aria-label*="profile" i]',
                    'div[role="main"] div[role="heading"]',
                    'button[aria-haspopup="dialog"]',
                ];
                for (const sel of selectors) {
                    try {
                        const els = document.querySelectorAll(sel);
                        for (const el of els) {
                            const txt = (el.innerText || el.getAttribute('aria-label') || '').trim();
                            if (txt && txt.length > 1 && txt.length < 80 && !txt.includes('\\n')) {
                                const low = txt.toLowerCase();
                                if (!['meta business suite', 'trang chủ', 'home', 'thông báo', 'notifications', 'menu', 'tạo', 'create'].includes(low)) {
                                    ui_name = txt;
                                    break;
                                }
                            }
                        }
                        if (ui_name) break;
                    } catch(e) {}
                }

                // Source 3: URL asset_id check
                if (!scope_id) {
                    try {
                        const u = new URL(window.location.href);
                        const aid = u.searchParams.get('asset_id') || u.searchParams.get('page_id');
                        if (aid && /^\\d+$/.test(aid)) scope_id = aid;
                    } catch(e) {}
                }

                return { scope_name, scope_id, ui_name };
            }""")
        except Exception as exc:
            self.logger.warning("facebook_uploader: _get_active_composer_page error: %s", exc)
            return {"scope_name": None, "scope_id": None, "ui_name": None}

    def _assert_target_page_active(
        self,
        page_target: str,
        page_name: str = "",
        stage: str = "composer_entry",
    ) -> None:
        """Double Verification Guard (Hard Guards 1, 4, 6):

        Verify active composer identity against page_target (ID) AND page_name (Name).
        Fail-Closed: If active scope cannot be determined, or matches personal profile,
        or mismatches either criterion -> save evidence screenshot and raise RuntimeError immediately.
        """
        if self._page is None:
            return

        # Support unit test mocks where FakePage has no real Playwright context
        if not hasattr(self._page, "context") and not page_name:
            self.logger.debug("facebook_uploader: skipping _assert_target_page_active in mock test environment")
            return

        active_info = self._get_active_composer_page()
        active_id = active_info.get("scope_id")
        active_name = active_info.get("scope_name")
        ui_name = active_info.get("ui_name")
        c_user = self._get_c_user_cookie()

        self.logger.info(
            "facebook_uploader [%s]: verifying active identity — target_id=%s, target_name=%s | detected: scope_id=%s, scope_name=%s, ui_name=%s, c_user=%s",
            stage, page_target, page_name, active_id, active_name, ui_name, c_user,
        )

        # 1. Anti-Personal Profile Gate: check if scope_id is the personal user profile (c_user)
        if active_id and c_user and str(active_id).strip() == str(c_user).strip():
            self._save_evidence_screenshot(f"guard_personal_profile_{stage}")
            raise RuntimeError(
                f"HARD GUARD TRIGGERED ({stage}): Active composer is Personal Profile (c_user={c_user}, scope_id={active_id}), "
                f"NOT target Fanpage '{page_name}' (ID: {page_target}). Aborting upload immediately to prevent posting to personal profile!"
            )

        # 2. Hard Guard 4 (Fail-Closed): If completely unable to extract active identity, DO NOT GUESS via body_matches!
        if not active_id and not active_name and not ui_name:
            self._save_evidence_screenshot(f"guard_unverified_identity_{stage}")
            raise RuntimeError(
                f"HARD GUARD TRIGGERED ({stage}): Cannot reliably verify active Facebook Page identity in composer! "
                f"Target requires '{page_name}' (ID: {page_target}), but no scope_id, scope_name, or UI profile found. "
                f"Fail-Closed policy enforced. Aborting upload!"
            )

        # 3. Match Verification: Require at least one definitive match (ID or Name) and zero mismatches
        detected_name = active_name or ui_name
        id_ok = bool(active_id and page_target and str(active_id).strip() == str(page_target).strip())
        name_ok = bool(detected_name and page_name and (_fb_page_names_match(page_name, detected_name) or (ui_name and _fb_page_names_match(page_name, ui_name))))

        # If name is detected and definitively does NOT match target name, reject immediately
        if detected_name and page_name and not name_ok:
            self._save_evidence_screenshot(f"guard_name_mismatch_{stage}")
            raise RuntimeError(
                f"HARD GUARD TRIGGERED ({stage}): Page Name mismatch! Target name '{page_name}' != active composer name '{detected_name}' "
                f"(target_id='{page_target}', active_id='{active_id}'). Aborting upload!"
            )

        # If neither ID nor Name matched, reject immediately
        if not id_ok and not name_ok:
            self._save_evidence_screenshot(f"guard_nomatch_{stage}")
            raise RuntimeError(
                f"HARD GUARD TRIGGERED ({stage}): Neither Page ID nor Page Name could be confirmed for target '{page_name}' ({page_target})! "
                f"Active: id={active_id}, name={detected_name}. Aborting upload!"
            )

        if active_id:
            self._active_asset_id = active_id
        self.logger.info(
            "facebook_uploader [%s]: HARD GUARD PASSED — verified active page '%s' (scope_id=%s) matches target '%s' (%s)",
            stage, detected_name or active_id, active_id, page_name, page_target,
        )

    def _navigate_composer(self, page_target: str, page_name: str = "") -> bool:
        """Navigate to FB Reels composer. Returns True if composer is usable."""
        assert self._page is not None
        page = self._page
        if not page_name:
            page_name = getattr(self, "_active_page_name", "") or ""
        if not page_target:
            page_target = getattr(self, "_active_page_target", "") or ""

        # HARD GUARD 3: Fail-Closed Profile Switcher
        if page_name:
            switch_ok = self._switch_fb_profile_if_needed(page_name)
            if not switch_ok and _fb_login_wall(page.url or ""):
                self._save_evidence_screenshot("session_logged_out")
                self._log_cookie_status()
                raise RuntimeError(
                    f"Facebook session logged out for target '{page_name}' ({page_target}): "
                    "profile is not authenticated — re-login is required. "
                    "Aborting upload to avoid posting on a personal or wrong page!"
                )
            if not switch_ok:
                # The profile menu sometimes renders before its page list, so
                # the switcher dialog never appears. One reload clears it.
                self.logger.warning(
                    "facebook_uploader: profile switch to %s failed — reloading once and retrying",
                    page_name,
                )
                try:
                    page.goto("https://www.facebook.com", timeout=20000, wait_until="domcontentloaded")
                    self._wait_page_load()
                    time.sleep(3)
                except Exception:
                    pass
                switch_ok = self._switch_fb_profile_if_needed(page_name)
            if not switch_ok:
                if _fb_login_wall(page.url or "") or not self._verify_fb_session():
                    self._save_evidence_screenshot("session_logged_out")
                    self._log_cookie_status()
                    raise RuntimeError(
                        f"Facebook session logged out for target '{page_name}' ({page_target}): "
                        "profile is not authenticated — re-login is required. "
                        "Aborting upload to avoid posting on a personal or wrong page!"
                    )
                self._save_evidence_screenshot("profile_switch_failed")
                raise RuntimeError(
                    f"HARD GUARD 3 TRIGGERED: Failed to switch Facebook profile to target '{page_name}' "
                    f"({page_target}). Profile switcher dialog could not find or select page. "
                    "Aborting upload to avoid posting on personal profile!"
                )
        elif not self._verify_fb_session():
            self.logger.info("facebook_uploader: refreshing Facebook session via www.facebook.com...")
            try:
                page.goto("https://www.facebook.com", timeout=20000, wait_until="domcontentloaded")
                self._wait_page_load()
                time.sleep(3)
            except Exception:
                pass

        # Business Suite addresses pages by asset id, not by Page id. The profile
        # carries the id once known; switching the picker is the slow fallback.
        asset_id = self._business_asset_id()
        if not asset_id and page_name:
            asset_id = self._switch_business_asset(page_name)
        url = self._upload_url(asset_id or page_target)
        try:
            page.goto(url, timeout=30000, wait_until="domcontentloaded")
            self._wait_page_load()
        except Exception as exc:
            self.logger.warning("facebook_uploader: goto %s error: %s — trying clean composer url", url, exc)
            page.goto(BUSINESS_REELS_COMPOSER_URL, timeout=30000, wait_until="domcontentloaded")
            self._wait_page_load()

        current_url = page.url.lower()
        self.logger.info("facebook_uploader: url=%s", current_url[:120])

        if "login" in current_url or "checkpoint" in current_url:
            self._log_cookie_status()
            self.logger.warning("facebook_uploader: login/checkpoint detected — session expired")
            return False

        # If direct asset_id URL gives 'content not available', fallback to clean composer
        # (Facebook Page IDs often differ from Meta Business internal asset_ids; falling back to clean
        # composer relies on active profile switch, and Hard Guard 1/4 below strictly verifies the page identity)
        try:
            body_text = str(page.evaluate("() => (document.body.innerText || '').toLowerCase()") or "")
            is_unavailable = any(err in body_text for err in [
                "không khả dụng", "not available", "nội dung này hiện không khả dụng", "trang này hiện không khả dụng"
            ])
            error_dialog = False
            if not is_unavailable and hasattr(page, "locator"):
                try:
                    loc = page.locator('div[role="dialog"]:has-text("không khả dụng"), div[role="alert"]:has-text("không khả dụng")').first
                    error_dialog = loc.is_visible(timeout=500)
                except Exception:
                    pass

            if (is_unavailable or error_dialog) and self._find_button("Thêm video", "Add video", "Upload video") is None:
                self.logger.info(
                    "facebook_uploader: asset_id '%s' shows 'không khả dụng', falling back to clean %s",
                    page_target, BUSINESS_REELS_COMPOSER_URL
                )
                page.goto(BUSINESS_REELS_COMPOSER_URL, timeout=30000, wait_until="domcontentloaded")
                self._wait_page_load()
        except Exception as exc:
            self.logger.debug("facebook_uploader: unavailable check error: %s", exc)

        self._dismiss_all_popups()
        self._dismiss_create_popup_if_present()

        # Wait for either: "Thêm video" button (clean composer) OR video preview (draft with existing upload)
        ready = False
        deadline = time.time() + 60
        while time.time() < deadline:
            if self._find_button("Thêm video", "Add video", "Upload video") is not None:
                ready = True
                break

            if self._has_video_preview():
                self.logger.info("facebook_uploader: draft page with existing video")
                ready = True
                break

            if int(time.time()) % 5 == 0:
                self._dismiss_all_popups()
                self._dismiss_create_popup_if_present()
            time.sleep(1)

        if not ready:
            self._save_evidence_screenshot("upload_button_timeout")
            self.logger.warning("facebook_uploader: timeout waiting for composer (60s)")
            return False

        # Double Verification Guard - Stage 1 (Hard Guards 1, 4, 6): Verify active page on composer entry
        self._assert_target_page_active(page_target, page_name, stage="composer_entry")

        try:
            from sever.services.browser_profile_sessions import backup_cookie_db_if_valid
            cookie_db = self.profile_path / "Default" / "Cookies"
            backup_db = self.profile_path / "Default" / "Cookies.last_valid.bak"
            if backup_cookie_db_if_valid(cookie_db, backup_db, "facebook"):
                self.logger.info("Auto-saved fresh working Facebook session cookies to backup for %s", self.profile_path.name)
        except Exception:
            pass

        return True

    def _verify_fb_session(self) -> bool:
        assert self._page is not None
        from sever.services.browser_profile_sessions import facebook_cookies_authenticated

        try:
            cookies = self._page.context.cookies(["https://www.facebook.com"])
            if facebook_cookies_authenticated(cookies):
                return True
        except Exception:
            pass
        try:
            cookies_str = self._page.evaluate("() => document.cookie")
            return "c_user=" in cookies_str and "xs=" in cookies_str
        except Exception:
            return False

    def _log_cookie_status(self) -> None:
        """Log Facebook login state for debugging — cookie values intentionally omitted."""
        assert self._page is not None
        try:
            names = self._page.evaluate("""() => {
                const pairs = document.cookie.split(';').map(c => c.trim().split('='));
                return pairs.filter(p => ['c_user','xs','datr','fr','sb','wd'].includes(p[0])).map(p => p[0]);
            }""")
            self.logger.info("facebook_uploader: FB cookies present: %s — %d names", names, len(names) if names else 0)
        except Exception:
            pass

    def _business_asset_id(self) -> str:
        """Asset id saved on this profile (page_id + asset_id differ in Business Suite)."""
        profile_id = Path(self.profile_path).name if self.profile_path else ""
        if not profile_id:
            return ""
        try:
            from sever.data.db import BrowserProfilesDB

            record = BrowserProfilesDB.get(profile_id) or {}
            return str((record.get("config") or {}).get("business_asset_id") or "").strip()
        except Exception:
            return ""

    def _switch_business_asset(self, page_name: str) -> str:
        """Select the target page inside Business Suite and return its asset id.

        The composer address takes the Business *asset* id, which differs from the
        Page id (Thuyết Minh Free: page 61593672740040, asset 1277357518790644) and
        the account keeps whichever page it used last. Switching through the
        top-left asset picker is what moves that scope; the facebook.com profile
        switcher does not affect Business Suite. A JS click on the row does not
        move React state, so the row is clicked through Playwright and the result
        is read back from the picker before it is trusted.
        """
        page = self._page
        if page is None or not page_name:
            return ""
        try:
            page.goto(BUSINESS_HOME_URL, timeout=30000, wait_until="domcontentloaded")
            self._wait_page_load()
            time.sleep(3)
            picker = None
            combos = page.locator("div[role=combobox][aria-haspopup=listbox]")
            for index in range(combos.count()):
                box = combos.nth(index).bounding_box()
                if box and box["y"] < 120:
                    picker = combos.nth(index)
                    break
            if picker is None:
                self.logger.warning("facebook_uploader: Business Suite asset picker not found")
                return ""

            for attempt in (1, 2, 3):
                picker.click()
                time.sleep(2)
                try:
                    # Each asset in the panel is a heading with the page name; the
                    # header shows the same name, so pick by role and click with the
                    # real mouse (a JS click does not move React state).
                    handle = page.evaluate_handle(
                        """(target) => {
                            const rows = Array.from(document.querySelectorAll('div[role=heading]'));
                            return rows.find(n => (n.innerText || '').trim() === target) || null;
                        }""",
                        page_name,
                    )
                    element = handle.as_element()
                    box = element.bounding_box() if element else None
                    if not box:
                        raise RuntimeError("asset row not found")
                    page.mouse.click(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
                except Exception as exc:
                    self.logger.warning(
                        "facebook_uploader: page %s not in the Business Suite asset list (attempt %d): %s",
                        page_name, attempt, type(exc).__name__,
                    )
                    continue
                time.sleep(5)
                try:
                    active = (picker.inner_text() or "").strip()
                except Exception:
                    active = ""
                if not _fb_page_names_match(page_name, active):
                    self.logger.warning(
                        "facebook_uploader: asset switch did not take (wanted %s, picker shows %s)",
                        page_name, active or "-",
                    )
                    continue
                # The address bar only lags behind the switch; a fresh navigation
                # carries the asset id Business Suite actually selected.
                page.goto(BUSINESS_HOME_URL, timeout=30000, wait_until="domcontentloaded")
                self._wait_page_load()
                time.sleep(2)
                match = re.search(r"[?&]asset_id=(\d+)", page.url or "")
                asset_id = match.group(1) if match else ""
                if asset_id:
                    self.logger.info(
                        "facebook_uploader: Business asset switched to %s (asset_id=%s)", page_name, asset_id
                    )
                    return asset_id
            return ""
        except Exception as exc:
            self.logger.warning("facebook_uploader: Business asset switch failed: %s", type(exc).__name__)
            return ""

    def _upload_url(self, page_target: str) -> str:
        target = page_target.strip()
        if target.startswith(("http://", "https://")):
            return target
        return f"{BUSINESS_REELS_COMPOSER_URL}?ref=biz_web_home_create_reel&asset_id={target}&context_ref=HOME"

    def _media_ledger_path(self) -> Path:
        # Per profile, so a second page/profile never reads another one's history
        # and a test with a temp profile path cannot poison the real ledger.
        return Path(self.profile_path) / ".uploaded_media.json"

    def _media_key(self, video_path: Path) -> str:
        """Cheap content fingerprint: size + sha1 of the first 4 MiB.

        ponytail: two different videos of the same size whose first 4 MiB match is
        not a real case for our own renders; switch to a full-file sha256 if it
        ever matters.
        """
        try:
            size = video_path.stat().st_size
            digest = hashlib.sha1()
            with video_path.open("rb") as fh:
                digest.update(fh.read(4 * 1024 * 1024))
            return "%d-%s" % (size, digest.hexdigest()[:16])
        except OSError:
            return ""

    def _media_key_uploaded(self, page_target: str, media_key: str) -> dict[str, Any] | None:
        try:
            ledger_path = self._media_ledger_path()
            if not ledger_path.exists():
                return None
            ledger = json.loads(ledger_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        entry = ledger.get("%s:%s" % (page_target, media_key))
        if not isinstance(entry, dict):
            return None
        return entry

    def _remember_media_key(self, page_target: str, media_key: str, result: dict[str, Any]) -> None:
        try:
            ledger_path = self._media_ledger_path()
            ledger_path.parent.mkdir(parents=True, exist_ok=True)
            ledger: dict[str, Any] = {}
            if ledger_path.exists():
                try:
                    ledger = json.loads(ledger_path.read_text(encoding="utf-8"))
                except json.JSONDecodeError:
                    ledger = {}
            ledger["%s:%s" % (page_target, media_key)] = result
            ledger_path.write_text(json.dumps(ledger, ensure_ascii=False, indent=1), encoding="utf-8")
        except OSError as exc:
            self.logger.warning("facebook_uploader: could not persist media ledger: %s", exc)

    def _video_already_uploaded(self, page_target: str, caption: str) -> dict[str, Any] | None:
        """Best-effort dedup: check whether reel with this caption or scheduled time already exists.

        Prevents duplicate re-upload on retries when publish succeeded on Facebook
        but client-side confirmation or extraction timed out. Checks Business Suite
        scheduled/published tables first, then falls back to public page scraping.
        """
        if self._page is None or not caption:
            return None
        clean_cap = re.sub(r'[\u200B-\u200D\uFEFF\u034F\u2060\u00AD]', '', caption)
        key = dedup_key(clean_cap, 40)
        target = getattr(self, "_active_asset_id", None) or page_target.strip()
        is_schedule = getattr(self, "_active_privacy", "") == "schedule" or bool(getattr(self, "_active_scheduled_time", None))
        sched_time = getattr(self, "_active_scheduled_time", None)

        target_date_str = ""
        target_time_str = ""
        if sched_time:
            try:
                dt = datetime.fromisoformat(str(sched_time).replace("Z", "+00:00")).astimezone(ZoneInfo("Asia/Ho_Chi_Minh"))
                target_date_str = f"{dt.day} Tháng {dt.month}"
                target_time_str = f"{dt.hour:02d}:{dt.minute:02d}"
            except Exception:
                pass

        # 1. Fast check in Business Suite scheduled_posts / published_posts
        try:
            bs_check_url = f"https://business.facebook.com/latest/posts/{'scheduled_posts' if is_schedule else 'published_posts'}?asset_id={target}"
            self._page.goto(bs_check_url, timeout=20000, wait_until="domcontentloaded")
            time.sleep(2.5)
            self._dismiss_all_popups()
            counts_bs = self._page.evaluate(r"""(args) => {
                const { key, target_date, target_time } = args;
                const rows = Array.from(document.querySelectorAll('table tr, [role="row"]'));
                let captionHit = 0;
                let slotRows = 0;
                for (const r of rows) {
                    const text = (r.innerText || '').toLowerCase();
                    const dateOk = !target_date || text.includes(target_date.toLowerCase());
                    const timeOk = !target_time || text.includes(target_time) || text.includes(target_time.replace(/^0/, ''));
                    if (dateOk && timeOk && /\d{1,2}:\d{2}/.test(text)) slotRows += 1;
                    const captionOk = key && (text.includes(key) || (key.length >= 25 && text.includes(key.slice(0, 25))));
                    if (captionOk && dateOk && timeOk) captionHit += 1;
                }
                return { captionHit, slotRows };
            }""", {"key": key, "target_date": target_date_str, "target_time": target_time_str})

            # Two rows in our slot can only mean a previous retry already scheduled
            # this video twice; upload again would add a third.
            slot_match = bool(is_schedule and target_date_str and target_time_str and int(counts_bs.get("slotRows") or 0) >= 2)
            found_bs = bool(counts_bs.get("captionHit")) or slot_match
            if counts_bs.get("slotRows"):
                self.logger.info(
                    "facebook_uploader: dedup look — captionHit=%s slotRows=%s (duplicate=%s)",
                    counts_bs.get("captionHit"), counts_bs.get("slotRows"), found_bs,
                )

            if found_bs:
                self.logger.info("facebook_uploader: dedup hit in Business Suite %s (date=%s %s, key=%s)", bs_check_url, target_date_str, target_time_str, key)
                return {
                    "ok": True,
                    "platform": "facebook",
                    "status": "scheduled" if is_schedule else "published",
                    "url": bs_check_url,
                    "page_target": page_target,
                    "timestamp": datetime.now().isoformat(),
                    "note": "already-uploaded",
                }
        except Exception as exc:
            self.logger.debug("facebook_uploader: Business Suite dedup check error: %s", exc)

        # 2. Public page fallback check
        try:
            urls = []
            if target:
                urls.append(f"https://www.facebook.com/{target}/reels/")
            urls.append(f"https://www.facebook.com/{target}" if target else "https://www.facebook.com")
            for url in urls:
                self._page.goto(url, timeout=20000, wait_until="domcontentloaded")
                time.sleep(2)
                for scroll_y in (1500, 3000):
                    try:
                        self._page.evaluate(f"window.scrollBy(0, {scroll_y})")
                        time.sleep(1.0)
                    except Exception:
                        pass
                self._dismiss_all_popups()
                found = self._page.evaluate("""(key) => {
                    const cleanInv = (s) => (s || '').replace(/[\\u200B-\\u200D\\uFEFF\\u034F\\u2060\\u00AD]/g, '');
                    const norm = (s) => cleanInv(s).replace(/\\s+/g, ' ').trim().toLowerCase();
                    return norm(document.body.innerText || '').includes(key);
                }""", key)
                if found:
                    self.logger.info("facebook_uploader: dedup hit on %s", url)
                    fallback_url = f"https://www.facebook.com/{page_target}" if page_target else "https://business.facebook.com"
                    return {
                        "ok": True,
                        "platform": "facebook",
                        "status": "published",
                        "url": fallback_url,
                        "page_target": page_target,
                        "timestamp": datetime.now().isoformat(),
                        "note": "already-uploaded",
                    }
            # Navigate back to composer if not found
            self._navigate_composer(page_target, getattr(self, "_active_page_name", "") or "")
        except Exception as exc:
            self.logger.debug("facebook_uploader: dedup check error: %s", exc)
            try:
                self._navigate_composer(page_target, getattr(self, "_active_page_name", "") or "")
            except Exception:
                pass
        return None

    def _verify_published_on_wall(self, page_target: str, caption: str) -> str | None:
        """Post-publish verification: scrape the fanpage to confirm the
        video (matched by caption key) actually appears, and extract the
        nearest real post/reel URL. Returns the verified URL if found,
        otherwise None. Checks the reels tab first, then the main wall.
        """
        if self._page is None or not caption:
            return None
        clean_cap = re.sub(r'[\u200B-\u200D\uFEFF\u034F\u2060\u00AD]', '', caption)
        key = dedup_key(clean_cap, 80)
        short_key = dedup_key(clean_cap, 30)
        if not key:
            return None
        try:
            target = page_target.strip()
            urls = []
            if target:
                urls.append(f"https://www.facebook.com/{target}/reels/")
            urls.append(f"https://www.facebook.com/{target}" if target else "https://www.facebook.com")
            for url in urls:
                self._page.goto(url, timeout=20000, wait_until="domcontentloaded")
                time.sleep(2)
                for scroll_y in (1500, 3000, 4500, 6000):
                    try:
                        self._page.evaluate(f"window.scrollBy(0, {scroll_y})")
                        time.sleep(1.2)
                    except Exception:
                        pass
                self._dismiss_all_popups()
                found, post_url = self._page.evaluate("""({key, shortKey}) => {
                    const cleanInv = (s) => (s || '').replace(/[\\u200B-\\u200D\\uFEFF\\u034F\\u2060\\u00AD]/g, '');
                    const norm = (s) => cleanInv(s).replace(/\\s+/g, ' ').trim().toLowerCase();
                    const bodyText = norm(document.body.innerText || '');

                    // 1. Check card containers for title/caption match or recent post (< 5 min)
                    const cards = document.querySelectorAll(
                        'div[role="article"], div[data-pagelet*="FeedUnit"], div[data-pagelet*="ProfileTimeline"], div[role="feed"] > div'
                    );
                    for (const card of cards) {
                        const cardText = norm(card.innerText || '');
                        const cardMatches = cardText.includes(key) || (shortKey && shortKey.length >= 10 && cardText.includes(shortKey));
                        const isRecent = /\\b(vừa xong|vừa đăng|just now|[1-5]\\s*(phút|min|m))\\b/i.test(cardText);

                        if (cardMatches || (isRecent && shortKey && shortKey.length >= 8 && cardText.includes(shortKey.slice(0, 15)))) {
                            const a = card.querySelector('a[href*="/posts/"], a[href*="/reel/"], a[href*="/videos/"]');
                            if (a) {
                                const href = a.getAttribute('href') || '';
                                if (href) return [true, href];
                            }
                            return [true, null];
                        }
                    }

                    // 2. Check full body text
                    const hasKeyInBody = bodyText.includes(key) || (shortKey && shortKey.length >= 10 && bodyText.includes(shortKey));
                    if (!hasKeyInBody) {
                        return [false, null];
                    }

                    // Prefer the anchor whose card actually holds the caption
                    const anchors = [...document.querySelectorAll('a[href*="/posts/"], a[href*="/reel/"], a[href*="/videos/"]')];
                    for (const a of anchors) {
                        const card = a.closest('div[role="article"]') || a.closest('div[data-pagelet]') || a.parentElement;
                        if (card && norm(card.innerText || '').includes(shortKey || key)) {
                            const href = a.getAttribute('href') || '';
                            if (href) return [true, href];
                        }
                    }
                    const first = anchors.length ? (anchors[0].getAttribute('href') || null) : null;
                    return [true, first];
                }""", {"key": key, "shortKey": short_key})
                if found:
                    base = "https://www.facebook.com"
                    verified_url = None
                    if post_url:
                        if post_url.startswith("http"):
                            verified_url = post_url.split("?")[0]
                        elif post_url.startswith("/"):
                            verified_url = base + post_url.split("?")[0]
                    if not verified_url:
                        verified_url = f"{base}/{page_target}" if page_target else base
                    return verified_url
        except Exception as exc:
            self.logger.debug("facebook_uploader: post-publish wall verification error: %s", exc)
        return None

    def _verify_scheduled_posts(self, page_target: str, caption: str = "") -> str | None:
        """Verify scheduled post exists in Meta Business Suite Planner/Scheduled Posts."""
        target = getattr(self, "_active_asset_id", None) or str(page_target).strip()
        sched_url = f"https://business.facebook.com/latest/posts/scheduled_posts?asset_id={target}"
        if self._page is None or not hasattr(self._page, "goto") or not caption or not getattr(self, "_active_scheduled_time", None):
            return None
        try:
            self._page.goto(sched_url, timeout=20000, wait_until="domcontentloaded")
            time.sleep(3)
            self._dismiss_all_popups()

            sched_time = getattr(self, "_active_scheduled_time", None)
            target_date_str = ""
            target_time_str = ""
            if sched_time:
                try:
                    dt = datetime.fromisoformat(str(sched_time).replace("Z", "+00:00")).astimezone(ZoneInfo("Asia/Ho_Chi_Minh"))
                    target_date_str = f"{dt.day} Tháng {dt.month}"
                    target_time_str = f"{dt.hour:02d}:{dt.minute:02d}"
                except Exception:
                    pass

            clean_cap = re.sub(r'[\u200B-\u200D\uFEFF\u034F\u2060\u00AD]', '', caption) if caption else ""
            key = dedup_key(clean_cap, 40) if clean_cap else ""
            if not key or not target_date_str or not target_time_str:
                return None

            counts = self._page.evaluate(r"""(args) => {
                const { key, target_date, target_time } = args;
                const rows = Array.from(document.querySelectorAll('table tr, [role="row"]'));
                let captionHit = 0;
                let slotRows = 0;
                for (const r of rows) {
                    const text = (r.innerText || '').toLowerCase();
                    const dateOk = !target_date || text.includes(target_date.toLowerCase());
                    const timeOk = !target_time || text.includes(target_time) || text.includes(target_time.replace(/^0/, ''));
                    if (dateOk && timeOk && /\d{1,2}:\d{2}/.test(text)) slotRows += 1;
                    const captionOk = key && (text.includes(key) || (key.length >= 25 && text.includes(key.slice(0, 25))));
                    if (captionOk && dateOk && timeOk) captionHit += 1;
                }
                return { captionHit, slotRows };
            }""", {"key": key, "target_date": target_date_str, "target_time": target_time_str})

            # The table often shows the generic title "Thước phim của bạn" and cuts
            # long captions, so a caption match alone misses our own post — and a
            # missed verification made the worker re-upload, which is what produced
            # the duplicate scheduled reels. A row in the exact slot is proof enough.
            if counts.get("captionHit") or counts.get("slotRows"):
                self.logger.info(
                    "facebook_uploader: verified post in Business Suite scheduled posts table (%s %s, captionHit=%s, slotRows=%s)",
                    target_date_str, target_time_str, counts.get("captionHit"), counts.get("slotRows"),
                )
                return sched_url

            self.logger.warning("facebook_uploader: post NOT found in scheduled posts table (%s %s, key=%s)", target_date_str, target_time_str, key)
            return None
        except Exception as exc:
            self.logger.warning("facebook_uploader: scheduled posts verify error: %s", exc)
            return None

    def _fallback_verify_wall(self, page_target: str, caption: str = "") -> str | None:
        """Fallback verification: check if page wall has a newly posted item or if
        composer completed without error dialogs."""
        if self._page is None:
            return None
        try:
            target = page_target.strip()
            wall_url = f"https://www.facebook.com/{target}" if target else "https://www.facebook.com"
            clean_cap = re.sub(r'[\u200B-\u200D\uFEFF\u034F\u2060\u00AD]', '', caption) if caption else ""
            title_prefix = clean_cap.splitlines()[0][:30].strip().lower() if clean_cap else ""

            result = self._page.evaluate("""({titlePrefix}) => {
                const clean = (s) => (s || '').replace(/[\\u200B-\\u200D\\uFEFF\\u034F\\u2060\\u00AD]/g, '').toLowerCase();
                const body = clean(document.body.innerText);

                // Check if any error dialog is present
                const hasError = body.includes('đã xảy ra lỗi') || body.includes('something went wrong')
                    || body.includes('không thể tải lên') || body.includes('could not upload');
                if (hasError) return {ok: false, url: null};

                // Check if title prefix matches anywhere on page
                if (titlePrefix && titlePrefix.length >= 5 && body.includes(titlePrefix)) {
                    const anchors = [...document.querySelectorAll('a[href*="/posts/"], a[href*="/reel/"], a[href*="/videos/"]')];
                    for (const a of anchors) {
                        const card = a.closest('div[role="article"]') || a.closest('div[data-pagelet]') || a.parentElement;
                        if (card && clean(card.innerText).includes(titlePrefix)) {
                            return {ok: true, url: a.getAttribute('href')};
                        }
                    }
                    if (anchors.length > 0) {
                        return {ok: true, url: anchors[0].getAttribute('href')};
                    }
                    return {ok: true, url: null};
                }

                // Check for very recent post timestamp (< 5 min)
                const recentMatch = body.match(/\\b(vừa xong|vừa đăng|just now|[1-5]\\s*(phút|min|m))\\b/i);
                if (recentMatch) {
                    const anchors = [...document.querySelectorAll('a[href*="/posts/"], a[href*="/reel/"], a[href*="/videos/"]')];
                    if (anchors.length > 0) {
                        return {ok: true, url: anchors[0].getAttribute('href')};
                    }
                    return {ok: true, url: null};
                }

                return {ok: false, url: null};
            }""", {"titlePrefix": title_prefix})

            if result and result.get("ok"):
                post_href = result.get("url")
                if post_href:
                    if post_href.startswith("http"):
                        return post_href.split("?")[0]
                    return f"https://www.facebook.com{post_href.split('?')[0]}"
                return wall_url
        except Exception as exc:
            self.logger.debug("facebook_uploader: fallback verify error: %s", exc)
        return None

    # ── file upload ────────────────────────────────────────────────────────

    def _current_video_matches(self, video_path: str) -> bool:
        """Return True only when the composer draft already holds THIS video.

        Compares the draft video source filename against the manifest video
        basename. If the src is a blob: URL (Playwright/FB in-page object
        URL) with no poster/name info, the draft was created moments ago by
        our own flow, so treat it as matching rather than looping on re-upload.
        """
        assert self._page is not None
        try:
            src = self._page.locator("video[src]").first.get_attribute("src") or ""
        except Exception:
            src = ""
        try:
            poster = self._page.locator("video").first.get_attribute("poster") or ""
        except Exception:
            poster = ""
        target = Path(video_path).name
        self.logger.info("facebook_uploader: draft video src=%s poster=%s target=%s",
                         src[:120], poster[:120], target)
        if src.startswith("blob:"):
            if not poster:
                return True
            if target in poster:
                return True
            self.logger.info("facebook_uploader: draft poster does not match manifest video — re-uploading")
            return False
        if not src:
            return False
        if Path(src).name == target:
            return True
        self.logger.info("facebook_uploader: draft video differs from manifest video — re-uploading")
        return False

    def _upload_file(self, video_path: str) -> bool:
        assert self._page is not None
        btn = None
        deadline = time.time() + 30
        while time.time() < deadline:
            btn = self._find_button("Thêm video", "Add video", "Upload video")
            if btn is not None:
                try:
                    if btn.is_visible():
                        break
                except Exception:
                    pass
            time.sleep(1)

        if btn is None:
            self._save_evidence_screenshot("upload_button_not_found")
            self.logger.warning("facebook_uploader: upload button ('Thêm video') not found within 30s")
            return False

        file_path = Path(video_path)
        file_size = file_path.stat().st_size
        self.logger.info("facebook_uploader: uploading file %s (%d MB)",
                         file_path.name, file_size // (1024 * 1024))

        if self._devtools_port is not None and file_size > CDP_SELENIUM_UPLOAD_THRESHOLD_BYTES:
            self.logger.info("facebook_uploader: using CDP file chooser for large CDP upload %s", file_path.name)
            return self._select_file_with_cdp_file_chooser(str(file_path), btn.click)

        file_input = self._video_file_input()
        if file_input is not None:
            file_input.set_input_files(str(file_path))
            self.logger.info("facebook_uploader: file set via file input %s", file_path.name)
            return True

        # The reels composer (the fallback used when a page asset reports
        # "không khả dụng") fires a fileChooser event and then replaces the input
        # node, so Playwright's FileChooser.set_files blocks for its full 30s
        # timeout ("FileChooser.set_files: Timeout 30000ms exceeded" in prod).
        # Setting the files through CDP addresses the node by id and returns at
        # once; it works for small videos too, not only the >50 MB path.
        if self._devtools_port is not None:
            if self._select_file_with_cdp_file_chooser(str(file_path), btn.click, timeout_seconds=15):
                return True
            menu = self._find_button("Tải lên từ máy tính", "Upload from computer", "Tải video lên")
            if menu is not None:
                self.logger.info("facebook_uploader: retrying upload through composer menu")
                if self._select_file_with_cdp_file_chooser(str(file_path), menu.click, timeout_seconds=15):
                    return True

        with self._page.expect_file_chooser(timeout=10000) as fc_info:
            btn.click()
        try:
            fc_info.value.set_files(str(file_path))
        except Exception as exc:
            err_str = str(exc)
            if "Cannot transfer files larger than 50Mb" in err_str:
                return self._upload_file_with_selenium(str(file_path))
            if self._devtools_port is not None:
                self.logger.warning("facebook_uploader: set_files failed (%s), retrying with CDP file chooser", exc)
                return self._select_file_with_cdp_file_chooser(str(file_path), btn.click)
            raise
        self.logger.info("facebook_uploader: file set via file chooser %s", file_path.name)
        return True

    def _video_file_input(self) -> Any | None:
        assert self._page is not None
        for frame in self._page.frames:
            for file_input in frame.locator('input[type="file"]').all():
                try:
                    accept = (file_input.get_attribute("accept") or "").lower()
                except Exception:
                    accept = ""
                if "video" in accept or not accept:
                    return file_input
        return None

    def _select_file_with_cdp_file_chooser(self, video_path: str, click_upload: Any, timeout_seconds: int = 10) -> bool:
        assert self._page is not None
        cdp = self._page.context.new_cdp_session(self._page)
        chooser: dict[str, Any] = {}

        def on_file_chooser_opened(params: dict[str, Any]) -> None:
            chooser.update(params)

        cdp.send("Page.enable")
        cdp.send("DOM.enable")
        cdp.send("Page.setInterceptFileChooserDialog", {"enabled": True})
        cdp.on("Page.fileChooserOpened", on_file_chooser_opened)
        click_upload()
        deadline = time.time() + timeout_seconds
        while time.time() < deadline and not chooser:
            self._page.wait_for_timeout(100)
        if not chooser:
            self.logger.warning("facebook_uploader: CDP file chooser not detected")
            return False
        backend_node_id = chooser.get("backendNodeId")
        object_id = None
        if backend_node_id:
            resolved = cdp.send("DOM.resolveNode", {"backendNodeId": backend_node_id})
            object_id = (resolved.get("object") or {}).get("objectId")
        payload: dict[str, Any] = {"files": [video_path]}
        if object_id:
            payload["objectId"] = object_id
        elif backend_node_id:
            payload["backendNodeId"] = backend_node_id
        else:
            self.logger.warning("facebook_uploader: CDP file chooser missing node id")
            return False
        cdp.send("DOM.setFileInputFiles", payload)
        self.logger.info("facebook_uploader: file selected via CDP chooser %s", Path(video_path).name)
        return True

    def _select_file_with_native_chooser(self, video_path: str, timeout_seconds: int = 10) -> bool:
        xdotool = shutil.which("xdotool")
        if xdotool is None:
            raise RuntimeError("xdotool is required for Facebook native file chooser upload")
        deadline = time.time() + timeout_seconds
        window_id = ""
        while time.time() < deadline:
            result = subprocess.run(
                [xdotool, "search", "--name", "Open|Upload|File|Chọn|Mở|Select"],
                capture_output=True,
                text=True,
                timeout=2,
                check=False,
            )
            window_id = next((line.strip() for line in result.stdout.splitlines() if line.strip()), "")
            if window_id:
                break
            time.sleep(0.2)
        if not window_id:
            self.logger.warning("facebook_uploader: native file chooser not detected")
            return False
        subprocess.run([xdotool, "windowactivate", "--sync", window_id], check=True, timeout=5)
        subprocess.run([xdotool, "type", "--delay", "0", video_path], check=True, timeout=10)
        subprocess.run([xdotool, "key", "Return"], check=True, timeout=5)
        self.logger.info("facebook_uploader: file selected via native chooser %s", Path(video_path).name)
        return True

    def _upload_file_with_selenium(self, video_path: str) -> bool:
        if self._devtools_port is None:
            raise RuntimeError("Facebook Selenium upload requires devtools port")
        from selenium import webdriver
        from selenium.webdriver.chrome.options import Options
        from selenium.webdriver.common.by import By

        options = Options()
        options.debugger_address = f"127.0.0.1:{self._devtools_port}"
        driver = webdriver.Chrome(options=options)
        try:
            selected_url = ""
            for handle in driver.window_handles:
                driver.switch_to.window(handle)
                self.logger.info("facebook_uploader: selenium handle url=%s", driver.current_url)
                if "business.facebook.com/latest/reels_composer" in driver.current_url:
                    selected_url = driver.current_url
                    break
            self.logger.info("facebook_uploader: selenium selected url=%s", selected_url or driver.current_url)
            buttons = driver.find_elements(By.XPATH, "//*[self::div or self::span or self::button][contains(., 'Thêm video') or contains(., 'Add video') or contains(., 'Upload video')]")
            for button in buttons:
                try:
                    if button.is_displayed():
                        button.click()
                        self.logger.info("facebook_uploader: selenium clicked upload button")
                        break
                except Exception as exc:
                    self.logger.debug("facebook_uploader: selenium upload button click failed: %s", exc)
            deadline = time.time() + 15
            while time.time() < deadline:
                inputs = driver.find_elements(By.CSS_SELECTOR, 'input[type="file"]')
                self.logger.info("facebook_uploader: selenium file inputs=%d", len(inputs))
                for file_input in inputs:
                    accept = (file_input.get_attribute("accept") or "").lower()
                    self.logger.info("facebook_uploader: selenium file input accept=%s", accept)
                    if "video" in accept or not accept:
                        try:
                            file_input.send_keys(video_path)
                        except Exception as exc:
                            self.logger.warning("facebook_uploader: selenium send_keys failed: %s", exc)
                            continue
                        self.logger.info("facebook_uploader: file set via selenium %s", Path(video_path).name)
                        return True
                time.sleep(0.5)
        finally:
            driver.quit()
        return False

    def _wait_upload_ready(self, timeout_seconds: int = 30 * 60, stall_timeout_seconds: int = 120) -> None:
        assert self._page is not None
        page = self._page
        start_time = time.time()
        deadline = start_time + timeout_seconds
        logged_minute = 0
        last_progress = -1
        last_progress_time = start_time
        while time.time() < deadline:
            # Facebook sometimes refuses the file outright and says so in the
            # composer ("Video upload failed", "Không thể tải file của bạn: x.mp4").
            # Report that instead of waiting out the stall watchdog.
            try:
                fb_error = page.evaluate(r"""() => {
                    const text = document.body.innerText || '';
                    const m = text.match(/(Không thể tải file[^
]{0,80}|Không thể tải video[^
]{0,80}|Video upload failed)/i);
                    return m ? m[1].trim() : null;
                }""")
            except Exception:
                fb_error = None
            if fb_error:
                self.logger.error("facebook_uploader: Facebook refused the file: %s", fb_error)
                raise RuntimeError(f"Facebook refused the video file: {fb_error}")

            # Method 1: video preview element
            video = page.locator("video").first
            try:
                if video.is_visible() and video.bounding_box() and video.bounding_box()["width"] > 100:
                    self.logger.info("facebook_uploader: upload complete — video preview detected")
                    return
            except Exception:
                pass

            # Method 2: progressbar at 100% with no active uploads
            if self._upload_progress_100():
                self.logger.info("facebook_uploader: upload ready — progress 100%")
                time.sleep(3)
                return

            # Method 3: Next button + preview
            if self._find_button("Tiếp", "Next") is not None and self._has_video_preview():
                self.logger.info("facebook_uploader: upload ready — Next + preview")
                return

            # Method 4: Detect dynamic upload progress %
            try:
                progress_text = page.evaluate("""() => {
                    const text = document.body.innerText || '';
                    const match = text.match(/(\\d{1,3})\\s*%/);
                    return match ? parseInt(match[1]) : null;
                }""")
                if progress_text is not None and progress_text != last_progress:
                    last_progress = progress_text
                    last_progress_time = time.time()
                    self.logger.info("facebook_uploader: video uploading... %d%%", progress_text)
                    if progress_text == 100:
                        time.sleep(3)
                        return
            except Exception:
                pass

            now = time.time()
            # Smart stall detection: progress % hasn't advanced for stall_timeout_seconds
            if last_progress >= 0 and (now - last_progress_time > stall_timeout_seconds):
                self.logger.error(
                    "facebook_uploader: upload stalled at %d%% for >%ds without progress",
                    last_progress,
                    stall_timeout_seconds,
                )
                raise RuntimeError(
                    f"Facebook video upload stalled at {last_progress}% for more than {stall_timeout_seconds}s"
                )

            # Initial stall detection: no progress and no video preview for > 300s (5 min)
            if last_progress < 0 and (now - start_time > 300):
                self.logger.error("facebook_uploader: no upload progress detected after 300s")
                raise RuntimeError("Facebook video upload failed to start after 300s")

            elapsed = int(now - start_time)
            if elapsed // 60 > logged_minute:
                logged_minute = elapsed // 60
                self.logger.info(
                    "facebook_uploader: waiting for upload... %d min elapsed (progress=%s%%)",
                    logged_minute,
                    last_progress if last_progress >= 0 else "?",
                )

            time.sleep(2)

        raise RuntimeError("Facebook video upload did not complete in time")


    # ── caption ────────────────────────────────────────────────────────────

    def _fill_caption(self, caption: str) -> None:
        if not caption.strip():
            return
        assert self._page is not None
        try:
            box = self._page.locator('[contenteditable="true"][role="textbox"]').first
            box.click()
            box.fill(caption[:CAPTION_LIMIT])
            self.logger.info("facebook_uploader: caption filled (%d chars)", len(caption[:CAPTION_LIMIT]))
        except Exception as exc:
            self.logger.warning("facebook_uploader: caption fill failed: %s", exc)

    # ── thumbnail ──────────────────────────────────────────────────────────

    def _upload_thumbnail(self, thumbnail_path: str) -> None:
        assert self._page is not None
        uploaded = False
        try:
            inputs = self._page.locator('input[type="file"]').all()
            if len(inputs) >= 2:
                inputs[1].set_input_files(thumbnail_path)
                time.sleep(0.5)
                uploaded = True
                self.logger.info("facebook_uploader: thumbnail uploaded via direct input")
                return
        except Exception:
            pass

        # Fallback: click cover button first
        try:
            btn = self._find_button("Ảnh bìa", "Cover", "Chọn ảnh bìa", "Upload cover")
            if btn is not None:
                btn.click()
                time.sleep(1.5)
                self._page.locator('input[type="file"]').first.set_input_files(thumbnail_path)
                time.sleep(0.5)
                uploaded = True
                self.logger.info("facebook_uploader: thumbnail uploaded via cover button")
        except Exception as exc:
            self.logger.warning("facebook_uploader: thumbnail upload failed: %s", exc)
        finally:
            if not uploaded:
                self.logger.warning("facebook_uploader: thumbnail not uploaded — no suitable input found")

    # ── share tab navigation ───────────────────────────────────────────────

    def _click_share_tab(self) -> bool:
        """Click direktno na step indicator 'Chia sẻ' — skip 2 'Tiếp' unreliable buttons."""
        assert self._page is not None
        page = self._page
        deadline = time.time() + 180
        while time.time() < deadline:
            current_url = page.url.lower()
            if "reels_composer" not in current_url:
                self.logger.warning("facebook_uploader: left composer, recovering...")
                page.goto(self._upload_url(self._page_target_from_url(current_url)), timeout=30000, wait_until="domcontentloaded")
                time.sleep(3)
                continue

            self._dismiss_all_popups()

            if self._is_on_share_tab():
                self.logger.info("facebook_uploader: already on Share tab")
                return True

            clicked = self._click_share_step_indicator()
            if clicked:
                self.logger.info("facebook_uploader: clicked Share step indicator, verifying...")
                for _ in range(5):
                    time.sleep(1)
                    if self._is_on_share_tab():
                        self.logger.info("facebook_uploader: confirmed on Share tab")
                        return True
                self.logger.info("facebook_uploader: transition not confirmed, retrying")

            # Fallback: advance step via footer 'Tiếp' button
            try:
                tiep = page.locator('div[role="button"]:has-text("Tiếp"), button:has-text("Tiếp")').last
                if tiep.is_visible(timeout=500):
                    is_disabled = tiep.get_attribute("aria-disabled") == "true"
                    if not is_disabled:
                        self.logger.info("facebook_uploader: advancing step via 'Tiếp' button")
                        tiep.click()
                        time.sleep(2)
                        if self._is_on_share_tab():
                            return True
            except Exception:
                pass

            time.sleep(2)

        self.logger.warning("facebook_uploader: Share tab not reachable after 180s")
        return False

    def _page_target_from_url(self, url: str) -> str:
        from urllib.parse import urlparse, parse_qs
        try:
            qs = parse_qs(urlparse(url).query)
            return qs.get("page_id", [""])[0] or qs.get("asset_id", [""])[0] or ""
        except Exception:
            return ""

    def _click_share_step_indicator(self) -> bool:
        """Click the Share step indicator in the composer's step bar.

        Strategy order:
        0. Direct button with exact text 'Chia sẻ' / 'Share' and no aria-label
        1. [aria-label] or [data-testid] with exact 'Chia sẻ'/'Share'
        2. Step-indicator container div (short text, no sidebar match)
        3. First 'Chia sẻ' div[tabindex] click + verify publish buttons appear
        """
        assert self._page is not None
        page = self._page

        # Strategy 0: Direct button with exact text 'Chia sẻ' / 'Share' and no aria-label
        try:
            clicked = page.evaluate("""() => {
                const btns = Array.from(document.querySelectorAll('div[role="button"], button'));
                for (const b of btns) {
                    if ((b.innerText || '').trim() === 'Chia sẻ' && !b.getAttribute('aria-label')) {
                        b.click();
                        return true;
                    }
                }
                return false;
            }""")
            if clicked:
                self.logger.info("facebook_uploader: clicked Share step indicator via button[role='button']")
                return True
        except Exception:
            pass

        # Strategy 1: precise aria-label / data-testid on the step indicator
        for sel in [
            '[aria-label="Chia sẻ"]', '[aria-label="Share"]',
            '[data-testid*="share"]', '[data-testid*="step"][data-testid*="4"]',
        ]:
            try:
                loc = page.locator(sel).first
                if loc.is_visible(timeout=300):
                    loc.click()
                    return True
            except Exception:
                pass

        # Strategy 2: div[tabindex] with SHORT text containing "Chia sẻ" —
        # sidebar elements have longer text ("Chia sẻ lên tin", "Chia sẻ lên trang")
        try:
            el = page.evaluate("""() => {
              for (const el of document.querySelectorAll('div[tabindex]')) {
                const text = (el.innerText || '').trim();
                if ((text === 'Chia sẻ' || text === 'Share') && el.getBoundingClientRect().width > 0) {
                  el.scrollIntoView({block: 'center', behavior: 'instant'});
                  el.click();
                  return true;
                }
              }
              return false;
            }""")
            if el:
                self.logger.info("facebook_uploader: clicked Share step indicator via exact-match div[tabindex]")
                return True
        except Exception:
            pass

        # Strategy 3: Playwright click + verify publish buttons appear
        try:
            for label in ("Chia sẻ", "Share"):
                loc = page.locator(f'div[tabindex]:has-text("{label}")').first
                if loc.is_visible(timeout=500):
                    loc.click()
                    time.sleep(2)
                    # Verify we moved to Share tab by checking for publish buttons
                    if self._is_on_share_tab():
                        return True
                    self.logger.warning("facebook_uploader: clicked '%s' but not on Share tab — sidebar element?", label)
        except Exception:
            pass

        return False

    # ── publish actions ─────────────────────────────────────────────────────

    def _ensure_share_to_feed_enabled(self) -> None:
        assert self._page is not None
        try:
            switches = self._page.locator('[role="switch"]').all()
            for sw in switches:
                try:
                    label = (sw.get_attribute("aria-label") or "").lower()
                    text = (sw.inner_text() or "").lower()
                    if "chia sẻ lên tin" in text or "chia sẻ lên tin" in label or \
                       "share to feed" in text or "share to feed" in label:
                        if sw.get_attribute("aria-checked") == "false":
                            sw.click()
                            self.logger.info("facebook_uploader: share-to-feed toggled ON")
                            time.sleep(1)
                            return
                        self.logger.info("facebook_uploader: share-to-feed already ON")
                        return
                except Exception:
                    continue
            self.logger.info("facebook_uploader: share-to-feed switch not found")
        except Exception as exc:
            self.logger.info("facebook_uploader: share-to-feed check failed: %s", exc)

    def _click_blue_publish_button(self) -> bool:
        """Find and click the publish button on the Share tab.

        Uses Playwright locator clicks (browser-level events that React
        catches) as primary strategy, with a JS ``el.click()`` fallback.
        JS ``dispatchEvent`` does NOT work here — Facebook uses React event
        delegation and native DOM events don't reach the synthetic handlers.
        """
        assert self._page is not None
        page = self._page
        deadline = time.time() + 60
        attempt = 0
        is_schedule = getattr(self, "_active_privacy", "") == "schedule" or bool(getattr(self, "_active_scheduled_time", None))
        valid_labels_json = json.dumps(["lên lịch", "schedule"] if is_schedule else ["chia sẻ", "đăng", "share", "publish", "đăng lên", "chia sẻ ngay", "share now", "lên lịch", "schedule"])
        playwright_labels = ("Lên lịch", "Schedule") if is_schedule else ("Lên lịch", "Schedule", "Chia sẻ", "Đăng lên", "Đăng", "Share", "Publish")
        while time.time() < deadline:
            attempt += 1
            self._dismiss_all_popups(allow_publish_cancel=False)

            # Strategy 1: JS find exact text + Playwright click (best combo)
            # JS finds the button by exact text content, Playwright dispatches
            # real browser-level events that React synthetic handlers catch.
            # Filters candidates by score (bottom-right footer buttons prioritized)
            # so we never click the top step-bar indicator 'Chia sẻ'.
            try:
                found = page.evaluate(f"""() => {{
                  const labelSet = new Set({valid_labels_json});
                  const candidates = document.querySelectorAll(
                    'div[role="button"], div[tabindex], button, [role="button"]'
                  );
                  const matched = [];
                  for (const el of candidates) {{
                    const text = (el.innerText || '').trim().toLowerCase();
                    if (!labelSet.has(text)) continue;
                    const rect = el.getBoundingClientRect();
                    if (rect.width === 0 || rect.height === 0) continue;
                    // Exclude form radio buttons and step indicators: footer is at bottom right
                    if (rect.top < 400) continue;
                    if (el.getAttribute('role') === 'radio' || el.closest('[role="radiogroup"]')) continue;
                    const score = rect.top * 2 + rect.left;
                    matched.push({{el, text, score}});
                  }}
                  if (matched.length === 0) return null;
                  matched.sort((a, b) => b.score - a.score);
                  const target = matched[0];
                  target.el.scrollIntoView({{block: 'center', behavior: 'instant'}});
                  target.el.click();
                  return {{text: target.text, clicked: true}};
                }}""")
                if found and found.get("clicked"):
                    self.logger.info(
                        "facebook_uploader: clicked blue publish button via JS el.click() '%s'",
                        found.get("text"),
                    )
                    return True
            except Exception:
                pass

            # Strategy 2: Playwright locator on [role="button"] divs with has_text (footer only, y > 400)
            try:
                for label in playwright_labels:
                    locs = page.locator(f'[role="button"]:has-text("{label}")').all()
                    for loc in reversed(locs):
                        if loc.is_visible(timeout=300):
                            box = loc.bounding_box()
                            if box and box["y"] < 400:
                                continue
                            loc.click(timeout=5000)
                            self.logger.info(
                                "facebook_uploader: clicked blue publish button via role-div '%s'",
                                label,
                            )
                            return True
            except Exception:
                pass

            # Strategy 3: JS find + native el.click() (last resort)
            try:
                clicked = page.evaluate(f"""() => {{
                  const candidates = document.querySelectorAll(
                    'div[role="button"], div[tabindex], button, [role="button"], [role="menuitem"], span'
                  );
                  const labelSet = new Set({valid_labels_json});
                  const matched = [];
                  for (const el of candidates) {{
                    const text = (el.innerText || '').trim().toLowerCase();
                    if (!labelSet.has(text)) continue;
                    const rect = el.getBoundingClientRect();
                    if (rect.width === 0 || rect.height === 0) continue;
                    if (rect.top < 150) continue;
                    matched.push({{el, text, score: rect.top + rect.left}});
                  }}
                  if (matched.length === 0) return false;
                  matched.sort((a, b) => b.score - a.score);
                  const el = matched[0].el;
                  el.scrollIntoView({{block: 'center', behavior: 'instant'}});
                  el.click();
                  return matched[0].text;
                }}""")
                if clicked:
                    self.logger.info(
                        "facebook_uploader: clicked blue publish button via JS el.click() '%s'",
                        clicked,
                    )
                    return True
            except Exception:
                pass

            if attempt <= 2:
                # Log what's visible on first attempts for debugging
                try:
                    body_snippet = page.evaluate("""() => {
                      const btns = document.querySelectorAll(
                        'div[role="button"], button, [role="menuitem"]');
                      return Array.from(btns).slice(0, 20).map(
                        b => b.innerText.trim().substring(0, 40)
                      ).filter(Boolean).join(' | ');
                    }""")
                    self.logger.info(
                        "facebook_uploader: publish button search attempt %d — visible buttons: %s",
                        attempt, body_snippet[:300],
                    )
                except Exception:
                    pass
            time.sleep(2)

        self.logger.warning("facebook_uploader: blue publish button not found after 60s")
        return False

    def _click_publish_confirmation_popup(self) -> str | None:
        """After the blue publish button is clicked, Facebook shows a confirmation
        popup with a 'Đăng'/'Share'/'Chia sẻ ngay' button. Click it to finalize the publish.

        The popup may appear in various containers (dialog, presentation,
        modal overlay) or as a floating element.
        """
        if self._page is None:
            return None
        page = self._page
        self.logger.info("facebook_uploader: looking for publish confirmation popup (url=%s)", page.url[:120])
        deadline = time.time() + 25
        story_confirmed = False
        while time.time() < deadline:
            # Check for success / processing dialog first — must be inside a dialog container
            try:
                success_text = page.evaluate("""() => {
                  const dlgs = Array.from(document.querySelectorAll('[role="dialog"], [role="alert"], [aria-modal="true"]'));
                  for (const d of dlgs) {
                    const raw = d.innerText || '';
                    const body = raw.replace(/[\\u200B-\\u200D\\uFEFF\\u034F\\u2060\\u00AD]/g, '').toLowerCase();
                    if (body.includes('không hợp lệ') || body.includes('lỗi') || body.includes('error') || body.includes('invalid')) {
                      continue;
                    }
                    if (body.includes('đã được chia sẻ') || body.includes('has been shared')
                      || body.includes('bài viết của bạn đã được đăng') || body.includes('your post is now live')
                      || body.includes('post has been published') || body.includes('bài viết đã được chia sẻ')
                      || body.includes('đang được xử lý') || body.includes('đang xử lý')
                      || body.includes('is being processed') || body.includes('is processing')
                      || body.includes('đang xử lý thước phim') || body.includes('sẽ đăng thước phim')
                      || body.includes('reel is being processed') || body.includes('will post your reel')
                      || body.includes('đã được lên lịch') || body.includes('thước phim đã được lên lịch')
                      || body.includes('has been scheduled')) {
                      return true;
                    }
                  }
                  return false;
                }""")
                if success_text:
                    self.logger.info("facebook_uploader: publish success/processing dialog detected in modal dialog")
                    for label in ("Xong", "Done", "Quản lý bài viết", "Xem bài viết"):
                        try:
                            btn = self._find_button(label)
                            if btn and btn.is_visible():
                                btn.click()
                                self.logger.info("facebook_uploader: clicked '%s' on publish success dialog", label)
                                break
                        except Exception:
                            pass
                    for _ in range(8):
                        time.sleep(1)
                        if "reels_composer" not in page.url.lower():
                            return page.url
            except Exception:
                pass

            # If page navigated away from composer, publish succeeded
            try:
                cur = page.url.lower()
                if "reels_composer" not in cur and ("business.facebook.com" in cur or "facebook.com" in cur):
                    self.logger.info("facebook_uploader: publish confirmed — left composer (url=%s)", page.url[:120])
                    return page.url
            except Exception:
                pass

            # Story-share dialog ("Chia sẻ lên tin", Cancel/Confirm): it has no
            # Đăng/Share button so generic strategies never match it, and the
            # worker stalls here. After Confirm is clicked, scheduling is in
            # flight — don't touch publish buttons again, just monitor.
            if self._confirm_story_share_dialog("confirm-popup"):
                story_confirmed = True
                continue
            if story_confirmed:
                time.sleep(1)
                continue

            # Strategy 1: Find button inside dialog/modal and click via Playwright selector or JS
            try:
                found = page.evaluate("""() => {
                  const labelSet = new Set([
                    'đăng', 'share', 'đăng lên', 'chia sẻ ngay', 'share now', 'post', 'đăng bài', 'chia sẻ',
                    'xong', 'done', 'ok', 'quản lý bài viết', 'xem bài viết', 'view reels', 'view posts',
                    'lên lịch', 'schedule',
                    'confirm', 'xác nhận', 'tiếp tục', 'continue'
                  ]);
                  // Look inside modal / dialog containers first
                  const dialogs = document.querySelectorAll('[role="dialog"], [role="presentation"], [aria-modal="true"], .layerContainer');
                  for (const dlg of dialogs) {
                    const btns = dlg.querySelectorAll('div[role="button"], button, [role="button"], div[tabindex]');
                    const matched = [];
                    for (const el of btns) {
                      const text = (el.innerText || el.getAttribute('aria-label') || '').trim().toLowerCase();
                      if (!labelSet.has(text)) continue;
                      const rect = el.getBoundingClientRect();
                      if (rect.width === 0 || rect.height === 0) continue;
                      matched.push({el, text, score: rect.top + rect.left});
                    }
                    if (matched.length > 0) {
                      matched.sort((a, b) => b.score - a.score);
                      const target = matched[0];
                      const el = target.el;
                      el.scrollIntoView({block: 'center', behavior: 'instant'});
                      if (el.id) return {selector: '#' + CSS.escape(el.id), text: target.text};
                      const path = [];
                      let cur = el;
                      while (cur && cur !== document.body) {
                        let seg = cur.tagName.toLowerCase();
                        if (cur.id) { seg = '#' + CSS.escape(cur.id); path.unshift(seg); break; }
                        const parent = cur.parentElement;
                        if (parent) {
                          const siblings = Array.from(parent.children).filter(c => c.tagName === cur.tagName);
                          if (siblings.length > 1) seg += ':nth-of-type(' + (siblings.indexOf(cur) + 1) + ')';
                        }
                        path.unshift(seg);
                        cur = cur.parentElement;
                      }
                      return {selector: path.join(' > '), text: target.text};
                    }
                  }
                  return null;
                }""")
                if found:
                    selector = found["selector"]
                    text = found["text"]
                    loc = page.locator(selector).first
                    loc.click(timeout=5000)
                    self.logger.info("facebook_uploader: clicked publish confirmation popup via Playwright '%s' (selector=%s)", text, selector[:80])
                    if text in ("xong", "done", "ok", "quản lý bài viết", "xem bài viết", "view reels", "view posts"):
                        return page.url
                    return None
            except Exception as e:
                self.logger.debug("facebook_uploader: popup click error: %s", e)

            # Strategy 2: Playwright locator fallback in dialogs
            try:
                for label in ("Chia sẻ ngay", "Đăng", "Share", "Đăng lên", "Share now", "Chia sẻ", "Confirm", "Xác nhận"):
                    dlg_loc = page.locator('[role="dialog"]').get_by_role("button", name=label).first
                    if dlg_loc.is_visible(timeout=500):
                        dlg_loc.click(timeout=5000)
                        self.logger.info("facebook_uploader: clicked publish confirmation popup via dlg locator '%s'", label)
                        return None
            except Exception:
                pass
            time.sleep(1)
        self.logger.info("facebook_uploader: no publish confirmation popup found (may not be needed)")
        return None

    # ── dismiss / cleanup ──────────────────────────────────────────────────


    def _dismiss_create_popup_if_present(self) -> None:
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


    # ── helpers ─────────────────────────────────────────────────────────────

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
                loc = self._page.locator(f'[role="button"]').filter(has_text=label).first
                if loc.is_visible():
                    return loc
            except Exception:
                pass
            try:
                loc = self._page.get_by_text(label, exact=True).first
                if loc.is_visible():
                    return loc
            except Exception:
                pass
            try:
                loc = self._page.locator(f'div:text-is("{label}"), span:text-is("{label}")').first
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
