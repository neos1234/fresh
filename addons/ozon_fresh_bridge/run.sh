#!/usr/bin/with-contenv bash
set -euo pipefail

mkdir -p /data/profile
rm -f /tmp/.X99-lock /tmp/.X11-unix/X99
Xvfb :99 -screen 0 1366x900x24 >/tmp/xvfb.log 2>&1 &
export DISPLAY=:99

for _ in $(seq 1 40); do
  [ -e /tmp/.X11-unix/X99 ] && break
  sleep 0.5
done
if [ ! -e /tmp/.X11-unix/X99 ]; then
  cat /tmp/xvfb.log >&2 || true
  exit 1
fi

fluxbox >/tmp/fluxbox.log 2>&1 &
exec uv run --project /opt/ozon-mcp --no-dev python /app/bridge.py
