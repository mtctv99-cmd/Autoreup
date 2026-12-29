import errno
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

import numpy as np
import soundfile as sf

CPU = 'CPUExecutionProvider'
GPU = 'CUDAExecutionProvider'


class TigerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.model = root / 'model.onnx'
        self.model.write_bytes(b'mock')
        self.src = root / 'in.wav'
        self.out = root / 'out'
        sf.write(self.src, np.zeros((5, 2)), 44100)
        self.args = [str(self.model), str(self.src), str(self.out), '--tiger-onnx']
        self.torch = MagicMock(spec=['set_num_threads', 'set_num_interop_threads', 'hann_window',
            'stft', 'istft', 'view_as_real', 'complex', 'from_numpy'])
        self.ort = MagicMock()
        self.ort.get_available_providers.return_value = [CPU, GPU]
        self.session = self.ort.InferenceSession.return_value
        self.session.get_providers.return_value = [CPU]
        self.session.run.return_value = [np.arange(6, dtype='float32').reshape(1, 6, 1)]
        self.torch.istft.return_value.numpy.return_value = np.ones(12) * 0.25
        for ctx in (patch.dict(os.environ), patch.dict(sys.modules, torch=self.torch, onnxruntime=self.ort),
                    patch('sys.stdout', new_callable=io.StringIO)):
            ctx.start()
            self.addCleanup(ctx.stop)
        os.environ.pop('PGRUST_SEP_DEVICE', None)
        spec = importlib.util.spec_from_file_location('sep_tiger', Path(__file__).with_name('sep_tiger.py'))
        self.app = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.app)
        self.app.STEP, self.app.WINDOW = 4, 12
        self.app.SHA256 = hashlib.sha256(b'mock').hexdigest()

        os.environ['PGRUST_GPU_LOCK_DIR'] = str(root)
        probe = patch.object(self.app, '_available_bytes', return_value=10 * 1024**3)
        self.memory = probe.start()
        self.addCleanup(probe.stop)

    def test_memory_denial_and_release(self):
        self.memory.return_value -= 1
        with self.assertRaisesRegex(RuntimeError, '10 GiB'):
            self.app.main(self.args + ['--device=cpu'])
        self.memory.side_effect = OSError('probe failed')
        with self.assertRaisesRegex(RuntimeError, 'RAM unknown'):
            self.app.main(self.args + ['--device=cpu'])
        self.ort.InferenceSession.assert_not_called()
        self.assertFalse(self.out.exists())

    def assert_capacity(self):
        with patch('sys.stderr', new_callable=io.StringIO) as err:
            self.assertEqual(self.app.cli(self.args + ['--device=cpu']), 75)
            self.assertEqual(err.getvalue(), 'PGRUST_TIGER_CPU_BUSY\n')

    def test_cli_capacity(self):
        with self.app._cpu_lock():
            adapter = Path(__file__).resolve().with_name('sep_tiger.py')
            result = subprocess.run(
                [sys.executable, '-B', '-S', str(adapter), *self.args, '--device=cpu'],
                cwd=self.model.parent, capture_output=True, text=True, timeout=10)
            self.assertEqual(result.returncode, 75)
            self.assertEqual(result.stderr, 'PGRUST_TIGER_CPU_BUSY\n')
            self.assertEqual(result.stdout, '')
        self.memory.return_value = 0
        self.assert_capacity()
        self.ort.InferenceSession.assert_not_called()

    def assert_guard_error(self, hint):
        with patch('sys.stderr', new_callable=io.StringIO) as err, patch.object(self.app, '_run') as run:
            self.assertEqual(self.app.cli(self.args + ['--device=cpu']), 78)
            self.assertIn(hint, err.getvalue())
            self.assertNotIn('PGRUST_TIGER_CPU_BUSY', err.getvalue())
            self.assertNotIn('private', err.getvalue())
            run.assert_not_called()

    def test_probe_failure_before_imports(self):
        script = """
import sep_tiger, sys
def fail():
    raise PermissionError('private')
sep_tiger._available_bytes = fail
code = sep_tiger.cli()
assert not {'torch', 'numpy', 'onnxruntime', 'soundfile'}.intersection(sys.modules)
sys.exit(code)
"""
        result = subprocess.run([sys.executable, '-B', '-S', '-c', script, *self.args, '--device=cpu'],
                                cwd=Path(__file__).resolve().parent, capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 78)
        self.assertIn('permissions', result.stderr)
        self.assertNotIn('private', result.stderr)
        self.assertNotIn('PGRUST_TIGER_CPU_BUSY', result.stderr)
        self.assertEqual(result.stdout, '')

    def test_lock_errors(self):
        with patch.object(Path, 'open', side_effect=PermissionError('private')):
            self.assert_guard_error('PGRUST_GPU_LOCK_DIR')
        with patch.object(self.app, '_try_lock', side_effect=PermissionError('private')):
            self.assert_guard_error('permissions')
        self.memory.assert_not_called()

    def test_posix_lock_errors(self):
        fake = MagicMock()
        with patch.dict(sys.modules, fcntl=fake), patch.object(os, 'name', 'posix'):
            for code in (errno.EACCES, errno.EDEADLK, errno.EAGAIN):
                fake.flock.side_effect = OSError(code, 'failure')
                with self.assertRaises(self.app.CpuCapacity if code == errno.EAGAIN else OSError):
                    self.app._try_lock(None)

    @unittest.skipUnless(os.name == 'nt', 'Windows LockFile')
    def test_windows_lock_denied(self):
        with patch('ctypes.WinDLL') as dll, patch('ctypes.get_last_error', return_value=5):
            dll.return_value.LockFile.return_value = 0
            self.assert_guard_error('permissions')

    def test_linux_v1_fails_closed(self):
        proc = self.model.parent
        (proc / 'self').mkdir()
        (proc / 'meminfo').write_text('MemAvailable: 32000000 kB')
        for membership in ('1:memory:/job', '1:cpu:/job', '0::/\n2:cpu,memory:/job'):
            (proc / 'self/cgroup').write_text(membership)
            with self.assertRaises(ValueError):
                self.app._linux_available(proc, proc)
            self.memory.side_effect = lambda: self.app._linux_available(proc, proc)
            self.assert_guard_error('cgroup v2')

    def test_linux_memory(self):
        proc = self.model.parent
        (proc / 'self').mkdir()
        (proc / 'self/cgroup').write_text('0::/slice/job')
        root = proc / 'cg'
        parent = root / 'slice'
        job = parent / 'job'
        job.mkdir(parents=True)
        (root / 'cgroup.controllers').touch()
        (job / 'memory.max').write_text('max')
        (parent / 'memory.max').write_text('4096')
        (parent / 'memory.current').write_text('1024')
        (proc / 'meminfo').write_text('MemAvailable: 8 kB')
        self.assertEqual(self.app._linux_available(proc, root), 3072)
        (proc / 'meminfo').write_text('MemAvailable: 2 kB')
        self.assertEqual(self.app._linux_available(proc, root), 2048)
        (parent / 'memory.current').write_text('unknown')
        self.memory.side_effect = lambda: self.app._linux_available(proc, root)
        self.assert_guard_error('counters')
        with self.assertRaises(ValueError):
            self.app._linux_available(proc, root)
        (proc / 'meminfo').write_text('MemFree: 8 kB')
        with self.assertRaisesRegex(ValueError, 'MemAvailable'):
            self.app._linux_available(proc, root)

    def test_gpu_skips_cpu_guard(self):
        with patch.object(self.app, '_cpu_lock') as lock, patch.object(self.app, '_run'):
            self.app.main(self.args)
        lock.assert_not_called()
        self.memory.assert_not_called()

    def test_process_contention_and_abrupt_exit(self):
        script = """
import os, sep_tiger, sys
with sep_tiger._cpu_lock():
    assert not {'torch', 'numpy', 'onnxruntime', 'soundfile'}.intersection(sys.modules)
    os._exit(17)
"""
        def attempt():
            return subprocess.run([sys.executable, '-B', '-S', '-c', script],
                                  cwd=Path(__file__).resolve().parent, capture_output=True, timeout=10)

        def during_run(*args):
            self.assertIn(b'TIGER CPU lock busy', attempt().stderr)
            with self.assertRaisesRegex(RuntimeError, 'lock busy'):
                self.app.main(self.args + ['--device=cpu'])
            self.memory.assert_called_once()

        with patch.object(self.app, '_run', side_effect=during_run):
            self.app.main(self.args + ['--device=cpu'])
        self.assertEqual(attempt().returncode, 17)
        with self.app._cpu_lock():
            pass

    def test_cpu_override_and_wav(self):
        os.environ['PGRUST_SEP_DEVICE'] = '3'
        self.app.main(self.args + ['--device', 'cpu'])
        kwargs = self.ort.InferenceSession.call_args.kwargs
        self.assertEqual(kwargs['providers'], [CPU])
        opts = kwargs['sess_options']
        self.assertEqual((opts.intra_op_num_threads, opts.inter_op_num_threads), (1, 1))
        self.assertEqual(opts.execution_mode, self.ort.ExecutionMode.ORT_SEQUENTIAL)
        self.torch.set_num_threads.assert_called_once_with(1)
        self.torch.set_num_interop_threads.assert_called_once_with(1)
        self.session.disable_fallback.assert_called_once_with()
        np.testing.assert_array_equal(self.torch.from_numpy.call_args.args[0], [[6], [8]])
        wav = self.out / 'no_vocals.wav'
        data, rate = sf.read(wav)
        self.assertEqual((rate, data.shape, sf.info(wav).subtype), (44100, (5, 2), 'FLOAT'))
        np.testing.assert_array_equal(data, np.full((5, 2), 0.25))
        result = json.loads(sys.stdout.getvalue())
        self.assertTrue(result['ok'])
        self.assertEqual(result['inferences'], 4)

    def test_cpu_env_rejects_mixed_providers(self):
        os.environ['PGRUST_SEP_DEVICE'] = 'cpu'
        self.session.get_providers.return_value = [CPU, GPU]
        with self.assertRaisesRegex(RuntimeError, 'only'):
            self.app.main(self.args)
        self.session.run.assert_not_called()

    def test_cpu_missing(self):
        self.ort.get_available_providers.return_value = [GPU]
        with self.assertRaisesRegex(RuntimeError, 'unavailable'):
            self.app.main(self.args + ['--device=cpu'])
        self.ort.InferenceSession.assert_not_called()

    def test_cuda_default_and_override_reject_cpu_fallback(self):
        self.torch.cuda = MagicMock()
        self.torch.cuda.device_count.return_value = 2
        for index, flags in enumerate([[], ['--device', '1']]):
            if index:
                os.environ['PGRUST_SEP_DEVICE'] = 'cpu'
            with self.assertRaisesRegex(RuntimeError, 'CUDA initialization'):
                self.app.main(self.args + flags)
            provider, options = self.ort.InferenceSession.call_args.kwargs['providers'][0]
            self.assertEqual((provider, options['device_id']), (GPU, index))
        self.session.run.assert_not_called()

    def test_missing_cuda(self):
        self.torch.cuda = MagicMock()
        self.torch.cuda.device_count.return_value = 0
        with self.assertRaisesRegex(RuntimeError, 'requires a CUDA'):
            self.app.main(self.args)
        self.ort.InferenceSession.assert_not_called()

    def test_cpu_run_error_is_not_retried(self):
        self.session.run.side_effect = RuntimeError('inference failed')
        with self.assertRaisesRegex(RuntimeError, 'inference failed'):
            self.app.cli(self.args + ['--device', 'cpu'])
        self.session.run.assert_called_once()
        self.ort.InferenceSession.assert_called_once()
        self.assertEqual(sys.stdout.getvalue(), '')

    def test_wrong_hash(self):
        self.model.write_bytes(b'wrong')
        with self.assertRaisesRegex(ValueError, 'SHA-256'):
            self.app.main(self.args + ['--device', 'cpu'])
        self.ort.InferenceSession.assert_not_called()


if __name__ == '__main__':
    unittest.main()
