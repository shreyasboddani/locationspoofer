"""Serialize simulation actions and publish the latest state to each client."""

import asyncio
import random
from time import monotonic
from typing import Literal

from backend.device_bridge import DeviceBridge, DeviceError, DeviceLost, MockDeviceBridge
from backend.models import ConnectRequest, Coordinate, PauseRequest, PlaybackOptions, RouteMode, StartRequest, Status
from backend.route_engine import Playback, RoutePace, Track, offset


class Simulation:
    def __init__(self, bridge: DeviceBridge | MockDeviceBridge):
        self.bridge = bridge
        self.lock = asyncio.Lock()
        self.listeners: set[asyncio.Queue[Status]] = set()
        self.activity: Literal["idle", "static", "route"] = "idle"
        self.position: Coordinate | None = None
        self.anchor: Coordinate | None = None
        self.playback: Playback | None = None
        self.paused = False
        self.drift = False
        self.message: str | None = None
        self.last_step = self.last_drift = self.last_probe = 0.0
        self.owner: str | None = None

    def status(self, event: Literal["status", "coordinate", "device-disconnected"] = "status") -> Status:
        route = self.playback
        device = self.bridge.device
        state = "disconnected"
        if device:
            state = "connected"
            if self.activity != "idle":
                state = "paused" if self.paused else "simulating"
        remaining = route.remaining if route else None
        speed = route.speed if route and state == "simulating" else 0.0
        return Status(
            event=event, state=state, mock=self.bridge.mock, device=device,
            tunnel=self.bridge.tunnel, activity=self.activity, position=self.position,
            speed_mph=speed,
            speed_limit_mph=route.speed_limit_mph if route else None,
            heading=route.track.sample(route.distance, route.direction)[1] if route else None,
            distance_remaining_m=remaining,
            eta_s=route.eta if route else None,
            drift=self.drift, message=self.message,
        )

    def publish(self, event: Literal["status", "coordinate", "device-disconnected"] = "status") -> Status:
        status = self.status(event)
        for queue in self.listeners:
            if queue.full():
                queue.get_nowait()
            queue.put_nowait(status)
        return status

    def _reset(self) -> None:
        self.activity = "idle"
        self.position = self.anchor = None
        self.playback = None
        self.paused = self.drift = False
        self.owner = None

    def _require_device(self) -> None:
        if not self.bridge.device:
            raise DeviceError("Connect an iPhone first.", 409)

    async def _send(self, point: Coordinate) -> None:
        await self.bridge.set_location(point)
        self.position = point

    def _lost(self, error: DeviceLost) -> None:
        if self.activity != "idle":
            self.paused = True
        self.message = str(error)
        self.publish("device-disconnected")

    async def connect(self, request: ConnectRequest) -> Status:
        async with self.lock:
            previous_device, previous_tunnel = self.bridge.device, self.bridge.tunnel
            try:
                device = await self.bridge.connect(request)
            except DeviceError as exc:
                if not self.bridge.device and self.owner:
                    self._lost(DeviceLost(str(exc)))
                raise
            if self.owner and self.owner.casefold() != request.udid.casefold():
                self._reset()
            session_changed = previous_device is not device or previous_tunnel != self.bridge.tunnel
            if session_changed and self.anchor:
                try:
                    await self._send(self.anchor)
                    self.last_step = self.last_drift = monotonic()
                except DeviceLost as exc:
                    self._lost(exc)
                    raise
            self.message = "Device connected."
            return self.publish()

    async def set_location(self, point: Coordinate) -> Status:
        async with self.lock:
            self._require_device()
            try:
                await self._send(point)
            except DeviceLost as exc:
                self._lost(exc)
                raise
            self.owner = self.bridge.device.udid if self.bridge.device else None
            self.anchor = point
            self.activity = "static"
            self.playback = None
            self.paused = False
            self.last_drift = monotonic()
            self.message = "Simulated location applied."
            return self.publish("coordinate")

    async def start(self, request: StartRequest) -> Status:
        track = Track(request.plan.points)
        if track.length < 0.1:
            raise DeviceError("Choose route points at least 10 cm apart.", 422)
        async with self.lock:
            self._require_device()
            point, _ = track.sample(0)
            try:
                await self._send(point)
            except DeviceLost as exc:
                self._lost(exc)
                raise
            self.owner = self.bridge.device.udid if self.bridge.device else None
            self.anchor = point
            self.activity = "route"
            pace = None
            if request.plan.segment_seconds:
                pace = RoutePace(track, request.plan.segment_seconds, request.plan.speed_limits_mph)
            self.playback = Playback(
                track, request.options, pace=pace, default_speed=3 if request.plan.mode == RouteMode.WALK else 30,
            )
            self.playback.configure(request.options)
            self.paused = False
            self.last_step = monotonic()
            self.message = "Route playing."
            return self.publish("coordinate")

    async def _advance(self, now: float) -> None:
        route = self.playback
        if not route or route.finished:
            return
        elapsed = now - self.last_step
        self.last_step = now
        previous = route.distance, route.elapsed, route.direction, route.finished, route.speed, route.pace_time, route.speed_limit_mph
        route.advance(elapsed)
        point, _ = route.track.sample(route.distance, route.direction)
        try:
            await self._send(point)
        except DeviceLost:
            (route.distance, route.elapsed, route.direction, route.finished, route.speed,
             route.pace_time, route.speed_limit_mph) = previous
            raise
        self.anchor = point
        if route.finished:
            self.paused = True
            self.last_drift = now
            self.message = "Arrived. Holding at the destination."

    async def pause(self, request: PauseRequest) -> Status:
        async with self.lock:
            self._require_device()
            if self.activity == "idle":
                raise DeviceError("Apply a location or start a route first.", 409)
            if not request.paused and self.playback and self.playback.finished:
                raise DeviceError("The route is complete. Play it again to restart.", 409)
            now = monotonic()
            try:
                if request.paused and not self.paused:
                    await self._advance(now)
                    if self.anchor and self.position != self.anchor:
                        await self._send(self.anchor)
                elif not request.paused and self.paused and self.anchor:
                    await self._send(self.anchor)
                    self.last_step = now
                    if self.playback:
                        self.playback.configure(self.playback.options)
            except DeviceLost as exc:
                self._lost(exc)
                raise
            if request.drift is not None:
                self.drift = request.drift
            self.paused = request.paused
            self.last_drift = now
            if not (self.playback and self.playback.finished):
                self.message = "Holding location." if self.paused else "Location resumed."
            return self.publish("coordinate")

    async def configure(self, options: PlaybackOptions) -> Status:
        async with self.lock:
            if not self.playback or self.playback.finished:
                return self.status()
            try:
                if not self.paused:
                    await self._advance(monotonic())
            except DeviceLost as exc:
                self._lost(exc)
                raise
            self.playback.configure(options)
            return self.publish()

    async def set_drift(self, enabled: bool) -> Status:
        async with self.lock:
            if not enabled and self.bridge.device and self.anchor and self.position != self.anchor:
                try:
                    await self._send(self.anchor)
                except DeviceLost as exc:
                    self._lost(exc)
                    raise
            self.drift = enabled
            self.last_drift = monotonic()
            return self.publish()

    async def stop(self) -> Status:
        async with self.lock:
            if self.activity != "route":
                return self.status()
            try:
                if self.bridge.device and not self.paused:
                    await self._advance(monotonic())
            except DeviceLost as exc:
                self._lost(exc)
                raise
            self.playback = None
            self.activity = "static"
            self.paused = True
            self.last_drift = monotonic()
            self.message = "Route stopped. Holding the last location."
            return self.publish("coordinate")

    async def clear(self) -> Status:
        async with self.lock:
            if not self.bridge.device and self.owner:
                raise DeviceError("Reconnect the iPhone to confirm GPS was restored.", 409)
            try:
                await self.bridge.clear_location()
            except DeviceLost as exc:
                self._lost(exc)
                raise
            self._reset()
            self.message = "Real GPS restored."
            return self.publish()

    async def tick(self, now: float) -> None:
        async with self.lock:
            if not self.bridge.device:
                return
            try:
                # Moving routes detect transport loss on each DVT write. Skip the separate
                # network probe here so it cannot stall a stream of coordinates.
                if self.activity == "route" and not self.paused:
                    await self._advance(now)
                    self.publish("coordinate")
                    return
                if now - self.last_probe >= 3:
                    await self.bridge.probe()
                    self.last_probe = now
                if self.drift and self.anchor and now - self.last_drift >= 4:
                    await self._send(offset(self.anchor, random.uniform(1, 2), random.uniform(0, 360)))
                    self.last_drift = now
                    self.publish("coordinate")
            except DeviceLost as exc:
                self._lost(exc)

    async def close(self) -> None:
        async with self.lock:
            await self.bridge.close()
            self._reset()
