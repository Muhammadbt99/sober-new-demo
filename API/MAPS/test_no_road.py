"""Audit A-11 (report H-2): "no road joins these points" must not take routing down.

Three trips with no road between the points (the open Gulf, the Atlantic, Fiji
across the antimeridian) used to count as provider failures. That opened every
provider's circuit breaker for five minutes, so every route for everyone failed
with a 502. A "no road" answer is about the trip, not the provider's health: it
now gives that request a 422 in plain words and leaves the breakers alone. Real
failures (timeouts, 5xx, rate limits, junk) still count and still open them.

The providers are faked at the HTTP layer with the exact answers the live
services gave for the Gulf, Atlantic and Fiji trips on 2026-12-04, so the
classification in the real fetchers is what is tested.
"""

import json
import os
import sys

import pytest
import requests

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import app as app_module  # noqa: E402
import routing  # noqa: E402
from route_engine import NO_ROAD_MESSAGE, NoRoadError as PlanNoRoadError, plan_routes  # noqa: E402


GULF = "/safe_route?olat=25.6&olon=54.6&dlat=25.0805&dlon=55.1403&hour=18&day=4"
NEWARK_TSQ = "/safe_route?olat=40.7357&olon=-74.1724&dlat=40.758&dlon=-73.9855&hour=18&day=4"


class FakeResponse:
    def __init__(self, status, body):
        self.status_code = status
        self._body = body
        self.text = body if isinstance(body, str) else json.dumps(body)

    def json(self):
        if isinstance(self._body, str):
            return json.loads(self._body)  # raises ValueError for plain text, like requests
        return self._body


# What the live services answered for the open-Gulf trip.
OSRM_NO_ROUTE = FakeResponse(400, {"message": "Impossible route between points", "code": "NoRoute"})
VALHALLA_NO_PATH = FakeResponse(
    400, {"error_code": 442, "error": "No path could be found for input", "status_code": 400}
)
# ... the Atlantic trip (a point in open ocean).
VALHALLA_NO_EDGES = FakeResponse(
    400, {"error_code": 171, "error": "No suitable edges near location", "status_code": 400}
)
BROUTER_NO_TRACK = FakeResponse(400, "no track found at pass=0\n")
BROUTER_NO_TILE = FakeResponse(400, "datafile W60_N35.rd5 not found\n")
# ... and a real failure seen during the Fiji probe: BRouter's rate limit.
BROUTER_RATE_LIMIT = FakeResponse(403, "Please, retry later!")

OSRM_OK = FakeResponse(
    200,
    {
        "code": "Ok",
        "routes": [
            {
                "geometry": {
                    "type": "LineString",
                    "coordinates": [[-74.1724, 40.7357], [-74.08, 40.745], [-73.9855, 40.758]],
                },
                "distance": 19000.0,
                "duration": 1500.0,
                "legs": [],
            }
        ],
    },
)
def _encode6(points):
    """Encode [[lon, lat], ...] as a precision-6 polyline (Valhalla's shape)."""
    out, last_lat, last_lon = [], 0, 0
    for lon, lat in points:
        ilat, ilon = int(round(lat * 1e6)), int(round(lon * 1e6))
        for delta in (ilat - last_lat, ilon - last_lon):
            value = ~(delta << 1) if delta < 0 else delta << 1
            while value >= 0x20:
                out.append(chr((0x20 | (value & 0x1F)) + 63))
                value >>= 5
            out.append(chr(value + 63))
        last_lat, last_lon = ilat, ilon
    return "".join(out)


VALHALLA_OK = FakeResponse(
    200,
    {
        "trip": {
            "legs": [
                {
                    "shape": _encode6([[-74.1724, 40.7357], [-74.08, 40.745], [-73.9855, 40.758]]),
                    "summary": {"length": 19.0, "time": 1500.0},
                }
            ],
            "summary": {"length": 19.0, "time": 1500.0},
        }
    },
)


