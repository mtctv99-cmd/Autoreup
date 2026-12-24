import os
import subprocess
import sys
import unittest


class SpeechRuntimeTests(unittest.TestCase):
    def run_cli(self, *args):
        env = {name: os.environ[name] for name in ('PATH', 'SYSTEMROOT', 'WINDIR') if name in os.environ}
        return subprocess.run([sys.executable, '-B', '-m', 'python_worker_sdk.speech_media', *args],
                              env=env, capture_output=True, text=True, timeout=10)

    def test_help_does_not_load_models(self):
        result = self.run_cli('--help')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('--source-root', result.stdout)
        self.assertIn('--piper-vi', result.stdout)

    def test_refuses_external_api_before_loading_models(self):
        result = self.run_cli('--api-url', 'http://example.invalid:8088', '--workspace', 'unused',
                              '--source-root', 'unused', '--source-path', 'missing.mp4',
                              '--model', 'missing', '--vad', 'missing', '--punc', 'missing')
        self.assertEqual(result.returncode, 2)
        self.assertIn('API URL must be http://127.0.0.1:PORT', result.stderr)
