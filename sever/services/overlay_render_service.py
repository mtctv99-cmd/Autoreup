"""Overlay-based render service for TTS-video synchronization.

Replaces the cut-per-segment + concat model with a single-pass overlay render.
The video source is kept at original duration; TTS audio is positioned at absolute
timestamps; original audio is muted in speech regions.
"""

from __future__ import annotations
from sever.services.qc_service import AudioQualityError

import asyncio
import logging
import os
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

from sever.config.static import get_scratch_dir
from sever.core.ffmpeg import FFmpegRunner
from sever.core.hwaccel import HWAccelConfig, build_encode_flags, normalize_preset

logger = logging.getLogger(__name__)


class OverlayRenderError(RuntimeError):
    """Typed overlay render failure carrying a stable category.

    The worker used to receive only a bare ``False`` from every failure path,
    so NVENC slot exhaustion, timeouts, tempo misfits and missing artifacts
    were indistinguishable in Redis/logs. Category is fixed-vocabulary and
    safe to persist; the original exception stays chained for debugging.
    """

    def __init__(self, category: str, message: str = "") -> None:
        self.category = category
        super().__init__(message or f"overlay_render category={category}")


def _classify_overlay_error(exc: BaseException) -> str:
    """Map an exception to a fixed overlay failure category (no raw text)."""
    message = str(exc).lower()
    if isinstance(exc, TimeoutError) or "timed out" in message or "timeout" in message:
        return "ffmpeg_timeout"
    if "cannot fit" in message or "tempo" in message or "shortage_ms" in message:
        return "tempo_unfit"
    if "nvenc capacity" in message or "no capable" in message or "no nvenc" in message:
        return "nvenc_capacity"
    if (
        "openencodesessionex" in message
        or "hardware encoder failed" in message
        or "incompatible client key" in message
        or "error while opening encoder" in message
    ):
        return "nvenc_session"
    if "out of memory" in message or "outofmemory" in message or "cuda" in message:
        return "nvenc_session"
    if "sticker" in message or "boxblur" in message or "region" in message:
        return "render_config"
    if "missing" in message or "not found" in message or "no such file" in message:
        return "missing_artifact"
    return "render_failed"


def _overlay_render_timeout() -> float:
    """Single-pass overlay render timeout; heavy Telea chunks exceed 20 min."""
    try:
        from sever.config.static import _get_positive_float_env
        return _get_positive_float_env("SEVER_OVERLAY_RENDER_TIMEOUT_SECONDS", 2400.0)
    except Exception:
        return 2400.0


def _db_to_linear(db: float) -> float:
    """Convert a dB gain to a linear multiplier, clamped to attenuation only."""
    return 10.0 ** (min(0.0, float(db)) / 20.0)


def _volume_to_linear(raw: Any) -> float:
    """Parse a configured volume ("-20dB", "-20", "0.5") into a linear multiplier."""
    text = str(raw).strip()
    if not text:
        return 1.0
    if text.lower().endswith("db"):
        return _db_to_linear(float(text[:-2]))
    value = float(text)
    # Negative plain numbers mean dB (the render config writes "-20" for -20dB).
    return _db_to_linear(value) if value < 0 else value


def _frames_complete(written: int, total: int) -> bool:
    """True when the encoder consumed essentially every source frame.

    A broken pipe can still exit 0 and leave a valid but truncated file, so
    returncode alone is not proof the inpaint stream is complete.
    """
    return total <= 0 or written >= total * 0.98


def _bright_glyph_mask(roi, kernel, limit=None):
    """Mask of subtitle glyph pixels (bright core plus its dark stroke).

    Subtitles are white with a dark outline. The white core alone leaves the
    outline behind as a ghost, and a plain dilation of the core smears a wide
    halo over the scene; combining the core with the dark stroke that surrounds
    it gives a mask that hugs the glyphs. Unlike filling the detection polygon
    itself, the background between glyphs stays intact, which is what keeps the
    inpainted area from looking like a blurred box.
    """
    import cv2
    import numpy as np

    gray = cv2.cvtColor(roi, cv2.COLOR_BGR2GRAY)
    _, bright = cv2.threshold(gray, 195, 255, cv2.THRESH_BINARY)
    hat_kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (25, 5))
    dark = cv2.morphologyEx(gray, cv2.MORPH_BLACKHAT, hat_kernel)
    dark_bin = ((dark > 30).astype(np.uint8)) * 255
    bright_near = cv2.dilate(bright, kernel, iterations=2)
    stroke = cv2.bitwise_and(dark_bin, bright_near)
    core = cv2.bitwise_and(bright, cv2.dilate(dark_bin, kernel, iterations=3))
    glyphs = cv2.bitwise_or(core, stroke)
    if np.count_nonzero(glyphs) == 0 and np.count_nonzero(bright) > 0:
        # Keep a dark outline around a real bright core. When the core is empty
        # (coloured/dark text), leave the mask empty so the caller fills the
        # detection band instead of shipping the text.
        glyphs = cv2.bitwise_or(bright, cv2.dilate(dark_bin, kernel, iterations=2))
    if limit is not None:
        glyphs = cv2.bitwise_and(glyphs, limit)
    mask = cv2.dilate(glyphs, kernel, iterations=2)
    if limit is not None:
        mask = cv2.bitwise_and(mask, cv2.dilate(limit, kernel, iterations=2))
    return mask


def _glyph_mask_from_roi(
    roi, kernel, polygons=None, offset_x: int = 0, offset_y: int = 0,
    bright_fallback: bool = False, fill_when_empty: bool = False,
):
    """Build an inpaint mask for text glyphs inside a region ROI.

    OCR polygons bound the text; the mask inside them is built from the bright
    glyph pixels, not from the polygon itself, so the background between glyphs
    survives. Without polygons the stroke band (top-hat/black-hat) is used, and
    ``bright_fallback`` lets subtitle regions fall back to the brightness mask
    when the band is too wide to be trusted (dense dialogue boxes). Returns None
    when the frame carries no usable text.
    """
    import cv2
    import numpy as np

    height, width = roi.shape[:2]
    if height <= 0 or width <= 0:
        return None
    area = float(height * width)

    if polygons:
        limit = np.zeros((height, width), dtype=np.uint8)
        for poly in polygons:
            try:
                pts = np.asarray(poly, dtype=np.int32) - np.array([offset_x, offset_y], dtype=np.int32)
                if bright_fallback:
                    # For dynamic subtitles across multi-second segments, text length
                    # varies frame-by-frame. A 1-frame polygon sets the vertical text band
                    # but covers the full horizontal line so words in other frames are not clipped.
                    py0 = max(0, int(pts[:, 1].min()) - 4)
                    py1 = min(height, int(pts[:, 1].max()) + 4)
                    limit[py0:py1, :] = 255
                else:
                    cv2.fillPoly(limit, [pts], 255)
            except Exception:
                continue
        limit_area = np.count_nonzero(limit)
        if limit_area == 0:
            return None
        mask = _bright_glyph_mask(roi, kernel, limit)
        # Fill the band only when no glyph or outline survives thresholding.
        # A sparse-but-real mask is widened by _bright_glyph_mask; replacing it
        # with the full band is what produced the visible smear.
        if np.count_nonzero(mask) < 0.02 * limit_area and (fill_when_empty or not bright_fallback):
            gray = cv2.cvtColor(roi, cv2.COLOR_BGR2GRAY)
            bright = cv2.bitwise_and(cv2.threshold(gray, 195, 255, cv2.THRESH_BINARY)[1], limit)
            # Coloured/dark text misses the 195 gate entirely; fill the band for
            # it. Bright-but-sparse glyphs are handled by the widened mask.
            if np.count_nonzero(bright) == 0:
                return cv2.dilate(limit, kernel, iterations=1)
        return mask

    gray = cv2.cvtColor(roi, cv2.COLOR_BGR2GRAY)
    if int(gray.max()) - int(gray.min()) < 15:
        return None
    # Glyph strokes are thin high-frequency structures. Top-hat/black-hat
    # isolate them from smooth backgrounds, unlike Otsu, which splits a bright
    # sky or a shirt into "text" and inpaints the scene.
    stroke_kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (25, 5))
    bright = cv2.morphologyEx(gray, cv2.MORPH_TOPHAT, stroke_kernel)
    dark = cv2.morphologyEx(gray, cv2.MORPH_BLACKHAT, stroke_kernel)
    binary = (((bright > 30) | (dark > 30)).astype(np.uint8)) * 255

    # Glyph strokes form one or two horizontal bands. Build the mask from the
    # rows that carry strokes; a band spanning most of the ROI is scene edges.
    row_density = np.count_nonzero(binary, axis=1) / float(width)
    stroke_rows = np.where(row_density >= 0.01)[0]
    if len(stroke_rows) >= 2:
        band_top = int(stroke_rows[0])
        band_bottom = int(stroke_rows[-1]) + 1
        # A single subtitle line can fill most of a tight ROI; only a band that
        # spans essentially the whole box is scene structure.
        if band_bottom - band_top <= 0.92 * height:
            binary[:band_top] = 0
            binary[band_bottom:] = 0
            cols = np.where(np.any(binary > 0, axis=0))[0]
            if (
                np.count_nonzero(binary) > 0
                and len(cols) >= 2
                and (cols[-1] - cols[0]) >= 0.08 * width
                and 0.005 * area <= np.count_nonzero(binary) <= 0.30 * area
            ):
                return cv2.dilate(binary, kernel, iterations=1)

    if fill_when_empty and np.count_nonzero(binary) > 0:
        # Coloured or very dark text can miss both the tophat/blackhat gates and
        # the 195 brightness threshold. Keep a tight stroke band instead of
        # shipping the source line; full-ROI gradient scenes still fail the
        # 0.92-height gate below.
        band_rows = np.where(row_density >= 0.005)[0]
        if len(band_rows) >= 2:
            band_top, band_bottom = int(band_rows[0]), int(band_rows[-1]) + 1
            if band_bottom - band_top <= 0.92 * height:
                band = np.zeros_like(binary)
                band[band_top:band_bottom, :] = binary[band_top:band_bottom, :]
                if np.count_nonzero(band) > 0:
                    return cv2.dilate(band, kernel, iterations=2)

    if not bright_fallback:
        return None

    # Subtitle boxes whose scene texture fills the whole ROI: fall back to the
    # brightness mask. The gate runs on the undilated glyph core so a tight line
    # of text is not rejected for its halo, and the band clip keeps a bright
    # scene (which covers the whole ROI) out.
    gray_bright = cv2.threshold(gray, 195, 255, cv2.THRESH_BINARY)[1]
    # White glyphs carry a dark outline; keep bright pixels that sit on a dark
    # stroke so a bright robe or sky behind the line does not widen the band.
    hat_kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (25, 5))
    dark_strokes = cv2.morphologyEx(gray, cv2.MORPH_BLACKHAT, hat_kernel)
    dark_dilated = cv2.dilate(((dark_strokes > 30).astype(np.uint8)) * 255, kernel, iterations=3)
    on_outline = cv2.bitwise_and(gray_bright, dark_dilated)
    if np.count_nonzero(on_outline) >= 0.002 * area:
        gray_bright = on_outline
    row_counts = np.count_nonzero(gray_bright, axis=1)
    rows = np.where(row_counts >= 0.005 * width)[0]
    if len(rows) < 2:
        return None
    # Take the densest run of text rows instead of first-to-last: a bright
    # highlight elsewhere in the box would otherwise stretch the band to the
    # whole ROI and get the frame rejected.
    groups: list[list[int]] = [[int(rows[0])]]
    for row in rows[1:]:
        if int(row) - groups[-1][-1] <= 3:
            groups[-1].append(int(row))
        else:
            groups.append([int(row)])
    best = max(groups, key=lambda group: int(sum(row_counts[group])))
    best_sum = int(sum(row_counts[best]))
    strong = [group for group in groups if int(sum(row_counts[group])) >= 0.5 * best_sum]
    band_top, band_bottom = strong[0][0], strong[-1][-1] + 1
    if band_bottom - band_top > 0.92 * height:
        band_top, band_bottom = best[0], best[-1] + 1
    if band_bottom - band_top > 0.92 * height:
        return None
    gray_bright[:band_top] = 0
    gray_bright[band_bottom:] = 0
    core = np.count_nonzero(gray_bright)
    if not (0.002 * area <= core <= 0.45 * area):
        return None
    cols = np.where(np.any(gray_bright > 0, axis=0))[0]
    if len(cols) < 2 or (cols[-1] - cols[0]) < 0.08 * width:
        return None
    return cv2.dilate(gray_bright, kernel, iterations=2)


@dataclass
class OverlayPlanEntry:
    """A single entry in the overlay plan representing one TTS segment."""

    segment_index: int
    abs_start_ms: float
    abs_end_ms: float
    tts_path: str
    tts_duration_ms: float
    translated_text: str
    plan_start_ms: float = 0.0  # actual start position for TTS in final video
    plan_duration_ms: float = 0.0  # effective duration (after atempo)
    atempo: float = 1.0  # 1.0 = no change, >1.0 = speed up TTS
    borrow_left_ms: float = 0.0
    borrow_right_ms: float = 0.0


@dataclass
class OverlayPlan:
    """Complete overlay plan for all TTS segments."""

    entries: List[OverlayPlanEntry] = field(default_factory=list)
    total_duration_ms: float = 0.0


