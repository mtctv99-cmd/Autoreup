import http.client
import json
from pathlib import Path
import socket
import sys
import tempfile
import threading
import types
import unittest
from unittest.mock import patch
import wave

from python_worker_sdk.funasr_local import LocalFunASR
from python_worker_sdk.funasr_service import make_server, main


class FunASRServiceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name).resolve()
        self.wav = self.root / "speech.wav"
        with wave.open(str(self.wav), "wb") as audio:
            audio.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
            audio.writeframes(b"\x01\x00" * 1600)
        self.calls = []
        self.recognize = lambda path: self.calls.append(path) or [dict(start_ms=0, end_ms=100, text="你好。")]
        self.server = make_server("127.0.0.1", 0, artifact_root=self.root,
                                  recognize=lambda path: self.recognize(path))
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()
        self.temp.cleanup()

    def request(self, method="POST", path="/stt", payload=None):
        conn = http.client.HTTPConnection(*self.server.server_address, timeout=3)
        conn.request(method, path, body=None if method == "GET" else json.dumps(payload or {"wav_path": str(self.wav)}),
                     headers={"Content-Type": "application/json"})
        response = conn.getresponse()
        status, body = response.status, json.loads(response.read())
        conn.close()
        return status, body

    def test_health_identifies_full_pipeline(self):
        status, body = self.request("GET", "/health")
        self.assertEqual(status, 200)
        self.assertEqual(body["engine"], "funasr_local")
        self.assertEqual(body["artifact_root"], str(self.root))
        for key in ("ready", "vad", "punctuation", "sentence_timestamp"):
            self.assertIs(body[key], True)
        self.assertEqual((body["batch_size_s"], body["max_concurrency"]), (30, 1))

    def test_relative_sentences_and_warm_instance_reused(self):
        for _ in range(2):
            status, body = self.request(payload={"wav_path": str(self.wav), "start_ms": 5000, "end_ms": 5100})
            self.assertEqual(status, 200)
            self.assertEqual(body, dict(engine="funasr_local", time_base="relative",
                                       segments=[dict(start_ms=0, end_ms=100, text="你好。")]))
        self.assertEqual(self.calls, [self.wav, self.wav])

    def test_paths_and_audio_fail_closed(self):
        for payload in ({"wav_path": str(self.root.parent / "missing.wav")}, {"wav_path": str(self.root)}, {"wav_path": 42}):
            self.assertEqual(self.request(payload=payload)[0], 400)
        outside = tempfile.NamedTemporaryFile(suffix=".wav", delete=False)
        try:
            outside.close()
            self.assertEqual(self.request(payload={"wav_path": outside.name})[0], 400)
        finally:
            Path(outside.name).unlink()
        self.assertEqual(self.calls, [])

    def test_errors_release_admission_without_fallback(self):
        def fail(_):
            raise RuntimeError("private model path")
        self.recognize = fail
        status, body = self.request()
        self.assertEqual((status, body["error"]), (500, "funasr_inference_failed"))
        self.assertNotIn("private", json.dumps(body))
        self.recognize = lambda _: []
        self.assertEqual(self.request()[0], 200)

    def test_busy_rejected_and_health_available_during_inference(self):
        entered, release = threading.Event(), threading.Event()
        def wait(_):
            entered.set()
            release.wait(3)
            return []
        self.recognize = wait
        first = threading.Thread(target=self.request)
        first.start()
        try:
            self.assertTrue(entered.wait(2))
            self.assertEqual(self.request()[0], 429)
            self.assertEqual(self.request("GET", "/health")[0], 200)
        finally:
            release.set()
            first.join(3)
        self.assertFalse(first.is_alive())

    def test_disconnect_does_not_commit_or_break_service(self):
        entered, release, finished = threading.Event(), threading.Event(), threading.Event()
        def wait(_):
            entered.set()
            release.wait(3)
            finished.set()
            return []
        self.recognize = wait
        data = json.dumps({"wav_path": str(self.wav)}).encode()
        sock = socket.create_connection(self.server.server_address)
        sock.sendall(b"POST /stt HTTP/1.1\r\nHost: localhost\r\nContent-Length: " + str(len(data)).encode() + b"\r\n\r\n" + data)
        self.assertTrue(entered.wait(2))
        sock.close()
        release.set()
        self.assertTrue(finished.wait(2))
        self.assertEqual(self.request("GET", "/health")[0], 200)

    def test_no_other_endpoints_or_public_bind(self):
        self.assertEqual(self.request("GET", "/tts")[0], 404)
        self.assertEqual(self.request(path="/translate")[0], 404)
        with self.assertRaises(ValueError):
            make_server("0.0.0.0", 0, artifact_root=self.root, recognize=self.recognize)


