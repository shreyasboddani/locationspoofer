#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")/.."

if [[ "$(uname -s)" != Darwin ]]; then
  printf 'Build the macOS bundle on a Mac.\n' >&2
  exit 1
fi
if [[ ! -x .venv/bin/python ]] || ! .venv/bin/python -c 'import PyInstaller, pymobiledevice3' 2>/dev/null; then
  ./scripts/setup.sh
fi

mkdir -p build
.venv/bin/python -m PyInstaller --noconfirm --clean \
  --windowed --onedir --name "GeoSim Mac" --osx-bundle-identifier com.geosim.mac \
  --specpath build --workpath build/pyinstaller --distpath dist \
  --add-data "$(pwd)/frontend:frontend" \
  --hidden-import uvicorn.logging --hidden-import uvicorn.loops.asyncio \
  --hidden-import uvicorn.protocols.http.h11_impl \
  --hidden-import uvicorn.protocols.websockets.websockets_sansio_impl \
  --hidden-import uvicorn.lifespan.on --hidden-import webview.platforms.cocoa \
  --collect-data pymobiledevice3 --collect-all developer_disk_image \
  --collect-submodules pmd_pytcp --recursive-copy-metadata pymobiledevice3 \
  --exclude-module pycparser.lextab --exclude-module pycparser.yacctab \
  --copy-metadata fastapi --copy-metadata pywebview \
  "$(pwd)/desktop_launcher.py"

bundle="dist/GeoSim Mac.app"
test -d "$bundle"
test -x "$bundle/Contents/MacOS/GeoSim Mac"
# Bonjour iPhone discovery uses the macOS local-network permission.
plist="$bundle/Contents/Info.plist"
/usr/libexec/PlistBuddy -c 'Add :NSLocalNetworkUsageDescription string GeoSim Mac finds and connects to your paired iPhone over Wi-Fi.' "$plist"
/usr/libexec/PlistBuddy -c 'Add :NSBonjourServices array' "$plist"
/usr/libexec/PlistBuddy -c 'Add :NSBonjourServices:0 string _apple-mobdev2._tcp' "$plist"
/usr/libexec/PlistBuddy -c 'Add :NSBonjourServices:1 string _remotepairing._tcp' "$plist"
codesign --force --sign - "$bundle"
codesign --verify --deep --strict "$bundle"
"$bundle/Contents/MacOS/GeoSim Mac" --self-test
printf '\nBuild complete: %s\n' "$bundle"
