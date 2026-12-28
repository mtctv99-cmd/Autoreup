"""One synchronous LaMa stream per GPU worker. Keep stdout binary-only."""

import argparse
import ctypes
import hashlib
import os
from pathlib import Path
import signal
import stat
import sys

SIZE = 512
PIXELS = SIZE * SIZE
READY = b"LAMA512\n"
MODEL_SHA256 = "1faef5301d78db7dda502fe59966957ec4b79dd64e16f03ed96913c7a4eb68d6"
MAX_MODEL_BYTES = 512 * 1024 * 1024


def load_model(path):
    if not path.is_absolute() or not path.is_file():
        raise ValueError("expected absolute regular model file")
    with path.open("rb") as source:
        info = os.fstat(source.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_MODEL_BYTES:
            raise ValueError("invalid model type or size")
        data = source.read(info.st_size + 1)
    if len(data) != info.st_size or hashlib.sha256(data).hexdigest() != MODEL_SHA256:
        raise ValueError("unexpected LaMa model SHA-256")
    return data


def guard_parent():
    if sys.platform == "linux":
        parent = os.getppid()
        libc = ctypes.CDLL(None, use_errno=True)
        if libc.prctl(1, signal.SIGKILL, 0, 0, 0):  # PR_SET_PDEATHSIG
            raise OSError(ctypes.get_errno(), "prctl failed")
        if parent == 1 or os.getppid() != parent:
            raise RuntimeError("lost parent during startup")


def serve(source, sink, infer):
    import numpy as np

    frame = bytearray(4 * PIXELS)
    view = memoryview(frame)
    image = np.frombuffer(view[: 3 * PIXELS], np.uint8).reshape(SIZE, SIZE, 3)
    mask = np.frombuffer(view[3 * PIXELS :], np.uint8).reshape(SIZE, SIZE)

    def predict():
        result = infer(image, mask)
        if (
            not isinstance(result, np.ndarray)
            or result.dtype != np.uint8
            or result.shape != image.shape
            or not result.flags.c_contiguous
        ):
            raise ValueError("expected contiguous 512x512 BGR uint8 result")
        return result

    image.fill(127)
    mask[224:288, 128:384] = 1
    predict()
    sink.write(READY)
    sink.flush()
    while True:
        offset = 0
        while offset < len(view):
            count = source.readinto(view[offset:])
            if not count:
                if offset == 0:
                    return
                raise EOFError("truncated LaMa frame")
            offset += count
        if np.any((mask != 0) & (mask != 255)):
            raise ValueError("mask must be 0 or 255")
        mask //= 255
        sink.write(predict().data)
        sink.flush()


def main():
    guard_parent()
    with os.fdopen(os.dup(1), "wb") as sink:
        # Redirect native library messages as well as Python prints.
        os.dup2(2, 1)
        parser = argparse.ArgumentParser(description=__doc__)
        parser.add_argument("--model", type=Path, required=True)
        parser.add_argument("--gpu", type=int, required=True)
        args = parser.parse_args()
        if args.gpu < 0:
            parser.error("GPU index must be nonnegative")
        data = load_model(args.model)
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
        from fused.backend import make

        infer = make(data, args.gpu)
        del data
        serve(sys.stdin.buffer, sink, infer)


if __name__ == "__main__":
    main()
