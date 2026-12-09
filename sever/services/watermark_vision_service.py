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
import asyncio
import statistics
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
        sample_count: int = 16,
        min_vote_ratio: float = 0.3,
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

    @staticmethod
    def _ai_subtitle_band(image_path: str, width: int, height: int, tiers: list[dict[str, Any]]) -> dict[str, Any] | None:
        import base64
        import json
        import urllib.request

        try:
            image_b64 = base64.b64encode(open(image_path, "rb").read()).decode("ascii")
        except OSError:
            return None

        for tier in tiers or []:
            base_url = str(tier.get("base_url") or "").rstrip("/")
            model = str(tier.get("model") or "")
            api_key = str(tier.get("api_key") or "")
            if not base_url or not model:
                continue
            payload = {
                "model": model,
                "messages": [
                    {
                        "role": "system",
                        "content": (
                            "You are a precise OCR layout detector. Find the burned-in "
                            "subtitle text band near the BOTTOM of the image. Return only "
                            "valid JSON: {\"y\": int, \"h\": int, \"confidence\": float}."
                        ),
                    },
                    {
                        "role": "user",
                        "content": [
                            {
                                "type": "text",
                                "text": (
                                    f"Image size is {width}x{height}. Detect the bottom "
                                    "subtitle band only. JSON only."
                                ),
                            },
                            {
                                "type": "image_url",
                                "image_url": {"url": "data:image/png;base64," + image_b64},
                            },
                        ],
                    },
                ],
                "max_tokens": 128,
                "temperature": 0,
            }
            headers = {"Content-Type": "application/json"}
            if api_key:
                headers["Authorization"] = f"Bearer {api_key}"
            try:
                req = urllib.request.Request(
                    base_url + "/chat/completions",
                    data=json.dumps(payload).encode("utf-8"),
                    headers=headers,
                )
                with urllib.request.urlopen(req, timeout=30) as response:
                    raw = json.loads(response.read().decode("utf-8", "replace"))
                content = raw["choices"][0]["message"]["content"]
                content = content.strip()
                if content.startswith("```"):
                    content = content.strip("`")
                    if content.startswith("json"):
                        content = content[4:]
                result = json.loads(content)
                y = int(result["y"])
                h = int(result["h"])
                confidence = float(result["confidence"])
                if y < 0 or h <= 0 or y + h > height:
                    continue
                if confidence < 0.0 or confidence > 1.0:
                    continue
                return {"y": y, "h": h, "confidence": confidence}
            except Exception:
                continue
        return None

    def _get_ocr(self) -> Callable[[str], Any] | None:
        if self._ocr is None:
            try:
                import os
                os.environ.setdefault("OMP_NUM_THREADS", "2")
                os.environ.setdefault("OPENBLAS_NUM_THREADS", "2")
                os.environ.setdefault("MKL_NUM_THREADS", "2")
                os.environ.setdefault("VECLIB_MAXIMUM_THREADS", "2")
                os.environ.setdefault("NUMEXPR_NUM_THREADS", "2")
                from rapidocr_onnxruntime import RapidOCR
                try:
                    self._ocr = RapidOCR(intra_op_num_threads=2, inter_op_num_threads=1)
                except TypeError:
                    self._ocr = RapidOCR()
            except Exception as exc:  # noqa: BLE001
                logger.warning("watermark vision: RapidOCR unavailable: %s", exc)
                return None
        return self._ocr

    async def vote_once_regions(
        self,
        *,
        video_path: str,
        frame_count: int = 6,
        guard_y_ratio: float = 0.03,
        guard_h_ratio: float = 0.25,
        padding_y: int = 10,
    ) -> dict[str, Any]:
        """Vote one stable full-width subtitle band from a few sampled frames.

        Used by the one-pass erase path: subtitle position is fixed for normal
        short dramas while only line length changes, so width is intentionally
        the full frame. If the band is not stable across samples, the caller
        must skip erasing instead of falling back to slow per-chunk detection.
        """
        duration = await self._ffmpeg.get_duration(video_path)
        width, height = await self._ffmpeg.get_dimensions(video_path)
        if duration <= 0 or width <= 0 or height <= 0:
            return {"stable": False, "regions": [], "reason": "invalid_video"}

        frame_count = max(4, int(frame_count))
        fractions = [0.02 + (0.93 * i / max(1, frame_count - 1)) for i in range(frame_count)]
        timestamps = [min(duration, duration * f) for f in fractions]
        paths = await self._extract_frames(video_path, timestamps)
        try:
            observations: list[dict[str, Any]] = []
            for path in paths:
                boxes = await asyncio.to_thread(
                    self._detect_text_boxes, str(path), width, height
                )
                sub_boxes = [
                    b for b in boxes
                    if (b.get("y", 0) + b.get("h", 0) / 2.0) >= height * self._subtitle_min_y_ratio
                    and b.get("w", 0) >= width * self._min_width_ratio
                    and (
                        abs((b.get("x", 0) + b.get("w", 0) / 2.0) - width / 2.0) <= width * 0.28
                        or b.get("w", 0) >= width * 0.35
                    )
                ]
                logo_boxes = [
                    b for b in boxes
                    if (b.get("y", 0) + b.get("h", 0) / 2.0) < height * 0.45
                    and b.get("w", 0) >= width * 0.03
                ]
                observations.append({"sub": sub_boxes, "logo": logo_boxes})

            sub_frames = [obs for obs in observations if obs["sub"]]
            rapid_stable = False
            rapid_top = 0
            rapid_bottom = 0
            representative = None
            if len(sub_frames) >= 4:
                centers = [
                    float(statistics.median(b["y"] + b["h"] / 2.0 for b in obs["sub"]))
                    for obs in sub_frames
                ]
                heights = [
                    float(statistics.median(b["h"] for b in obs["sub"]))
                    for obs in sub_frames
                ]
                median_center = float(statistics.median(centers))
                median_h = float(statistics.median(heights))
                y_tol = max(4.0, guard_y_ratio * height)
                h_tol = max(4.0, guard_h_ratio * median_h)
                stable_count = sum(
                    1 for center, box_h in zip(centers, heights)
                    if abs(center - median_center) <= y_tol and abs(box_h - median_h) <= h_tol
                )
                if stable_count >= max(4, int(math.ceil(0.66 * frame_count))):
                    rapid_stable = True
                    rapid_top = max(0, int(round(median_center - median_h / 2.0)) - padding_y)
                    rapid_bottom = min(height, int(round(median_center + median_h / 2.0)) + padding_y)
                    representative = min(
                        (box for obs in observations if obs["sub"] for box in obs["sub"]),
                        key=lambda box: (
                            abs(box["y"] + box["h"] / 2.0 - median_center)
                            + abs(box["h"] - median_h)
                        ),
                    )

            # Second layer: AI vision on one representative frame. It does not
            # replace RapidOCR; it confirms/refines the band. If the two layers
            # disagree beyond tolerance, skip erasing instead of guessing.
            ai_band = None
            ai_frame = paths[len(paths) // 2] if paths else None
            if ai_frame is not None:
                try:
                    from sever.config.dynamic import get_shared_tier_configs

                    tiers = await get_shared_tier_configs()
                except Exception:
                    tiers = []
                if tiers:
                    ai_band = await asyncio.to_thread(
                        self._ai_subtitle_band, str(ai_frame), width, height, tiers
                    )

            top = 0
            bottom = 0
            use_rapid = rapid_stable
            use_ai = bool(ai_band and float(ai_band.get("confidence", 0.0)) >= 0.8)
            polygons: list[Any] = []
            if representative is not None:
                polygons = [representative["polygon"]] if representative.get("polygon") else []

            if use_rapid and use_ai:
                ai_y = int(ai_band["y"])
                ai_h = int(ai_band["h"])
                rapid_h = rapid_bottom - rapid_top
                if (
                    abs(ai_y - rapid_top) <= max(12, int(0.08 * height))
                    and abs(ai_h - rapid_h) <= max(10, int(0.35 * rapid_h))
                ):
                    # Both layers agree: refine the band with their average.
                    top = (rapid_top + ai_y) // 2
                    bottom = (rapid_bottom + ai_y + ai_h) // 2
                else:
                    # AI is only an assistant here; do not discard a stable
                    # RapidOCR band because the two layers disagree.
                    logger.debug(
                        "watermark vision: rapid/AI band disagree (rapid=%s..%s ai=%s..%s); using RapidOCR",
                        rapid_top, rapid_bottom, ai_y, ai_y + ai_h,
                    )
                    top, bottom = rapid_top, rapid_bottom
            elif use_rapid:
                top, bottom = rapid_top, rapid_bottom
            elif use_ai:
                top = max(0, int(ai_band["y"]) - padding_y)
                bottom = min(height, int(ai_band["y"]) + int(ai_band["h"]) + padding_y)
                polygons = []
            else:
                return {"stable": False, "regions": [], "reason": "no_stable_band"}

            polygons = polygons if polygons else []
            regions: list[dict[str, Any]] = [{
                "x": 0,
                "y": top,
                "w": width,
                "h": max(4, bottom - top),
                "start_s": 0.0,
                "end_s": duration,
                "label": "subtitle",
                "inpaint_type": "telea",
                "polygons": polygons,
            }]

            seen: set[tuple[int, int, int, int]] = set()
            for obs in observations:
                for box in obs["logo"]:
                    key = (
                        int(box.get("x", 0)) // 10, int(box.get("y", 0)) // 10,
                        int(box.get("w", 0)) // 10, int(box.get("h", 0)) // 10,
                    )
                    if key in seen:
                        continue
                    seen.add(key)
                    regions.append({
                        "x": int(box.get("x", 0)),
                        "y": int(box.get("y", 0)),
                        "w": int(box.get("w", 0)),
                        "h": int(box.get("h", 0)),
                        "start_s": 0.0,
                        "end_s": duration,
                        "label": "logo",
                        "inpaint_type": "telea",
                        "polygons": [box.get("polygon")] if box.get("polygon") else [],
                    })

            return {
                "stable": True,
                "regions": regions,
                "band": {"y": top, "h": max(4, bottom - top), "center": (top + bottom) / 2.0},
                "observations": len(observations),
            }
        finally:
            for path in paths:
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    pass

    async def detect_segment_subtitles(
        self,
        *,
        video_path: str,
        segments: list[dict[str, Any]],
        y_tolerance: int | None = None,
        padding_x: int = 30,
        padding_y: int = 10,
        pad_start_s: float = 1.20,
        pad_end_s: float = 1.20,
        merge_gap_s: float = 6.00,
        base_box: dict[str, Any] | None = None,
        max_samples: int | None = None,
        fallback_bottom_strip: bool = False,
    ) -> list[dict[str, Any]]:
        """Sample frames at 0%, 30%, 75% per speech segment to extract exact subtitle envelopes.

        Calculates dynamic maximum width per segment while locking height and vertical Y
        position across segments. Bridges short gaps and applies temporal padding so
        hardcoded video subtitles are never briefly exposed during speech pauses.
        When segments are bridged across gaps, uses the maximum envelope across connected
        segments so long subtitles in the transition are completely covered.
        A base_box seeds the strip geometry; OCR still samples frames so a box
        measured over the whole video can follow a moving or two-line subtitle.
        """
        if not segments:
            return []
        get_stream_duration = getattr(self._ffmpeg, "get_video_stream_duration", None)
        duration = await (get_stream_duration(video_path) if get_stream_duration else self._ffmpeg.get_duration(video_path))
        if duration <= 0:
            return []
        width, height = await self._ffmpeg.get_dimensions(video_path)
        if width <= 0 or height <= 0:
            return []

        has_base = bool(
            base_box
            and int(base_box.get("w", base_box.get("width", 0))) > 0
            and int(base_box.get("h", base_box.get("height", 0))) > 0
        )
        seg_boxes: dict[int, list[dict[str, Any]]] = {idx: [] for idx, _ in enumerate(segments)}
        strip_x = strip_y = default_w = strip_h = 0
        if has_base:
            strip_x = int(base_box.get("x", 0))
            strip_y = int(base_box.get("y", 0))
            default_w = int(base_box.get("w", base_box.get("width", 0)))
            strip_h = int(base_box.get("h", base_box.get("height", 0)))

        # Sample segments even when base_box exists: a box measured over the
        # whole video cannot follow a subtitle that moves between scenes, grows
        # to two lines, or sits lower than the band. base_box is the starting
        # geometry, not a replacement for OCR.
        sample_tasks: list[tuple[int, float]] = []
        for idx, seg in enumerate(segments):
            s = float(seg.get("abs_start_ms", seg.get("start_ms", 0.0))) / 1000.0
            e = float(seg.get("abs_end_ms", seg.get("end_ms", 0.0))) / 1000.0
            if e <= s:
                continue
            dur = e - s
            if dur < 0.08:
                sample_tasks.append((idx, max(0.0, min(duration, s + dur / 2.0))))
            else:
                t0 = max(0.0, min(duration, s))
                t1 = max(0.0, min(duration, s + 0.30 * dur))
                t2 = max(0.0, min(duration, s + 0.75 * dur))
                sample_tasks.extend([(idx, t0), (idx, t1), (idx, t2)])

        if not sample_tasks:
            return []

        sampled_seg_indices: set[int] = {seg_idx for seg_idx, _ in sample_tasks}
        if max_samples is not None and len(sample_tasks) > max_samples:
            # Allocate one sample per segment first (longest segments win when the
            # budget is smaller than the segment count), then spend leftover
            # budget on additional sample points. Global equidistant resampling
            # used to cover only ~5 of 80-121 segments and missed transitions.
            buckets: dict[int, list[int]] = {}
            for pos, (idx, _time) in enumerate(sample_tasks):
                buckets.setdefault(idx, []).append(pos)
            def _span(idx: int) -> float:
                seg = segments[idx]
                return max(
                    0.0,
                    float(seg.get("abs_end_ms", seg.get("end_ms", 0.0)))
                    - float(seg.get("abs_start_ms", seg.get("start_ms", 0.0))),
                )
            ordered = sorted(buckets, key=lambda idx: (-_span(idx), idx))
            selected = [buckets[idx][0] for idx in ordered]
            if len(selected) > max_samples:
                selected = selected[:max_samples]
            else:
                for idx in ordered:
                    for pos in buckets[idx][1:]:
                        if len(selected) >= max_samples:
                            break
                        selected.append(pos)
                    if len(selected) >= max_samples:
                        break
            sample_tasks = [sample_tasks[pos] for pos in sorted(set(selected))]
            sampled_seg_indices = {seg_idx for seg_idx, _ in sample_tasks}

        ocr_available = self._get_ocr() is not None
        frames_extracted = 0
        for seg_idx, t in sample_tasks:
            paths = await self._extract_frames(video_path, [t])
            if not paths:
                continue
            frames_extracted += 1
            try:
                boxes = await asyncio.to_thread(
                    self._detect_text_boxes, str(paths[0]), width=width, height=height
                )
                # Only keep boxes in subtitle region (bottom 45% of frame)
                # Must be dialogue subtitles (horizontally centered, not corner watermarks/tags)
                sub_boxes = [
                    b for b in boxes
                    if float(b.get("score", 1.0)) >= 0.5
                    and (b["y"] + b["h"] / 2.0) >= height * self._subtitle_min_y_ratio
                    and b["w"] >= width * self._min_width_ratio
                    and (abs((b["x"] + b["w"] / 2.0) - width / 2.0) <= width * 0.28 or b["w"] >= width * 0.35)
                ]
                seg_boxes[seg_idx].extend(sub_boxes)
            finally:
                paths[0].unlink(missing_ok=True)

        all_sub = [b for b_list in seg_boxes.values() for b in b_list]
        used_fallback = False

        # A single stray OCR box (a plaque, a sign, or scene text) must not drag
        # the whole subtitle band away from the base box detected over the video.
        # Sampling is sparse (``max_samples=16`` across a whole chunk), so one
        # outlier can otherwise move every subtitle in the chunk and leave the
        # real burned-in line un-erased. Cluster observations by vertical centre
        # and prefer the dominant cluster; ties go to the base band.
        geometry_sub = all_sub
        if has_base and all_sub:
            base_center = strip_y + strip_h / 2.0
            tol = max(24.0, min(strip_h * 1.5, height * 0.08))
            centers = sorted(b["y"] + b["h"] / 2.0 for b in all_sub)
            seed = centers[len(centers) // 2]
            near_seed = [
                b for b in all_sub
                if abs((b["y"] + b["h"] / 2.0) - seed) <= tol
            ]
            near_base = [
                b for b in all_sub
                if abs((b["y"] + b["h"] / 2.0) - base_center) <= tol
            ]
            geometry_sub = near_base if len(near_base) >= len(near_seed) else near_seed
            if len(geometry_sub) < 2:
                # One frame is not enough evidence to abandon the base band.
                logger.info(
                    "watermark vision: ignoring %d isolated subtitle box(es) "
                    "far from base band y=%d..%d",
                    len(all_sub), strip_y, strip_y + strip_h,
                )
                geometry_sub = []

        if geometry_sub:
            obs_y = min(b["y"] for b in geometry_sub)
            obs_bottom = max(b["y"] + b["h"] for b in geometry_sub)
            obs_h = max(b["h"] for b in geometry_sub)
            widths = sorted(b["w"] for b in geometry_sub)
            obs_w = widths[-1]
            max_strip_h = int(height * 0.35)
            obs_left = min(b["x"] for b in geometry_sub)
            obs_right = max(b["x"] + b["w"] for b in geometry_sub)
            if has_base:
                if obs_y > strip_y + max(24, int(strip_h * 0.5)):
                    # Observed consensus is clearly below the whole-video band:
                    # move the strip instead of stretching the stale band upward.
                    strip_y = max(0, obs_y - padding_y)
                    strip_h = obs_bottom - strip_y + padding_y
                else:
                    strip_y = max(0, min(strip_y, obs_y - padding_y))
                    strip_h = max(strip_h, obs_bottom - strip_y + padding_y)
                strip_x = max(0, min(strip_x, obs_left - padding_x))
                default_w = max(default_w, obs_right + padding_x - strip_x)
                default_w = min(default_w, width - strip_x)
            else:
                strip_y = max(0, obs_y - padding_y)
                strip_h = max(4, obs_bottom - strip_y + padding_y)
                strip_x = max(0, obs_left - padding_x)
                default_w = min(width - strip_x, max(4, obs_right + padding_x - strip_x))
            strip_y -= strip_y % 2
            strip_h = min(height - strip_y, min(max_strip_h, strip_h))
            strip_h = max(4, strip_h - (strip_h % 2))
            default_w = max(4, min(width, default_w))
        else:
            # A blind bottom strip is only safe when OCR could not run at all.
            # If OCR ran and found no text, there is nothing to erase; emitting
            # a region would inpaint clean scene content.
            if has_base:
                pass
            elif not fallback_bottom_strip or (ocr_available and frames_extracted > 0):
                return []
            else:
                used_fallback = True
                strip_h = max(24, int(height * 0.12))
                strip_h -= strip_h % 2
                strip_y = max(0, height - strip_h - int(height * 0.03))
                strip_y -= strip_y % 2
                default_w = int(round(width * 0.86))
                if default_w % 2 != 0:
                    default_w += 1
                strip_x = (width - default_w) // 2
                strip_x -= strip_x % 2

        # 3. Calculate max width envelope per segment
        seg_envelopes: list[tuple[int, int]] = []
        for idx in range(len(segments)):
            b_list = seg_boxes.get(idx, [])
            if b_list:
                min_x = min(b["x"] for b in b_list)
                max_x = max(b["x"] + b["w"] for b in b_list)
                x0 = max(0, min_x - padding_x)
                x1 = min(width, max_x + padding_x)
                w = max(4, x1 - x0)
            else:
                target_w = max(4, default_w + padding_x * 2)
                target_w = min(width, target_w)
                if has_base:
                    x0 = max(0, min(strip_x - padding_x, width - target_w))
                else:
                    x0 = max(0, (width - target_w) // 2)
                w = target_w
            x0 -= x0 % 2
            w = max(4, min(width - x0, w - (w % 2)))
            seg_envelopes.append((int(x0), int(w)))

        # 4. Temporal alignment:
        # Lead-in / lead-out padding + bridge gaps <= merge_gap_s.
        n = len(segments)
        time_spans: list[tuple[float, float]] = []
        for idx, seg in enumerate(segments):
            s = float(seg.get("abs_start_ms", seg.get("start_ms", 0.0))) / 1000.0
            e = float(seg.get("abs_end_ms", seg.get("end_ms", 0.0))) / 1000.0
            time_spans.append((max(0.0, min(duration, s)), max(0.0, min(duration, e))))

        adjusted_spans: list[list[float]] = []
        for idx in range(n):
            s, e = time_spans[idx]
            if idx == 0:
                s_adj = max(0.0, s - pad_start_s)
            else:
                prev_e = time_spans[idx - 1][1]
                gap = s - prev_e
                if 0.0 <= gap <= merge_gap_s:
                    mid_t = max(0.0, min(duration, (prev_e + s) / 2.0))
                    s_adj = mid_t
                    if adjusted_spans:
                        adjusted_spans[-1][1] = mid_t
                elif gap < 0.0:
                    mid_t = max(0.0, min(duration, (prev_e + s) / 2.0))
                    s_adj = mid_t
                    if adjusted_spans:
                        adjusted_spans[-1][1] = min(adjusted_spans[-1][1], mid_t)
                else:
                    s_adj = max(0.0, s - pad_start_s)
                    if adjusted_spans and adjusted_spans[-1][1] > s_adj:
                        b = (adjusted_spans[-1][1] + s_adj) / 2.0
                        adjusted_spans[-1][1], s_adj = b, b

            e_adj = max(s_adj + 0.01, min(duration, e + pad_end_s))
            adjusted_spans.append([s_adj, e_adj])

        # 5. Build final per-segment blur regions
        per_segment_regions: list[dict[str, Any]] = []
        for idx in range(n):
            s_adj, e_adj = adjusted_spans[idx]
            if e_adj <= s_adj:
                continue
            b_list = seg_boxes.get(idx, [])
            was_sampled = idx in sampled_seg_indices
            # When subtitles are detected in the video (all_sub is non-empty) or base_box exists,
            # unsampled segments (e.g. 108 of 124 when max_samples=16) must receive the detected
            # strip envelope so that hardcoded dialogue subtitles are not left exposed.
            # Only skip when explicitly sampled with 0 text, or when the video carries no subtitles at all.
            if was_sampled and not b_list and not has_base and not used_fallback:
                continue
            if not was_sampled and not all_sub and not has_base and not used_fallback:
                continue
            x0, w = seg_envelopes[idx]
            region_dict: dict[str, Any] = {
                "segment_index": idx,
                "start_s": round(s_adj, 3),
                "end_s": round(e_adj, 3),
                "x": int(x0),
                "y": int(strip_y),
                "w": int(w),
                "h": int(strip_h),
                "sigma": _DEFAULT_SIGMA,
                "label": "subtitle",
                "inpaint_type": "telea",
            }
            # Collect polygons for tight inpaint masks. The whole-video
            # base_box polygons belong to different subtitle lines, so reusing
            # them for every segment would mask the wrong pixels.
            seg_polys = [b["polygon"] for b in b_list if b.get("polygon")]
            if seg_polys:
                region_dict["polygons"] = seg_polys
            per_segment_regions.append(region_dict)

        logger.info(
            "watermark_vision: segment subtitle probe sampled=%d/%d polygons=%d "
            "strip=(%d,%d,%d,%d)",
            len(sampled_seg_indices), len(segments),
            sum(1 for r in per_segment_regions if r.get("polygons")),
            strip_x, strip_y, default_w, strip_h,
        )
        return per_segment_regions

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
            total_boxes = sum(len(boxes) for boxes in per_frame)
            if total_boxes == 0:
                logger.warning(
                    "watermark vision: OCR found 0 text boxes in %d/%d sampled frames of %s — "
                    "no region will be erased",
                    len(frame_paths), len(timestamps), video_path,
                )
            else:
                logger.info(
                    "watermark vision: OCR found %d boxes across %d frames of %s",
                    total_boxes, len(frame_paths), video_path,
                )
            voted = self._merge_overlapping_regions(self._vote_regions(per_frame, width, height))
            return await self._refine_regions_with_ai(voted, width, height)
        finally:
            for path in frame_paths:
                path.unlink(missing_ok=True)

    @staticmethod
    def select_longest_segment_midpoints(
        segments: list[dict[str, Any]],
        *,
        sample_count: int = 8,
        min_gap_s: float = 2.0,
    ) -> list[float]:
        """Chọn mốc giữa (giây) của 5-10 segment STT có text dài nhất để chụp frame quét dải sub."""
        candidates: list[tuple[int, float, float]] = []
        for seg in segments:
            if not isinstance(seg, dict):
                continue
            text = str(seg.get("text") or "").strip()
            if not text:
                continue
            raw_start = seg.get("abs_start_ms") if seg.get("abs_start_ms") is not None else seg.get("start_ms")
            raw_end = seg.get("abs_end_ms") if seg.get("abs_end_ms") is not None else seg.get("end_ms")
            try:
                start_ms = float(raw_start)
                end_ms = float(raw_end)
            except (TypeError, ValueError):
                continue
            dur_ms = end_ms - start_ms
            if dur_ms < 400:
                continue
            mid_s = round((start_ms + end_ms) / 2000.0, 2)
            if mid_s <= 0:
                continue
            candidates.append((len(text), dur_ms, mid_s))

        if not candidates:
            return []

        # Ưu tiên câu dài nhất, phá hòa bằng thời lượng dài hơn.
        candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
        chosen: list[float] = []
        for _, _, mid_s in candidates:
            if len(chosen) >= sample_count:
                break
            if all(abs(mid_s - existing) >= min_gap_s for existing in chosen):
                chosen.append(mid_s)

        if len(chosen) < sample_count:
            for _, _, mid_s in candidates:
                if len(chosen) >= sample_count:
                    break
                if mid_s not in chosen:
                    chosen.append(mid_s)

        return sorted(chosen)

    async def detect_global_subtitle_box_from_segments(
        self,
        *,
        video_path: str,
        segments: list[dict[str, Any]],
        sample_count: int = 8,
    ) -> dict[str, Any] | None:
        """Chụp frame ở giữa 5-10 segment dài nhất sau STT, quét OCR và gộp ra 1 hộp sub dài nhất toàn video."""
        if not video_path or not Path(video_path).exists():
            return None
        timestamps = self.select_longest_segment_midpoints(segments, sample_count=sample_count)
        if not timestamps:
            return None

        width, height = await self._ffmpeg.get_dimensions(video_path)
        if width <= 0 or height <= 0:
            return None

        frames = await self._extract_frames(video_path, timestamps)
        if not frames:
            return None

        try:
            per_frame_boxes: list[tuple[int, dict[str, Any]]] = []
            min_y_sub = int(height * 0.50)
            max_h_sub = int(height * 0.35)
            for f_idx, frame_path in enumerate(frames):
                boxes = self._detect_text_boxes(str(frame_path), width=width, height=height)
                for b in boxes:
                    bx = int(b.get("x", 0))
                    by = int(b.get("y", 0))
                    bw = int(b.get("w", 0))
                    bh = int(b.get("h", 0))
                    cy = by + bh / 2.0
                    if bw < 12 or bh < 8 or bh > max_h_sub or cy < min_y_sub:
                        continue
                    per_frame_boxes.append((f_idx, {"x1": bx, "y1": by, "x2": bx + bw, "y2": by + bh, "cy": cy}))
        finally:
            for fp in frames:
                fp.unlink(missing_ok=True)

        if not per_frame_boxes:
            return None

        # Gom cụm theo trục Y để chọn dải phụ đề xuất hiện ổn định nhất (loại chữ poster/bảng hiệu xuất hiện 1 frame).
        y_tol = max(24, int(height * 0.08))
        clusters: list[dict[str, Any]] = []
        for f_idx, box in per_frame_boxes:
            placed = False
            for cl in clusters:
                if abs(box["cy"] - cl["avg_cy"]) <= y_tol:
                    cl["boxes"].append(box)
                    cl["frames"].add(f_idx)
                    cl["avg_cy"] = sum(item["cy"] for item in cl["boxes"]) / len(cl["boxes"])
                    placed = True
                    break
            if not placed:
                clusters.append({"boxes": [box], "frames": {f_idx}, "avg_cy": box["cy"]})

        min_hits = 2 if len(frames) >= 2 else 1
        valid_clusters = [c for c in clusters if len(c["frames"]) >= min_hits]
        if not valid_clusters:
            return None

        # Chọn cụm có số frame xuất hiện cao nhất; phá hòa bằng chiều ngang bao lớn nhất.
        best = max(
            valid_clusters,
            key=lambda c: (
                len(c["frames"]),
                max(b["x2"] for b in c["boxes"]) - min(b["x1"] for b in c["boxes"]),
            ),
        )
        pad_x = max(12, int(width * 0.015))
        pad_y = max(8, int(height * 0.012))
        x0 = max(0, min(b["x1"] for b in best["boxes"]) - pad_x)
        y0 = max(0, min(b["y1"] for b in best["boxes"]) - pad_y)
        x1 = min(width, max(b["x2"] for b in best["boxes"]) + pad_x)
        y1 = min(height, max(b["y2"] for b in best["boxes"]) + pad_y)
        if (x1 - x0) < 16 or (y1 - y0) < 12:
            return None

        logger.info(
            "watermark vision: global longest-segment subtitle box detected (%d/%d frames) -> x=%d y=%d w=%d h=%d",
            len(best["frames"]), len(frames), x0, y0, x1 - x0, y1 - y0,
        )
        return {
            "x": x0,
            "y": y0,
            "w": x1 - x0,
            "h": y1 - y0,
            "sigma": 12,
            "label": "subtitle",
            "inpaint_type": "boxblur",
        }

    def _sample_timestamps(self, duration: float, count: int | None = None) -> list[float]:
        n = count or self._sample_count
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

    def _detect_text_boxes(self, frame_path: str, width: int | None = None, height: int | None = None) -> list[dict[str, Any]]:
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
            x0 = int(min(xs))
            x1 = int(max(xs))
            y0 = int(min(ys))
            y1 = int(max(ys))
            if width is not None:
                x0 = max(0, min(x0, width - 1))
                x1 = max(0, min(x1, width))
            if height is not None:
                y0 = max(0, min(y0, height - 1))
                y1 = max(0, min(y1, height))
            if x1 > x0 and y1 > y0:
                box_dict: dict[str, Any] = {
                    "x": x0,
                    "y": y0,
                    "w": x1 - x0,
                    "h": y1 - y0,
                    "score": score,
                    "text": str(text),
                }
                # ponytail: save exact 4-point polygon for tight inpaint masks
                if points and isinstance(points, (list, tuple)) and len(points) >= 4:
                    try:
                        box_dict["polygon"] = [[int(round(p[0])), int(round(p[1]))] for p in points]
                    except (TypeError, ValueError, IndexError):
                        pass
                boxes.append(box_dict)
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
        min_width = max(2, int(width * self._min_width_ratio))

        clusters: list[dict[str, Any]] = []
        for frame_index, detections in enumerate(per_frame):
            for box in detections:
                if box["score"] < self._min_score or box["w"] < min_width:
                    continue
                # Spatial Guard: Ignore standalone small boxes placed directly in the middle of frame
                # unless they are wide subtitles near bottom (y_center >= 0.55) or logos at edges (y_center <= 0.22 or >= 0.80)
                y_center = box["y"] + box["h"] / 2.0
                if 0.25 * height < y_center < 0.55 * height and box["w"] < width * 0.70:
                    continue

                matched_cluster = None
                for cluster in clusters:
                    if self._boxes_match(cluster["bbox"], box, width, height):
                        matched_cluster = cluster
                        break

                if matched_cluster is None:
                    matched_cluster = {
                        "bbox": dict(box),
                        "frames": set(),
                        "boxes": [],
                    }
                    clusters.append(matched_cluster)

                matched_cluster["boxes"].append(box)
                matched_cluster["frames"].add(frame_index)
                # Update rolling bounding box (union)
                b = matched_cluster["bbox"]
                x0 = min(b["x"], box["x"])
                y0 = min(b["y"], box["y"])
                x1 = max(b["x"] + b["w"], box["x"] + box["w"])
                y1 = max(b["y"] + b["h"], box["y"] + box["h"])
                matched_cluster["bbox"] = {"x": x0, "y": y0, "w": x1 - x0, "h": y1 - y0}

        min_votes = max(2, math.ceil(frame_count * self._min_vote_ratio))
        regions: list[dict[str, Any]] = []
        for cluster in clusters:
            votes = len(cluster["frames"])
            if votes < min_votes:
                continue
            region = self._cluster_to_region(cluster, votes, width, height)
            if region is not None:
                regions.append(region)

        return self._filter_target_regions(regions, width, height)[: self._max_regions]

    @staticmethod
    def _boxes_match(b1: dict[str, Any], b2: dict[str, Any], width: int, height: int) -> bool:
        """2D matching between two boxes using IoU and spatial proximity."""
        x1_0, y1_0, w1, h1 = b1["x"], b1["y"], b1["w"], b1["h"]
        x2_0, y2_0, w2, h2 = b2["x"], b2["y"], b2["w"], b2["h"]
        x1_1, y1_1 = x1_0 + w1, y1_0 + h1
        x2_1, y2_1 = x2_0 + w2, y2_0 + h2

        # Intersection
        inter_x0 = max(x1_0, x2_0)
        inter_y0 = max(y1_0, y2_0)
        inter_x1 = min(x1_1, x2_1)
        inter_y1 = min(y1_1, y2_1)

        inter_w = max(0, inter_x1 - inter_x0)
        inter_h = max(0, inter_y1 - inter_y0)
        inter_area = inter_w * inter_h

        if inter_area > 0:
            union_area = (w1 * h1) + (w2 * h2) - inter_area
            iou = inter_area / max(1.0, union_area)
            if iou >= 0.25:
                return True

        # Check proximity if boxes are in the same vertical and horizontal band
        tol_y = max(8, int(height * 0.04))
        tol_x = max(10, int(width * 0.05))
        y_center1 = y1_0 + h1 / 2.0
        y_center2 = y2_0 + h2 / 2.0
        x_center1 = x1_0 + w1 / 2.0
        x_center2 = x2_0 + w2 / 2.0

        return abs(y_center1 - y_center2) <= tol_y and abs(x_center1 - x_center2) <= tol_x

    def _cluster_to_region(
        self, cluster: dict[str, Any], votes: int, width: int, height: int
    ) -> dict[str, Any] | None:
        boxes = cluster["boxes"]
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
        # Subtitles may be two or three lines; 16% of a 1080p frame (~173px)
        # already clips a tall CJK stack. Logos keep the tighter cap because a
        # tall logo box is usually a false positive spanning half the scene.
        max_allowed_h = int(height * (0.25 if is_subtitle else 0.16))
        if h > max_allowed_h:
            y_mid = y0 + h / 2.0
            h = max_allowed_h
            y0 = max(0, int(round(y_mid - h / 2.0)))
            y1 = y0 + h

        if is_subtitle:
            target_w = min(width, max(w, int(width * self._subtitle_width_ratio)))
            x0 = int(round((width - target_w) / 2.0))
            x0 = max(0, min(x0, width - target_w))
            w = target_w
            label = "subtitle"
        else:
            label = "logo"

        texts = [str(b.get("text", "")).strip() for b in boxes if b.get("text")]
        sample_text = max(texts, key=len) if texts else ""

        return {
            "x": x0,
            "y": y0,
            "w": w,
            "h": h,
            "sigma": _DEFAULT_SIGMA,
            "label": label,
            "text": sample_text,
            "_votes": votes,
        }

    def _filter_target_regions(
        self, regions: list[dict[str, Any]], width: int, height: int
    ) -> list[dict[str, Any]]:
        """Lọc các dải phụ đề và logo/watermark/text cố định có số vote cao."""
        subtitles: list[dict[str, Any]] = []
        logos: list[dict[str, Any]] = []

        for region in regions:
            x = int(region.get("x", 0))
            y = int(region.get("y", 0))
            w = int(region.get("w", 0))
            h = int(region.get("h", 0))
            votes = int(region.get("_votes", 0))
            label = str(region.get("label") or "")
            y_center = y + h / 2.0

            if label == "subtitle":
                if y_center >= height * self._subtitle_min_y_ratio and w >= width * self._subtitle_min_width_ratio:
                    subtitles.append(region)
                continue

            # Spatial Guard for logo/watermark:
            # Watermarks must be placed near border (top <= 25% or bottom >= 80%),
            # or be ad_text. Middle regions (0.25 < y_center < 0.80) are dropped.
            if not (y_center <= height * 0.25 or y_center >= height * 0.80):
                continue

            # Giữ lại các vùng logo / watermark / text cố định có kích thước phù hợp
            if w <= width * 0.75 and h <= height * 0.25:
                logos.append(region)

        selected: list[dict[str, Any]] = []
        if subtitles:
            # Ưu tiên dải subtitle nằm sát đáy màn hình nhất, rồi giữ thêm các
            # dải liền kề (phụ đề song ngữ / 2 dòng tách thành cluster riêng).
            subtitles.sort(
                key=lambda item: (
                    int(item.get("y", 0)) + int(item.get("h", 0)) / 2.0,
                    int(item.get("_votes", 0)),
                ),
                reverse=True,
            )
            selected.append(subtitles[0])
            for candidate in subtitles[1:]:
                if len(selected) >= 3:
                    break
                last = selected[-1]
                last_top = int(last.get("y", 0))
                cand_bottom = int(candidate.get("y", 0)) + int(candidate.get("h", 0))
                if last_top - cand_bottom <= height * 0.08:
                    selected.append(candidate)
                else:
                    break

        # Sắp xếp các logo/watermark theo số lần xuất hiện (votes) và diện tích
        logos.sort(
            key=lambda item: (
                int(item.get("_votes", 0)),
                int(item.get("w", 0)) * int(item.get("h", 0)),
            ),
            reverse=True,
        )
        remaining_slots = max(0, self._max_regions - len(selected))
        selected.extend(logos[:remaining_slots])

        selected.sort(key=lambda item: (item.get("_votes", 0), item.get("w", 0)), reverse=True)
        return self._merge_overlapping_regions(selected)

    @staticmethod
    def _merge_overlapping_regions(regions: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Union same-label regions that are duplicates or nested.

        Greedy clustering can emit the same watermark twice (rolling bbox and
        first-match order), which wastes max_regions slots and blurs twice.
        """
        merged: list[dict[str, Any]] = []
        for region in regions:
            target = None
            rx, ry = int(region.get("x", 0)), int(region.get("y", 0))
            rw, rh = int(region.get("w", 0)), int(region.get("h", 0))
            r_area = max(1, rw * rh)
            for existing in merged:
                if str(existing.get("label", "")) != str(region.get("label", "")):
                    continue
                ex, ey = int(existing.get("x", 0)), int(existing.get("y", 0))
                ew, eh = int(existing.get("w", 0)), int(existing.get("h", 0))
                inter_w = max(0, min(rx + rw, ex + ew) - max(rx, ex))
                inter_h = max(0, min(ry + rh, ey + eh) - max(ry, ey))
                inter = inter_w * inter_h
                if inter <= 0:
                    continue
                union = r_area + max(1, ew * eh) - inter
                iou = inter / max(1.0, float(union))
                containment = inter / float(min(r_area, max(1, ew * eh)))
                if iou >= 0.30 or containment >= 0.80:
                    target = existing
                    break
            if target is None:
                merged.append(dict(region))
                continue
            x0 = min(rx, int(target.get("x", 0)))
            y0 = min(ry, int(target.get("y", 0)))
            x1 = max(rx + rw, int(target.get("x", 0)) + int(target.get("w", 0)))
            y1 = max(ry + rh, int(target.get("y", 0)) + int(target.get("h", 0)))
            target["x"], target["y"] = x0, y0
            target["w"], target["h"] = x1 - x0, y1 - y0
            target["_votes"] = max(int(target.get("_votes", 0)), int(region.get("_votes", 0)))
        return merged

    async def _refine_regions_with_ai(
        self, regions: list[dict[str, Any]], width: int, height: int
    ) -> list[dict[str, Any]]:
        """Dùng Shared Tier AI (OpenAI/Gemini, KHÔNG dùng Ollama) để phân loại
        thông minh các vùng text/watermark đã bắt được toạ độ pixel bởi OCR.
        """
        if not regions:
            return []

        # Kiểm tra xem có region nào có text cần AI hỗ trợ phân loại không
        has_text = any(bool(str(r.get("text", "")).strip()) for r in regions)
        if not has_text:
            for item in regions:
                item.pop("_votes", None)
            return regions

        try:
            from sever.config.dynamic import get_shared_tier_configs
            tiers = await get_shared_tier_configs()
        except Exception as exc:
            logger.debug("watermark vision: failed to fetch shared tiers: %s", exc)
            for item in regions:
                item.pop("_votes", None)
            return regions

        # Lọc các tier khả dụng, TUYỆT ĐỐI KHÔNG dùng Ollama theo yêu cầu
        valid_tiers = [
            t for t in (tiers or [])
            if isinstance(t, dict)
            and t.get("enabled", True) is not False
            and str(t.get("provider", "")).strip().lower() != "ollama"
            and (t.get("base_url") or t.get("baseUrl"))
        ]

        if not valid_tiers:
            for item in regions:
                item.pop("_votes", None)
            return regions

        candidates = []
        for idx, r in enumerate(regions):
            y_mid = r["y"] + r["h"] / 2.0
            x_mid = r["x"] + r["w"] / 2.0
            if y_mid >= height * 0.55:
                pos = "nửa dưới màn hình (vị trí phụ đề)"
            elif y_mid <= height * 0.25:
                if x_mid <= width * 0.35:
                    pos = "góc trên bên trái (vị trí logo/watermark)"
                elif x_mid >= width * 0.65:
                    pos = "góc trên bên phải (vị trí logo/watermark)"
                else:
                    pos = "phía trên ở giữa (vị trí tiêu đề/watermark)"
            else:
                pos = "ở giữa khung hình"

            candidates.append({
                "id": idx,
                "text": str(r.get("text", "")),
                "position": pos,
                "current_label": str(r.get("label", "unknown")),
            })

        import json
        prompt = (
            f"Dưới đây là danh sách các vùng văn bản xuất hiện cố định trong video (kích thước {width}x{height}):\n"
            f"{json.dumps(candidates, ensure_ascii=False, indent=2)}\n\n"
            "Hãy phân loại từng vùng (theo id) thành 1 trong 4 loại:\n"
            "- \"subtitle\": Phụ đề lời thoại hoặc thuyết minh phim ở nửa dưới màn hình.\n"
            "- \"watermark_logo\": Logo đài/kênh, watermark, tài khoản mạng xã hội (@..., TikTok ID, Tên kênh...).\n"
            "- \"ad_text\": Chữ quảng cáo, text mời gọi, Zalo, Telegram, chữ giới thiệu thừa đè lên video cần xoá bỏ.\n"
            "- \"scene_text\": Chữ tự nhiên trong bối cảnh phim (biển hiệu, chữ trên áo nhân vật, sách báo) KHÔNG ĐƯỢC XOÁ.\n\n"
            "Trả về DUY NHẤT một JSON array dạng:\n"
            "[{\"id\": 0, \"category\": \"subtitle\" | \"watermark_logo\" | \"ad_text\" | \"scene_text\"}]\n"
            "Chỉ trả về JSON thuần túy, không có markdown fences hay giải thích."
        )

        classification_map: dict[int, str] = {}
        for tier in valid_tiers[:3]:
            try:
                base_url = str(tier.get("base_url") or tier.get("baseUrl")).rstrip("/")
                if not base_url.endswith("/chat/completions"):
                    endpoint = f"{base_url}/chat/completions"
                else:
                    endpoint = base_url

                model = str(tier.get("model") or "gpt-3.5-turbo")
                api_key = str(tier.get("api_key") or tier.get("apiKey") or "sk-empty")
                headers = {"Authorization": f"Bearer {api_key}"}

                payload = {
                    "model": model,
                    "stream": False,
                    "messages": [{"role": "user", "content": prompt}],
                    "temperature": 0.1,
                }

                import aiohttp
                async with aiohttp.ClientSession() as session:
                    async with session.post(endpoint, json=payload, headers=headers, timeout=10) as resp:
                        if resp.status != 200:
                            continue
                        data = await resp.json()
                        content = data["choices"][0]["message"]["content"].strip()
                        if content.startswith("```json"):
                            content = content[7:]
                        if content.startswith("```"):
                            content = content[3:]
                        if content.endswith("```"):
                            content = content[:-3]
                        parsed = json.loads(content.strip())
                        if isinstance(parsed, list):
                            for item in parsed:
                                if isinstance(item, dict) and "id" in item and "category" in item:
                                    classification_map[int(item["id"])] = str(item["category"]).lower()
                            if classification_map:
                                break
            except Exception as exc:
                logger.debug("watermark vision: tier %s classify failed: %s", tier.get("provider_name"), exc)
                continue

        refined: list[dict[str, Any]] = []
        for idx, r in enumerate(regions):
            r.pop("_votes", None)
            cat = classification_map.get(idx)
            if cat == "scene_text":
                logger.info(
                    "watermark vision: AI identified region %d ('%s') as scene text — keeping untouched",
                    idx,
                    r.get("text"),
                )
                continue
            elif cat == "subtitle":
                r["label"] = "subtitle"
                # Chỉ mở rộng/căn giữa khi vùng thật sự nằm ở nửa dưới khung;
                # AI đôi khi gán logo ở đỉnh thành subtitle, và snap 0.70w sẽ
                # biến nó thành dải xoá ngang gần đỉnh.
                if r["y"] + r["h"] / 2.0 >= height * self._subtitle_min_y_ratio:
                    target_w = min(width, max(r["w"], int(width * self._subtitle_width_ratio)))
                    r["x"] = max(0, min(int(round((width - target_w) / 2.0)), width - target_w))
                    r["w"] = target_w
            elif cat in ("watermark_logo", "ad_text"):
                r["label"] = "logo"
            refined.append(r)

        return refined
