"""Compare decoded luma in independent subtitle and logo masks on the G10 fixture."""

import argparse
import json
from contextlib import ExitStack
from pathlib import Path
import cv2 as cv
import numpy as np


def kernel(n):
    return np.ones((n, n), np.uint8)


def glyphs(a):
    m = cv.bitwise_and(
        cv.compare(a, 177, cv.CMP_GT),
        cv.compare(cv.erode(a, kernel(13)), 113, cv.CMP_LT),
    )
    bins = m.reshape(72, 60, 20).sum((0, 2)) > 255 * 38
    m[:, np.repeat(~bins, 20)] = 0
    if bins[22:38].sum() < 4 or cv.countNonZero(m) < 600:
        return None
    return cv.dilate(m, kernel(15))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ("source", "logo", "baseline", "candidate"):
        parser.add_argument(key, type=Path)
    parser.add_argument(
        "--switch",
        type=int,
        default=1545,
        help="Clip-relative first frame of the lower subtitle row",
    )
    args = parser.parse_args()
    cv.setNumThreads(1)
    # The FFmpeg backend warns on each intentional raw YUV luma read.
    cv.setLogLevel(2)
    raw = cv.imread(str(args.logo), cv.IMREAD_GRAYSCALE)
    if (
        raw is None
        or raw.shape[1] != 512
        or raw.shape[0] < 144
        or not raw[:144, 32:].any()
    ):
        raise ValueError("Invalid logo mask")
    logo = cv.dilate(raw[:144, 32:], kernel(11))
    errors = {"subtitle": [], "logo": []}
    over = {"subtitle": 0, "logo": 0}
    with ExitStack() as stack:
        caps = []
        for path in (args.source, args.baseline, args.candidate):
            cap = cv.VideoCapture(str(path), cv.CAP_FFMPEG, [cv.CAP_PROP_N_THREADS, 1])
            stack.callback(cap.release)
            if (
                not cap.isOpened()
                or not cap.set(cv.CAP_PROP_CONVERT_RGB, 0)
                or cap.get(cv.CAP_PROP_FPS) != 30
            ):
                raise ValueError(f"Cannot decode 30 fps luma from {path}")
            caps.append(cap)
        count = int(caps[0].get(cv.CAP_PROP_FRAME_COUNT))
        if count <= 0:
            raise ValueError("Unknown frame count")
        for i in range(count):
            frames = [cap.read()[1] for cap in caps]
            if any(f is None or f.shape != (1080, 1920) for f in frames):
                raise ValueError(f"Missing or invalid frame {i}")
            src, ref, out = frames
            y = 878 if i < args.switch else 976
            region = np.s_[y - 36 : y + 36, 360:1560]
            for name, area, mask in [
                ("subtitle", region, glyphs(src[region])),
                ("logo", np.s_[:144, 1440:], logo),
            ]:
                if mask is None:
                    continue
                delta = cv.absdiff(ref[area], out[area])
                errors[name].append(cv.mean(delta, mask)[0])
                over[name] += cv.countNonZero(
                    cv.bitwise_and(mask, cv.compare(delta, 24, cv.CMP_GT))
                )
        if any(cap.read()[0] for cap in caps):
            raise ValueError("Mismatched frame counts")
    print(
        json.dumps(
            {
                k: dict(
                    valid_frames=len(v),
                    p95=round(float(np.percentile(v, 95)), 4) if v else None,
                    maximum=round(max(v), 4) if v else None,
                    pixels_over_24=over[k],
                )
                for k, v in errors.items()
            }
        )
    )


if __name__ == "__main__":
    main()
