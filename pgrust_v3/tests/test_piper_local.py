import tempfile
import unittest
import wave
from pathlib import Path

from python_worker_sdk.models import PermanentTaskError
from python_worker_sdk.piper_local import speech_tempo, verify_speech_wav


class PiperAudioTests(unittest.TestCase):
    def test_fit_keeps_original_tempo_or_stays_within_strict_limit(self):
        self.assertEqual(speech_tempo(900, 1000), 1.0)
        self.assertEqual(speech_tempo(1400, 1000), 1.4)
        with self.assertRaisesRegex(PermanentTaskError, 'does not fit'):
            speech_tempo(1401, 1000)

    def test_fit_rejects_invalid_intervals(self):
        for samples, window in [(0, 1000), (1000, 0), (1000, -1), (True, 1000)]:
            with self.subTest(samples=samples, window=window), self.assertRaises(PermanentTaskError):
                speech_tempo(samples, window)

    def test_requires_decodable_non_silent_pcm(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'speech.wav'

            def write(samples):
                with wave.open(str(path), 'wb') as stream:
                    stream.setparams((1, 2, 22050, 0, 'NONE', 'not compressed'))
                    stream.writeframes(samples)

            write(b'\0' * 22050)
            with self.assertRaisesRegex(PermanentTaskError, 'silent'):
                verify_speech_wav(path)
            write(b'\x00\x01' * 11025)
            self.assertEqual(verify_speech_wav(path), 500)
            data = path.read_bytes()
            path.write_bytes(data[:-2])
            with self.assertRaisesRegex(PermanentTaskError, 'truncated'):
                verify_speech_wav(path)
