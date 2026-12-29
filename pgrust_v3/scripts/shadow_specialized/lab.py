"""Container PID 1 only. All state dies with this process."""
import http.client
import json
import os
from pathlib import Path
import secrets
import shutil
import signal
import socket
import subprocess as sp
import sys
import time

BASE = Path('/tmp/lab')
NODE = 'shadow'
DB = 'pgrust_shadow'
DSN = 'postgresql://postgres@127.0.0.1:55432/pgrust_shadow?sslmode=disable'
COUNTS = dict(job_init=1, download=2, watermark=2, audio_chunk=2, stt=2,
              translate=6, tts=3, clean_chunk=1, separate_audio=1,
              overlay_chunk=2, final_concat=1, thumbnail=1)
STAGES = {r: [r] for r in COUNTS}
STAGES['job_init'].append('metadata')
BOUNDS = {r: [0, n, 1 if r in ('clean_chunk', 'separate_audio') else 2*n]
          for r, n in COUNTS.items()}
ENV = dict(PATH='/usr/lib/postgresql/16/bin:/usr/bin:/bin', HOME=str(BASE),
           LANG='C', NVIDIA_VISIBLE_DEVICES='void', CUDA_VISIBLE_DEVICES='',
           TOKIO_WORKER_THREADS='2', RAYON_NUM_THREADS='1')
STATE = '/var/lib/autoreup-controller'
HEARTBEAT = Path(STATE) / 'discovery-status.json'
LIVE = []


def private_state(mounts):
    return (STATE in mounts and mounts[STATE][0] == 'tmpfs'
            and 'rw' in mounts[STATE][1].split(',')
            and not any(p.startswith(STATE + '/') for p in mounts))


def require(ok, label):
    if not ok:
        raise RuntimeError(label)


def guard():
    require(sys.argv[1:] == ['--disposable-shadow'] and sys.platform == 'linux'
            and os.getpid() == 1 and Path('/.dockerenv').is_file()
            and Path.cwd() == BASE and os.getuid() != 0, 'container only')
    require(socket.if_nameindex() == [(1, 'lo')], 'network isolation')
    require(not list(Path('/dev').glob('nvidia*')) and not Path('/dev/dri').exists()
            and not shutil.which('nvidia-smi', path=ENV['PATH']), 'GPU exposed')
    mounts = {p[1]: p[2:4] for p in map(str.split, Path('/proc/mounts').read_text().splitlines())}
    require(private_state(mounts) and not any(Path(STATE).iterdir()), 'unsafe Discovery state')
    require('ro' in mounts['/'][1].split(',') and mounts['/tmp'][0] == 'tmpfs'
            and not any(p.startswith('/tmp/') for p in mounts), 'unexpected mounts')
    require(not any(k.startswith(('PGRUST_', 'PGPASSWORD', 'DATABASE_URL')) for k in os.environ),
            'inherited configuration')
    for port in (55432, 8088):
        with socket.socket() as s:
            s.bind(('127.0.0.1', port))


def launch(args, env):
    p = sp.Popen(args, env=env, stdin=sp.DEVNULL, stdout=sp.DEVNULL, stderr=sp.DEVNULL)
    LIVE.append(p)
    return p


def wait(label, probe):
    print('Checking', label, flush=True)
    end = time.monotonic() + 70
    while time.monotonic() < end:
        require(all(p.poll() is None for p in LIVE), 'service exited during ' + label)
        try:
            result = probe()
            if result:
                return result
        except ConnectionRefusedError:
            pass
        time.sleep(0.6)
    raise RuntimeError('timeout ' + label)


def command(*args, data=None):
    return sp.run(args, env=ENV, input=data, stdout=sp.PIPE, stderr=sp.DEVNULL,
                  timeout=40, check=True).stdout.decode().strip()


PG = ('-h', '127.0.0.1', '-p', '55432', '-U', 'postgres')


