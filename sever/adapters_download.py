from __future__ import annotations

import asyncio
import logging
import math
import os
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger(__name__)

_PROJECT_ROOT = Path(__file__).resolve().parents[1]
_COOKIES_DIR = _PROJECT_ROOT / "data" / "cookies"
_MIN_VIDEO_DURATION = 60
_MIN_DURATION_RATIO = 0.50
_MIN_DURATION_GAP = 180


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
    ) -> DownloadResult:
        os.makedirs(output_dir, exist_ok=True)

        if not cookie_path and profile_id:
            from sever.services.bilibili_service import BilibiliService
            from sever.data.db import BilibiliAccountDB
            
            account = BilibiliAccountDB.get(int(profile_id))
            if account:
                cookie_path = BilibiliService().get_cookie_path(account)

        failures: list[str] = []
        video_path = None
        if "bilibili.com" in video_url or "BV" in video_url:
            video_path = await self._download_bbdown(
                video_url=video_url,
                output_dir=output_dir,
                cookie_path=cookie_path,
                profile_id=profile_id,
                estimated_duration=estimated_duration,
                failures=failures,
            )
            if video_path:
                logger.info("download: BBDown success job_id=%s", job_id)

        if not video_path:
            video_path = await self._download_ytdlp(
                job_id=job_id,
                video_url=video_url,
                output_dir=output_dir,
                download_type=download_type,
                cookie_path=cookie_path,
                profile_id=profile_id,
                estimated_duration=estimated_duration,
                failures=failures,
            )
            if video_path:
                logger.info("download: yt-dlp success job_id=%s", job_id)

        if not video_path:
            video_path = await self._download_browser(
                video_url=video_url,
                output_dir=output_dir,
                download_type=download_type,
                cookie_path=cookie_path,
                profile_id=profile_id,
                estimated_duration=estimated_duration,
            )
            if video_path:
                logger.info("download: Browser strategy success job_id=%s", job_id)

        if not video_path:
            detail = "; ".join(failures) if failures else "no strategy produced a video file"
            raise RuntimeError(f"All download strategies failed for job {job_id}: {detail}")

        duration = await self._get_video_duration(video_path)
        logger.info("download: job_id=%s duration=%.1fs video=%s", job_id, duration, video_path)
        self._validate_duration(job_id, duration, estimated_duration)
        return DownloadResult(video_path=video_path, duration=duration)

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
        except Exception:
            logger.exception("download: unexpected BBDown error url=%s output_dir=%s", video_url, output_dir)
            raise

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

        cmd = ["yt-dlp"]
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

        for attempt in range(2):
            if attempt > 0:
                logger.info("download: yt-dlp retry attempt %d for job %s", attempt + 1, job_id)

            video_path = await self._run_ytdlp_with_monitoring(
                cmd, output_dir, timeout, stall_timeout
            )
            if video_path:
                return video_path
        return None

    def _playlist_flags(self) -> dict[str, str]:
        return {
            "video": "--no-playlist",
            "short_film": "--no-playlist",
            "playlist": "--yes-playlist",
        }

    async def _download_browser(
        self,
        *,
        video_url: str,
        output_dir: str,
        download_type: str,
        cookie_path: str | None,
        profile_id: str | None,
        estimated_duration: float | None,
    ) -> str | None:
        try:
            from sever.workers.downloader.strategies.browser import DrissionPageStrategy

            strategy = DrissionPageStrategy(
                project_root=str(_PROJECT_ROOT),
                share_dir=str(_PROJECT_ROOT / "data"),
                logger=logger,
            )
            return await strategy.download(
                video_url=video_url,
                output_dir=output_dir,
                cookie_path=cookie_path,
                estimated_duration=estimated_duration,
                download_type=download_type,
            )
        except ImportError:
            failures.append("Browser: DrissionPage strategy not available")
            logger.debug("download: DrissionPage strategy not available")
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
            )

            last_activity = time.monotonic()
            start_time = time.monotonic()
            progress_seen = False
            captured_stderr: list[str] = []

            async def read_stderr() -> None:
                nonlocal last_activity, progress_seen
                assert process.stderr is not None
                while True:
                    chunk = await process.stderr.read(1024)
                    if not chunk:
                        break
                    decoded = chunk.decode("utf-8", errors="replace")
                    if decoded.strip():
                        last_activity = time.monotonic()
                        captured_stderr.append(decoded)
                    if "%" in decoded and "ETA" in decoded:
                        progress_seen = True
                        last_activity = time.monotonic()

            async def read_stdout() -> None:
                assert process.stdout is not None
                while True:
                    chunk = await process.stdout.read(1024)
                    if not chunk:
                        break

            stderr_task = asyncio.create_task(read_stderr())
            stdout_task = asyncio.create_task(read_stdout())

            try:
                while process.returncode is None:
                    elapsed = time.monotonic() - start_time
                    stall_elapsed = time.monotonic() - last_activity
                    effective_stall = stall_timeout * 2 if progress_seen else stall_timeout

                    if stall_elapsed > effective_stall:
                        logger.warning("download: yt-dlp stalled for %.0fs — killing", stall_elapsed)
                        process.kill()
                        return None

                    if elapsed > timeout:
                        logger.warning("download: yt-dlp exceeded timeout %ds — killing", timeout)
                        process.kill()
                        return None

                    try:
                        await asyncio.wait_for(process.wait(), timeout=1.0)
                    except asyncio.TimeoutError:
                        pass

                await stderr_task
                await stdout_task

            except Exception as exc:
                logger.exception("download: yt-dlp monitor failed output_dir=%s cmd=%r", output_dir, cmd)
                stderr_task.cancel()
                stdout_task.cancel()
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
                except Exception:
                    logger.exception("download: failed to kill yt-dlp after monitor error output_dir=%s", output_dir)
                raise RuntimeError("yt-dlp monitor failed") from exc

            if process.returncode != 0:
                stderr_text = "".join(captured_stderr)
                logger.error(
                    "download: yt-dlp exit code %d stderr=%s",
                    process.returncode, stderr_text[:300],
                )
                return None

            return self._find_video_file(output_dir)

        except FileNotFoundError as exc:
            raise RuntimeError("yt-dlp is required for download fallback but was not found on PATH") from exc
        except (TimeoutError, OSError) as exc:
            logger.warning("download: yt-dlp process failed output_dir=%s cmd=%r: %s", output_dir, cmd, exc, exc_info=True)
            return None
        except Exception:
            logger.exception("download: unexpected yt-dlp error output_dir=%s cmd=%r", output_dir, cmd)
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
                "ffprobe", "-v", "error",
                "-show_entries", "format=duration",
                "-of", "default=noprint_wrappers=1:nokey=1",
                video_path,
            ]
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=10)
            if proc.returncode != 0:
                raise RuntimeError(
                    f"ffprobe failed for {video_path}: {stderr.decode(errors='replace')[:300]}"
                )
            return float(stdout.decode().strip())
        except FileNotFoundError as exc:
            raise RuntimeError("ffprobe is required to validate downloaded video duration") from exc
        except (asyncio.TimeoutError, ValueError) as exc:
            raise RuntimeError(f"Could not read duration for downloaded video {video_path}") from exc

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

        if estimated_duration and estimated_duration > 0:
            ratio = duration / estimated_duration
            gap = estimated_duration - duration
            if ratio < _MIN_DURATION_RATIO and gap > _MIN_DURATION_GAP:
                raise RuntimeError(
                    f"Downloaded video suspiciously short: {duration:.1f}s vs "
                    f"expected {estimated_duration:.1f}s (ratio={ratio:.2f}) "
                    f"for job {job_id}"
                )

    def _calculate_timeouts(self, estimated_duration: float | None) -> tuple[int, int]:
        if not estimated_duration or estimated_duration <= 0:
            estimated_duration = 600

        duration_minutes = estimated_duration / 60.0
        base = 120 + int(duration_minutes * 60)
        total_timeout = max(300, min(5400, int(base * 1.5)))
        stall_timeout = 60
        return total_timeout, stall_timeout
