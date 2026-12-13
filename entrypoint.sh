#!/bin/sh
set -eu
UMASK=${UMASK:-002}
case "$UMASK" in
    [0-7][0-7][0-7]|0[0-7][0-7][0-7]) ;;
    *) echo "[kodi-arr] ERROR: UMASK must be a three-digit octal mask (or four digits with leading zero)" >&2; exit 1 ;;
esac
umask "$UMASK"
echo "[kodi-arr] Using UMASK $(umask)"
echo '[kodi-arr] Initializing persistent configuration and logs'
mkdir -p /config/logs
chown -R "$PUID:$PGID" /config
echo "[kodi-arr] Starting service as UID $PUID / GID $PGID"
exec gosu "$PUID:$PGID" python /app/app.py
