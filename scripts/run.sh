#!/usr/bin/env bash
# Run Titan in the foreground.  scripts/run.sh [--voice]   (Ctrl+C stops both)
set -euo pipefail
cd "$(dirname "$0")/.."
PY=.venv/bin/python; [ -x "$PY" ] || PY=python3
if [ "${1:-}" = "--voice" ]; then
  "$PY" server.py & SERVER=$!
  trap 'kill $SERVER 2>/dev/null' EXIT
  sleep 2
  "$PY" voice.py
else
  exec "$PY" server.py
fi
