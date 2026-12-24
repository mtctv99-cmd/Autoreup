import json
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from python_worker_sdk.translate_local import LocalTranslation
from python_worker_sdk.models import PermanentTaskError


class TranslationHttpTests(unittest.TestCase):
    def test_preserves_order_and_keeps_provider_errors_out_of_output(self):
        class Provider(BaseHTTPRequestHandler):
            status = 200
            requests = []

            def log_message(self, *_):
                pass

            def do_POST(self):
                self.requests.append((self.path, json.loads(self.rfile.read(int(self.headers['Content-Length'])))))
                self.send_response(self.status)
                self.end_headers()
                if self.status == 200:
                    translations = [{'index': 1, 'translated': 'Tạm biệt'}, {'index': 0, 'translated': 'Xin chào'}]
                    body = {'choices': [{'message': {'content': json.dumps({'translations': translations})}}]}
                    self.wfile.write(json.dumps(body).encode())

        with ThreadingHTTPServer(('127.0.0.1', 0), Provider) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                translator = LocalTranslation(server.server_port, 'fixture-model')
                self.assertEqual(translator(['你好', '再见'], 'vi'), ['Xin chào', 'Tạm biệt'])
                path, body = Provider.requests[0]
                self.assertEqual(path, '/v1/chat/completions')
                self.assertEqual(body['model'], 'fixture-model')
                Provider.status = 429
                with self.assertRaisesRegex(RuntimeError, '429'):
                    translator(['你好'], 'vi')
                Provider.status = 401
                with self.assertRaisesRegex(PermanentTaskError, '401'):
                    translator(['你好'], 'vi')
            finally:
                server.shutdown()
                thread.join()
