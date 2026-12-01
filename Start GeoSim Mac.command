#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")"
# Finder starts commands with a restricted PATH.
export PATH="/opt/homebrew/bin:/usr/local/bin:$PATH"
if [[ ! -x .venv/bin/python ]] || ! .venv/bin/python -c 'import fastapi, pymobiledevice3, uvicorn' 2>/dev/null; then
  ./scripts/setup.sh
fi
exec .venv/bin/python desktop_launcher.py "$@"
