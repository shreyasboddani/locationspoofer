"""Route planning, great-circle geometry and elapsed-time playback."""

import asyncio
import math
import os
from bisect import bisect_left, bisect_right
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from time import monotonic

import httpx

from backend.geocoder import USER_AGENT
from backend.models import Coordinate, EndBehavior, PlanRequest, PlaybackOptions, RouteMode, RoutePlan

EARTH_M = 6_371_008.8
MPS_PER_MPH = 0.44704
TURN_WINDOW_M = 35


def haversine(start: Coordinate, end: Coordinate) -> float:
    lat_a, lat_b = math.radians(start.lat), math.radians(end.lat)
    delta_lon = math.radians(end.lon - start.lon)
    angle = math.sin((lat_b - lat_a) / 2) ** 2 + math.cos(lat_a) * math.cos(lat_b) * math.sin(delta_lon / 2) ** 2
    return 2 * EARTH_M * math.asin(math.sqrt(min(1, max(0, angle))))


def heading(start: Coordinate, end: Coordinate) -> float:
    lat_a, lat_b = math.radians(start.lat), math.radians(end.lat)
    delta_lon = math.radians(end.lon - start.lon)
    east = math.sin(delta_lon) * math.cos(lat_b)
    north = math.cos(lat_a) * math.sin(lat_b) - math.sin(lat_a) * math.cos(lat_b) * math.cos(delta_lon)
    return math.degrees(math.atan2(east, north)) % 360


def offset(start: Coordinate, distance_m: float, bearing: float) -> Coordinate:
    angular = distance_m / EARTH_M
    lat, lon, direction = map(math.radians, (start.lat, start.lon, bearing))
    sin_lat = math.sin(lat) * math.cos(angular) + math.cos(lat) * math.sin(angular) * math.cos(direction)
    new_lat = math.asin(min(1, max(-1, sin_lat)))
    new_lon = lon + math.atan2(
        math.sin(direction) * math.sin(angular) * math.cos(lat),
        math.cos(angular) - math.sin(lat) * math.sin(new_lat),
    )
    return Coordinate(lat=math.degrees(new_lat), lon=(math.degrees(new_lon) + 180) % 360 - 180)


def decode_polyline(encoded: str, precision: int = 5) -> list[Coordinate]:
    """Decode a Google/OSRM encoded polyline, including polyline6."""
    if not 0 <= precision <= 8:
        raise ValueError("Polyline precision must be 0 through 8")
    values: list[int] = []
    value = shift = 0
    for char in encoded:
        chunk = ord(char) - 63
        if not 0 <= chunk <= 63 or shift > 35:
            raise ValueError("Invalid encoded polyline")
        value |= (chunk & 31) << shift
        if chunk < 32:
            values.append(~(value >> 1) if value & 1 else value >> 1)
            value = shift = 0
        else:
            shift += 5
    if shift or len(values) % 2:
        raise ValueError("Incomplete encoded polyline")
    lat = lon = 0
    scale = 10 ** precision
    points = []
    for delta_lat, delta_lon in zip(values[::2], values[1::2], strict=True):
        lat += delta_lat
        lon += delta_lon
        points.append(Coordinate(lat=lat / scale, lon=lon / scale))
    return points


class Track:
    def __init__(self, points: Iterable[Coordinate]):
        points = iter(points)
        self.points = [next(points)]
        self.distances = [0.0]
        for point in points:
            length = haversine(self.points[-1], point)
            if length > 1e-6:
                self.distances.append(self.distances[-1] + length)
                self.points.append(point)
        self.length = self.distances[-1]
        self.turns = self._turns()
        self.turn_positions = [position for position, _ in self.turns]

    def _turns(self) -> list[tuple[float, float]]:
        turns = []
        for index in range(1, len(self.points) - 1):
            before, at, after = self.points[index - 1:index + 2]
            incoming = (heading(at, before) + 180) % 360
            outgoing = heading(at, after)
            angle = abs((outgoing - incoming + 180) % 360 - 180)
            if angle > 35:
                turns.append((self.distances[index], min(0.7, angle / 180)))
        return turns

    def slowdown(self, distance: float) -> float:
        start = bisect_left(self.turn_positions, distance - TURN_WINDOW_M)
        end = bisect_right(self.turn_positions, distance + TURN_WINDOW_M)
        reduction = max(
            (strength * (1 - abs(at - distance) / TURN_WINDOW_M) for at, strength in self.turns[start:end]),
            default=0.0,
        )
        return 1 - reduction

    def sample(self, distance: float, direction: int = 1) -> tuple[Coordinate, float | None]:
        if len(self.points) == 1:
            return self.points[0], None
        distance = min(self.length, max(0, distance))
        index = (bisect_right if direction == 1 else bisect_left)(self.distances, distance) - 1
        index = max(0, min(index, len(self.points) - 2))
        start, end = self.points[index:index + 2]
        travelled = distance - self.distances[index]
        length = self.distances[index + 1] - self.distances[index]
        if travelled <= 0:
            position = start
        elif travelled >= length:
            position = end
        else:
            position = offset(start, travelled, heading(start, end))
        if direction == 1:
            bearing = heading(position, end) if position != end else (heading(end, start) + 180) % 360
        else:
            bearing = heading(position, start) if position != start else (heading(start, end) + 180) % 360
        return position, bearing


