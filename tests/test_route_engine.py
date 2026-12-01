import math

import pytest

from backend.models import Coordinate, EndBehavior, PlaybackOptions
from backend.route_engine import (
    EARTH_M, MPS_PER_MPH, Playback, Track, decode_polyline, haversine, heading, offset,
)


def point(lat: float, lon: float) -> Coordinate:
    return Coordinate(lat=lat, lon=lon)


def test_haversine_and_interpolation_with_duplicate_points():
    start, end = point(0, 0), point(0, 1)
    track = Track([start, start, end])
    assert track.length == pytest.approx(math.pi * EARTH_M / 180)
    assert track.sample(0)[0] == start
    middle, bearing = track.sample(track.length / 2)
    assert middle.lat == pytest.approx(0)
    assert middle.lon == pytest.approx(0.5)
    assert bearing == pytest.approx(90)
    assert track.sample(track.length)[0] == end
    assert track.sample(0, -1)[1] == pytest.approx(270)


def test_interpolation_uses_shortest_path_across_antimeridian():
    start, end = point(40, 179), point(40, -179)
    distance = haversine(start, end)
    middle, direction = Track([start, end]).sample(distance / 2)
    assert abs(middle.lon) == pytest.approx(180)
    assert middle.lat > 40
    assert haversine(start, middle) == pytest.approx(distance / 2)
    assert haversine(middle, end) == pytest.approx(distance / 2)
    assert direction == pytest.approx(90)
    assert distance < 200_000


def test_polyline_decode_and_reject_truncated_input():
    assert decode_polyline("_p~iF~ps|U_ulLnnqC_mqNvxq`@") == [
        point(38.5, -120.2), point(40.7, -120.95), point(43.252, -126.453),
    ]
    with pytest.raises(ValueError):
        decode_polyline("_p~iF~ps|U_")


def test_live_speed_change_and_hold():
    track = Track([point(0, 0), point(0, 0.001)])
    playback = Playback(track, PlaybackOptions(speed_mph=30))
    playback.advance(1)
    assert playback.distance == pytest.approx(30 * MPS_PER_MPH)
    playback.options = PlaybackOptions(speed_mph=75)
    playback.advance(2)
    assert playback.distance == pytest.approx((30 + 2 * 75) * MPS_PER_MPH)
    playback.advance(10)
    assert playback.distance == track.length
    assert playback.finished
    assert playback.speed == 0
    assert playback.remaining == 0
    assert track.sample(playback.distance)[0] == track.points[-1]
    playback.advance(10)
    assert playback.distance == track.length


def test_realistic_motion_slows_at_sharp_turn():
    track = Track([point(0, 0), point(0, 0.001), point(0.001, 0.001)])
    turn = track.distances[1]
    assert track.slowdown(0) == 1
    assert track.slowdown(turn) == pytest.approx(0.5)
    options = PlaybackOptions(speed_mph=50, realistic=True)
    approach = Playback(track, options)
    cornering = Playback(track, options, distance=turn)
    approach.advance(1)
    cornering.advance(1)
    assert 45 <= approach.speed <= 55
    assert cornering.speed == pytest.approx(approach.speed / 2)
    assert heading(track.points[0], track.points[1]) == pytest.approx(90)


def test_loop_and_ping_pong_preserve_overshoot():
    track = Track([point(0, 0), point(0, 0.001)])
    loop = Playback(track, PlaybackOptions(end_behavior=EndBehavior.LOOP))
    ping = Playback(track, PlaybackOptions(end_behavior=EndBehavior.PING_PONG))
    seconds = track.length / (30 * MPS_PER_MPH)
    loop.advance(2.25 * seconds)
    assert loop.distance == pytest.approx(track.length / 4)
    ping.advance(1.25 * seconds)
    assert ping.direction == -1
    assert ping.distance == pytest.approx(track.length * 0.75)
    assert ping.remaining == pytest.approx(track.length * 0.75)
    ping.advance(seconds)
    assert ping.direction == 1
    assert ping.distance == pytest.approx(track.length / 4)


def test_meter_offsets_at_high_latitude_wrap_correctly():
    start = point(80, 179.99999)
    shifted = offset(start, 2, 85)
    assert haversine(start, shifted) == pytest.approx(2, abs=1e-7)
    assert shifted.lon < 0
