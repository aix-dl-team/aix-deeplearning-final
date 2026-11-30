#!/bin/sh
set -eu
PROJECT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
exec "$PROJECT_DIR/run_python.sh" "$PROJECT_DIR/scripts/verify_project.py" "$@"