def sql(query):
    return command('psql', *PG, '-XqAtw', '-v', 'ON_ERROR_STOP=1', '-d', DB,
                   data=query.encode())


def database():
    command('initdb', '-D', 'pg', '--auth=trust', '--encoding=UTF8', '--no-locale')
    launch(['postgres', '-D', 'pg', '-h', '127.0.0.1', '-p', '55432', '-k', str(BASE)], ENV)
    wait('private cluster', lambda: sp.run(['pg_isready', *PG, '-d', 'postgres'],
         env=ENV, stdout=sp.DEVNULL, stderr=sp.DEVNULL, timeout=5).returncode == 0)
    command('createdb', *PG, DB)
    require(sql("SELECT current_database() = 'pgrust_shadow' AND inet_server_addr() = '127.0.0.1'::inet AND current_setting('data_directory') = '/tmp/lab/pg'") == 't', 'wrong database')
    files = sorted(Path('migrations').glob('*.sql'))
    require(files and [int(f.name[:4]) for f in files] == list(range(1, len(files) + 1)), 'migration list')
    for f in files:
        sql(f.read_text(encoding='utf-8-sig'))
    require(sql('SELECT version FROM v_pgrust_schema_version') == str(len(files)), 'schema')


def api(path, key, body=None, expected=200, method='GET'):
    conn = http.client.HTTPConnection('127.0.0.1', 8088, timeout=5)
    headers = {'Content-Type': 'application/json'}
    if key:
        headers['Authorization'] = 'Bearer ' + key
    try:
        conn.request(method, path, json.dumps(body) if body is not None else None, headers)
        response = conn.getresponse()
        require(response.status == expected, path + ' HTTP ' + str(response.status))
        if expected < 300:
            return json.loads(response.read())
    finally:
        conn.close()


def profile(data):
    require(data['pool_profile'] == 'specialized-24' and data['pool_node_id'] == NODE
            and data['autoscale'] is False and data['pool_bounds'] == BOUNDS
            and sorted(data['controllable_roles']) == sorted(COUNTS)
            and data['pool_stages'] == STAGES and not data['draining'], 'scheduler mismatch')


def admitted(data, expected):
    rows = [w for w in data['workers'] if w['worker_id'] in expected]
    return (data['low_disk'] is False and len(rows) == len(expected)
            and {w['worker_id'] for w in rows} == expected
            and all(w['node_id'] == NODE and w['online'] and a.get('state') == 'ready'
                    and a.get('observed_at_ms', 0) > 0
                    and sorted(a['admitted_stages']) == sorted(STAGES['job_init'])
                    for w in rows for a in [w['admission']]))


def retry(operator, worker):
    api('/v1/jobs', operator, dict(job_id='shadow', source_url='fixtures/input.mp4',
        num_chunks=1, target_languages=['vi']), 201, 'POST')
    task = int(sql("UPDATE stage_tasks SET status='dead_letter',retry_count=8,last_error_code='test_failure' WHERE job_id='shadow' RETURNING id"))
    row, = api('/api/v2/maintenance', operator)['tasks']
    require(row['task_id'] == task and row['can_retry'] is True, 'review')
    body = dict(task_id=task, revision=row['revision'], delay_seconds=3600)
    for key, changes, code in [(worker, {}, 403), (operator, dict(revision='stale'), 409),
                               (operator, dict(delay_seconds=-1), 400), (operator, {}, 200),
                               (operator, {}, 409)]:
        api('/api/v2/maintenance/retry', key, body | changes, code, 'POST')
    require(sql("SELECT status='pending' AND run_after>now()+interval '59 minutes' AND retry_count=8 FROM stage_tasks") == 't', 'delayed retry')


def discovery_count(expected=1):
    count = 0
    for exe in Path('/proc').glob('[0-9]*/exe'):
        try:
            count += os.readlink(exe) == str(BASE/'bin/discovery_worker')
        except (FileNotFoundError, ProcessLookupError):
            continue
    require(count == expected, 'standalone Discovery count')
    return count


