import shutil
import subprocess
import tempfile
import unittest
import wave
from pathlib import Path
from types import SimpleNamespace

from python_worker_sdk.chunking import automatic_boundaries, timeline
from python_worker_sdk.models import ClaimedTask, PermanentTaskError
from python_worker_sdk.speech_media import LocalSpeechWorker


class ChunkingTests(unittest.TestCase):
    def test_tail_grid_and_legacy(self):
        metadata = b"lavfi.silence_start=298\nlavfi.silence_end=300\n"
        self.assertEqual(automatic_boundaries(340000, metadata), [0, 299800, 340000])
        self.assertEqual(automatic_boundaries(4522), [0, 4522])
        self.assertEqual(automatic_boundaries(329999), [0, 329999])
        self.assertEqual(automatic_boundaries(330000), [0, 300000, 330000])
        self.assertEqual(len(automatic_boundaries(86400000)), 129)
        self.assertEqual(timeline({}, 2001, 2), [0, 1000, 2001])
        with self.assertRaises(PermanentTaskError):
            timeline({"boundaries_ms": [0, 310000, 330000]}, 330000, 2)

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "requires FFmpeg")
    def test_silence_cut_and_dubbed_padding(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "src"
            source.mkdir()
            subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=s=32x32:r=1:d=350",
                            "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=8000:duration=350",
                            "-af", "volume=enable='between(t,305,309)':volume=0", "-c:v", "libx264",
                            "-c:a", "alac", str(source / "sample.mp4")], check=True)
            worker = LocalSpeechWorker(root / "work", source_root=source, source_path="sample.mp4",
                                       recognize=lambda _: [])
            ctx = SimpleNamespace(is_aborted=False, register_process=lambda proc: None)
            task = ClaimedTask(1, "demo", "job_init", "", None, None, "1", 0,
                               "00000000-0000-0000-0000-000000000001", 1, 60, 0, 0,
                               dict(source_path="sample.mp4", workflow_mode="tts_dubbed",
                                    num_chunks=1, auto_chunks=True))
            bounds = worker(task, ctx).artifacts["boundaries_ms"]
            self.assertEqual(len(bounds), 3)
            self.assertEqual(bounds[-1], 350000)
            self.assertTrue(305100 <= bounds[1] <= 305400, bounds)
            path = "attempts/2/0/00000000-0000-0000-0000-000000000001/output.wav"
            wav = worker.workspace / path
            wav.parent.mkdir(parents=True)
            with wave.open(str(wav), "wb") as out:
                out.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
                out.writeframes(b"\x12\x01" * ((bounds[-1] - bounds[1]) * 16))
            silent = {"kind": "no_speech"}
            task.payload.update(boundaries_ms=bounds, dubbed_audio=[silent, {
                "kind": "dubbed_audio", "path": path, "size_bytes": wav.stat().st_size}])
            track = worker._dubbed_track(task, ctx, root / "pending.mp4", bounds[-1], [silent, {"kind": "translated"}])
            with wave.open(str(track)) as audio:
                self.assertEqual(audio.getnframes(), 350000 * 16)
                audio.setpos(bounds[1] * 16 - 1)
                self.assertEqual(audio.readframes(2), b"\x00\x00\x12\x01")
