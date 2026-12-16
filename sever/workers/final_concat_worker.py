from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import re
import shutil
import uuid
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from sever.config.static import get_scratch_dir, get_series_dir
from sever.core.contracts import all_target_languages_final_concat_done
from sever.core.enums import StageState
from sever.core.ffmpeg import FFmpegRunner
from sever.core.keys import lang_field, pipeline_active_jobs_key, playlist_source_queue_key
from sever.data.db import get_db
from sever.core.stage_worker_base import StageWorkerBase

logger = logging.getLogger(__name__)


@dataclass
class FinalConcatInput:
    job_id: str
    chunk_paths: list[str]
    output_path: str
    content_type: str = "video"
    series_key: str = ""
    episode_number: int | None = None
    language: str = "vi"


@dataclass
class FinalConcatOutput:
    job_id: str
    final_video_path: str
    full_series_video_path: str = ""
    language: str = "vi"



def cleanup_job_artifacts(job_output_dir: str) -> None:
    output_dir = Path(job_output_dir)
    if not output_dir.exists():
        return
    keep_names = {"cover.jpg", "upload_thumbnail.jpg", "thumbnail.jpg", "ai_thumbnail.jpg"}
    for path in output_dir.iterdir():
        if path.name in keep_names or not path.is_file():
            continue
        if path.suffix in (".mp4", ".wav", ".json", ".txt", ".srt", ".ass"):
            try:
                path.unlink()
            except OSError:
                pass
    for subdir in ("tts", "stt", "audio_chunks", "overlay_chunks", "video_chunks"):
        sub = output_dir / subdir
        if sub.exists():
            try:
                shutil.rmtree(sub)
            except OSError:
                pass