def processes(parent):
    found = {}
    for proc in Path('/proc').glob('[0-9]*'):
        try:
            info = dict(line.split(':', 1) for line in (proc/'status').read_text().splitlines())
            if int(info['PPid']) != parent or info['State'].strip().startswith('Z'):
                continue
            exe = os.readlink(proc/'exe')
            args = (proc/'cmdline').read_bytes().decode().split(chr(0))
            name = args[args.index('--worker-id')+1]
            require(name not in found, 'duplicate worker')
            found[name] = (int(proc.name), exe, int(info['VmRSS'].split()[0]),
                           sum(map(int, (proc/'stat').read_text().split()[13:15])))
        except (FileNotFoundError, ProcessLookupError):
            continue
    return found


def observe(registry, roles, discovery_ms, maxima):
    now = time.time_ns() // 1_000_000
    for name in roles:
        age = now - registry[name]['last_seen_ms']
        require(0 <= age <= 5000, 'idle registry age ms ' + name + ' ' + str(age))
        maxima['worker_age_max_ms'] = max(maxima.get('worker_age_max_ms', 0), age)
    age = now - discovery_ms
    require(0 <= age <= 5000, 'Discovery age ms ' + str(age))
    maxima['discovery_age_max_ms'] = max(maxima.get('discovery_age_max_ms', 0), age)


def fleet(manager, counts, previous=None):
    roles = {f'{NODE}-{role}-{i}': role for role, n in counts.items() for i in range(n)}
    first = {}
    maxima = {}

    def ready():
        procs = processes(manager.pid)
        if procs.keys() != roles.keys():
            return False
        rows = json.loads(sql("""SELECT coalesce(json_agg(w),'[]') FROM (
            SELECT worker_id,node_id,stages,worker_boot_id,boot_id,gpus,
                   (extract(epoch from last_seen_at)*1000)::bigint AS last_seen_ms
            FROM worker_registry) w"""))
        registry = {r['worker_id']: r for r in rows}
        require(registry.keys() <= set(full_ids()), 'unknown worker')
        for name, role in roles.items():
            binary = 'download_worker' if role == 'download' else 'pgrust_worker'
            require(procs[name][1] == str(BASE/'bin'/binary), 'wrong executable')
            row = registry.get(name)
            if not row or (previous and role in ('job_init', 'tts') and
                           row['worker_boot_id'] == previous[name]['worker_boot_id']):
                return False
            require(row['node_id'] == NODE and sorted(row['stages']) == sorted(STAGES[role])
                    and row['worker_boot_id'] and row['boot_id'] and not row['gpus'], 'registry mismatch')
        observe(registry, roles, json.loads(HEARTBEAT.read_bytes())['last_success_at_ms'], maxima)
        if not first:
            first.update(procs=procs, rows=registry, start=time.monotonic())
            return False
        advanced = True
        for name in roles:
            old = first['rows'][name]
            require(first['procs'][name][0] == procs[name][0] and
                    old['worker_boot_id'] == registry[name]['worker_boot_id'], 'worker restarted')
            advanced &= registry[name]['last_seen_ms'] > old['last_seen_ms']
        if not advanced:
            return False
        require(len({registry[n]['worker_boot_id'] for n in roles}) == len(roles), 'duplicate boot')
        ticks = sum(v[3]-first['procs'][k][3] for k,v in procs.items())
        print(json.dumps(dict(workers=len(procs), discovery=discovery_count(), roles=counts, **maxima,
              rss_sum_kib=sum(v[2] for v in procs.values()),
              cpu_cores=round(ticks/os.sysconf('SC_CLK_TCK')/(time.monotonic()-first['start']), 3))), flush=True)
        return registry
    return wait(str(len(roles)) + ' children and repeated idle claims', ready)


