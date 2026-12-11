#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"

HOST="${OBS_HOST:-127.0.0.1}"
PORT="${OBS_PORT:-8010}"

if [ -x ".venv/bin/uvicorn" ]; then
  exec .venv/bin/uvicorn app.main:app --host "$HOST" --port "$PORT"
fi

exec uvicorn app.main:app --host "$HOST" --port "$PORT"
