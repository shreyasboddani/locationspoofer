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
KPH_PER_MPH = 1.609344
ROUTE_TICK_SECONDS = 0.25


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
        self.route_distances = [0.0]
        for point in points:
            length = haversine(self.points[-1], point)
            if length > 1e-6:
                self.distances.append(self.distances[-1] + length)
                self.points.append(point)
            self.route_distances.append(self.distances[-1])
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


def segment_lengths(distances: list[float]) -> list[float]:
    return [end - start for start, end in zip(distances, distances[1:])]


def distribute_duration(weights: list[float], seconds: float) -> list[float]:
    # Keep sub-decimeter and duplicate shape points from creating zero-time intervals.
    weights = [max(0.001, weight) for weight in weights]
    total = sum(weights)
    return [seconds * weight / total for weight in weights]


def route_timing(route: dict, track: Track) -> tuple[float | None, list[float] | None]:
    try:
        duration = float(route["duration"])
        if not math.isfinite(duration) or duration <= 0:
            return None, None
        lengths = segment_lengths(track.route_distances)
        times: list[float] = []
        for leg in route.get("legs", []):
            annotations = [float(value) for value in leg["annotation"]["duration"]]
            if not annotations:
                continue
            if not all(math.isfinite(value) and value >= 0 for value in annotations):
                raise ValueError("Invalid segment estimate")
            leg_time = float(leg["duration"])
            if not math.isfinite(leg_time) or leg_time <= 0:
                raise ValueError("Invalid leg estimate")
            steps = [(len(step["geometry"]["coordinates"]) - 1, float(step["duration"])) for step in leg.get("steps", [])]
            if (sum(count for count, _ in steps) == len(annotations)
                    and all(count >= 0 and math.isfinite(seconds) and (seconds > 0 if count else seconds == 0)
                            for count, seconds in steps)):
                index = 0
                for count, seconds in steps:
                    if count:
                        times.extend(distribute_duration(annotations[index:index + count], seconds))
                        index += count
            else:
                times.extend(distribute_duration(annotations, leg_time))
        if len(times) != len(lengths):
            times = lengths
        return duration, distribute_duration(times, duration)
    except (KeyError, TypeError, ValueError, OverflowError):
        raw_duration = route.get("duration")
        if isinstance(raw_duration, (int, float)) and math.isfinite(raw_duration) and raw_duration > 0:
            return raw_duration, distribute_duration(segment_lengths(track.route_distances), raw_duration)
        return None, None


async def fetch_speed_limits(points: list[Coordinate], client: httpx.AsyncClient) -> list[float | None] | None:
    # The public map matcher limits trace sizes. Only use limits from an exact geometry match.
    if len(points) > 1_000:
        return None
    base = os.getenv("GEOSIM_VALHALLA_URL", "https://valhalla1.openstreetmap.de")
    try:
        response = await client.post(
            f"{base.rstrip('/')}/trace_attributes",
            json={
                "shape": [point.model_dump() for point in points], "costing": "auto", "units": "kilometers",
                "shape_match": "edge_walk",
                "filters": {"action": "include", "attributes": ["shape", "shape_attributes.speed_limit"]},
            },
            headers={"User-Agent": USER_AGENT}, timeout=3.0,
        )
        response.raise_for_status()
        match = response.json()
        geometry = decode_polyline(match["shape"], precision=6)
        limits = match["shape_attributes"]["speed_limit"]
        if len(geometry) != len(points) or len(limits) != len(points) - 1:
            return None
        if any(haversine(expected, actual) > 2 for expected, actual in zip(points, geometry, strict=True)):
            return None
        result = [
            number / KPH_PER_MPH if isinstance(number, (int, float)) and 0 < number < 255 else None
            for number in limits
        ]
        return result if any(result) else None
    except (httpx.HTTPError, KeyError, IndexError, TypeError, ValueError, AttributeError):
        return None


def apply_speed_limits(
    seconds: list[float], lengths: list[float], limits: list[float | None],
) -> list[float]:
    minimum = [
        max(0.001, length / (limit * MPS_PER_MPH)) if limit else estimate
        for estimate, length, limit in zip(seconds, lengths, limits, strict=True)
    ]
    # Redistribute only time that can be recovered on other known-limit segments.
    # If the mapped limits require a longer trip, keep the limits and extend the ETA.
    extra = sum(max(0, floor - estimate) for floor, estimate in zip(minimum, seconds, strict=True))
    slack = sum(max(0, estimate - floor) for floor, estimate in zip(minimum, seconds, strict=True))
    recover = min(1, extra / slack) if slack else 0
    return [
        max(floor, estimate - recover * max(0, estimate - floor))
        for estimate, floor in zip(seconds, minimum, strict=True)
    ]


