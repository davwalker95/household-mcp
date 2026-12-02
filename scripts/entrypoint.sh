#!/bin/sh
# Container entrypoint: fix ownership of the data volume (Fly mounts it as root), then drop root and run the
# server as the unprivileged "app" user. If already started as non-root, just run the command.
set -eu
DATA="${DATA_DIR:-/data}"
if [ "$(id -u)" = "0" ]; then
  mkdir -p "$DATA"
  chown -R app:app "$DATA"
  export HOME=/tmp
  exec setpriv --reuid=app --regid=app --init-groups --inh-caps=-all --bounding-set=-all "$@"
fi
exec "$@"
