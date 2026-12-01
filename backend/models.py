"""Typed request, response and event contracts for GeoSim Mac."""

from enum import StrEnum
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator


class Schema(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)


class Coordinate(Schema):
    lat: float = Field(ge=-90, le=90)
    lon: float = Field(ge=-180, le=180)


class TunnelMode(StrEnum):
    AUTO = "auto"
    TUNNELD = "tunneld"


class Device(Schema):
    udid: str
    name: str
    version: str | None = None
    connection: Literal["USB", "Wi-Fi", "Mock"]
    developer_mode: bool | None = None


class DeviceTarget(Schema):
    udid: str = Field(min_length=1, max_length=128)
    connection: Literal["USB", "Wi-Fi", "Mock"] | None = None


class ConnectRequest(DeviceTarget):
    tunnel: TunnelMode = TunnelMode.AUTO


class RouteMode(StrEnum):
    DRIVE = "drive"
    WALK = "walk"


class EndBehavior(StrEnum):
    HOLD = "hold"
    LOOP = "loop"
    PING_PONG = "ping-pong"


class PlanRequest(Schema):
    points: list[Coordinate] = Field(min_length=2, max_length=12)
    mode: RouteMode = RouteMode.DRIVE


class RoutePlan(Schema):
    points: list[Coordinate] = Field(min_length=2, max_length=50_000)
    distance_m: float = Field(ge=0)
    mode: RouteMode
    source: Literal["osrm", "straight-line"]
    warning: str | None = None
    routing_duration_s: float | None = Field(default=None, gt=0)
    segment_seconds: list[Annotated[float, Field(gt=0)]] | None = Field(default=None, max_length=49_999)
    speed_limits_mph: list[Annotated[float, Field(gt=0)] | None] | None = Field(default=None, max_length=49_999)

    @model_validator(mode="after")
    def validate_profile(self) -> "RoutePlan":
        for values in (self.segment_seconds, self.speed_limits_mph):
            if values is not None and len(values) != len(self.points) - 1:
                raise ValueError("Route timing and speed limits must align with the route geometry")
        return self


Speed = Annotated[float, Field(ge=3, le=75)]
Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=96)]


class PlaybackOptions(Schema):
    speed_mph: Speed | None = None
    realistic: bool = False
    end_behavior: EndBehavior = EndBehavior.HOLD


class StartRequest(Schema):
    plan: RoutePlan
    options: PlaybackOptions = Field(default_factory=PlaybackOptions)


class PauseRequest(Schema):
    paused: bool
    drift: bool | None = None


class DriftRequest(Schema):
    enabled: bool


class PresetInput(Schema):
    name: Name
    kind: Literal["location", "route"]
    coordinate: Coordinate | None = None
    route: PlanRequest | None = None

    @model_validator(mode="after")
    def validate_payload(self) -> "PresetInput":
        if self.kind == "location" and (self.coordinate is None or self.route is not None):
            raise ValueError("A location preset requires a coordinate")
        if self.kind == "route" and (self.route is None or self.coordinate is not None):
            raise ValueError("A route preset requires route points")
        return self


class Preset(PresetInput):
    id: UUID


class PresetStore(Schema):
    presets: list[Preset] = Field(default_factory=list)


class RenameRequest(Schema):
    name: Name


class SearchResult(Schema):
    label: str
    coordinate: Coordinate
    title: str | None = None
    subtitle: str | None = None
    kind: str | None = None


class Message(Schema):
    message: str


class Health(Schema):
    status: Literal["ok"] = "ok"
    mock: bool


class Status(Schema):
    event: Literal["status", "coordinate", "device-disconnected"] = "status"
    state: Literal["disconnected", "connected", "simulating", "paused"]
    mock: bool
    device: Device | None = None
    tunnel: TunnelMode | None = None
    activity: Literal["idle", "static", "route"] = "idle"
    position: Coordinate | None = None
    speed_mph: float = 0
    speed_limit_mph: float | None = None
    heading: float | None = None
    distance_remaining_m: float | None = None
    eta_s: float | None = None
    drift: bool = False
    message: str | None = None
