"""CPU-only protocol checks. Run from this directory with python -m unittest."""

import hashlib
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import numpy as np

if __package__:
    from . import runner
else:
    import runner


class Fragmented(io.BytesIO):
    def readinto(self, buf):
        return super().readinto(buf[:8000])


class ProtocolTests(unittest.TestCase):
    image = bytes([12, 23, 45]) * runner.PIXELS
    mask = bytes([255, 0]) * (runner.PIXELS // 2)

    def test_fragmented_and_repeated(self):
        sink = io.BytesIO()

        def infer(image, mask):
            return image + mask[:, :, None]

        runner.serve(
            Fragmented(self.image + self.mask + self.image + bytes(runner.PIXELS)),
            sink,
            infer,
        )
        self.assertEqual(
            sink.getvalue(),
            runner.READY
            + bytes([13, 24, 46, 12, 23, 45]) * (runner.PIXELS // 2)
            + self.image,
        )

    def test_reject_bad_frames(self):
        for data, error in (
            (self.image, EOFError),
            (self.image + self.mask[:-1], EOFError),
            (self.image + bytes([1]) * runner.PIXELS, ValueError),
        ):
            sink = io.BytesIO()
            with self.assertRaises(error):
                runner.serve(io.BytesIO(data), sink, lambda image, mask: image)
            self.assertEqual(sink.getvalue(), runner.READY)

    def test_no_ready_on_bad_warmup(self):
        for invalid in (
            lambda a: a.astype(np.float32),
            lambda a: a[:, ::-1],
            lambda a: a[0],
        ):
            sink = io.BytesIO()
            with self.assertRaises(ValueError):
                runner.serve(io.BytesIO(), sink, lambda image, mask: invalid(image))
            self.assertEqual(sink.getvalue(), b"")

    def test_check_every_response(self):
        sink = io.BytesIO()
        with self.assertRaises(ValueError):
            runner.serve(
                io.BytesIO(self.image + self.mask),
                sink,
                lambda image, mask: image if image[0, 0, 0] == 127 else None,
            )
        self.assertEqual(sink.getvalue(), runner.READY)

    def test_verify_model_before_loading(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp).resolve() / "model"
            path.write_bytes(b"sample")
            with self.assertRaises(ValueError):
                runner.load_model(path)
            with patch.object(
                runner, "MODEL_SHA256", hashlib.sha256(b"sample").hexdigest()
            ):
                self.assertEqual(runner.load_model(path), b"sample")
                with patch.object(runner, "MAX_MODEL_BYTES", 4):
                    with self.assertRaises(ValueError):
                        runner.load_model(path)