async def plan_route(request: PlanRequest, client: httpx.AsyncClient) -> RoutePlan:
    if request.mode == RouteMode.WALK:
        base = os.getenv("GEOSIM_OSRM_WALK", "https://routing.openstreetmap.de/routed-foot")
    else:
        base = os.getenv("GEOSIM_OSRM_DRIVE", "https://router.project-osrm.org")
    locations = ";".join(f"{point.lon:.7f},{point.lat:.7f}" for point in request.points)
    try:
        response = await client.get(
            f"{base.rstrip('/')}/route/v1/driving/{locations}",
            params={"overview": "full", "geometries": "geojson", "steps": "true"},
            headers={"User-Agent": USER_AGENT},
        )
        response.raise_for_status()
        document = response.json()
        geometry = document["routes"][0]["geometry"]
        if document.get("code") != "Ok" or geometry["type"] != "LineString":
            raise ValueError("No route geometry")
        points = [Coordinate(lat=row[1], lon=row[0]) for row in geometry["coordinates"]]
        if not 2 <= len(points) <= 50_000:
            raise ValueError("Invalid point count")
        distance = Track(points).length
        if distance <= 0:
            raise ValueError("Invalid route length")
    except (httpx.HTTPError, KeyError, IndexError, TypeError, ValueError):
        return RoutePlan(
            points=request.points,
            distance_m=Track(request.points).length,
            mode=request.mode,
            source="straight-line",
            warning="Road routing was unavailable for these points. The preview uses straight-line segments.",
        )
    return RoutePlan(points=points, distance_m=distance, mode=request.mode, source="osrm")


@dataclass(slots=True)
class Playback:
    track: Track
    options: PlaybackOptions
    distance: float = 0
    elapsed: float = 0
    direction: int = 1
    finished: bool = False
    speed: float = 0

    @property
    def remaining(self) -> float:
        return self.track.length - self.distance if self.direction == 1 else self.distance

    def advance(self, seconds: float) -> None:
        if seconds <= 0 or self.finished:
            return
        self.elapsed += seconds
        speed = self.options.speed_mph
        if self.options.realistic:
            speed *= (1 + 0.10 * math.sin(self.elapsed * 0.78)) * self.track.slowdown(self.distance)
        self.speed = speed
        distance = self.distance + self.direction * speed * MPS_PER_MPH * seconds
        length = self.track.length
        if self.options.end_behavior == EndBehavior.HOLD:
            self.distance = min(length, distance)
            self.finished = self.distance >= length
            if self.finished:
                self.speed = 0
        elif self.options.end_behavior == EndBehavior.LOOP:
            self.distance = distance % length
        else:
            phase = distance if self.direction == 1 else 2 * length - distance
            phase %= 2 * length
            self.direction = 1 if phase < length else -1
            self.distance = phase if self.direction == 1 else 2 * length - phase


async def playback_clock(tick: Callable[[float], Awaitable[None]], interval: float = 1.0) -> None:
    """Schedule against a monotonic clock without queueing missed ticks."""
    next_tick = monotonic() + interval
    while True:
        await asyncio.sleep(max(0.0, next_tick - monotonic()))
        await tick(monotonic())
        next_tick = max(next_tick + interval, monotonic())
