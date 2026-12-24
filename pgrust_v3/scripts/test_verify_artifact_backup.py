import hashlib
import tempfile
import unittest
from pathlib import Path

from verify_artifact_backup import verify


class BackupVerificationTests(unittest.TestCase):
    def test_good_copy_is_accepted_and_same_size_tampering_is_reported(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            relative = 'attempts/17/2/00000000-0000-0000-0000-000000000001/output.mp4'
            media = root / relative
            media.parent.mkdir(parents=True)
            media.write_bytes(b'123')
            records = [{'path': relative, 'size_bytes': 3, 'sha256': hashlib.sha256(b'123').hexdigest()}]
            self.assertEqual(verify(root, records), [])
            media.write_bytes(b'124')
            self.assertEqual(verify(root, records), [{'path': relative, 'issue': 'checksum'}])
            media.unlink()
            self.assertEqual(verify(root, records), [{'path': relative, 'issue': 'missing'}])

    def test_refuses_paths_and_records_outside_attempt_contract(self):
        with tempfile.TemporaryDirectory() as work:
            for record in ({'path':'../secret','size_bytes':3,'sha256':'0' * 64},
                           {'path':'/tmp/secret','size_bytes':3,'sha256':'0' * 64},
                           {'path':'attempts/17/2/00000000-0000-0000-0000-000000000001/output.wav',
                            'size_bytes':0,'sha256':'0' * 64}):
                with self.subTest(record=record), self.assertRaises(ValueError):
                    verify(Path(work), [record])