class FakeSession:
    """Answers by provider. A value may be a response or an exception to raise."""

    def __init__(self, answers):
        self.answers = answers
        self.calls = []

    def _answer(self, key):
        self.calls.append(key)
        answer = self.answers[key]
        if isinstance(answer, BaseException):
            raise answer
        return answer

    def get(self, url, params=None, timeout=None, **_):
        if url.startswith(routing.DEFAULT_OSRM_BASE_URL):
            return self._answer("osrm-public")
        if url.startswith(routing.FOSSGIS_OSRM_BASE_URL):
            return self._answer("osrm-fossgis")
        if url.startswith(routing.BROUTER_URL):
            return self._answer("brouter")
        raise AssertionError(f"unexpected GET {url}")

    def post(self, url, json=None, headers=None, timeout=None, **_):
        if url == routing.VALHALLA_URL:
            return self._answer("valhalla-fossgis")
        raise AssertionError(f"unexpected POST {url}")


NO_ROAD_EVERYWHERE = {
    "osrm-public": OSRM_NO_ROUTE,
    "osrm-fossgis": OSRM_NO_ROUTE,
    "valhalla-fossgis": VALHALLA_NO_PATH,
    "brouter": BROUTER_NO_TRACK,
}
ALL_FINE = {
    "osrm-public": OSRM_OK,
    "osrm-fossgis": OSRM_OK,
    "valhalla-fossgis": VALHALLA_OK,
    "brouter": BROUTER_NO_TRACK,
}


@pytest.fixture(autouse=True)
def clean_routing(monkeypatch):
    """Keyless chain only, default breaker settings, and no state leaking either way."""
    for name in (
        "OSRM_BASE_URL",
        "GRAPHHOPPER_API_KEY",
        "ORS_API_KEY",
        "ROUTING_FAILURE_THRESHOLD",
        "ROUTING_COOLDOWN_S",
        "ROUTING_TIMEOUT_S",
        "ROUTING_TOTAL_DEADLINE_S",
    ):
        monkeypatch.delenv(name, raising=False)
    with routing._BREAKER_LOCK:
        routing._BREAKER_STATE.clear()
    yield
    with routing._BREAKER_LOCK:
        routing._BREAKER_STATE.clear()


def use(monkeypatch, answers):
    session = FakeSession(answers)
    monkeypatch.setattr(routing, "_session", lambda: session)
    return session


def circuits():
    return {item["id"]: item["circuit"] for item in routing.describe_providers() if item["enabled"]}


# ---------------------------------------------------------------------------
# Classification in the real fetchers
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "answers, provider",
    [
        ({"osrm-public": OSRM_NO_ROUTE}, "osrm-public"),
        ({"osrm-public": FakeResponse(400, {"code": "NoSegment", "message": "x"})}, "osrm-public"),
        ({"valhalla-fossgis": VALHALLA_NO_PATH}, "valhalla-fossgis"),
        ({"valhalla-fossgis": VALHALLA_NO_EDGES}, "valhalla-fossgis"),
        ({"brouter": BROUTER_NO_TRACK}, "brouter"),
        ({"brouter": BROUTER_NO_TILE}, "brouter"),
    ],
)
def test_live_no_road_answers_are_no_road(monkeypatch, answers, provider):
    use(monkeypatch, answers)
    fetch = {item.id: item.fetch for item in routing._provider_chain()}[provider]
    with pytest.raises(routing.NoRoadError):
        fetch((25.6, 54.6), (25.0805, 55.1403), 5.0)


