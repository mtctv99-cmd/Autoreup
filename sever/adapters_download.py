from __future__ import annotations

import asyncio
import logging
import math
from collections import Counter
import os
import random
import urllib.parse
from dataclasses import dataclass
from pathlib import Path
import re
from typing import Any

from sever.core.exceptions import BilibiliProfileExpiredError
from sever.services.iqiyi_source_service import IqiyiSourceService, detect_source_provider

logger = logging.getLogger(__name__)

try:
    from sever.workers.downloader.strategies.browser import DrissionPageNetworkStrategy
except ImportError:  # pragma: no cover - exercised through _download_browser error path
    DrissionPageNetworkStrategy = None  # type: ignore[assignment]

_PROJECT_ROOT = Path(__file__).resolve().parents[1]
_COOKIES_DIR = _PROJECT_ROOT / "data" / "cookies"
_MIN_VIDEO_DURATION = 5  # minimum seconds — Bilibili short can be 5s


def _ytdlp_category(diagnostic: str | None) -> str:
    """Extract the fixed category from a diagnostic produced by ``_safe_ytdlp_cause``."""
    if not diagnostic:
        return "unknown"
    match = re.search(r"\bcategory=([a-z_]+)", diagnostic)
    return match.group(1) if match else "unknown"


def _safe_ytdlp_cause(line: str) -> str:
    """Project tool output onto safe evidence, never return arbitrary stderr.

    Even a single ERROR line may contain signed URLs, cookie paths, headers or
    an entire response body. Fixed phrases deliberately trade verbatim detail
    for privacy; unknown failures stay unknown rather than guessing a cause.
    """
    text = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", line)
    text = re.sub(r"(?i)\b[a-z][a-z0-9+.-]*://\S+", "[url]", text)
    status = re.search(r"(?i)\bHTTP(?:\s+Error|\s+status(?:\s+code)?)?\s*[:=]?\s*([45]\d{2})\b", text)
    http_status = status.group(1) if status else None
    lower = text.lower()
    category, evidence = "unknown", "Unrecognized tool failure (raw output withheld)"
    if re.search(r"\b(?:vip|premium|members?[- ]only|paid content|paywall)\b", lower):
        category, evidence = "vip", "VIP or membership required"
    elif re.search(r"sign[ -]?in|log[ -]?in|authentication required|cookies? (?:are )?required", lower):
        category, evidence = "login", "Login or authentication required"
    elif http_status == "429" or "too many requests" in lower or "rate limit" in lower:
        category, evidence = "rate_limit", "Rate limit exceeded"
    elif re.search(r"video (?:is )?unavailable|content (?:is )?unavailable|private video|removed|deleted|not available in your country|geo.?restrict", lower):
        category, evidence = "unavailable", "Content unavailable or restricted"
    elif "unsupported url" in lower or "no suitable extractor" in lower:
        category, evidence = "unsupported", "Unsupported URL or extractor"
    elif "unable to extract" in lower or "extractor error" in lower:
        category, evidence = "extractor", "Extractor failed"
    elif http_status:
        category, evidence = "http", f"HTTP Error {http_status}"
    elif re.search(r"timed? ?out|timeout|connection (?:reset|refused|aborted)|name (?:or service not known|resolution)|temporary failure in name resolution|network is unreachable|certificate verify failed|ssl error", lower):
        category, evidence = "network", "Network, DNS, TLS or timeout failure"
    suffix = f" http_status={http_status}" if http_status else ""
    return f"category={category}{suffix} evidence=ERROR: {evidence}"


class _YtdlpDiagnosticCapture:
    """Bounded line assembly retaining the last ERROR, not a version preamble."""

    _MAX_LINE = 8192

    def __init__(self) -> None:
        self.pending = ""
        self.terminal_error: str | None = None

    def feed(self, text: str) -> None:
        # Process complete lines incrementally; never accumulate full output.
        for part in text.splitlines(keepends=True):
            self.pending = (self.pending + part)[:self._MAX_LINE]
            if part.endswith(("\n", "\r")):
                self._finish_line()

    def _finish_line(self) -> None:
        line = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", self.pending).lstrip()
        if re.match(r"(?i)^ERROR\s*:", line):
            self.terminal_error = _safe_ytdlp_cause(line)
        self.pending = ""

    def finish(self) -> str | None:
        self._finish_line()
        return self.terminal_error


@dataclass(frozen=True)
class DownloadResult:
    video_path: str
    duration: float

    def __post_init__(self) -> None:
        if not self.video_path:
            raise ValueError("video_path is required")
        if not math.isfinite(self.duration) or self.duration <= 0:
            raise ValueError(f"duration must be a positive finite value: {self.duration!r}")


