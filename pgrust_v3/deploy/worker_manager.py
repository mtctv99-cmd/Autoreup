#!/usr/bin/env python3
"""Linux process manager for one PgRust media node. Only talks to the worker API."""
import argparse
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
import uuid
from pathlib import Path
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

BASE = Path(__file__).resolve().parents[1]
MEDIA = 'job_init metadata watermark audio_chunk stt translate tts overlay_chunk final_concat thumbnail'.split()
ROLES = {stage: [stage] for stage in MEDIA + ['download', 'clean_chunk']}
ROLES["clean_chunk"].append("separate_audio")
ROLES.update(mixed=MEDIA, render=['overlay_chunk', 'final_concat'],
             cpu='job_init metadata audio_chunk translate tts thumbnail'.split(),
             gpu='watermark stt overlay_chunk final_concat'.split())
DEFAULT = {'mixed': [1, 2, 4], 'download': [1, 1, 2]}
POLL = 15


def lama_devices(env):
    raw = env.get('PGRUST_LAMA_DEVICES') or env.get('PGRUST_LAMA_DEVICE') or '0'
    devices = [value.strip() for value in raw.split(',')]
    if (any(not re.fullmatch(r'0|[1-9][0-9]{0,2}', value) for value in devices)
            or len(set(devices)) != len(devices)):
        raise ValueError('LaMa device indices must be unique nonnegative integers')
    return devices


def pools(raw, slots=1):
    config = json.loads(raw) if raw else DEFAULT.copy()
    if not isinstance(config, dict) or not config:
        raise ValueError('expected a non-empty PGRUST_POOLS object')
    for name, counts in config.items():
        if (name not in ROLES or not isinstance(counts, list) or len(counts) != 3
                or any(type(n) is not int for n in counts)
                or not 0 <= counts[0] <= counts[1] <= counts[2] <= 64):
            raise ValueError('each pool requires a known role and [minimum, initial, maximum]')
    # Preserve coverage for nodes configured before clean_chunk was split out.
    legacy = [config[r] for r in ('mixed', 'gpu') if r in config and config[r][2]]
    if legacy:
        minimum = int(any(bounds[0] for bounds in legacy))
        initial = slots if any(bounds[1] for bounds in legacy) else 0
        config.setdefault('clean_chunk', [minimum, initial, slots])
    if config.get('clean_chunk', [0, 0, 0])[2] > slots:
        raise ValueError('configure one distinct LaMa device for each clean_chunk slot')
    if sum(x[2] for x in config.values()) > 64:
        raise ValueError('maximum exceeds 64 workers on one host')
    return config


def validate(env):
    if any(env.get(k) for k in ('PGRUST_DATABASE_URL', 'DATABASE_URL', 'PGPASSWORD',
                                'PGPASSFILE', 'PGRUST_OPERATOR_TOKEN')):
        raise ValueError('controller credentials are forbidden on media nodes')
    node = env.get('PGRUST_NODE_ID', '')
    if not re.fullmatch(r'[a-zA-Z0-9_.-]{1,60}', node):
        raise ValueError('set a unique PGRUST_NODE_ID of 1-60 characters')
    if not re.fullmatch(r'[0-9A-Fa-f]{64}', env.get('PGRUST_WORKER_TOKEN', '')):
        raise ValueError('set a 64-hex PGRUST_WORKER_TOKEN')
    root = Path(env.get('PGRUST_ARTIFACT_ROOT', ''))
    source = Path(env.get('PGRUST_SOURCE_ROOT', ''))
    if not (root.is_absolute() and root.is_dir() and os.access(root, os.W_OK)
            and source.is_absolute() and source.is_dir()):
        raise ValueError('absolute mounted artifact and source directories are required')
    url = urlsplit(env.get('PGRUST_CONTROL_PLANE_URL', ''))
    if (not url.hostname or url.username is not None or url.query or url.fragment or url.path.strip('/')
            or url.scheme not in ('https', 'http')):
        raise ValueError('invalid control plane origin')
    if url.hostname not in ('localhost', '127.0.0.1', '::1'):
        if url.scheme != 'https' or not env.get('PGRUST_ARTIFACT_VOLUME_ID'):
            raise ValueError('remote nodes require HTTPS and PGRUST_ARTIFACT_VOLUME_ID')
    if env.get('PGRUST_ARTIFACT_VOLUME_ID'):
        marker = root / '.pgrust-volume-id'
        expected = uuid.UUID(env['PGRUST_ARTIFACT_VOLUME_ID'])
        if (not expected.int or marker.is_symlink() or not marker.is_file() or marker.stat().st_size > 64
                or uuid.UUID(marker.read_text().strip()) != expected):
            raise ValueError('wrong shared artifact mount')
    if env.get('PGRUST_AUTOSCALE', '0') not in ('0', '1'):
        raise ValueError('PGRUST_AUTOSCALE must be 0 or 1')
    config = pools(env.get('PGRUST_POOLS'), len(lama_devices(env)))
    if env.get('PGRUST_AUTOSCALE') == '1' and not any(bounds[0] for bounds in config.values()):
        raise ValueError('autoscale requires at least one always-on worker for telemetry')
    return node, config


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def status(env):
    query = urlencode(dict(node_id=env['PGRUST_NODE_ID'], stt_profile=env.get('PGRUST_STT_PROFILE', 'funasr_local')))
    url = env['PGRUST_CONTROL_PLANE_URL'].rstrip('/') + '/api/v2/worker-pool/status?' + query
    req = Request(url, headers={'Authorization': 'Bearer ' + env['PGRUST_WORKER_TOKEN']})
    with build_opener(ProxyHandler({}), NoRedirect()).open(req, timeout=7) as response:
        data = json.loads(response.read(4 * 1024 * 1024))
    if (not isinstance(data, dict) or type(data.get('draining')) is not bool
            or type(data.get('low_disk')) is not bool
            or not all(isinstance(data.get(key), list) for key in ('queues', 'workers', 'nodes', 'scale'))):
        raise ValueError('invalid worker pool response')
    return data


