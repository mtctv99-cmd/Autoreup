"""Bidirectional fade bridge for fixed-position white subtitles. CPU only.
Indices are relative to the passed video, plus caller-supplied start.
"""

from collections import deque
import cv2 as cv
import numpy as np

K13 = np.ones((13, 13), np.uint8)
K9 = np.ones((9, 9), np.uint8)


def seeds(gray):
    return cv.bitwise_and(
        cv.compare(gray, 190, cv.CMP_GT),
        cv.compare(cv.erode(gray, K13), 110, cv.CMP_LT),
    )


def stream(cap, find, chunk, start=0):
    """Capture is already positioned at start. Caller owns the capture.
    Pad confirmed detections by 100ms on either side. Return (index,BGR,anchor).
    """
    centers = chunk["centers"]
    roi = chunk["roi"]
    frames = deque()
    fps = cap.get(cv.CAP_PROP_FPS)
    assert cap.isOpened() and fps > 0
    left, _, right, _ = roi
    width = right - left
    history = max(3, round(fps * 0.5))
    guard = max(1, round(0.10 * fps))
    ring = deque(maxlen=history)
    pending = []
    result = {}
    idx = start

    # Keep only recent narrow strips to sample strong glyphs on either side of a gap.
    def bridge(ref, weak):
        _, rs, _ = ref
        rf = np.zeros((max(centers) + 36, cap_width, 3), np.uint8)
        for y, a in rs.items():
            rf[y - 36 : y + 36, left:right] = a
        y, m = find(rf)
        if y not in rs:
            return
        g = cv.cvtColor(rs[y], cv.COLOR_BGR2GRAY)
        core = cv.bitwise_and(seeds(g), m[:, left - 100 : right - 100] * 255)
        if cv.countNonZero(core) < 800:
            return
        border = cv.subtract(cv.dilate(core, K9), core)

        def score(f):
            return cv.mean(f, core)[0] - cv.mean(f, border)[0]

        base = score(g)
        if base < 90:
            return
        hits = []
        previous = base
        for j, images, _ in weak:
            v = score(cv.cvtColor(images[y], cv.COLOR_BGR2GRAY))
            if v < max(8, base * 0.05) or v > previous + 12:
                break
            hits.append((j, round(v, 2)))
            previous = v
        if len(hits) < 2 or hits[0][1] < base * 0.26 or hits[-1][1] > base * 0.60:
            return

        for j, v in hits:
            for a in range(j - guard, j + guard + 1):
                result.setdefault(a, (y, m))
            result[j] = (y, m)

    cap_width = int(cap.get(cv.CAP_PROP_FRAME_WIDTH))
    gap = False
    row = None
    while True:
        ok, f = cap.read()
        if not ok:
            break

        strips = {y: f[y - 36 : y + 36, left:right].copy() for y in centers}

        def strength(a):
            x = a[:, width // 2 - 140 : width // 2 + 140]
            s = seeds(cv.cvtColor(x, cv.COLOR_BGR2GRAY))
            return cv.countNonZero(s)

        level = max(map(strength, strips.values()))
        row = (idx, strips, level)
        if level < 800:
            if not gap:
                gap = True
                past = []
                weak = []
                pending = []
                checked = False
                for sample in reversed(ring):
                    if sample[2] < 800:
                        break
                    past.append(sample)
            if len(weak) < history:
                weak.append(row)
            if len(weak) == history and not checked:
                if len(past) >= guard:
                    bridge(past[-1], weak)
                checked = True
        else:
            if gap:
                if not checked and len(past) >= guard and len(weak) >= 2:
                    bridge(past[-1], weak)
                pending = []
                gap = False
                after = 0
                for sample in reversed(ring):
                    if sample[2] >= 800:
                        break
                    pending.append(sample)
            if pending:
                after += 1
                if after == history:
                    if len(pending) >= 2:
                        bridge(row, pending)
                    pending = []
        frames.append((idx, f))
        ring.append(row)
        idx += 1
        if len(frames) > 2 * history + guard:
            k, frame = frames.popleft()
            yield k, frame, result.pop(k, None)
    if gap and not checked and len(past) >= guard:
        bridge(past[-1], weak)
    elif pending and after >= guard:
        bridge(row, pending)
    while frames:
        k, frame = frames.popleft()
        yield k, frame, result.pop(k, None)
