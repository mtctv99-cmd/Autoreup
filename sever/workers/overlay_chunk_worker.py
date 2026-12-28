from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sever.config.runtime_settings import get_render_config
from sever.config.static import get_subtitle_sample_cap
from sever.core.ffmpeg import FFmpegRunner
from sever.core.stage_readiness import check_stage_readiness
from sever.core.stage_worker_base import StageWorkerBase
from sever.core.quality import QualityReviewError
from sever.services.overlay_render_service import OverlayRenderError, OverlayRenderService
from sever.services.watermark_vision_service import WatermarkVisionService

logger = logging.getLogger(__name__)


@dataclass
class OverlayChunkInput:
    job_id: str
    chunk_index: int
    source_video: str
    segments: list[dict[str, Any]]
    output_path: str
    render_config: dict[str, Any]
    duration_ms: float
    language: str = "vi"
    # Spans for every spoken line, including lines whose TTS audio is missing.
    # Detection needs them so the source subtitle band is still erased there.
    detection_segments: list[dict[str, Any]] | None = None
    no_vocals_path: str = ""


@dataclass
class OverlayChunkOutput:
    job_id: str
    chunk_index: int
    output_path: str
    duration_ms: float
    language: str = "vi"


class OverlayChunkWorker(StageWorkerBase):
    def __init__(
        self,
        *args,
        service: OverlayRenderService | None = None,
        watermark_service: WatermarkVisionService | None = None,
        **kwargs,
    ) -> None:
        super().__init__(*args, **kwargs)
        # overlay_chunk requires NVENC for GPU acceleration (RTX 3080)
        # Force NVENC if available, avoiding VAAPI or CPU fallback.
        if service is None:
            runner = FFmpegRunner()
            from sever.core.hwaccel import _encoder_available, HWAccelConfig, pick_best_nvenc_gpu
            if _encoder_available(runner.ffmpeg_path, "h264_nvenc"):
                best_gpu = pick_best_nvenc_gpu(fallback=1)
                runner.hwaccel = HWAccelConfig.for_encoder("h264_nvenc", gpu_index=best_gpu)
                runner.encoder = "h264_nvenc"
                runner.use_gpu = True
            service = OverlayRenderService(ffmpeg_runner=runner)
        self._service = service
        self._watermark_service = watermark_service

    async def load_input(self, item: dict) -> OverlayChunkInput:
        job_id = item["job_id"]
        chunk_index = int(item["chunk_index"])
        language = item.get("language", "vi")
        audio_path_field = f"audio_path:{language}" if language != "vi" else "audio_path"
        duration_field = f"tts_duration_ms:{language}" if language != "vi" else "tts_duration_ms"
        translated_field = f"translated_{language}" if language != "vi" else "translated"

        job_data = await self._blackboard.get_job_fields(job_id)
        chunk_data = await self._blackboard.get_chunk_fields(job_id, chunk_index)
        from sever.config.runtime_settings import resolve_job_workflow_mode
        workflow_mode = await resolve_job_workflow_mode(self._blackboard, job_id, job_data)

        video_chunk_path = chunk_data.get("video_chunk_path", "")
        output_dir = job_data.get("output_dir", "")
        if not output_dir:
            logger.warning("overlay_chunk: missing output_dir for job %s, using /tmp fallback", job_id)
            output_dir = str(Path("/tmp/sever_overlay") / job_id)
            Path(output_dir).mkdir(parents=True, exist_ok=True)

        if not video_chunk_path or not Path(video_chunk_path).exists():
            source_video = job_data.get("video_path", "")
            if source_video and Path(source_video).exists():
                start_sec = float(chunk_data.get("chunk_start_ms") or (float(chunk_data.get("start_time", 0.0)) * 1000.0)) / 1000.0
                dur_sec = float(chunk_data.get("chunk_duration_ms") or (float(chunk_data.get("duration", 0.0)) * 1000.0)) / 1000.0
                target_chunk_file = video_chunk_path or str(Path(output_dir or "/tmp") / f"video_chunk_{chunk_index}.mp4")
                logger.warning(
                    "overlay_chunk: video_chunk_path %s missing — recreating from source_video %s (start=%.2f, dur=%.2f)",
                    target_chunk_file, source_video, start_sec, dur_sec
                )
                from sever.core.ffmpeg import FFmpegRunner
                Path(target_chunk_file).parent.mkdir(parents=True, exist_ok=True)
                # Frame-accurate re-encode (not -c copy): a keyframe-snapped
                # copy would start early and drift from the audio timeline.
                await FFmpegRunner().extract_segment(source_video, target_chunk_file, start_sec, dur_sec)
                video_chunk_path = target_chunk_file

        if not video_chunk_path or not Path(video_chunk_path).exists():
            raise FileNotFoundError(f"Missing video_chunk_path for job {job_id} chunk {chunk_index}: {video_chunk_path}")

        chunk_duration_ms = float(chunk_data.get("chunk_duration_ms") or float(chunk_data.get("duration", 0.0)) * 1000.0)
        total_segments = int(chunk_data.get("total_segments", 0))
        if total_segments == 0:
            total_segments = len(json.loads(chunk_data.get("segments") or "[]"))

        fallback_segments_map: dict[int, dict[str, Any]] = {}
        raw_ts = chunk_data.get("translated_segments" if language == "vi" else f"translated_segments:{language}")
        if raw_ts:
            try:
                for s_item in json.loads(raw_ts):
                    if isinstance(s_item, dict) and "index" in s_item:
                        fallback_segments_map[int(s_item["index"])] = s_item
            except Exception:
                pass

        segments: list[dict[str, Any]] = []
        detection_segments: list[dict[str, Any]] = []
        for segment_index in range(total_segments):
            segment_data = await self._blackboard.get_segment_fields(job_id, chunk_index, segment_index)
            fb_seg = fallback_segments_map.get(segment_index) or {}

            tts_path = segment_data.get(audio_path_field, "")
            if tts_path and not Path(tts_path).exists():
                tts_path = ""

            tts_duration_ms = float(segment_data.get(duration_field, 0.0))
            raw_s = float(segment_data.get("start_ms") or (float(segment_data.get("start", 0.0)) * 1000.0) or (float(fb_seg.get("start", 0.0)) * 1000.0))
            raw_e = float(segment_data.get("end_ms") or (float(segment_data.get("end", 0.0)) * 1000.0) or (float(fb_seg.get("end", 0.0)) * 1000.0))
            # STT/translate timestamps are ALWAYS chunk-relative: each audio
            # chunk is transcribed independently from t=0 and translate
            # persists those values unchanged. Never subtract chunk_start_ms
            # here — with ~300s chunks, chunk 1's offset (~300000ms) is
            # smaller than its own duration, so tail segments whose relative
            # start exceeds the offset would be misread as absolute times and
            # relocated to the chunk head, scrambling subtitle/TTS order.
            abs_start_ms = min(max(0.0, raw_s), chunk_duration_ms)
            abs_end_ms = min(max(0.0, raw_e), chunk_duration_ms)

            trans_text = str(
                segment_data.get(translated_field)
                or (segment_data.get("translated") if language == "vi" else "")
                or fb_seg.get(translated_field)
                or (fb_seg.get("translated") if language == "vi" else "")
                or ""
            ).strip()

            if not trans_text:
                verified = str(segment_data.get("source_verified", "")).lower() == "true"
                if (segment_data.get("source_quality_kind") == "intentional_not_speech" and verified
                    and segment_data.get("source_quality_reason") in {"music_only", "environment_only", "verified_no_speech"}
                    and chunk_data.get("stt_fingerprint")
                    and segment_data.get("source_quality_fingerprint") == chunk_data.get("stt_fingerprint")):
                    continue
                raise QualityReviewError("render coverage: missing translation", [segment_index])
            if language not in {"zh", "ja"} and re.search(r"[\u4e00-\u9fff]", trans_text):
                raise QualityReviewError(
                    f"Còn chữ Hán: segment {segment_index} chunk {chunk_index} lang={language} ({trans_text[:50]})"
                )
            if workflow_mode == "original_vocals":
                tts_path = ""
                tts_duration_ms = max(1.0, abs_end_ms - abs_start_ms)
            if not tts_path and workflow_mode != "original_vocals":
                raise QualityReviewError("render coverage: missing TTS", [segment_index])
            if tts_duration_ms <= 0:
                raise QualityReviewError(
                    f"Thiếu voice: segment {segment_index} chunk {chunk_index} lang={language} có audio nhưng duration không hợp lệ"
                )

            segment_entry = {
                "abs_start_ms": abs_start_ms,
                "abs_end_ms": abs_end_ms,
                "tts_path": tts_path,
                "tts_duration_ms": tts_duration_ms,
                "translated_text": trans_text or segment_data.get("text", "") or fb_seg.get("text", ""),
                "chunk_index": chunk_index,
                "segment_index": segment_index,
            }
            segments.append(segment_entry)
            detection_segments.append(segment_entry)

        render_profile_id = job_data.get("render_profile_id") or "0"
        render_config = await get_render_config(str(render_profile_id))
        # Keep every video in its native frame. Platform policies below may
        # change zoom/flip/audio, but must never switch the output to 3:4/16:9.
        render_config["target_aspect_ratio"] = "original"

        # Check override zoom & remove_sub from target_channels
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
                    if target_objs:
                        render_config = dict(render_config)
                        # Match target channel by chunk language first, fallback to first target
                        lang_targets = [t for t in target_objs if str(t.get("language") or "vi").lower() == language.lower()]
                        first_target = lang_targets[0] if lang_targets else target_objs[0]

                        # Aspect ratio stays "original" for every platform, but
                        # audio and flip remain platform policy decisions.
                        check_targets = lang_targets if lang_targets else target_objs
                        platforms = {str(t.get("platform") or "").lower() for t in check_targets}
                        first_plat = str(first_target.get("platform") or "").lower()

                        target_zoom = first_target.get("zoom")
                        has_short_form = "tiktok" in platforms or "facebook" in platforms
                        if target_zoom is not None:
                            render_config["zoom"] = float(target_zoom)
                        elif first_plat in ("tiktok", "facebook") or has_short_form:
                            render_config.setdefault("zoom", 1.0)
                        elif first_plat == "youtube" or "youtube" in platforms:
                            render_config.setdefault("zoom", 1.3)
                        else:
                            render_config.setdefault("zoom", 1.0)

                        if first_plat in ("tiktok", "facebook") or has_short_form:
                            render_config["background_audio"] = {"enabled": True, "volume": "-20dB"}
                        elif first_plat == "youtube" or "youtube" in platforms:
                            bg_defaults = render_config.get("background_audio") if isinstance(render_config.get("background_audio"), dict) else {}
                            render_config["background_audio"] = {
                                "enabled": False,
                                "volume": "0",
                                "_youtube_demucs": bool(bg_defaults.get("youtube_demucs_enabled", True)),
                                "_youtube_volume": str(bg_defaults.get("youtube_volume") or "-22dB"),
                                "_youtube_duck_db": float(bg_defaults.get("youtube_duck_db", -3.0)),
                            }

                        if first_target.get("remove_sub") is not None:
                            render_config["remove_sub"] = bool(first_target["remove_sub"])
                        else:
                            render_config["remove_sub"] = True

                        if first_target.get("remove_watermark") is not None:
                            render_config["remove_watermark"] = bool(first_target["remove_watermark"])
                        else:
                            render_config["remove_watermark"] = True

                        if first_target.get("flip") is not None:
                            render_config["flip"] = bool(first_target["flip"])
                        else:
                            # YouTube flips (chống bản quyền), các platform còn lại (TikTok, Facebook, v.v.) không lật
                            is_yt = first_plat == "youtube" or ("youtube" in platforms and not has_short_form)
                            render_config["flip"] = is_yt
            except Exception:
                pass

        # Platform-specific anti-copyright filters:
        # YouTube defaults to flip=True; TikTok/Facebook/others default to flip=False
        job_plat = str(job_data.get("platform") or "").lower()
        if "flip" not in render_config:
            render_config["flip"] = True if job_plat == "youtube" else False
        if not raw_targets and job_plat == "youtube":
            bg_defaults = render_config.get("background_audio") if isinstance(render_config.get("background_audio"), dict) else {}
            if "_youtube_demucs" not in bg_defaults:
                render_config["background_audio"] = {
                    "enabled": False,
                    "volume": "0",
                    "_youtube_demucs": bool(bg_defaults.get("youtube_demucs_enabled", True)),
                    "_youtube_volume": str(bg_defaults.get("youtube_volume") or "-22dB"),
                    "_youtube_duck_db": float(bg_defaults.get("youtube_duck_db", -3.0)),
                }
        render_config.setdefault("remove_sub", True)
        render_config.setdefault("remove_watermark", True)
        # Skip per-chunk subtitle erasure only after a successful one-pass erase
        # or when subtitle removal was explicitly disabled. Detection/inpaint
        # failures must retain the per-chunk fallback.
        if job_data.get("subtitle_erase_reason") == "remove_sub_disabled":
            render_config["remove_sub"] = False
        render_config["_once_subtitle_erase"] = self._should_skip_per_chunk_subtitle_erase(job_data)
        if "subtitle" not in render_config or not isinstance(render_config["subtitle"], dict):
            render_config["subtitle"] = {"enabled": True}
        else:
            render_config["subtitle"].setdefault("enabled", True)

        if workflow_mode == "original_vocals":
            stem = chunk_data.get("original_vocals_path", "")
            if not stem or not Path(stem).is_file():
                raise ValueError("Missing original_vocals_path: prepare vocals before overlay")
            render_config = {**render_config, "_workflow_mode": workflow_mode,
                             "_original_vocals_path": stem,
                             "background_audio": {"enabled": False}}
        policy = job_data.get("subtitle_policy")
        if policy in {"boxblur", "keep"}:
            render_config["remove_sub"] = policy == "boxblur"
            render_config["_once_subtitle_erase"] = False
            render_config["inpaint_engine"] = "boxblur"
            render_config["subtitle_policy"] = policy
            render_config["subtitle"] = {"enabled": False}
        render_config = self._merge_detected_blur_regions(render_config, job_data)
        render_config = self._apply_subtitle_policy(render_config, policy)
        from sever.core.revisions import lease_context, revision_context
        context = revision_context.get()
        suffix = f"_r{context[2]}" if context else ""
        if lease := lease_context.get():
            suffix += f"_{lease[1][:12]}"
        output_path = str(Path(output_dir) / "overlay_chunks" / f"chunk_{chunk_index:04d}_{language}{suffix}.mp4")
        no_vocals_path = str(Path(output_dir) / f"audio_chunk_{chunk_index}_no_vocals.wav")

        return OverlayChunkInput(
            job_id=job_id,
            chunk_index=chunk_index,
            source_video=video_chunk_path,
            segments=sorted(segments, key=lambda seg: seg["abs_start_ms"]),
            output_path=output_path,
            render_config=render_config,
            duration_ms=chunk_duration_ms,
            language=language,
            detection_segments=sorted(detection_segments, key=lambda seg: seg["abs_start_ms"]),
            no_vocals_path=no_vocals_path,
        )

    async def validate_preconditions(self, stage_input: OverlayChunkInput) -> None:
        if not stage_input.segments:
            logger.info(
                "overlay_chunk: no TTS segments for job %s chunk %d; will render passthrough in the native frame",
                stage_input.job_id,
                stage_input.chunk_index,
            )

    async def execute_stage(self, stage_input: OverlayChunkInput) -> OverlayChunkOutput:
        Path(stage_input.output_path).parent.mkdir(parents=True, exist_ok=True)
        source_video = stage_input.source_video
        output_path = Path(stage_input.output_path)
        temp_output_path = str(output_path.with_name(f".{output_path.stem}.{uuid.uuid4().hex}.tmp{output_path.suffix}"))
        if not stage_input.segments:
            logger.info(
                "overlay_chunk: no TTS segments for job %s chunk %d; rendering passthrough in the native frame",
                stage_input.job_id, stage_input.chunk_index,
            )
        render_config = await self._prepare_dynamic_subtitle_regions(stage_input)
        render_config = self._apply_subtitle_policy(render_config, render_config.get("subtitle_policy"))
        if render_config.get("subtitle_policy") == "boxblur":
            logo_labels = {"logo", "ad_text", "watermark_logo"}
            regions = render_config.get("blur_regions") or []
            if not any(isinstance(r, dict) and str(r.get("label", "")).lower() not in logo_labels
                       and int(r.get("w", r.get("width", 0))) >= 4
                       and int(r.get("h", r.get("height", 0))) >= 4 for r in regions):
                raise RuntimeError("YouTube boxblur requires a detected or configured subtitle region")
        bg_cfg = render_config.get("background_audio")
        if isinstance(bg_cfg, dict) and bg_cfg.get("_youtube_demucs"):
            no_vocals_target = stage_input.no_vocals_path or str(
                output_path.parent.parent / f"audio_chunk_{stage_input.chunk_index}_no_vocals.wav"
            )
            separated = await self._separate_no_vocals(source_video, no_vocals_target)
            if separated:
                render_config = {
                    **render_config,
                    "_background_audio_path": separated,
                    "background_audio": {
                        "enabled": True,
                        "volume": str(bg_cfg.get("_youtube_volume") or "-22dB"),
                        "duck_db": float(bg_cfg.get("_youtube_duck_db", -3.0)),
                    },
                }
            else:
                render_config = {
                    **render_config,
                    "background_audio": {"enabled": False, "volume": "0"},
                }

        # Safe cache reuse: check output exists (>1MB) and matches content fingerprint
        src_path = Path(source_video)
        fingerprint = None
        if src_path.exists():
            from sever.core.content_identity import content_fingerprint
            media_inputs = [src_path]
            media_inputs.extend(
                Path(segment["tts_path"]) for segment in stage_input.segments
                if segment.get("tts_path")
            )
            background = render_config.get("_background_audio_path")
            if background:
                media_inputs.append(Path(background))
            fingerprint = await asyncio.to_thread(
                content_fingerprint, "overlay_chunk",
                inputs={"segments": stage_input.segments, "duration_ms": stage_input.duration_ms,
                        "language": stage_input.language}, config=render_config,
                files=media_inputs,
            )

        fingerprint_file = output_path.with_name(f"{output_path.name}.fp")
        if (
            output_path.exists()
            and output_path.stat().st_size > 1024 * 1024
            and fingerprint
            and fingerprint_file.exists()
        ):
            try:
                cached_fp = fingerprint_file.read_text(encoding="utf-8").strip()
                if cached_fp == fingerprint:
                    logger.info(
                        "overlay_chunk: safe cache hit for job %s chunk %d; skipping render",
                        stage_input.job_id,
                        stage_input.chunk_index,
                    )
                    return OverlayChunkOutput(
                        job_id=stage_input.job_id,
                        chunk_index=stage_input.chunk_index,
                        output_path=stage_input.output_path,
                        duration_ms=stage_input.duration_ms,
                        language=stage_input.language,
                    )
            except Exception as exc:
                logger.debug("overlay_chunk: fingerprint read error: %s", exc)

        # Dynamically refresh best GPU for render pass so it doesn't stay hardcoded
        if hasattr(self._service, "_ffmpeg") and getattr(self._service._ffmpeg, "use_gpu", False):
            from sever.core.hwaccel import HWAccelConfig, pick_best_nvenc_gpu
            chosen_gpu = pick_best_nvenc_gpu(fallback=1)
            self._service._ffmpeg.hwaccel = HWAccelConfig.for_encoder(
                self._service._ffmpeg.encoder, gpu_index=chosen_gpu
            )

        try:
            try:
                success = await self._service._render_single_pass(
                    source_video,
                    stage_input.segments,
                    temp_output_path,
                    render_config,
                    stage_input.duration_ms,
                )
            except OverlayRenderError as exc:
                raise RuntimeError(
                    f"Overlay chunk render failed category={exc.category} "
                    f"for job {stage_input.job_id} chunk {stage_input.chunk_index}: {exc}"
                ) from exc
            if not success:
                raise RuntimeError(f"Overlay chunk render failed category=render_failed for job {stage_input.job_id} chunk {stage_input.chunk_index}")
            os.replace(temp_output_path, stage_input.output_path)
            if fingerprint:
                try:
                    fingerprint_file.write_text(fingerprint, encoding="utf-8")
                except Exception:
                    pass
        finally:
            Path(temp_output_path).unlink(missing_ok=True)
        return OverlayChunkOutput(
            job_id=stage_input.job_id,
            chunk_index=stage_input.chunk_index,
            output_path=stage_input.output_path,
            duration_ms=stage_input.duration_ms,
            language=stage_input.language,
        )

    @staticmethod
    def _should_skip_per_chunk_subtitle_erase(job_data: dict[str, str]) -> bool:
        if job_data.get("subtitle_erase_done") == "true":
            return True
        return (
            job_data.get("subtitle_erase_skipped") == "true"
            and job_data.get("subtitle_erase_reason") == "remove_sub_disabled"
        )

    async def _separate_no_vocals(self, source_video: str, output_path: str) -> str | None:
        from sever.services.audio_separation_service import separate_no_vocals

        return await separate_no_vocals(source_video, output_path, gpu_index=0)

    async def _prepare_dynamic_subtitle_regions(self, stage_input: OverlayChunkInput) -> dict[str, Any]:
        render_config = dict(stage_input.render_config)
        remove_sub = bool(render_config.get("remove_sub", True))
        if render_config.get("_once_subtitle_erase"):
            logger.info(
                "overlay_chunk: skip per-chunk subtitle detection for job %s chunk %d (one-pass erase)",
                stage_input.job_id, stage_input.chunk_index,
            )
            return render_config
        if render_config.get("_global_subtitle_box_ready"):
            logger.info(
                "overlay_chunk: skip per-chunk subtitle detection for job %s chunk %d (global longest-segment boxblur)",
                stage_input.job_id, stage_input.chunk_index,
            )
            return render_config
        if not remove_sub or not (stage_input.detection_segments or stage_input.segments):
            return render_config

        blur_regions = render_config.get("blur_regions", [])
        if not isinstance(blur_regions, list):
            blur_regions = []

        logos = [
            r for r in blur_regions
            if isinstance(r, dict) and str(r.get("label", "")).lower() in ("logo", "ad_text", "watermark_logo")
        ]
        sub_regions = [
            r for r in blur_regions
            if isinstance(r, dict) and str(r.get("label", "")).lower() not in ("logo", "ad_text", "watermark_logo")
        ]

        base_box = None
        if sub_regions:
            base_box = max(sub_regions, key=lambda r: int(r.get("y", 0)) + int(r.get("h", 0)))
        elif render_config.get("_subtitle_auto_box"):
            base_box = render_config["_subtitle_auto_box"]

        # Static/test render configurations can opt out of expensive ffprobe/frame OCR.
        # Production defaults still run dynamic subtitle removal when enabled.
        dynamic_probe = render_config.get("dynamic_subtitle_probe", True)
        if not dynamic_probe:
            return render_config

        watermark_service = getattr(self, "_watermark_service", None)
        if watermark_service is None:
            watermark_service = WatermarkVisionService()
            self._watermark_service = watermark_service

        detection_segments = stage_input.detection_segments or stage_input.segments or []
        max_samples = min(get_subtitle_sample_cap(), max(16, len(detection_segments) * 2))
        try:
            dynamic_sub_regions = await watermark_service.detect_segment_subtitles(
                video_path=stage_input.source_video,
                segments=detection_segments,
                base_box=base_box,
                max_samples=max_samples,
                fallback_bottom_strip=True,
            )
        except Exception as exc:
            logger.warning(
                "overlay_chunk: detect_segment_subtitles failed for job %s chunk %d: %s",
                stage_input.job_id, stage_input.chunk_index, exc,
            )
            dynamic_sub_regions = []
        logger.info(
            "overlay_chunk: subtitle regions job=%s chunk=%d regions=%d segments=%d sample_cap=%d",
            stage_input.job_id, stage_input.chunk_index,
            len(dynamic_sub_regions), len(detection_segments), max_samples,
        )

        if dynamic_sub_regions:
            render_config["blur_regions"] = [*logos, *dynamic_sub_regions]
            bottom = max(dynamic_sub_regions, key=lambda r: int(r.get("y", 0)) + int(r.get("h", 0)))
            render_config["_subtitle_auto_box"] = {
                "x": int(bottom.get("x", 0)),
                "y": int(bottom.get("y", 0)),
                "w": int(bottom.get("w", bottom.get("width", 0))),
                "h": int(bottom.get("h", 0)),
            }
        return render_config

    async def persist_done(self, output: OverlayChunkOutput) -> None:
        lang = output.language
        path_field = f"overlay_chunk_path:{lang}" if lang != "vi" else "overlay_chunk_path"
        duration_field = f"overlay_chunk_duration_ms:{lang}" if lang != "vi" else "overlay_chunk_duration_ms"

        await self._blackboard.set_chunk_fields(
            output.job_id,
            output.chunk_index,
            {
                path_field: output.output_path,
                duration_field: f"{output.duration_ms:.1f}",
            },
        )
        # Chunk-scope stages bypass the job-stage done path, so keep the job's
        # updated_at fresh or external monitors read a long render as dead.
        await self._touch_job_activity(output.job_id)

    async def emit_next(self, output: OverlayChunkOutput) -> None:
        lang = output.language
        readiness = await check_stage_readiness(self._blackboard, output.job_id, f"final_concat:{lang}" if lang != "vi" else "final_concat")
        if not readiness.ready:
            logger.info("overlay_chunk: final_concat barrier waiting for lang=%s: %s", lang, readiness.reason)
            return
        await self._queue_consumer.enqueue(
            "queue:final_concat",
            {"job_id": output.job_id, "item_id": f"{output.job_id}:{lang}", "language": lang},
        )

    @staticmethod
    def _apply_subtitle_policy(config: dict[str, Any], policy: str | None) -> dict[str, Any]:
        if policy not in {"boxblur", "keep"}:
            return config
        config = dict(config)
        regions = config.get("blur_regions") or []
        logos = {"logo", "ad_text", "watermark_logo"}
        if policy == "keep":
            config["blur_regions"] = [r for r in regions if isinstance(r, dict)
                                      and str(r.get("label", "")).lower() in logos]
            config.pop("_subtitle_auto_box", None)
            # Source subtitles are kept, so no zoom/crop is needed to make room.
            config["zoom"] = 1.0
            for key in ("crop_w", "crop_h", "crop_x", "crop_y"):
                config.pop(key, None)
        else:
            config["blur_regions"] = [dict(r, mode="boxblur", inpaint_mode="boxblur") if isinstance(r, dict)
                                      and str(r.get("label", "")).lower() not in logos else r
                                      for r in regions]
        return config

    def _merge_detected_blur_regions(self, render_config: dict[str, Any], job_data: dict[str, str]) -> dict[str, Any]:
        config = dict(render_config)
        profile_regions = config.get("blur_regions", [])
        if not isinstance(profile_regions, list):
            profile_regions = []
        detected_regions = self._parse_blur_regions(job_data.get("watermark_blur_regions") or "[]")
        global_sub_box: dict[str, Any] | None = None
        raw_global_sub = job_data.get("subtitle_global_blur_region")
        if raw_global_sub:
            try:
                parsed_box = json.loads(raw_global_sub)
                if isinstance(parsed_box, dict) and int(parsed_box.get("w", 0)) >= 4 and int(parsed_box.get("h", 0)) >= 4:
                    global_sub_box = parsed_box
            except (TypeError, ValueError, json.JSONDecodeError):
                global_sub_box = None

        remove_sub = bool(config.get("remove_sub", True))
        remove_watermark = bool(config.get("remove_watermark", True))
        once_erase = bool(config.get("_once_subtitle_erase"))
        use_global_sub = bool(global_sub_box and remove_sub and not once_erase)
        logo_labels = ("logo", "ad_text", "watermark_logo")

        if once_erase:
            profile_regions = [
                r for r in profile_regions
                if isinstance(r, dict) and str(r.get("label", "")).lower() in logo_labels
            ]

        active_detected = []
        for r in detected_regions:
            label = str(r.get("label", "")).lower()
            is_logo = label in logo_labels
            is_sub = label == "subtitle" or not label
            if (once_erase or use_global_sub) and is_sub:
                continue
            if is_sub and not remove_sub:
                continue
            if is_logo and not remove_watermark:
                continue
            active_detected.append(r)

        if use_global_sub and global_sub_box is not None:
            active_detected.append(global_sub_box)
            config["_global_subtitle_box_ready"] = True

        config["blur_regions"] = [*profile_regions, *active_detected]
        if once_erase:
            config.pop("_subtitle_auto_box", None)
            return config
        sub_regions = [r for r in active_detected if str(r.get("label", "")).lower() not in logo_labels]
        if sub_regions:
            bottom = max(sub_regions, key=lambda r: int(r.get("y", 0)) + int(r.get("h", 0)))
            config["_subtitle_auto_box"] = {
                "x": int(bottom.get("x", 0)),
                "y": int(bottom.get("y", 0)),
                "w": int(bottom.get("w", bottom.get("width", 0))),
                "h": int(bottom.get("h", 0)),
            }
        else:
            config.pop("_subtitle_auto_box", None)
        return config

    def _parse_blur_regions(self, raw: str) -> list[dict[str, Any]]:
        try:
            regions = json.loads(raw) if isinstance(raw, str) else raw
        except (json.JSONDecodeError, TypeError):
            return []
        return regions if isinstance(regions, list) else []
