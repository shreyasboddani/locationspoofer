# GeoSim Mac repository guide

- `backend/main.py` owns FastAPI routes, lifespan and WebSocket connections. `simulation.py` sequences commands, owns playback state and publishes telemetry. `device_bridge.py` holds the DVT session. `route_engine.py`, `geocoder.py`, `presets.py` and `models.py` implement the corresponding domain code.
- `frontend/` is served directly. Leaflet is vendored and requires no JavaScript build. Keep visible states and controls usable in Safari/WKWebView and Chromium.
- Set up with `./scripts/setup.sh`. Run `./Start\ GeoSim\ Mac.command`, or prefix it with `GEOSIM_MOCK=1` for a wired-up mock iPhone.
- Run `GEOSIM_MOCK=1 .venv/bin/python -m pytest -q` and `.venv/bin/python desktop_launcher.py --self-test`. Run `./scripts/build_mac_app.sh` to produce and smoke-test the app bundle.
- Keep device operations async. Reuse one DVT location service on the active connection, serialize writes and clean up resources in reverse acquisition order. Before updating the pinned pymobiledevice3 dependency, inspect its installed Python API and run both source and bundled self-tests.
- Keep HTTP on loopback. Tests use the mock bridge, temporary preset files and mocked public HTTP responses. Use signed decimal latitude/longitude, meters and seconds internally, and mph at the API and UI.
- `ios/` contains GeoSim Preview, a standalone SwiftUI and MapKit app. Its route playback stays in the app. See `ios/README.md` for the Xcode run target.