@pytest.mark.parametrize(
    "answers, provider",
    [
        ({"brouter": BROUTER_RATE_LIMIT}, "brouter"),
        ({"osrm-public": FakeResponse(502, "<html>Bad gateway</html>")}, "osrm-public"),
        ({"osrm-public": FakeResponse(400, {"code": "InvalidQuery"})}, "osrm-public"),
        ({"osrm-public": FakeResponse(200, "not json")}, "osrm-public"),
        ({"osrm-public": FakeResponse(200, {"code": "Ok", "routes": "junk"})}, "osrm-public"),
        ({"valhalla-fossgis": FakeResponse(400, {"error_code": 154, "error": "too far"})}, "valhalla-fossgis"),
        ({"valhalla-fossgis": FakeResponse(500, {"error": "boom"})}, "valhalla-fossgis"),
        ({"brouter": FakeResponse(500, "operation killed by thread-priority-watchdog")}, "brouter"),
    ],
)
def test_real_failures_are_not_no_road(monkeypatch, answers, provider):
    use(monkeypatch, answers)
    fetch = {item.id: item.fetch for item in routing._provider_chain()}[provider]
    with pytest.raises(routing.RoutingError) as caught:
        fetch((40.7357, -74.1724), (40.758, -73.9855), 5.0)
    assert not isinstance(caught.value, routing.NoRoadError)


# ---------------------------------------------------------------------------
# The chain and its circuit breakers
# ---------------------------------------------------------------------------


def test_sea_trips_do_not_open_any_circuit_and_normal_trips_still_route(monkeypatch):
    use(monkeypatch, NO_ROAD_EVERYWHERE)
    for _ in range(5):  # more than the threshold of 3
        routes, source = routing.get_routes(25.6, 54.6, 25.0805, 55.1403)
        assert routes == []
        assert source == routing.NO_ROAD
    attempts = routing.last_attempts()
    assert [a["provider"] for a in attempts] == ["osrm-public", "osrm-fossgis", "valhalla-fossgis", "brouter"]
    assert all(a["error"].startswith("no road:") for a in attempts)
    assert set(circuits().values()) == {"closed"}
    assert all(state.failures == 0 for state in routing._BREAKER_STATE.values())

    # The next ordinary trip is routed, by the first provider, at once.
    use(monkeypatch, ALL_FINE)
    routes, source = routing.get_routes(40.7357, -74.1724, 40.758, -73.9855)
    assert source == "osrm-public"
    assert len(routes) == 1


def test_three_real_failures_still_open_the_circuit(monkeypatch):
    use(
        monkeypatch,
        {
            "osrm-public": requests.ConnectTimeout("connect timed out"),
            "osrm-fossgis": FakeResponse(503, "Service Unavailable"),
            "valhalla-fossgis": requests.ConnectionError("connection refused"),
            "brouter": BROUTER_RATE_LIMIT,
        },
    )
    for _ in range(3):
        routes, source = routing.get_routes(40.7357, -74.1724, 40.758, -73.9855)
        assert (routes, source) == ([], "none")
    assert all(value.startswith("open") for value in circuits().values())

    # While open, a call is refused at once without asking anyone.
    session = use(monkeypatch, ALL_FINE)
    routes, source = routing.get_routes(40.7357, -74.1724, 40.758, -73.9855)
    assert (routes, source) == ([], "none")
    assert session.calls == []
    assert all(a["error"].startswith("skipped: circuit open") for a in routing.last_attempts())


def test_no_road_answers_do_not_reset_a_real_failure_count(monkeypatch):
    """A "no road" answer neither counts against a provider nor clears its record."""
    use(monkeypatch, {**NO_ROAD_EVERYWHERE, "osrm-public": requests.ReadTimeout("read timed out")})
    for _ in range(2):
        routing.get_routes(25.6, 54.6, 25.0805, 55.1403)
    assert routing._BREAKER_STATE["osrm-public"].failures == 2
    assert "osrm-fossgis" not in routing._BREAKER_STATE or routing._BREAKER_STATE["osrm-fossgis"].failures == 0

    use(monkeypatch, NO_ROAD_EVERYWHERE)
    routing.get_routes(25.6, 54.6, 25.0805, 55.1403)
    assert routing._BREAKER_STATE["osrm-public"].failures == 2


def test_one_router_without_the_road_falls_through_to_one_with_it(monkeypatch):
    use(monkeypatch, {**ALL_FINE, "osrm-public": OSRM_NO_ROUTE, "osrm-fossgis": OSRM_NO_ROUTE})
    routes, source = routing.get_routes(40.7357, -74.1724, 40.758, -73.9855)
    assert source == "valhalla-fossgis"
    assert len(routes) == 1
    assert set(circuits().values()) == {"closed"}


