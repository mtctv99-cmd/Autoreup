"""Single-stream G10 benchmark for 1080p30 clips with fixed overlays."""

import argparse
from collections import Counter, deque
from concurrent.futures import ThreadPoolExecutor
from functools import partial
import json
from pathlib import Path
import subprocess
import time

import cv2 as c
import numpy as np
import guard
import fades


def dil(m, n):
    return c.dilate(m, c.getStructuringElement(c.MORPH_ELLIPSE, (n, n)))


def find(f, chunk):
    best = -1
    for y in chunk["centers"]:
        r = f[y - 36 : y + 36, 100:1820]
        g = c.cvtColor(r, c.COLOR_BGR2GRAY)
        m = (
            (g > 190)
            & (np.minimum.reduce(c.split(r)) > 150)
            & (c.erode(g, np.ones((13, 13), np.uint8)) < 110)
        )
        m = m.astype("uint8")
        left, _, right, _ = chunk["roi"]
        m[:, : max(0, left - 100)] = 0
        m[:, right - 100 :] = 0
        dens = m.reshape(72, -1, 20).sum((0, 2))
        cols = np.flatnonzero(dens > 48)
        score = (
            len(cols) * 200
            + m.sum().item()
            - abs((cols.mean() if len(cols) else 43) - 43) * 100
        )
        if score > best:
            best = score
            data = y, m, cols
    if best < 450:
        return 976, np.zeros((72, 1720), np.uint8)
    y, m, cols = data
    if len(cols):
        groups = np.split(cols, np.flatnonzero(np.diff(cols) > 4) + 1)
        grp = max(groups, key=lambda a: len(a) * 3 - abs(a.mean() - 43))
        l = max(0, grp[0] * 20 - 50)
        h = min(1720, grp[-1] * 20 + 72)
        m[:, :l] = 0
        m[:, h:] = 0
    return y, dil(m, 15)


def prepare(frames, chunk, logo):
    n, f, anchor = next(frames)
    y, m = anchor if anchor is not None else find(f, chunk)
    canvas = np.zeros((512, 512, 3), np.uint8)
    mask = np.zeros((512, 512), np.uint8)
    canvas[:144] = f[:144, 1408:]
    mask[:144] = logo
    canvas[144:] = (
        c.resize(
            f[y - 104 : y + 104, 100:1820], (1536, 122), interpolation=c.INTER_AREA
        )
        .reshape(122, 3, 512, 3)
        .transpose(1, 0, 2, 3)
        .reshape(366, 512, 3)[np.r_[0:366, 364:366]]
    )
    sm = np.zeros((208, 1720), np.uint8)
    sm[68:140] = m
    mask[144:510] = (
        c.resize(sm, (1536, 122), interpolation=c.INTER_NEAREST)
        .reshape(122, 3, 512)
        .transpose(1, 0, 2)
        .reshape(366, 512)
    )
    mask = dil(mask, 5)
    return n, f, (y, m, canvas, mask), anchor is not None


def finish(f, params, pred, logo, enc):
    y, m = params[:2]
    c.copyTo(pred[:144], logo, f[:144, 1408:])
    sub = c.resize(
        pred[144:510]
        .reshape(3, 122, 512, 3)
        .transpose(1, 0, 2, 3)
        .reshape(122, 1536, 3),
        (1720, 208),
        interpolation=c.INTER_CUBIC,
    )
    c.copyTo(sub[68:140], m, f[y - 36 : y + 36, 100:1820])
    enc.write(memoryview(f))


def ort_backend(model, gpu):
    import onnxruntime as ort

    options = ort.SessionOptions()
    options.intra_op_num_threads = 2
    sess = ort.InferenceSession(
        str(model),
        sess_options=options,
        providers=[("CUDAExecutionProvider", {"device_id": gpu})],
    )
    if sess.get_providers()[0] != "CUDAExecutionProvider":
        raise RuntimeError("CUDA provider required")
    inp = np.empty((1, 3, 512, 512), np.float32)
    mb = np.empty((1, 1, 512, 512), np.float32)
    lut = np.arange(256, dtype=np.float32) * np.float32(1 / 255)

    def infer(canvas, mask):
        for j, p in enumerate(c.split(canvas)):
            c.LUT(p, lut, inp[0, 2 - j])
        np.copyto(mb, mask)
        out = sess.run(None, {"image": inp, "mask": mb})[0][0]
        if out.max() <= 1.01:
            out *= 255
        np.clip(out, 0, 255, out=out)
        return c.merge(out.astype("uint8")[::-1])

    return infer


