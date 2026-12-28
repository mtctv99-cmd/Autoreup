"""PublishWorker — Đưa final video vào hệ thống đăng tải (drop folder)."""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timezone
from dataclasses import dataclass
from pathlib import Path
from typing import Any, List

from sever.config.static import get_tiktok_max_video_seconds, get_tiktok_min_video_seconds
from sever.core.enums import JobStatus, StageState, TERMINAL_JOB_STATUSES
from sever.core.ffmpeg import FFmpegRunner
from sever.core.keys import lang_field, series_episodes_key
from sever.core.stage_readiness import StageNotReadyError, StageReadiness
from sever.core.stage_worker_base import StageWorkerBase
from sever.core.transitions import InvalidTransitionError
from sever.services.publish_service import PublishService
from sever.services.thumbnail_service import ThumbnailRequest, ThumbnailService
from sever.services.thumbnail_vision_service import detect_thumbnail_text_box
from sever.telemetry.client import track
from sever.data.db import BrowserProfilesDB
from sever.workers.publish_bridge import get_upload_target

logger = logging.getLogger(__name__)


class PublishOrderBlocked(RuntimeError):
    pass


@dataclass
class PublishInput:
    job_id: str
    video_path: str
    title: str
    target_channels: list[str]
    platform: str
    description: str
    tags: List[str]
    source_url: str
    thumbnail_path: str
    upload_immediately: bool
    series_key: str
    episode_number: int | None
    content_type: str
    output_dir: str
    language: str = "vi"
    ai_thumbnail_path: str = ""

@dataclass
class PublishOutput:
    job_id: str
    published_dirs: List[str]
    language: str = "vi"

