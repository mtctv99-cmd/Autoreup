"""Detect slideshow-style videos (static images + narration).

Samples many frames once, then:
- frame-diff heuristic on every sampled frame (cheap, catches frozen feeds);
- vision model on several 24-frame montages (6x4 tiles), one per timeline
  segment, because cut-heavy comic panels defeat frame-diff.

Vision votes decide only when they are confident and form a strict majority;
the heuristic always keeps its veto power for genuinely frozen video.
"""

from __future__ import annotations

import base64
import io
import json
import os
import statistics
import subprocess
import tempfile
import urllib.request
from pathlib import Path

DEFAULT_SAMPLES = int(os.environ.get("SEVER_STATIC_FRAME_SAMPLES", "72") or 72)
MONTAGE_SAMPLES = 24
MONTAGE_COLS = 6
FRAME_W, FRAME_H = 320, 180
STATIC_MEDIAN_DIFF = 1.5
STATIC_LOW_DIFF_FRACTION = 0.5
LOW_DIFF = 2.0
VISION_MIN_CONFIDENCE = 0.8

PROMPT = (
    "These are frames sampled evenly from one segment of a video, ordered "
    "left-to-right, top-to-bottom. Decide whether this segment is a STATIC-IMAGE "
    "SLIDESHOW (still illustrations/photos/comic panels; frames barely change or "
    "only cut between stills) or REAL MOTION footage (animation/film; characters "
    "and scenes visibly move continuously). Text, lettering or narration cards "
    "inside the frames are normal for both kinds and do NOT count as motion. "
    'Reply with compact JSON only: {"static": true|false, "confidence": 0.0-1.0, '
    '"reason": "<short>"}'
)


def _duration(path: str) -> float:
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration",
         "-of", "default=nw=1:nk=1", path],
        capture_output=True, text=True, timeout=60, check=True,
    ).stdout.strip()
    return float(out)


def _sample_images(path: str, samples: int):
    """Evenly sampled RGB frames as PIL images (single decode per timestamp)."""
    from PIL import Image

    duration = _duration(path)
    if duration <= 1:
        return []
    images = []
    for i in range(samples):
        t = duration * (0.02 + 0.96 * i / max(samples - 1, 1))
        raw = subprocess.run(
            ["ffmpeg", "-v", "error", "-ss", f"{t:.3f}", "-i", path,
             "-frames:v", "1", "-vf", f"scale={FRAME_W}:{FRAME_H}",
             "-f", "image2pipe", "-vcodec", "png", "-"],
            capture_output=True, timeout=60,
        ).stdout
        if raw:
            images.append(Image.open(io.BytesIO(raw)).convert("RGB"))
    return images


