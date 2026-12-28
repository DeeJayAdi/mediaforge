#!/bin/sh
# Przygotowuje wolumen i oddaje uprawnienia roota, zanim wystartuje aplikacja.
set -e
DATA_DIR="${DATA_DIR:-/mnt/data/mediaforge}"
export DATA_DIR
mkdir -p "$DATA_DIR"

if [ "$(stat -c %d "$DATA_DIR")" = "$(stat -c %d /)" ]; then
  echo "UWAGA: pod $DATA_DIR nie ma podłączonego wolumenu. Pliki znikną razem z kontenerem." >&2
fi

if [ "$(id -u)" = 0 ]; then
  uid="${PUID:-1000}"; gid="${PGID:-1000}"
  if [ "$(stat -c %u:%g "$DATA_DIR")" != "$uid:$gid" ]; then
    chown -R "$uid:$gid" "$DATA_DIR" || echo "UWAGA: nie mogę zmienić właściciela $DATA_DIR" >&2
  fi
  # --keep-groups zostawia grupę render, potrzebną do /dev/dri
  exec setpriv --reuid "$uid" --regid "$gid" --keep-groups --no-new-privs "$@"
fi
exec "$@"
