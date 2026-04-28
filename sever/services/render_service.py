from __future__ import annotations

import asyncio
import logging
import os
from pathlib import Path
from typing import Any, Dict, Optional

from sever.core.ffmpeg import FFmpegRunner

logger = logging.getLogger(__name__)


class RenderService:
    """Service for rendering video segments with synced audio and subtitles."""

    def __init__(self, ffmpeg_runner: Optional[FFmpegRunner] = None):
        self._ffmpeg = ffmpeg_runner or FFmpegRunner()

    async def render_segment(
        self,
        video_path: str,
        audio_path: str,
        subtitle_text: str,
        output_path: str,
        render_config: Dict[str, Any]
    ) -> bool:
        video_duration = await self._ffmpeg.get_duration(video_path)
        audio_duration = await self._ffmpeg.get_duration(audio_path)
        if video_duration <= 0 or audio_duration <= 0:
            logger.error("render_service: invalid durations (v=%.2f, a=%.2f)", video_duration, audio_duration)
            return False

        sync_config = render_config.get("sync", {}) if isinstance(render_config.get("sync"), dict) else {}
        speed_ratio = self._speed_ratio(video_duration, audio_duration, sync_config)
        ass_path = Path(output_path).with_suffix(".ass")
        self._create_ass_file(subtitle_text, audio_duration, str(ass_path), render_config)

        filter_complex = self._build_filter_complex(str(ass_path), speed_ratio, render_config)
        cmd = self._build_ffmpeg_command(video_path, audio_path, filter_complex, output_path, render_config)

        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
            )
            _, stderr = await proc.communicate()
            if proc.returncode == 0:
                if ass_path.exists():
                    ass_path.unlink()
                return os.path.exists(output_path)
            logger.error("render_service: ffmpeg failed: %s", stderr.decode(errors="replace"))
        except Exception as exc:
            logger.error("render_service: render error: %s", exc)
        finally:
            if ass_path.exists():
                ass_path.unlink()
        return False

    def _speed_ratio(self, video_duration: float, audio_duration: float, sync_config: dict[str, Any]) -> float:
        mode = str(sync_config.get("mode") or "fast").lower()
        if mode == "smart":
            min_speed = float(sync_config.get("min_additional_speed", 0.5))
            max_speed = float(sync_config.get("max_additional_speed", 2.0))
        else:
            min_speed = 0.5
            max_speed = 2.0
        return max(min_speed, min(max_speed, video_duration / audio_duration))

    def _build_filter_complex(self, ass_path: str, speed_ratio: float, config: Dict[str, Any]) -> str:
        output_scale = int(config.get("output_scale", 480))
        orientation = str(config.get("orientation", "horizontal"))
        if orientation == "vertical":
            target_w, target_h = output_scale, int(output_scale * 16 / 9)
        else:
            target_w, target_h = int(output_scale * 16 / 9), output_scale
        target_w -= target_w % 2
        target_h -= target_h % 2

        vf_parts = [f"setpts={1 / speed_ratio}*PTS"]
        vf_parts.append(f"scale={target_w}:{target_h}:force_original_aspect_ratio=increase,crop={target_w}:{target_h}")

        zoom = float(config.get("zoom", 1.0))
        if zoom > 1.0:
            offset_x = int(config.get("crop_offset_x", 0))
            offset_y = int(config.get("crop_offset_y", 0))
            vf_parts.append(f"crop=iw/{zoom}:ih/{zoom}:(iw-ow)/2+{offset_x}:(ih-oh)/2+{offset_y}")
        if bool(config.get("flip", False)):
            vf_parts.append("hflip")

        ass_escaped = ass_path.replace("\\", "/").replace(":", "\\:")
        video_chain = f"[0:v]{','.join(vf_parts)}[vbase];[vbase]ass='{ass_escaped}'[v]"

        background_config = config.get("background_audio", {})
        background_enabled = isinstance(background_config, dict) and background_config.get("enabled", True)
        if background_enabled:
            volume = background_config.get("volume", "-28dB")
            audio_chain = f"[0:a]volume={volume}[bg];[1:a]anull[tts];[tts][bg]amix=inputs=2:duration=longest:dropout_transition=2[a]"
        else:
            audio_chain = "[1:a]anull[a]"
        return f"{video_chain};{audio_chain}"

    def _build_ffmpeg_command(
        self,
        video_path: str,
        audio_path: str,
        filter_complex: str,
        output_path: str,
        config: Dict[str, Any],
    ) -> list[str]:
        encoder_config = config.get("encoder", {}) if isinstance(config.get("encoder"), dict) else {}
        use_gpu = bool(encoder_config.get("use_gpu", self._ffmpeg.use_gpu))
        encoder = self._ffmpeg.encoder if use_gpu else "libx264"
        preset = str(encoder_config.get("preset") or ("p4" if use_gpu and "nvenc" in encoder else "veryfast"))
        crf = str(encoder_config.get("crf", 26))
        audio_bitrate = str(encoder_config.get("audio_bitrate", "160k"))
        fps = str(encoder_config.get("fps", 30))

        cmd = [
            self._ffmpeg.ffmpeg_path, "-y",
            "-i", video_path,
            "-i", audio_path,
            "-filter_complex", filter_complex,
            "-map", "[v]", "-map", "[a]",
            "-c:v", encoder,
        ]
        if use_gpu and "nvenc" in encoder:
            cmd.extend(["-preset", preset, "-cq", crf])
        else:
            cmd.extend(["-preset", preset, "-crf", crf])
        cmd.extend([
            "-r", fps,
            "-fps_mode", "cfr",
            "-g", fps,
            "-keyint_min", fps,
            "-sc_threshold", "0",
            "-pix_fmt", "yuv420p",
            "-c:a", "aac",
            "-b:a", audio_bitrate,
            "-ar", "44100",
            output_path,
        ])
        return cmd

    def _create_ass_file(self, text: str, duration: float, output_path: str, config: Dict[str, Any]) -> None:
        subtitle = config.get("subtitle", {}) if isinstance(config.get("subtitle"), dict) else {}
        font_family = str(subtitle.get("font_family") or "Arial").replace(",", "\\,")
        font_size = int(subtitle.get("font_size", config.get("font_size", 24)))
        font_color = self._html_to_ass(str(subtitle.get("font_color", config.get("font_color", "#FFFFFF"))))
        outline_color = self._html_to_ass(str(subtitle.get("outline_color", config.get("outline_color", "#000000"))))
        outline_width = int(subtitle.get("outline_width", config.get("outline_width", 2)))
        margin_v = int(subtitle.get("margin_v", 50))
        bold = -1 if subtitle.get("bold", True) else 0
        alignment = self._ass_alignment(str(subtitle.get("position", "bottom")), str(subtitle.get("alignment", "center")))
        end_time = self._to_ass_time(duration)
        dialogue = self._escape_dialogue(text)

        content = f"""[Script Info]
ScriptType: v4.00+
PlayResX: 1920
PlayResY: 1080

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Main,{font_family},{font_size},{font_color},&H000000FF,{outline_color},&H80000000,{bold},0,0,0,100,100,0,0,1,{outline_width},0,{alignment},20,20,{margin_v},1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
        if dialogue:
            content += f"Dialogue: 0,0:00:00.00,{end_time},Main,,0,0,0,,{dialogue}\n"
        with open(output_path, "w", encoding="utf-8") as file:
            file.write(content)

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