def test_no_road_beside_failures_is_still_no_road(monkeypatch):
    use(
        monkeypatch,
        {
            "osrm-public": OSRM_NO_ROUTE,
            "osrm-fossgis": requests.ReadTimeout("read timed out"),
            "valhalla-fossgis": VALHALLA_NO_EDGES,
            "brouter": BROUTER_RATE_LIMIT,
        },
    )
    routes, source = routing.get_routes(38.0, -60.0, 40.758, -73.9855)
    assert (routes, source) == ([], routing.NO_ROAD)
    assert routing._BREAKER_STATE["osrm-fossgis"].failures == 1
    assert routing._BREAKER_STATE["brouter"].failures == 1
    assert "osrm-public" not in routing._BREAKER_STATE


def test_an_empty_answer_is_no_road_not_a_failure(monkeypatch):
    chain = [routing._Provider("fake", True, "test", lambda o, d, b: [])]
    monkeypatch.setattr(routing, "_provider_chain", lambda: chain)
    for _ in range(4):
        assert routing.get_routes(25.6, 54.6, 25.0805, 55.1403) == ([], routing.NO_ROAD)
    assert "fake" not in routing._BREAKER_STATE


# ---------------------------------------------------------------------------
# The planner and the endpoint
# ---------------------------------------------------------------------------


def test_planner_raises_a_422_for_no_road_and_keeps_the_502_for_an_outage():
    def unused(*_):
        raise AssertionError("nothing to score")

    with pytest.raises(PlanNoRoadError) as caught:
        plan_routes(lambda *a: ([], routing.NO_ROAD), (25.6, 54.6), (25.0805, 55.1403), unused, unused)
    assert caught.value.status == 422
    assert str(caught.value) == NO_ROAD_MESSAGE

    with pytest.raises(Exception) as outage:
        plan_routes(lambda *a: ([], "none"), (25.6, 54.6), (25.0805, 55.1403), unused, unused)
    assert outage.value.status == 502
    assert str(outage.value) == "Routing provider returned no routes"


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("SOBER_VIA_ALTERNATIVES", "0")
    monkeypatch.setattr(app_module, "get_cached_route", lambda key: None)
    monkeypatch.setattr(app_module, "cache_route", lambda *a, **k: None)
    monkeypatch.setattr(app_module.traffic, "route_options", lambda *a, **k: [])
    app_module.app.config["TESTING"] = True
    with app_module.app.test_client() as test_client:
        yield test_client


def test_endpoint_sea_trip_is_a_plain_422_and_the_api_stays_up(client, monkeypatch):
    assert app_module.get_routes is app_module._STOCK_GET_ROUTES  # the real chain
    use(monkeypatch, NO_ROAD_EVERYWHERE)
    for path in (GULF, GULF, GULF + "&date=2026-12-10", GULF):
        response = client.get(path)
        assert response.status_code == 422, response.get_json()
        body = response.get_json()
        assert body["error"] == (
            "No road connects these two points. Check that both are on land and reachable by car."
        )
        assert body["schema_version"] == "1.0.0"
    assert set(circuits().values()) == {"closed"}

    use(monkeypatch, ALL_FINE)
    response = client.get(NEWARK_TSQ)
    assert response.status_code == 200, response.get_json()
    body = response.get_json()
    assert body["routing_source"] == "osrm-public"
    assert body["routes"]


def test_endpoint_outage_is_still_a_502(client, monkeypatch):
    use(
        monkeypatch,
        {
            "osrm-public": requests.ConnectionError("down"),
            "osrm-fossgis": requests.ConnectionError("down"),
            "valhalla-fossgis": requests.ConnectionError("down"),
            "brouter": requests.ConnectionError("down"),
        },
    )
    response = client.get(NEWARK_TSQ)
    assert response.status_code == 502
    assert response.get_json()["error"] == "Routing provider returned no routes"
