"""Offline protocol tests. All HTTP requests terminate on an ephemeral loopback mock."""
import hashlib
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from threading import Thread
import unittest
from urllib.parse import parse_qs


class BridgeTests(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.task = 'ext_123456789abc'
        self.status = 'pending'
        self.url = ''
        self.platform = 'youtube'
        self.channel = 'test'
        self.drop = False
        self.ready = True
        fixture = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                fixture.calls.append((self.command, self.path))
                if self.headers.get('X-API-Key') != 'mock-only':
                    return self.send_error(403)
                if self.path == '/api/v2/external/channels':
                    data = dict(channels=[dict(id='test', platform=fixture.platform, session_ready=fixture.ready)])
                elif self.path == '/api/v2/external/upload' and self.command == 'POST':
                    fixture.form = parse_qs(self.rfile.read(int(self.headers['Content-Length'])).decode())
                    if fixture.drop:
                        return
                    data = dict(task_id=fixture.task, channel_id='test', platform=fixture.platform, status='pending')
                elif self.path == '/api/v2/external/upload/' + fixture.task:
                    data = dict(task_id=fixture.task, channel_id=fixture.channel, platform=fixture.platform,
                                status=fixture.status, uploaded_video_url=fixture.url)
                else:
                    return self.send_error(404)
                self.send_response(200)
                self.end_headers()
                self.wfile.write(json.dumps(dict(ok=True, **data)).encode())

            do_POST = do_GET

        server = HTTPServer(('127.0.0.1', 0), Handler)
        self.addCleanup(server.server_close)
        thread = Thread(target=server.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.video = root / 'a b.mp4'
        self.video.write_bytes(b'mock data')
        self.item = dict(intent_key='intent', destination='test', profile_id='test', platform='youtube',
                         final_artifact_key=self.video.name, state='ready', final_revision=1)
        self.approval = dict(channel_id='test', platform='youtube', title='Offline & test',
                             final_artifact_key=self.video.name, sha256=hashlib.sha256(b'mock data').hexdigest())
        self.config = dict(port=server.server_port, enabled=True, ledger=str(root / 'ledger.sqlite'),
                           approvals={'intent': self.approval})
        self.path = root / 'bridge.json'
        self.env = dict(PGRUST_SEVER_CONFIG=str(self.path), PGRUST_ARTIFACT_ROOT=str(root),
                        SEVER_API_KEY='mock-only', PGRUST_SEVER_WORKER_LIVE='1')
        if os.name == 'nt':
            self.env['SystemRoot'] = os.environ['SystemRoot']

    def invoke(self, action='submit'):
        self.path.write_text(json.dumps(self.config), encoding='utf-8')
        result = subprocess.run([sys.executable, str(Path(__file__).resolve().parents[1] / 'sever_upload.py')],
                                input=json.dumps(dict(action=action, item=self.item)), env=self.env,
                                capture_output=True, text=True, check=True, timeout=8)
        self.assertNotIn('mock-only', result.stdout + result.stderr)
        return json.loads(result.stdout)

    def test_requires_live_config_approval_and_content(self):
        self.env.pop('PGRUST_SEVER_WORKER_LIVE')
        self.assertNotEqual(self.invoke()['outcome'], 'confirmed')
        self.env['PGRUST_SEVER_WORKER_LIVE'] = '1'
        self.config['enabled'] = False
        self.invoke()
        self.config['enabled'] = True
        self.video.write_bytes(b'changed')
        self.invoke()
        self.config['approvals'] = {}
        self.assertEqual(self.invoke()['outcome'], 'retryable')
        self.assertEqual(self.calls, [])

    def test_operator_only_checks_snapshot_even_with_config_and_receipt(self):
        self.env['PGRUST_UPLOAD_OPERATOR_ONLY'] = 'true'
        self.item['state'] = 'retry_wait'
        self.invoke()
        snapshot = dict(self.approval, source='operator', intent_key='intent', final_revision=1)
        for change in (dict(source='profile_auto'), dict(final_revision=True), dict(intent_key='other')):
            self.item['publish_authorization'] = dict(snapshot, **change)
            self.invoke()
        self.item['publish_authorization'] = snapshot
        self.env['PGRUST_UPLOAD_OPERATOR_ONLY'] = 'True'
        self.invoke()
        self.assertEqual(self.calls, [])
        self.env['PGRUST_UPLOAD_OPERATOR_ONLY'] = 'true'
        self.config['approvals']['intent'] = dict(snapshot, title='config override')
        self.invoke()
        self.assertEqual(self.form['title'], [snapshot['title']])
        self.item['state'] = 'unknown'
        self.item['publish_authorization'] = dict(snapshot, source='profile_auto')
        self.assertEqual(self.invoke('reconcile')['outcome'], 'retry_later')
        self.assertEqual([m for m, _ in self.calls], ['GET', 'POST'])
        self.item['publish_authorization'] = snapshot
        self.invoke('reconcile')
        self.assertEqual([m for m, _ in self.calls], ['GET', 'POST', 'GET'])

    def test_lost_receipt_never_reposts(self):
        self.drop = True
        self.assertEqual(self.invoke()['outcome'], 'ambiguous_unknown')
        self.assertEqual(self.invoke('reconcile')['outcome'], 'retry_later')
        self.invoke()
        self.assertEqual([method for method, _ in self.calls], ['GET', 'POST'])

    def test_reconcile_requires_matching_done_url(self):
        self.assertEqual(self.invoke('reconcile')['outcome'], 'retry_later')
        self.assertEqual(self.calls, [])
        self.ready = False
        self.assertEqual(self.invoke()['outcome'], 'retryable')
        self.ready = True
        self.assertEqual(self.invoke()['outcome'], 'ambiguous_unknown')
        self.assertEqual(self.form['video_path'], [str(self.video.resolve())])
        self.assertEqual(self.form['title'], ['Offline & test'])
        self.assertEqual(self.form['publish_mode'], ['schedule'])
        self.invoke()
        self.url = 'https://youtu.be/abcdefghijk'
        self.assertEqual(self.invoke('reconcile')['outcome'], 'retry_later')
        self.status = 'done'
        self.channel = 'wrong'
        self.assertEqual(self.invoke('reconcile')['outcome'], 'retry_later')
        self.channel = 'test'
        self.url = 'https://youtube.com.example.invalid/watch?v=abcdefghijk'
        self.assertEqual(self.invoke('reconcile')['outcome'], 'retry_later')
        self.url = 'https://www.youtube.com/watch?v=abcdefghijk'
        self.assertEqual(self.invoke('reconcile')['external_id'], self.url)
        self.assertEqual(sum(m == 'POST' for m, _ in self.calls), 1)

    def test_all_platforms_worker_authorization_metadata_and_one_post(self):
        urls = {'youtube':'https://youtu.be/abcdefghijk',
                'tiktok':'https://www.tiktok.com/@tester/video/123456789',
                'facebook':'https://www.facebook.com/reel/123456789'}
        for platform,url in urls.items():
            with self.subTest(platform=platform):
                self.task="ext_"+format(list(urls).index(platform)+1,"012x")
                self.platform=platform
                self.item['platform']=platform
                self.item['intent_key']=platform
                self.item['publish_authorization']=dict(self.approval, platform=platform,
                    source='operator',intent_key=platform,final_revision=1,
                    description='Description & metadata',caption='caption',tags=['one','hai'],
                    publish_mode='immediately')
                self.config.pop('approvals',None)
                self.status='pending'
                self.assertEqual(self.invoke()['outcome'],'ambiguous_unknown')
                self.assertEqual(self.form['description'],['Description & metadata'])
                self.assertEqual(json.loads(self.form['tags'][0]),['one','hai'])
                self.assertEqual(self.form['publish_mode'],['immediately'])
                self.status='done'
                self.url=url
                self.assertEqual(self.invoke('reconcile')['external_id'],url)
                self.invoke()
        self.assertEqual(sum(m=='POST' for m,_ in self.calls),3)

    def test_auto_snapshot_and_mismatched_revision(self):
        self.config['approvals']={}
        self.item['publish_authorization']=dict(self.approval,source='profile_auto',intent_key='intent',final_revision=2)
        self.assertEqual(self.invoke()['outcome'],'ambiguous_unknown')
        self.assertEqual(self.calls,[])
        self.item['publish_authorization']['final_revision']=1
        self.assertEqual(self.invoke()['outcome'],'ambiguous_unknown')
        self.assertEqual(sum(m=='POST' for m,_ in self.calls),1)

    def test_concurrent_submissions_share_unique_reservation(self):
        from concurrent.futures import ThreadPoolExecutor
        self.path.write_text(json.dumps(self.config),encoding='utf-8')
        command=[sys.executable,str(Path(__file__).resolve().parents[1]/'sever_upload.py')]
        def submit(_):
            return subprocess.run(command,input=json.dumps(dict(action='submit',item=self.item)),
                env=self.env,capture_output=True,text=True,check=True,timeout=8)
        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(submit,range(2)))
        self.assertEqual(sum(m=='POST' for m,_ in self.calls),1)


if __name__ == '__main__':
    unittest.main()