def _sheet(images, out_path: str) -> str:
    from PIL import Image

    rows = max(1, (len(images) + MONTAGE_COLS - 1) // MONTAGE_COLS)
    sheet = Image.new("RGB", (FRAME_W * MONTAGE_COLS, FRAME_H * rows), "black")
    for idx, img in enumerate(images):
        sheet.paste(img, ((idx % MONTAGE_COLS) * FRAME_W, (idx // MONTAGE_COLS) * FRAME_H))
    sheet.save(out_path, quality=85)
    return out_path


def make_montage(path: str, out_path: str, samples: int = MONTAGE_SAMPLES) -> str:
    return _sheet(_sample_images(path, samples), out_path)


def _vision_attempts() -> list[tuple[str, str, str]]:
    """(base_url, model, api_key) chain; override with SEVER_STATIC_VISION_ATTEMPTS."""
    raw = os.environ.get("SEVER_STATIC_VISION_ATTEMPTS", "").strip()
    if raw:
        attempts = []
        for part in raw.split(";"):
            bits = part.split("|")
            if len(bits) >= 2:
                attempts.append(
                    (bits[0], bits[1], bits[2] if len(bits) > 2 else "sk-empty")
                )
        return attempts
    return [
        (
            "http://localhost:20128/v1",
            "claude",
            os.environ.get("SEVER_STATIC_VISION_API_KEY", "sk-empty"),
        ),
        (
            "http://127.0.0.1:18080/v1",
            "gemma4-e4b",
            os.environ.get("SEVER_STATIC_VISION_HUB_KEY", ""),
        ),
    ]


def _ask_vision(montage_path: str) -> dict:
    b64 = base64.b64encode(Path(montage_path).read_bytes()).decode()
    errors = []
    for base_url, model, api_key in _vision_attempts():
        body = {
            "model": model,
            "temperature": 0,
            "max_tokens": 200,
            "messages": [{
                "role": "user",
                "content": [
                    {"type": "text", "text": PROMPT},
                    {
                        "type": "image_url",
                        "image_url": {"url": "data:image/jpeg;base64," + b64},
                    },
                ],
            }],
        }
        req = urllib.request.Request(
            base_url.rstrip("/") + "/chat/completions",
            data=json.dumps(body).encode(),
            headers={
                "Content-Type": "application/json",
                "Authorization": "Bearer " + api_key,
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                data = json.load(resp)
            content = str(data["choices"][0]["message"]["content"]).strip()
            start, end = content.find("{"), content.rfind("}")
            if start < 0 or end <= start:
                raise ValueError("no JSON in vision reply")
            parsed = json.loads(content[start:end + 1])
            return {
                "vision_static": bool(parsed.get("static")),
                "vision_confidence": float(parsed.get("confidence") or 0.0),
                "vision_reason": str(parsed.get("reason") or "")[:200],
                "vision_model": model,
            }
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{model}:{type(exc).__name__}")
    return {"vision_error": " | ".join(errors)}



def _sample_motion_windows(path: str, probes=(0.2, 0.5, 0.8),
                           frames: int = 8, step: float = 0.4) -> list[float]:
    """Median adjacent-frame diffs inside short temporal windows.

    Static-image videos show ~0 motion between frames inside a window even when
    they cut between panels. Tightly sampled animation/camera movement keeps a
    nonzero diff and must not be vetoed by a sparse montage's vision verdict.
    """
    from PIL import Image

    medians: list[float] = []
    duration = _duration(path)
    if duration <= 1:
        return medians
    for frac in probes:
        start = max(0.0, duration * frac)
        grays = []
        for k in range(frames):
            t = start + k * step
            if t >= duration:
                break
            raw = subprocess.run(
                ["ffmpeg", "-v", "error", "-ss", f"{t:.3f}", "-i", path,
                 "-frames:v", "1", "-vf", "scale=160:90",
                 "-f", "image2pipe", "-vcodec", "png", "-"],
                capture_output=True, timeout=60,
            ).stdout
            if raw:
                grays.append(Image.open(io.BytesIO(raw)).convert("L").tobytes())
        diffs = [
            sum(abs(x - y) for x, y in zip(a, b)) / len(a)
            for a, b in zip(grays, grays[1:])
        ]
        if diffs:
            medians.append(round(statistics.median(diffs), 3))
    return medians


def detect(path: str, samples: int | None = None, use_vision: bool = True) -> dict:
    total = samples or DEFAULT_SAMPLES
    result = {"path": str(path), "static": False, "reason": "", "samples": 0}
    if not Path(path).is_file():
        result["reason"] = "missing_file"
        return result

    try:
        images = _sample_images(path, total)
    except Exception as exc:  # noqa: BLE001
        result["reason"] = "probe_error:" + type(exc).__name__
        return result
    if len(images) < 3:
        result["reason"] = "too_few_frames"
        return result

    grays = [img.convert("L").tobytes() for img in images]
    diffs = []
    for a, b in zip(grays, grays[1:]):
        total_px = sum(abs(x - y) for x, y in zip(a, b))
        diffs.append(total_px / len(a))
    med = statistics.median(diffs)
    low_fraction = sum(1 for d in diffs if d < LOW_DIFF) / len(diffs)
    cuts = sum(1 for d in diffs if d > 12.0)

    # Local timeline analysis: image-story videos can open with a short real
    # motion intro and turn static afterwards, so judge windows, not the mean.
    window_size = max(4, len(grays) // 9)
    windows = [
        grays[i:i + window_size]
        for i in range(0, len(grays) - window_size + 1, window_size)
    ]
    static_windows = 0
    for window in windows:
        local = []
        for a, b in zip(window, window[1:]):
            local.append(sum(abs(x - y) for x, y in zip(a, b)) / len(a))
        if not local:
            continue
        if (
            statistics.median(local) <= STATIC_MEDIAN_DIFF
            and sum(1 for d in local if d < LOW_DIFF) / len(local) >= STATIC_LOW_DIFF_FRACTION
        ):
            static_windows += 1
    window_fraction = static_windows / len(windows) if windows else 0.0
    heuristic_static = (
        med <= STATIC_MEDIAN_DIFF and low_fraction >= STATIC_LOW_DIFF_FRACTION
    ) or window_fraction >= 0.6
    motion_windows: list[float] = []
    try:
        motion_windows = _sample_motion_windows(path)
    except Exception:
        motion_windows = []
    motion_detected = (
        len(motion_windows) >= 2
        and sum(1 for d in motion_windows if d > STATIC_MEDIAN_DIFF) > len(motion_windows) / 2
    )
    result.update({
        "samples": len(images),
        "median_diff": round(med, 3),
        "low_diff_fraction": round(low_fraction, 3),
        "hard_cuts": cuts,
        "static_windows": static_windows,
        "windows": len(windows),
        "static_window_fraction": round(window_fraction, 3),
        "heuristic_static": heuristic_static,
        "motion_window_diffs": motion_windows,
        "motion_detected": motion_detected,
    })

    if use_vision:
        groups = [
            images[i:i + MONTAGE_SAMPLES]
            for i in range(0, len(images), MONTAGE_SAMPLES)
        ]
        votes = []
        try:
            with tempfile.TemporaryDirectory() as tmp:
                for idx, group in enumerate(groups):
                    if len(group) < 6:
                        continue
                    sheet = _sheet(group, str(Path(tmp) / f"montage_{idx}.jpg"))
                    verdict = _ask_vision(sheet)
                    if verdict.get("vision_error"):
                        continue
                    verdict["segment"] = idx
                    votes.append(verdict)
        except Exception as exc:  # noqa: BLE001
            result["vision_error"] = "montage:" + type(exc).__name__
        result["vision_votes"] = [
            {
                "segment": v.get("segment"),
                "static": v.get("vision_static"),
                "confidence": v.get("vision_confidence"),
                "reason": v.get("vision_reason"),
                "model": v.get("vision_model"),
            }
            for v in votes
        ]
        confident = [
            v for v in votes
            if float(v.get("vision_confidence") or 0.0) >= VISION_MIN_CONFIDENCE
        ]
        static_votes = sum(1 for v in confident if v.get("vision_static"))
        result["vision_static_votes"] = static_votes
        result["vision_confident_votes"] = len(confident)
        if confident:
            result["vision_static"] = static_votes > len(confident) / 2
            result["vision_confidence"] = round(
                sum(float(v["vision_confidence"]) for v in confident) / len(confident), 3
            )
            result["vision_reason"] = " | ".join(
                str(v.get("vision_reason") or "") for v in confident
            )[:400]
            result["vision_model"] = confident[0].get("vision_model")
        elif votes:
            result["vision_static"] = None
            result["vision_reason"] = "vision confidence below threshold"

    if heuristic_static:
        result["static"] = True
        result["reason"] = "static_slideshow (heuristic)"
    elif result.get("vision_static") is True and motion_detected:
        result["static"] = False
        result["reason"] = "motion (temporal probe)"
    elif result.get("vision_static") is True:
        result["static"] = True
        result["reason"] = "static_slideshow (vision)"
    elif result.get("vision_static") is False:
        result["static"] = False
        result["reason"] = "motion (vision)"
    else:
        result["static"] = False
        result["reason"] = "motion"
    return result


if __name__ == "__main__":
    import sys

    for arg in sys.argv[1:]:
        print(json.dumps(detect(arg), ensure_ascii=False))
