"""CPU regression checks without model weights, video files or a GPU."""

import io
import unittest
import numpy as np
import cv2 as cv
from run import pipeline, find
from compare import glyphs


class TestG10(unittest.TestCase):
    def setUp(self):
        self.chunk = {"centers": [878, 976], "roi": [366, 837, 1534, 1017]}
        self.frame = np.zeros((1080, 1920, 3), np.uint8)
        self.logo = np.zeros((144, 512), np.uint8)
        self.logo[20:70, 70:200] = 1

    def test_static_and_cut(self):
        frames = ((i, self.frame + (150 if i >= 4 else 0), None) for i in range(8))
        results = pipeline(frames, self.chunk, self.logo, lambda x, m: x, 8)
        self.assertEqual(results["calls"], 2)
        self.assertEqual(results["stats"]["still"], 6)

    def test_only_masked_pixels_change(self):
        cv.putText(
            self.frame,
            "ABCDE",
            (740, 896),
            cv.FONT_HERSHEY_SIMPLEX,
            1.8,
            (255, 255, 255),
            5,
        )
        y, m = find(self.frame, self.chunk)
        self.assertEqual(y, 878)
        self.assertIsNotNone(glyphs(self.frame[842:914, 360:1560, 0]))
        self.assertGreater(int(m.sum()), 1000)
        sink = io.BytesIO()
        results = pipeline(
            iter([(0, self.frame.copy(), (y, m))]),
            self.chunk,
            self.logo,
            lambda x, h: np.full_like(x, 128),
            1,
            sink,
        )
        self.assertEqual(results["forced"], [0])
        actual = np.frombuffer(sink.getvalue(), np.uint8).reshape(self.frame.shape)
        expected = self.frame.copy()
        expected[:144, 1408:][self.logo > 0] = 128
        expected[y - 36 : y + 36, 100:1820][m > 0] = 128
        np.testing.assert_array_equal(actual, expected)


if __name__ == "__main__":
    unittest.main()
