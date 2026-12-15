#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
make install
make db
make migrate
.venv/bin/python -m bandwidth.ise_setup start-collector

.venv/bin/uvicorn bandwidth.api:app --host 127.0.0.1 --port "${PORT:-8000}" &
api_pid=$!
.venv/bin/python -m bandwidth.worker &
worker_pid=$!
cleanup() {
  kill "$api_pid" "$worker_pid" 2>/dev/null || true
  wait "$api_pid" "$worker_pid" 2>/dev/null || true
}
trap cleanup EXIT
trap 'exit 0' INT TERM
wait -n "$api_pid" "$worker_pid"
