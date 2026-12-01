#!/bin/bash
# Starts Docker, loads the base images, then starts SSH: an open SSH port means ready.
set -euo pipefail

state=/playground-state
if [[ ! -s $state/client.pub || ! -s $state/images.tar ]]; then
  echo "run scripts/playground-test-keys.sh first" >&2
  exit 1
fi
install -m 600 "$state/ssh_host_ed25519_key" /etc/ssh/ssh_host_ed25519_key
install -d -m 700 -o playground -g playground /home/playground/.ssh
echo "restrict,pty,port-forwarding $(cat "$state/client.pub")" > /home/playground/.ssh/authorized_keys
chown playground:playground /home/playground/.ssh/authorized_keys
chmod 600 /home/playground/.ssh/authorized_keys

trap 'kill -TERM $(jobs -p) 2> /dev/null || true' EXIT
trap 'exit 0' TERM INT

# Naming dockerd and its socket keeps the image's entrypoint from opening a TCP port.
dockerd-entrypoint.sh dockerd --host=unix:///var/run/docker.sock --log-level=warn &
for _ in $(seq 300); do
  docker info > /dev/null 2>&1 && break
  sleep 0.1
done
playground-load-images

/usr/sbin/sshd -D -e &
wait -n