class DownloadAdapter:
    """Intended adapter for concrete download tools and media probing.

    Workers own stage lifecycle, state persistence, and queue handoff. This
    adapter owns tool-specific download execution and local media inspection
    without reaching into Redis, recovery, or control-plane concerns.
    """

    async def resolve_cookie_path(self, platform: str, profile_name: str) -> str | None:
        candidates = [
            _COOKIES_DIR / f"cookies_{platform}_{profile_name}.txt",
            _COOKIES_DIR / f"cookies_{platform}.txt",
            _COOKIES_DIR / f"cookies_{platform}.json",
            _COOKIES_DIR / f"cookies_{platform}_{profile_name}.json",
        ]
        for path in candidates:
            if path.exists():
                logger.debug("download: using cookie file %s", path)
                return str(path)
        logger.warning(
            "download: no cookie file found for platform=%s profile=%s", platform, profile_name
        )
        return None

    async def download_and_validate(
        self,
        *,
        job_id: str,
        video_url: str,
        output_dir: str,
        download_type: str,
        cookie_path: str | None,
        profile_id: str | None,
        estimated_duration: float | None,
        source_provider: str | None = None,
        series_mode: str | None = None,
        video_identity: str | None = None,
        source_account_id: str | None = None,
        exact_bilibili_part: bool = False,
        **extra: Any,
    ) -> DownloadResult:
        os.makedirs(output_dir, exist_ok=True)
        if extra:
            logger.debug("download: ignored extra fields %s", sorted(extra))

        provider = detect_source_provider(video_url, source_provider)
        if exact_bilibili_part and (
            provider != "bilibili"
            or not re.fullmatch(r"https://www\.bilibili\.com/video/BV[A-Za-z0-9]{10}(?:\?p=[1-9][0-9]*)?", video_url)
        ):
            raise ValueError("Manual episode requires a direct Bilibili video URL")
        # iQIYI has its own CLI+ffmpeg path: no Bili account pool, BBDown or UA.
        if provider == "iqiyi":
            return await self._download_iqiyi(
                job_id=job_id,
                video_url=video_url,
                output_dir=output_dir,
                series_mode=series_mode,
                video_identity=video_identity,
            )

        _TIER_PRIORITY = {"master": 4, "vip": 3, "member": 2, "guest": 1}
        resolved_cookie = cookie_path
        resolved_profile = profile_id
        tried_ids: set[int] = set()

        from sever.services.bilibili_service import BilibiliService
        from sever.data.db import BilibiliAccountDB

        if resolved_profile:
            acc = BilibiliAccountDB.get(int(resolved_profile))
            if acc:
                resolved_cookie = BilibiliService().get_cookie_path(acc, format="netscape")

        alive_accounts = [
            a for a in BilibiliAccountDB.list() if a.get("status") == "alive"
        ]
        alive_accounts.sort(
            key=lambda a: _TIER_PRIORITY.get(a.get("tier", "guest"), 0), reverse=True,
        )
        # A job-pinned profile must be tried first: silently picking the
        # highest-tier alive account hides that the assigned account is dead.
        if resolved_profile:
            try:
                pinned_id = int(resolved_profile)
            except (TypeError, ValueError):
                pinned_id = None
            if pinned_id is not None:
                alive_accounts.sort(key=lambda a: 0 if int(a.get("id", -1)) == pinned_id else 1)
        account_failures: list[str] = []

        def _pick_account() -> bool:
            nonlocal resolved_cookie, resolved_profile
            for a in alive_accounts:
                if int(a["id"]) not in tried_ids:
                    resolved_profile = str(a["id"])
                    resolved_cookie = BilibiliService().get_cookie_path(a, format="netscape")
                    tried_ids.add(int(a["id"]))
                    logger.info(
                        "download: account %s (id=%s tier=%s)",
                        a.get("name"), a["id"], a.get("tier", "?"),
                    )
                    return True
            return False

        async def _try(label: str, cookie: str | None, profile: str | None) -> DownloadResult | None:
            for retry in range(2):
                attempt_dir = Path(output_dir) / ".download_attempts" / f"{len(tried_ids)}_{re.sub(r'[^a-zA-Z0-9_-]', '_', label)}_{retry}"
                attempt_dir.mkdir(parents=True, exist_ok=True)
                attempt_output = str(attempt_dir)
                if retry > 0:
                    delay = 30 * (2 ** (retry - 1))
                    logger.info("download: retry %d/2 %s in %ds", retry + 1, label, delay)
                    await asyncio.sleep(delay)
                    self._clean_output_dir(attempt_output)

                failures: list[str] = []
                async def _verify_and_accept(file_path: str, tier_name: str) -> DownloadResult | None:
                    try:
                        cand_duration = await self._get_video_duration(file_path)
                        logger.info("download: tier=%s job_id=%s duration=%.1fs video=%s", tier_name, job_id, cand_duration, file_path)
                        self._validate_duration(job_id, cand_duration, estimated_duration)
                    except RuntimeError as exc:
                        logger.warning(
                            "download: tier=%s output rejected for job_id=%s (%s), cleaning attempt and trying next tier",
                            tier_name, job_id, exc,
                        )
                        account_failures.append(f"{label} ({tier_name}) validation failed: {exc}")
                        self._clean_output_dir(attempt_output)
                        return None
                    accepted_dir = Path(output_dir)
                    accepted_dir.mkdir(parents=True, exist_ok=True)
                    destination = accepted_dir / Path(file_path).name
                    if destination.resolve() != Path(file_path).resolve():
                        os.replace(file_path, destination)
                    return DownloadResult(video_path=str(destination), duration=cand_duration)

                # Tier 1: BBDown (Bilibili only — provider detection, not substring guessing)
                if provider == "bilibili":
                    try:
                        bbdown_result = await self._download_bbdown(
                            video_url=video_url, output_dir=attempt_output,
                            cookie_path=cookie, profile_id=profile,
                            estimated_duration=estimated_duration, failures=failures,
                        )
                    except BilibiliProfileExpiredError:
                        # This cookie is dead: record it, switch account if one
                        # remains, otherwise fall through to the next leg with
                        # the typed failure preserved in account_failures.
                        account_failures.append(f"{label} failed: BilibiliProfileExpiredError")
                        if _pick_account():
                            logger.warning(
                                "download: BBDown expired profile for %s; switching to account %s",
                                label, resolved_profile,
                            )
                            return await _try(f"account {resolved_profile}", resolved_cookie, resolved_profile)
                        return None
                    except RuntimeError as exc:
                        category = _ytdlp_category(str(exc))
                        account_failures.append(f"{label} failed: category={category}")
                        logger.warning(
                            "download: BBDown terminal category=%s for %s; not burning remaining tiers",
                            category, label,
                        )
                        return None
                    if bbdown_result:
                        accepted = await _verify_and_accept(bbdown_result, "BBDown")
                        if accepted:
                            return accepted

                # ponytail: only BBDown selects the exact part; enable other tiers once they verify part identity.
                if exact_bilibili_part:
                    continue

                # Tier 2: Browser (DrissionPage stream sniffer + ffmpeg - faster & bypasses 412)
                browser_result = await self._download_browser(
                    video_url=video_url, output_dir=attempt_output,
                    download_type=download_type, cookie_path=cookie,
                    profile_id=profile, estimated_duration=estimated_duration,
                    failures=failures,
                )
                if browser_result:
                    accepted = await _verify_and_accept(browser_result, "Browser+ffmpeg")
                    if accepted:
                        return accepted

                # Tier 3: yt-dlp (fallback)
                try:
                    ytdlp_result = await self._download_ytdlp(
                        job_id=job_id, video_url=video_url, output_dir=attempt_output,
                        download_type=download_type, cookie_path=cookie,
                        profile_id=profile, estimated_duration=estimated_duration,
                        failures=failures,
                    )
                except RuntimeError as exc:
                    category = _ytdlp_category(str(exc))
                    failures.append(f"yt-dlp: {exc}")
                    account_failures.append(f"{label} failed: category={category}")
                    logger.warning(
                        "download: yt-dlp terminal category=%s for %s; skipping remaining accounts",
                        category, label,
                    )
                    return None
                if ytdlp_result:
                    accepted = await _verify_and_accept(ytdlp_result, "yt-dlp")
                    if accepted:
                        return accepted

            account_failures.append(f"{label} failed")
            return None

        # 1. Try with account pool (auth)
        if alive_accounts:
            while _pick_account():
                result = await _try(f"account {resolved_profile}", resolved_cookie, resolved_profile)
                if result:
                    return result

        # 2. If no alive accounts or all failed, try fallback with any available account cookies
        # (even expired sessions contain buvid3/_uuid which bypass Bilibili WAF 412 for public videos)
        other_accounts = [a for a in BilibiliAccountDB.list() if int(a.get("id", 0)) not in tried_ids]
        for a in other_accounts:
            acc_cookie = BilibiliService().get_cookie_path(a, format="netscape")
            if acc_cookie and Path(acc_cookie).exists():
                tried_ids.add(int(a["id"]))
                logger.info("download: trying cached cookie from account %s (id=%s) to bypass 412", a.get("name"), a["id"])
                result = await _try(f"cached account {a['id']}", acc_cookie, str(a["id"]))
                if result:
                    return result

        default_cookie_file = _PROJECT_ROOT / "data" / "cookies" / "cookies_bilibili_default.txt"
        if default_cookie_file.exists() and default_cookie_file.stat().st_size > 50:
            logger.info("download: trying default cookie file %s", default_cookie_file)
            result = await _try("default cookie file", str(default_cookie_file), None)
            if result:
                return result

        # 3. Fallback: try unauth (like old system — BBDown/yt-dlp without cookies)
        logger.info("download: trying unauth fallback for job %s", job_id)
        result = await _try("unauth", None, None)
        if result:
            return result

        detail = "; ".join(account_failures) if account_failures else "no alive accounts"
        is_vip_paywall = any("video too short" in f for f in account_failures) and (
            estimated_duration is not None and estimated_duration > max(_MIN_VIDEO_DURATION, 60.0)
        )
        if is_vip_paywall:
            raise RuntimeError(
                f"Bilibili VIP required: Video yêu cầu tài khoản VIP Bilibili (thời lượng ước tính {estimated_duration:.0f}s nhưng chỉ tải được bản xem thử). Đã bỏ qua job {job_id}."
            )
        # Preserve the dominant yt-dlp category so recovery/worker logic can
        # distinguish auth expiry from content being gone, instead of seeing
        # only a generic "all accounts failed" string.
        categories = [c for c in (_ytdlp_category(f) for f in account_failures) if c != "unknown"]
        if "unavailable" in categories:
            raise RuntimeError(
                f"Bilibili content unavailable for job {job_id} [download_category=unavailable]: {detail}"
            )
        if categories:
            dominant = Counter(categories).most_common(1)[0][0]
            raise RuntimeError(
                f"Download failed for job {job_id} [download_category={dominant}]: {detail}"
            )
        if exact_bilibili_part:
            raise RuntimeError(f"BBDown could not download the selected part for job {job_id}: {detail}")
        raise RuntimeError(f"Download failed for job {job_id}: {detail}")

    async def _iqiyi_episode(
        self,
        service: IqiyiSourceService,
        video_url: str,
        video_identity: str | None,
    ) -> dict[str, Any]:
        episodes = await service.discover_videos(video_url)
        if video_identity:
            for item in episodes:
                if item.get("identity") == video_identity:
                    return item
            raise RuntimeError(f"iQIYI: episode not found for identity={video_identity!r}")
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(video_url).query)
        requested = (query.get("tvid") or query.get("entity_id") or [None])[0]
        if requested:
            for item in episodes:
                if item.get("tvid") == str(requested):
                    return item
            raise RuntimeError(f"iQIYI: episode not found for tvid={requested!r}")
        for item in episodes:
            if video_url in (item.get("page_url"), item.get("url")):
                return item
        if len(episodes) == 1:
            return episodes[0]
        # Short/album links need the resolved playback identity, never episodes[0]
        # merely because discovery returned several episodes.
        metadata = await service.get_metadata(video_url)
        for item in episodes:
            if item.get("identity") == metadata.get("identity"):
                return item
        raise RuntimeError(f"iQIYI: episode not found for identity={video_identity!r} url={video_url!r}")

    async def _download_iqiyi(
        self,
        *,
        job_id: str,
        video_url: str,
        output_dir: str,
        series_mode: str | None,
        video_identity: str | None,
    ) -> DownloadResult:
        mode = str(getattr(series_mode, "value", series_mode) or "").strip().lower()
        service = IqiyiSourceService()
        try:
            if mode == "merge":
                result = await service.download_series(video_url, output_dir, series_mode="merge")
            elif mode in {"", "episode"}:
                episode = await self._iqiyi_episode(service, video_url, video_identity)
                result = await service.download_episode(episode, output_dir)
            else:
                raise RuntimeError(f"iQIYI: unsupported series_mode={series_mode!r}")
        except ImportError as exc:
            raise RuntimeError(
                f"iQIYI download failed for job {job_id}: playwright is required to resolve signed media links"
            ) from exc
        except RuntimeError:
            raise
        except Exception as exc:
            raise RuntimeError(f"iQIYI download failed for job {job_id}: {exc}") from exc
        duration = float(result["duration_s"])
        logger.info("download: iQIYI job_id=%s identity=%s duration=%.1fs file=%s",
                    job_id, video_identity or result.get("identity", ""), duration, result["file"])
        return DownloadResult(video_path=result["file"], duration=duration)

    @staticmethod
    def _clean_output_dir(output_dir: str) -> None:
        root = Path(output_dir)
        if not root.exists():
            return
        for child in root.iterdir():
            if child.is_file():
                child.unlink()
            elif child.is_dir():
                import shutil
                shutil.rmtree(child)
        try:
            root.rmdir()
            root.parent.rmdir()
        except OSError:
            pass

    async def _download_bbdown(
        self,
        *,
        video_url: str,
        output_dir: str,
        cookie_path: str | None,
        profile_id: str | None,
        estimated_duration: float | None,
        failures: list[str],
    ) -> str | None:
        from sever.config.static import get_tools_dir

        bbdown_path = get_tools_dir() / "BBDown"
        if not bbdown_path.exists():
            bbdown_path = get_tools_dir() / "BBDown.exe"
        if not bbdown_path.exists():
            logger.debug("download: BBDown not found at %s", bbdown_path)
            return None

        try:
            from sever.workers.downloader.strategies.bbdown import BBDownStrategy

            strategy = BBDownStrategy(
                project_root=str(_PROJECT_ROOT),
                share_dir=str(_PROJECT_ROOT / "data"),
                bbdown_path=str(bbdown_path),
                logger=logger,
            )
            return await strategy.download(
                video_url=video_url,
                output_dir=output_dir,
                cookie_path=cookie_path,
                profile_id=profile_id,
                estimated_duration=estimated_duration,
            )
        except (FileNotFoundError, TimeoutError, OSError) as exc:
            failures.append(f"BBDown: {exc}")
            logger.warning(
                "download: BBDown failed url=%s output_dir=%s: %s",
                video_url, output_dir, exc, exc_info=True,
            )
            return None
        except BilibiliProfileExpiredError as exc:
            # Keep the typed error: recovery has a dedicated profile-swap path
            # for it, and the caller must not keep burning tiers on this cookie.
            logger.warning(
                "download: BBDown expired profile %s for url=%s output_dir=%s",
                getattr(exc, "profile_id", profile_id), video_url, output_dir,
            )
            failures.append(f"BBDown: BilibiliProfileExpiredError profile={getattr(exc, 'profile_id', profile_id)}")
            raise
        except Exception as exc:
            logger.warning("download: BBDown error url=%s output_dir=%s: %s", video_url, output_dir, exc)
            failures.append(f"BBDown: {exc}")
            return None

    async def _download_ytdlp(
        self,
        *,
        job_id: str,
        video_url: str,
        output_dir: str,
        download_type: str,
        cookie_path: str | None,
        profile_id: str | None,
        estimated_duration: float | None,
        failures: list[str],
    ) -> str | None:
        if not cookie_path or not Path(cookie_path).exists():
            logger.warning("download: no valid cookie for yt-dlp, attempting without cookies")
            cookie_path = None

        output_template = os.path.join(output_dir, "%(title).50s.%(ext)s")
        timeout, stall_timeout = self._calculate_timeouts(estimated_duration)

        cmd = self._ytdlp_command(video_url=video_url)
        if cookie_path:
            cmd.extend(["--cookies", cookie_path])
        cmd.extend([
            "-o", output_template,
            "--merge-output-format", "mp4",
            "--write-thumbnail",
            "--convert-thumbnails", "jpg",
            "-f", "bestvideo[height<=1080]+bestaudio/best[height<=1080]/best",
        ])

        playlist_flag = self._playlist_flags().get(download_type)
        if playlist_flag:
            cmd.append(playlist_flag)

        cmd.append(video_url)

        last_error: Exception | None = None
        last_diagnostic: str | None = None
        for attempt in range(2):
            if attempt > 0:
                logger.info("download: yt-dlp retry attempt %d for job %s", attempt + 1, job_id)

            self._last_ytdlp_diagnostic = None
            try:
                video_path = await self._run_ytdlp_with_monitoring(
                    cmd, output_dir, timeout, stall_timeout
                )
            except RuntimeError as exc:
                last_error = exc
                continue
            if video_path:
                return video_path
            last_diagnostic = getattr(self, "_last_ytdlp_diagnostic", None)
            if last_diagnostic:
                last_error = RuntimeError(last_diagnostic)
        if last_error:
            failures.append(f"yt-dlp: {last_error}")
            # Terminal content categories (gone/private/geo) will not change
            # across accounts or tiers. Stop this tier early instead of
            # burning every remaining account on a video that is not there;
            # the caller still records the category in the failure detail.
            if _ytdlp_category(str(last_error)) == "unavailable":
                raise last_error
        return None

    def _playlist_flags(self) -> dict[str, str]:
        return {
            "video": "--no-playlist",
            "short_film": "--no-playlist",
            "playlist": "--yes-playlist",
        }

    _USER_AGENTS = [
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36",
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_5) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36",
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36",
    ]

    def _ytdlp_command(
        self, *, video_url: str | None = None, source_provider: str | None = None
    ) -> list[str]:
        from sever.config.static import get_tools_dir

        local_ytdlp = get_tools_dir() / "yt-dlp"
        if local_ytdlp.exists():
            cmd = [str(local_ytdlp)]
        else:
            cmd = ["yt-dlp"]
        provider = detect_source_provider(video_url or "", source_provider)
        if provider == "iqiyi":
            cmd.extend([
                "--user-agent", IqiyiSourceService.UA,
                "--add-headers", f"Referer:{IqiyiSourceService.REFERER}",
                "--add-headers", "Origin:https://www.iqiyi.com",
            ])
            return cmd
        # BiliBili UA rotation + headers bypass HTTP 412 — leave untouched.
        cmd.extend([
            "--user-agent", random.choice(self._USER_AGENTS),
            "--add-headers", "Referer:https://www.bilibili.com/",
            "--add-headers", "Origin:https://www.bilibili.com",
        ])
        return cmd

    def _download_tool_env(self) -> dict[str, str]:
        from sever.config.static import get_tools_dir

        env = os.environ.copy()
        tools_dir = str(get_tools_dir())
        current_path = env.get("PATH", "")
        env["PATH"] = os.pathsep.join([tools_dir, current_path]) if current_path else tools_dir
        return env

    def _tool_command(self, name: str) -> str:
        from sever.config.static import get_tools_dir

        local_tool = get_tools_dir() / name
        if local_tool.exists():
            return str(local_tool)
        return name

    async def _download_browser(
        self,
        *,
        video_url: str,
        output_dir: str,
        download_type: str,
        cookie_path: str | None,
        profile_id: str | None,
        estimated_duration: float | None,
        failures: list[str],
    ) -> str | None:
        try:
            if DrissionPageNetworkStrategy is None:
                raise ImportError("DrissionPageNetworkStrategy import failed")

            strategy = DrissionPageNetworkStrategy(
                project_root=str(_PROJECT_ROOT),
                share_dir=str(_PROJECT_ROOT / "data"),
                logger=logger,
            )
            result = await strategy.download(
                video_url=video_url,
                output_dir=output_dir,
                cookie_path=cookie_path,
                estimated_duration=estimated_duration,
                download_type=download_type,
            )
            if not result:
                failures.append("Browser: no downloadable media stream captured")
            return result
        except ImportError as exc:
            failures.append(f"Browser: DrissionPage network strategy not available: {exc}")
            logger.debug("download: DrissionPage network strategy not available", exc_info=True)
            return None
        except (FileNotFoundError, TimeoutError, OSError) as exc:
            failures.append(f"Browser: {exc}")
            logger.warning(
                "download: Browser strategy failed url=%s output_dir=%s: %s",
                video_url, output_dir, exc, exc_info=True,
            )
            return None
        except Exception:
            logger.exception("download: unexpected Browser strategy error url=%s output_dir=%s", video_url, output_dir)
            raise

    async def _run_ytdlp_with_monitoring(
        self,
        cmd: list[str],
        output_dir: str,
        timeout: int,
        stall_timeout: int,
    ) -> str | None:
        import time

        try:
            process = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=self._download_tool_env(),
            )

            last_activity = time.monotonic()
            start_time = time.monotonic()
            progress_seen = False
            stderr_diagnostic = _YtdlpDiagnosticCapture()
            stdout_diagnostic = _YtdlpDiagnosticCapture()

            async def read_stderr() -> None:
                nonlocal last_activity, progress_seen
                assert process.stderr is not None
                while True:
                    chunk = await process.stderr.read(1024)
                    if not chunk:
                        break
                    decoded = chunk.decode("utf-8", errors="replace")
                    stderr_diagnostic.feed(decoded)
                    if decoded.strip():
                        last_activity = time.monotonic()
                    if "%" in decoded and "ETA" in decoded:
                        progress_seen = True
                        last_activity = time.monotonic()

            async def read_stdout() -> None:
                nonlocal last_activity, progress_seen
                assert process.stdout is not None
                while True:
                    chunk = await process.stdout.read(1024)
                    if not chunk:
                        break
                    decoded = chunk.decode("utf-8", errors="replace")
                    stdout_diagnostic.feed(decoded)
                    if decoded.strip():
                        last_activity = time.monotonic()
                    if "%" in decoded and "ETA" in decoded:
                        progress_seen = True
                        last_activity = time.monotonic()

            stderr_task = asyncio.create_task(read_stderr())
            stdout_task = asyncio.create_task(read_stdout())

            try:
                try:
                    while process.returncode is None:
                        elapsed = time.monotonic() - start_time
                        stall_elapsed = time.monotonic() - last_activity
                        effective_stall = stall_timeout * 2 if progress_seen else stall_timeout

                        if stall_elapsed > effective_stall:
                            logger.warning("download: yt-dlp stalled for %.0fs — killing", stall_elapsed)
                            try:
                                process.kill()
                            except ProcessLookupError:
                                pass
                            await process.wait()
                            return None

                        if elapsed > timeout:
                            logger.warning("download: yt-dlp exceeded timeout %ds — killing", timeout)
                            try:
                                process.kill()
                            except ProcessLookupError:
                                pass
                            await process.wait()
                            return None

                        try:
                            await asyncio.wait_for(process.wait(), timeout=1.0)
                        except asyncio.TimeoutError:
                            pass

                    await stderr_task
                    await stdout_task

                except Exception as exc:
                    logger.error("download: method=yt-dlp category=monitor evidence=Monitor failed")
                    stderr_task.cancel()
                    stdout_task.cancel()
                    try:
                        process.kill()
                    except ProcessLookupError:
                        pass
                    except Exception:
                        logger.error("download: method=yt-dlp category=monitor evidence=Failed to kill process")
                    try:
                        await process.wait()
                    except Exception:
                        pass
                    raise RuntimeError("yt-dlp monitor failed") from exc
            finally:
                if process.returncode is None:
                    try:
                        process.kill()
                    except ProcessLookupError:
                        pass
                    await process.wait()
                if not stderr_task.done():
                    stderr_task.cancel()
                if not stdout_task.done():
                    stdout_task.cancel()
                await asyncio.gather(stderr_task, stdout_task, return_exceptions=True)

            if process.returncode != 0:
                diagnostic = stderr_diagnostic.finish() or stdout_diagnostic.finish()
                if diagnostic is None:
                    diagnostic = "category=unknown evidence=No terminal ERROR line (raw output withheld)"
                provider = detect_source_provider(cmd[-1] if cmd else "")
                logger.error(
                    "download: method=yt-dlp provider=%s exit_code=%d %s",
                    provider, process.returncode, diagnostic,
                )
                # Preserve the fixed category for the caller while keeping this
                # helper's historical contract for direct callers/tests that
                # expect a soft None on tool failure.
                self._last_ytdlp_diagnostic = diagnostic
                return None

            return self._find_video_file(output_dir)

        except FileNotFoundError as exc:
            raise RuntimeError("yt-dlp is required for download fallback but was not found on PATH") from exc
        except (TimeoutError, OSError) as exc:
            logger.warning("download: method=yt-dlp process failed %s", _safe_ytdlp_cause(str(exc)))
            return None
        except Exception:
            logger.error("download: method=yt-dlp category=unknown evidence=Unexpected tool error")
            raise

    def _find_video_file(self, directory: str) -> str | None:
        extensions = {".mp4", ".mkv", ".flv", ".webm"}
        root = Path(directory)
        if not root.exists():
            return None
        candidates = [
            str(p) for p in root.rglob("*")
            if p.is_file() and p.suffix.lower() in extensions
        ]
        if not candidates:
            return None
        candidates.sort(key=os.path.getmtime, reverse=True)
        return candidates[0]

    async def _get_video_duration(self, video_path: str) -> float:
        try:
            cmd = [
                self._tool_command("ffprobe"), "-v", "error",
                "-show_entries", "stream=codec_type,duration:format=duration",
                "-of", "json",
                video_path,
            ]
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=self._download_tool_env(),
            )
            try:
                stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=10)
            except Exception:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
                await proc.wait()
                raise
            if proc.returncode != 0:
                raise RuntimeError(
                    f"ffprobe failed for {video_path}: {stderr.decode(errors='replace')[:300]}"
                )
            raw = stdout.decode().strip()
            if raw.startswith("{"):
                import json as _json
                meta = _json.loads(raw)
                streams = meta.get("streams", [])
                video_streams = [
                    s for s in streams
                    if s.get("codec_type") == "video"
                    and not bool((s.get("disposition") or {}).get("attached_pic", 0))
                ]
                audio_streams = [s for s in streams if s.get("codec_type") == "audio"]
                if not video_streams:
                    raise RuntimeError(f"Downloaded video {video_path} has no video stream")
                v_dur = max((float(s.get("duration") or 0.0) for s in video_streams), default=0.0)
                a_dur = max((float(s.get("duration") or 0.0) for s in audio_streams), default=0.0)
                fmt_dur = float(meta.get("format", {}).get("duration") or 0.0)
                # Attached-cover video streams may advertise container duration;
                # never use them to assess the actual moving-picture stream.
                container_dur = max(fmt_dur, a_dur)
                if v_dur > 0 and container_dur > 0 and (container_dur - v_dur) > 15.0:
                    if v_dur >= 60.0:
                        trimmed_tmp = f"{video_path}.trim.mp4"
                        trim_proc = await asyncio.create_subprocess_exec(
                            self._tool_command("ffmpeg"),
                            "-i", video_path,
                            "-t", f"{v_dur:.2f}",
                            "-c", "copy",
                            "-y", trimmed_tmp,
                            stdout=asyncio.subprocess.PIPE,
                            stderr=asyncio.subprocess.PIPE,
                        )
                        await trim_proc.communicate()
                        if trim_proc.returncode == 0 and os.path.exists(trimmed_tmp) and os.path.getsize(trimmed_tmp) > 1024:
                            os.replace(trimmed_tmp, video_path)
                            logger.info("download: trimmed trailing audio to match video duration: %.1fs", v_dur)
                            return v_dur
                    raise RuntimeError(
                        f"Downloaded video {video_path} moving video stream shorter than container: "
                        f"video={v_dur:.1f}s vs container={container_dur:.1f}s"
                    )
                return v_dur if v_dur > 0 else container_dur
            return float(raw)
        except FileNotFoundError:
            return await self._get_video_duration_with_ffmpeg(video_path)
        except (asyncio.TimeoutError, ValueError) as exc:
            raise RuntimeError(f"Could not read duration for downloaded video {video_path}") from exc

    async def _get_video_duration_with_ffmpeg(self, video_path: str) -> float:
        try:
            proc = await asyncio.create_subprocess_exec(
                self._tool_command("ffmpeg"),
                "-i",
                video_path,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=self._download_tool_env(),
            )
            try:
                _stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=10)
            except Exception:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
                await proc.wait()
                raise
        except FileNotFoundError as exc:
            raise RuntimeError("ffprobe or ffmpeg is required to validate downloaded video duration") from exc
        except asyncio.TimeoutError as exc:
            raise RuntimeError(f"Could not read duration for downloaded video {video_path}") from exc

        match = re.search(r"Duration: (\d+):(\d+):(\d+(?:\.\d+)?)", stderr.decode(errors="replace"))
        if not match:
            raise RuntimeError(f"Could not read duration for downloaded video {video_path}")
        hours, minutes, seconds = match.groups()
        return int(hours) * 3600 + int(minutes) * 60 + float(seconds)

    def _validate_duration(
        self,
        job_id: str,
        duration: float,
        estimated_duration: float | None,
    ) -> None:
        if 0 < duration < _MIN_VIDEO_DURATION:
            raise RuntimeError(
                f"Downloaded video too short ({duration:.1f}s < {_MIN_VIDEO_DURATION}s) "
                f"for job {job_id} — possibly a trailer or corrupted download"
            )
        # Downloaded partial previews/parts observed at 6–43% of the metadata
        # duration, so >=600s alone is not proof of a full episode. Require at
        # least half of the resolved page duration at every length.
        if (
            estimated_duration
            and estimated_duration > 0
            and duration > 0
            and duration < max(float(_MIN_VIDEO_DURATION), float(estimated_duration) * 0.5)
        ):
            raise RuntimeError(
                f"Downloaded video too short ({duration:.1f}s vs estimated {estimated_duration:.0f}s) "
                f"for job {job_id} — possibly preview, wrong page or corrupted download"
            )

    def _calculate_timeouts(self, estimated_duration: float | None) -> tuple[int, int]:
        if not estimated_duration or estimated_duration <= 0:
            estimated_duration = 600

        duration_minutes = estimated_duration / 60.0
        base = 120 + int(duration_minutes * 60)
        total_timeout = max(300, min(1800, int(base * 1.5)))
        stall_timeout = 60
        return total_timeout, stall_timeout
