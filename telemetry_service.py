#!/usr/bin/env python3
from http.server import HTTPServer, BaseHTTPRequestHandler
import json
import glob
import subprocess
import psutil
from pathlib import Path
import redis

r_pool = redis.ConnectionPool(host='127.0.0.1', port=6379, decode_responses=True)

STAGE_LIST = [
    'job_init', 'metadata', 'download', 'audio_chunk',
    'stt', 'translate', 'tts', 'overlay_chunk', 'final_concat', 'publish'
]

STAGE_NAMES_VI = {
    'job_init': 'Khởi tạo',
    'metadata': 'Metadata',
    'download': 'Tải video',
    'audio_chunk': 'Cắt audio',
    'stt': 'STT Nhận diện',
    'translate': 'Dịch thuật',
    'tts': 'TTS Lồng tiếng',
    'overlay_chunk': 'Ghép Sub/Audio',
    'final_concat': 'Xuất video',
    'publish': 'Đăng tải',
    'running': 'Đang xử lý'
}

def get_telemetry_data():
    r = redis.Redis(connection_pool=r_pool)
    
    # 1. Hardware
    cpu_pct = psutil.cpu_percent(interval=None)
    ram = psutil.virtual_memory()
    
    cpu_temp = None
    try:
        temps = psutil.sensors_temperatures()
        if 'k10temp' in temps and temps['k10temp']:
            cpu_temp = round(temps['k10temp'][0].current)
        elif 'coretemp' in temps and temps['coretemp']:
            cpu_temp = round(temps['coretemp'][0].current)
    except Exception:
        pass

    disks = []
    for p, label in [('/', 'Disk OS'), ('/media/reup/Data_sv4', 'Data_sv4')]:
        try:
            u = psutil.disk_usage(p)
            disks.append({
                'mount': p,
                'label': label,
                'total_gb': round(u.total / (1024**3), 1),
                'used_gb': round(u.used / (1024**3), 1),
                'free_gb': round(u.free / (1024**3), 1),
                'percent': round(u.percent, 1)
            })
        except Exception:
            pass

    gpus = []
    try:
        cmd = ['nvidia-smi', '--query-gpu=index,name,temperature.gpu,memory.used,memory.total,power.draw,utilization.gpu', '--format=csv,noheader,nounits']
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=1)
        if res.returncode == 0:
            for line in res.stdout.strip().splitlines():
                parts = [p.strip() for p in line.split(',')]
                if len(parts) >= 7:
                    gpus.append({
                        'index': int(parts[0]),
                        'name': parts[1],
                        'temp': int(float(parts[2])),
                        'vram_used_mb': int(float(parts[3])),
                        'vram_total_mb': int(float(parts[4])),
                        'power_watts': round(float(parts[5])),
                        'util_gpu': int(float(parts[6]))
                    })
    except Exception:
        pass

    # 2. Workers
    total_workers = 0
    busy_workers = 0
    try:
        worker_keys = r.keys('worker:*')
        total_workers = len(worker_keys)
        for wk in worker_keys:
            if r.hget(wk, 'runtime_status') == 'busy':
                busy_workers += 1
    except Exception:
        pass

    # 3. Active Jobs (inflight + queues)
    active_jobs = []
    try:
        job_ids = set()
        inflight_keys = r.keys('inflight:*')
        for k in inflight_keys:
            for p in k.split(':'):
                if len(p) == 36 and '-' in p:
                    job_ids.add(p)

        for q in ('queue:download', 'queue:audio_chunk', 'queue:stt', 'queue:translate', 'queue:tts', 'queue:overlay_chunk', 'queue:final_concat', 'queue:publish'):
            for it in r.lrange(q, 0, 10):
                try:
                    d = json.loads(it)
                    if 'job_id' in d:
                        job_ids.add(d['job_id'])
                except Exception:
                    pass

        for jid in job_ids:
            h = r.hgetall(f'job:{jid}')
            if not h:
                continue

            done_cnt = 0
            running_stage = None
            for s in STAGE_LIST:
                st = h.get(f'{s}_state') or h.get(f'{s}_state:vi')
                if st in ('done', 'completed', 'success'):
                    done_cnt += 1
                elif st == 'running' and not running_stage:
                    running_stage = s

            pct = round((done_cnt / len(STAGE_LIST)) * 100)
            if running_stage:
                pct = min(99, pct + 5)

            curr_stage_name = running_stage or h.get('status') or 'running'
            active_jobs.append({
                'job_id': jid,
                'title': h.get('title') or 'Untitled',
                'translated_title': h.get('translated_title') or h.get('title') or 'Untitled',
                'video_url': h.get('video_url') or h.get('source_url') or '',
                'status': h.get('status') or 'running',
                'current_stage': curr_stage_name,
                'stage_label': STAGE_NAMES_VI.get(curr_stage_name, curr_stage_name),
                'progress_pct': pct,
                'done_stages': done_cnt,
                'total_stages': len(STAGE_LIST),
                'created_at': h.get('created_at')
            })
    except Exception:
        pass

    # 4. Upload Queue upcoming
    base_q = Path('/media/reup/Data_sv4/SVRV/sever_v2/data/upload_queue')
    pending_files = glob.glob(str(base_q / '*/pending/*/manifest.json'))
    upcoming = []
    for pf in pending_files:
        try:
            with open(pf, 'r', encoding='utf-8') as f:
                d = json.load(f)
                upcoming.append({
                    'title': d.get('title') or 'Untitled',
                    'channel_name': d.get('channel_name') or d.get('channel_id') or 'Unknown',
                    'platform': (d.get('platform') or 'youtube').lower(),
                    'scheduled_time': d.get('scheduled_time') or '',
                    'source_url': d.get('source_url') or '',
                    'job_id': d.get('job_id') or ''
                })
        except Exception:
            pass

    upcoming.sort(key=lambda x: x.get('scheduled_time') or '')

    done_cnt = len(glob.glob(str(base_q / '*/done/*/manifest.json')))
    uploading_cnt = len(glob.glob(str(base_q / '*/uploading/*/manifest.json')))
    failed_cnt = len(glob.glob(str(base_q / '*/failed/*/manifest.json')))
    pending_cnt = len(pending_files)
    total_q = done_cnt + pending_cnt + uploading_cnt + failed_cnt
    pct_q = round((done_cnt / max(1, total_q)) * 100)

    queue_totals = {
        'total': total_q,
        'pending': pending_cnt,
        'uploading': uploading_cnt,
        'uploaded': done_cnt,
        'done': done_cnt,
        'failed': failed_cnt,
        'percent': pct_q
    }

    return {
        'hardware': {
            'cpu': {'percent': round(cpu_pct, 1), 'temp': cpu_temp},
            'ram': {'percent': round(ram.percent, 1), 'used_gb': round(ram.used / (1024**3), 1), 'total_gb': round(ram.total / (1024**3), 1)},
            'disks': disks,
            'gpus': gpus
        },
        'workers': {
            'total': total_workers,
            'busy': busy_workers,
            'idle': max(0, total_workers - busy_workers)
        },
        'active_jobs': active_jobs,
        'upload_queue': {
            'totals': queue_totals,
            'upcoming': upcoming[:100]
        }
    }

class TelemetryHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path.startswith('/api/telemetry') or self.path == '/':
            try:
                data = get_telemetry_data()
                payload = json.dumps(data, ensure_ascii=False).encode('utf-8')
                self.send_response(200)
                self.send_header('Content-Type', 'application/json; charset=utf-8')
                self.send_header('Content-Length', str(len(payload)))
                self.send_header('Access-Control-Allow-Origin', '*')
                self.end_headers()
                self.wfile.write(payload)
            except Exception as e:
                err_msg = json.dumps({'error': str(e)}).encode('utf-8')
                self.send_response(500)
                self.send_header('Content-Type', 'application/json')
                self.end_headers()
                self.wfile.write(err_msg)
        else:
            self.send_response(404)
            self.end_headers()

    def log_message(self, format, *args):
        pass

if __name__ == '__main__':
    server = HTTPServer(('0.0.0.0', 18002), TelemetryHandler)
    server.serve_forever()
