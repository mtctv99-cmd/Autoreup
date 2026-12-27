"""G10 decision state for one continuous input stream per process."""

from collections import Counter

import cv2 as cv
import numpy as np

stats = Counter()
THRESHOLD = 10.0
STRIDE = 4
prev = nxt = None


def anchor(i, y, canvas, mask, infer):
    clean = canvas.copy()
    cv.copyTo(infer(canvas, mask), mask, clean)
    stats["key"] += 1
    return i, y, canvas, mask, clean


def compatible(y, x, m, Y, X, M):
    if y != Y or cv.countNonZero(cv.absdiff(m, M)) > max(
        640, cv.countNonZero(m[144:]) // 10
    ):
        return False
    # Spatially local guard for a scene cut (logo and subtitle can change independently).
    diff = cv.absdiff(x[::4, ::4], X[::4, ::4])
    for a in (diff[:36], diff[36:]):
        if max(cv.mean(a)[:3]) > THRESHOLD:
            return False
        if (
            cv.countNonZero(
                cv.threshold(cv.cvtColor(a, cv.COLOR_BGR2GRAY), 32, 1, 0)[1]
            )
            > a.shape[0] * a.shape[1] * THRESHOLD * 0.003
        ):
            return False
    return True


def predict(i, y, m, canvas, mask, infer, future):
    global prev, nxt
    if prev is None or not prev[0] < i <= prev[0] + 12 or (nxt and i > nxt[0]):
        nxt = None
        prev = anchor(i, y, canvas, mask, infer)
        return prev[4]
    if nxt and i == nxt[0]:
        prev, nxt = nxt, None
        return prev[4]
    n, cy, src, old, clean = prev
    if nxt is None:
        if not compatible(y, canvas, mask, cy, src, old):
            stats["switch"] += 1
            prev = anchor(i, y, canvas, mask, infer)
            return prev[4]
        if i - n < 10 and cv.countNonZero(cv.absdiff(mask, old)) <= 70:
            diff = cv.absdiff(canvas[::4, ::4], src[::4, ::4])
            if max(max(cv.mean(a)[:3]) for a in (diff[:36], diff[36:])) < 0.85:
                stats["still"] += 1
                return clean
        # Take the furthest available anchor in this shot and cue.
        j = None
        for k, (Y, _, X, M) in enumerate(future[: STRIDE - 1], 1):
            if not compatible(y, canvas, mask, Y, X, M) or not compatible(
                cy, src, old, Y, X, M
            ):
                break
            j = i + k
        if j is None:
            prev = anchor(i, y, canvas, mask, infer)
            return prev[4]
        Y, _, X, M = future[j - i - 1]
        nxt = anchor(j, Y, X, M, infer)
    j, _, _, other, right = nxt
    # Permit mask jitter when one endpoint covers the current restoration.
    # For uncovered pixels outside the dilated glyph margin require another key.
    cover = cv.bitwise_or(old, other)
    gap = cv.subtract(mask, cover)
    if cv.countNonZero(gap) and cv.countNonZero(
        cv.subtract(mask, cv.dilate(cover, np.ones((5, 5), np.uint8)))
    ):
        stats["gap"] += 1
        prev = anchor(i, y, canvas, mask, infer)
        return prev[4]
    t = (i - n) / (j - n)
    out = cv.addWeighted(clean, 1 - t, right, t, 0)
    cv.copyTo(clean, cv.subtract(old, other), out)
    cv.copyTo(right, cv.subtract(other, old), out)
    stats["blend"] += 1
    return out