async def plan_route(request: PlanRequest, client: httpx.AsyncClient) -> RoutePlan:
    if request.mode == RouteMode.WALK:
        base = os.getenv("GEOSIM_OSRM_WALK", "https://routing.openstreetmap.de/routed-foot")
    else:
        base = os.getenv("GEOSIM_OSRM_DRIVE", "https://router.project-osrm.org")
    locations = ";".join(f"{point.lon:.7f},{point.lat:.7f}" for point in request.points)
    try:
        response = await client.get(
            f"{base.rstrip('/')}/route/v1/driving/{locations}",
            params={"overview": "full", "geometries": "geojson", "steps": "true", "annotations": "duration"},
            headers={"User-Agent": USER_AGENT},
        )
        response.raise_for_status()
        document = response.json()
        route = document["routes"][0]
        geometry = route["geometry"]
        if document.get("code") != "Ok" or geometry["type"] != "LineString":
            raise ValueError("No route geometry")
        points = [Coordinate(lat=row[1], lon=row[0]) for row in geometry["coordinates"]]
        if not 2 <= len(points) <= 50_000:
            raise ValueError("Invalid point count")
        track = Track(points)
        if track.length <= 0:
            raise ValueError("Invalid route length")
    except (httpx.HTTPError, KeyError, IndexError, TypeError, ValueError):
        return RoutePlan(
            points=request.points,
            distance_m=Track(request.points).length,
            mode=request.mode,
            source="straight-line",
            warning="Road routing was unavailable for these points. The preview uses straight-line segments.",
        )
    duration, seconds = route_timing(route, track)
    limits = await fetch_speed_limits(points, client) if seconds and request.mode == RouteMode.DRIVE else None
    if seconds and limits:
        seconds = apply_speed_limits(seconds, segment_lengths(track.route_distances), limits)
    return RoutePlan(
        points=points, distance_m=track.length, mode=request.mode, source="osrm",
        routing_duration_s=duration, segment_seconds=seconds, speed_limits_mph=limits,
    )


class RoutePace:
    def __init__(self, track: Track, seconds: list[float], limits: list[float | None] | None):
        self.distances = track.route_distances
        self.limits = limits
        self.times = [0.0]
        for duration in seconds:
            self.times.append(self.times[-1] + duration)
        self.duration = self.times[-1]

    def sample(self, time: float, direction: int) -> tuple[float, float, float | None]:
        index = (bisect_right if direction == 1 else bisect_left)(self.times, time) - 1
        index = max(0, min(index, len(self.times) - 2))
        duration = self.times[index + 1] - self.times[index]
        length = self.distances[index + 1] - self.distances[index]
        distance = self.distances[index] + length * (time - self.times[index]) / duration
        limit = self.limits[index] if self.limits else None
        return distance, length / duration / MPS_PER_MPH, limit

    def time_at(self, distance: float, direction: int) -> float:
        index = (bisect_right if direction == 1 else bisect_left)(self.distances, distance) - 1
        index = max(0, min(index, len(self.distances) - 2))
        length = self.distances[index + 1] - self.distances[index]
        if length <= 0:
            return self.times[index] if direction == 1 else self.times[index + 1]
        fraction = (distance - self.distances[index]) / length
        return self.times[index] + fraction * (self.times[index + 1] - self.times[index])


@dataclass(slots=True)
class Playback:
    track: Track
    options: PlaybackOptions
    distance: float = 0
    elapsed: float = 0
    direction: int = 1
    finished: bool = False
    speed: float = 0
    pace: RoutePace | None = None
    pace_time: float = 0
    speed_limit_mph: float | None = None
    default_speed: float = 30

    @property
    def timed(self) -> bool:
        return self.pace is not None and self.options.speed_mph is None

    @property
    def remaining(self) -> float:
        return self.track.length - self.distance if self.direction == 1 else self.distance

    @property
    def eta(self) -> float | None:
        if self.finished:
            return 0
        if self.pace and self.timed:
            return self.pace.duration - self.pace_time if self.direction == 1 else self.pace_time
        return self.remaining / (self.speed * MPS_PER_MPH) if self.speed else None

    def configure(self, options: PlaybackOptions) -> None:
        was_timed = self.timed
        self.options = options
        if self.pace and self.timed:
            if not was_timed:
                self.pace_time = self.pace.time_at(self.distance, self.direction)
            _, self.speed, self.speed_limit_mph = self.pace.sample(self.pace_time, self.direction)
        else:
            self.speed = options.speed_mph or self.default_speed
            self.speed_limit_mph = None

    def _advance_axis(self, value: float, delta: float, length: float) -> float:
        position = value + self.direction * delta
        if self.options.end_behavior == EndBehavior.HOLD:
            self.finished = position >= length if self.direction == 1 else position <= 0
            return min(length, max(0, position))
        if self.options.end_behavior == EndBehavior.LOOP:
            return position % length
        phase = position if self.direction == 1 else 2 * length - position
        phase %= 2 * length
        self.direction = 1 if phase < length else -1
        return phase if self.direction == 1 else 2 * length - phase

    def advance(self, seconds: float) -> None:
        if seconds <= 0 or self.finished:
            return
        self.elapsed += seconds
        if self.pace and self.timed:
            self.pace_time = self._advance_axis(self.pace_time, seconds, self.pace.duration)
            self.distance, self.speed, self.speed_limit_mph = self.pace.sample(self.pace_time, self.direction)
        else:
            speed = self.options.speed_mph or self.default_speed
            if self.options.realistic:
                speed *= (1 + 0.10 * math.sin(self.elapsed * 0.78)) * self.track.slowdown(self.distance)
            self.speed = speed
            self.distance = self._advance_axis(self.distance, speed * MPS_PER_MPH * seconds, self.track.length)
        if self.finished:
            self.speed = 0


async def playback_clock(tick: Callable[[float], Awaitable[None]], interval: float = ROUTE_TICK_SECONDS) -> None:
    """Schedule against a monotonic clock without queueing missed ticks."""
    next_tick = monotonic() + interval
    while True:
        await asyncio.sleep(max(0.0, next_tick - monotonic()))
        await tick(monotonic())
        next_tick += interval
        now = monotonic()
        if next_tick < now:
            next_tick = now + interval
