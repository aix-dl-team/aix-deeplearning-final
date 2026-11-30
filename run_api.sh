#!/bin/sh
set -eu
PROJECT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
exec "$PROJECT_DIR/run_python.sh" -m uvicorn \
    --app-dir "$PROJECT_DIR/code/api" backend_app:app \
    --host 127.0.0.1 --port "${PORT:-8000}" "$@"
