import subprocess
import tempfile
import unittest
from pathlib import Path
import shutil

from python_worker_sdk.funasr_local import merge_overlap_segments
from python_worker_sdk.watermark_local import detect_watermark_and_motion


class Phase3PythonTests(unittest.TestCase):
    def test_stt_overlap_dedup_matches_rust_contract(self):
        windows = [(0, 0, 5000), (1, 5000, 10000)]
        raw = [
            {"chunk_index": 0, "start_ms": 400, "end_ms": 2000, "text": "Line one"},
            {"chunk_index": 0, "start_ms": 4800, "end_ms": 5400, "text": "Cross boundary"},
            {"chunk_index": 1, "start_ms": 4800, "end_ms": 5400, "text": "Cross boundary"},
            {"chunk_index": 1, "start_ms": 6000, "end_ms": 8000, "text": "Line three"},
        ]
        merged = merge_overlap_segments(windows, raw)
        self.assertEqual(len(merged), 3)
        self.assertEqual([m["text"] for m in merged], ["Line one", "Cross boundary", "Line three"])
        self.assertEqual(merged[1]["chunk_index"], 1)

    @unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg required")
    def test_static_slideshow_vs_motion_detection(self):
        try:
            import cv2  # noqa: F401
        except ImportError:
            self.skipTest("opencv not installed in this Python env")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            still = root / "still.mp4"
            motion = root / "motion.mp4"
            subprocess.run(
                ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=c=blue:s=320x180:r=10:d=2",
                 "-c:v", "libx264", "-pix_fmt", "yuv420p", "-y", str(still)],
                check=True,
            )
            subprocess.run(
                ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=320x180:r=10:d=2",
                 "-c:v", "libx264", "-pix_fmt", "yuv420p", "-y", str(motion)],
                check=True,
            )
            r_still = detect_watermark_and_motion(still)
            r_motion = detect_watermark_and_motion(motion)
            self.assertTrue(r_still["is_slideshow"])
            self.assertFalse(r_motion["is_slideshow"])
            self.assertGreater(r_motion["mean_motion"], r_still["mean_motion"] * 5.0)
