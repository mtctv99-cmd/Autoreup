from __future__ import annotations

import asyncio
import logging
import os
import uuid
from pathlib import Path
from typing import Any, Dict, Optional

from sever.config.static import get_scratch_dir
from sever.core.ffmpeg import FFmpegRunner

logger = logging.getLogger(__name__)


class RenderService:
    """Service for rendering video segments with synced audio and subtitles."""

    def __init__(self, ffmpeg_runner: Optional[FFmpegRunner] = None):
        self._ffmpeg = ffmpeg_runner or FFmpegRunner()

    async def render_segment(
        self,
        video_path: str,
        audio_path: str | None,
        subtitle_text: str,
        output_path: str,
        render_config: Dict[str, Any]
    ) -> bool:
        workflow_mode = self._workflow_mode(render_config)
        video_duration = await self._ffmpeg.get_duration(video_path)
        if video_duration <= 0:
            logger.error("render_service: invalid video duration %.2f", video_duration)
            return False

        if workflow_mode == "subtitle_only":
            speed_ratio = 1.0
            subtitle_duration = video_duration
        else:
            if audio_path is None:
                logger.error("render_service: missing audio path for dubbed render")
                return False
            audio_duration = await self._ffmpeg.get_duration(audio_path)
            if audio_duration <= 0:
                logger.error("render_service: invalid audio duration %.2f", audio_duration)
                return False
            sync_config = render_config.get("sync", {}) if isinstance(render_config.get("sync"), dict) else {}
            if str(sync_config.get("mode") or "fast").lower() == "smart":
                silence_threshold = int(sync_config.get("silence_threshold_db", -30))
                video_silence_start, video_silence_end = await self._ffmpeg.detect_edge_silence(
                    video_path,
                    noise_threshold=silence_threshold - 5,
                )
                tts_silence_start, tts_silence_end = await self._ffmpeg.detect_edge_silence(
                    audio_path,
                    noise_threshold=silence_threshold,
                )
                speed_ratio = self._smart_sync_speed_ratio(
                    video_duration=video_duration,
                    tts_duration=audio_duration,
                    video_silence_start=video_silence_start,
                    video_silence_end=video_silence_end,
                    tts_silence_start=tts_silence_start,
                    tts_silence_end=tts_silence_end,
                    sync_config=sync_config,
                )
            else:
                speed_ratio = self._speed_ratio(video_duration, audio_duration, sync_config)
            subtitle_duration = audio_duration

        ass_path = Path(get_scratch_dir()) / f"sever-subtitle-{uuid.uuid4().hex}.ass"
        self._create_ass_file(subtitle_text, subtitle_duration, str(ass_path), render_config)

        filter_complex = self._build_filter_complex(str(ass_path), speed_ratio, render_config)
        cmd = (
            self._build_subtitle_only_ffmpeg_command(video_path, filter_complex, output_path, render_config)
            if workflow_mode == "subtitle_only"
            else self._build_ffmpeg_command(video_path, audio_path, filter_complex, output_path, render_config)
        )

        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
            )
            _, stderr = await asyncio.wait_for(proc.communicate(), timeout=300)
            if proc.returncode == 0:
                if not await self._ffmpeg.has_video_stream(output_path):
                    logger.error("render_service: rendered output has no video stream: %s", output_path)
                    return False
                if ass_path.exists():
                    ass_path.unlink()
                return os.path.exists(output_path)
            logger.error("render_service: ffmpeg failed: %s", stderr.decode(errors="replace"))
        except Exception as exc:
            if 'proc' in locals() and proc.returncode is None:
                try:
                    proc.kill()
                    await proc.wait()
                except Exception:
                    pass
            logger.error("render_service: render error: %s", exc)
        finally:
            if ass_path.exists():
                ass_path.unlink()
        return False

    async def render_no_transcript(
        self,
        video_path: str,
        start: float,
        duration: float,
        output_path: str,
        render_config: Dict[str, Any],
    ) -> bool:
        """Render a no-transcript interval without TTS audio or subtitles."""
        video_chain = self.build_visual_filter_complex(
            render_config,
            speed_ratio=1.0,
            include_subtitle=False,
        )
        background_config = render_config.get("background_audio", {})
        background_enabled = isinstance(background_config, dict) and background_config.get("enabled", True)
        volume = background_config.get("volume", "-30dB") if background_enabled else "-30dB"
        audio_chain = f"[0:a]volume={volume}[a]"
        filter_complex = f"{video_chain};{audio_chain}"

        encoder, is_nvenc, preset, crf, audio_bitrate, fps = self._encoder_options(render_config)
        cmd = [
            self._ffmpeg.ffmpeg_path, "-y",
            "-ss", str(start),
            "-i", video_path,
            "-t", str(duration),
            "-filter_complex", filter_complex,
            "-map", "[v]", "-map", "[a]",
            "-c:v", encoder,
        ]
        cmd = self._append_encode_options(
            cmd,
            is_nvenc=is_nvenc,
            preset=preset,
            crf=crf,
            audio_bitrate=audio_bitrate,
            fps=fps,
            output_path=output_path,
        )

        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
            )
            _, stderr = await asyncio.wait_for(proc.communicate(), timeout=300)
            if proc.returncode == 0:
                if not await self._ffmpeg.has_video_stream(output_path):
                    logger.error("render_service: no-transcript output has no video stream: %s", output_path)
                    return False
                return os.path.exists(output_path)
            logger.error("render_service: no-transcript render ffmpeg failed: %s", stderr.decode(errors="replace"))
        except Exception as exc:
            if 'proc' in locals() and proc.returncode is None:
                try:
                    proc.kill()
                    await proc.wait()
                except Exception:
                    pass
            logger.error("render_service: no-transcript render error: %s", exc)
        return False

    render_gap = render_no_transcript

    def _workflow_mode(self, config: Dict[str, Any]) -> str:
        workflow = config.get("workflow", {}) if isinstance(config.get("workflow"), dict) else {}
        return str(workflow.get("mode") or "tts_dubbed")

    def _speed_ratio(self, video_duration: float, audio_duration: float, sync_config: dict[str, Any]) -> float:
        mode = str(sync_config.get("mode") or "fast").lower()
        if mode == "smart":
            min_speed = float(sync_config.get("min_additional_speed", 0.5))
            max_speed = float(sync_config.get("max_additional_speed", 2.0))
            return max(min_speed, min(max_speed, video_duration / audio_duration))
        return video_duration / audio_duration

    def _smart_sync_speed_ratio(
        self,
        *,
        video_duration: float,
        tts_duration: float,
        video_silence_start: float,
        video_silence_end: float,
        tts_silence_start: float,
        tts_silence_end: float,
        sync_config: dict[str, Any],
    ) -> float:
        safe_margin = float(sync_config.get("safe_margin_seconds", 0.1))
        min_speed = float(sync_config.get("min_additional_speed", 0.85))
        max_speed = float(sync_config.get("max_additional_speed", 1.15))
        video_active = video_duration - max(0.0, video_silence_start - safe_margin) - max(0.0, video_silence_end - safe_margin)
        tts_active = tts_duration - max(0.0, tts_silence_start - safe_margin) - max(0.0, tts_silence_end - safe_margin)
        if video_active <= 0 or tts_active <= 0:
            return 1.0
        return max(min_speed, min(max_speed, video_active / tts_active))

    def _target_dimensions(self, config: Dict[str, Any]) -> tuple[int, int]:
        output_scale = int(config.get("output_scale", 720))
        orientation = str(config.get("orientation", "horizontal"))
        if orientation == "vertical":
            target_w, target_h = output_scale, int(output_scale * 16 / 9)
        else:
            target_w, target_h = int(output_scale * 16 / 9), output_scale
        return target_w - target_w % 2, target_h - target_h % 2

    def _manual_crop_filter(self, config: Dict[str, Any]) -> str:
        crop_w = config.get("crop_w")
        crop_h = config.get("crop_h")
        if crop_w in (None, "") or crop_h in (None, ""):
            return ""
        width = int(crop_w)
        height = int(crop_h)
        if width <= 0 or height <= 0:
            return ""
        crop_x = int(config.get("crop_x") or 0)
        crop_y = int(config.get("crop_y") or 0)
        target_w, target_h = self._target_dimensions(config)
        return f"crop={width}:{height}:{crop_x}:{crop_y},scale={target_w}:{target_h}"

    def build_visual_filter(self, config: Dict[str, Any]) -> str:
        """Build the base visual transform shared by transcript and no-transcript clips."""
        target_w, target_h = self._target_dimensions(config)
        scale_filter = f"scale={target_w}:{target_h}:force_original_aspect_ratio=increase,crop={target_w}:{target_h}"
        content_parts = [scale_filter]

        manual_crop = self._manual_crop_filter(config)
        if manual_crop:
            content_parts.append(manual_crop)
        else:
            zoom = float(config.get("zoom", 1.0))
            if zoom > 1.0:
                offset_x = int(config.get("crop_offset_x", 0))
                offset_y = int(config.get("crop_offset_y", 0))
                content_parts.append(f"crop=iw/{zoom}:ih/{zoom}:(iw-ow)/2+{offset_x}:(ih-oh)/2+{offset_y},{scale_filter}")
        if bool(config.get("flip", False)):
            content_parts.append("hflip")
        return ",".join(content_parts)

    def _blur_region_chains(self, config: Dict[str, Any], current_v: str) -> tuple[list[str], str]:
        regions = config.get("blur_regions")
        if not isinstance(regions, list) or not regions:
            return [], current_v

        target_w, target_h = self._target_dimensions(config)
        chains: list[str] = []
        source = current_v
        for index, raw_region in enumerate(regions):
            if not isinstance(raw_region, dict):
                continue
            coords = (
                self._region_px(raw_region.get("x", 0), target_w),
                self._region_px(raw_region.get("y", 0), target_h),
                self._region_px(raw_region.get("w", 0), target_w),
                self._region_px(raw_region.get("h", 0), target_h),
            )
            if any(value is None for value in coords):
                logger.warning("render_service: skipping invalid blur region %s", index)
                continue
            x, y, width, height = coords
            if width <= 0 or height <= 0:
                logger.warning("render_service: skipping empty blur region %s", index)
                continue
            x = max(0, min(x, target_w - 2))
            y = max(0, min(y, target_h - 2))
            width = max(2, min(width, target_w - x))
            height = max(2, min(height, target_h - y))
            width -= width % 2
            height -= height % 2
            sigma = self._blur_sigma(raw_region.get("sigma", 10))
            blurred_label = f"[vblurredregion{index}]"
            output_label = f"[vregionblur{index}]"
            chains.append(
                f"{source}split=2[vbasecopy{index}][vregioncopy{index}];"
                f"[vregioncopy{index}]crop={width}:{height}:{x}:{y},gblur=sigma={sigma}:steps=3{blurred_label};"
                f"[vbasecopy{index}]{blurred_label}overlay={x}:{y}{output_label}"
            )
            source = output_label
        return chains, source

    @staticmethod
    def _region_px(value: Any, total: int) -> int | None:
        try:
            return round((float(value) / 100) * total)
        except (TypeError, ValueError, OverflowError):
            return None

    @staticmethod
    def _blur_sigma(value: Any) -> int:
        try:
            return max(1, min(int(value), 48))
        except (TypeError, ValueError, OverflowError):
            return 10

    def _build_filter_complex(self, ass_path: str, speed_ratio: float, config: Dict[str, Any]) -> str:
        video_chain = self.build_visual_filter_complex(
            config,
            speed_ratio=speed_ratio,
            ass_path=ass_path,
            include_subtitle=True,
        )
    
        background_config = config.get("background_audio", {})
        background_enabled = isinstance(background_config, dict) and background_config.get("enabled", True)
        if self._workflow_mode(config) == "subtitle_only":
            return video_chain
    
        if background_enabled:
            volume = background_config.get("volume", "-30dB")
            bg_atempo = self._atempo_chain(speed_ratio)
            if bg_atempo:
                audio_chain = f"[0:a]volume={volume},{bg_atempo}[bg];[1:a]anull[tts];[tts][bg]amix=inputs=2:duration=first:dropout_transition=2[a]"
            else:
                audio_chain = f"[0:a]volume={volume}[bg];[1:a]anull[tts];[tts][bg]amix=inputs=2:duration=first:dropout_transition=2[a]"
        else:
            audio_chain = "[1:a]anull[a]"
        return f"{video_chain};{audio_chain}"

    @staticmethod
    def _atempo_chain(speed_ratio: float) -> str:
        """Build chained atempo filters for a speed ratio (handles values outside [0.5, 2.0])."""
        if abs(speed_ratio - 1.0) < 0.01:
            return ""
        filters = []
        curr = speed_ratio
        while curr > 2.0:
            filters.append("atempo=2.0")
            curr /= 2.0
        while curr < 0.5:
            filters.append("atempo=0.5")
            curr /= 0.5
        filters.append(f"atempo={curr:.4f}")
        return ",".join(filters)

    def build_visual_filter_complex(
        self,
        config: Dict[str, Any],
        *,
        speed_ratio: float = 1.0,
        ass_path: str | None = None,
        include_subtitle: bool = False,
    ) -> str:
        target_w, target_h = self._target_dimensions(config)

        filter_parts = []
        content_filter = self.build_visual_filter(config)
        if bool(config.get("background_blur", False)):
            blur_filter = f"scale={target_w}:{target_h}:force_original_aspect_ratio=increase,crop={target_w}:{target_h},gblur=sigma=24:steps=3"
            filter_parts.append(
                f"[0:v]setpts=(PTS-STARTPTS)*{1 / speed_ratio},split=2[vblur][vcontent];"
                f"[vblur]{blur_filter}[vbg];"
                f"[vcontent]{content_filter}[vfg];"
                f"[vbg][vfg]overlay=(W-w)/2:(H-h)/2[vbase]"
            )
        else:
            filter_parts.append(f"[0:v]setpts=(PTS-STARTPTS)*{1 / speed_ratio},{content_filter}[vbase]")

        current_v = "[vbase]"
        blur_chains, current_v = self._blur_region_chains(config, current_v)
        filter_parts.extend(blur_chains)
        logo_chain = self._logo_filter_chain(config.get("logo", {}), current_v)
        if logo_chain:
            filter_parts.append(logo_chain)
            current_v = "[vlogo]"

        subtitle = config.get("subtitle", {}) if isinstance(config.get("subtitle"), dict) else {}
        if include_subtitle and ass_path and subtitle.get("enabled", True):
            ass_escaped = self._escape_filter_path(ass_path)
            filter_parts.append(f"{current_v}ass='{ass_escaped}'[v]")
        else:
            filter_parts.append(f"{current_v}null[v]")
        return ";".join(filter_parts)

    def _logo_filter_chain(self, logo_config: Any, current_v: str) -> str:
        if not isinstance(logo_config, dict) or not logo_config.get("enabled", False):
            return ""
        logo_path = str(logo_config.get("path") or "data/assets/logo.png")
        if not os.path.isabs(logo_path):
            logo_path = str(Path.cwd() / logo_path)
        if not os.path.exists(logo_path):
            return ""

        scale = float(logo_config.get("scale", 0.4))
        opacity = float(logo_config.get("opacity", 0.3))
        margin_h = int(logo_config.get("margin_h", 10))
        margin_v = int(logo_config.get("margin_v", 10))
        position = str(logo_config.get("position", "top-right"))
        if position == "top-left":
            overlay_pos = f"{margin_h}:{margin_v}"
        elif position == "bottom-right":
            overlay_pos = f"W-w-{margin_h}:H-h-{margin_v}"
        elif position == "bottom-left":
            overlay_pos = f"{margin_h}:H-h-{margin_v}"
        elif position == "manual":
            overlay_pos = f"{int(logo_config.get('x', margin_h) or margin_h)}:{int(logo_config.get('y', margin_v) or margin_v)}"
        else:
            overlay_pos = f"W-w-{margin_h}:{margin_v}"

        escaped_path = self._escape_filter_path(logo_path)
        return (
            f"movie='{escaped_path}',scale=iw*{scale}:ih*{scale},format=rgba,"
            f"colorchannelmixer=aa={opacity}[logo];{current_v}[logo]overlay={overlay_pos}[vlogo]"
        )

    def _encoder_options(self, config: Dict[str, Any]) -> tuple[str, bool, str, str, str, str]:
        encoder_config = config.get("encoder", {}) if isinstance(config.get("encoder"), dict) else {}
        use_gpu = bool(encoder_config.get("use_gpu", self._ffmpeg.use_gpu))
        encoder = self._ffmpeg.encoder if use_gpu else "libx264"
        is_nvenc = use_gpu and "nvenc" in encoder
        configured_preset = str(encoder_config.get("preset") or "")
        preset = configured_preset or ("p4" if is_nvenc else "veryfast")
        if not is_nvenc and preset == "p4":
            preset = "veryfast"
        crf = str(encoder_config.get("crf", 26))
        audio_bitrate = str(encoder_config.get("audio_bitrate", "160k"))
        fps = str(encoder_config.get("fps", 30))
        return encoder, is_nvenc, preset, crf, audio_bitrate, fps

    def _append_encode_options(self, cmd: list[str], *, is_nvenc: bool, preset: str, crf: str, audio_bitrate: str, fps: str, output_path: str) -> list[str]:
        if is_nvenc:
            cmd.extend(["-preset", preset, "-cq", crf])
        else:
            cmd.extend(["-preset", preset, "-crf", crf])
        cmd.extend([
            "-fps_mode", "cfr",
            "-r", fps,
            "-g", fps,
            "-keyint_min", fps,
            "-sc_threshold", "0",
            "-pix_fmt", "yuv420p",
            "-c:a", "aac",
            "-b:a", audio_bitrate,
            "-ar", "44100",
            "-ac", "2",
            output_path,
        ])
        return cmd

    def _build_subtitle_only_ffmpeg_command(
        self,
        video_path: str,
        filter_complex: str,
        output_path: str,
        config: Dict[str, Any],
    ) -> list[str]:
        encoder, is_nvenc, preset, crf, audio_bitrate, fps = self._encoder_options(config)
        cmd = [
            self._ffmpeg.ffmpeg_path, "-y",
            "-i", video_path,
            "-filter_complex", filter_complex,
            "-map", "[v]", "-map", "0:a?",
            "-c:v", encoder,
        ]
        return self._append_encode_options(
            cmd,
            is_nvenc=is_nvenc,
            preset=preset,
            crf=crf,
            audio_bitrate=audio_bitrate,
            fps=fps,
            output_path=output_path,
        )

    def _build_ffmpeg_command(
        self,
        video_path: str,
        audio_path: str,
        filter_complex: str,
        output_path: str,
        config: Dict[str, Any],
    ) -> list[str]:
        encoder, is_nvenc, preset, crf, audio_bitrate, fps = self._encoder_options(config)
        cmd = [
            self._ffmpeg.ffmpeg_path, "-y",
            "-i", video_path,
            "-i", audio_path,
            "-filter_complex", filter_complex,
            "-map", "[v]", "-map", "[a]",
            "-c:v", encoder,
        ]
        return self._append_encode_options(
            cmd,
            is_nvenc=is_nvenc,
            preset=preset,
            crf=crf,
            audio_bitrate=audio_bitrate,
            fps=fps,
            output_path=output_path,
        )

    def _create_ass_file(self, text: str, duration: float, output_path: str, config: Dict[str, Any]) -> None:
        subtitle = config.get("subtitle", {}) if isinstance(config.get("subtitle"), dict) else {}
        font_family = str(subtitle.get("font_family") or "Arial").replace(",", "\\,")
        font_size = int(subtitle.get("font_size", config.get("font_size", 24)))
        font_color = self._html_to_ass(str(subtitle.get("font_color", config.get("font_color", "#FFFFFF"))))
        outline_color = self._html_to_ass(str(subtitle.get("outline_color", config.get("outline_color", "#000000"))))
        outline_width = int(subtitle.get("outline_width", config.get("outline_width", 2)))
        shadow = int(subtitle.get("shadow", config.get("shadow", 0)))
        margin_l = int(subtitle.get("margin_l", 20))
        margin_r = int(subtitle.get("margin_r", 20))
        margin_v = int(subtitle.get("margin_v", 50))
        bold = -1 if subtitle.get("bold", True) else 0
        position = str(subtitle.get("position", "bottom"))
        alignment = self._ass_alignment(position, str(subtitle.get("alignment", "center")))
        end_time = self._to_ass_time(duration)
        dialogue = self._escape_dialogue(text)
        if dialogue and position == "manual":
            x = int(subtitle.get("x") or 960)
            y = int(subtitle.get("y") or 900)
            dialogue = f"{{\\pos({x},{y})}}{dialogue}"

        content = f"""[Script Info]
ScriptType: v4.00+
PlayResX: 1920
PlayResY: 1080

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Main,{font_family},{font_size},{font_color},&H000000FF,{outline_color},&H80000000,{bold},0,0,0,100,100,0,0,1,{outline_width},{shadow},{alignment},{margin_l},{margin_r},{margin_v},1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
        if dialogue:
            content += f"Dialogue: 0,0:00:00.00,{end_time},Main,,0,0,0,,{dialogue}\n"
        with open(output_path, "w", encoding="utf-8") as file:
            file.write(content)

    @staticmethod
    def _escape_filter_path(path: str) -> str:
        return path.replace("\\", "/").replace(":", "\\:").replace("'", "\\'")

    @staticmethod
    def _to_ass_time(seconds: float) -> str:
        hours = int(seconds // 3600)
        minutes = int((seconds % 3600) // 60)
        whole_seconds = int(seconds % 60)
        centiseconds = int((seconds % 1) * 100)
        return f"{hours}:{minutes:02d}:{whole_seconds:02d}.{centiseconds:02d}"

    @staticmethod
    def _html_to_ass(color: str) -> str:
        normalized = color.lstrip("#")
        if len(normalized) == 6:
            red, green, blue = normalized[0:2], normalized[2:4], normalized[4:6]
            return f"&H00{blue}{green}{red}"
        return "&H00FFFFFF"

    @staticmethod
    def _escape_dialogue(text: str) -> str:
        return text.replace("\\", "\\\\").replace("\n", "\\N") if text else ""

    @staticmethod
    def _ass_alignment(position: str, alignment: str) -> int:
        mapping = {
            ("bottom", "left"): 1,
            ("bottom", "center"): 2,
            ("bottom", "right"): 3,
            ("center", "left"): 4,
            ("center", "center"): 5,
            ("center", "right"): 6,
            ("top", "left"): 7,
            ("top", "center"): 8,
            ("top", "right"): 9,
        }
        return mapping.get((position, alignment), 2)