def resources(env, role, host, slot=0):
    """Fail closed for automatic growth when host telemetry is missing."""
    try:
        if not host or not host['online'] or host['free_disk_mb'] <= host['min_disk_headroom_mb']:
            return False
        if shutil.disk_usage(env['PGRUST_ARTIFACT_ROOT']).free < 1024**2 * max(1024, host['min_disk_headroom_mb']):
            return False
        cores = min(len(os.sched_getaffinity(0)), host['total_cpu_millis'] / 1000)
        if os.getloadavg()[0] >= cores * 0.85:
            return False
        available = next(line.split()[1] for line in Path('/proc/meminfo').read_text().splitlines()
                         if line.startswith('MemAvailable:'))
        if int(available) < 1024 * int(env.get('PGRUST_SCALE_FREE_MB', '2048')):
            return False
        stages = ROLES[role]
        gpu = (role == 'gpu' or ('stt' in stages and env.get('PGRUST_STT_PROVIDER') == 'cuda')
               or ('overlay_chunk' in stages and 'nvenc' in env.get('PGRUST_VIDEO_ENCODER', ''))
               or (role == 'clean_chunk' and (env.get('PGRUST_LAMA_GPU') == '1'
                                              or env.get('PGRUST_SEP_PRESET') == 'tiger-onnx')))
        if gpu:
            query = ['nvidia-smi', '--query-gpu=memory.free,utilization.gpu', '--format=csv,noheader,nounits']
            if role == 'clean_chunk':
                query.extend(['-i', lama_devices(env)[slot]])
            rows = subprocess.check_output(query, text=True, timeout=3)
            return any(int(free) >= int(env.get('PGRUST_SCALE_VRAM_MB', '2048')) and int(load) < 85
                       for free, load in (row.split(',') for row in rows.splitlines()))
        return True
    except (AttributeError, KeyError, StopIteration, OSError, ValueError, TypeError, subprocess.SubprocessError):
        return False



def identity(node, role, slot):
    return f'{node}-{role}-{slot}'


