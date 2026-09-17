import paramiko

client = paramiko.SSHClient()
client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
client.connect('192.168.1.117', username='reup', password='0211')

script = r'''#!/usr/bin/env python3
import os

env_path = "/media/reup/Data_sv4/SVRV/sever_v2/.env"
if os.path.exists(env_path):
    with open(env_path, "r") as f:
        content = f.read()
    print("--- Current .env content ---")
    print(content)

    # Check or update SEVER_RENDER_GPU=0
    lines = content.splitlines()
    new_lines = []
    found_render_gpu = False
    found_stt_device = False

    for line in lines:
        if line.strip().startswith("SEVER_RENDER_GPU="):
            new_lines.append("SEVER_RENDER_GPU=0")
            found_render_gpu = True
        elif line.strip().startswith("STT_DEVICE="):
            new_lines.append("STT_DEVICE=cuda:1")
            found_stt_device = True
        else:
            new_lines.append(line)

    if not found_render_gpu:
        new_lines.append("SEVER_RENDER_GPU=0")
    if not found_stt_device:
        new_lines.append("STT_DEVICE=cuda:1")

    new_content = "\n".join(new_lines) + "\n"
    with open(env_path, "w") as f:
        f.write(new_content)
    print("\n--- Updated .env content ---")
    print(new_content)
else:
    print(f".env not found at {env_path}")
'''

sftp = client.open_sftp()
with sftp.open('/tmp/update_server_env.py', 'w') as f:
    f.write(script)
sftp.close()

stdin, stdout, stderr = client.exec_command('python3 /tmp/update_server_env.py')
print(stdout.read().decode())
err = stderr.read().decode()
if err:
    print("STDERR:", err)
client.close()
