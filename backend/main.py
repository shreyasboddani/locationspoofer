"""The loopback-only API, status stream and bundled frontend."""

import asyncio
import os
import sys
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import Annotated
from uuid import UUID

import anyio
import httpx
from fastapi import FastAPI, HTTPException, Query, Request, Response, WebSocket
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import ValidationError
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.websockets import WebSocketDisconnect

from backend.device_bridge import DeviceBridge, DeviceError, MockDeviceBridge
from backend.geocoder import Geocoder, GeocodingError, PlaceSuggestions
from backend.models import (
    ConnectRequest, Coordinate, Device, DeviceTarget, DriftRequest, Health, Message,
    PauseRequest, PlanRequest, PlaybackOptions, Preset, PresetInput, RenameRequest,
    RoutePlan, SearchResult, StartRequest, Status,
)
from backend.presets import ROOT, Presets, presets_path
from backend.route_engine import ROUTE_TICK_SECONDS, plan_route, playback_clock
from backend.simulation import Simulation

FRONTEND = Path(getattr(sys, "_MEIPASS", ROOT)) / "frontend"


def same_origin(origin: str | None, host: str | None) -> bool:
    return origin is None or (host is not None and origin in {f"http://{host}", f"https://{host}"})


def create_app(
    *, mock: bool | None = None, preset_file: Path | None = None,
    transport: httpx.AsyncBaseTransport | None = None, tick_interval: float = ROUTE_TICK_SECONDS,
) -> FastAPI:
    mock_mode = os.getenv("GEOSIM_MOCK") == "1" if mock is None else mock

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        bridge = MockDeviceBridge() if mock_mode else DeviceBridge()
        simulation = Simulation(bridge)
        if mock_mode:
            await simulation.connect(ConnectRequest(udid=MockDeviceBridge.test_device.udid))
        app.state.simulation = simulation
        async with httpx.AsyncClient(
            transport=transport, timeout=httpx.Timeout(8, connect=4), follow_redirects=True,
        ) as client:
            app.state.http = client
            app.state.geocoder = Geocoder(client)
            app.state.suggestions = PlaceSuggestions(client)
            clock = asyncio.create_task(playback_clock(simulation.tick, tick_interval))
            try:
                yield
            finally:
                clock.cancel()
                try:
                    with suppress(asyncio.CancelledError):
                        await clock
                finally:
                    await simulation.close()

    app = FastAPI(title="GeoSim Mac", version="1.0.0", lifespan=lifespan)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost", "testserver"])
    presets = Presets(preset_file or presets_path())

    @app.middleware("http")
    async def protect_local_api(request: Request, call_next):
        if request.url.path.startswith("/api/") and not same_origin(
            request.headers.get("origin"), request.headers.get("host"),
        ):
            return JSONResponse({"detail": "GeoSim Mac accepts requests from its local window."}, status_code=403)
        if request.url.path.startswith("/api/") and request.method in {"POST", "PATCH", "DELETE"}:
            media_type = request.headers.get("content-type", "").split(";", 1)[0]
            if media_type != "application/json":
                return JSONResponse({"detail": "Send application/json."}, status_code=415)
        response = await call_next(request)
        if request.url.path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    @app.exception_handler(DeviceError)
    async def device_error(_request: Request, exc: DeviceError) -> JSONResponse:
        return JSONResponse({"detail": str(exc)}, status_code=exc.status_code)

    @app.exception_handler(GeocodingError)
    async def search_error(_request: Request, exc: GeocodingError) -> JSONResponse:
        return JSONResponse({"detail": str(exc)}, status_code=503)

    def sim(request: Request) -> Simulation:
        return request.app.state.simulation

    @app.get("/", include_in_schema=False)
    async def home() -> FileResponse:
        return FileResponse(FRONTEND / "index.html")

    @app.get("/api/health")
    async def health() -> Health:
        return Health(mock=mock_mode)

    @app.get("/api/status")
    async def status(request: Request) -> Status:
        return sim(request).status()

    @app.get("/api/devices")
    async def devices(request: Request) -> list[Device]:
        return await sim(request).bridge.discover()

    @app.post("/api/devices/connect")
    async def connect(request: Request, target: ConnectRequest) -> Status:
        return await sim(request).connect(target)

    @app.post("/api/devices/enable-wifi")
    async def enable_wifi(request: Request, target: DeviceTarget) -> Message:
        return Message(message=await sim(request).bridge.enable_wifi(target))

    @app.post("/api/devices/reveal-developer-mode")
    async def reveal(request: Request, target: DeviceTarget) -> Message:
        return Message(message=await sim(request).bridge.reveal(target))

    @app.post("/api/devices/mount-ddi")
    async def mount(request: Request, target: ConnectRequest) -> Message:
        return Message(message=await sim(request).bridge.mount(target))

    @app.post("/api/location/set")
    async def set_location(request: Request, coordinate: Coordinate) -> Status:
        return await sim(request).set_location(coordinate)

    @app.post("/api/location/pause")
    async def pause(request: Request, options: PauseRequest) -> Status:
        return await sim(request).pause(options)

    @app.post("/api/location/drift")
    async def drift(request: Request, options: DriftRequest) -> Status:
        return await sim(request).set_drift(options.enabled)

    @app.post("/api/location/clear")
    async def clear(request: Request) -> Status:
        return await sim(request).clear()

    @app.post("/api/route/plan")
    async def plan(request: Request, options: PlanRequest) -> RoutePlan:
        return await plan_route(options, request.app.state.http)

    @app.post("/api/route/start")
    async def start(request: Request, options: StartRequest) -> Status:
        return await sim(request).start(options)

    @app.patch("/api/route/options")
    async def route_options(request: Request, options: PlaybackOptions) -> Status:
        return await sim(request).configure(options)

    @app.post("/api/route/stop")
    async def stop(request: Request) -> Status:
        return await sim(request).stop()

    @app.get("/api/geocode/suggest")
    async def suggest_places(
        request: Request, q: Annotated[str, Query(min_length=3, max_length=200)],
        lat: Annotated[float, Query(ge=-90, le=90)],
        lon: Annotated[float, Query(ge=-180, le=180)],
    ) -> list[SearchResult]:
        return await request.app.state.suggestions.search(q, Coordinate(lat=lat, lon=lon))

    @app.get("/api/geocode")
    async def geocode(request: Request, q: Annotated[str, Query(min_length=3, max_length=200)]) -> list[SearchResult]:
        return await request.app.state.geocoder.search(q)

    @app.get("/api/presets")
    async def list_presets() -> list[Preset]:
        try:
            return await presets.list()
        except (OSError, ValidationError) as exc:
            raise HTTPException(500, "Could not read saved presets. Check the data folder.") from exc

    @app.post("/api/presets", status_code=201)
    async def create_preset(values: PresetInput) -> Preset:
        try:
            return await presets.create(values)
        except (OSError, ValidationError) as exc:
            raise HTTPException(500, "Could not save the preset. Check the data folder.") from exc

    @app.patch("/api/presets/{preset_id}")
    async def rename_preset(preset_id: UUID, body: RenameRequest) -> Preset:
        try:
            return await presets.rename(preset_id, body.name)
        except KeyError as exc:
            raise HTTPException(404, "Preset not found.") from exc
        except (OSError, ValidationError) as exc:
            raise HTTPException(500, "Could not rename the preset. Check the data folder.") from exc

    @app.delete("/api/presets/{preset_id}", status_code=204)
    async def delete_preset(preset_id: UUID) -> Response:
        try:
            await presets.delete(preset_id)
        except KeyError as exc:
            raise HTTPException(404, "Preset not found.") from exc
        except (OSError, ValidationError) as exc:
            raise HTTPException(500, "Could not delete the preset. Check the data folder.") from exc
        return Response(status_code=204)

    @app.websocket("/ws/status")
    async def stream(websocket: WebSocket) -> None:
        if not same_origin(websocket.headers.get("origin"), websocket.headers.get("host")):
            await websocket.close(code=1008)
            return
        simulation = websocket.app.state.simulation
        queue: asyncio.Queue[Status] = asyncio.Queue(maxsize=8)
        await websocket.accept()
        simulation.listeners.add(queue)

        try:
            async with anyio.create_task_group() as workers:
                async def send() -> None:
                    try:
                        await websocket.send_text(simulation.status().model_dump_json())
                        while True:
                            await websocket.send_text((await queue.get()).model_dump_json())
                    except (WebSocketDisconnect, OSError):
                        workers.cancel_scope.cancel()

                workers.start_soon(send)
                try:
                    async for _message in websocket.iter_text():
                        pass
                finally:
                    workers.cancel_scope.cancel()
        finally:
            simulation.listeners.discard(queue)

    app.mount("/static", StaticFiles(directory=FRONTEND), name="static")
    return app


app = create_app()
