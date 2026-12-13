#!/bin/sh
set -eu
echo '[kodi-arr] Initializing persistent configuration and logs'
mkdir -p /config/logs
chown -R "$PUID:$PGID" /config
echo "[kodi-arr] Starting service as UID $PUID / GID $PGID"
exec gosu "$PUID:$PGID" python /app/app.py
