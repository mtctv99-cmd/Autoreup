import unittest

from local_demo import require_ready, require_same_media


class DemoVerificationTests(unittest.TestCase):
    def test_pending_or_failed_jobs_cannot_be_published(self):
        ready = {"status": "ready_local", "done_tasks": 5, "pending_tasks": 0,
                 "leased_tasks": 0, "failed_tasks": 0}
        require_ready(ready, 5)
        for invalid in ({"status": "running"}, {"done_tasks": 4},
                        {"pending_tasks": 1}, {"leased_tasks": 1}, {"failed_tasks": 1}):
            with self.subTest(invalid=invalid), self.assertRaises(RuntimeError):
                require_ready(ready | invalid, 5)

    def test_benchmark_rejects_different_decoded_audio(self):
        first = {"video": "identical", "audio": "first"}
        require_same_media(first, dict(first))
        with self.assertRaises(RuntimeError):
            require_same_media(first, first | {"audio": "second"})


if __name__ == "__main__":
    unittest.main()