def full_ids():
    return [f'{NODE}-{role}-{i}' for role,n in COUNTS.items() for i in range(n)]


def discovery_tick():
    return sql("""SELECT max(query_start) FROM pg_stat_activity WHERE datname='pgrust_shadow'
                  AND application_name='shadow_discovery' AND state='idle'
                  AND query LIKE '%FROM discovery_cursors%'""")


def check_identity(h, pid, exe, boot, stat):
    fields = stat.rsplit(')', 1)[-1].split()
    require(h['pid'] == pid and exe == str(BASE/'bin/discovery_worker')
            and int(stat.split()[0]) == pid and fields[0] not in ('Z', 'X')
            and h['identity'] == [boot.strip(), int(fields[19])]
            and h['poll_ms'] == 1000, 'Discovery identity mismatch')


def check_status(data, h, expected, after=0):
    d = data['discovery']
    stamp = h['last_success_at_ms']
    require('pid' not in d and 'identity' not in d, 'private identity exposed')
    return (d['status'] == expected and stamp is not None and stamp > after
            and stamp == h['last_cycle_at_ms'] == d['last_success_at_ms']
            and h['last_cycle_ok'] is True and h['scanned'] == d['scanned'] == 0
            and h['jobs_created'] == d['jobs_created'] == 0
            and 0 <= d['heartbeat_age_sec'] <= 10)


def fresh(status, operator, child, after=0):
    def probe():
        if not HEARTBEAT.is_file():
            return False
        h = json.loads(HEARTBEAT.read_bytes())
        proc = Path('/proc') / str(child.pid)
        check_identity(h, child.pid, os.readlink(proc/'exe'),
                       Path('/proc/sys/kernel/random/boot_id').read_text(), (proc/'stat').read_text())
        data = api(status, operator)
        if not check_status(data, h, 'fresh', after):
            return False  # Atomic replacement can race the HTTP read.
        if after:
            rows = data['workers']
            require(len(rows) == 24 and {w['worker_id'] for w in rows} == set(full_ids())
                    and all(w['online'] and w['last_seen_ms'] > 0 for w in rows), 'scheduler registry')
            require(data['profile_backlog'] in ([], {}) and data['queues']
                    and all(q[k] == 0 for q in data['queues'] for k in ('pending','leased','runnable')),
                    'unexpected idle backlog')
        discovery_count()
        require(child.poll() is None, 'Discovery exited')
        return h['last_success_at_ms']
    return wait('fresh Discovery cycle', probe)


def shutdown(child, timeout):
    require(child.poll() is None, 'unexpected process exit')
    child.terminate()
    try:
        return child.wait(timeout=timeout)
    except sp.TimeoutExpired:
        child.kill()
        child.wait(timeout=5)
        raise RuntimeError('shutdown timeout') from None
    finally:
        if child.poll() is not None:
            LIVE.remove(child)


