#!/bin/sh
set -eu
mkdir -p /config/logs
chown -R "$PUID:$PGID" /config
exec gosu "$PUID:$PGID" python /app/app.py
