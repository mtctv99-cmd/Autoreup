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
        self.assertEqual(targets, {'mixed': 2, 'download': 1})
        commands = dict(m.commands(manager.node, targets))
        self.assertEqual(len(commands), 3)
        self.assertNotIn('download', commands['node-1-mixed-0'][-1])
        self.assertTrue(commands['node-1-download-0'][0].endswith('download_worker'))
        self.assertEqual(manager.plan(self.data, 600), targets)
        self.data['scale'] = [dict(node_id='*', stage='mixed', desired=0),
                              dict(node_id='node-1', stage='mixed', desired=9),
                              dict(node_id='*', stage='upload', desired=1)]
        self.assertEqual(manager.plan(self.data, 610), dict(mixed=4, download=1))
        self.data['scale'].pop(1)
        self.assertEqual(manager.plan(self.data, 620)['mixed'], 1)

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
        fleet.reconcile({})
        fleet.reconcile({})
        fleet.reconcile(desired)
        child.terminate.assert_called_once_with()
        popen.assert_called_once_with(['worker'], env=self.env)
        fleet.stop()
        child.wait.assert_called_once_with()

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
