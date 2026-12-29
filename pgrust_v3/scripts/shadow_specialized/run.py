"""Stream only the lab inputs into a fresh container. No bind mounts."""
import argparse
import runpy
import subprocess
import tarfile
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
migrations = runpy.run_path(str(ROOT / 'scripts/shadow_specialized/schema.py'))['migrations']
identify = runpy.run_path(str(ROOT / 'scripts/shadow_specialized/provenance.py'))['identify']
BINS = ('control_plane', 'pgrust_worker', 'download_worker', 'discovery_worker')


def inputs(release):
    for name in BINS:
        src = release / name
        if src.is_symlink() or not src.is_file():
            raise ValueError('missing ordinary release file ' + name)
        with src.open('rb') as f:
            if f.read(4) != b'ELF':
                raise ValueError('expected Linux ELF ' + name)
        yield src, 'bin/' + name
    yield ROOT / 'deploy/worker_manager.py', 'deploy/worker_manager.py'
    yield HERE / 'lab.py', 'lab.py'
    for src in migrations(ROOT):
        yield src, 'migrations/' + src.name


def run(release):
    with tempfile.TemporaryFile() as archive:
        with tarfile.open(fileobj=archive, mode='w') as tar:
            for src, name in inputs(release):
                entry = tar.gettarinfo(str(src), name)
                if not entry.isfile():
                    raise ValueError('ordinary files only')
                entry.mode = 0o500 if name.startswith('bin/') else 0o400
                with src.open('rb') as f:
                    tar.addfile(entry, f)
        image = identify('pgrust-shadow:local', archive, BINS)
        return subprocess.run([
            'docker', '--host', 'npipe:////./pipe/docker_engine', 'run', '--rm', '-i', '--pull=never', '--network=none',
            '--runtime=runc', '--cap-drop=ALL', '--security-opt=no-new-privileges',
            '--read-only', '--user=postgres', '--pids-limit=512', '--cpus=4',
            '--memory=4g', '--memory-swap=4g', '--tmpfs=/tmp:rw,exec,nosuid,nodev,size=3g,mode=1777',
            '--tmpfs=/var/lib/autoreup-controller:rw,noexec,nosuid,nodev,size=1m,mode=1777',
            '-e', 'NVIDIA_VISIBLE_DEVICES=void', '-e', 'CUDA_VISIBLE_DEVICES=',
            '--entrypoint=/bin/sh', image, '-ec',
            'umask 077; mkdir /tmp/lab; cd /tmp/lab; tar xf - --no-same-owner; '
            'exec python3 -IB lab.py --disposable-shadow'], stdin=archive).returncode


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--release', type=Path, required=True)
    parser.add_argument('--disposable-shadow', action='store_true', required=True)
    raise SystemExit(run(parser.parse_args().release))
