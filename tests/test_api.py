import threading
import time

import httpx
import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from backend.device_bridge import DeviceLost
from backend.main import create_app
from backend.models import Coordinate
from backend.route_engine import haversine

SFO = {"lat": 37.7749, "lon": -122.4194}
EAST = {"lat": 37.7749, "lon": -122.4174}
TARGET = {"udid": "geosim-mock"}
JSON_HEADERS = {"Content-Type": "application/json"}


@pytest.fixture
def mock_app(tmp_path, monkeypatch):
    monkeypatch.setenv("GEOSIM_MOCK", "1")
    seen = []

    def upstream(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path == "/api/" and "lat" in request.url.params:
            if request.url.params["q"] == "Unavailable":
                return httpx.Response(503)
            building = {
                "properties": {"name": "Ferry Building", "housenumber": "1", "street": "The Embarcadero",
                               "city": "San Francisco", "osm_value": "ferry_terminal"},
                "geometry": {"type": "Point", "coordinates": [-122.4194, 37.7749]},
            }
            return httpx.Response(200, json={"type": "FeatureCollection", "features": [building, building]})
        if request.url.path.endswith("/search"):
            if request.url.params["q"] == "Offline":
                return httpx.Response(503)
            return httpx.Response(200, json=[
                {"display_name": "San Francisco, California", "lat": "37.7749", "lon": "-122.4194"},
            ])
        if "routed-foot" in request.url.path:
            return httpx.Response(200, json={"code": "NoRoute"})
        return httpx.Response(200, json={"code": "Ok", "routes": [{"geometry": {
            "type": "LineString",
            "coordinates": [[-122.4194, 37.7749], [-122.4174, 37.7749]],
        }}]})

    app = create_app(
        preset_file=tmp_path / "data" / "presets.json",
        transport=httpx.MockTransport(upstream), tick_interval=0.025,
    )
    return app, seen


@pytest.fixture
def client(mock_app):
    with TestClient(mock_app[0]) as test_client:
        yield test_client


def post(client, path, data=None):
    response = client.post("/api" + path, json={} if data is None else data)
    assert response.status_code == 200, response.text
    return response.json()


def receive_until(socket, predicate, attempts=35):
    for _ in range(attempts):
        result = socket.receive_json()
        if predicate(result):
            return result
    pytest.fail("WebSocket did not send the expected status")


def test_health_and_frontend(client):
    assert client.get("/api/health").json() == {"status": "ok", "mock": True}
    assert client.get("/api/status").json()["state"] == "connected"
    assert "GeoSim Mac" in client.get("/").text
    for asset in ("styles.css", "app.js", "icon.svg", "vendor/leaflet/leaflet.js", "vendor/leaflet/leaflet.css"):
        assert client.get("/static/" + asset).status_code == 200


def test_devices_connect_mount_and_reveal(client):
    result = client.get("/api/devices").json()
    assert result[0]["version"]
    assert result[0]["udid"] == TARGET["udid"]
    assert result[0]["connection"] == "Mock"
    assert post(client, "/devices/connect", TARGET | {"tunnel": "tunneld"})["tunnel"] == "tunneld"
    assert "Developer Mode" in post(client, "/devices/reveal-developer-mode", TARGET)["message"]
    assert "image" in post(client, "/devices/mount-ddi", TARGET)["message"].lower()
    assert client.post("/api/devices/connect", json={"udid": "other"}).status_code == 404


def test_static_set_pause_drift_resume_and_clear(client, mock_app):
    state = post(client, "/location/set", SFO)
    assert state["position"] == SFO
    assert state["activity"] == "static"
    paused = post(client, "/location/pause", {"paused": True, "drift": True})
    assert paused["state"] == "paused"
    simulation = mock_app[0].state.simulation
    client.portal.call(simulation.tick, time.monotonic() + 5)
    drifted = Coordinate.model_validate(client.get("/api/status").json()["position"])
    assert 1 <= haversine(drifted, Coordinate.model_validate(SFO)) <= 2
    assert post(client, "/location/drift", {"enabled": False})["position"] == SFO
    assert post(client, "/location/pause", {"paused": False})["state"] == "simulating"
    assert post(client, "/location/clear")["position"] is None
    assert simulation.bridge.location is None
    assert client.post("/api/location/set", json={"lat": 91, "lon": 0}).status_code == 422
    assert client.post("/api/location/pause", json={"paused": True}).status_code == 409


def test_route_planning_uses_osrm_and_falls_back_for_walk(client, mock_app):
    route = post(client, "/route/plan", {"points": [SFO, EAST]})
    assert route["source"] == "osrm"
    assert route["distance_m"] > 100
    assert route["points"] == [SFO, EAST]
    request = mock_app[1][0]
    assert request.url.host == "router.project-osrm.org"
    assert request.url.params["overview"] == "full"
    assert request.url.params["geometries"] == "geojson"
    assert request.url.params["steps"] == "true"
    assert "-122.4194000,37.7749000;" in request.url.path
    fallback = post(client, "/route/plan", {"points": [SFO, EAST, SFO], "mode": "walk"})
    assert "routed-foot" in mock_app[1][1].url.path
    assert fallback["source"] == "straight-line"
    assert fallback["warning"]
    assert fallback["points"] == [SFO, EAST, SFO]
    assert client.post("/api/route/plan", json={"points": [SFO]}).status_code == 422


def test_websocket_static_and_live_route_pause_resume_stop(client):
    with client.websocket_connect("/ws/status") as websocket:
        assert websocket.receive_json()["state"] == "connected"
        post(client, "/location/set", SFO)
        assert websocket.receive_json()["position"] == SFO
        route = post(client, "/route/plan", {"points": [SFO, EAST]})
        post(client, "/route/start", {"plan": route, "options": {"speed_mph": 20}})
        moving = receive_until(websocket, lambda s: s["event"] == "coordinate" and s["activity"] == "route" and s["position"] != SFO)
        assert moving["speed_mph"] == 20
        assert moving["heading"] == pytest.approx(90, abs=0.01)
        assert 0 < moving["distance_remaining_m"] < route["distance_m"]
        assert moving["eta_s"] > 0
        paused = post(client, "/location/pause", {"paused": True})
        assert paused["state"] == "paused"
        assert paused["position"]["lon"] >= moving["position"]["lon"]
        time.sleep(0.10)
        assert client.get("/api/status").json()["position"] == paused["position"]
        updated = client.patch("/api/route/options", json={"speed_mph": 75})
        assert updated.status_code == 200
        assert updated.json()["position"] == paused["position"]
        assert post(client, "/location/pause", {"paused": False})["speed_mph"] == 75
        resumed = receive_until(websocket, lambda s: s["state"] == "simulating" and s["speed_mph"] == 75 and s["position"]["lon"] > paused["position"]["lon"])
        assert resumed["distance_remaining_m"] < paused["distance_remaining_m"]
        stopped = post(client, "/route/stop")
        assert stopped["activity"] == "static"
        assert stopped["state"] == "paused"
        assert stopped["position"]["lon"] >= resumed["position"]["lon"]
        assert post(client, "/location/clear")["state"] == "connected"
        receive_until(websocket, lambda s: s["activity"] == "idle" and s["position"] is None)


def test_route_holds_at_destination(client):
    end = SFO | {"lon": -122.419397}
    plan = post(client, "/route/plan", {"points": [SFO, end], "mode": "walk"})
    with client.websocket_connect("/ws/status") as websocket:
        websocket.receive_json()
        post(client, "/route/start", {"plan": plan, "options": {"speed_mph": 75}})
        status = receive_until(websocket, lambda s: s["state"] == "paused")
        assert status["position"] == end
        assert status["speed_mph"] == 0
        assert status["distance_remaining_m"] == 0
        assert "Arrived" in status["message"]
        assert client.post("/api/location/pause", json={"paused": False}).status_code == 409
        coincident = plan | {"points": [SFO, SFO]}
        assert client.post("/api/route/start", json={"plan": coincident}).status_code == 422


def test_disconnect_pauses_and_reconnect_reapplies_anchor(client, mock_app, monkeypatch):
    simulation = mock_app[0].state.simulation
    bridge = simulation.bridge
    fail = threading.Event()
    original = bridge.set_location

    async def write(point):
        if fail.is_set():
            bridge.device = None
            bridge.tunnel = None
            bridge.location = None
            raise DeviceLost("iPhone disconnected. Reconnect to resume.")
        await original(point)

    monkeypatch.setattr(bridge, "set_location", write)
    with client.websocket_connect("/ws/status") as websocket:
        websocket.receive_json()
        plan = post(client, "/route/plan", {"points": [SFO, EAST]})
        post(client, "/route/start", {"plan": plan})
        fail.set()
        lost = receive_until(websocket, lambda s: s["event"] == "device-disconnected")
        assert lost["state"] == "disconnected"
        assert lost["activity"] == "route"
        assert client.post("/api/location/clear", json={}).status_code == 409
        fail.clear()
        connected = post(client, "/devices/connect", TARGET)
        assert connected["state"] == "paused"
        assert connected["position"] == lost["position"]
        resumed = post(client, "/location/pause", {"paused": False})
        assert resumed["state"] == "simulating"


def test_geocoder_results_cache_and_error(client, mock_app):
    first = client.get("/api/geocode", params={"q": "San Francisco"})
    assert first.status_code == 200
    assert first.json()[0]["coordinate"] == SFO
    assert "GeoSimMac" in mock_app[1][0].headers["User-Agent"]
    second = client.get("/api/geocode", params={"q": "san  francisco"})
    assert second.json() == first.json()
    assert len(mock_app[1]) == 1
    assert client.get("/api/geocode?q=Offline").status_code == 503
    assert client.get("/api/geocode?q=A").status_code == 422


def test_presets_create_rename_delete_and_persist(client, mock_app):
    assert client.get("/api/presets").json() == []
    location = {"name": " Bay Area ", "kind": "location", "coordinate": SFO}
    route = {"name": "Commute", "kind": "route", "route": {"points": [SFO, EAST], "mode": "walk"}}
    created = client.post("/api/presets", json=location)
    assert created.status_code == 201
    place = created.json()
    assert place["name"] == "Bay Area"
    created = client.post("/api/presets", json=route)
    assert created.status_code == 201
    trip = created.json()
    assert client.get("/api/presets").json() == [place, trip]
    updated = client.patch(f"/api/presets/{place['id']}", json={"name": "Office"})
    assert updated.status_code == 200
    with TestClient(mock_app[0]) as restarted:
        assert restarted.get("/api/presets").json() == [updated.json(), trip]
    assert client.delete(f"/api/presets/{place['id']}", headers=JSON_HEADERS).status_code == 204
    assert client.delete(f"/api/presets/{place['id']}", headers=JSON_HEADERS).status_code == 404
    assert client.get("/api/presets").json() == [trip]
    assert client.post("/api/presets", json={"name": "Missing", "kind": "location"}).status_code == 422


def test_local_origin_and_content_type_enforced(client):
    assert client.get("/api/status", headers={"Host": "example.org"}).status_code == 400
    assert client.post("/api/location/set", json=SFO, headers={"Origin": "https://example.org"}).status_code == 403
    assert client.post("/api/location/clear", data={"test": "1"}).status_code == 415
    assert client.post("/api/location/set", json=SFO, headers={"Origin": "http://testserver"}).status_code == 200
    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect("/ws/status", headers={"Origin": "https://example.org"}):
            pass


def test_live_place_suggestions_map_bias_addresses_and_rate_cache(client, mock_app):
    params = {"q": "Ferry Buil", "lat": SFO["lat"], "lon": SFO["lon"]}
    response = client.get("/api/geocode/suggest", params=params)
    assert response.status_code == 200
    assert response.json() == [{
        "coordinate": SFO, "title": "Ferry Building", "subtitle": "1 The Embarcadero, San Francisco",
        "label": "Ferry Building, 1 The Embarcadero, San Francisco", "kind": "ferry_terminal",
    }]
    request = mock_app[1][0]
    assert request.url.params["lat"] == str(SFO["lat"])
    assert request.url.params["lon"] == str(SFO["lon"])
    assert request.url.host == "photon.komoot.io"
    assert client.get("/api/geocode/suggest", params=params | {"q": "ferry buil"}).json() == response.json()
    assert len(mock_app[1]) == 1
    assert client.get("/api/geocode/suggest", params=params | {"q": "Unavailable"}).status_code == 503
    assert client.get("/api/geocode/suggest", params=params | {"lat": 91}).status_code == 422


def test_static_pin_preserved_when_reconnecting_with_different_tunnel(client, mock_app, monkeypatch):
    bridge = mock_app[0].state.simulation.bridge
    original = bridge.connect

    async def replaced_session(target):
        bridge.location = None
        return await original(target)

    monkeypatch.setattr(bridge, "connect", replaced_session)
    post(client, "/location/set", SFO)
    state = post(client, "/devices/connect", TARGET | {"tunnel": "tunneld"})
    assert state["state"] == "simulating"
    assert state["position"] == SFO
    assert bridge.location == Coordinate.model_validate(SFO)


def test_timed_drive_uses_exact_map_matched_limits_and_counts_down(tmp_path):
    from backend.main import create_app

    path = [{"lat": 0.0, "lon": 0.0}, {"lat": 0.0, "lon": 0.001}, {"lat": 0.0, "lon": 0.002}]

    def routing(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/trace_attributes":
            return httpx.Response(200, json={
                "shape": "???o}@?o}@", "shape_attributes": {"speed_limit": [36, 65]},
            })
        assert request.url.params["annotations"] == "duration"
        return httpx.Response(200, json={"code": "Ok", "routes": [{
            "duration": 32, "geometry": {"type": "LineString", "coordinates": [[p["lon"], p["lat"]] for p in path]},
            "legs": [{"duration": 32, "annotation": {"duration": [4, 16]}, "steps": [
                {"duration": 10, "geometry": {"coordinates": [[0, 0], [0.001, 0]]}},
                {"duration": 22, "geometry": {"coordinates": [[0.001, 0], [0.002, 0]]}},
            ]}],
        }]})

    with TestClient(create_app(mock=True, preset_file=tmp_path / "presets.json",
                               transport=httpx.MockTransport(routing), tick_interval=0.025)) as client:
        plan = post(client, "/route/plan", {"points": [path[0], path[-1]]})
        assert plan["routing_duration_s"] == 32
        assert plan["speed_limits_mph"] == pytest.approx([36 / 1.609344, 65 / 1.609344])
        assert sum(plan["segment_seconds"]) == pytest.approx(32)
        start = post(client, "/route/start", {"plan": plan})
        assert start["eta_s"] == pytest.approx(32)
        assert start["speed_mph"] == pytest.approx(36 / 1.609344)
        with client.websocket_connect("/ws/status") as ws:
            tick = receive_until(ws, lambda s: s["event"] == "coordinate")
            assert 0 < tick["eta_s"] < 32
            assert tick["speed_mph"] <= tick["speed_limit_mph"] + 1e-8
        paused = post(client, "/location/pause", {"paused": True})
        time.sleep(0.08)
        assert client.get("/api/status").json()["eta_s"] == paused["eta_s"]


def test_enable_wifi_endpoint_in_mock_mode(client):
    result = post(client, "/devices/enable-wifi", TARGET | {"connection": "Mock"})
    assert result["message"] == "Wi-Fi setup is simulated in Mock Mode."


def test_default_route_stream_sends_multiple_updates_per_second(tmp_path):
    app = create_app(mock=True, preset_file=tmp_path / "presets.json")
    with TestClient(app) as client, client.websocket_connect("/ws/status") as socket:
        assert socket.receive_json()["event"] == "status"
        plan = {"points": [SFO, EAST], "distance_m": 175, "mode": "drive", "source": "straight-line"}
        started = time.monotonic()
        post(client, "/route/start", {"plan": plan})
        positions = []
        while len(positions) < 3:
            event = socket.receive_json()
            if event["event"] == "coordinate":
                positions.append(event["position"]["lon"])
        assert positions == sorted(set(positions))
        assert time.monotonic() - started < 1.5
