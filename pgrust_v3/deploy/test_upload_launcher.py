import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("upload_launcher", HERE / "upload_launcher.py")
launcher = importlib.util.module_from_spec(spec)
spec.loader.exec_module(launcher)


class LauncherTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.art = self.root / "artifacts"
        self.art.mkdir()
        self.config = self.root / "gateway.json"
        self.config.write_text(json.dumps({"enabled": True, "port": 8123, "ledger": str(self.root / "ledger.sqlite")}))
        self.env = {"PGRUST_UPLOAD_MODE": "live", "PGRUST_DATABASE_URL": "postgres://fixture",
                    "PGRUST_UPLOAD_LIVE_CONFIRM": "I_ACCEPT_LIVE_UPLOAD",
                    "PGRUST_UPLOAD_WORKER_BIN": sys.executable, "PGRUST_UPLOAD_PYTHON": sys.executable,
                    "PGRUST_SEVER_CONFIG": str(self.config), "PGRUST_ARTIFACT_ROOT": str(self.art),
                    "SEVER_API_KEY": "fixture-secret"}

    def test_default_disabled_without_dependencies(self):
        self.assertEqual(launcher.command({}), ("disabled", []))

    def test_live_args_are_separate_and_explicit(self):
        mode, args = launcher.command(self.env, True)
        self.assertEqual(mode, "live")
        self.assertIn("--once", args)
        self.assertIn("--live", args)
        self.assertEqual(args[args.index("--adapter-cmd") + 1], sys.executable)
        self.assertEqual(args[-4:], ["--adapter-timeout", "300", "--profile-lease-ttl", "420"])
        self.assertNotIn("fixture-secret", " ".join(args))

    def test_operator_only_requires_strict_boolean_and_live_confirmation(self):
        self.assertNotIn("--operator-only", launcher.command(self.env)[1])
        env = dict(self.env, PGRUST_UPLOAD_OPERATOR_ONLY="true")
        self.assertIn("--operator-only", launcher.command(env)[1])
        self.assertIn("--operator-only", launcher.command(dict(env, PGRUST_UPLOAD_MODE="dry-run"))[1])
        with self.assertRaises(ValueError):
            launcher.command(dict(env, PGRUST_UPLOAD_LIVE_CONFIRM=""))
        for invalid in ("1", "", "True", "operator"):
            with self.assertRaises(ValueError):
                launcher.command(dict(env, PGRUST_UPLOAD_OPERATOR_ONLY=invalid))

    def test_missing_optin_rejected(self):
        for key in ("PGRUST_UPLOAD_LIVE_CONFIRM", "SEVER_API_KEY", "PGRUST_DATABASE_URL"):
            env = dict(self.env)
            del env[key]
            with self.assertRaises(ValueError):
                launcher.command(env)

    def test_unsafe_config_and_lease_rejected(self):
        for update in ({"PGRUST_PROFILE_LEASE_TTL": "300"}, {"PGRUST_UPLOAD_MODE": "automatic"},
                       {"PGRUST_ARTIFACT_ROOT": str(self.root)}):
            with self.assertRaises(ValueError):
                launcher.command(dict(self.env, **update))

    def test_dryrun_needs_no_gateway(self):
        env = {"PGRUST_UPLOAD_MODE": "dry-run", "PGRUST_DATABASE_URL": "postgres://fixture",
               "PGRUST_UPLOAD_WORKER_BIN": sys.executable}
        self.assertEqual(launcher.command(env)[1], [sys.executable, "--dry-run"])

    @unittest.skipIf(os.name == "nt", "POSIX executable mode")
    def test_nonexecutable_binary_rejected(self):
        path = self.root / "not-executable"
        path.write_text("fixture")
        path.chmod(0o600)
        with self.assertRaises(ValueError):
            launcher.command(dict(self.env, PGRUST_UPLOAD_WORKER_BIN=str(path)))
        with self.assertRaises(ValueError):
            launcher.command(dict(self.env, PGRUST_UPLOAD_PYTHON=str(path)))

    def test_check_does_not_exec_or_disclose(self):
        env = dict(os.environ, **self.env)
        result = subprocess.run([sys.executable, str(HERE / "upload_launcher.py"), "--check"],
                                env=env, text=True, capture_output=True, timeout=5)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("fixture-secret", result.stdout + result.stderr)
        self.assertEqual(json.loads(result.stdout), {"mode": "live", "check": True})


if __name__ == "__main__":
    unittest.main()
