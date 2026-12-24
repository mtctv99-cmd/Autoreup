import unittest

from python_worker_sdk.piper_local import speech_tempo


class Phase4TtsPolicyTests(unittest.TestCase):
    def test_speech_tempo_policies_strict_stretch_lenient(self):
        self.assertEqual(speech_tempo(800, 1000, policy="strict"), 1.0)
        self.assertAlmostEqual(speech_tempo(1400, 1000, policy="strict"), 1.4)
        self.assertAlmostEqual(speech_tempo(1800, 1000, policy="stretch"), 1.4)
        self.assertAlmostEqual(speech_tempo(2400, 1000, policy="lenient"), 1.65)
