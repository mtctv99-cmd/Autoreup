from __future__ import annotations

import json
import logging
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, TypeVar

import redis

logger = logging.getLogger(__name__)

T = TypeVar("T")

PLATFORM_LIMITS: dict[str, dict[str, int]] = {
    "tiktok": {
        "caption_max": 2200,
    },
    "youtube": {
        "title_max": 100,
        "description_max": 5000,
    },
    "facebook": {
        "caption_max": 2200,
    },
}


class BaseAgentUploader:
    """Base framework for step-by-step upload verification, pre-checks,

    dynamic selector caching, screenshots, and UI failure reporting.
    """

    def __init__(
        self,
        platform: str,
        profile_path: str,
        log: logging.Logger | None = None,
        job_id: str | None = None,
        redis_client: redis.Redis | None = None,
    ) -> None:
        self.platform = platform.lower()
        self.profile_path = Path(profile_path)
        self.logger = log or logger
        self.job_id = job_id or f"test_{int(time.time())}"
        self.redis_client = redis_client

        self.log_dir = Path("data/upload_logs") / self.job_id
        self.log_dir.mkdir(parents=True, exist_ok=True)
        self.step_history: list[dict[str, Any]] = []

    # ── Pre-check Validation ──────────────────────────────────────────────────

    def pre_check(self, video_path: str, metadata: dict[str, Any]) -> dict[str, Any] | None:
        """Validate input metadata and video file before launching browser."""
        path = Path(video_path)
        if not path.is_file() and not metadata.get("_skip_file_check"):
            return {
                "ok": False,
                "platform": self.platform,
                "error_code": "FILE_NOT_FOUND",
                "error": f"Upload video missing or unreadable: {video_path}",
            }
        if path.is_file() and path.stat().st_size == 0:
            return {
                "ok": False,
                "platform": self.platform,
                "error_code": "EMPTY_FILE",
                "error": f"Upload video file is 0 bytes: {video_path}",
            }

        limits = PLATFORM_LIMITS.get(self.platform, {})
        title = str(metadata.get("title") or "").strip()
        caption = str(metadata.get("caption") or metadata.get("description") or title or "").strip()

        if "title_max" in limits and len(title) > limits["title_max"]:
            return {
                "ok": False,
                "platform": self.platform,
                "error_code": "TITLE_TOO_LONG",
                "error": f"Title exceeds {limits['title_max']} characters (length: {len(title)})",
                "details": {"title_length": len(title), "max": limits["title_max"]},
            }

        if "caption_max" in limits and len(caption) > limits["caption_max"]:
            return {
                "ok": False,
                "platform": self.platform,
                "error_code": "CAPTION_TOO_LONG",
                "error": f"Caption/description exceeds {limits['caption_max']} characters (length: {len(caption)})",
                "details": {"caption_length": len(caption), "max": limits["caption_max"]},
            }

        if self.platform == "facebook":
            page_target = str(metadata.get("page_target") or "").strip()
            if not page_target:
                return {
                    "ok": False,
                    "platform": self.platform,
                    "error_code": "MISSING_PAGE_TARGET",
                    "error": "Facebook Page Target is required for fanpage upload",
                }

        return None

    # ── Selector Cache (Redis) ────────────────────────────────────────────────

    def get_cached_selector(self, step_key: str) -> str | None:
        """Fetch previously cached dynamic DOM selector for this platform/step."""
        if not self.redis_client:
            return None
        try:
            val = self.redis_client.get(f"sv2:upload_selectors:{self.platform}:{step_key}")
            if val:
                return val.decode("utf-8") if isinstance(val, bytes) else str(val)
        except Exception as exc:
            self.logger.debug("Failed to read selector cache for %s:%s: %s", self.platform, step_key, exc)
        return None

    def save_cached_selector(self, step_key: str, selector: str) -> None:
        """Cache a successful dynamic DOM selector in Redis (TTL 30 days)."""
        if not self.redis_client or not selector:
            return
        try:
            self.redis_client.set(
                f"sv2:upload_selectors:{self.platform}:{step_key}",
                selector,
                ex=30 * 86400,
            )
            self.logger.info("Cached dynamic selector for %s:%s -> %s", self.platform, step_key, selector)
        except Exception as exc:
            self.logger.debug("Failed to cache selector for %s:%s: %s", self.platform, step_key, exc)

    # ── Step Logger & Screenshots ─────────────────────────────────────────────

    def execute_step(
        self,
        step_num: int,
        step_name: str,
        action: Callable[[], T],
        take_screenshot: Callable[[Path], bool] | None = None,
    ) -> T:
        """Execute a pipeline step with timing, log tracking, and screenshotting."""
        start = time.time()
        screenshot_file = self.log_dir / f"step_{step_num}_{step_name}.png"
        self.logger.info("[%s] Starting step %d: %s", self.platform.upper(), step_num, step_name)

        try:
            result = action()
            duration = round(time.time() - start, 2)
            has_shot = False
            if take_screenshot:
                try:
                    has_shot = take_screenshot(screenshot_file)
                except Exception:
                    pass

            self.step_history.append({
                "step": step_num,
                "name": step_name,
                "status": "success",
                "duration_seconds": duration,
                "screenshot": str(screenshot_file) if has_shot else None,
            })
            self._write_timeline()
            return result
        except Exception as exc:
            duration = round(time.time() - start, 2)
            error_shot_file = self.log_dir / f"step_{step_num}_{step_name}_ERROR.png"
            has_shot = False
            if take_screenshot:
                try:
                    has_shot = take_screenshot(error_shot_file)
                except Exception:
                    pass

            self.step_history.append({
                "step": step_num,
                "name": step_name,
                "status": "failed",
                "duration_seconds": duration,
                "error": str(exc),
                "screenshot": str(error_shot_file) if has_shot else None,
            })
            self._write_timeline()
            raise

    # ── Reporting & Diagnostics ───────────────────────────────────────────────

    def write_failure_report(
        self,
        failed_step: str,
        error_code: str,
        ui_error_text: str | None = None,
        suggested_fix: str | None = None,
    ) -> Path:
        """Generate structured failure_report.json for offline debugging."""
        report = {
            "job_id": self.job_id,
            "platform": self.platform,
            "failed_step": failed_step,
            "error_code": error_code,
            "ui_error_text": ui_error_text or "No specific UI alert text detected",
            "suggested_fix": suggested_fix or "Check screenshots and selector cache",
            "timestamp": datetime.now().isoformat(),
            "timeline": self.step_history,
        }
        report_path = self.log_dir / "failure_report.json"
        try:
            report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception as exc:
            self.logger.warning("Failed to write failure_report.json: %s", exc)
        return report_path

    def _write_timeline(self) -> None:
        timeline_path = self.log_dir / "timeline.json"
        try:
            timeline_path.write_text(json.dumps(self.step_history, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:
            pass

    @staticmethod
    def cleanup_old_logs(max_age_days: int = 7) -> None:
        """Prune screenshot/log directories older than max_age_days."""
        base = Path("data/upload_logs")
        if not base.is_dir():
            return
        cutoff = time.time() - (max_age_days * 86400)
        for log_dir in base.iterdir():
            if log_dir.is_dir():
                try:
                    if log_dir.stat().st_mtime < cutoff:
                        import shutil
                        shutil.rmtree(log_dir, ignore_errors=True)
                except Exception:
                    pass