class FunASRAdapterTests(unittest.TestCase):
    def test_recognition_without_sentences_fails_instead_of_becoming_no_speech(self):
        adapter = object.__new__(LocalFunASR)
        adapter.model = types.SimpleNamespace(generate=lambda **_: [{"text": "recognized"}])
        with self.assertRaisesRegex(RuntimeError, "sentence timestamps"):
            adapter("test.wav")

    def test_missing_snapshots_fail_before_import_and_no_public_bind(self):
        with tempfile.TemporaryDirectory() as temp:
            with patch.dict(sys.modules, {"funasr": None}):
                with self.assertRaises(FileNotFoundError):
                    LocalFunASR(temp, temp, temp)
            args = ["--model", temp, "--vad-model", temp, "--punc-model", temp,
                    "--artifact-root", temp, "--host", "0.0.0.0"]
            with patch("python_worker_sdk.funasr_local.LocalFunASR") as load:
                with self.assertRaises(ValueError):
                    main(args)
                load.assert_not_called()

    def test_startup_import_failure_never_opens_health_socket(self):
        with tempfile.TemporaryDirectory() as temp:
            args = ["--model", temp, "--vad-model", temp, "--punc-model", temp,
                    "--artifact-root", temp]
            with patch("python_worker_sdk.funasr_local.LocalFunASR", side_effect=ImportError("funasr unavailable")):
                with patch("python_worker_sdk.funasr_service.make_server") as bind:
                    with self.assertRaises(ImportError):
                        main(args)
                    bind.assert_not_called()

    def test_benchmarked_generate_and_constructor_settings_preserved(self):
        with tempfile.TemporaryDirectory() as temp:
            paths = [Path(temp).resolve() / name for name in ("asr", "vad", "punc")]
            for path in paths:
                path.mkdir()
                for file in ("configuration.json", "config.yaml", "model.pt"):
                    (path / file).touch()
            calls = {}
            class Model:
                def __init__(self, **kwargs):
                    calls["init"] = kwargs
                def generate(self, **kwargs):
                    calls["generate"] = kwargs
                    return [{"sentence_info": [{"start": 10, "end": 80, "text": "你好！"}, {"start": 80, "end": 100, "text": "世界。"}]}]
            modules = dict(funasr=types.SimpleNamespace(AutoModel=Model),
                           torch=types.SimpleNamespace(set_num_interop_threads=lambda _: None))
            with patch.dict(sys.modules, modules):
                model = LocalFunASR(*paths, device="cpu", ncpu=2)
                self.assertEqual(model("test.wav"), [dict(start_ms=10, end_ms=80, text="你好！"), dict(start_ms=80, end_ms=100, text="世界。")])
            self.assertEqual(calls["generate"], dict(input="test.wav", sentence_timestamp=True, batch_size_s=30))
            self.assertEqual(calls["init"]["vad_model"], str(paths[1]))
            self.assertEqual(calls["init"]["punc_model"], str(paths[2]))
            self.assertFalse(calls["init"]["trust_remote_code"])
            self.assertTrue(calls["init"]["disable_update"])


if __name__ == "__main__":
    unittest.main()
