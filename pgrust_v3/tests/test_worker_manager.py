import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from deploy import worker_manager as m


class ManagerTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.env = dict(PGRUST_ARTIFACT_ROOT=root.name, PGRUST_SOURCE_ROOT=root.name,
                        PGRUST_NODE_ID='node-1', PGRUST_WORKER_TOKEN='a'*64,
                        PGRUST_CONTROL_PLANE_URL='http://127.0.0.1:8088')
        self.data = dict(draining=False, low_disk=False, nodes=[], scale=[],
                         queues=[dict(stage='stt', runnable=1)], workers=[])

    def test_default_roles_and_manual_clamping(self):
        manager = m.Controller(self.env)
        targets = manager.plan(self.data, 0)
        self.assertEqual(targets, {'mixed': 2, 'download': 1, 'clean_chunk': 1})
        commands = dict(m.commands(manager.node, targets))
        self.assertEqual(len(commands), 4)
        self.assertEqual(commands['node-1-clean_chunk-0'][-1], 'clean_chunk,separate_audio')
        self.assertNotIn('clean_chunk', commands['node-1-mixed-0'][-1])
        self.assertIn('translate', commands['node-1-mixed-0'][-1])
        self.assertNotIn('download', commands['node-1-mixed-0'][-1])
        self.assertTrue(commands['node-1-download-0'][0].endswith('download_worker'))
        self.assertEqual(manager.plan(self.data, 600), targets)
        self.data['scale'] = [dict(node_id='*', stage='mixed', desired=0),
                              dict(node_id='node-1', stage='mixed', desired=9),
                              dict(node_id='*', stage='upload', desired=1)]
        self.assertEqual(manager.plan(self.data, 610), dict(mixed=4, download=1, clean_chunk=1))
        self.data['scale'].pop(1)
        self.assertEqual(manager.plan(self.data, 620)['mixed'], 1)

    @patch.object(m.subprocess, 'Popen')
    def test_clean_workers_are_pinned_without_restricting_other_stages(self, popen):
        env = dict(self.env, PGRUST_POOLS='{"mixed":[1,1,1]}', PGRUST_LAMA_DEVICES='1,0', PGRUST_SEP_PRESET='tiger-onnx')
        manager = m.Controller(env)
        fleet = m.Fleet(env)
        fleet.reconcile(dict(m.commands(manager.node, manager.targets)))
        self.assertEqual([c.kwargs['env'].get('PGRUST_LAMA_DEVICE') for c in popen.call_args_list],
                         [None, '1', '0'])
        self.assertEqual([c.kwargs['env'].get('PGRUST_SEP_DEVICE') for c in popen.call_args_list], [None, '1', '0'])
        self.assertNotIn('PGRUST_LAMA_DEVICE', env)
        for values in ('1,1', '0,01', '-1', '1,'):
            with self.assertRaises(ValueError):
                m.validate(dict(env, PGRUST_LAMA_DEVICES=values))
        with self.assertRaises(ValueError):
            m.validate(dict(self.env, PGRUST_POOLS='{"clean_chunk":[1,1,2]}'))
        self.assertEqual(m.pools('{"cpu":[1,1,1]}'), {'cpu': [1, 1, 1]})

    @patch.object(m, 'resources', return_value=True)
    def test_autoscale_breaks_streak_on_disconnect_maintenance_disk_and_checks_headroom(self, resources):
        manager = m.Controller(dict(self.env, PGRUST_AUTOSCALE='1'))
        for t in [0, 15, 30, 45]:
            self.assertEqual(manager.plan(self.data, t)['mixed'], 2)
        self.assertIsNone(manager.plan(None, 60))
        self.assertEqual(manager.plan(self.data, 75)['mixed'], 2)
        self.assertIsNone(manager.plan(dict(self.data, draining=True), 120))
        self.assertEqual(manager.plan(dict(self.data, low_disk=True), 180)['mixed'], 2)
        self.assertEqual(manager.plan(self.data, 195)['mixed'], 2)
        resources.return_value = False
        self.assertEqual(manager.plan(self.data, 255)['mixed'], 2)
        resources.return_value = True
        self.assertEqual(manager.plan(self.data, 270)['mixed'], 3)
        self.assertEqual(manager.plan(self.data, 315)['mixed'], 3)
        self.data.update(queues=[], workers=[dict(node_id='node-1', worker_id=f'node-1-mixed-{i}',
                                                  online=True, leased=0) for i in range(3)])
        self.data['workers'][0]['leased'] = 1
        self.assertEqual(manager.plan(self.data, 340)['mixed'], 3)
        self.data['workers'][0]['leased'] = 0
        self.assertEqual(manager.plan(self.data, 355)['mixed'], 3)
        self.assertEqual(manager.plan(self.data, 640)['mixed'], 3)
        self.assertEqual(manager.plan(self.data, 655)['mixed'], 2)

    @patch.object(m.subprocess, 'Popen')
    def test_drain_once_before_replacing(self, popen):
        child = popen.return_value
        child.poll.return_value = None
        fleet = m.Fleet(self.env)
        desired = {'abc': ['worker']}
        fleet.reconcile(desired)
        self.assertEqual(fleet.last_counts['active'], {'unknown': 1})
        fleet.reconcile({})
        self.assertEqual(fleet.last_counts['draining'], {'unknown': 1})
        fleet.reconcile({})
        fleet.reconcile(desired)
        child.terminate.assert_called_once_with()
        popen.assert_called_once_with(['worker'], env=self.env)
        fleet.stop()
        child.wait.assert_called_once_with()

    @patch.object(m.subprocess, 'Popen')
    def test_counts_preserve_node_and_role_boundaries(self, popen):
        popen.return_value.poll.return_value = None
        fleet = m.Fleet(self.env)
        desired = dict(m.commands('node-1', {'tts': 2, 'fast-tts': 1},
                                  {'tts': ['tts'], 'fast-tts': ['tts']}))
        for name in ('other-node-tts-0', 'tts-0', 'node-1-tts-x', 'node-1-tts-01'):
            desired[name] = ['worker']
        fleet.reconcile(desired)
        expected = {'tts': 2, 'fast-tts': 1, 'unknown': 4}
        self.assertEqual(fleet.last_counts['desired'], expected)
        self.assertEqual(fleet.last_counts['active'], expected)
        fleet.reconcile({'node-1-tts-0': desired['node-1-tts-0']})
        self.assertEqual(fleet.last_counts['active'], {'tts': 1})
        self.assertEqual(fleet.last_counts['draining'], dict(expected, tts=1))

    @patch.object(m.os, 'sched_getaffinity', create=True, return_value={0, 1})
    @patch.object(m.os, 'getloadavg', create=True, return_value=(0, 0, 0))
    @patch.object(m.Path, 'read_text', return_value='MemAvailable: 4000000 kB')
    @patch.object(m.subprocess, 'check_output', return_value='500, 1')
    def test_tiger_only_needs_per_slot_vram(self, query, *_):
        env = dict(self.env, PGRUST_SEP_PRESET='tiger-onnx', PGRUST_LAMA_DEVICES='0,1')
        host = dict(online=True, free_disk_mb=4000, min_disk_headroom_mb=1024, total_cpu_millis=2000)
        self.assertFalse(m.resources(env, 'clean_chunk', host, 1))
        self.assertEqual(query.call_args.args[0][-2:], ['-i', '1'])
        query.return_value = '5000, 1'
        self.assertTrue(m.resources(env, 'clean_chunk', host, 1))

    def test_remote_auth_and_volume(self):
        for settings in (dict(PGRUST_DATABASE_URL='unsafe'), dict(PGRUST_POOLS='{"mixed":[4,1,4]}'),
                         dict(PGRUST_CONTROL_PLANE_URL='http://node'), dict(PGRUST_CONTROL_PLANE_URL='https://node')):
            with self.assertRaises(ValueError):
                m.validate(dict(self.env, **settings))
        with self.assertRaises(ValueError):
            m.validate(dict(self.env, PGRUST_AUTOSCALE='1', PGRUST_POOLS='{"mixed":[0,0,4]}'))
        volume = str(m.uuid.uuid4())
        marker = Path(self.env['PGRUST_ARTIFACT_ROOT']) / '.pgrust-volume-id'
        marker.write_text(volume)
        remote = dict(self.env, PGRUST_CONTROL_PLANE_URL='https://node', PGRUST_ARTIFACT_VOLUME_ID=volume)
        self.assertEqual(m.validate(remote)[0], 'node-1')
        marker.write_text(str(m.uuid.uuid4()))
        with self.assertRaises(ValueError):
            m.validate(remote)
