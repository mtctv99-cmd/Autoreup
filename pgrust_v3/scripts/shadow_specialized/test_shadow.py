import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch, Mock
import lab
import run


class ShadowTests(unittest.TestCase):
    def test_no_host_execution(self):
        with patch.object(lab.sys, 'argv', ['lab.py', '--disposable-shadow']),              patch.object(lab.os, 'getpid', return_value=200), patch.object(lab, 'database') as db:
            with self.assertRaises(RuntimeError):
                lab.main()
            db.assert_not_called()

    @patch.object(lab.time, 'time_ns', return_value=10000_000_000)
    def test_age(self, clock):
        maxima = {}
        for stamp in (5000, 9000):
            lab.observe({'a': dict(last_seen_ms=stamp), 'drained': {}}, ['a'], 9000, maxima)
        self.assertEqual(maxima, dict(worker_age_max_ms=5000, discovery_age_max_ms=1000))
        for worker, discovery in [(4999, 9000), (9000, 4999), (10001, 9000)]:
            with self.assertRaises(RuntimeError):
                lab.observe({'a': dict(last_seen_ms=worker)}, ['a'], discovery, {})

    def test_container(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(run.subprocess, 'run') as docker:
            root = Path(tmp)
            for binary in run.BINS:
                (root/binary).write_bytes(b'\x7fELF')
            (root/'upload_worker').touch()
            names = [name for _,name in run.inputs(root)]
            self.assertEqual(len(names), len(run.BINS) + 2 + len(run.migrations(run.ROOT)))
            self.assertNotIn('bin/upload_worker', names)
            docker.return_value.stdout = 'sha256:' + 'a'*64
            with patch('builtins.print') as report:
                run.run(root)
            evidence = json.loads(report.call_args.args[0])
            self.assertEqual(evidence['binary_sha256'], {
                name: hashlib.sha256((root / name).read_bytes()).hexdigest() for name in run.BINS
            })
            args = docker.call_args.args[0]
            self.assertEqual(args[1:3], ['--host', 'npipe:////./pipe/docker_engine'])
            self.assertIn('--tmpfs=/tmp:rw,exec,nosuid,nodev,size=3g,mode=1777', args)
            self.assertIn('--tmpfs=' + lab.STATE + ':rw,noexec,nosuid,nodev,size=1m,mode=1777', args)
            self.assertFalse(set(args) & {'-v', '--volume', '--mount'})
            for flag in ('--network=none', '--read-only', '--runtime=runc', '--cap-drop=ALL', '--pull=never'):
                self.assertIn(flag, args)
            (root/'control_plane').write_bytes(b'MZ')
            with self.assertRaises(ValueError):
                run.run(root)
            self.assertEqual(docker.call_count, 2)

    def test_schema_22_registry(self):
        files = run.migrations(run.ROOT)
        self.assertEqual(files[21].name, '0022_series_archive_repair.sql')
        self.assertIn('SELECT 22::integer AS version', files[21].read_text(encoding='utf8'))
        registry = (run.ROOT / 'crates/control_plane/src/store/postgres/migrations.rs').read_text(encoding='utf8')
        for old, new in [('version: 22,', 'version: 21,'), ('migrations/0022_', 'migrations/0021_')]:
            with self.subTest(old=old), patch.object(Path, 'read_text', return_value=registry.replace(old, new)):
                with self.assertRaises(ValueError):
                    run.migrations(run.ROOT)

    def test_missing_latest_sql(self):
        files = run.migrations(run.ROOT)
        with patch.object(Path, 'glob', return_value=files[:-1]):
            with self.assertRaises(ValueError):
                run.migrations(run.ROOT)

    def test_admission(self):
        report = dict(state='ready', observed_at_ms=1, admitted_stages=['metadata', 'job_init'])
        row = dict(worker_id='a', node_id='shadow', online=True, admission=report)
        data = dict(workers=[row], low_disk=False)
        self.assertTrue(lab.admitted(data, {'a'}))
        self.assertFalse(lab.admitted(dict(data, low_disk=True), {'a'}))
        self.assertFalse(lab.admitted(dict(data, workers=[row, row]), {'a'}))
        row['admission'] = dict(state='unknown')
        self.assertFalse(lab.admitted(data, {'a'}))

    def test_private_state(self):
        mounts = {lab.STATE: ['tmpfs', 'rw,nosuid']}
        self.assertTrue(lab.private_state(mounts))
        self.assertFalse(lab.private_state({lab.STATE: ['ext4', 'rw']}))
        self.assertFalse(lab.private_state({**mounts, lab.STATE + '/file': ['ext4', 'rw']}))

    def test_identity(self):
        stat = '42 (name ) here) S ' + '0 ' * 18 + '123 456'
        exe = str(lab.BASE/'bin/discovery_worker')
        h = dict(pid=42, identity=['boot', 123], poll_ms=1000)
        lab.check_identity(h, 42, exe, 'boot', stat)
        for pid, path, boot, info in [(43, exe, 'boot', stat), (42, exe + '2', 'boot', stat),
                (42, exe, 'other', stat), (42, exe, 'boot', stat.replace('123', '321')),
                (42, exe, 'boot', stat.replace(' S ', ' Z '))]:
            with self.assertRaises(RuntimeError):
                lab.check_identity(h, pid, path, boot, info)

    def test_cycle(self):
        d = dict(status='fresh', last_success_at_ms=12, heartbeat_age_sec=1, scanned=0, jobs_created=0)
        h = dict(d, last_cycle_at_ms=12, last_cycle_ok=True)
        self.assertTrue(lab.check_status(dict(discovery=d), h, 'fresh', 11))
        self.assertFalse(lab.check_status(dict(discovery=d), h, 'fresh', 12))
        for change in [dict(status='stale'), dict(last_success_at_ms=11), dict(heartbeat_age_sec=20)]:
            self.assertFalse(lab.check_status(dict(discovery=d | change), h, 'fresh'))
        d['status'] = 'stopped'
        self.assertTrue(lab.check_status(dict(discovery=d), h, 'stopped'))
        self.assertFalse(lab.check_status(dict(discovery=d), h, 'fresh'))

    def test_timeout_reaps(self):
        child = Mock()
        child.poll.side_effect = [None, -9]
        child.wait.side_effect = [lab.sp.TimeoutExpired('mock', 1), -9]
        with patch.object(lab, 'LIVE', [child]):
            with self.assertRaises(RuntimeError):
                lab.shutdown(child, 1)
            child.kill.assert_called_once()
            self.assertEqual(child.wait.call_count, 2)
            self.assertEqual(lab.LIVE, [])

    def test_profile(self):
        data = dict(pool_profile='specialized-24', pool_node_id='shadow', autoscale=False,
                    pool_bounds=lab.BOUNDS, controllable_roles=list(lab.COUNTS),
                    pool_stages=lab.STAGES, draining=False)
        lab.profile(data)
        self.assertEqual(len(lab.full_ids()), 24)
        with self.assertRaises(RuntimeError):
            lab.profile(dict(data, pool_stages=dict(lab.STAGES, job_init=['job_init'])))

    def test_retry(self):
        with patch.object(lab, 'sql', side_effect=['1','t']), patch.object(lab, 'api') as api:
            api.return_value = {'tasks':[dict(task_id=1, can_retry=True, revision='a')]}
            lab.retry(object(), object())
            self.assertEqual([x.args[3] for x in api.call_args_list[2:]], [403,409,400,200,409])

    def test_registry_alone_insufficient(self):
        with patch.object(lab, 'processes', return_value={}),              patch.object(lab, 'wait', side_effect=lambda label, probe: probe()):
            self.assertFalse(lab.fleet(Mock(), lab.COUNTS))


if __name__ == '__main__':
    unittest.main()
