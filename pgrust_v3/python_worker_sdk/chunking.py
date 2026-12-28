"""Shared millisecond contract with crates/domain/src/chunking.rs."""
import math

from .models import PermanentTaskError

DETECT = "ametadata=mode=delete,silencedetect=noise=-35dB:d=0.5,ametadata=mode=print:file=-"


def intervals(metadata, duration):
    start = None
    for line in metadata.splitlines():
        key, _, value = line.partition(b"=")
        if key not in (b"lavfi.silence_start", b"lavfi.silence_end"):
            continue
        try:
            seconds = float(value)
        except ValueError:
            continue
        if not math.isfinite(seconds):
            continue
        time = int(max(0, min(duration, seconds * 1000)) + 0.5)
        if key == b"lavfi.silence_start":
            start = time
        elif start is not None:
            yield start, time
            start = None
    if start is not None:
        yield start, duration


def automatic_boundaries(duration, metadata=b""):
    silence = list(intervals(metadata, duration))
    boundaries = [0]
    for i in range(1, 128):
        center = duration * i // 128 if duration > 300000 * 128 else i * 300000
        if center + 30000 > duration:
            break
        candidates = (max(lo + 200, min(center, hi - 200)) for lo, hi in silence if hi - lo >= 500)
        cut = min((t for t in candidates if abs(t - center) <= 30000 and t <= duration - 30000),
                  key=lambda t: (abs(t - center), t), default=center)
        boundaries.append(cut)
    return boundaries + [duration]


def timeline(payload, duration, count):
    if not 1 <= count <= 128:
        raise PermanentTaskError("invalid chunk count")
    if "boundaries_ms" not in payload:
        return [duration * i // count for i in range(count + 1)]
    plan = payload["boundaries_ms"]
    grid = automatic_boundaries(duration)
    if (not isinstance(plan, list) or len(plan) != count + 1 or len(plan) != len(grid)
            or any(type(t) is not int or abs(t - g) > 30000 for t, g in zip(plan, grid))
            or plan[0] != 0 or plan[-1] != duration or (count > 1 and duration - plan[-2] < 30000)
            or any(a >= b for a, b in zip(plan, plan[1:]))):
        raise PermanentTaskError("invalid chunk boundaries")
    return plan