class OverlayRenderService:
    """Service for overlay-based video rendering with TTS audio positioning.

    Instead of cutting video into segments and stretching each one, this service
    keeps the original video intact and overlays TTS audio at absolute timestamps,
    muting the original audio in speech regions.
    """

    def __init__(self, ffmpeg_runner: Optional[FFmpegRunner] = None):
        self._ffmpeg = ffmpeg_runner or FFmpegRunner()

    # ─── 5.1: Build Overlay Plan ───────────────────────────────────────────

    def _build_overlay_plan(
        self,
        segments: List[Dict[str, Any]],
        total_duration_ms: float,
        config: Dict[str, Any],
    ) -> OverlayPlan:
        """Build an overlay plan positioning each TTS segment on the timeline.

        For each segment, determines the optimal start position and atempo factor:
        - If TTS fits within the segment window: preserve its onset, atempo=1.0
        - If TTS overflows: borrow from adjacent gaps, then apply atempo ≤ max_atempo

        Args:
            segments: List of segment dicts with abs_start_ms, abs_end_ms,
                      tts_path, tts_duration_ms, translated_text.
            total_duration_ms: Total duration of the source video in milliseconds.
            config: Render config dict containing overlay settings.

        Returns:
            OverlayPlan with positioned entries.
        """
        overlay_config = config.get("overlay", {})
        # Vietnamese dubbing may need up to 1.4x to fit long translations into
        # short speech windows; 1.25x left 100-400ms overflows unschedulable.
        max_atempo = min(1.4, max(1.0, float(overlay_config.get("max_atempo", 1.4))))
        min_gap_keep_ms = max(0.0, float(overlay_config.get("min_gap_keep_ms", 100)))

        # Reserve the complete suffix at the tempo cap before placing any audio.
        # This lets a long utterance borrow later silence without starving the last.
        latest_starts = [0.0] * len(segments)
        deadline = total_duration_ms
        for index in range(len(segments) - 1, -1, -1):
            latest_starts[index] = deadline - float(segments[index]["tts_duration_ms"]) / max_atempo
            deadline = latest_starts[index] - min_gap_keep_ms
        if segments and latest_starts[0] < -0.001 and config.get("_workflow_mode") != "original_vocals":
            raise AudioQualityError(f"overlay_quality: segment 0 cannot fit at tempo <= {max_atempo}; shortage_ms={-latest_starts[0]:.3f}")

        entries: List[OverlayPlanEntry] = []
        last_occupied_end_ms = 0.0

        for i, seg in enumerate(segments):
            abs_start = float(seg["abs_start_ms"])
            abs_end = float(seg["abs_end_ms"])
            tts_duration = float(seg["tts_duration_ms"])
            tts_path = str(seg["tts_path"])
            translated_text = str(seg.get("translated_text", seg.get("translated", "")))

            window = max(0.0, abs_end - abs_start)

            entry = OverlayPlanEntry(
                segment_index=i,
                abs_start_ms=abs_start,
                abs_end_ms=abs_end,
                tts_path=tts_path,
                tts_duration_ms=tts_duration,
                translated_text=translated_text,
            )

            if config.get("_workflow_mode") == "original_vocals":
                entry.plan_start_ms = abs_start
                entry.plan_duration_ms = max(0.0, abs_end - abs_start)
                entries.append(entry)
                continue

            earliest_start = last_occupied_end_ms + (min_gap_keep_ms if i > 0 else 0.0)
            candidate_start = max(earliest_start, abs_start)
            # Prefer the original onset mapping, but permit borrowing reserved
            # suffix slack when the original next-onset deadline is too tight.
            suffix_deadline = (latest_starts[i + 1] - min_gap_keep_ms
                               if i + 1 < len(segments) else total_duration_ms)
            preferred_deadline = (float(segments[i + 1]["abs_start_ms"]) - min_gap_keep_ms
                                  if i + 1 < len(segments) else total_duration_ms)
            hard_deadline = min(suffix_deadline, max(preferred_deadline,
                                candidate_start + tts_duration / max_atempo))
            available_span = max(0.0, hard_deadline - candidate_start)
            if available_span <= 0:
                raise AudioQualityError(f"overlay_quality: segment {i} cannot fit; shortage_ms={tts_duration / max_atempo - available_span:.3f}")

            if tts_duration <= available_span:
                # Fits within available span — anchor to speech onset (candidate_start)
                plan_start = candidate_start
                entry.plan_start_ms = plan_start
                entry.plan_duration_ms = tts_duration
                entry.atempo = 1.0
                entry.borrow_left_ms = max(0.0, abs_start - plan_start)
                entry.borrow_right_ms = max(0.0, (plan_start + tts_duration) - abs_end)
            else:
                # Overflows available span — apply dynamic atempo capped at max_atempo
                needed_atempo = tts_duration / available_span
                atempo = min(needed_atempo, max_atempo)
                effective_dur = tts_duration / atempo

                entry.atempo = atempo
                entry.plan_start_ms = candidate_start
                entry.plan_duration_ms = effective_dur
                entry.borrow_left_ms = max(0.0, abs_start - candidate_start)
                entry.borrow_right_ms = max(0.0, (candidate_start + effective_dur) - abs_end)

            planned_end = entry.plan_start_ms + entry.plan_duration_ms
            if entry.plan_start_ms < 0 or planned_end > min(hard_deadline, total_duration_ms) + 0.001:
                shortage = planned_end - min(hard_deadline, total_duration_ms)
                raise AudioQualityError(
                    f"overlay_quality: segment {i} cannot fit at tempo <= {max_atempo}; "
                    f"shortage_ms={shortage:.3f}, deadline_ms={hard_deadline:.3f}"
                )
            last_occupied_end_ms = entry.plan_start_ms + entry.plan_duration_ms
            entries.append(entry)

        return OverlayPlan(entries=entries, total_duration_ms=total_duration_ms)

    def _build_overlay_plan_with_stretch(
        self,
        segments: List[Dict[str, Any]],
        total_duration_ms: float,
        config: Dict[str, Any],
    ) -> tuple[OverlayPlan, float, List[Dict[str, Any]], float]:
        """Plan the chunk, stretching the video timeline when TTS cannot fit.

        A few translations are so long that even the atempo cap cannot fit them
        into the source speech window. Slowing that chunk's video uniformly
        (setpts) widens every window by the same factor, so the dub stays in
        sync instead of being clipped or sped up unintelligibly.
        """
        try:
            plan = self._build_overlay_plan(segments, total_duration_ms, config)
            logger.info("overlay_render: fit_path=strict segments=%d", len(segments))
            return plan, 1.0, segments, total_duration_ms
        except AudioQualityError:
            overlay = config.get("overlay", {})
            if not isinstance(overlay, dict):
                overlay = {}
            max_stretch = min(2.0, max(1.0, float(overlay.get("max_video_stretch", 1.5))))
            if max_stretch <= 1.0:
                if overlay.get("lenient_fit", True):
                    logger.warning(
                        "overlay_render: fit_path=lenient stretch disabled; using legacy lenient placement (segments=%d)",
                        len(segments),
                    )
                    return (
                        self._build_overlay_plan_lenient(segments, total_duration_ms, config),
                        1.0,
                        segments,
                        total_duration_ms,
                    )
                raise
            factor = 1.05
            while factor <= max_stretch + 1e-9:
                scaled = [
                    {
                        **segment,
                        "abs_start_ms": float(segment["abs_start_ms"]) * factor,
                        "abs_end_ms": float(segment["abs_end_ms"]) * factor,
                    }
                    for segment in segments
                ]
                try:
                    plan = self._build_overlay_plan(
                        scaled, total_duration_ms * factor, config
                    )
                except AudioQualityError:
                    factor += 0.05
                    continue
                logger.warning(
                    "overlay_render: fit_path=stretch stretched video %.2fx to fit long TTS (segments=%d)",
                    factor,
                    len(segments),
                )
                return plan, factor, scaled, total_duration_ms * factor
            if overlay.get("lenient_fit", True):
                logger.warning(
                    "overlay_render: fit_path=lenient TTS still overflows at %.2fx; using legacy lenient placement (segments=%d)",
                    max_stretch,
                    len(segments),
                )
                return (
                    self._build_overlay_plan_lenient(segments, total_duration_ms, config),
                    1.0,
                    segments,
                    total_duration_ms,
                )
            raise

    def _build_overlay_plan_lenient(
        self,
        segments: List[Dict[str, Any]],
        total_duration_ms: float,
        config: Dict[str, Any],
    ) -> OverlayPlan:
        """Pre-0.1.30 placement: never fails; overflow may overlap the next onset.

        Restores the historical behaviour where a few overlong translations still
        produced a video instead of failing the whole chunk.
        """
        overlay_config = config.get("overlay", {})
        max_atempo = min(1.4, max(1.0, float(overlay_config.get("max_atempo", 1.4))))
        min_gap_keep_ms = max(0.0, float(overlay_config.get("min_gap_keep_ms", 100)))
        entries: list[OverlayPlanEntry] = []
        last_occupied_end_ms = 0.0
        for i, seg in enumerate(segments):
            abs_start = float(seg["abs_start_ms"])
            abs_end = float(seg["abs_end_ms"])
            tts_duration = float(seg["tts_duration_ms"])
            earliest_start = last_occupied_end_ms + (min_gap_keep_ms if i > 0 else 0.0)
            candidate_start = max(abs_start, earliest_start)
            if i < len(segments) - 1:
                next_start = float(segments[i + 1]["abs_start_ms"])
                hard_deadline = max(candidate_start + 100.0, next_start - min_gap_keep_ms)
            else:
                hard_deadline = total_duration_ms
            available_span = max(100.0, hard_deadline - candidate_start)
            if tts_duration <= available_span:
                plan_start, plan_duration, atempo = candidate_start, tts_duration, 1.0
            else:
                atempo = min(tts_duration / available_span, max_atempo)
                plan_duration = tts_duration / atempo
                plan_start = candidate_start
            entries.append(
                OverlayPlanEntry(
                    segment_index=i,
                    abs_start_ms=abs_start,
                    abs_end_ms=abs_end,
                    tts_path=str(seg["tts_path"]),
                    tts_duration_ms=tts_duration,
                    translated_text=str(seg.get("translated_text", seg.get("translated", ""))),
                    plan_start_ms=plan_start,
                    plan_duration_ms=plan_duration,
                    atempo=atempo,
                    borrow_left_ms=max(0.0, abs_start - plan_start),
                    borrow_right_ms=max(0.0, (plan_start + plan_duration) - abs_end),
                )
            )
            last_occupied_end_ms = plan_start + plan_duration
        return OverlayPlan(entries=entries, total_duration_ms=total_duration_ms)

    # ─── 5.2: Build TTS Track ──────────────────────────────────────────────

    async def _build_tts_track(
        self,
        plan: OverlayPlan,
        total_duration_ms: float,
        output_path: str,
    ) -> bool:
        """Build a single WAV file with all TTS segments positioned at plan_start_ms.

        Uses FFmpeg filter_complex with adelay and atempo filters to position each
        TTS segment at its absolute timeline position, then mixes all into one track.

        For efficiency with many segments (>50), batches into groups and mixes in stages.

        Args:
            plan: The overlay plan with positioned entries.
            total_duration_ms: Total duration of the source video in ms.
            output_path: Path to write the output WAV file.

        Returns:
            True on success, False on failure.
        """
        if not plan.entries:
            logger.warning("overlay_render: no entries in plan, generating silence track")
            return await self._generate_silence(total_duration_ms, output_path)

        batch_size = 50
        entries = plan.entries

        if len(entries) <= batch_size:
            return await self._build_tts_track_batch(entries, total_duration_ms, output_path)

        # Multi-stage mixing for large segment counts
        temp_dir = Path(get_scratch_dir()) / f"sever-tts-mix-{uuid.uuid4().hex}"
        temp_dir.mkdir(parents=True, exist_ok=True)

        try:
            stage_outputs: List[str] = []
            for batch_idx in range(0, len(entries), batch_size):
                batch = entries[batch_idx : batch_idx + batch_size]
                batch_output = str(temp_dir / f"batch_{batch_idx}.wav")
                success = await self._build_tts_track_batch(
                    batch, total_duration_ms, batch_output
                )
                if not success:
                    logger.error("overlay_render: batch %d failed", batch_idx)
                    return False
                stage_outputs.append(batch_output)

            # Final mix of all batches
            return await self._mix_audio_files(stage_outputs, total_duration_ms, output_path)
        finally:
            # Cleanup temp batch files
            for f in temp_dir.glob("*.wav"):
                try:
                    f.unlink()
                except OSError:
                    pass
            try:
                temp_dir.rmdir()
            except OSError:
                pass

    async def _build_tts_track_batch(
        self,
        entries: List[OverlayPlanEntry],
        total_duration_ms: float,
        output_path: str,
    ) -> bool:
        """Build a TTS track for a batch of entries using FFmpeg filter_complex.

        Each entry gets: [i:a]atempo=X,adelay=Y|Y[ai]
        Then all are mixed: [a0][a1]...[aN]amix=inputs=N:duration=longest[out]
        """
        if not entries:
            return await self._generate_silence(total_duration_ms, output_path)

        inputs: List[str] = []
        filter_parts: List[str] = []
        mix_labels: List[str] = []

        for idx, entry in enumerate(entries):
            inputs.extend(["-i", entry.tts_path])
            label = f"a{idx}"

            # Build per-input filter chain
            # Normalise to a known mono 48kHz layout first so adelay/apad/amix
            # behave identically regardless of the source file's sample rate
            # (TTS engines emit 22.05/24/44.1/48 kHz). Without this, a sample
            # based pad length is wrong for non-48kHz inputs.
            filters: List[str] = ["aresample=48000", "aformat=channel_layouts=mono"]
            if entry.atempo != 1.0:
                filters.append(f"atempo={entry.atempo:.6f}")

            delay_ms = int(entry.plan_start_ms)
            filters.append(f"adelay={delay_ms}|{delay_ms}")

            # Pad to total duration (in seconds) to ensure consistent length for
            # amix — duration based padding is sample-rate independent.
            pad_seconds = total_duration_ms / 1000.0
            filters.append(f"apad=whole_dur={pad_seconds:.3f}")

            filter_chain = ",".join(filters)
            filter_parts.append(f"[{idx}:a]{filter_chain}[{label}]")
            mix_labels.append(f"[{label}]")

        # Mix all streams
        mix_input = "".join(mix_labels)
        n_inputs = len(entries)
        # normalize=0 keeps per-clip loudness, but overlapping TTS spans then sum
        # and can exceed full scale. A soft limiter after the mix guards against
        # clipping without ducking the common single-speaker case.
        filter_parts.append(
            f"{mix_input}amix=inputs={n_inputs}:duration=longest:normalize=0[mixed];"
            f"[mixed]alimiter=limit=0.98[out]"
        )

        filter_complex = ";".join(filter_parts)

        # Build total duration in seconds for output trimming
        total_seconds = total_duration_ms / 1000.0

        cmd = [
            self._ffmpeg.ffmpeg_path,
            "-hide_banner",
            "-y",
        ]
        cmd.extend(inputs)
        cmd.extend([
            "-filter_complex", filter_complex,
            "-map", "[out]",
            "-t", f"{total_seconds:.3f}",
            "-ar", "48000",
            "-ac", "1",
            output_path,
        ])

        try:
            await self._ffmpeg._run_command(cmd, timeout=300)
            return True
        except Exception as e:
            logger.error("overlay_render: _build_tts_track_batch failed: %s", e)
            return False

    async def _mix_audio_files(
        self,
        paths: List[str],
        total_duration_ms: float,
        output_path: str,
    ) -> bool:
        """Mix multiple audio files into one using amix."""
        if not paths:
            return await self._generate_silence(total_duration_ms, output_path)

        if len(paths) == 1:
            # Just copy the single file
            import shutil
            try:
                shutil.copy2(paths[0], output_path)
                return True
            except OSError as e:
                logger.error("overlay_render: copy failed: %s", e)
                return False

        inputs: List[str] = []
        labels: List[str] = []
        filter_parts: List[str] = []

        for idx, path in enumerate(paths):
            inputs.extend(["-i", path])
            label = f"s{idx}"
            filter_parts.append(f"[{idx}:a]anull[{label}]")
            labels.append(f"[{label}]")

        mix_input = "".join(labels)
        filter_parts.append(
            f"{mix_input}amix=inputs={len(paths)}:duration=longest:normalize=0[out]"
        )

        total_seconds = total_duration_ms / 1000.0
        filter_complex = ";".join(filter_parts)

        cmd = [
            self._ffmpeg.ffmpeg_path,
            "-hide_banner",
            "-y",
        ]
        cmd.extend(inputs)
        cmd.extend([
            "-filter_complex", filter_complex,
            "-map", "[out]",
            "-t", f"{total_seconds:.3f}",
            "-ar", "48000",
            "-ac", "1",
            output_path,
        ])

        try:
            await self._ffmpeg._run_command(cmd, timeout=300)
            return True
        except Exception as e:
            logger.error("overlay_render: _mix_audio_files failed: %s", e)
            return False

    async def _generate_silence(self, duration_ms: float, output_path: str) -> bool:
        """Generate a silent WAV file of the specified duration."""
        duration_s = duration_ms / 1000.0
        cmd = [
            self._ffmpeg.ffmpeg_path,
            "-hide_banner",
            "-y",
            "-f", "lavfi",
            "-i", f"anullsrc=r=48000:cl=mono",
            "-t", f"{duration_s:.3f}",
            output_path,
        ]
        try:
            await self._ffmpeg._run_command(cmd, timeout=60)
            return True
        except Exception as e:
            logger.error("overlay_render: _generate_silence failed: %s", e)
            return False

    # ─── 5.3: Build Mute Mask ──────────────────────────────────────────────

    def _build_mute_mask(
        self,
        plan: OverlayPlan,
        volume: float = 0.0316227766,
        pad_s: float = 0.3,
        fade_s: float = 0.15,
        base_volume: float = 1.0,
    ) -> str:
        """Generate FFmpeg volume filter to duck original audio in speech regions.

        Widens each speech region by ``pad_s`` on each side and applies a
        ``fade_s`` quadratic fade at both edges for smooth, pop-free transitions.
        The fade sits at the outer edge of the padded region, so the duck holds
        full depth from ``pad_s - fade_s`` before the speech until the same
        margin after it. Both are configurable via the render profile so noisy
        sources can use a wider window.

        ``base_volume`` is the gain outside speech regions (the configured
        background level); ``volume`` is the gain inside them.
        """
        if not plan.entries:
            return "anull"

        PAD = max(0.0, pad_s)    # padding on each side (seconds)
        FADE = max(0.0, fade_s)  # fade transition at each edge (seconds)

        # Collect raw speech regions (seconds).
        # Duck across the union of the ORIGINAL speech window (abs_start..abs_end)
        # and the TTS placement (plan_start..plan_start+plan_duration). When a
        # short TTS clip is centred inside a wider window, the original speech
        # before/after it sits outside the TTS span; ducking only the TTS span
        # would let that original audio leak through under the dub.
        regions: List[tuple[float, float]] = []
        for entry in plan.entries:
            tts_start_s = entry.plan_start_ms / 1000.0
            tts_end_s = (entry.plan_start_ms + entry.plan_duration_ms) / 1000.0
            orig_start_s = entry.abs_start_ms / 1000.0
            orig_end_s = entry.abs_end_ms / 1000.0
            start_s = min(tts_start_s, orig_start_s)
            end_s = max(tts_end_s, orig_end_s)
            regions.append((start_s, end_s))

        # Merge overlapping original regions or regions separated by less than 400ms gap
        MIN_GAP_S = 0.4  # Merge silences/gaps under 400ms to eliminate volume pumping/stuttering
        regions.sort(key=lambda r: r[0])
        merged: List[tuple[float, float]] = []
        for start, end in regions:
            if merged and (start - merged[-1][1]) <= MIN_GAP_S:
                merged[-1] = (merged[-1][0], max(merged[-1][1], end))
            else:
                merged.append((start, end))

        # Add padding, re-merge (padding or < 400ms gaps create continuous ducking spans)
        padded = [(max(0.0, s - PAD), e + PAD) for s, e in merged]
        padded.sort(key=lambda r: r[0])
        merged_padded: List[tuple[float, float]] = []
        for start, end in padded:
            if merged_padded and (start - merged_padded[-1][1]) <= MIN_GAP_S:
                merged_padded[-1] = (merged_padded[-1][0], max(merged_padded[-1][1], end))
            else:
                merged_padded.append((start, end))

        if not merged_padded:
            return "anull"

        # Build volume expression for one padded region.
        # Uses quadratic (smoothstep) curve instead of linear for pop-free fades.
        B = max(0.0, float(base_volume))

        def _region_expr(s: float, e: float, fade: float, X: float) -> str:
            if e - s <= 2 * fade:
                mid = (s + e) * 0.5
                half = (e - s) * 0.5
                return (
                    f"if(lt(t,{mid:.3f}),"
                    f"{B:.10f}-({B:.10f}-{X:.10f})*((t-{s:.3f})/{half:.3f})*((t-{s:.3f})/{half:.3f}),"
                    f"{X:.10f}+({B:.10f}-{X:.10f})*((t-{mid:.3f})/{half:.3f})*((t-{mid:.3f})/{half:.3f}))"
                )
            s_fe = s + fade
            e_fs = e - fade
            return (
                f"if(lt(t,{s_fe:.3f}),"
                f"{B:.10f}-({B:.10f}-{X:.10f})*((t-{s:.3f})/{fade:.3f})*((t-{s:.3f})/{fade:.3f}),"
                f"if(lt(t,{e_fs:.3f}),"
                f"{X:.10f},"
                f"{X:.10f}+({B:.10f}-{X:.10f})*((t-{e_fs:.3f})/{fade:.3f})*((t-{e_fs:.3f})/{fade:.3f})))"
            )

        # Build nested IF expression for all regions.
        # Nested IFs allow applying the quadratic fade from _region_expr for
        # each region, whereas a SUM of between() would be binary (on/off).
        # FFmpeg expression parser limits depth, so we chain filters if needed.
        MAX_REGIONS = 30
        if len(merged_padded) <= MAX_REGIONS:
            expr = f"{B:.10f}"
            for s, e in reversed(merged_padded):
                fade = min(FADE, (e - s) / 3.0)
                r_expr = _region_expr(s, e, fade, volume) if fade >= 0.001 else f"{volume:.10f}"
                expr = f"if(between(t,{s:.3f},{e:.3f}),{r_expr},{expr})"
            return f"volume=eval=frame:volume='{expr}'"
        else:
            # Chain multiple volume filters for large region counts.
            chunk_size = 25
            filters: List[str] = []
            for chunk_start in range(0, len(merged_padded), chunk_size):
                chunk = merged_padded[chunk_start : chunk_start + chunk_size]
                expr = f"{B:.10f}"
                for s, e in reversed(chunk):
                    fade = min(FADE, (e - s) / 3.0)
                    r_expr = _region_expr(s, e, fade, volume) if fade >= 0.001 else f"{volume:.10f}"
                    expr = f"if(between(t,{s:.3f},{e:.3f}),{r_expr},{expr})"
                filters.append(f"volume=eval=frame:volume='{expr}'")
            return ",".join(filters)

    def _build_background_filter(
        self,
        plan: OverlayPlan,
        overlay_config: Any,
        bg_audio_config: Any,
        bg_enabled: bool = True,
    ) -> str:
        """Volume filter for the original track: background level, ducked under speech.

        ``background_audio.volume`` is the gain outside speech. Inside speech the
        track is multiplied by ``duck_db`` on top of it (``duck_db=-20`` on a
        ``-20dB`` background leaves -40dB), so the source dialogue stops being
        audible under the dub. ``duck_pad_ms``/``duck_fade_ms`` shape the edges.
        ``overlay.mute_original_in_speech=False`` restores the flat volume.
        """
        if not bg_enabled:
            return "volume=0"

        raw_vol = bg_audio_config.get("volume") if isinstance(bg_audio_config, dict) else None
        if raw_vol is None or raw_vol == "" or str(raw_vol).strip() in ("-15dB", "-15", "-10dB", "-10"):
            raw_vol = "-20dB"
        elif isinstance(raw_vol, (int, float)):
            raw_vol = f"{raw_vol}dB" if raw_vol < 0 else f"{raw_vol}"
        elif isinstance(raw_vol, str) and raw_vol.startswith("-") and not raw_vol.endswith("dB"):
            raw_vol = f"{raw_vol}dB"

        mute_in_speech = True
        if isinstance(overlay_config, dict) and "mute_original_in_speech" in overlay_config:
            mute_in_speech = bool(overlay_config.get("mute_original_in_speech", True))
        if not mute_in_speech or not plan.entries:
            return f"volume={raw_vol}"

        def _num(key: str, default: float) -> float:
            if not isinstance(bg_audio_config, dict):
                return default
            value = bg_audio_config.get(key, default)
            try:
                return float(value)
            except (TypeError, ValueError):
                return default

        base_linear = _volume_to_linear(raw_vol)
        return self._build_mute_mask(
            plan,
            volume=base_linear * _db_to_linear(_num("duck_db", -20.0)),
            pad_s=max(0.0, _num("duck_pad_ms", 300.0)) / 1000.0,
            fade_s=max(0.0, _num("duck_fade_ms", 150.0)) / 1000.0,
            base_volume=base_linear,
        )

    # ─── 5.4: Build ASS Subtitle ────────────────────────────────────────────

    def _build_ass_subtitle(
        self,
        plan: OverlayPlan,
        render_config: Dict[str, Any],
        output_path: str,
    ) -> bool:
        """Generate a single ASS subtitle file with absolute timestamps.

        By default uses abs_start_ms/abs_end_ms (the erased source window) for
        Dialogue Start/End so Vietnamese subtitles land in the same band. Set
        subtitle.timeline="tts" to restore plan_start_ms timing.

        Args:
            plan: The overlay plan with positioned entries.
            render_config: Render configuration dict with subtitle settings.
            output_path: Path to write the .ass file.

        Returns:
            True on success, False on failure.
        """
        try:
            subtitle_config = render_config.get("subtitle", {}) if isinstance(
                render_config.get("subtitle"), dict
            ) else {}
            subtitle_timeline = str(subtitle_config.get("timeline", "source")).lower()
            plain = bool(subtitle_config.get("plain", True))

            font_family = str(subtitle_config.get("font_family", "Arial")).replace(",", "\\,")
            font_size = int(subtitle_config.get("font_size") or 32)
            font_color = self._html_to_ass(
                "#FFFFFF" if plain else str(subtitle_config.get("font_color") or "#FFFFFF")
            )
            secondary_color = self._html_to_ass(str(subtitle_config.get("secondary_color") or "#0000FF"))
            outline_color = self._html_to_ass(str(subtitle_config.get("outline_color") or "#000000"))
            back_color = self._html_to_ass(
                "#00000000" if plain else str(subtitle_config.get("back_color") or "#90181818")
            )
            outline_width = float(subtitle_config.get("outline_width") or 2.0)
            shadow = float(subtitle_config.get("shadow") or 2.5)
            margin_l = int(subtitle_config.get("margin_l") or 10)
            margin_r = int(subtitle_config.get("margin_r") or 10)
            margin_v = int(subtitle_config.get("margin_v") or 10)
            bold = -1 if subtitle_config.get("bold", True) else 0
            italic = 0
            underline = 0
            strikeout = 0
            scale_x = int(subtitle_config.get("scale_x") or 100)
            scale_y = int(subtitle_config.get("scale_y") or 100)
            spacing = int(subtitle_config.get("spacing") or 0)
            angle = int(subtitle_config.get("angle") or 0)
            border_style = int(subtitle_config.get("border_style") or 1)
            encoding = int(subtitle_config.get("encoding") or 1)
            position = "bottom" if plain else str(subtitle_config.get("position", "bottom"))
            alignment_str = str(subtitle_config.get("alignment", "center"))
            alignment = self._ass_alignment(position, alignment_str)

            # Match the ASS canvas to the actual output frame so libass does not
            # stretch font/margins (e.g. vertical 9:16 output rendered against a
            # hardcoded 1920x1080 canvas distorts glyphs horizontally).
            play_res_x, play_res_y = self._target_dimensions(render_config)

            # Subtitle sizes/positions in the profile are authored against the
            # legacy fixed 1920x1080 ASS canvas (see frontend RenderStudio and
            # the old RenderService). Now that PlayRes follows the real frame, we
            # rescale those values from that 1920x1080 baseline so the rendered
            # glyph size and manual position stay identical to before — only the
            # anamorphic distortion is removed. For a 1080p frame both ratios are
            # 1.0, so horizontal 1080p profiles render unchanged.
            # Rescale baseline 1080p authored values to canvas dimensions
            scale_horizontal = play_res_x / 1920.0
            scale_vertical = play_res_y / 1080.0
            font_size = max(16, round(font_size * scale_vertical))

            # Dilated high-contrast stroke (CapCut/TikTok style):
            # If explicit outline_width > 2.0 in config, scale it from baseline.
            # Otherwise use dilated stroke (~28% of font_size, ~11px border on 38px text).
            raw_outline = subtitle_config.get("outline_width")
            if raw_outline is not None and float(raw_outline) > 2.0:
                outline_width = max(2.5, round(float(raw_outline) * scale_vertical, 1))
            else:
                outline_width = max(3.0, round(font_size * 0.28, 1))
            shadow = 0.0  # Zero shadow to eliminate blurry bleed behind dilated stroke
            if plain:
                outline_width = 0.0
                back_color = self._html_to_ass("#00000000")
            sticker_cfg = render_config.get("sticker")
            ai_badge_cfg = render_config.get("ai_badge")
            active_ai_cfg = None
            if isinstance(ai_badge_cfg, dict) and ai_badge_cfg.get("enabled", False):
                active_ai_cfg = ai_badge_cfg
            elif (
                isinstance(sticker_cfg, dict)
                and sticker_cfg.get("enabled", False)
                and str(sticker_cfg.get("mode") or "").lower() == "ai_ticker"
            ):
                active_ai_cfg = sticker_cfg
            if active_ai_cfg is not None:
                ticker_bar_h = max(24, int(active_ai_cfg.get("bar_height") or 34))
                ticker_margin_y = int(active_ai_cfg.get("margin_y", 18) or 18)
                margin_v = max(margin_v, ticker_bar_h + ticker_margin_y + 10)
            margin_v = max(35, round(margin_v * scale_vertical))
            margin_l = max(20, round(margin_l * scale_horizontal))
            margin_r = max(20, round(margin_r * scale_horizontal))
            spacing = round(spacing * scale_horizontal)

            # _subtitle_auto_box is projected from source to output pixels in
            # _render_single_pass. Use it at any zoom; the safe-area clamp below
            # keeps the line inside the canvas.
            auto_box = render_config.get("_subtitle_auto_box") if not plain and subtitle_config.get("use_auto_box", False) else None
            sub_inside_box = False
            box_x = 0
            box_y = 0
            box_w = 0
            box_h = 0
            if isinstance(auto_box, dict):
                box_x = int(auto_box.get("x", 0))
                box_y = int(auto_box.get("y", 0))
                box_w = int(auto_box.get("w", auto_box.get("width", 0)))
                box_h = int(auto_box.get("h", 0))
                # Only use box if safely inside output canvas (not clipped by bottom margin)
                safe_bottom_bound = play_res_y - int(margin_v * 0.8)
                if box_h > 0 and (box_y + box_h) < safe_bottom_bound and (box_y + box_h // 2) > play_res_y * 0.55:
                    sub_inside_box = True

            content = f"""[Script Info]
ScriptType: v4.00+
PlayResX: {play_res_x}
PlayResY: {play_res_y}

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Main,{font_family},{font_size},{font_color},{secondary_color},{outline_color},{back_color},{bold},{italic},{underline},{strikeout},{scale_x},{scale_y},{spacing},{angle},{border_style},{outline_width},{shadow},{alignment},{margin_l},{margin_r},{margin_v},{encoding}

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""

            max_avail_w = max(100, play_res_x - margin_l - margin_r)
            dynamic_max_chars = max(20, int(max_avail_w / max(1.0, font_size * 0.55)))

            for entry in plan.entries:
                translated_text = entry.translated_text or ""
                if not translated_text.strip():
                    continue

                if subtitle_timeline == "tts":
                    ass_start_ms = entry.plan_start_ms
                    ass_end_ms = entry.plan_start_ms + entry.plan_duration_ms
                else:
                    ass_start_ms = entry.abs_start_ms
                    ass_end_ms = entry.abs_end_ms
                start_time = self._ms_to_ass_time(ass_start_ms)
                end_time = self._ms_to_ass_time(max(ass_start_ms, ass_end_ms))
                dialogue_text = self._escape_ass_dialogue(translated_text)
                dialogue_text = self._wrap_text_lines(dialogue_text, max_chars=dynamic_max_chars)

                # Position override priority:
                # 1. Manual position from config (bottom/middle/text inside blur box)
                # 2. Auto-detect: if no zoom/crop, render text INSIDE the detected blur box
                # 3. Default: at style margin (ASS alignment)
                if not plain and position == "manual":
                    x_raw = subtitle_config.get("x")
                    y_raw = subtitle_config.get("y")
                    x_base = int(x_raw) if x_raw is not None else 960
                    y_base = int(y_raw) if y_raw is not None else 900
                    x = round(x_base * scale_horizontal)
                    y = round(y_base * scale_vertical)
                    dialogue_text = f"{{\\pos({x},{y})}}{dialogue_text}"
                elif not plain and sub_inside_box:
                    # Use the detected band's own centre.  Forcing the frame
                    # centre put subtitles under the wrong part of an off-centre
                    # or letterboxed band.  Clamp to the safe text area so a
                    # stale/wide box cannot push the line off the canvas.
                    center_x = round(box_x + box_w / 2) if box_w > 0 else round(play_res_x / 2)
                    center_x = max(margin_l, min(play_res_x - margin_r, center_x))
                    center_y = round(box_y + box_h / 2)
                    min_center_y = margin_v + font_size // 2
                    max_center_y = play_res_y - margin_v - font_size // 2
                    center_y = max(min_center_y, min(max_center_y, center_y))
                    dialogue_text = (
                        f"{{\\an5\\pos({center_x},{center_y})"
                        f"\\fs{font_size}"
                        f"\\bord{outline_width}\\shad0"
                        f"}}{dialogue_text}"
                    )

                content += (
                    f"Dialogue: 0,{start_time},{end_time},Main,,0,0,0,,{dialogue_text}\n"
                )

            with open(output_path, "w", encoding="utf-8") as f:
                f.write(content)

            return True
        except Exception as e:
            logger.error("overlay_render: _build_ass_subtitle failed: %s", e)
            return False

    # ─── 5.5: Single-Pass FFmpeg Render ─────────────────────────────────────

    async def render_job(
        self,
        source_video: str,
        segments: List[Dict[str, Any]],
        output_path: str,
        render_config: Dict[str, Any],
    ) -> bool:
        """Main entry point — single-pass FFmpeg render with overlay approach.

        Keeps the source video at original duration, positions TTS audio at absolute
        timestamps, mutes original audio in speech regions, and burns in subtitles.

        For long videos (>100 segments), splits into chunk-level renders then
        lossless concat.

        Args:
            source_video: Path to the source video file.
            segments: List of segment dicts with abs_start_ms, abs_end_ms,
                      tts_path, tts_duration_ms, translated_text.
            output_path: Path to write the final output video.
            render_config: Render configuration dict.

        Returns:
            True on success, False on failure.
        """
        if not os.path.isfile(source_video):
            logger.error("overlay_render: source video not found: %s", source_video)
            return False

        if not segments and render_config.get("_workflow_mode") != "original_vocals":
            logger.warning("overlay_render: no segments provided, copying source")
            import shutil
            try:
                shutil.copy2(source_video, output_path)
                return True
            except OSError as e:
                logger.error("overlay_render: copy failed: %s", e)
                return False

        # Get total duration of source video
        try:
            total_duration_s = await self._ffmpeg.get_duration(source_video)
            if total_duration_s <= 0:
                logger.error("overlay_render: invalid source duration")
                return False
            total_duration_ms = total_duration_s * 1000.0
        except Exception as e:
            logger.error("overlay_render: failed to get source duration: %s", e)
            return False

        # For long videos with many segments, use chunk-level rendering
        chunk_threshold = 100
        if len(segments) > chunk_threshold and render_config.get("_workflow_mode") != "original_vocals":
            return await self._render_chunked(
                source_video, segments, output_path, render_config, total_duration_ms
            )

        return await self._render_single_pass(
            source_video, segments, output_path, render_config, total_duration_ms
        )

    @staticmethod
    def _target_dimensions(config: dict[str, Any]) -> tuple[int, int]:
        # Keep the source frame. Aspect-ratio overrides are intentionally gone:
        # every video is rendered in its native orientation.
        src_w = int(config.get("_source_w", 0))
        src_h = int(config.get("_source_h", 0))
        if src_w > 0 and src_h > 0:
            target_w, target_h = src_w, src_h
        else:
            orientation = str(config.get("orientation", "horizontal")).lower()
            if orientation == "vertical":
                target_w, target_h = 1080, 1920
            else:
                target_w, target_h = 1920, 1080
        return target_w - target_w % 2, target_h - target_h % 2

    @staticmethod
    def _visible_source_rect(src_w: int, src_h: int, config: dict[str, Any] | None) -> tuple[int, int, int, int]:
        """Source-space region that survives zoom/crop, used before inpaint.

        Inpainting runs on raw source frames, before any zoom/crop filter. A
        region outside the visible rect would be erased needlessly (and, after
        zoom, can drag background into the visible picture). Clip masks to this
        rect instead.
        """
        if src_w <= 0 or src_h <= 0:
            return (0, 0, 0, 0)
        if not config:
            return (0, 0, src_w, src_h)

        crop_w = config.get("crop_w")
        crop_h = config.get("crop_h")
        if crop_w not in (None, "") and crop_h not in (None, "") and int(crop_w) > 0 and int(crop_h) > 0:
            cw, ch = int(crop_w), int(crop_h)
            cx, cy = int(config.get("crop_x") or 0), int(config.get("crop_y") or 0)
            x0, y0 = max(0, cx), max(0, cy)
            x1, y1 = min(src_w, cx + cw), min(src_h, cy + ch)
            return (x0, y0, max(0, x1 - x0), max(0, y1 - y0))

        target_w, target_h = OverlayRenderService._target_dimensions(config)
        zoom = float(config.get("zoom", 1.0)) or 1.0
        if zoom <= 1.01:
            zoom = 1.0
        scale_factor = max(target_w * zoom / src_w, target_h * zoom / src_h)
        if scale_factor <= 0:
            return (0, 0, src_w, src_h)
        scaled_w, scaled_h = src_w * scale_factor, src_h * scale_factor
        off_x = (scaled_w - target_w) / 2.0 / scale_factor
        off_y = (scaled_h - target_h) / 2.0 / scale_factor
        vis_w = target_w / scale_factor
        vis_h = target_h / scale_factor
        x0 = max(0, int(round(off_x)))
        y0 = max(0, int(round(off_y)))
        x1 = min(src_w, int(round(off_x + vis_w)))
        y1 = min(src_h, int(round(off_y + vis_h)))
        return (x0, y0, max(0, x1 - x0), max(0, y1 - y0))

    @staticmethod
    def _manual_crop_filter(config: dict[str, Any]) -> str:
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
        target_w, target_h = OverlayRenderService._target_dimensions(config)
        return f"crop={width}:{height}:{crop_x}:{crop_y},scale={target_w}:{target_h}"

    @staticmethod
    def _transform_source_box_to_output(
        box: dict[str, Any], src_w: int, src_h: int, config: dict[str, Any]
    ) -> dict[str, int]:
        """Map a box from source pixels into output-frame pixels.

        The reframe (manual crop, or zoom + centre-crop) moves every source
        pixel, so a blur box detected on the source must be projected through
        the exact same transform before it can drive subtitle placement on the
        output canvas. Without this projection the auto-positioned subtitle
        drifts whenever the output dimensions or zoom differ from the source.
        """
        if src_w <= 0 or src_h <= 0:
            return {"x": 0, "y": 0, "w": 0, "h": 0}

        target_w, target_h = OverlayRenderService._target_dimensions(config)
        bx = float(box.get("x", 0))
        by = float(box.get("y", 0))
        bw = float(box.get("w", 0))
        bh = float(box.get("h", 0))

        crop_w = config.get("crop_w")
        crop_h = config.get("crop_h")

        if crop_w not in (None, "") and crop_h not in (None, "") and int(crop_w) > 0 and int(crop_h) > 0:
            cw = int(crop_w)
            ch = int(crop_h)
            cx = int(config.get("crop_x") or 0)
            cy = int(config.get("crop_y") or 0)
            sx = target_w / cw
            sy = target_h / ch
            out_x = (bx - cx) * sx
            out_y = (by - cy) * sy
            out_w = bw * sx
            out_h = bh * sy
        else:
            zoom = float(config.get("zoom", 1.0)) or 1.0
            # Mirror the filter chain: zoom <= 1.01 renders with a plain scale,
            # so projecting the box through a sub-unity factor would drift.
            if zoom <= 1.01:
                zoom = 1.0
            scale_factor = max(target_w * zoom / src_w, target_h * zoom / src_h)
            scaled_w = src_w * scale_factor
            scaled_h = src_h * scale_factor
            crop_off_x = (scaled_w - target_w) / 2.0
            crop_off_y = (scaled_h - target_h) / 2.0
            out_x = bx * scale_factor - crop_off_x
            out_y = by * scale_factor - crop_off_y
            out_w = bw * scale_factor
            out_h = bh * scale_factor

        if config.get("flip"):
            out_x = target_w - (out_x + out_w)

        return {
            "x": int(round(out_x)),
            "y": int(round(out_y)),
            "w": int(round(out_w)),
            "h": int(round(out_h)),
        }

    @staticmethod
    def _logo_filter_chain(
        config: dict[str, Any],
        video_label: str = "[vbase]",
        frame_width: int = 0,
        frame_height: int = 0,
    ) -> tuple[str, str]:
        logo_config = config.get("logo", {})
        if not isinstance(logo_config, dict) or not logo_config.get("enabled", True):
            return "", ""
        logo_path = str(logo_config.get("path") or "data/assets/logo.png")
        if not os.path.isabs(logo_path):
            cwd_candidate = Path.cwd() / logo_path
            if cwd_candidate.exists():
                logo_path = str(cwd_candidate)
            else:
                from sever.config.static import get_project_root
                logo_path = str(get_project_root() / logo_path)
        if not os.path.exists(logo_path):
            return "", ""

        opacity = float(logo_config.get("opacity", 1.0))
        margin_h = int(logo_config.get("margin_h", 8))
        margin_v = int(logo_config.get("margin_v", 8))
        position = str(logo_config.get("position", "top-right"))

        raw_size = logo_config.get("size")
        crop_prefix = ""
        try:
            from PIL import Image
            with Image.open(logo_path) as logo_im:
                im_w, im_h = logo_im.size
                bbox = logo_im.convert("RGBA").getbbox()
                if bbox and (bbox[0] > 0 or bbox[1] > 0 or bbox[2] < im_w or bbox[3] < im_h):
                    bw = bbox[2] - bbox[0]
                    bh = bbox[3] - bbox[1]
                    if bw > 0 and bh > 0:
                        crop_prefix = f"crop={bw}:{bh}:{bbox[0]}:{bbox[1]},"
        except Exception:
            crop_prefix = ""

        if raw_size:
            fixed_size = int(raw_size)
        elif frame_width > 0:
            if crop_prefix:
                fixed_size = max(170, min(230, round(frame_width * 0.115)))
            else:
                fixed_size = max(210, min(300, round(frame_width * 0.145)))
        else:
            fixed_size = 240

        if position == "top-left":
            overlay_pos = f"{margin_h}:{margin_v}"
        elif position == "bottom-right":
            overlay_pos = f"W-w-{margin_h}:H-h-{margin_v}"
        elif position == "bottom-left":
            overlay_pos = f"{margin_h}:H-h-{margin_v}"
        elif position == "manual":
            overlay_pos = f"{int(logo_config.get('x', margin_h) or margin_h)}:{int(logo_config.get('y', margin_v) or margin_v)}"
        elif position in ("top-right", "fixed-top-right"):
            # Cận góc trên bên phải: bám sát mép phải (W-w-margin_h) và mép trên (margin_v)
            overlay_pos = f"W-w-{margin_h}:{margin_v}"
        else:
            overlay_pos = f"W-w-{margin_h}:{margin_v}"

        escaped = logo_path.replace("\\", "/").replace("'", "\\'").replace(":", "\\:")
        logo_filter = (
            f"movie='{escaped}',{crop_prefix}scale={fixed_size}:{fixed_size}:force_original_aspect_ratio=decrease,"
            f"format=rgba,colorchannelmixer=aa={opacity}[logo]"
        )
        return logo_filter, f"{video_label}[logo]overlay={overlay_pos}[vlogo]"

    @staticmethod
    def _color_grading_filter_chain(config: dict[str, Any], video_label: str = "[vbase]") -> tuple[list[str], str]:
        cg_config = config.get("color_grading", {})
        if not isinstance(cg_config, dict) or not cg_config.get("enabled", True):
            return [], video_label

        filters: list[str] = []

        # 1. Equalizer (Contrast, Brightness, Saturation, Gamma)
        eq_cfg = cg_config.get("eq", {})
        if isinstance(eq_cfg, dict) and eq_cfg.get("enabled", True):
            contrast = float(eq_cfg.get("contrast", 1.0))
            brightness = float(eq_cfg.get("brightness", 0.0))
            saturation = float(eq_cfg.get("saturation", 1.0))
            gamma = float(eq_cfg.get("gamma", 1.0))
            if contrast != 1.0 or brightness != 0.0 or saturation != 1.0 or gamma != 1.0:
                filters.append(
                    f"eq=contrast={contrast:.3f}:brightness={brightness:.3f}:"
                    f"saturation={saturation:.3f}:gamma={gamma:.3f}"
                )

        # 2. Unsharp (Sharpness)
        unsharp_cfg = cg_config.get("unsharp", {})
        if isinstance(unsharp_cfg, dict) and unsharp_cfg.get("enabled", False):
            lx = int(unsharp_cfg.get("luma_msize_x", 5))
            ly = int(unsharp_cfg.get("luma_msize_y", 5))
            la = float(unsharp_cfg.get("luma_amount", 0.8))
            filters.append(f"unsharp=luma_msize_x={lx}:luma_msize_y={ly}:luma_amount={la:.2f}")

        # 3. 3D LUT (.cube file)
        lut_cfg = cg_config.get("lut3d", {})
        if isinstance(lut_cfg, dict) and lut_cfg.get("enabled", False):
            cube_raw = str(lut_cfg.get("cube_path") or "")
            cube_path = cube_raw if os.path.isabs(cube_raw) else str(Path.cwd() / cube_raw)
            if os.path.isfile(cube_path):
                interp = str(lut_cfg.get("interp") or "tetrahedral")
                escaped_cube = cube_path.replace("\\", "/").replace("'", "\\'").replace(":", "\\:")
                filters.append(f"lut3d=file='{escaped_cube}':interp={interp}")
            elif cube_raw:
                logger.warning("overlay_render: lut3d file not found: %s", cube_path)

        if not filters:
            return [], video_label

        out_label = "[vcolor]"
        return [f"{video_label}{','.join(filters)}{out_label}"], out_label

    async def _render_single_pass(
        self,
        source_video: str,
        segments: List[Dict[str, Any]],
        output_path: str,
        render_config: Dict[str, Any],
        total_duration_ms: float,
    ) -> bool:
        """Execute a single-pass overlay render for the entire video."""
        temp_dir = Path(get_scratch_dir()) / f"sever-overlay-{uuid.uuid4().hex}"
        temp_dir.mkdir(parents=True, exist_ok=True)

        tts_track_path = str(temp_dir / "tts_track.wav")
        ass_path = str(temp_dir / "subtitles.ass")

        try:
            # Step 0: Detect source dimensions for aspect-ratio-aware scaling
            get_dims = getattr(self._ffmpeg, "get_dimensions", None)
            if get_dims is not None:
                src_w, src_h = await get_dims(source_video)
            else:
                src_w, src_h = 0, 0
            if src_w > 0 and src_h > 0:
                render_config = {**render_config, "_source_w": src_w, "_source_h": src_h}

            # Step 1: Build overlay plan (stretch video timeline when TTS overflows)
            plan, video_stretch, segments, total_duration_ms = self._build_overlay_plan_with_stretch(
                segments, total_duration_ms, render_config
            )

            original_vocals = render_config.get("_workflow_mode") == "original_vocals"
            if original_vocals:
                tts_track_path = str(render_config.get("_original_vocals_path") or "")
                if not tts_track_path or not Path(tts_track_path).is_file():
                    raise ValueError("Missing original vocals stem; refusing raw source fallback")
            elif not await self._build_tts_track(plan, total_duration_ms, tts_track_path):
                logger.error("overlay_render: failed to build TTS track")
                raise OverlayRenderError("missing_artifact", "overlay_render category=missing_artifact: failed to build TTS track")

            # Step 3: Build ASS subtitle file (skip entirely when disabled)
            subtitle_config = render_config.get("subtitle", {})
            if not isinstance(subtitle_config, dict):
                subtitle_config = {}
            subtitle_enabled = bool(subtitle_config.get("enabled", True))
            auto_box_src = render_config.get("_subtitle_auto_box")
            if isinstance(auto_box_src, dict) and auto_box_src.get("h"):
                if src_w > 0 and src_h > 0:
                    projected = self._transform_source_box_to_output(
                        auto_box_src, src_w, src_h, render_config
                    )
                    render_config = {**render_config, "_subtitle_auto_box": projected}
            if subtitle_enabled:
                ass_success = self._build_ass_subtitle(plan, render_config, ass_path)
                if not ass_success:
                    logger.error("overlay_render: failed to build ASS subtitle")
                    raise OverlayRenderError("render_config", "overlay_render category=render_config: failed to build ASS subtitle")

            # Step 4: Build background audio volume filter. Outside speech the
            # configured background level applies; inside speech the original
            # track is ducked further so the source language does not play under
            # the dub.
            overlay_config = render_config.get("overlay", {})
            bg_audio_config = render_config.get("background_audio", {})
            bg_enabled = True
            if isinstance(bg_audio_config, dict) and "enabled" in bg_audio_config:
                bg_enabled = bool(bg_audio_config.get("enabled", True))

            mute_filter = self._build_background_filter(
                plan, overlay_config, bg_audio_config, bg_enabled
            )

            # Step 5: Build visual filter chain (inpaint → zoom + flip + crop + logo)
            target_w, target_h = self._target_dimensions(render_config)
            zoom = float(render_config.get("zoom", 1.0))
            flip_enabled = bool(render_config.get("flip", False))
            blur_regions = render_config.get("blur_regions", [])

            # Mặc định dùng FFmpeg native boxblur (chạy 1 pass chung với NVENC, nhanh hơn ~30-50x
            # so với OpenCV Telea CPU). Chỉ dùng Telea khi render_config chỉ định rõ inpaint_engine="telea".
            inpaint_engine = str(render_config.get("inpaint_engine") or "boxblur").lower()
            blur_dict_regions = [r for r in blur_regions if isinstance(r, dict)]
            boxblur_regions: list[dict[str, Any]] = []
            delogo_regions: list[dict[str, Any]] = []
            telea_regions: list[dict[str, Any]] = []

            for r in blur_dict_regions:
                explicit_mode = str(r.get("inpaint_mode") or "").lower()
                if inpaint_engine in {"boxblur", "blur"} and explicit_mode not in {"telea", "delogo"}:
                    boxblur_regions.append(r)
                    continue
                mode = explicit_mode or str(r.get("inpaint_type") or inpaint_engine).lower()
                if mode == "delogo":
                    delogo_regions.append(r)
                elif mode in {"boxblur", "blur"}:
                    boxblur_regions.append(r)
                else:
                    telea_regions.append(r)

            # Heavy chunks (100+ regions) exceed the Telea budget: per-ROI
            # OpenCV inpaint plus NVENC session limits turn them into repeated
            # timeouts. Demote to the native single-pass boxblur instead.
            telea_regions, boxblur_regions = self._demote_heavy_telea(
                telea_regions,
                boxblur_regions,
                int(render_config.get("telea_max_regions", 100)),
            )

            render_source_video = source_video
            if telea_regions:
                inpainted_path = str(temp_dir / "inpainted_source.mp4")
                inpaint_result = await self._inpaint_video_with_telea(
                    source_video=source_video,
                    regions=telea_regions,
                    output_path=inpainted_path,
                    render_config=render_config,
                )
                if inpaint_result is None:
                    logger.info("overlay_render: Telea no-op; no regions remain in the visible crop")
                elif not (inpaint_result and os.path.exists(inpainted_path)):
                    raise OverlayRenderError(
                        "render_config",
                        f"overlay_render category=render_config: Telea inpaint failed for {len(telea_regions)} region(s)",
                    )
                else:
                    render_source_video = inpainted_path

            if video_stretch > 1.0:
                vis_parts: list[str] = [
                    f"[0:v]setpts={video_stretch:.6f}*PTS[vstretch]"
                ]
                video_label_in = "[vstretch]"
            else:
                vis_parts: list[str] = []
                video_label_in = "[0:v]"
            video_label_out = "[vbase]"

            # Khung boxblur native của FFmpeg (1 pass cùng NVENC, không re-encode thừa)
            if boxblur_regions and src_w > 0 and src_h > 0:
                bb_parts, video_label_in = self._build_boxblur_filter_parts(
                    video_label_in, boxblur_regions, src_w, src_h
                )
                vis_parts.extend(bb_parts)

            # Native FFmpeg delogo filter on input video (single-pass native filter, zero extra encode)
            if delogo_regions and src_w > 0 and src_h > 0:
                delogo_filters = []
                for dr in delogo_regions:
                    dx = max(0, int(dr.get("x", 0)))
                    dy = max(0, int(dr.get("y", 0)))
                    dw = max(1, int(dr.get("w", 0)))
                    dh = max(1, int(dr.get("h", 0)))
                    if dx + dw <= src_w and dy + dh <= src_h:
                        delogo_filters.append(f"delogo=x={dx}:y={dy}:w={dw}:h={dh}")
                if delogo_filters:
                    vis_parts.append(f"{video_label_in}{','.join(delogo_filters)}[v_delogo]")
                    video_label_in = "[v_delogo]"

            # Step 5b: Keep the source frame. Only an explicit manual crop may
            # narrow the visible area; no platform/aspect-ratio reframe is used.
            manual_crop = self._manual_crop_filter(render_config)

            if manual_crop:
                vis_filters = [manual_crop]
                if flip_enabled:
                    vis_filters.append("hflip")
                vis_filters.append("setsar=1")
                vis_parts.append(f"{video_label_in}{','.join(vis_filters)}{video_label_out}")
            else:
                # Native orientation: scale only to the source dimensions, with
                # the configured zoom applied symmetrically (no aspect change).
                vis_filters = []
                scale_w = int(max(target_w * zoom, 2))
                scale_h = int(max(target_h * zoom, 2))
                if zoom > 1.01:
                    vis_filters.append(
                        f"scale={scale_w}:{scale_h}:force_original_aspect_ratio=increase,"
                        f"crop={target_w}:{target_h}"
                    )
                else:
                    vis_filters.append(f"scale={target_w}:{target_h}")
                if flip_enabled:
                    vis_filters.append("hflip")
                vis_filters.append("setsar=1")
                vis_parts.append(f"{video_label_in}{','.join(vis_filters)}{video_label_out}")

            # Color grading / 3D LUT filter chain (anti-copyright & aesthetic adjustments)
            color_parts, video_label_post_color = self._color_grading_filter_chain(render_config, video_label_out)
            if color_parts:
                vis_parts.extend(color_parts)

            logo_source, logo_overlay = self._logo_filter_chain(
                render_config,
                video_label_post_color,
                frame_width=target_w,
                frame_height=target_h,
            )
            escaped_ass = ass_path.replace("\\", "/").replace(":", "\\:")
            escaped_ass = escaped_ass.replace("'", "\\'")

            bg_audio_raw = str(render_config.get("_background_audio_path") or "").strip()
            use_external_bg = bool(
                bg_audio_raw and os.path.isfile(bg_audio_raw) and bg_enabled and mute_filter != "volume=0"
            )

            has_clean_tts_track = False
            if original_vocals or mute_filter == "volume=0" or not bg_enabled:
                audio_part = "[1:a]anull[audio_out]"
            else:
                bg_input_label = "[2:a]" if use_external_bg else "[0:a]"
                audio_prefix = ""
                if video_stretch > 1.0:
                    # Slow the original/background track with the video so the
                    # stretched timeline stays in sync (atempo preserves pitch).
                    audio_prefix = (
                        f"{bg_input_label}atempo={1.0 / video_stretch:.6f}[astretch];"
                    )
                    bg_input_label = "[astretch]"
                audio_part = (
                    f"{audio_prefix}"
                    f"{bg_input_label}{mute_filter}[muted_orig];"
                    f"[1:a]anull[tts];"
                    f"[muted_orig][tts]amix=inputs=2:duration=first:normalize=0,alimiter=limit=0.98:attack=5:release=50[audio_out];"
                    f"[1:a]anull[tts_clean]"
                )
                has_clean_tts_track = True

            if logo_source:
                video_parts = vis_parts + [logo_source, logo_overlay]
                last_video_label = "[vlogo]"
            else:
                video_parts = list(vis_parts)
                last_video_label = video_label_post_color
            video_part = ";".join(video_parts)
            if subtitle_enabled:
                video_part += f";{last_video_label}ass='{escaped_ass}'[video_out]"
            else:
                video_part += f";{last_video_label}null[video_out]"

            filter_complex = audio_part + ";" + video_part

            encoder_conf = render_config.get("encoder", {})
            if not isinstance(encoder_conf, dict):
                encoder_conf = {}
            preset = str(encoder_conf.get("preset") or "medium")
            crf = str(encoder_conf.get("crf") or "28")
            audio_bitrate = str(encoder_conf.get("audio_bitrate") or "192k")
            fps = int(round(float(encoder_conf.get("fps") or 30)))

            from sever.core.hwaccel import get_nvenc_candidate_gpus, pick_best_nvenc_gpu

            hw = getattr(self._ffmpeg, "hwaccel", None) or HWAccelConfig.cpu()
            if hw.use_gpu and "nvenc" in hw.encoder:
                # Let FFmpegRunner own NVENC slot reservation/failover. Each
                # attempt writes to a unique temporary path; only publish a
                # verified output after encoding succeeds.
                gpu_candidates = get_nvenc_candidate_gpus()
                primary = pick_best_nvenc_gpu()
                if primary in gpu_candidates:
                    gpu_candidates = [primary] + [g for g in gpu_candidates if g != primary]
                # Respect configured pins. An empty auto-selection can still use
                # FFmpegRunner's CPU fallback policy; never bypass that policy.
                encoders = [(hw, gpu) for gpu in gpu_candidates] or [(hw, None)]
            else:
                encoders = [(hw, None)]

            for encoder_cfg, gpu_idx in encoders:
                active_hw = encoder_cfg
                active_preset = normalize_preset(active_hw.encoder, preset)
                active_filter = filter_complex
                if active_hw.filter_suffix:
                    active_filter = active_filter.replace("[video_out]", active_hw.filter_suffix + "[video_out]")
                cmd = [
                    self._ffmpeg.ffmpeg_path,
                    "-hide_banner",
                    "-y",
                    *active_hw.pre_flags,
                    "-i", render_source_video,
                    "-i", tts_track_path,
                ]
                if use_external_bg:
                    cmd.extend(["-i", bg_audio_raw])
                cmd.extend([
                    "-filter_complex", active_filter,
                    "-map", "[video_out]",
                    "-map", "[audio_out]",
                ])
                if has_clean_tts_track:
                    cmd.extend(["-map", "[tts_clean]"])
                cmd.extend([
                    "-c:v", active_hw.encoder,
                    *build_encode_flags(active_hw.encoder, active_preset, crf, gpu_index=gpu_idx),
                    "-c:a", "aac",
                    "-b:a", audio_bitrate,
                    "-ar", "44100",
                    "-ac", "2",
                    "-r", str(fps),
                ])
                if not active_hw.filter_suffix:
                    cmd.extend(["-pix_fmt", "yuv420p"])
                cmd.extend([
                    "-t", f"{total_duration_ms / 1000.0:.3f}",
                    "-movflags", "+faststart",
                    output_path,
                ])
                try:
                    logger.info("overlay_render: encoding with %s on GPU %s", active_hw.encoder, gpu_idx)
                    await self._ffmpeg._run_command(cmd, timeout=_overlay_render_timeout())
                    return True
                except Exception:
                    if gpu_idx is None or gpu_idx == encoders[-1][1]:
                        raise
                    logger.warning("overlay_render: GPU %s encode failed; trying next eligible GPU", gpu_idx, exc_info=True)
            return False

        except OverlayRenderError:
            raise
        except Exception as e:
            category = _classify_overlay_error(e)
            logger.error("overlay_render: single-pass render failed category=%s: %s", category, e)
            raise OverlayRenderError(category, f"overlay_render category={category}: {e}") from e
        finally:
            # Cleanup temp files
            self._cleanup_temp_dir(temp_dir)

    async def _render_chunked(
        self,
        source_video: str,
        segments: List[Dict[str, Any]],
        output_path: str,
        render_config: Dict[str, Any],
        total_duration_ms: float,
    ) -> bool:
        """Render in chunks for videos with >100 segments, then lossless concat.

        Splits segments into groups of ~50, renders each chunk covering its time
        range from the source video, then concatenates losslessly.
        """
        chunk_size = 50
        temp_dir = Path(get_scratch_dir()) / f"sever-overlay-chunked-{uuid.uuid4().hex}"
        temp_dir.mkdir(parents=True, exist_ok=True)

        try:
            chunk_outputs: List[str] = []

            for chunk_idx in range(0, len(segments), chunk_size):
                chunk_segments = segments[chunk_idx : chunk_idx + chunk_size]

                # Split at gap midpoints — no overlap, no content loss.
                if chunk_idx == 0:
                    chunk_start_ms = 0.0
                else:
                    prev_last_end = float(segments[chunk_idx - 1]["abs_end_ms"])
                    this_first_start = float(chunk_segments[0]["abs_start_ms"])
                    chunk_start_ms = (prev_last_end + this_first_start) / 2.0

                if chunk_idx + chunk_size >= len(segments):
                    chunk_end_ms = total_duration_ms
                else:
                    this_last_end = float(chunk_segments[-1]["abs_end_ms"])
                    next_first_start = float(segments[chunk_idx + chunk_size]["abs_start_ms"])
                    chunk_end_ms = (this_last_end + next_first_start) / 2.0

                chunk_duration_ms = chunk_end_ms - chunk_start_ms

                # Adjust segment timestamps relative to chunk start for rendering
                adjusted_segments = []
                for seg in chunk_segments:
                    adjusted = dict(seg)
                    adjusted["abs_start_ms"] = float(seg["abs_start_ms"]) - chunk_start_ms
                    adjusted["abs_end_ms"] = float(seg["abs_end_ms"]) - chunk_start_ms
                    adjusted_segments.append(adjusted)

                # Extract chunk from source video
                chunk_video = str(temp_dir / f"chunk_{chunk_idx}_src.mp4")
                extract_success = await self._extract_chunk(
                    source_video, chunk_start_ms, chunk_duration_ms, chunk_video
                )
                if not extract_success:
                    logger.error("overlay_render: failed to extract chunk %d", chunk_idx)
                    raise OverlayRenderError("missing_artifact", f"overlay_render category=missing_artifact: failed to extract chunk {chunk_idx}")

                # Blur regions carry absolute start_s/end_s. Rebase them onto
                # this chunk; otherwise every chunk after the first inpaints at
                # the wrong moment or never.
                chunk_render_config = dict(render_config)
                chunk_start_s = chunk_start_ms / 1000.0
                chunk_end_s = chunk_duration_ms / 1000.0
                rebased_regions = []
                for region in render_config.get("blur_regions", []) or []:
                    if not isinstance(region, dict):
                        continue
                    rebased = dict(region)
                    start_s = rebased.get("start_s")
                    end_s = rebased.get("end_s")
                    if start_s is not None:
                        rebased["start_s"] = max(0.0, float(start_s) - chunk_start_s)
                    if end_s is not None:
                        rebased["end_s"] = float(end_s) - chunk_start_s
                    if (end_s is not None and float(rebased.get("end_s", 0.0)) <= 0.0) or (
                        start_s is not None and float(rebased.get("start_s", 0.0)) >= chunk_end_s
                    ):
                        continue
                    rebased_regions.append(rebased)
                chunk_render_config["blur_regions"] = rebased_regions

                # Render this chunk
                chunk_output = str(temp_dir / f"chunk_{chunk_idx}_out.mp4")
                render_success = await self._render_single_pass(
                    chunk_video,
                    adjusted_segments,
                    chunk_output,
                    chunk_render_config,
                    chunk_duration_ms,
                )
                if not render_success:
                    logger.error("overlay_render: failed to render chunk %d", chunk_idx)
                    raise OverlayRenderError("render_failed", f"overlay_render category=render_failed: failed to render chunk {chunk_idx}")

                chunk_outputs.append(chunk_output)

            concat_output = str(temp_dir / "concat_overlay.mp4")
            if not await self._ffmpeg.concat_videos(chunk_outputs, concat_output):
                raise OverlayRenderError("render_failed", "overlay_render category=render_failed: chunk concat failed")
            return await self._trim_to_duration(concat_output, output_path, total_duration_ms)

        except OverlayRenderError:
            raise
        except Exception as e:
            category = _classify_overlay_error(e)
            logger.error("overlay_render: chunked render failed category=%s: %s", category, e)
            raise OverlayRenderError(category, f"overlay_render category={category}: {e}") from e
        finally:
            self._cleanup_temp_dir(temp_dir)

    async def _trim_to_duration(self, input_path: str, output_path: str, duration_ms: float) -> bool:
        duration_s = duration_ms / 1000.0
        cmd = [
            self._ffmpeg.ffmpeg_path,
            "-hide_banner",
            "-y",
            "-i", input_path,
            "-t", f"{duration_s:.3f}",
            "-c", "copy",
            "-movflags", "+faststart",
            output_path,
        ]
        try:
            await self._ffmpeg._run_command(cmd, timeout=120)
            return True
        except Exception as e:
            logger.error("overlay_render: _trim_to_duration failed: %s", e)
            return False

    @staticmethod
    def _coalesce_boxblur_regions(
        regions: list[dict[str, Any]],
        src_w: int,
        src_h: int,
        *,
        max_boxes: int = 8,
    ) -> list[dict[str, Any]]:
        """Gộp các vùng sub/watermark chồng lấn hoặc cùng dải Y thành vài hộp tĩnh gọn nhẹ.

        Tránh tạo hàng trăm nhánh FFmpeg split+boxblur+overlay theo từng câu thoại (gây timeout 1200s).
        """
        boxes: list[dict[str, Any]] = []
        for reg in regions:
            try:
                x1 = max(0, int(reg.get("x", 0)))
                y1 = max(0, int(reg.get("y", 0)))
                w = int(reg.get("w", reg.get("width", 0)))
                h = int(reg.get("h", reg.get("height", 0)))
            except (TypeError, ValueError):
                continue
            x2 = min(src_w, x1 + w)
            y2 = min(src_h, y1 + h)
            if (x2 - x1) < 4 or (y2 - y1) < 4:
                continue
            try:
                sigma = max(4, int(reg.get("sigma") or 12))
            except (TypeError, ValueError):
                sigma = 12
            label = str(reg.get("label") or "").lower()
            is_timed = reg.get("start_s") is not None and reg.get("end_s") is not None
            boxes.append({
                "x1": x1, "y1": y1, "x2": x2, "y2": y2,
                "sigma": sigma,
                "is_sub": label in ("subtitle", "sub") or is_timed,
            })

        if not boxes:
            return []

        # Gộp lặp cho đến khi hội tụ:
        # - Hai hộp phụ đề/timed nằm cùng dải dọc (giao nhau hoặc cách nhau <= 40px theo trục Y) -> gộp 1 dải tĩnh.
        # - Hai hộp bất kỳ giao nhau hoặc sát nhau (<= 16px cả X và Y) -> gộp thành 1 hộp.
        merged = True
        while merged:
            merged = False
            out: list[dict[str, Any]] = []
            for b in boxes:
                absorbed = False
                for m in out:
                    y_close = not (b["y2"] + 40 < m["y1"] or m["y2"] + 40 < b["y1"])
                    xy_overlap = (
                        not (b["x2"] + 16 < m["x1"] or m["x2"] + 16 < b["x1"])
                        and not (b["y2"] + 16 < m["y1"] or m["y2"] + 16 < b["y1"])
                    )
                    if (b["is_sub"] and m["is_sub"] and y_close) or xy_overlap:
                        m["x1"] = min(m["x1"], b["x1"])
                        m["y1"] = min(m["y1"], b["y1"])
                        m["x2"] = max(m["x2"], b["x2"])
                        m["y2"] = max(m["y2"], b["y2"])
                        m["sigma"] = max(m["sigma"], b["sigma"])
                        m["is_sub"] = m["is_sub"] or b["is_sub"]
                        absorbed = True
                        merged = True
                        break
                if not absorbed:
                    out.append(dict(b))
            boxes = out

        # Sắp xếp ưu tiên hộp lớn nhất, giới hạn tối đa max_boxes để FFmpeg filter graph luôn gọn nhẹ.
        boxes.sort(key=lambda b: (b["x2"] - b["x1"]) * (b["y2"] - b["y1"]), reverse=True)
        return [
            {
                "x": b["x1"],
                "y": b["y1"],
                "w": b["x2"] - b["x1"],
                "h": b["y2"] - b["y1"],
                "sigma": b["sigma"],
            }
            for b in boxes[:max_boxes]
        ]

    @staticmethod
    def _demote_heavy_telea(
        telea_regions: list[dict[str, Any]],
        boxblur_regions: list[dict[str, Any]],
        limit: int,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """Move Telea regions to boxblur when the chunk exceeds the limit."""
        if limit > 0 and len(telea_regions) > limit:
            logger.warning(
                "overlay_render: %d Telea regions exceed limit %d — using boxblur",
                len(telea_regions),
                limit,
            )
            return [], boxblur_regions + telea_regions
        return telea_regions, boxblur_regions

    @staticmethod
    def _build_boxblur_filter_parts(
        video_label_in: str,
        regions: list[dict[str, Any]],
        src_w: int,
        src_h: int,
    ) -> tuple[list[str], str]:
        """Tạo chuỗi filter FFmpeg crop + boxblur + overlay an toàn cho các vùng sub/watermark (đã gộp gọn)."""
        coalesced = OverlayRenderService._coalesce_boxblur_regions(regions, src_w, src_h)
        parts: list[str] = []
        cur = video_label_in
        idx = 0
        for reg in coalesced:
            dx = reg["x"]
            dy = reg["y"]
            dw = reg["w"]
            dh = reg["h"]
            if dw < 4 or dh < 4:
                continue

            # Giới hạn radius an toàn theo kích thước hộp (FFmpeg yêu cầu radius <= min(w,h)/2 cho luma và /4 cho chroma YUV420)
            raw_sigma = int(reg.get("sigma") or 12)
            min_dim = min(dw, dh)
            max_luma_r = max(1, (min_dim // 2) - 1)
            luma_r = max(1, min(raw_sigma, max_luma_r))
            max_chroma_r = max(0, (min_dim // 4) - 1)
            chroma_r = min(max(1, luma_r // 2), max_chroma_r) if max_chroma_r >= 1 else 0

            base_lbl = f"[vb_base_{idx}]"
            src_lbl = f"[vb_src_{idx}]"
            blur_lbl = f"[vb_blur_{idx}]"
            out_lbl = f"[v_boxblur_{idx}]"
            blur_expr = (
                f"boxblur=luma_radius={luma_r}:luma_power=2:chroma_radius={chroma_r}:chroma_power=1"
                if chroma_r >= 1
                else f"boxblur=luma_radius={luma_r}:luma_power=2:chroma_radius=0:chroma_power=0"
            )
            parts.append(f"{cur}split{base_lbl}{src_lbl}")
            parts.append(f"{src_lbl}crop={dw}:{dh}:{dx}:{dy},{blur_expr}{blur_lbl}")
            parts.append(f"{base_lbl}{blur_lbl}overlay={dx}:{dy}{out_lbl}")
            cur = out_lbl
            idx += 1
        return parts, cur

    async def _inpaint_video_with_telea(
        self,
        *,
        source_video: str,
        regions: list[dict[str, Any]],
        output_path: str,
        render_config: dict[str, Any] | None = None,
    ) -> bool | None:
        """Inpaint subtitle/watermark regions per-frame using OpenCV Telea.

        Optimised pipeline (v2):
        1. ROI-crop inpainting — cv2.inpaint runs only on the tight bounding
           box of each region's glyph mask instead of the full frame.  On a
           typical 852×480 frame with subtitles in the bottom 15%, this is
           ~200× faster per frame (0.5 ms vs 90 ms).
        2. Single-pass pipe to FFmpeg NVENC — inpainted BGR24 frames are
           written directly to FFmpeg stdin as raw video, eliminating the
           intermediate mp4v file and the remux step.
        """
        import subprocess as _sp

        try:
            import cv2
            import numpy as np

            cap = cv2.VideoCapture(source_video)
            if not cap.isOpened():
                return False

            fps = cap.get(cv2.CAP_PROP_FPS) or 24.0
            width = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
            height = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
            total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))

            if width <= 0 or height <= 0:
                cap.release()
                return False

            # Inpaint modifies source frames before zoom/crop. Restrict every mask
            # to the source-space rect that actually survives the output filters.
            vx, vy, vw, vh = self._visible_source_rect(width, height, render_config)
            visible_mask = np.zeros((height, width), dtype=np.uint8)
            if vw > 0 and vh > 0:
                visible_mask[vy:vy + vh, vx:vx + vw] = 255

            # Separate static regions (watermarks/logos) and dynamic subtitle regions
            static_kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (5, 5))
            # Glyph masks are dilated just enough to swallow anti-aliased edges.
            # A wide kernel (9x9) also swallowed the artwork around the glyphs,
            # so Telea replaced character art with a flat smear band; 5x5 keeps
            # the scene and still covers the text strokes.
            glyph_kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (5, 5))
            logo_kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (5, 5))

            static_region_masks: list[tuple[float | None, float | None, np.ndarray]] = []
            dynamic_subtitle_regions: list[dict[str, Any]] = []
            dynamic_logo_regions: list[dict[str, Any]] = []

            for reg in regions:
                start_s = float(reg["start_s"]) if reg.get("start_s") is not None else None
                end_s = float(reg["end_s"]) if reg.get("end_s") is not None else None
                label = str(reg.get("label") or "").lower()

                rx = max(0, int(reg.get("x", 0)))
                ry = max(0, int(reg.get("y", 0)))
                rw = min(width - rx, int(reg.get("w", 0)))
                rh = min(height - ry, int(reg.get("h", 0)))

                # Subtitle regions use dynamic per-frame text glyph masking.
                # Classify by the producer's label only: a wide logo (36-44% of
                # the frame) is still a logo, and the 25% width shortcut sent
                # it through the subtitle branch.
                is_subtitle = label in ("subtitle", "sub")

                # Clip logos to the visible source rect; a logo removed only
                # outside the crop is pure wasted encode. The subtitle band is
                # intentionally left whole: clipping it mid-glyph caused dark
                # stroke remnants and smear in the visible area after zoom.
                if not is_subtitle:
                    clip_x0, clip_y0 = max(rx, vx), max(ry, vy)
                    clip_x1, clip_y1 = min(rx + rw, vx + vw), min(ry + rh, vy + vh)
                    rx, ry, rw, rh = clip_x0, clip_y0, clip_x1 - clip_x0, clip_y1 - clip_y0

                if rw <= 0 or rh <= 0:
                    continue

                if is_subtitle:
                    dynamic_subtitle_regions.append({
                        "start_s": start_s,
                        "end_s": end_s,
                        "x": rx,
                        "y": ry,
                        "w": rw,
                        "h": rh,
                        "polygons": reg.get("polygons"),
                    })
                else:
                    polys = reg.get("polygons")
                    if polys and isinstance(polys, list):
                        mask = np.zeros((height, width), dtype=np.uint8)
                        for poly in polys:
                            try:
                                pts = np.array(poly, dtype=np.int32)
                                cv2.fillPoly(mask, [pts], 255)
                            except Exception:
                                continue
                        mask = cv2.dilate(mask, static_kernel, iterations=1)
                        mask = cv2.bitwise_and(mask, visible_mask)
                        if np.count_nonzero(mask) > 0:
                            static_region_masks.append((start_s, end_s, mask))
                    else:
                        # Non-polygon logo/watermark regions use glyph masking to avoid blurry solid rectangle smudges
                        dynamic_logo_regions.append({
                            "start_s": start_s,
                            "end_s": end_s,
                            "x": rx,
                            "y": ry,
                            "w": rw,
                            "h": rh,
                        })

            if not static_region_masks and not dynamic_subtitle_regions and not dynamic_logo_regions:
                cap.release()
                return None
            cap.release()

            # ── Pre-compute static-region ROI bounding boxes ─────────────
            # For each static mask, store (start_s, end_s, full_mask, y0, y1, x0, x1)
            static_rois: list[tuple[float | None, float | None, np.ndarray, int, int, int, int]] = []
            _PAD = 8
            for s_time, e_time, m in static_region_masks:
                ys, xs = np.where(m > 0)
                if len(ys) == 0:
                    continue
                y0 = max(0, int(ys.min()) - _PAD)
                y1 = min(height, int(ys.max()) + 1 + _PAD)
                x0 = max(0, int(xs.min()) - _PAD)
                x1 = min(width, int(xs.max()) + 1 + _PAD)
                static_rois.append((s_time, e_time, m, y0, y1, x0, x1))

            # ── Resolve encoder candidates with multi-GPU NVENC failover + CPU fallback ───
            # Primary: NVENC GPUs with sufficient VRAM (checked dynamically).
            # Secondary: libx264 ultrafast only if allowed by policy or no GPU available.
            from sever.config.static import get_allow_ffmpeg_cpu_fallback
            from sever.core.hwaccel import _encoder_available, get_nvenc_candidate_gpus, pick_best_nvenc_gpu
            encoders_to_try: list[tuple[str, list[str], int | None]] = []
            if (self._ffmpeg.use_gpu and "nvenc" in self._ffmpeg.encoder) or _encoder_available(self._ffmpeg.ffmpeg_path, "h264_nvenc"):
                encoder = "h264_nvenc"
                gpu_list = get_nvenc_candidate_gpus(fallback=1)
                primary = pick_best_nvenc_gpu()
                if primary in gpu_list:
                    gpu_list = [primary] + [g for g in gpu_list if g != primary]
                for g in gpu_list:
                    enc_flags = list(build_encode_flags(encoder, normalize_preset(encoder, "p4"), "18", gpu_index=g))
                    encoders_to_try.append((encoder, enc_flags, g))

            if get_allow_ffmpeg_cpu_fallback():
                encoders_to_try.append(("libx264", ["-preset", "ultrafast", "-crf", "18"], None))
            if not encoders_to_try:
                # No eligible GPU and CPU fallback is disabled by policy: fail
                # fast so the worker retries later instead of silently pinning
                # the host CPU for a batch of renders.
                raise RuntimeError(
                    "overlay_render: no NVENC candidate GPU available and CPU fallback is disabled"
                )

            import tempfile

            last_ok = False
            for attempt_idx, (cur_encoder, cur_flags, cur_gpu) in enumerate(encoders_to_try):
                # A failed attempt can leave a partial file behind; never let a
                # residue pass the final existence check.
                try:
                    Path(output_path).unlink(missing_ok=True)
                except Exception:
                    pass
                slot_id = None
                token = None
                if "nvenc" in cur_encoder:
                    from sever.config.static import get_overlay_nvenc_wait_seconds
                    slot_wait = get_overlay_nvenc_wait_seconds()
                    slot_id, token = await self._ffmpeg._acquire_nvenc_slot(ttl=1800, max_wait=slot_wait, gpu_index=cur_gpu)
                    if slot_id is None and token is None:
                        logger.warning("overlay_render: Telea NVENC slot busy on GPU %s after %.0fs; trying next candidate", cur_gpu, slot_wait)
                        if attempt_idx == len(encoders_to_try) - 1:
                            raise RuntimeError("NVENC capacity limit reached (all eligible GPU slots busy). Worker will retry when GPU slot is freed.")
                        continue

                cap = cv2.VideoCapture(source_video)
                if not cap.isOpened():
                    if slot_id is not None and token is not None:
                        await self._ffmpeg._release_nvenc_slot(slot_id, token, gpu_index=cur_gpu)
                    return False

                pipe_cmd = [
                    self._ffmpeg.ffmpeg_path,
                    "-hide_banner",
                    "-loglevel", "error",
                    "-y",
                    "-f", "rawvideo",
                    "-pix_fmt", "bgr24",
                    "-s", f"{width}x{height}",
                    "-r", str(fps),
                    "-i", "pipe:0",
                    "-i", source_video,
                    "-map", "0:v",
                    "-map", "1:a?",
                    "-c:v", cur_encoder,
                    *cur_flags,
                    "-c:a", "copy",
                    "-shortest",
                    "-pix_fmt", "yuv420p",
                    "-movflags", "+faststart",
                    output_path,
                ]

                stderr_file = tempfile.TemporaryFile()
                ffmpeg_proc = _sp.Popen(
                    pipe_cmd,
                    stdin=_sp.PIPE,
                    stdout=_sp.DEVNULL,
                    stderr=stderr_file,
                )

                try:
                    try:
                        def _process_frames() -> int:
                            cv2.setNumThreads(1)
                            idx = 0
                            while cap.isOpened():
                                ret, frame = cap.read()
                                if not ret:
                                    break

                                t_current = idx / fps

                                # ── 1. Static polygon masks — ROI-crop inpaint ───────
                                for s_time, e_time, mask_full, y0, y1, x0, x1 in static_rois:
                                    if (s_time is not None and t_current < s_time) or (e_time is not None and t_current > e_time):
                                        continue
                                    roi_f = frame[y0:y1, x0:x1]
                                    roi_m = mask_full[y0:y1, x0:x1]
                                    frame[y0:y1, x0:x1] = cv2.inpaint(roi_f, roi_m, 4, cv2.INPAINT_TELEA)

                                # ── 2. Dynamic subtitle regions — ROI-crop inpaint ───
                                for sub in dynamic_subtitle_regions:
                                    s_time = sub["start_s"]
                                    e_time = sub["end_s"]
                                    if (s_time is not None and t_current < s_time) or (e_time is not None and t_current > e_time):
                                        continue

                                    sx, sy, sw, sh = sub["x"], sub["y"], sub["w"], sub["h"]
                                    roi = frame[sy:sy+sh, sx:sx+sw]
                                    if roi.size == 0:
                                        continue

                                    mask = _glyph_mask_from_roi(
                                        roi, glyph_kernel, sub.get("polygons"), sx, sy,
                                        bright_fallback=True, fill_when_empty=True,
                                    )
                                    if mask is not None and np.count_nonzero(mask) > 0:
                                        frame[sy:sy+sh, sx:sx+sw] = cv2.inpaint(roi, mask, 4, cv2.INPAINT_TELEA)

                                # ── 3. Dynamic logo regions — ROI-crop inpaint ───────
                                for logo in dynamic_logo_regions:
                                    s_time = logo["start_s"]
                                    e_time = logo["end_s"]
                                    if (s_time is not None and t_current < s_time) or (e_time is not None and t_current > e_time):
                                        continue

                                    lx, ly, lw, lh = logo["x"], logo["y"], logo["w"], logo["h"]
                                    roi = frame[ly:ly+lh, lx:lx+lw]
                                    if roi.size == 0:
                                        continue

                                    mask = _glyph_mask_from_roi(roi, logo_kernel, None, lx, ly)
                                    if mask is not None:
                                        mask = cv2.bitwise_and(mask, visible_mask[ly:ly+lh, lx:lx+lw])
                                        if np.count_nonzero(mask) > 0:
                                            frame[ly:ly+lh, lx:lx+lw] = cv2.inpaint(roi, mask, 3, cv2.INPAINT_TELEA)

                                # Write frame to FFmpeg pipe
                                try:
                                    ffmpeg_proc.stdin.write(frame.tobytes())  # type: ignore[union-attr]
                                except (BrokenPipeError, IOError) as pipe_err:
                                    logger.warning("overlay_render: FFmpeg stdin pipe broken at frame %d: %s", idx, pipe_err)
                                    break

                                idx += 1
                            return idx

                        written = await asyncio.to_thread(_process_frames)
                    finally:
                        cap.release()
                        if ffmpeg_proc.stdin:
                            try:
                                ffmpeg_proc.stdin.close()
                            except Exception:
                                pass
                        try:
                            ffmpeg_proc.wait(timeout=120)
                        except Exception:
                            ffmpeg_proc.kill()
                            try:
                                ffmpeg_proc.wait(timeout=5)
                            except Exception:
                                pass

                    file_ok = os.path.exists(output_path) and os.path.getsize(output_path) > 0
                    frames_ok = _frames_complete(written, total_frames)
                    if ffmpeg_proc.returncode == 0 and file_ok and frames_ok:
                        last_ok = True
                        break
                    if ffmpeg_proc.returncode == 0 and file_ok and not frames_ok:
                        logger.warning(
                            "overlay_render: Telea pipe with %s wrote %d/%d frames; treating output as truncated",
                            cur_encoder, written, total_frames,
                        )
                        try:
                            Path(output_path).unlink(missing_ok=True)
                        except Exception:
                            pass

                    stderr_out = ""
                    try:
                        stderr_file.seek(0)
                        stderr_out = stderr_file.read().decode(errors="replace")[-500:]
                    except Exception:
                        pass
                    logger.warning(
                        "overlay_render: _inpaint_video_with_telea FFmpeg pipe with %s failed (rc=%d): %s",
                        cur_encoder, ffmpeg_proc.returncode, stderr_out,
                    )
                finally:
                    if slot_id is not None and token is not None:
                        await self._ffmpeg._release_nvenc_slot(slot_id, token, gpu_index=cur_gpu)
                    try:
                        stderr_file.close()
                    except Exception:
                        pass

            return last_ok and os.path.exists(output_path) and os.path.getsize(output_path) > 0
        except Exception as exc:
            logger.warning("overlay_render: _inpaint_video_with_telea failed: %s", exc)
            return False

    async def _extract_chunk(
        self,
        source_video: str,
        start_ms: float,
        duration_ms: float,
        output_path: str,
    ) -> bool:
        """Extract a time-range chunk from the source video."""
        start_s = start_ms / 1000.0
        duration_s = duration_ms / 1000.0

        cmd = [
            self._ffmpeg.ffmpeg_path,
            "-hide_banner",
            "-y",
            "-ss", f"{start_s:.3f}",
            "-i", source_video,
            "-t", f"{duration_s:.3f}",
            "-c", "copy",
            "-avoid_negative_ts", "make_zero",
            output_path,
        ]

        try:
            await self._ffmpeg._run_command(cmd, timeout=120)
            return True
        except Exception as e:
            logger.error("overlay_render: _extract_chunk failed: %s", e)
            return False

    # ─── Helper Methods ─────────────────────────────────────────────────────

    @staticmethod
    def _ms_to_ass_time(ms: float) -> str:
        """Convert milliseconds to ASS time format (H:MM:SS.CC).

        Args:
            ms: Time in milliseconds.

        Returns:
            ASS-formatted time string.
        """
        total_seconds = ms / 1000.0
        hours = int(total_seconds // 3600)
        minutes = int((total_seconds % 3600) // 60)
        seconds = int(total_seconds % 60)
        centiseconds = int((total_seconds % 1) * 100)
        return f"{hours}:{minutes:02d}:{seconds:02d}.{centiseconds:02d}"

    @staticmethod
    def _html_to_ass(color: str) -> str:
        normalized = color.lstrip("#")
        if len(normalized) == 8:
            alpha, red, green, blue = normalized[0:2], normalized[2:4], normalized[4:6], normalized[6:8]
            return f"&H{alpha}{blue}{green}{red}"
        if len(normalized) == 6:
            red, green, blue = normalized[0:2], normalized[2:4], normalized[4:6]
            return f"&H00{blue}{green}{red}"
        return "&H00FFFFFF"

    @staticmethod
    def _ass_alignment(position: str, alignment: str) -> int:
        """Map position + alignment to ASS alignment number.

        Args:
            position: Vertical position ('top', 'center', 'bottom').
            alignment: Horizontal alignment ('left', 'center', 'right').

        Returns:
            ASS alignment integer (1-9).
        """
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

    @staticmethod
    def _escape_ass_dialogue(text: str) -> str:
        """Escape special characters in ASS dialogue text.

        ASS treats ``{`` ... ``}`` as override tags and ``\\`` as an escape
        introducer, so raw occurrences in translated text must be neutralised or
        libass drops/garbles the line. Backslashes are escaped first (otherwise
        the braces we add below would be double-escaped), then braces, then
        newlines become hard ASS line breaks.

        Args:
            text: Raw dialogue text.

        Returns:
            Escaped text safe for ASS format.
        """
        text = text.replace("\\", "\\\\")
        text = text.replace("{", "\\{").replace("}", "\\}")
        text = text.replace("\n", "\\N")
        return text

    @staticmethod
    def _wrap_text_lines(text: str, max_chars: int = 34) -> str:
        """Wrap dialogue text with \\N so ASS subtitles stay within readable 2-line width.

        Balances split evenly across maximum 2 lines to avoid ragged or orphan words.
        """
        if "\\N" in text:
            return text
        words = [w for w in text.split(" ") if w]
        if len(words) <= 1 or len(text) <= max_chars:
            return text

        # Find best split point near the middle to balance line lengths evenly
        total_len = len(text)
        mid_point = total_len / 2.0
        best_split_idx = 1
        min_diff_from_mid = float("inf")

        running_len = 0
        for i in range(len(words) - 1):
            running_len += len(words[i]) + (1 if i > 0 else 0)
            diff = abs(running_len - mid_point)
            if diff < min_diff_from_mid:
                min_diff_from_mid = diff
                best_split_idx = i + 1

        line1 = " ".join(words[:best_split_idx])
        line2 = " ".join(words[best_split_idx:])
        return f"{line1}\\N{line2}"

    @staticmethod
    def _replace_encoder(cmd: List[str], encoder: str) -> List[str]:
        """Replace libx264 with GPU encoder in command list.

        Args:
            cmd: FFmpeg command list.
            encoder: GPU encoder name (e.g., 'h264_nvenc').

        Returns:
            Modified command list with GPU encoder.
        """
        result = list(cmd)
        for i, arg in enumerate(result):
            if arg == "libx264":
                result[i] = encoder
                break
        return result

    @staticmethod
    def _cleanup_temp_dir(temp_dir: Path) -> None:
        """Remove temporary directory and all its contents.

        Args:
            temp_dir: Path to the temporary directory.
        """
        try:
            for f in temp_dir.iterdir():
                try:
                    f.unlink()
                except OSError:
                    pass
            temp_dir.rmdir()
        except OSError:
            pass