def main():
    guard()
    def stop(*_):
        raise RuntimeError('lab cancelled or exceeded 420s')
    for sig in (signal.SIGALRM, signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, stop)
    signal.alarm(420)
    os.umask(0o077)
    for folder in ('artifacts', 'sources', 'locks'):
        Path(folder).mkdir()
    database()
    operator, worker = secrets.token_hex(32), secrets.token_hex(32)
    common = dict(ENV, PGRUST_BIND='127.0.0.1:8088', PGRUST_CONTROL_PLANE_URL='http://127.0.0.1:8088',
                  PGRUST_NODE_ID=NODE, PGRUST_POOL_PROFILE='specialized-24', PGRUST_AUTOSCALE='0',
                  PGRUST_ARTIFACT_ROOT=str(BASE/'artifacts'), PGRUST_SOURCE_ROOT=str(BASE/'sources'),
                  PGRUST_GPU_GUARD='1', PGRUST_GPU_LOCK_DIR=str(BASE/'locks'), PGRUST_LAMA_GPU='0',
                  PGRUST_STT_PROVIDER='cpu', PGRUST_VIDEO_ENCODER='libx264', PGRUST_TTS_MAX_IN_FLIGHT='1',
                  PGRUST_WORKER_TOKEN=worker, CUDA_DEVICE_ORDER='PCI_BUS_ID')
    launch(['bin/control_plane'], dict(common, STATE_DIRECTORY=STATE, PGRUST_STORE='postgres', PGRUST_DATABASE_URL=DSN,
                                       PGRUST_OPERATOR_TOKEN=operator))
    status = '/api/scheduler/status?node_id=shadow'
    initial_status = wait('controller', lambda: api(status, operator))
    profile(initial_status)
    require(initial_status['discovery']['status'] == 'unknown', 'preexisting heartbeat')
    api(status, None, expected=401)
    api(status, worker, expected=403)
    profile(api('/api/v2/worker-pool/status?node_id=shadow', worker))
    require(sql('SELECT (SELECT count(*) FROM discovery_cursors)+(SELECT count(*) FROM jobs)') == '0', 'nonempty lab')
    discovery = launch(['bin/discovery_worker'], dict(ENV, STATE_DIRECTORY=STATE,
        PGRUST_DATABASE_URL=DSN+'&application_name=shadow_discovery', PGRUST_DISCOVERY_SCANNER='/bin/false',
        PGRUST_DISCOVERY_POLL_MS='1000', PGRUST_CONTROL_PLANE_URL=common['PGRUST_CONTROL_PLANE_URL']))
    tick = wait('Discovery cursor poll', discovery_tick)
    stamp = fresh(status, operator, discovery)
    manager = launch(['python3', '-IB', 'deploy/worker_manager.py'], common)
    initial = fleet(manager, COUNTS)
    wait('job_init admission', lambda: admitted(api(status, operator), {'shadow-job_init-0'}))

    def scale(role, desired, code=200):
        api('/api/scheduler/scale', operator, dict(node_id=NODE, stage=role, desired=desired), code, 'PUT')

    for invalid in ('metadata', 'publish', 'mixed'):
        scale(invalid, 0, 400)
    scale('tts', 7, 400)
    for role in ('job_init', 'tts'):
        scale(role, 0)
    fleet(manager, dict(COUNTS, job_init=0, tts=0))
    for role in ('job_init', 'tts'):
        scale(role, -1)
    fleet(manager, COUNTS, initial)
    wait('restored job_init admission', lambda: admitted(api(status, operator), {'shadow-job_init-0'}))
    require(os.readlink(f'/proc/{discovery.pid}/exe') == str(BASE/'bin/discovery_worker')
            and (discovery_tick() or '') > tick, 'Discovery stalled')
    require(sql('SELECT (SELECT count(*) FROM jobs)+(SELECT count(*) FROM stage_leases)') == '0', 'unexpected work')
    fresh(status, operator, discovery, stamp)
    require(shutdown(manager, 40) == 0, 'manager drain')
    for exe in Path('/proc').glob('[0-9]*/exe'):
        try:
            require(Path(os.readlink(exe)).name not in ('download_worker','pgrust_worker'), 'orphan')
        except (FileNotFoundError, ProcessLookupError):
            pass
    retry(operator, worker)
    require(shutdown(discovery, 10) in (0, -signal.SIGTERM), 'Discovery shutdown')
    discovery_count(0)
    final = json.loads(HEARTBEAT.read_bytes())
    require(final['pid'] == discovery.pid and check_status(api(status, operator), final, 'stopped'),
            'missing stopped Discovery status')
    print('PASS idle fleet, drain, restore, Discovery and delayed retry', flush=True)


if __name__ == '__main__':
    try:
        main()
    except Exception as error:
        print('FAIL', str(error) if type(error) is RuntimeError else type(error).__name__,
              'line', __import__('traceback').extract_tb(error.__traceback__)[-1].lineno, flush=True)
        sys.exit(1)
