"""Launch GeoSim Mac in WKWebView or the default browser."""

import argparse
import atexit
import json
import logging
import os
import signal
import socket
import sys
import threading
import time
import webbrowser
from pathlib import Path
from urllib.request import urlopen

import uvicorn

from backend.main import create_app

LOG = logging.getLogger("geosim")
ASSETS = ("/", "/api/health", "/static/styles.css", "/static/app.js", "/static/vendor/leaflet/leaflet.js")


class LocalServer:
    def __init__(self, mock: bool | None = None):
        self.app = create_app(mock=mock)
        self.socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.socket.bind(("127.0.0.1", 0))
        self.port = self.socket.getsockname()[1]
        self.url = f"http://127.0.0.1:{self.port}"
        self.server = uvicorn.Server(uvicorn.Config(
            self.app, host="127.0.0.1", port=self.port,
            loop="asyncio", http="h11", ws="websockets-sansio",
            timeout_graceful_shutdown=12, access_log=False,
        ))
        self.thread = threading.Thread(
            target=self.server.run, kwargs={"sockets": [self.socket]}, name="GeoSim API",
        )
        self.closed = False

    def start(self) -> None:
        self.thread.start()
        deadline = time.monotonic() + 10
        while not self.server.started:
            if not self.thread.is_alive() or time.monotonic() >= deadline:
                raise RuntimeError("GeoSim Mac could not start the local server.")
            time.sleep(0.035)

    def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        self.server.should_exit = True
        if self.thread.ident is not None:
            self.thread.join()
        self.socket.close()


def self_test() -> None:
    from backend.device_bridge import verify_device_api

    verify_device_api()
    if sys.platform == "darwin":
        from webview.platforms import cocoa

        assert cocoa.AppKit is not None
    server = LocalServer(mock=True)
    try:
        server.start()
        for path in ASSETS:
            with urlopen(server.url + path, timeout=4) as response:
                data = response.read()
                if response.status != 200 or not data:
                    raise RuntimeError(f"Startup check failed for {path}")
                if path == "/api/health" and json.loads(data) != {"status": "ok", "mock": True}:
                    raise RuntimeError("Unexpected health response")
        with urlopen(server.url + "/api/devices", timeout=4) as response:
            if json.load(response)[0]["connection"] != "Mock":
                raise RuntimeError("Mock device did not initialize")
    finally:
        server.close()
    print("GeoSim Mac self-test passed.", flush=True)


def run_native(server: LocalServer) -> bool:
    if sys.platform != "darwin":
        return False
    try:
        import webview

        window = webview.create_window(
            "GeoSim Mac", server.url, width=1240, height=820, min_size=(760, 580),
        )
        window.events.closed += lambda: setattr(server.server, "should_exit", True)
        webview.start(gui="cocoa")
        return True
    except Exception:
        LOG.exception("The native window could not open. Trying the default browser.")
        return False


def wait_for_browser(server: LocalServer) -> None:
    if not webbrowser.open(server.url):
        raise RuntimeError(f"The default browser could not open {server.url}")
    print("GeoSim Mac is running in your browser. Ctrl+C quits.", flush=True)
    deadline = time.monotonic() + 120
    while server.thread.is_alive() and not server.server.should_exit:
        if server.app.state.simulation.listeners:
            deadline = time.monotonic() + 30
        if time.monotonic() >= deadline:
            break
        time.sleep(0.25)


def main() -> int:
    parser = argparse.ArgumentParser(description="GeoSim Mac")
    parser.add_argument("--self-test", action="store_true", help="Verify bundled imports and local HTTP startup")
    presentation = parser.add_mutually_exclusive_group()
    presentation.add_argument("--browser", action="store_true", help="Open the default browser")
    presentation.add_argument("--headless", action="store_true", help="Run the server and print its URL")
    args = parser.parse_args()
    if args.self_test:
        self_test()
        return 0

    if getattr(sys, "frozen", False):
        logs = Path.home() / "Library" / "Logs" / "GeoSim Mac"
        logs.mkdir(parents=True, exist_ok=True)
        logging.basicConfig(filename=logs / "launcher.log", level=logging.INFO)
    server = LocalServer()
    atexit.register(server.close)

    def interrupt(_signum, _frame) -> None:
        server.server.should_exit = True
        raise KeyboardInterrupt

    for signum in (signal.SIGINT, signal.SIGTERM):
        signal.signal(signum, interrupt)
    try:
        server.start()
        print(f"GeoSim Mac listening at {server.url}", flush=True)
        if args.headless:
            while server.thread.is_alive() and not server.server.should_exit:
                server.thread.join(timeout=0.25)
        elif args.browser or not run_native(server):
            wait_for_browser(server)
    except KeyboardInterrupt:
        pass
    finally:
        server.close()
        atexit.unregister(server.close)
    return 0


if __name__ == "__main__":
    sys.exit(main())
