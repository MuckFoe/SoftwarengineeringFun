#!/bin/sh
# Loads the base images from the host's copy, no registry needed. Also for tests, after a reset.
set -eu
if docker image inspect $(cat /playground-state/images.list) > /dev/null 2>&1; then
  exit 0
fi
docker load -q -i /playground-state/images.tar
