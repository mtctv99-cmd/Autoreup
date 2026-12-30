#!/bin/sh
# Install service definitions only. Do not start daemons or alter databases.
set -eu
case "${1:-}" in
  controller) account=controller; units='controller discovery upload';;
  worker) account=worker; units=workers;;
  worker-funasr) account=worker; units='workers funasr';;
  *) echo 'usage: provision.sh controller|worker|worker-funasr' >&2; exit 2;;
esac
cd /opt/autoreup/pgrust_v3
getent group autoreup >/dev/null || groupadd --system autoreup
id -u "autoreup-$account" >/dev/null 2>&1 || useradd --system --gid autoreup --home-dir "/var/lib/autoreup-$account" --shell /usr/sbin/nologin "autoreup-$account"
install -d -m 0750 /etc/autoreup
if [ ! -e "/etc/autoreup/$account.env" ]; then
  install -m 0600 "deploy/$account.env.example" "/etc/autoreup/$account.env"
fi
if [ "$account" = controller ]; then
  for name in upload.env sever-upload.json; do
    if [ ! -e "/etc/autoreup/$name" ]; then
      install -o autoreup-controller -g autoreup -m 0600 "deploy/$name.example" "/etc/autoreup/$name"
    fi
  done
fi
for unit in $units; do
  install -m 0644 "deploy/autoreup-$unit.service" /etc/systemd/system/
done
if [ "${1:-}" = worker-funasr ]; then
  for name in funasr.env worker-funasr.env; do
    if [ ! -e "/etc/autoreup/$name" ]; then
      install -m 0600 "deploy/$name.example" "/etc/autoreup/$name"
    fi
  done
  install -d -m 0755 /etc/systemd/system/autoreup-workers.service.d
  install -m 0644 deploy/autoreup-workers-funasr.conf /etc/systemd/system/autoreup-workers.service.d/funasr.conf
fi
systemctl daemon-reload
echo "Edit /etc/autoreup/$account.env and verify mounts before starting services."
