#!/usr/bin/env bash
# What the test stack's playground machine needs before `docker compose up` (spec 023): a client
# key, a host key and the base images, in a gitignored directory. Keys are kept while the
# machine's container exists; a new container gets new ones.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
STATE="$ROOT/backend/tests/playground-machine/.state"
MACHINE="$STATE/machine" # the only part the container sees
IMAGES=(python:3.12-alpine nginx:alpine-slim)

container="$(docker ps -aq \
  --filter "label=com.docker.compose.project=${COMPOSE_PROJECT_NAME:-collab-coding-test}" \
  --filter "label=com.docker.compose.service=playground-machine")"
changed=""

umask 077
mkdir -p "$MACHINE"
if [[ -z "$container" || ! -s "$STATE/client_ed25519_key" || ! -s "$MACHINE/client.pub" ||
  ! -s "$MACHINE/ssh_host_ed25519_key" || ! -s "$MACHINE/ssh_host_ed25519_key.pub" ]]; then
  rm -f "$STATE"/client_ed25519_key* "$MACHINE"/*.pub "$MACHINE/ssh_host_ed25519_key"
  ssh-keygen -q -t ed25519 -N "" -C playground-test-client -f "$STATE/client_ed25519_key"
  ssh-keygen -q -t ed25519 -N "" -C playground-test-host -f "$MACHINE/ssh_host_ed25519_key"
  mv "$STATE/client_ed25519_key.pub" "$MACHINE/client.pub"
  changed=1
fi

if [[ ! -s "$MACHINE/images.tar" || "$(cat "$MACHINE/images.list" 2> /dev/null)" != "${IMAGES[*]}" ]]; then
  for image in "${IMAGES[@]}"; do
    docker image inspect "$image" > /dev/null 2>&1 || docker pull -q "$image" > /dev/null
  done
  docker save -o "$MACHINE/images.tar.part" "${IMAGES[@]}"
  mv "$MACHINE/images.tar.part" "$MACHINE/images.tar"
  echo "${IMAGES[*]}" > "$MACHINE/images.list"
  changed=1
fi
# The playground user reads these from inside the container (playground-load-images).
chmod 755 "$MACHINE"
chmod 644 "$MACHINE/images.tar" "$MACHINE/images.list" "$MACHINE"/*.pub

# The container read the old files when it started.
if [[ -n "$changed" && -n "$container" ]]; then
  docker rm -fv "$container" > /dev/null
fi