def pipeline(frames, chunk, logo, backend, count, enc=None, fresh=False):
    # One preparation thread owns the decoder. Only the decision thread runs LaMa.
    counters = Counter()
    forced = []
    calls = 0
    guard.prev = guard.nxt = None
    guard.stats.clear()

    def infer(canvas, mask):
        nonlocal calls
        calls += 1
        return backend(canvas, mask)

    with ThreadPoolExecutor(1) as decode, ThreadPoolExecutor(1) as encode:
        pending = deque()
        writes = deque()
        for i in range(count):
            while len(pending) < min(10, count - i):
                pending.append(decode.submit(prepare, frames, chunk, logo))
            index, f, params, anchor = pending.popleft().result()
            if index != i:
                raise RuntimeError("Frame order mismatch")
            y, m, canvas, mask = params
            if anchor:
                forced.append(i)
            if anchor or fresh:
                pred = infer(canvas, mask)
            else:
                future = []
                for k in range(min(3, len(pending))):
                    _, _, p, locked = pending[k].result()
                    if locked:
                        break
                    future.append(p)
                pred = guard.predict(i, *params, infer, future)
            counters[y if c.countNonZero(m) else 0] += 1
            if enc is not None:
                writes.append(encode.submit(finish, f, params, pred, logo, enc))
                if len(writes) > 8:
                    writes.popleft().result()
        for w in writes:
            w.result()
    return dict(
        frames=count,
        calls=calls,
        forced=forced,
        counts=dict(counters),
        stats=dict(guard.stats),
    )


def load_logo(path):
    image = c.imread(str(path), c.IMREAD_GRAYSCALE)
    if (
        image is None
        or image.shape[1] != 512
        or image.shape[0] < 144
        or not np.any(image[:144] == 255)
    ):
        raise ValueError("Expected a 512-wide mask with white logo in first 144 rows")
    return dil(image[:144] // 255, 11)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("logo", type=Path)
    parser.add_argument("--model", type=Path)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--gpu", type=int, default=0)
    parser.add_argument("--backend", choices=["native", "ort", "dry"], default="native")
    parser.add_argument(
        "--fresh", action="store_true", help="Infer every frame without reuse"
    )
    parser.add_argument("--centers", type=int, nargs="+", default=[878, 976])
    parser.add_argument(
        "--bounds", type=int, nargs=2, default=[366, 1534], metavar=("LEFT", "RIGHT")
    )
    args = parser.parse_args()
    c.setNumThreads(1)
    if (
        not all(104 <= y <= 976 for y in args.centers)
        or not 100 <= args.bounds[0] <= args.bounds[1] - 280 <= 1540
    ):
        parser.error(
            "Centers must be 104..976 and bounds inside 100..1820 with width >=280"
        )
    chunk = {"centers": args.centers, "roi": [args.bounds[0], 0, args.bounds[1], 1080]}
    logo = load_logo(args.logo)
    if args.backend == "dry":
        if args.output:
            parser.error("Dry runs do not write video")
        backend = lambda canvas, mask: canvas
    else:
        if (
            not args.model
            or not args.output
            or args.output.suffix != ".mp4"
            or args.output.exists()
        ):
            parser.error("Provide --model and a new --output file ending in .mp4")
        if args.backend == "native":
            import native

            backend = native.make(args.model, args.gpu)
        else:
            backend = ort_backend(args.model, args.gpu)
        for _ in range(6):
            backend(np.zeros((512, 512, 3), np.uint8), np.zeros((512, 512), np.uint8))
    start = time.perf_counter()
    cap = c.VideoCapture(str(args.source), c.CAP_FFMPEG, [c.CAP_PROP_N_THREADS, 3])
    try:
        count = int(cap.get(c.CAP_PROP_FRAME_COUNT))
        if count <= 0 or tuple(
            cap.get(k)
            for k in (c.CAP_PROP_FRAME_WIDTH, c.CAP_PROP_FRAME_HEIGHT, c.CAP_PROP_FPS)
        ) != (1920, 1080, 30):
            parser.error(
                "Expected a readable 1920x1080 30 fps video with known frame count"
            )
        frames = fades.stream(cap, partial(find, chunk=chunk), chunk)
        if args.output:
            command = [
                "ffmpeg",
                "-hide_banner",
                "-loglevel",
                "error",
                "-nostdin",
                "-xerror",
                "-f",
                "rawvideo",
                "-pix_fmt",
                "bgr24",
                "-s",
                "1920x1080",
                "-r",
                "30",
                "-i",
                "pipe:0",
                "-an",
                "-pix_fmt",
                "yuv420p",
                "-c:v",
                "h264_nvenc",
                "-gpu",
                str(args.gpu),
                "-preset",
                "p4",
                "-rc",
                "constqp",
                "-qp",
                "14",
                "-n",
                str(args.output.resolve()),
            ]
            with subprocess.Popen(command, stdin=subprocess.PIPE) as proc:
                result = pipeline(
                    frames, chunk, logo, backend, count, proc.stdin, args.fresh
                )
            if proc.returncode:
                raise subprocess.CalledProcessError(proc.returncode, command)
        else:
            result = pipeline(frames, chunk, logo, backend, count, fresh=args.fresh)
        if next(frames, None) is not None:
            raise RuntimeError("Unexpected additional frames")
    finally:
        cap.release()
    result.update(
        backend=args.backend, fresh=args.fresh, elapsed=time.perf_counter() - start
    )
    print(json.dumps(result))


if __name__ == "__main__":
    main()
