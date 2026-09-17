import paramiko
from pathlib import Path

client = paramiko.SSHClient()
client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
client.connect('192.168.1.117', username='reup', password='0211')

sftp = client.open_sftp()
local_path = r'C:\Users\MaiThanhChu\.zcode\workspace\default\repo_autoreup\sever\api\services\jobs.py'
remote_path = '/media/reup/Data_sv4/SVRV/sever_v2/sever/api/services/jobs.py'
sftp.put(local_path, remote_path)
sftp.close()

cmd = 'cd /media/reup/Data_sv4/SVRV/sever_v2 && .venv/bin/python -m pytest sever/tests/test_api_routes.py -k "test_api_list_jobs_supports_status_filter_and_paging" -v 2>&1'
stdin, stdout, stderr = client.exec_command(cmd, timeout=30)
print(stdout.read().decode())
client.close()
