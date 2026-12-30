import copy
import json
import importlib.util
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location("funasr_launcher", Path(__file__).with_name("funasr_launcher.py"))
launcher = importlib.util.module_from_spec(spec)
spec.loader.exec_module(launcher)


class LauncherTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.env = {"PGRUST_FUNASR_ENABLED": "1", "PGRUST_FUNASR_PYTHON": sys.executable}
        for name in ("MODEL", "VAD_MODEL", "PUNC_MODEL", "ARTIFACT_ROOT"):
            directory = root / name
            directory.mkdir()
            self.env["PGRUST_FUNASR_" + name] = str(directory)
            if name != "ARTIFACT_ROOT":
                for required in ("config.yaml", "configuration.json", "model.pt"):
                    (directory / required).touch()
        self.config = launcher.settings(self.env)

    def health(self):
        return dict(engine="funasr_local", ready=True, vad=True, punctuation=True,
                    sentence_timestamp=True, batch_size_s=30, device="cpu",
                    ncpu=2, max_concurrency=1, artifact_root=self.config["paths"]["artifact_root"],
                    models={k: v for k, v in self.config["paths"].items() if k != "artifact_root"})

    def test_disabled_without_dependencies(self):
        self.assertIsNone(launcher.settings({}))
        with patch.dict(launcher.os.environ, {}, clear=True), patch.object(launcher.os, "execv") as execute:
            self.assertEqual(launcher.main([]), 0)
            self.assertEqual(launcher.main(["--wait-ready"]), 2)
            execute.assert_not_called()

    def test_offline_command_and_preserved_paths(self):
        args = launcher.command(self.config)
        self.assertEqual(args[:3], [sys.executable, "-m", "python_worker_sdk.funasr_service"])
        self.assertIn("18181", args)
        self.assertEqual(args[args.index("--device") + 1], "cpu")
        self.assertEqual(args[args.index("--ncpu") + 1], "2")
        self.assertIn(self.config["paths"]["artifact_root"], args)

    def test_missing_model_and_invalid_settings_fail(self):
        Path(self.env["PGRUST_FUNASR_MODEL"], "model.pt").unlink()
        with self.assertRaisesRegex(ValueError, "incomplete"):
            launcher.settings(self.env)
        for key, value in (("PGRUST_FUNASR_ENABLED", "yes"), ("PGRUST_FUNASR_PORT", "0")):
            env = dict(self.env, **{key: value})
            with self.assertRaises(ValueError):
                launcher.settings(env)

    def test_health_identity_and_models_fail_closed(self):
        launcher.validate_health(self.health(), self.config)
        for key, value in (("engine", "sherpa"), ("ready", False), ("ncpu", 4), ("batch_size_s", 1), ("max_concurrency", 2), ("models", {})):
            body = copy.deepcopy(self.health())
            body[key] = value
            with self.assertRaisesRegex(ValueError, "mismatch"):
                launcher.validate_health(body, self.config)

    def test_running_service_artifact_root_mismatch_rejected(self):
        body = self.health()
        body["artifact_root"] = self.temp.name
        with self.assertRaisesRegex(ValueError, "identity mismatch"):
            launcher.validate_health(body, self.config)
        del body["artifact_root"]
        with self.assertRaisesRegex(ValueError, "identity mismatch"):
            launcher.validate_health(body, self.config)

    def test_readiness_deadline(self):
        with patch.object(launcher.time, "monotonic", side_effect=[0, 181]):
            with self.assertRaisesRegex(ValueError, "deadline"):
                launcher.wait_ready(self.config)

    def test_readiness_success_and_wrong_engine(self):
        with patch.object(launcher.urllib.request, "build_opener") as opener:
            response = opener.return_value.open.return_value.__enter__.return_value
            response.read.return_value = json.dumps(self.health()).encode()
            launcher.wait_ready(self.config)
            self.assertEqual(opener.return_value.open.call_args.args[0], "http://127.0.0.1:18181/health")
            body = self.health()
            body["engine"] = "sherpa"
            response.read.return_value = json.dumps(body).encode()
            with self.assertRaisesRegex(ValueError, "mismatch"):
                launcher.wait_ready(self.config)

    def test_artifact_root_mismatch_prevents_wait(self):
        with patch.dict(launcher.os.environ, dict(self.env, PGRUST_ARTIFACT_ROOT=self.temp.name), clear=True):
            with patch.object(launcher, "wait_ready") as wait:
                self.assertEqual(launcher.main(["--wait-ready"]), 2)
                wait.assert_not_called()

    def test_cancellation_propagates(self):
        with patch.object(launcher.urllib.request, "build_opener") as opener:
            opener.return_value.open.side_effect = KeyboardInterrupt
            with self.assertRaises(KeyboardInterrupt):
                launcher.wait_ready(self.config)

    def test_exec_handoff_and_import_failure(self):
        with patch.dict(launcher.os.environ, self.env, clear=True), patch.object(launcher.os, "chdir"), patch.object(launcher.os, "execv") as execute:
            self.assertEqual(launcher.main([]), 0)
            execute.assert_called_once_with(self.config["python"], launcher.command(self.config))
            execute.side_effect = OSError("Python unavailable")
            self.assertEqual(launcher.main([]), 2)

    def test_redirect_rejected(self):
        with self.assertRaisesRegex(ValueError, "redirect mismatch"):
            launcher.NoRedirect().redirect_request(None, None, 302, "", {}, "http://example.invalid")

    def test_service_and_profile_contract(self):
        root = Path(__file__).parent
        overlay = (root / "worker-funasr.env.example").read_text()
        self.assertIn("PGRUST_STT_BIN=\n", overlay)
        self.assertIn("PGRUST_STT_URL=http://127.0.0.1:18181/stt", overlay)
        self.assertNotIn("PGRUST_TTS_", overlay)
        dropin = (root / "autoreup-workers-funasr.conf").read_text()
        self.assertIn("Requires=autoreup-funasr.service", dropin)
        self.assertIn("--wait-ready", dropin)
        service = (root / "autoreup-funasr.service").read_text()
        self.assertIn("KillMode=control-group", service)
        provision = (root / "provision.sh").read_text()
        self.assertNotIn("enable --now", provision)
        self.assertNotIn("systemctl start", provision)


if __name__ == "__main__":
    unittest.main()