class PublishWorker(StageWorkerBase):
    # Retrying publish cannot create missing destinations. A DONE final with a
    # missing artifact is NOT permanent here: deferring it lets recovery roll
    # back to final_concat and recreate the artifact within its budget.
    _PERMANENT_ERROR_MARKERS = (
        "Upload target not found",
        "no target_channels configured",
    )

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._service = PublishService()
        self._thumbnail_service = ThumbnailService(vision_detector=detect_thumbnail_text_box)
        self._ffmpeg = FFmpegRunner()
        # Retained for tests overriding the legacy delay knob; the worker no
        # longer sleeps on PublishOrderBlocked — recovery drives the wait.
        self._order_block_delay_seconds = 0

    async def handle_controlled_error(self, item: dict, error: Exception) -> None:
        if isinstance(error, StageNotReadyError) and error.stage == "publish":
            # A queued publish can outlive a final reset. Wait for final ownership
            # without spending retries or setting the series-only dependency flag.
            job_id = item["job_id"]
            language = str(item.get("language") or "vi").strip().lower() or "vi"
            try:
                deferred = await self._blackboard.set_stage_state(
                    job_id, "publish", StageState.RUNNING, StageState.RETRY_SCHEDULED,
                    language=language,
                )
                if deferred:
                    await self._blackboard.set_job_fields(job_id, {
                        "error_code": "StageNotReadyError",
                        "error_message": str(error)[:200],
                    })
            finally:
                await self._inflight.release(self.stage, item.get("item_id", job_id))
            return
        if isinstance(error, PublishOrderBlocked):
            try:
                job_id = item.get("job_id", "")
                item_id = item.get("item_id", job_id)
                # Recovery-driven dependency wait: roll publish_state RUNNING → RETRY_SCHEDULED
                # via CAS, persist the dependency target on the job hash, and let the
                # recovery worker promote the job back into queue:publish once the
                # earlier episode is uploaded. The worker no longer sleeps or
                # re-enqueues itself — that ownership belongs to recovery.
                # Defer CAS must target the language-suffixed publish field for
                # non-vi items; the base field belongs to the vi/default lane.
                cas_ok = False
                try:
                    cas_ok = await self._blackboard.set_stage_state(
                        job_id,
                        "publish",
                        StageState.RUNNING,
                        StageState.RETRY_SCHEDULED,
                        language=item.get("language") or "vi",
                    )
                    if not cas_ok:
                        cas_ok = await self._blackboard.set_stage_state(
                            job_id,
                            "publish",
                            StageState.PENDING,
                            StageState.RETRY_SCHEDULED,
                            language=item.get("language") or "vi",
                        )
                except Exception as exc:
                    logger.debug("publish_worker: set_stage_state failed for %s: %s", job_id, exc)

                if not cas_ok:
                    logger.debug(
                        "publish_worker: defer CAS missed for job %s — state diverged",
                        job_id,
                    )
                    return
                target_id = None
                target_episode = None
                try:
                    target_id, target_episode = await self._resolve_block_target(item, error)
                except Exception as exc:
                    logger.debug("publish_worker: failed to resolve block target for %s: %s", job_id, exc)

                now_iso = datetime.now(tz=timezone.utc).isoformat()
                waiting_fields: dict[str, str] = {
                    "error_code": type(error).__name__,
                    "error_message": str(error)[:200],
                    "waiting_for_dependency": "true",
                    "waiting_for_reason": "series_order",
                    "waiting_since": now_iso,
                }
                if target_id:
                    waiting_fields["waiting_for_job_id"] = str(target_id)
                if target_episode is not None:
                    waiting_fields["waiting_for_episode"] = str(target_episode)
                try:
                    await self._blackboard.set_job_fields(job_id, waiting_fields)
                except Exception as exc:
                    logger.warning("publish_worker: failed to set waiting fields for job %s: %s", job_id, exc)

                logger.info(
                    "publish_worker: job %s waiting for dependency %s (episode=%s) — pending prior episode completion",
                    job_id,
                    target_id or "<unknown>",
                    target_episode if target_episode is not None else "?",
                )
            except Exception as exc:
                logger.warning(
                    "publish_worker: safe handle_controlled_error caught exception on PublishOrderBlocked for %s: %s",
                    item.get("job_id", ""), exc,
                )
            finally:
                await self._inflight.release(self.stage, item.get("item_id", item.get("job_id", "")))
            return
        await super().handle_controlled_error(item, error)

    async def _resolve_block_target(
        self,
        item: dict,
        error: PublishOrderBlocked,
    ) -> tuple[str | None, int | None]:
        """Best-effort lookup of the earliest blocking episode for *item*."""
        attached = getattr(error, "target", None)
        if isinstance(attached, tuple) and len(attached) == 2:
            target_id, target_episode = attached
            return target_id, target_episode
        try:
            stage_input = await self.load_input(item)
            return await self._find_unready_earlier_series_episode(stage_input)
        except Exception:  # pragma: no cover - defensive: caller already failed
            return None, None

    async def load_input(self, item: dict) -> PublishInput:
        job_id = item["job_id"]
        language = str(item.get("language") or "vi").strip().lower() or "vi"
        job_data = await self._blackboard.get_job_fields(job_id)

        video_field = lang_field("final_video_path", language)
        video_path = job_data.get(video_field) or ""

        title_field = lang_field("translated_title", language)
        title = job_data.get(title_field) or job_data.get("translated_title") or job_data.get("title", "Untitled")
        output_dir = job_data.get("output_dir", "")
        ai_thumb_field = lang_field("ai_thumbnail_path", language)
        ai_thumbnail_path = str(job_data.get(ai_thumb_field) or "").strip()
        if not ai_thumbnail_path and output_dir:
            thumb_name = "ai_thumbnail.jpg" if language == "vi" else f"ai_thumbnail_{language}.jpg"
            candidate_ai = Path(output_dir) / thumb_name
            if candidate_ai.exists():
                ai_thumbnail_path = str(candidate_ai)

        return PublishInput(
            job_id=job_id,
            video_path=video_path,
            title=title,
            target_channels=self._parse_list(job_data.get("target_channels") or "[]"),
            platform=job_data.get("platform", "youtube"),
            description=job_data.get("description", ""),
            tags=self._parse_list(job_data.get("tags") or "[]"),
            source_url=job_data.get("source_url", ""),
            thumbnail_path=self._thumbnail_path(job_data),
            upload_immediately=self._parse_bool(job_data.get("upload_immediately")),
            series_key=job_data.get("series_key") or job_data.get("source_id") or "",
            episode_number=self._parse_episode_number(job_data.get("episode_number")),
            content_type=self._content_type(job_data),
            output_dir=output_dir,
            language=language,
            ai_thumbnail_path=ai_thumbnail_path,
        )

    async def validate_preconditions(self, stage_input: PublishInput) -> None:
        job_data = await self._blackboard.get_job_fields(stage_input.job_id)
        language = str(stage_input.language or "vi").strip().lower() or "vi"
        final_state_field = lang_field("final_concat_state", language)
        if job_data.get(final_state_field) != StageState.DONE.value:
            raise StageNotReadyError("publish", StageReadiness(
                ready=False,
                reason=f"{final_state_field} must be done before publishing",
                missing=(final_state_field,),
            ))

        # Use the artifact from the same snapshot as final DONE. Final may have
        # completed or been replaced since load_input; another language is never
        # a fallback for this lane.
        video_field = lang_field("final_video_path", language)
        stage_input.video_path = job_data.get(video_field) or ""
        if not stage_input.video_path:
            # Final claims DONE but its artifact pointer is gone. Defer (no
            # retry spend) so recovery can roll back to final_concat instead
            # of terminal-failing the whole job here.
            raise StageNotReadyError("publish", StageReadiness(
                ready=False,
                reason=f"{video_field} is missing although {final_state_field} is done",
                missing=(video_field,),
            ))
        if not Path(stage_input.video_path).is_file():
            raise StageNotReadyError("publish", StageReadiness(
                ready=False,
                reason=f"final video file not found: {stage_input.video_path}",
                missing=(video_field,),
            ))
        if not await self._ffmpeg.has_video_stream(stage_input.video_path):
            raise StageNotReadyError("publish", StageReadiness(
                ready=False, reason=f"invalid final media: {video_field}", missing=(video_field,),
            ))
        if not stage_input.target_channels:
            # Empty target_channels must NOT fall through to a DONE state:
            # nothing would write manifests, the upload queue never sees the
            # video, and recovery treats done as complete — the render would
            # silently never be uploaded. Fail so recovery/retry can pick it
            # up once channels are configured.
            raise ValueError(
                f"no target_channels configured for job {stage_input.job_id} — "
                "configure publish channels before uploading"
            )

        if str(job_data.get("translation_degraded", "")).lower() in ("true", "1", "yes"):
            reason = job_data.get("degraded_reason", "contains untranslated Chinese text or passthrough segments")
            raise RuntimeError(
                f"Publish blocked: job {stage_input.job_id} is marked translation_degraded ({reason}). "
                "Automatic publishing of untranslated/corrupt content is prohibited."
            )
        target_id, target_episode = await self._find_unready_earlier_series_episode(stage_input)
        if target_id is not None:
            blocker = PublishOrderBlocked(
                f"Earlier series episode {target_id} (ep={target_episode}) is not ready for upload"
            )
            blocker.target = (target_id, target_episode)  # type: ignore[attr-defined]
            raise blocker

    async def execute_stage(self, stage_input: PublishInput) -> PublishOutput:
        published_dirs = []

        if not stage_input.target_channels and stage_input.thumbnail_path:
            await self._prepare_thumbnail(stage_input, stage_input.platform)

        targets = await self._resolved_targets(stage_input)
        if stage_input.content_type == "short_film":
            tiktok_targets, full_series_targets = self._split_short_film_targets(stage_input, targets)
            tiktok_targets = await self._drop_short_tiktok_targets(stage_input, tiktok_targets)
            for channel_id, target in tiktok_targets:
                published_dirs.append(await self._write_manifest_for_target(stage_input, channel_id, target))
            if full_series_targets:
                # k dc thiếu tập: full_series chỉ publish khi đủ tập.
                # Đợi final_concat tạo file series trước — defer thay vì
                # ghi 0 manifests và đánh DONE giả (gây deadlock series).
                full_dirs = await self._write_full_series_manifests(stage_input, full_series_targets)
                if not full_dirs:
                    # Tiktok part (nếu có) đã ghi, nhưng full_series chưa sẵn:
                    # để publish retry sau khi final_concat xong, không DONE rỗng.
                    if published_dirs:
                        return PublishOutput(job_id=stage_input.job_id, published_dirs=published_dirs, language=stage_input.language)
                    blocker = PublishOrderBlocked(
                        f"full_series not ready for series {stage_input.series_key} lang={stage_input.language}"
                    )
                    blocker.target = (stage_input.series_key, stage_input.episode_number)  # type: ignore[attr-defined]
                    raise blocker
                published_dirs.extend(full_dirs)
            return PublishOutput(job_id=stage_input.job_id, published_dirs=published_dirs, language=stage_input.language)

        for channel_id, target in targets:
            platform = self._target_platform(target, stage_input)
            if platform == "tiktok":
                try:
                    dur = await self._ffmpeg.get_duration(stage_input.video_path)
                    short_reason = self._tiktok_skip_reason(dur)
                    if short_reason == "too_short":
                        logger.warning(
                            "publish_worker: skipping TikTok target %s for job %s — video duration %.1fs below TikTok minimum %.0fs",
                            channel_id, stage_input.job_id, dur, get_tiktok_min_video_seconds(),
                        )
                        await self._record_skipped_target(stage_input.job_id, channel_id)
                        continue
                    tiktok_limit = get_tiktok_max_video_seconds()
                    if dur > tiktok_limit:
                        logger.warning(
                            "publish_worker: skipping TikTok target %s for job %s — video duration %.1fs exceeds TikTok limit %.0fs",
                            channel_id, stage_input.job_id, dur, tiktok_limit,
                        )
                        # Record the skip so upload aggregation does not wait
                        # forever for a manifest this channel will never get.
                        await self._record_skipped_target(stage_input.job_id, channel_id)
                        continue
                except Exception as dur_exc:
                    logger.debug("publish_worker: duration probe error for %s: %s", stage_input.video_path, dur_exc)
            published_dirs.append(await self._write_manifest_for_target(stage_input, channel_id, target))

        return PublishOutput(job_id=stage_input.job_id, published_dirs=published_dirs, language=stage_input.language)

    @staticmethod
    def _tiktok_skip_reason(duration: float) -> str:
        """Return 'too_short' / 'too_long' / '' for a TikTok target."""
        if duration > get_tiktok_max_video_seconds():
            return "too_long"
        if 0 < duration < get_tiktok_min_video_seconds():
            return "too_short"
        return ""

    async def _drop_short_tiktok_targets(
        self,
        stage_input: PublishInput,
        tiktok_targets: list[tuple[str, dict[str, Any]]],
    ) -> list[tuple[str, dict[str, Any]]]:
        if not tiktok_targets:
            return []
        try:
            duration = await self._ffmpeg.get_duration(stage_input.video_path)
        except Exception as exc:
            logger.debug("publish_worker: duration probe error for %s: %s", stage_input.video_path, exc)
            return tiktok_targets
        if self._tiktok_skip_reason(duration) != "too_short":
            return tiktok_targets
        kept = []
        for channel_id, _target in tiktok_targets:
            logger.warning(
                "publish_worker: skipping TikTok target %s for job %s — video duration %.1fs below TikTok minimum %.0fs",
                channel_id, stage_input.job_id, duration, get_tiktok_min_video_seconds(),
            )
            await self._record_skipped_target(stage_input.job_id, channel_id)
        return kept

    async def _record_skipped_target(self, job_id: str, channel_id: str) -> None:
        try:
            job_fields = await self._blackboard.get_job_fields(job_id)
            try:
                skipped = json.loads(job_fields.get("publish_skipped_channels") or "[]")
            except (TypeError, json.JSONDecodeError):
                skipped = []
            if not isinstance(skipped, list):
                skipped = []
            if channel_id not in skipped:
                skipped.append(channel_id)
                await self._blackboard.set_job_fields(
                    job_id, {"publish_skipped_channels": json.dumps(skipped)},
                )
        except Exception as exc:
            logger.debug("publish_worker: failed to record skipped target %s: %s", channel_id, exc)

    async def _resolved_targets(self, stage_input: PublishInput) -> list[tuple[str, dict[str, Any]]]:
        targets = []
        missing: list[str] = []
        seen_targets: set[tuple[str, str]] = set()
        for channel_id in stage_input.target_channels:
            target = await get_upload_target(channel_id)
            if target is None:
                # A stale channel id must not sink a job that still has a
                # valid destination (prod: ["yt-default", <FB page>] failed the
                # whole publish because the legacy default no longer exists).
                missing.append(channel_id)
                continue
            if str(target.get("language") or "vi").lower() == stage_input.language.lower():
                platform = str(target.get("platform") or "").lower()
                target_identity = str(target.get("page_target") or target.get("page_id") or channel_id).strip().lower()
                target_key = (platform, target_identity)
                if target_key not in seen_targets:
                    seen_targets.add(target_key)
                    targets.append((channel_id, target))
        if missing:
            logger.warning(
                "publish_worker: job %s has unknown target(s) %s — skipping",
                stage_input.job_id, missing,
            )
            for channel_id in missing:
                await self._record_skipped_target(stage_input.job_id, channel_id)
        if not targets and missing:
            raise ValueError(f"Upload target not found: {', '.join(missing)}")
        return targets

    def _split_short_film_targets(
        self,
        stage_input: PublishInput,
        targets: list[tuple[str, dict[str, Any]]],
    ) -> tuple[list[tuple[str, dict[str, Any]]], list[tuple[str, dict[str, Any]]]]:
        tiktok_targets = []
        full_series_targets = []
        for channel_id, target in targets:
            if self._target_platform(target, stage_input) == "tiktok":
                tiktok_targets.append((channel_id, target))
            else:
                full_series_targets.append((channel_id, target))
        return tiktok_targets, full_series_targets

    def _target_platform(self, target: dict[str, Any], stage_input: PublishInput) -> str:
        return str(target.get("platform") or stage_input.platform).lower()

    async def _write_manifest_for_target(
        self,
        stage_input: PublishInput,
        channel_id: str,
        target: dict[str, Any],
        *,
        job_id: str | None = None,
        video_path: str | None = None,
        artifact_kind: str = "final",
        episode_number: int | None | object = ...,
    ) -> str:
        platform = self._target_platform(target, stage_input)
        thumbnail_path = ""
        if platform == "youtube" and stage_input.ai_thumbnail_path and Path(stage_input.ai_thumbnail_path).exists():
            thumbnail_path = stage_input.ai_thumbnail_path
        platform_metadata = {}
        if platform == "tiktok":
            platform_metadata = {
                key: target.get(key)
                for key in ("browser_profile_id",)
                if target.get(key)
            }
        if platform == "facebook":
            platform_metadata = {
                key: str(target.get(key) or "")
                for key in (
                    "page_target",
                    "parent_profile_id",
                    "browser_profile_id",
                    "facebook_role",
                    "page_id",
                    "page_name",
                    "page_url",
                )
                if target.get(key)
            }
        logger.info("publish_worker: queueing final video for channel %s", channel_id)
        fb_parent_path = ""
        if platform == "facebook" and target.get("parent_profile_id"):
            parent = BrowserProfilesDB.get(str(target["parent_profile_id"]))
            if parent:
                fb_parent_path = str(parent.get("path") or parent.get("profile_path") or parent.get("config", {}).get("profile_path") or "")
        resolved_profile_path = fb_parent_path or str(target.get("profile_path") or f"{platform}/{channel_id}")
        language = str(target.get("language") or "vi")
        return await asyncio.to_thread(
            self._service.write_manifest,
            job_id=job_id or stage_input.job_id,
            video_path=video_path or stage_input.video_path,
            channel_id=channel_id,
            channel_name=str(target.get("channel_name") or channel_id),
            platform=platform,
            profile_path=resolved_profile_path,
            title=stage_input.title,
            description=stage_input.description,
            tags=stage_input.tags,
            source_url=stage_input.source_url,
            thumbnail_path=thumbnail_path,
            cleanup_paths=self._thumbnail_cleanup_paths(stage_input, thumbnail_path),
            artifact_kind=artifact_kind,
            privacy=str(target.get("privacy") or "public"),
            upload_window={} if stage_input.upload_immediately else self._target_mapping(target.get("upload_window")),
            upload_immediately=stage_input.upload_immediately,
            tiktok_mode=str(target.get("tiktok_mode") or ""),
            facebook_mode=str(target.get("facebook_mode") or "placeholder"),
            series_key=stage_input.series_key,
            episode_number=stage_input.episode_number if episode_number is ... else episode_number,
            language=language,
            **platform_metadata,
        )

    async def _write_full_series_manifests(
        self,
        stage_input: PublishInput,
        targets: list[tuple[str, dict[str, Any]]],
    ) -> list[str]:
        from sever.config.static import get_series_dir

        series_job_id = f"{stage_input.series_key}_full_series"
        lang = stage_input.language
        lang_suffix = f"_{lang}" if lang != "vi" else ""
        # Series-level stable path — not per-episode output_dir
        series_dir = get_series_dir() / stage_input.series_key
        full_series_path = str(series_dir / f"{stage_input.series_key}_full_series{lang_suffix}.mp4")
        if not Path(full_series_path).exists():
            job_data = await self._blackboard.get_job_fields(stage_input.job_id)
            full_series_field = f"full_series_video_path:{lang}" if lang != "vi" else "full_series_video_path"
            candidate = job_data.get(full_series_field, "")
            if candidate and Path(candidate).exists():
                full_series_path = candidate
            # Fallback legacy per-episode path for already-concated series
            legacy = str(Path(stage_input.video_path).with_name(f"{stage_input.series_key}_full_series{lang_suffix}.mp4"))
            if not Path(full_series_path).exists() and Path(legacy).exists():
                full_series_path = legacy
            if not Path(full_series_path).exists():
                logger.info("publish_worker: full series video not ready for %s — skipping", stage_input.job_id)
                return []
        published_dirs = [
            await self._write_manifest_for_target(
                stage_input,
                channel_id,
                target,
                job_id=series_job_id,
                video_path=full_series_path,
                artifact_kind="full_series",
                episode_number=None,
            )
            for channel_id, target in targets
        ]
        return published_dirs

    async def persist_done(self, output: PublishOutput) -> None:
        field = f"published_dirs:{output.language}" if output.language != "vi" else "published_dirs"
        await self._blackboard.set_job_fields(
            output.job_id,
            {
                field: json.dumps(output.published_dirs),
                "error_code": "",
                "error_message": "",
            },
        )
        job = await self._blackboard.get_job_fields(output.job_id)
        try:
            languages = json.loads(job.get("target_languages") or '["vi"]')
        except json.JSONDecodeError:
            languages = ["vi"]
        if len(languages) == 1:
            await self._blackboard.set_job_fields(output.job_id, {"queued_for_upload": "true" if output.published_dirs else "false"})
            if output.published_dirs:
                current_status = await self._blackboard.get_job_status(output.job_id)
                if current_status is not None:
                    try:
                        await self._blackboard.set_job_status(output.job_id, current_status, JobStatus.READY_FOR_UPLOAD)
                    except InvalidTransitionError:
                        fresh = await self._blackboard.get_job_status(output.job_id)
                        if fresh in TERMINAL_JOB_STATUSES:
                            logger.warning(
                                "publish_worker: job %s already %s (terminal), skipping transition",
                                output.job_id, fresh,
                            )
                        else:
                            logger.warning(
                                "publish_worker: job %s status diverged to %s, recovery will retry",
                                output.job_id, fresh,
                            )
        logger.info("publish_worker: job %s prepared %d manifests for lang=%s", output.job_id, len(output.published_dirs), output.language)

    async def emit_next(self, output: PublishOutput) -> None:
        job = await self._blackboard.get_job_fields(output.job_id)
        try:
            languages = json.loads(job.get("target_languages") or '["vi"]')
        except json.JSONDecodeError:
            languages = ["vi"]
        if not all(job.get(f"publish_state:{lang}" if lang != "vi" else "publish_state") == StageState.DONE.value for lang in languages):
            return
        # Do NOT clean output_dir here. Publish finishes before the upload
        # queue drains all channel manifests; early cleanup deleted artifacts
        # still needed by other languages. UploadQueueWorker owns cleanup now.
        dirs = []
        for lang in languages:
            field = f"published_dirs:{lang}" if lang != "vi" else "published_dirs"
            dirs.extend(self._parse_list(job.get(field) or "[]"))
        await self._blackboard.set_job_fields(output.job_id, {
            "published_dirs": json.dumps(dirs),
            "queued_for_upload": "true" if dirs else "false",
        })
        if not dirs:
            return
        current_status = await self._blackboard.get_job_status(output.job_id)
        if current_status is not None:
            try:
                await self._blackboard.set_job_status(output.job_id, current_status, JobStatus.READY_FOR_UPLOAD)
            except InvalidTransitionError:
                fresh = await self._blackboard.get_job_status(output.job_id)
                if fresh in TERMINAL_JOB_STATUSES:
                    logger.warning(
                        "publish_worker: job %s already %s (terminal), skipping transition",
                        output.job_id, fresh,
                    )
                else:
                    logger.warning(
                        "publish_worker: job %s status diverged to %s, recovery will retry",
                        output.job_id, fresh,
                    )

        logger.info("publish_worker: job %s queued %d manifests after all languages completed", output.job_id, len(dirs))

    def _parse_list(self, raw: str) -> list[str]:
        try:
            value = json.loads(raw)
        except json.JSONDecodeError:
            return [raw] if raw else []
        if isinstance(value, list):
            return [str(item) for item in value if str(item)]
        return [str(value)] if value else []

    def _target_mapping(self, value: Any) -> dict[str, Any]:
        return value if isinstance(value, dict) else {}

    def _parse_bool(self, raw: str | None) -> bool:
        return str(raw or '').lower() in {'1', 'true', 'yes', 'on'}

    def _parse_episode_number(self, raw: str | None) -> int | None:
        try:
            return int(str(raw))
        except (TypeError, ValueError):
            return None

    def _content_type(self, job_data: dict[str, str]) -> str:
        content_type = str(job_data.get("content_type") or job_data.get("source_type") or "video").lower()
        return content_type if content_type in {"video", "playlist", "short_film"} else "video"

    async def _prepare_thumbnail(self, stage_input: PublishInput, platform: str) -> str:
        if not stage_input.thumbnail_path:
            return ""
        title = stage_input.title
        if self._thumbnail_needs_episode_number(stage_input, platform) and stage_input.episode_number is not None:
            title = f"Tập {stage_input.episode_number} · {title}"
        return await self._thumbnail_service.prepare_upload_thumbnail(
            ThumbnailRequest(
                job_id=stage_input.job_id,
                content_type=stage_input.content_type,
                episode_number=stage_input.episode_number,
                series_key=self._thumbnail_series_key(stage_input, platform),
                cover_path=stage_input.thumbnail_path,
                title=title,
                output_dir=stage_input.output_dir,
            )
        )

    def _thumbnail_needs_episode_number(self, stage_input: PublishInput, platform: str) -> bool:
        if stage_input.content_type == "playlist":
            return True
        return stage_input.content_type == "short_film" and platform == "tiktok"

    def _thumbnail_series_key(self, stage_input: PublishInput, platform: str) -> str:
        if stage_input.content_type == "short_film" and platform == "tiktok" and stage_input.episode_number is not None:
            return f"{stage_input.series_key}:episode:{stage_input.episode_number}"
        return stage_input.series_key

    def _thumbnail_cleanup_paths(self, stage_input: PublishInput, thumbnail_path: str) -> list[str]:
        if not thumbnail_path or thumbnail_path == stage_input.thumbnail_path or thumbnail_path == stage_input.ai_thumbnail_path:
            return []
        if stage_input.content_type in {"playlist", "short_film"}:
            return []
        return [thumbnail_path]

    async def _find_unready_earlier_series_episode(self, stage_input: PublishInput) -> tuple[str | None, int | None]:
        """Return ``(job_id, episode_number)`` of the earliest blocking episode.

        ``(None, None)`` means the publish stage may proceed (no earlier episode
        is still pending upload). The caller surfaces the blocker via
        ``waiting_for_*`` fields so recovery can promote when it resolves.
        """
        if not stage_input.series_key or stage_input.episode_number is None:
            return None, None

        # Only enforce series ordering if this job is an actual series or short film,
        # or has an explicit series_key with valid episode number.
        is_known_series_prefix = stage_input.series_key.startswith(
            ("series-", "sf-", "bili-series-", "bili-video-", "bili-fav-", "bili-playlist-")
        )
        has_valid_episode = stage_input.episode_number is not None and stage_input.episode_number > 0
        if stage_input.content_type not in ("series", "short_film") and not (is_known_series_prefix and has_valid_episode):
            return None, None

        # Use ZSET index: only fetch earlier episodes (score < current episode_number).
        zkey = series_episodes_key(stage_input.series_key)
        raw_members = await self._blackboard.redis_client.zrangebyscore(
            zkey, "-inf", stage_input.episode_number - 1, withscores=False,
        )
        if not raw_members and not await self._blackboard.redis_client.zrangebyscore(zkey, "-inf", "+inf", withscores=False):
            await self._backfill_series_episode_index(stage_input.series_key, zkey)
            raw_members = await self._blackboard.redis_client.zrangebyscore(
                zkey, "-inf", stage_input.episode_number - 1, withscores=False,
            )
        for raw_member in raw_members:
            job_id = raw_member.decode() if isinstance(raw_member, bytes) else str(raw_member)
            if job_id == stage_input.job_id:
                continue
            job_data = await self._blackboard.get_job_fields(job_id)
            if not job_data:
                await self._blackboard.redis_client.zrem(zkey, job_id)
                continue
            status = str(job_data.get("status") or "").lower()
            if status in ("cancelled", "deleted"):
                await self._blackboard.redis_client.zrem(zkey, job_id)
                continue
            if (
                job_data.get("queued_for_upload") == "true"
                or status in ("ready_for_upload", "completed", "uploaded", "done")
                or job_data.get("publish_state") == StageState.DONE.value
            ):
                continue
            # Short film individual episodes with non-TikTok targets do not queue manifests
            # until full_series is ready; their publish_state reaches DONE without queued_for_upload.
            if job_data.get("publish_state") == StageState.DONE.value and job_data.get("content_type") == "short_film":
                continue
            ep = self._parse_episode_number(job_data.get("episode_number"))
            return job_id, ep
        return None, None

    async def _has_unready_earlier_series_episode(self, stage_input: PublishInput) -> bool:
        target_id, _ = await self._find_unready_earlier_series_episode(stage_input)
        return target_id is not None

    async def _backfill_series_episode_index(self, series_key: str, zkey: str) -> list:
        """One-time backfill: scan all jobs to seed the series episode ZSET."""
        job_ids = await self._blackboard.get_all_job_ids()
        members: list[bytes] = []
        for job_id in job_ids:
            job_data = await self._blackboard.get_job_fields(job_id)
            candidate_series_key = job_data.get("series_key") or job_data.get("source_id") or ""
            if candidate_series_key != series_key:
                continue
            ep = self._parse_episode_number(job_data.get("episode_number"))
            if ep is None:
                continue
            await self._blackboard.redis_client.zadd(zkey, {job_id: ep})
            members.append(job_id.encode() if isinstance(job_id, str) else job_id)
        return members

    def _thumbnail_path(self, job_data: dict[str, str]) -> str:
        thumbnail_path = job_data.get("thumbnail_path") or job_data.get("cover_path")
        if thumbnail_path:
            return thumbnail_path

        output_dir = job_data.get("output_dir")
        if not output_dir:
            return ""

        for filename in ("cover.jpg", "thumbnail.jpg", "thumb.jpg"):
            candidate = Path(output_dir) / filename
            if candidate.exists():
                return str(candidate)
        return ""
