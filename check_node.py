import paramiko

client = paramiko.SSHClient()
client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
client.connect('192.168.1.117', username='reup', password='0211')

cmd = "ps -ef | grep 15173 | grep -v grep"
stdin, stdout, stderr = client.exec_command(cmd)
print("Node process for 15173:")
print(stdout.read().decode())

cmd2 = "cat /media/reup/Data_sv4/SVRV/sever_v2/run.sh | grep -C 5 15173"
stdin, stdout, stderr = client.exec_command(cmd2)
print("run.sh frontend command:")
print(stdout.read().decode())

client.close()
