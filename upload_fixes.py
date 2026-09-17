import paramiko
from pathlib import Path

client = paramiko.SSHClient()
client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
client.connect('192.168.1.117', username='reup', password='0211')

sftp = client.open_sftp()

local_base = Path(r'C:\Users\MaiThanhChu\.zcode\workspace\default\repo_autoreup')
remote_base = '/media/reup/Data_sv4/SVRV/sever_v2'

files = [
    'sever/services/overlay_render_service.py',
    'sever/api/services/jobs.py',
    'fontend_v3/src/pages/Dashboard/MonitorPage.tsx',
]

for rel_path in files:
    local_path = str(local_base / rel_path)
    remote_path = f'{remote_base}/{rel_path}'
    print(f'Uploading {rel_path} -> {remote_path}...')
    sftp.put(local_path, remote_path)
    print(f'Uploaded {rel_path}')

sftp.close()
client.close()
print('All 3 optimized files uploaded successfully.')
