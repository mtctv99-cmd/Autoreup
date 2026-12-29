import tempfile
import unittest
from collections import Counter
from pathlib import Path
from unittest.mock import Mock, patch

from deploy import worker_manager as m


class ProfileTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        example = Path(__file__).with_name('worker-pools-specialized-24.env.example')
        self.env = dict(line.split('=', 1) for line in example.read_text().splitlines()
                        if line and not line.startswith('#'))
        self.env.update(PGRUST_GPU_LOCK_DIR=root.name, PGRUST_ARTIFACT_ROOT=root.name, PGRUST_SOURCE_ROOT=root.name,
                        PGRUST_NODE_ID='local', PGRUST_WORKER_TOKEN='a' * 64,
                        PGRUST_CONTROL_PLANE_URL='http://localhost')
        self.manager = m.Controller(self.env)
        self.data = dict(draining=False, low_disk=False, nodes=[], workers=[], scale=[],
                         queues=[dict(stage='translate', runnable=500)])

    def desired(self, now=0):
        mgr = self.manager
        targets = mgr.plan(self.data, now)
        return None if targets is None else dict(m.commands(mgr.node, targets, mgr.roles))

    def test_shared_tts_validation(self):
        root = Path(self.env['PGRUST_GPU_LOCK_DIR'])
        file = root / 'file'
        file.touch()
        for limit in ('', '0', '7', '-1', '01', 'x'):
            with self.subTest(limit=limit), self.assertRaisesRegex(ValueError, 'SHARED_MAX'):
                m.Controller(dict(self.env, PGRUST_TTS_SHARED_MAX_IN_FLIGHT=limit))
        for path in ('', 'relative', str(file), str(root / 'missing' / 'dir')):
            with self.subTest(path=path), self.assertRaisesRegex(ValueError, 'SHARED_LOCK'):
                m.Controller(dict(self.env, PGRUST_TTS_SHARED_LOCK_DIR=path))
        lock = root / 'tts'
        if m.os.name == 'posix':
            self.assertEqual(m.stat.S_IMODE(lock.stat().st_mode), 0o700)
            lock.chmod(0o755)
            with self.assertRaisesRegex(ValueError, '0700'):
                m.Controller(self.env)
        lock.rmdir()
        with self.assertRaisesRegex(ValueError, 'SHARED_LOCK'):
            m.validate(self.env, initialize=False)
        self.assertFalse(lock.exists())

    def test_legacy_tts_opt_in(self):
        env = {k: v for k, v in self.env.items() if not k.startswith('PGRUST_TTS_SHARED_')}
        env.pop('PGRUST_POOL_PROFILE')
        m.Controller(env)
        self.assertFalse(any(k.startswith('PGRUST_TTS_SHARED_') for k in env))
        env['PGRUST_TTS_SHARED_MAX_IN_FLIGHT'] = '6'
        with self.assertRaisesRegex(ValueError, 'SHARED_LOCK'):
            m.Controller(env)
        env['PGRUST_TTS_SHARED_LOCK_DIR'] = self.env['PGRUST_TTS_SHARED_LOCK_DIR']
        m.Controller(env)

    @patch('builtins.print')
    @patch.object(m.subprocess, 'Popen')
    def test_shared_tts_scaled(self, popen, _):
        lock = str(Path(self.env['PGRUST_GPU_LOCK_DIR']) / 'custom')
        self.env.update(PGRUST_TTS_SHARED_MAX_IN_FLIGHT='2', PGRUST_TTS_SHARED_LOCK_DIR=lock)
        self.manager = m.Controller(self.env)
        self.data['scale'] = [dict(node_id='local', stage='tts', desired=6)]
        m.Fleet(self.env).reconcile(self.desired())
        children = [c.kwargs['env'] for c in popen.call_args_list if c.args[0][-1] == 'tts']
        self.assertEqual(len(children), 6)
        for child in children:
            self.assertEqual(child['PGRUST_TTS_SHARED_LOCK_DIR'], lock)
            self.assertEqual(child['PGRUST_TTS_SHARED_MAX_IN_FLIGHT'], '2')
            self.assertEqual(child['PGRUST_TTS_MAX_IN_FLIGHT'], '1')

    def test_assignments(self):
        commands = self.desired()
        self.assertEqual(len(commands), 24)
        self.assertEqual(commands, self.desired(600))
        self.assertEqual(Counter('download' if cmd[0].endswith('download_worker') else cmd[-1]
                                 for cmd in commands.values()), {
            'job_init,metadata': 1, 'download': 2, 'watermark': 2, 'audio_chunk': 2,
            'stt': 2, 'translate': 6, 'tts': 3, 'clean_chunk': 1, 'separate_audio': 1,
            'overlay_chunk': 2, 'final_concat': 1, 'thumbnail': 1})

    def test_reject_conflicts(self):
        for change in [dict(PGRUST_AUTOSCALE='1'), dict(PGRUST_POOLS='{}'),
                       dict(PGRUST_POOL_PROFILE='typo')]:
            with self.assertRaises(ValueError):
                m.Controller(dict(self.env, **change))

    @patch('builtins.print')
    @patch.object(m.subprocess, 'Popen')
    def test_manual_drain_and_restore(self, popen, _):
        popen.side_effect = lambda *a, **kw: Mock(returncode=None, **{'poll.return_value': None})
        self.env['PGRUST_LAMA_DEVICES'] = '2'
        fleet = m.Fleet(self.env)
        fleet.reconcile(self.desired())
        children = {c.args[0][-1]: c.kwargs['env'] for c in popen.call_args_list}
        self.assertEqual(children['clean_chunk']['PGRUST_LAMA_DEVICE'], '2')
        self.assertEqual(children['separate_audio']['PGRUST_SEP_DEVICE'], '0')
        self.data['scale'] = [dict(node_id='local', stage='separate_audio', desired=0)]
        name = 'local-separate_audio-0'
        child = fleet.children[name]
        self.data['workers'] = [dict(worker_id=name, node_id='local', online=True, leased=1)]
        reduced = self.desired()
        self.assertEqual(set(fleet.children) - set(reduced), {'local-separate_audio-0'})
        fleet.reconcile(reduced)
        fleet.reconcile(reduced)
        self.data['scale'][0]['desired'] = -1
        fleet.reconcile(self.desired())
        child.terminate.assert_called_once_with()
        child.kill.assert_not_called()
        self.assertIs(fleet.children[name], child)
        self.assertEqual(fleet.stopping, {name})
        self.assertEqual(fleet.last_counts['desired']['separate_audio'], 1)
        self.assertEqual(fleet.last_counts['active']['separate_audio'], 0)
        self.assertEqual(fleet.last_counts['draining']['separate_audio'], 1)
        self.assertEqual(popen.call_count, 24)
        child.poll.return_value = child.returncode = 0
        fleet.reconcile(self.desired())
        fleet.reconcile(self.desired())
        self.assertIsNot(fleet.children[name], child)
        self.assertFalse(fleet.stopping)
        self.assertEqual(popen.call_count, 25)
        self.data['scale'] = [dict(node_id='local', stage='translate', desired=8)]
        self.assertEqual(len(self.desired()), 26)

    @patch('builtins.print')
    @patch.object(m.subprocess, 'Popen')
    def test_maintenance_defers_replacement_and_scale(self, popen, _):
        popen.side_effect = lambda *a, **kw: Mock(returncode=None, **{'poll.return_value': None})
        fleet = m.Fleet(self.env)
        fleet.reconcile(self.desired())
        name = 'local-tts-0'
        exited = fleet.children[name]
        self.data.update(draining=True, scale=[dict(node_id='local', stage='translate', desired=7)])
        self.assertIsNone(self.desired())
        fleet.reconcile(self.desired())
        exited.poll.return_value = exited.returncode = 0
        fleet.reconcile(self.desired())
        self.assertNotIn(name, fleet.children)
        self.assertIsNone(fleet.last_counts['desired'])
        self.assertEqual(popen.call_count, 24)
        for child in [exited, *fleet.children.values()]:
            child.terminate.assert_not_called()
        self.data['draining'] = False
        fleet.reconcile(self.desired())
        self.assertIsNot(fleet.children[name], exited)
        self.assertIn('local-translate-6', fleet.children)
        self.assertEqual(popen.call_count, 26)

    def test_pool_limits_and_clear(self):
        maxima = dict(job_init=2, download=4, watermark=4, audio_chunk=4, stt=4,
                      translate=12, tts=6, clean_chunk=1, separate_audio=1,
                      overlay_chunk=4, final_concat=2, thumbnail=2)
        initial = self.manager.targets.copy()
        self.assertEqual(maxima.keys(), initial.keys())
        for role, maximum in maxima.items():
            self.assertEqual(self.manager.config[role], [0, initial[role], maximum])
            for value, expected in [(0, 0), (maximum, maximum), (64, maximum), (-1, initial[role])]:
                with self.subTest(role=role, desired=value):
                    self.data['scale'] = [dict(node_id='local', stage=role, desired=value)]
                    self.assertEqual(self.manager.plan(self.data, 0), {**initial, role: expected})

    @patch('builtins.print')
    @patch.object(m.subprocess, 'Popen')
    def test_cpu_separator_children(self, popen, _):
        script = Path(self.env['PGRUST_ARTIFACT_ROOT']) / 'sep_tiger.py'
        script.touch(mode=0o755)
        env = dict(self.env, PGRUST_SEP_DEVICE='cpu', PGRUST_SEP_BIN=str(script), PGRUST_LAMA_DEVICES='2')
        env.pop('PGRUST_SEP_PRESET', None)
        m.Controller(env)
        m.Fleet(env).reconcile(self.desired())
        child = next(c.kwargs['env'] for c in popen.call_args_list if c.args[0][-1] == 'separate_audio')
        self.assertEqual(child['PGRUST_SEP_PRESET'], 'tiger-onnx')
        self.assertEqual(child['PGRUST_SEP_BIN'], str(script))
        self.assertEqual(child['PGRUST_SEP_DEVICE'], 'cpu')
        env.pop('PGRUST_POOL_PROFILE')
        m.Controller(env)
        m.Fleet(env).reconcile({'local-clean_chunk-0': ['worker', '--stages', ','.join(m.ROLES['clean_chunk'])]})
        child = popen.call_args.kwargs['env']
        self.assertEqual(child['PGRUST_LAMA_DEVICE'], '2')
        self.assertEqual(child['PGRUST_SEP_DEVICE'], 'cpu')

    @patch.object(m.sys, 'platform', 'linux')
    def test_linux_cpu_tiger_executable(self):
        script = Path(self.env['PGRUST_ARTIFACT_ROOT']) / 'sep_tiger.py'
        env = dict(self.env, PGRUST_SEP_DEVICE='cpu', PGRUST_SEP_BIN=str(script))
        env.pop('PGRUST_SEP_PRESET', None)
        with self.assertRaisesRegex(ValueError, 'absolute executable'):
            m.Controller(dict(env))
        script.mkdir()
        with self.assertRaisesRegex(ValueError, 'absolute executable'):
            m.Controller(dict(env))
        script.rmdir()
        script.touch(mode=0o755)
        access = m.os.access
        with patch.object(m.os, 'access', side_effect=lambda p, mode: False if p == script else access(p, mode)) as check:
            with self.assertRaisesRegex(ValueError, 'absolute executable'):
                m.Controller(dict(env))
            check.assert_any_call(script, m.os.X_OK)
        m.Controller(dict(env))
        env.pop('PGRUST_POOL_PROFILE')
        with self.assertRaisesRegex(ValueError, 'matching bundled'):
            m.Controller(env)

    @patch.object(m.os, 'sched_getaffinity', create=True, return_value={0, 1})
    @patch.object(m.os, 'getloadavg', create=True, return_value=(0, 0, 0))
    @patch.object(m.Path, 'read_text', return_value='MemAvailable: 16000000 kB')
    @patch.object(m.shutil, 'disk_usage', return_value=Mock(free=2**34))
    @patch.object(m.subprocess, 'check_output', return_value='5000, 1')
    def test_cpu_tiger_probe(self, query, *_):
        script = Path(self.env['PGRUST_ARTIFACT_ROOT']) / 'sep_tiger.py'
        script.touch(mode=0o755)
        env = dict(self.env, PGRUST_SEP_DEVICE='cpu', PGRUST_SEP_PRESET='tiger-onnx',
                   PGRUST_SEP_BIN=str(script), PGRUST_LAMA_GPU='0')
        host = dict(online=True, free_disk_mb=4000, min_disk_headroom_mb=1024, total_cpu_millis=2000)
        self.assertTrue(m.resources(env, 'clean_chunk', host))
        self.assertFalse(m.resources(dict(env, PGRUST_SEP_BIN='Sep_Tiger.py'), 'clean_chunk', host))
        query.assert_not_called()
        for change in [dict(PGRUST_LAMA_GPU='1'), dict(PGRUST_SEP_DEVICE='0')]:
            self.assertTrue(m.resources(dict(env, **change), 'clean_chunk', host))
            query.assert_called_once()
            query.reset_mock()

    def test_tiger_cpu_cli(self):
        from deploy import sep_tiger
        with patch.object(sep_tiger, 'separate') as separate:
            sep_tiger.main(['model', 'source', 'destination', '--tiger-onnx', '--device', 'cpu'])
            separate.assert_called_once_with(Path('model'), Path('source'), Path('destination'), 'cpu')

    def test_cpu_separator_pairing(self):
        for preset, binary in [('htdemucs', 'htdemucs.py'), ('tiger-dnr', 'sep_charon_bin')]:
            m.Controller(dict(self.env, PGRUST_SEP_PRESET=preset, PGRUST_SEP_DEVICE='cpu', PGRUST_SEP_BIN=binary))
        for preset, binary in [('tiger-onnx', ''), ('tiger-onnx', 'sep_tiger.exe'),
                               ('tiger-onnx', 'wrapper'), ('htdemucs', 'sep_tiger.py'),
                               ('tiger-dnr', 'unknown'), ('tiger-dnr', 'sep_stem_bin')]:
            with self.subTest(preset=preset, binary=binary), self.assertRaisesRegex(ValueError, 'matching bundled'):
                m.Controller(dict(self.env, PGRUST_SEP_PRESET=preset, PGRUST_SEP_DEVICE='cpu', PGRUST_SEP_BIN=binary))
        with self.assertRaisesRegex(ValueError, 'numeric CUDA ordinal'):
            m.Controller(dict(self.env, PGRUST_SEP_PRESET='tiger-onnx', PGRUST_SEP_DEVICE='cuda'))

    def test_profile_alone(self):
        env = {k: v for k, v in self.env.items() if k in (
            'PGRUST_POOL_PROFILE', 'PGRUST_NODE_ID', 'PGRUST_WORKER_TOKEN', 'PGRUST_SOURCE_ROOT',
            'PGRUST_ARTIFACT_ROOT', 'PGRUST_CONTROL_PLANE_URL', 'PGRUST_GPU_LOCK_DIR')}
        m.Controller(env)
        self.assertEqual(env['PGRUST_TTS_SHARED_MAX_IN_FLIGHT'], '1')
        self.assertEqual(Path(env['PGRUST_TTS_SHARED_LOCK_DIR']), Path(env['PGRUST_GPU_LOCK_DIR']) / 'tts')
        for key in ('PGRUST_GPU_GUARD', 'PGRUST_TTS_MAX_IN_FLIGHT', 'PGRUST_GPU_MIN_FREE_MB',
                    'PGRUST_GPU_RESERVE_MB', 'CUDA_DEVICE_ORDER', 'PGRUST_AUTOSCALE'):
            self.assertEqual(env[key], self.env[key])
            with self.assertRaises(ValueError):
                m.Controller(dict(env, **{key: 'bad'}))

    @patch.object(m, 'build_opener')
    def test_handshake(self, opener):
        response = opener.return_value.open.return_value.__enter__.return_value
        response.read.return_value = m.json.dumps(self.data)
        with self.assertRaises(ValueError):
            m.status(self.env)
        self.data.update(pool_profile=m.PROFILE, pool_node_id='local', pool_bounds=m.SPECIALIZED,
                         pool_stages=m.SPECIALIZED_ROLES, autoscale=False)
        response.read.return_value = m.json.dumps(self.data)
        self.assertEqual(m.status(self.env), self.data)

    def test_clear_node_inherits_global(self):
        self.data['scale'] = [dict(node_id='*', stage='job_init', desired=2),
                              dict(node_id='local', stage='job_init', desired=-1)]
        self.assertEqual(len(self.desired()), 25)
        self.data['scale'][0]['desired'] = -1
        self.assertEqual(len(self.desired()), 24)
