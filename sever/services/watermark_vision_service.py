"""Burned-in subtitle / watermark region detection for overlay-time blur.

Strategy (inspired by YaoFANGUK/video-subtitle-extractor):
1. Sample frames evenly across the whole video.
2. Run an OCR text detector (RapidOCR / PaddleOCR-ONNX) on each full frame.
3. Cluster detected text boxes by vertical band across frames.
4. A band that recurs in enough frames is burned-in text (subtitle, channel
   watermark, disclaimer) — exactly what must be blurred for re-upload. One-off
   scene text appears in too few frames and is dropped by the vote.

The detector only produces coordinates; the overlay stage owns applying blur.
"""
from __future__ import annotations

import logging
import math
import tempfile
import uuid
from pathlib import Path
from typing import Any, Callable

from sever.config.static import get_scratch_dir
from sever.core.ffmpeg import FFmpegRunner

logger = logging.getLogger(__name__)

_DEFAULT_SIGMA = 12


async def detect_video_blur_regions(video_path: str, job_data: dict[str, str]) -> list[dict[str, Any]]:
    service = WatermarkVisionService()
    return await service.detect_regions(video_path=video_path, job_data=job_data)


class WatermarkVisionService:
    """Detect persistent burned-in text regions via temporal OCR voting."""

    def __init__(
        self,
        *,
        ffmpeg: FFmpegRunner | None = None,
        ocr: Callable[[str], Any] | None = None,
        sample_count: int = 5,
        min_vote_ratio: float = 0.5,
        min_score: float = 0.6,
        min_width_ratio: float = 0.02,
        max_regions: int = 6,
        subtitle_width_ratio: float = 0.7,
        subtitle_min_width_ratio: float = 0.30,
        subtitle_min_y_ratio: float = 0.55,
    ) -> None:
        self._ffmpeg = ffmpeg or FFmpegRunner()
        self._ocr = ocr
        self._sample_count = max(3, sample_count)
        self._min_vote_ratio = min_vote_ratio
        self._min_score = min_score
        self._min_width_ratio = min_width_ratio
        self._max_regions = max_regions
        self._subtitle_width_ratio = subtitle_width_ratio
        self._subtitle_min_width_ratio = subtitle_min_width_ratio
        self._subtitle_min_y_ratio = subtitle_min_y_ratio

    def _get_ocr(self) -> Callable[[str], Any] | None:
        if self._ocr is None:
            try:
                from rapidocr_onnxruntime import RapidOCR
            except Exception as exc:  # noqa: BLE001
                logger.warning("watermark vision: RapidOCR unavailable: %s", exc)
                return None
            self._ocr = RapidOCR()
        return self._ocr

    async def detect_regions(self, *, video_path: str, job_data: dict[str, str]) -> list[dict[str, Any]]:
        duration = await self._ffmpeg.get_duration(video_path)
        if duration <= 0:
            return []
        width, height = await self._ffmpeg.get_dimensions(video_path)
        if width <= 0 or height <= 0:
            return []
        timestamps = self._sample_timestamps(duration)
        frame_paths = await self._extract_frames(video_path, timestamps)
        try:
            per_frame = [self._detect_text_boxes(str(path)) for path in frame_paths]
            return self._vote_regions(per_frame, width, height)
        finally:
            for path in frame_paths:
                path.unlink(missing_ok=True)

    def _sample_timestamps(self, duration: float) -> list[float]:
        n = self._sample_count
        return [round(duration * (i + 1) / (n + 1), 2) for i in range(n)]

    async def _extract_frames(self, video_path: str, timestamps: list[float]) -> list[Path]:
        paths: list[Path] = []
        for timestamp in timestamps:
            path = Path(get_scratch_dir()) / f"sever-watermark-frame-{uuid.uuid4().hex}.jpg"
            cmd = [
                self._ffmpeg.ffmpeg_path,
                "-hide_banner",
                "-y",
                "-ss",
                f"{timestamp:.2f}",
                "-i",
                video_path,
                "-frames:v",
                "1",
                "-q:v",
                "2",
                str(path),
            ]
            try:
                await self._ffmpeg._run_command(cmd, timeout=30)
            except Exception as exc:  # noqa: BLE001
                logger.debug("watermark vision: frame extraction skipped at %.2fs: %s", timestamp, exc)
                path.unlink(missing_ok=True)
                continue
            if path.exists():
                paths.append(path)
        return paths

    def _detect_text_boxes(self, frame_path: str) -> list[dict[str, Any]]:
        ocr = self._get_ocr()
        if ocr is None:
            return self._detect_text_boxes_cv2(frame_path)
        try:
            result, _elapse = ocr(frame_path)
        except Exception as exc:  # noqa: BLE001
            logger.debug("watermark vision: OCR failed on %s: %s", frame_path, exc)
            return []
        boxes: list[dict[str, Any]] = []
        for entry in result or []:
            try:
                points, text, score = entry[0], entry[1], float(entry[2])
            except (IndexError, TypeError, ValueError):
                continue
            try:
                xs = [float(p[0]) for p in points]
                ys = [float(p[1]) for p in points]
            except (TypeError, ValueError):
                continue
            x0, x1 = min(xs), max(xs)
            y0, y1 = min(ys), max(ys)
            boxes.append(
                {
                    "x": int(x0),
                    "y": int(y0),
                    "w": int(x1 - x0),
                    "h": int(y1 - y0),
                    "score": score,
                    "text": str(text),
                }
            )
        return boxes

    def _detect_text_boxes_cv2(self, frame_path: str) -> list[dict[str, Any]]:
        """Best-effort text-like box detector when OCR runtime is unavailable.

        It detects compact high-contrast glyph clusters (common for burned-in
        subtitles/watermarks) and leaves temporal voting to filter scene noise.
        """
        try:
            import cv2
            import numpy as np
        except Exception as exc:  # noqa: BLE001
            logger.debug("watermark vision: OpenCV fallback unavailable: %s", exc)
            return []

        image = cv2.imread(frame_path)
        if image is None:
            return []
        height, width = image.shape[:2]
        gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)

        bright = cv2.inRange(gray, 185, 255)
        dark = cv2.inRange(gray, 0, 70)
        edges = cv2.Canny(gray, 80, 180)
        mask = cv2.bitwise_or(bright, cv2.bitwise_and(edges, cv2.dilate(dark, np.ones((3, 3), np.uint8))))
        mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, np.ones((3, 9), np.uint8), iterations=1)
        mask = cv2.dilate(mask, np.ones((3, 11), np.uint8), iterations=1)

        contours, _hierarchy = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        boxes: list[dict[str, Any]] = []
        frame_area = float(width * height)
        for contour in contours:
            x, y, w, h = cv2.boundingRect(contour)
            area = float(w * h)
            if w < width * 0.025 or h < height * 0.006:
                continue
            if area > frame_area * 0.08:
                continue
            aspect = w / max(h, 1)
            if aspect < 0.7 and w < width * 0.12:
                continue
            density = cv2.countNonZero(mask[y : y + h, x : x + w]) / max(area, 1.0)
            if density < 0.04:
                continue
            boxes.append({"x": int(x), "y": int(y), "w": int(w), "h": int(h), "score": 0.75, "text": ""})
        return boxes

    def _vote_regions(
        self, per_frame: list[list[dict[str, Any]]], width: int, height: int
    ) -> list[dict[str, Any]]:
        frame_count = len(per_frame)
        if frame_count == 0:
            return []
        tolerance = max(8, int(height * 0.04))
        min_width = max(2, int(width * self._min_width_ratio))

        bands: list[dict[str, Any]] = []
        for frame_index, detections in enumerate(per_frame):
            for box in detections:
                if box["score"] < self._min_score or box["w"] < min_width:
                    continue
                y_center = box["y"] + box["h"] / 2.0
                band = self._find_band(bands, y_center, tolerance)
                if band is None:
                    band = {"y_center": y_center, "frames": set(), "boxes": []}
                    bands.append(band)
                band["boxes"].append(box)
                band["frames"].add(frame_index)
                band["y_center"] = sum(
                    b["y"] + b["h"] / 2.0 for b in band["boxes"]
                ) / len(band["boxes"])

        min_votes = max(2, math.ceil(frame_count * self._min_vote_ratio))
        regions: list[dict[str, Any]] = []
        for band in bands:
            votes = len(band["frames"])
            if votes < min_votes:
                continue
            region = self._band_to_region(band, votes, width, height)
            if region is not None:
                regions.append(region)

        return self._filter_target_regions(regions, width, height)[: self._max_regions]

    @staticmethod
    def _find_band(
        bands: list[dict[str, Any]], y_center: float, tolerance: int
    ) -> dict[str, Any] | None:
        best: dict[str, Any] | None = None
        best_delta = float("inf")
        for band in bands:
            delta = abs(band["y_center"] - y_center)
            if delta <= tolerance and delta < best_delta:
                best = band
                best_delta = delta
        return best

    def _band_to_region(
        self, band: dict[str, Any], votes: int, width: int, height: int
    ) -> dict[str, Any] | None:
        boxes = band["boxes"]
        x0 = min(b["x"] for b in boxes)
        x1 = max(b["x"] + b["w"] for b in boxes)
        y0 = min(b["y"] for b in boxes)
        y1 = max(b["y"] + b["h"] for b in boxes)
        pad_x = int(width * 0.01)
        pad_y = int(height * 0.01)
        x0 = max(0, x0 - pad_x)
        y0 = max(0, y0 - pad_y)
        x1 = min(width, x1 + pad_x)
        y1 = min(height, y1 + pad_y)
        w = x1 - x0
        h = y1 - y0
        if w < 2 or h < 2:
            return None

        y_center = y0 + h / 2.0
        is_subtitle = (
            y_center >= height * self._subtitle_min_y_ratio
            and w >= width * self._subtitle_min_width_ratio
            and w > h
        )
        if is_subtitle:
            # Subtitles keep their detected height/vertical position but the
            # horizontal extent is normalised: a single sampled frame rarely
            # shows the longest line, so we widen to a fixed share of the frame
            # and centre it. This covers shorter lines on other frames without
            # leaking blur into the side margins.
            target_w = min(width, max(w, int(width * self._subtitle_width_ratio)))
            x0 = int(round((width - target_w) / 2.0))
            x0 = max(0, min(x0, width - target_w))
            w = target_w
            label = "subtitle"
        else:
            label = "logo"

        return {
            "x": x0,
            "y": y0,
            "w": w,
            "h": h,
            "sigma": _DEFAULT_SIGMA,
            "label": label,
            "_votes": votes,
        }

    def _filter_target_regions(
        self, regions: list[dict[str, Any]], width: int, height: int
    ) -> list[dict[str, Any]]:
        """Keep only top-corner logos and one lower-centred subtitle band."""
        subtitles: list[dict[str, Any]] = []
        logos_by_side: dict[str, dict[str, Any]] = {}

        for region in regions:
            x = int(region.get("x", 0))
            y = int(region.get("y", 0))
            w = int(region.get("w", 0))
            h = int(region.get("h", 0))
            votes = int(region.get("_votes", 0))
            label = str(region.get("label") or "")
            y_center = y + h / 2.0

            if label == "subtitle":
                if y_center >= height * 0.60 and w >= width * self._subtitle_min_width_ratio:
                    subtitles.append(region)
                continue

            is_top = y <= height * 0.22 and h <= height * 0.18
            side = "left" if x <= width * 0.35 else "right" if x + w >= width * 0.65 else ""
            if not is_top or not side:
                continue

            current = logos_by_side.get(side)
            current_score = (
                int(current.get("_votes", 0)),
                int(current.get("w", 0)) * int(current.get("h", 0)),
            ) if current is not None else (-1, -1)
            new_score = (votes, w * h)
            if new_score > current_score:
                logos_by_side[side] = region

        selected: list[dict[str, Any]] = []
        for side in ("left", "right"):
            region = logos_by_side.get(side)
            if region is not None:
                selected.append(region)

        if subtitles:
            subtitles.sort(
                key=lambda item: (
                    int(item.get("y", 0)) + int(item.get("h", 0)) / 2.0,
                    int(item.get("_votes", 0)),
                ),
                reverse=True,
            )
            selected.append(subtitles[0])

        selected.sort(key=lambda item: (item.pop("_votes", 0), item["w"]), reverse=True)
        return selected