class FinalConcatWorker(StageWorkerBase):
    def __init__(self, *args, ffmpeg: FFmpegRunner | None = None, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._ffmpeg = ffmpeg or FFmpegRunner()

    async def load_input(self, item: dict) -> FinalConcatInput:
        job_id = item["job_id"]
        language = item.get("language", "vi")
        overlay_path_field = f"overlay_chunk_path:{language}" if language != "vi" else "overlay_chunk_path"

        job_data = await self._blackboard.get_job_fields(job_id)
        total_chunks = int(job_data.get("num_chunks") or job_data.get("total_chunks") or 0)
        if total_chunks <= 0:
            raise ValueError(f"Missing num_chunks for final concat job {job_id}")

        chunk_paths: list[str] = []
        for chunk_index in range(total_chunks):
            chunk_data = await self._blackboard.get_chunk_fields(job_id, chunk_index)
            chunk_path = chunk_data.get(overlay_path_field, "")
            if not chunk_path or not Path(chunk_path).exists():
                raise FileNotFoundError(f"Missing overlay chunk ({overlay_path_field}) for job {job_id} chunk {chunk_index}: {chunk_path}")
            chunk_paths.append(chunk_path)

        output_dir = job_data.get("output_dir", "")
        if not output_dir:
            logger.warning("final_concat: missing output_dir for job %s, using /tmp fallback", job_id)
            output_dir = str(Path("/tmp/sever_concat") / job_id)
            Path(output_dir).mkdir(parents=True, exist_ok=True)
        output_path = str(Path(output_dir) / self._final_filename(job_data, language))

        content_type = self._content_type(job_data)
        series_key = job_data.get("series_key") or job_data.get("source_id") or ""
        episode_number = self._parse_episode_number(job_data.get("episode_number"))

        return FinalConcatInput(
            job_id=job_id,
            chunk_paths=chunk_paths,
            output_path=output_path,
            content_type=content_type,
            series_key=series_key,
            episode_number=episode_number,
            language=language,
        )

    async def validate_preconditions(self, stage_input: FinalConcatInput) -> None:
        if not stage_input.chunk_paths:
            raise ValueError(f"No overlay chunks for job {stage_input.job_id}")

    def _concat_checkpoint_field(self, language: str) -> str:
        return lang_field("final_concat_checkpoint_path", language)

    async def _read_concat_checkpoint(
        self, job_id: str, language: str
    ) -> str | None:
        """Return a reusable pre-speed concat artifact path, if persisted."""
        try:
            fields = await self._blackboard.get_job_fields(job_id)
        except Exception:
            return None
        path = (fields.get(self._concat_checkpoint_field(language)) or "").strip()
        if path and Path(path).is_file() and Path(path).stat().st_size > 0:
            return path
        return None

    async def _persist_concat_checkpoint(
        self, job_id: str, language: str, path: str
    ) -> None:
        try:
            await self._blackboard.set_job_fields(
                job_id, {self._concat_checkpoint_field(language): path}
            )
        except Exception as exc:
            logger.warning(
                "final_concat: could not persist concat checkpoint for %s (%s)",
                job_id, type(exc).__name__,
            )

    async def execute_stage(self, stage_input: FinalConcatInput) -> FinalConcatOutput:
        Path(stage_input.output_path).parent.mkdir(parents=True, exist_ok=True)
        # FFmpeg -movflags +faststart re-opens the output file at the end to shift
        # the moov atom.  Paths containing non-ASCII characters (Vietnamese, CJK)
        # can trigger "Unable to re-open ... output file for shifting data" with
        # static FFmpeg builds.  Encode to a temp path, then rename.
        checkpoint = await self._read_concat_checkpoint(stage_input.job_id, stage_input.language)
        tmp_concat: str | None = None
        if checkpoint:
            # A previous attempt already concatenated successfully and failed
            # later (e.g. in apply_speed). Reuse that artifact instead of
            # re-running the whole concat on every retry.
            tmp_concat = checkpoint
        else:
            tmp_concat = str(Path(get_scratch_dir()) / f"sever-concat-{stage_input.job_id}-{uuid.uuid4().hex[:8]}.mp4")
        tmp_speed: str | None = None
        target_src: str | None = tmp_concat
        try:
            if not checkpoint:
                success = await self._ffmpeg.concat_videos(stage_input.chunk_paths, tmp_concat, reencode=False)
                if not success:
                    raise RuntimeError(f"Final concat failed for job {stage_input.job_id} lang={stage_input.language}")
                await self._persist_concat_checkpoint(stage_input.job_id, stage_input.language, tmp_concat)

            # Ap dung final_speed cau hinh tren channel dich neu khac 1.0
            desired_speed = await self._resolve_final_speed(stage_input.job_id, language=stage_input.language)
            baseline = await self._resolve_download_speed(stage_input.job_id)
            if not math.isfinite(desired_speed) or desired_speed <= 0:
                raise ValueError(f"Invalid final_speed: {desired_speed}")
            final_speed = desired_speed / baseline
            if abs(final_speed - 1.0) > 0.001:
                tmp_speed = str(Path(get_scratch_dir()) / f"sever-finalspeed-{stage_input.job_id}-{uuid.uuid4().hex[:8]}.mp4")
                try:
                    speed_ok = await self._ffmpeg.apply_speed(tmp_concat, final_speed, tmp_speed)
                    if speed_ok and Path(tmp_speed).exists():
                        try:
                            Path(tmp_concat).unlink(missing_ok=True)
                        except Exception:
                            pass
                        tmp_concat = None
                        target_src = tmp_speed
                    else:
                        raise RuntimeError(f"final_concat speed adjustment failed: {final_speed}")
                except Exception:
                    Path(tmp_speed).unlink(missing_ok=True)
                    raise

            if target_src and Path(target_src).exists():
                sticker = await self._resolve_sticker_config(stage_input.job_id)
                ai_badge = await self._resolve_ai_badge_config(stage_input.job_id)
                ai_applied = False
                if sticker:
                    tmp_sticker = str(Path(get_scratch_dir()) / f"sever-sticker-{stage_input.job_id}-{uuid.uuid4().hex[:8]}.mp4")
                    if sticker["mode"] == "ai_ticker":
                        ok = await self._ffmpeg.overlay_ai_ticker(
                            target_src,
                            tmp_sticker,
                            text=sticker["text"],
                            badge_prefix=sticker["badge_prefix"],
                            badge_text=sticker["badge_text"],
                            badge_color=sticker["badge_color"],
                            bg_opacity=sticker["bg_opacity"],
                            bar_height=sticker["bar_height"],
                            box_width_ratio=sticker["box_width_ratio"],
                            margin_x=sticker["margin_x"],
                            margin_y=sticker["margin_y"],
                            scroll=sticker["scroll"],
                            cycle_seconds=sticker["cycle_seconds"],
                            font_path=sticker.get("font_path", ""),
                        )
                        ai_applied = True
                    elif sticker["mode"] == "sprite_trucks":
                        try:
                            dims = await self._ffmpeg.get_dimensions(target_src)
                            out_w, out_h = int(dims[0]), int(dims[1])
                        except (TypeError, ValueError, IndexError):
                            out_w, out_h = 0, 0
                        if out_w > 0 and out_h > 0:
                            scaled_font = max(16, round(int(sticker.get("font_size", 32)) * out_h / 1080.0))
                            sprite_height = max(18, round(scaled_font * float(sticker.get("sprite_height_font_ratio", 1.88))))
                        else:
                            sprite_height = max(18, round(float(out_h or 720) * 0.055))
                        truck_kwargs: dict[str, Any] = {
                            "count": int(sticker.get("count", 4)),
                            "sprite_height": sprite_height,
                            "spacing_seconds": float(sticker.get("spacing_seconds", 4.0)),
                            "travel_seconds": float(sticker.get("travel_seconds", 6.0)),
                        }
                        if ai_badge:
                            truck_kwargs["ai_badge"] = ai_badge
                            ai_applied = True
                        ok = await self._ffmpeg.overlay_sprite_trucks(
                            target_src,
                            sticker["path"],
                            tmp_sticker,
                            **truck_kwargs,
                        )
                    elif sticker["mode"] == "full_frame":
                        ok = await self._ffmpeg.overlay_full_frame_chroma(
                            target_src,
                            sticker["path"],
                            tmp_sticker,
                            width_ratio=sticker["width_ratio"],
                            position=sticker["full_frame_position"],
                            margin=sticker["margin"],
                            key_color=sticker["key_color"],
                            similarity=sticker["similarity"],
                            blend=sticker["blend"],
                        )
                    else:
                        ok = await self._ffmpeg.overlay_looping_gif(
                            target_src,
                            sticker["path"],
                            tmp_sticker,
                            height_ratio=sticker["height_ratio"],
                            position=sticker["position"],
                            margin=sticker["margin"],
                        )
                    if ok and Path(tmp_sticker).is_file() and Path(tmp_sticker).stat().st_size > 0:
                        try:
                            Path(target_src).unlink(missing_ok=True)
                        except OSError:
                            pass
                        if target_src == tmp_concat:
                            tmp_concat = None
                        elif target_src == tmp_speed:
                            tmp_speed = None
                        target_src = tmp_sticker
                    else:
                        try:
                            Path(tmp_sticker).unlink(missing_ok=True)
                        except OSError:
                            pass
                        raise RuntimeError(f"Required sticker overlay failed for job {stage_input.job_id} lang={stage_input.language}; refusing to publish plain video")
                if ai_badge and not ai_applied:
                    tmp_ai = str(Path(get_scratch_dir()) / f"sever-ai-{stage_input.job_id}-{uuid.uuid4().hex[:8]}.mp4")
                    ok_ai = await self._ffmpeg.overlay_ai_ticker(
                        target_src,
                        tmp_ai,
                        text=ai_badge["text"],
                        badge_prefix=ai_badge["badge_prefix"],
                        badge_text=ai_badge["badge_text"],
                        badge_color=ai_badge["badge_color"],
                        bg_opacity=ai_badge["bg_opacity"],
                        bar_height=ai_badge["bar_height"],
                        box_width_ratio=ai_badge["box_width_ratio"],
                        margin_x=ai_badge["margin_x"],
                        margin_y=ai_badge["margin_y"],
                        scroll=ai_badge["scroll"],
                        cycle_seconds=ai_badge["cycle_seconds"],
                        font_path=ai_badge.get("font_path", ""),
                    )
                    if ok_ai and Path(tmp_ai).is_file() and Path(tmp_ai).stat().st_size > 0:
                        try:
                            Path(target_src).unlink(missing_ok=True)
                        except OSError:
                            pass
                        if target_src == tmp_concat:
                            tmp_concat = None
                        elif target_src == tmp_speed:
                            tmp_speed = None
                        target_src = tmp_ai
                    else:
                        try:
                            Path(tmp_ai).unlink(missing_ok=True)
                        except OSError:
                            pass
                        raise RuntimeError(f"Required AI badge overlay failed for job {stage_input.job_id} lang={stage_input.language}; refusing to publish without AI disclosure")

            if target_src and Path(target_src).exists():
                # move trước khi tắt tên tạm: final output có thể trùng tên scratch
                shutil.move(target_src, stage_input.output_path)
                if target_src == tmp_speed:
                    tmp_speed = None
                if target_src == tmp_concat:
                    tmp_concat = None
                # The checkpoint artifact was consumed/moved; clear the pointer
                # so a later retry does not reuse a missing path.
                try:
                    await self._blackboard.clear_job_fields(
                        stage_input.job_id, [self._concat_checkpoint_field(stage_input.language)]
                    )
                except Exception:
                    pass
            else:
                raise RuntimeError(
                    f"Final concat produced no output file for job {stage_input.job_id} "
                    f"lang={stage_input.language} (target={target_src})"
                )
        finally:
            # The checkpoint just persisted after a successful concat must
            # survive a later failure (e.g. apply_speed) so the retry can
            # reuse it instead of re-concatenating. Only clean the speed temp;
            # a consumed checkpoint is moved away with target_src on success.
            if tmp_speed:
                try:
                    Path(tmp_speed).unlink(missing_ok=True)
                except OSError:
                    pass

        return FinalConcatOutput(
            job_id=stage_input.job_id,
            final_video_path=stage_input.output_path,
            language=stage_input.language,
        )

    async def _resolve_download_speed(self, job_id: str) -> float:
        """Recover the actual download baseline, never today's environment default."""
        data = await self._blackboard.get_job_fields(job_id) if job_id else {}
        raw = data.get("download_speed")
        if raw is not None and raw != "":
            try:
                baseline = float(raw)
            except (TypeError, ValueError) as exc:
                raise ValueError(f"Invalid download_speed metadata: {raw!r}") from exc
            if not math.isfinite(baseline) or baseline <= 0:
                raise ValueError(f"Invalid download_speed metadata: {raw!r}")
            return baseline
        # Older/cached downloads encode their applied baseline in the basename.
        name = re.split(r"[\\/]", str(data.get("subtitle_erase_original_path") or data.get("video_path") or ""))[-1]
        match = re.search(r"\.speed([0-9]+(?:\.[0-9]+)?)\.[^.]+$", name)
        if match:
            baseline = float(match.group(1))
            if baseline <= 0:
                raise ValueError(f"Invalid download baseline in filename: {name}")
            return baseline
        logger.warning("final_concat: no download baseline evidence for %s; treating source as unprocessed (1x)", job_id)
        return 1.0

    async def _resolve_final_speed(self, job_id: str, language: str = "vi") -> float:
        """Lấy final_speed từ cấu hình channel đích theo ngôn ngữ hoặc fallback render profile."""
        if not job_id:
            return 1.15
        try:
            job_data = await self._blackboard.get_job_fields(job_id)
            raw_targets = job_data.get("target_channels", "")
            if raw_targets:
                try:
                    targets = json.loads(raw_targets) if isinstance(raw_targets, str) else raw_targets
                    if isinstance(targets, list):
                        from sever.workers.publish_bridge import get_upload_target
                        target_objs = []
                        for cid in targets:
                            target = await get_upload_target(cid)
                            if target:
                                target_objs.append(target)
                        # Match target channel by language first
                        lang_targets = [t for t in target_objs if str(t.get("language") or "vi").lower() == language.lower()]
                        check_targets = lang_targets if lang_targets else target_objs
                        for target in check_targets:
                            if target.get("final_speed") is not None:
                                from sever.config.runtime_settings import normalize_speed_config
                                return float(normalize_speed_config(target)["final_speed"])
                except Exception as exc:
                    logger.warning(
                        "final_concat: channel final_speed lookup failed for job %s (%s); using render profile",
                        job_id, type(exc).__name__,
                    )

            profile_id = job_data.get("render_profile_id") or job_data.get("profile_id", "0")
            from sever.config.runtime_settings import get_render_config
            profile = await get_render_config(str(profile_id))
            if profile and profile.get("final_speed") is not None:
                return float(profile["final_speed"])
        except Exception as e:
            logger.error("final_concat: failed to resolve final_speed for job %s: %s", job_id, e)
        return 1.15

    async def _resolve_sticker_config(self, job_id: str) -> dict[str, Any] | None:
        """GIF sticker cuối video: bật/tắt qua render profile, path tương đối repo."""
        if not job_id:
            return None
        try:
            job_data = await self._blackboard.get_job_fields(job_id)
            profile_id = job_data.get("render_profile_id") or job_data.get("profile_id", "0")
            from sever.config.runtime_settings import get_render_config
            profile = await get_render_config(str(profile_id))
            cfg = profile.get("sticker") if isinstance(profile, dict) else None
            if not isinstance(cfg, dict) or not cfg.get("enabled", False):
                return None
            mode = str(cfg.get("mode") or "corner").lower()
            if mode not in {"ai_ticker", "sprite_trucks", "full_frame", "corner"}:
                raise ValueError(f"unsupported enabled sticker mode {mode!r}")
            if mode == "ai_ticker":
                font_path = str(cfg.get("font_path") or "").strip()
                from sever.core.ffmpeg import FFmpegRunner
                FFmpegRunner._resolve_ticker_font_path(font_path)
                return {
                    "mode": "ai_ticker",
                    "text": str(cfg.get("text") or "Nội dung được tạo bởi AI"),
                    "badge_prefix": str(cfg.get("badge_prefix", "")),
                    "badge_text": str(cfg.get("badge_text") or "AI"),
                    "badge_color": str(cfg.get("badge_color") or "#0066FF"),
                    "bg_opacity": float(cfg.get("bg_opacity", 0.0)),
                    "bar_height": int(cfg.get("bar_height") or 34),
                    "box_width_ratio": float(cfg.get("box_width_ratio", 0.24)),
                    "margin_x": int(cfg.get("margin_x", 18) or 18),
                    "margin_y": int(cfg.get("margin_y", 18) or 18),
                    "scroll": bool(cfg.get("scroll", False)),
                    "cycle_seconds": float(cfg.get("cycle_seconds", 13.5)),
                    "font_path": font_path,
                }
            default_path = (
                "sever/assets/truck_sprite.png" if mode == "sprite_trucks"
                else "data/assets/xe_rac_green.mp4" if mode == "full_frame"
                else "data/assets/sticker.gif"
            )
            raw_path = str(cfg.get("path") or default_path)
            path = Path(raw_path)
            if not path.is_absolute():
                path = Path.cwd() / path
            if not path.is_file():
                raise FileNotFoundError(f"Enabled sticker asset is missing: {path}")
            result = {
                "mode": mode,
                "path": str(path),
                "height_ratio": float(cfg.get("height_ratio", 0.25)),
                "position": str(cfg.get("position") or "top-left"),
                "margin": int(cfg.get("margin", 0) or 0),
            }
            if mode == "sprite_trucks":
                subtitle_cfg = profile.get("subtitle") if isinstance(profile.get("subtitle"), dict) else {}
                result.update({
                    "count": int(cfg.get("sprite_count", 4)),
                    "spacing_seconds": float(cfg.get("sprite_spacing_seconds", 4.0)),
                    "travel_seconds": float(cfg.get("sprite_travel_seconds", 6.0)),
                    "sprite_height_font_ratio": float(cfg.get("sprite_height_font_ratio", 1.88)),
                    "font_size": int(subtitle_cfg.get("font_size", 32) or 32),
                })
            elif mode == "full_frame":
                result.update({
                    "width_ratio": float(cfg.get("width_ratio", 0.8)),
                    "full_frame_position": str(cfg.get("full_frame_position") or "bottom"),
                    "key_color": str(cfg.get("key_color") or "0x00FF00"),
                    "similarity": float(cfg.get("similarity", 0.12)),
                    "blend": float(cfg.get("blend", 0.06)),
                })
            return result
        except Exception as exc:
            logger.warning("final_concat: required sticker config unavailable for %s: %s", job_id, exc)
            raise RuntimeError(f"Required sticker configuration unavailable for job {job_id}") from exc

    async def _resolve_ai_badge_config(self, job_id: str) -> dict[str, Any] | None:
        """Resolve bottom-left AI disclosure badge; enabled without usable font fails closed."""
        if not job_id:
            return None
        try:
            job_data = await self._blackboard.get_job_fields(job_id)
            profile_id = job_data.get("render_profile_id") or job_data.get("profile_id", "0")
            from sever.config.runtime_settings import get_render_config
            profile = await get_render_config(str(profile_id))
            cfg = profile.get("ai_badge") if isinstance(profile, dict) else None
            if not isinstance(cfg, dict) or not cfg.get("enabled", False):
                return None
            font_path = str(cfg.get("font_path") or "").strip()
            from sever.core.ffmpeg import FFmpegRunner
            FFmpegRunner._resolve_ticker_font_path(font_path)
            return {
                "enabled": True,
                "text": str(cfg.get("text") or "Nội dung được tạo bởi AI"),
                "badge_prefix": str(cfg.get("badge_prefix", "")),
                "badge_text": str(cfg.get("badge_text") or "AI"),
                "badge_color": str(cfg.get("badge_color") or "#0066FF"),
                "bg_opacity": float(cfg.get("bg_opacity", 0.0)),
                "bar_height": int(cfg.get("bar_height") or 34),
                "box_width_ratio": float(cfg.get("box_width_ratio", 0.24)),
                "margin_x": int(cfg.get("margin_x", 18) or 18),
                "margin_y": int(cfg.get("margin_y", 18) or 18),
                "scroll": bool(cfg.get("scroll", False)),
                "cycle_seconds": float(cfg.get("cycle_seconds", 13.5)),
                "font_path": font_path,
            }
        except Exception as exc:
            logger.warning("final_concat: required AI badge config unavailable for %s: %s", job_id, exc)
            raise RuntimeError(f"Required AI badge configuration unavailable for job {job_id}") from exc

    async def _concat_short_film_series(self, stage_input: FinalConcatInput) -> str:
        episodes = await self._short_film_episode_jobs(stage_input.series_key)
        if not episodes:
            return ""

        if not await self._short_film_series_ready(stage_input.series_key, episodes, stage_input.language):
            return ""

        lang_suffix = f"_{stage_input.language}" if stage_input.language != "vi" else ""
        series_dir = get_series_dir() / stage_input.series_key
        series_dir.mkdir(parents=True, exist_ok=True)
        output_path = str(series_dir / f"{stage_input.series_key}_full_series{lang_suffix}.mp4")
        # Per-series lock so N episodes' final_concat racing the same series
        # converge to one concat instead of N parallel ffmpeg jobs.
        lock_id = f"{stage_input.series_key}:{stage_input.language}"
        acquired = await self._blackboard.acquire_lock("full_series", lock_id, self.worker_id, ttl=7200)
        if not acquired:
            logger.info("final_concat: series %s full_series concat already in progress by another worker", stage_input.series_key)
            return ""
        try:
            # A refreshed episode may have the same pathname but different speed.
            # Rebuild under the series lock; existence alone is never freshness.
            lang = stage_input.language
            excluded = await self._excluded_episodes(stage_input.series_key)
            episode_paths = [
                ep.get(f"final_video_path:{lang}") or ep.get("final_video_path", "")
                for ep in episodes
                if int(ep["_episode_number"]) not in excluded
                and (ep.get(f"final_video_path:{lang}") or ep.get("final_video_path", ""))
            ]
            temporary = f"{output_path}.{uuid.uuid4().hex}.tmp.mp4"
            try:
                success = await self._ffmpeg.concat_videos(episode_paths, temporary, reencode=False)
                if success:
                    os.replace(temporary, output_path)
            finally:
                Path(temporary).unlink(missing_ok=True)
            if not success:
                raise RuntimeError(f"short film series concat failed for {stage_input.series_key} lang={stage_input.language}")
            return output_path
        finally:
            try:
                await self._blackboard.release_lock("full_series", lock_id, self.worker_id)
            except Exception:
                pass

    async def _short_film_episode_jobs(self, series_key: str) -> list[dict[str, str]]:
        if not series_key:
            return []
        episodes = []
        for job_id in await self._blackboard.get_all_job_ids():
            job_data = await self._blackboard.get_job_fields(str(job_id))
            candidate_series_key = job_data.get("series_key") or job_data.get("source_id") or ""
            if candidate_series_key != series_key:
                continue
            episode_number = self._parse_episode_number(job_data.get("episode_number"))
            if episode_number is None:
                continue
            episodes.append(job_data | {"_episode_number": str(episode_number)})
        return sorted(episodes, key=lambda episode: int(episode["_episode_number"]))

    async def _excluded_episodes(self, series_key: str) -> set[int]:
        def _query() -> str:
            with get_db() as conn:
                row = conn.execute(
                    "SELECT excluded_episodes FROM short_film_sources WHERE id = ?",
                    (series_key,),
                ).fetchone()
                return row["excluded_episodes"] if row else "[]"
        try:
            raw = await asyncio.to_thread(_query)
            excluded = json.loads(raw or "[]")
        except Exception:
            return set()
        return {int(x) for x in excluded if str(x).isdigit()}

    async def _short_film_series_ready(self, series_key: str, episodes: list[dict[str, str]], language: str = "vi") -> bool:
        if not episodes:
            return False
        # Block while the watcher still has unprocessed episodes pending; the
        # series is incomplete by definition until the queue drains. Counting
        # only created jobs is not enough — episode N's final_concat could
        # otherwise concat a partial series before episodes N+1..M exist.
        if await self._short_film_pending_queue_count(series_key) > 0:
            return False
        # Strict: k dc thiếu tập nào — failed/cancelled means missing tập,
        # must wait for recovery to requeue that episode instead of ghép thiếu.
        field = f"final_video_path:{language}" if language != "vi" else "final_video_path"
        excluded = await self._excluded_episodes(series_key)
        for episode in episodes:
            try:
                if int(episode["_episode_number"]) in excluded:
                    continue
            except (KeyError, TypeError, ValueError):
                return False
            if episode.get("status") in ("failed", "cancelled"):
                return False
            if not episode.get(field) or not Path(episode[field]).exists():
                return False
        # Contiguous 1..N check — watcher could have discovered N episodes but
        # only M < N jobs created; episodes list has gap → not ready.
        # Excluded episodes (ads filtered by watcher) don't count as gaps.
        try:
            nums = sorted(int(ep["_episode_number"]) for ep in episodes if int(ep["_episode_number"]) not in excluded)
            if not nums:
                return False
            if nums != [n for n in range(1, max(nums) + 1) if n not in excluded]:
                return False
        except Exception:
            return False
        return True

    async def _short_film_pending_queue_count(self, series_key: str) -> int:
        raw_items = await self._blackboard.redis_client.lrange(self._series_queue_key(series_key, content_type="short_film"), 0, -1)
        episodes: set[int] = set()
        for raw_item in raw_items:
            text = raw_item.decode() if isinstance(raw_item, bytes) else str(raw_item)
            try:
                item = json.loads(text)
            except json.JSONDecodeError:
                continue
            # Items already converted to pipeline jobs (status running/done or has job_id)
            # are not pending in watcher; only un-dripped items count as pending queue.
            status = str(item.get("watcher_status") or item.get("status") or "queued").lower()
            if status not in {"queued", "blocked"} and item.get("job_id"):
                continue
            episode_number = self._parse_episode_number(item.get("episode") or item.get("episode_number"))
            if episode_number is not None:
                episodes.add(episode_number)
        return len(episodes)

    async def persist_done(self, output: FinalConcatOutput) -> None:
        lang = output.language
        if not Path(output.final_video_path).is_file():
            raise FileNotFoundError(
                f"final_concat: output file missing for job {output.job_id} lang={lang}: {output.final_video_path}"
            )
        final_video_field = f"final_video_path:{lang}" if lang != "vi" else "final_video_path"
        fields = {final_video_field: output.final_video_path}
        if output.full_series_video_path:
            full_series_field = f"full_series_video_path:{lang}" if lang != "vi" else "full_series_video_path"
            fields[full_series_field] = output.full_series_video_path
            await self._persist_short_film_full_series(output.job_id, output.full_series_video_path, lang)
        await self._blackboard.set_job_fields(output.job_id, fields)

        # Readiness must see this episode's persisted path, including on its first run.
        job_data = await self._blackboard.get_job_fields(output.job_id)
        series_key = job_data.get("series_key") or job_data.get("source_id")
        if self._content_type(job_data) == "short_film" and series_key:
            stage_input = FinalConcatInput(
                job_id=output.job_id, chunk_paths=[], output_path=output.final_video_path,
                content_type="short_film", series_key=series_key, language=lang,
            )
            full_path = await self._concat_short_film_series(stage_input)
            if full_path:
                output.full_series_video_path = full_path
                field = lang_field("full_series_video_path", lang)
                await self._blackboard.set_job_fields(output.job_id, {field: full_path})
                await self._persist_short_film_full_series(output.job_id, full_path, lang)

        # persist_done runs before _mark_stage_done, so treat this language as
        # DONE for the completion check.  Keep the release limited to the
        # pipeline slot; jobs:active is owned by the job status state machine.
        job_data = await self._blackboard.get_job_fields(output.job_id)
        completion_view = dict(job_data)
        completion_view[lang_field("final_concat_state", lang)] = StageState.DONE.value
        if all_target_languages_final_concat_done(completion_view, require_files=False):
            await self._blackboard.redis_client.srem(pipeline_active_jobs_key(), output.job_id)
            logger.info("final_concat: job %s finished pipeline rendering — released pipeline active slot", output.job_id)

    async def emit_next(self, output: FinalConcatOutput) -> None:
        await self._queue_consumer.enqueue(
            "queue:publish",
            {"job_id": output.job_id, "item_id": f"{output.job_id}:{output.language}", "language": output.language},
        )

    def _final_filename(self, job_data: dict[str, str], language: str = "vi") -> str:
        title_field = f"translated_title:{language}" if language != "vi" else "translated_title"
        title = job_data.get(title_field) or job_data.get("translated_title") or job_data.get("title") or "final"
        safe_title = re.sub(r'[<>:"/\\|?*]', " ", title)
        safe_title = re.sub(r"\s+", " ", safe_title).strip().rstrip(".")[:80]
        lang_suffix = f"_{language}" if language != "vi" else ""
        return f"{safe_title or 'final'}{lang_suffix}.mp4"

    @staticmethod
    def _content_type(job_data: dict[str, str]) -> str:
        content_type = str(job_data.get("content_type") or job_data.get("source_type") or "video").lower()
        return content_type if content_type in {"video", "playlist", "short_film"} else "video"

    @staticmethod
    def _parse_episode_number(raw: str | None) -> int | None:
        try:
            return int(str(raw))
        except (TypeError, ValueError):
            return None


    def _series_queue_key(self, series_key: str, content_type: str = "short_film") -> str:
        if content_type == "short_film" or series_key.startswith("sf-"):
            return f"source:shortfilm:{series_key}:queue"
        return playlist_source_queue_key(series_key)

    async def _persist_short_film_full_series(self, job_id: str, path: str, language: str = "vi") -> None:
        job_data = await self._blackboard.get_job_fields(job_id)
        series_key = job_data.get("series_key") or job_data.get("source_id") or ""
        if not series_key:
            return
        def _update():
            with get_db() as conn:
                existing = conn.execute(
                    "SELECT full_series_video_path FROM short_film_sources WHERE id = ?",
                    (series_key,),
                ).fetchone()
                paths = {}
                if existing and existing["full_series_video_path"]:
                    try:
                        paths = json.loads(existing["full_series_video_path"])
                    except (json.JSONDecodeError, TypeError):
                        paths = {"vi": existing["full_series_video_path"]}
                paths[language] = path
                conn.execute(
                    """UPDATE short_film_sources
                       SET full_series_video_path = ?, status = ?, updated_at = ?
                       WHERE id = ?""",
                    (json.dumps(paths), "ready", datetime.now().isoformat(), series_key),
                )
                conn.commit()
        await asyncio.to_thread(_update)