class Controller:
    def __init__(self, env):
        self.node, self.config = validate(env)
        self.env = env
        self.targets = {role: initial for role, (_, initial, _) in self.config.items()}
        self.last_change = float('-inf')
        self.reset()

    def reset(self):
        self.busy = {}
        self.idle = {}

    def plan(self, data, now):
        if not data or data['draining']:
            self.reset()
            return None
        q = {r['stage']: r['runnable'] for r in data['queues']}
        workers = {w['worker_id']: w for w in data['workers'] if w['node_id'] == self.node}
        host = next((h for h in data['nodes'] if h['node_id'] == self.node), None)
        overrides = {(r['node_id'], r['stage']): r['desired'] for r in data['scale']}
        for role, (minimum, initial, maximum) in self.config.items():
            desired = overrides.get((self.node, role), overrides.get(('*', role), -1))
            if desired >= 0 or self.env.get('PGRUST_AUTOSCALE') != '1':
                self.targets[role] = min(maximum, max(minimum, desired)) if desired >= 0 else initial
                self.busy.pop(role, None)
                self.idle.pop(role, None)
                continue
            count = self.targets[role]
            ready = sum(q.get(stage, 0) for stage in ROLES[role])
            records = [workers.get(identity(self.node, role, i)) for i in range(count)]
            if ready and not data['low_disk'] and count < maximum:
                self.busy.setdefault(role, now)
            else:
                self.busy.pop(role, None)
            if (not ready and count > minimum and all(
                    w and w['online'] and w['leased'] == 0 for w in records)):
                self.idle.setdefault(role, now)
            else:
                self.idle.pop(role, None)
            if now - self.last_change < 60:
                continue
            if now - self.busy.get(role, now) >= 60 and resources(self.env, role, host, count):
                self.targets[role] += 1
            elif now - self.idle.get(role, now) >= 300:
                self.targets[role] -= 1
            else:
                continue
            self.last_change = now
            self.busy.pop(role, None)
            self.idle.pop(role, None)
        return dict(self.targets)


def commands(node, targets):
    for role, count in targets.items():
        for slot in range(count):
            name = identity(node, role, slot)
            binary = 'download_worker' if role == 'download' else 'pgrust_worker'
            cmd = [str(BASE / 'bin' / binary), '--worker-id', name, '--node-id', node]
            if role != 'download':
                cmd.extend(['--stages', ','.join(ROLES[role])])
            yield name, cmd


class Fleet:
    def __init__(self, env):
        self.children = {}
        self.stopping = set()
        self.env = env

    def reconcile(self, desired):
        for name, process in list(self.children.items()):
            if process.poll() is not None:
                print('worker exited', name, process.returncode, flush=True)
                del self.children[name]
                self.stopping.discard(name)
            elif name not in desired and name not in self.stopping:
                print('draining', name, flush=True)
                process.terminate()
                self.stopping.add(name)
        for name, cmd in desired.items():
            if name not in self.children:
                env = self.env
                if cmd[-2:] == ['--stages', ','.join(ROLES['clean_chunk'])]:
                    device = lama_devices(env)[int(name.rsplit('-', 1)[1])]
                    env = dict(env, PGRUST_LAMA_DEVICE=device)
                    if env.get("PGRUST_SEP_PRESET") == "tiger-onnx":
                        env["PGRUST_SEP_DEVICE"] = device
                self.children[name] = subprocess.Popen(cmd, env=env)
                print('started', name, flush=True)

    def stop(self):
        self.reconcile({})
        for child in self.children.values():
            child.wait()


def main():
    from threading import Event
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--check', action='store_true', help='validate settings without starting workers')
    args = parser.parse_args()
    env = dict(os.environ)
    manager = Controller(env)
    if args.check:
        print(json.dumps({'node_id': manager.node, 'pools': manager.config, 'autoscale': env.get('PGRUST_AUTOSCALE') == '1'}))
        return
    boot = env.get('PGRUST_NODE_BOOT_ID') or Path('/proc/sys/kernel/random/boot_id').read_text().strip()
    env['PGRUST_NODE_BOOT_ID'] = str(uuid.UUID(boot))
    stop = Event()
    for sig in signal.SIGINT, signal.SIGTERM:
        signal.signal(sig, lambda *_: stop.set())
    fleet = Fleet(env)
    try:
        while not stop.is_set():
            start = time.monotonic()
            # Losing the shared mount is a fatal local fault. Drain existing children.
            validate(env)
            try:
                targets = manager.plan(status(env), time.monotonic())
            except (OSError, ValueError, TypeError, KeyError, AttributeError) as error:
                manager.reset()
                print('pool status unavailable, scaling suspended', type(error).__name__, file=sys.stderr)
            else:
                if targets is not None and not stop.is_set():
                    fleet.reconcile(dict(commands(manager.node, targets)))
            stop.wait(max(0, POLL - (time.monotonic() - start)))
    finally:
        fleet.stop()


if __name__ == '__main__':
    main()
