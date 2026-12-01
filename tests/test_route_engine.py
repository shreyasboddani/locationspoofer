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


def test_route_pace_follows_segment_and_turn_times():
    from backend.route_engine import RoutePace

    start, corner, end = point(0, 0), point(0, 0.001), point(0.001, 0.001)
    track = Track([start, corner, corner, end])
    pace = RoutePace(track, [20, 5, 10], [20, None, 30])
    playback = Playback(track, PlaybackOptions(), pace=pace)
    playback.configure(playback.options)
    assert playback.eta == 35
    playback.advance(10)
    assert track.sample(playback.distance)[0].lon == pytest.approx(0.0005)
    assert playback.speed_limit_mph == 20
    playback.advance(12)
    assert track.sample(playback.distance)[0] == corner
    assert playback.speed == 0
    assert playback.eta == pytest.approx(13)
    playback.advance(13)
    assert playback.finished
    assert track.sample(playback.distance)[0] == end
    assert playback.eta == 0


def test_switching_to_manual_and_back_does_not_jump():
    from backend.route_engine import RoutePace

    track = Track([point(0, 0), point(0, 0.004)])
    playback = Playback(track, PlaybackOptions(), pace=RoutePace(track, [30], None))
    playback.advance(5)
    before = playback.distance
    playback.configure(PlaybackOptions(speed_mph=5))
    assert playback.distance == before
    playback.advance(2)
    assert playback.distance == pytest.approx(before + 10 * MPS_PER_MPH)
    before = playback.distance
    playback.configure(PlaybackOptions())
    assert playback.distance == before
    assert playback.eta == pytest.approx(30 * (1 - before / track.length))
    playback.advance(1)
    assert playback.distance == pytest.approx(before + track.length / 30)


def test_speed_limit_adjustment_preserves_eta_when_possible():
    from backend.route_engine import apply_speed_limits

    schedule = apply_speed_limits([10, 22], [112, 112], [20, 30])
    assert sum(schedule) == pytest.approx(32)
    assert schedule[0] == pytest.approx(112 / (20 * MPS_PER_MPH))
    assert schedule[1] >= 112 / (30 * MPS_PER_MPH)
    constrained = apply_speed_limits([5, 22], [112, 112], [10, None])
    assert constrained == pytest.approx([112 / (10 * MPS_PER_MPH), 22])
