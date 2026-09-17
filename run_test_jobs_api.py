import paramiko

client = paramiko.SSHClient()
client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
client.connect('192.168.1.117', username='reup', password='0211')

cmd = 'cd /media/reup/Data_sv4/SVRV/sever_v2 && .venv/bin/python -m pytest sever/tests/test_api_jobs_service.py sever/tests/test_api_routes.py -v 2>&1'
stdin, stdout, stderr = client.exec_command(cmd, timeout=60)
print(stdout.read().decode())
client.close()
