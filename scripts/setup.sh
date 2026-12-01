#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")/.."

if [[ -n "${GEOSIM_PYTHON:-}" ]]; then
  candidates=("$GEOSIM_PYTHON")
else
  candidates=(python3.12 python3 python3.13 python3.11 /opt/homebrew/bin/python3.12 /usr/local/bin/python3.12)
fi
python=""
for candidate in "${candidates[@]}"; do
  if "$candidate" -c 'import sys; sys.exit(sys.version_info < (3, 11))' 2>/dev/null; then
    python="$candidate"
    break
  fi
done
if [[ ! -x .venv/bin/python ]]; then
  if [[ -z "$python" ]]; then
    printf 'Python 3.11+ is required. Install it with: brew install python@3.12\n' >&2
    exit 1
  fi
  "$python" -m venv .venv
fi
.venv/bin/python -m pip install --upgrade pip
.venv/bin/python -m pip install -r requirements.txt -r requirements-dev.txt
.venv/bin/python -c 'import pymobiledevice3, fastapi, httpx, uvicorn; from importlib.metadata import version; print("pymobiledevice3", version("pymobiledevice3"))'
printf '\nSetup complete. Launch with ./Start\\ GeoSim\\ Mac.command\n'
