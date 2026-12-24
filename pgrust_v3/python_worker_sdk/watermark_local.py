"""Local OpenCV watermark / burned-in subtitle / static-slideshow detector."""
from __future__ import annotations

from pathlib import Path
from typing import Any


def detect_watermark_and_motion(
    video_path: str | Path,
    *,
    sample_count: int = 12,
    motion_threshold: float = 0.004,
) -> dict[str, Any]:
    """Samples frames across a video to detect static-slideshow vs motion and bottom subtitle band."""
    import cv2
    import numpy as np

    cap = cv2.VideoCapture(str(video_path))
    if not cap.isOpened():
        raise ValueError(f"cannot open video: {video_path}")
    try:
        total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
        width = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH) or 0)
        height = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT) or 0)
        if total_frames <= 0 or width <= 0 or height <= 0:
            raise ValueError("video contains no readable frames")

        count = max(2, min(sample_count, total_frames))
        indices = [int(i * (total_frames - 1) / (count - 1)) for i in range(count)]
        grays = []
        for idx in indices:
            cap.set(cv2.CAP_PROP_POS_FRAMES, idx)
            ok, frame = cap.read()
            if not ok or frame is None:
                continue
            small = cv2.resize(cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY), (160, 90))
            grays.append(small.astype(np.float32) / 255.0)
        if len(grays) < 2:
            return {
                "width": width,
                "height": height,
                "is_slideshow": False,
                "mean_motion": 1.0,
                "regions": [],
            }

        diffs = [float(np.mean(np.abs(grays[i] - grays[i - 1]))) for i in range(1, len(grays))]
        mean_motion = sum(diffs) / len(diffs)
        is_slideshow = mean_motion < motion_threshold

        # Estimate persistent bright/high-gradient band in lower 28% (burned-in subtitle heuristic).
        cap.set(cv2.CAP_PROP_POS_FRAMES, indices[len(indices) // 2])
        ok, mid_frame = cap.read()
        regions = []
        if ok and mid_frame is not None:
            y0 = int(height * 0.72)
            band = cv2.cvtColor(mid_frame[y0:, :], cv2.COLOR_BGR2GRAY)
            edges = cv2.Sobel(band, cv2.CV_32F, 1, 0, ksize=3)
            energy = float(np.mean(np.abs(edges)))
            if energy > 18.0:
                regions.append({
                    "x": int(width * 0.08),
                    "y": y0,
                    "width": max(2, int(width * 0.84)),
                    "height": max(2, height - y0 - int(height * 0.04)),
                    "kind": "subtitle",
                })

        return {
            "width": width,
            "height": height,
            "is_slideshow": is_slideshow,
            "mean_motion": round(mean_motion, 6),
            "regions": regions,
        }
    finally:
        cap.release()
