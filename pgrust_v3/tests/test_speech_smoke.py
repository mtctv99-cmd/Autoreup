import unittest
from types import SimpleNamespace
from unittest.mock import Mock

from scripts import speech_smoke


class SpeechSmokeTests(unittest.TestCase):
    def setUp(self):
        self.worker = Mock()
        self.handle = speech_smoke.fixture_handler(self.worker)

    def test_metadata_uses_probe_duration(self):
        task = SimpleNamespace(stage="metadata", payload={"duration_ms": 2345})
        self.assertEqual(self.handle(task, None).artifacts, {"kind": "metadata", "duration_ms": 2345})
        self.worker.assert_not_called()

    def test_invalid_duration(self):
        for payload in [{}, *({"duration_ms": d} for d in (None, True, 0, -1, 1.5, "1"))]:
            with self.subTest(payload=payload), self.assertRaisesRegex(RuntimeError, "invalid probe duration"):
                self.handle(SimpleNamespace(stage="metadata", payload=payload), None)
        self.worker.assert_not_called()

    def test_empty_watermark_plan(self):
        task = SimpleNamespace(stage="watermark", payload={})
        self.assertEqual(self.handle(task, None).artifacts, {"kind": "watermark_plan", "regions": []})
        self.worker.assert_not_called()

    def test_delegation(self):
        task, ctx = SimpleNamespace(stage="stt"), object()
        self.assertIs(self.handle(task, ctx), self.worker.return_value)
        self.worker.assert_called_once_with(task, ctx)

    def test_scheduled_counts(self):
        for mode, lanes, extra, count in (
            ("subtitle_only", ("vi", "en"), (), 14),
            ("subtitle_translated", ("vi", "en"), ("translate",), 18),
            ("tts_dubbed", ("vi",), ("translate", "tts"), 15),
        ):
            with self.subTest(mode=mode):
                supported, expected = speech_smoke.scheduled_plan(mode, lanes)
                stages = {("job_init", ""): 1, ("metadata", ""): 1, ("watermark", ""): 1,
                          ("thumbnail", ""): 1, ("audio_chunk", ""): 2, ("stt", ""): 2}
                for lane in lanes:
                    stages.update({(stage, lane): 2 for stage in (*extra, "overlay_chunk")})
                    stages["final_concat", lane] = 1
                self.assertEqual(expected, stages)
                self.assertEqual(sum(expected.values()), count)
                self.assertCountEqual(supported, {stage for stage, _ in stages})
