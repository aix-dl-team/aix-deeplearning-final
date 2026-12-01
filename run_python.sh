#!/bin/sh
set -eu
PROJECT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
# macOS의 로컬 OpenMP 런타임이 있으면 이 프로세스에서만 사용한다.
if [ -f "$PROJECT_DIR/.venv/lib/libomp.dylib" ]; then
    export DYLD_LIBRARY_PATH="$PROJECT_DIR/.venv/lib${DYLD_LIBRARY_PATH:+:$DYLD_LIBRARY_PATH}"
fi
exec "$PROJECT_DIR/.venv/bin/python" "$@"
