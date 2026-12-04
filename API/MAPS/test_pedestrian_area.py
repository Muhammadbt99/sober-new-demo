"""A pedestrian area is not a road (audit H-3: A-17, B-20).

Searching "Kaaba" landed on the Tawaf, an OpenStreetMap footway, and the card
gave it a road-risk score (HIGH 55.5 at 03:00) with reasons about late-night
fatigue and Saudi road deaths. A point is a pedestrian area when the nearest
road a car can use is far away (``providers.PEDESTRIAN_CAR_ROAD_M``) and a
walkway is clearly nearer. It gets no score and no risk band. A footpath beside
a street, a square on a street, and empty land keep their usual answer.
"""
from __future__ import annotations

import pytest

import app as app_module
import providers
from app import app
from route_engine import mark_compared, score_geometry, tag_routes

KAABA = (21.4225, 39.8262)          # the Tawaf: footway, 229 m from a car road, 7 m from a walkway
TRAFALGAR = (51.508, -0.1281)       # a pedestrian square, 52 m from a car road
DESERT = (20.0, 50.0)               # nothing mapped; nearest road 61 km away for car and foot alike
RIYADH_ROAD = (24.7136, 46.6753)    # Al Urubah Road, primary
DOWNTOWN_DUBAI = (25.1972, 55.2744)  # global model region
TIMES_SQUARE = (40.7580, -73.9855)  # NYC crash model area

# (car road m, walkway m) as OSRM's nearest service measured them on 2026-12-04.
MEASURED = {
    KAABA: (228.8, 6.9),
    TRAFALGAR: (52.2, 0.2),
    DESERT: (61653.3, 61653.3),
    DOWNTOWN_DUBAI: (300.0, 5.0),  # made up: a Dubai walkway far from a road
}
ROADS = {
    KAABA: {"name": "طواف", "class": "footway", "country": "SA"},
    TRAFALGAR: {"name": "Trafalgar Square", "class": "pedestrian", "country": "GB"},
    DESERT: {},
    RIYADH_ROAD: {"name": "طريق العروبة", "class": "primary", "country": "SA"},
    DOWNTOWN_DUBAI: {"name": "Boulevard walk", "class": "footway", "country": "AE"},
    TIMES_SQUARE: {"name": "Broadway", "class": "pedestrian", "country": "US"},
}


def _key(point):
    return (round(point[0], 4), round(point[1], 4))


@pytest.fixture
def world(monkeypatch):
    """Road lookups and OSRM distances from the table above; records every OSRM ask."""
    asked = []
    monkeypatch.setattr(providers, "_road_cache", providers.TTLCache(3600))
    monkeypatch.setattr(providers, "_pedestrian_cache", providers.TTLCache(3600))

    def road_at(lat, lon, fallback=True):
        road = ROADS.get((lat, lon))
        if road is None:
            return None  # a failed lookup: nothing cached
        providers._road_cache.put(_key((lat, lon)), road)
        return road or None

    def nearest_way_m(lat, lon, mode):
        asked.append(((lat, lon), mode))
        measured = MEASURED.get((lat, lon))
        if measured is None:
            return None
        return measured[0] if mode == "car" else measured[1]

    monkeypatch.setattr(providers, "road_at", road_at)
    monkeypatch.setattr(providers, "nearest_way_m", nearest_way_m)
    monkeypatch.setattr(app_module, "get_weather_ex", lambda lat, lon: ((20, 0, 0), "live"))
    monkeypatch.setattr(app_module, "get_bars_ex", lambda lat, lon, radius=1000: (0, "live"))
    return asked


@pytest.fixture
def client():
    app.config["TESTING"] = True
    with app.test_client() as test_client:
        yield test_client


# --------------------------------------------------------------------------
# The rule
# --------------------------------------------------------------------------

def test_the_tawaf_is_a_pedestrian_area(world):
    providers.road_at(*KAABA)
    verdict = providers.pedestrian_area(*KAABA)
    assert verdict == {"car_road_m": 229, "walkway_m": 7, "way": "footway", "name": "طواف"}


def test_a_square_with_a_road_close_by_is_still_about_that_road(world):
    providers.road_at(*TRAFALGAR)
    assert providers.pedestrian_area(*TRAFALGAR) is None


def test_empty_land_is_not_a_pedestrian_area(world):
    """The nearest walkway is the same far road: A-18's desert keeps its own answer."""
    providers.road_at(*DESERT)
    assert providers.pedestrian_area(*DESERT) is None


def test_a_car_road_is_never_checked(world):
    providers.road_at(*RIYADH_ROAD)
    assert providers.pedestrian_area(*RIYADH_ROAD) is None
    assert world == []


def test_a_failed_road_lookup_proves_nothing(world):
    assert providers.pedestrian_area(1.0, 1.0) is None  # nothing cached
    assert world == []


def test_a_failed_distance_lookup_keeps_the_usual_answer_and_is_asked_again(world, monkeypatch):
    providers.road_at(*KAABA)
    monkeypatch.setattr(providers, "nearest_way_m", lambda lat, lon, mode: None)
    assert providers.pedestrian_area(*KAABA) is None
    assert providers._pedestrian_cache.get(_key(KAABA)) is None


@pytest.mark.parametrize("way", ["footway", "pedestrian", "path", "steps", "corridor", "cycleway", "bridleway"])
def test_every_walk_only_way_is_checked(way):
    assert way in providers.WALK_ONLY_CLASSES


@pytest.mark.parametrize("way", ["service", "residential", "living_street", "track", "bus_stop", "primary"])
def test_roads_cars_use_are_not_walk_only(way):
    assert way not in providers.WALK_ONLY_CLASSES


# --------------------------------------------------------------------------
# /risk and friends
# --------------------------------------------------------------------------

def test_risk_at_the_kaaba_is_not_scored(client, world):
    data = client.get(f"/risk?lat={KAABA[0]}&lon={KAABA[1]}&hour=3&day=2").get_json()
    assert data["coverage_reason"] == "pedestrian_area"
    assert data["risk_level"] == "UNKNOWN"
    assert data["risk_score"] == 0
    assert data["percentile"] is None and data["expected_rate"] is None
    assert data["context"] is None
    assert data["pedestrian"]["car_road_m"] == 229
    text = " ".join(data["reasons"]).lower()
    assert "road deaths" not in text and "fatigue" not in text and "late night" not in text
    assert "pedestrian area" in text
    assert data["place"]["name"] == "طواف"
    assert not any("crash surface" in warning for warning in data["warnings"])


def test_risk_on_a_real_road_is_scored_as_before(client, world):
    data = client.get(f"/risk?lat={RIYADH_ROAD[0]}&lon={RIYADH_ROAD[1]}&hour=3&day=2").get_json()
    assert data["coverage"] == "context"
    assert data["coverage_reason"] != "pedestrian_area"
    assert data["risk_level"] in ("LOW", "MEDIUM", "HIGH", "CRITICAL")
    assert data["pedestrian"] is None


def test_risk_on_a_square_beside_a_road_is_scored_as_before(client, world):
    data = client.get(f"/risk?lat={TRAFALGAR[0]}&lon={TRAFALGAR[1]}&hour=23&day=4").get_json()
    assert data["coverage"] == "context"
    assert data["context"]["road_class"] == "pedestrian"


def test_the_nyc_crash_model_area_is_not_checked(client, world):
    data = client.get(f"/risk?lat={TIMES_SQUARE[0]}&lon={TIMES_SQUARE[1]}&hour=18&day=4").get_json()
    assert data["coverage_reason"] != "pedestrian_area"
    assert world == []


@pytest.mark.skipif(
    app_module.GLOBAL_MODEL is None or not app_module.GLOBAL_MODEL.available,
    reason="global model artifacts are not built",
)
def test_a_pedestrian_area_in_the_global_model_region_is_not_scored_either(client, world):
    data = client.get(f"/risk?lat={DOWNTOWN_DUBAI[0]}&lon={DOWNTOWN_DUBAI[1]}&hour=22&day=4").get_json()
    assert data["coverage_reason"] == "pedestrian_area"
    trend = client.get(f"/risk/trend?lat={DOWNTOWN_DUBAI[0]}&lon={DOWNTOWN_DUBAI[1]}&day=4").get_json()
    assert trend["coverage_reason"] == "pedestrian_area"
    assert {entry["risk_level"] for entry in trend["trend"]} == {"UNKNOWN"}


def test_the_hourly_trend_of_a_pedestrian_area_has_no_bands(client, world):
    data = client.get(f"/risk/trend?lat={KAABA[0]}&lon={KAABA[1]}&day=2").get_json()
    assert data["coverage_reason"] == "pedestrian_area"
    assert {entry["risk_level"] for entry in data["trend"]} == {"UNKNOWN"}
    assert {entry["risk_score"] for entry in data["trend"]} == {0}
    # One check for all 24 hours, not one per hour.
    assert len(world) == 2


def test_comparing_with_a_pedestrian_area_compares_nothing(client, world):
    data = client.get(
        f"/risk/compare?lat1={KAABA[0]}&lon1={KAABA[1]}&lat2={RIYADH_ROAD[0]}&lon2={RIYADH_ROAD[1]}&hour=3&day=2"
    ).get_json()
    assert data["location_a"]["coverage_reason"] == "pedestrian_area"
    assert data["safer_location"] == "EQUAL"
    assert "pedestrian area" in data["recommendation"]


def test_bulk_scoring_never_checks_for_pedestrian_areas(world):
    providers.road_at(*KAABA)
    result = app_module.score_point(*KAABA, 3, 2, weather=(20, 0, 0), bars=0, lookup_road=False)
    assert result["coverage_reason"] != "pedestrian_area"
    assert world == []


# --------------------------------------------------------------------------
# Routes: the walk at the end, and the C-1 comparison rule
# --------------------------------------------------------------------------

AZIZIYAH = (21.41, 39.89)
KAABA_AREA = {KAABA: {"car_road_m": 229, "walkway_m": 7, "way": "footway", "name": "طواف"}}
# OSRM stops on a service road ~227 m east of the Kaaba.
OSRM_END = (21.421186, 39.827885)
# TomTom draws on along the Haram's walkways to 4 m from the Kaaba (its real tail, 2026-12-04).
TOMTOM_TAIL = [
    (21.42219, 39.83913), (21.42083, 39.83067), (21.4205, 39.82831), (21.42035, 39.82685),
    (21.42053, 39.82673), (21.42087, 39.82652), (21.42122, 39.82636), (21.42162, 39.82597),
    (21.42217, 39.82607), (21.42232, 39.82649), (21.42249, 39.82624),
]


def test_the_trip_ends_are_checked_while_the_routers_work(world):
    areas = app_module.trip_walk_areas(AZIZIYAH, KAABA)()
    assert set(areas) == {KAABA}
    assert app_module.trip_walk_areas(AZIZIYAH, RIYADH_ROAD)() == {}


def test_a_check_still_running_at_the_deadline_marks_the_trip_unfinished(monkeypatch):
    import time as clock

    monkeypatch.setattr(app_module, "WALK_END_DEADLINE_S", 0.05)
    monkeypatch.setattr(app_module, "pedestrian_here", lambda lat, lon, road=None: clock.sleep(0.5))
    areas = app_module.trip_walk_areas(AZIZIYAH, KAABA)
    assert areas() == {}
    assert areas.finished() is False


def test_a_route_that_stops_short_of_a_pedestrian_area_says_the_rest_is_on_foot():
    route = {"geometry": [list(AZIZIYAH), list(OSRM_END)], "segments": []}
    app_module.mark_walk_ends([route], AZIZIYAH, KAABA, KAABA_AREA)
    assert route["walk_to_destination_m"] == pytest.approx(228, abs=3)
    assert "walk_from_origin_m" not in route


def test_a_route_to_a_road_has_no_walk():
    route = {"geometry": [list(AZIZIYAH), [RIYADH_ROAD[0] + 0.0006, RIYADH_ROAD[1]]], "segments": []}
    app_module.mark_walk_ends([route], AZIZIYAH, RIYADH_ROAD, {})
    assert "walk_to_destination_m" not in route


def _tomtom_route(score_at):
    score_at.on_foot = app_module.walked_at(KAABA_AREA)
    return score_geometry(TOMTOM_TAIL, _cell, score_at, duration_min=6)


def test_a_route_drawn_into_a_pedestrian_area_walks_that_part_with_no_band():
    route = _tomtom_route(_scorer())
    tail = [segment for segment in route["segments"] if segment.get("on_foot")]
    assert tail, "the part inside the Haram is walked"
    assert route["segments"][-1].get("on_foot") is True
    assert all(segment["risk_level"] == "UNKNOWN" and segment["expected_crashes"] == 0 for segment in tail)
    # Everything walked is inside the circle with no car road (229 - 15 m).
    for segment in tail:
        assert app_module.haversine_m(*segment["end"], *KAABA) < 214 + 1
    assert route["walk_length_m"] == pytest.approx(sum(s["length_m"] for s in tail), abs=0.5)
    assert route["uncovered_length_m"] == pytest.approx(0, abs=1)
    assert route["segments"][0]["risk_level"] == "HIGH"  # the road keeps its band
    app_module.mark_walk_ends([route], AZIZIYAH, KAABA, KAABA_AREA)
    assert route["walk_to_destination_m"] == pytest.approx(route["walk_length_m"] + 4.3, abs=2)


def test_without_a_pedestrian_end_nothing_is_walked():
    route = score_geometry(TOMTOM_TAIL, _cell, _scorer(), duration_min=6)
    assert not any(segment.get("on_foot") for segment in route["segments"])
    assert "walk_length_m" not in route


def test_departure_hours_never_score_a_walked_stretch():
    from route_engine import plan_departures

    route = _tomtom_route(_scorer())
    asked = []

    def rate_at(lat, lon, hour, day):
        asked.append((lat, lon))
        return dict(ROAD_SCORE)

    plan_departures(route["segments"], 18, 4, rate_at)
    walked = {tuple(segment["midpoint"]) for segment in route["segments"] if segment.get("on_foot")}
    assert walked and not walked & set(asked)


def test_safe_route_into_the_haram_walks_the_tail_and_still_ranks_the_routes(client, world, monkeypatch):
    import main

    def get_routes(*_):
        roads = [
            ([AZIZIYAH, (21.4216, 39.8463), *TOMTOM_TAIL], 8.2, 18.0),
            ([AZIZIYAH, (21.405, 39.86), (21.415, 39.845), *TOMTOM_TAIL], 10.3, 24.0),
        ]
        return [
            {"geometry": {"coordinates": [[lon, lat] for lat, lon in points]}, "distance": km * 1000, "duration": m * 60}
            for points, km, m in roads
        ], "fake"

    monkeypatch.setattr(app_module, "get_routes", get_routes)
    monkeypatch.setattr(app_module, "get_via_route", lambda *a: ([], "fake"))
    monkeypatch.setattr(app_module.limiter, "enabled", False)
    main.active_routes.clear()
    body = client.get(f"/safe_route?olat={AZIZIYAH[0]}&olon={AZIZIYAH[1]}&dlat={KAABA[0]}&dlon={KAABA[1]}&hour=18&day=4").get_json()
    main.active_routes.clear()
    for route in body["routes"]:
        assert route["segments"][-1].get("on_foot") is True
        assert route["segments"][-1]["risk_level"] == "UNKNOWN"
        assert route["walk_to_destination_m"] > 150
        assert route["exposure_compared"] is True
    assert any(route["is_safest"] for route in body["routes"])


def _cell(lat, lon):
    return f"c{round(lat, 3)}{round(lon, 3)}"


ROAD_SCORE = {
    "coverage": "context",
    "expected_rate": 0.01,
    "expected_rate_per_km2_hour": 0.01 / 0.737,
    "percentile": 90.0,
    "risk_score": 60.0,
    "risk_level": "HIGH",
    "cell_area_km2": 0.737,
}


def _scorer(walk_east_of=None, unscored_east_of=None):
    """Road everywhere; a pedestrian area (or unscored road) east of a longitude."""

    def score_at(lat, lon):
        if walk_east_of is not None and lon > walk_east_of:
            return app_module.pedestrian_answer(_cell(lat, lon), {"car_road_m": 229, "walkway_m": 7})
        if unscored_east_of is not None and lon > unscored_east_of:
            return {"coverage": "rule_based_only", "expected_rate": None, "percentile": None}
        return dict(ROAD_SCORE)

    return score_at


# A short trip: 0.8 km of road, then 1.1 km east on foot into a pedestrian area.
ROAD_END_LON = 39.80772
SHORT_TAIL = [(21.42, 39.80), (21.42, ROAD_END_LON), (21.42, 39.81834)]
PLAIN = [(21.42, 39.80), (21.425, 39.804), (21.42, ROAD_END_LON)]


def test_a_pedestrian_stretch_has_no_band_and_is_not_unscored_road():
    route = score_geometry(SHORT_TAIL, _cell, _scorer(walk_east_of=ROAD_END_LON))
    walk = [segment for segment in route["segments"] if segment.get("on_foot")]
    assert walk and all(segment["risk_level"] == "UNKNOWN" for segment in walk)
    assert all(segment["risk_score"] is None and segment["expected_crashes"] == 0 for segment in walk)
    assert route["walk_length_m"] == pytest.approx(1100, rel=0.1)
    assert route["uncovered_length_m"] == pytest.approx(0, abs=1)
    assert route["data_quality"]["coverage_ratio"] == pytest.approx(1.0)
    assert route["coverage"] == "context"
    assert route["risk_level"] == "HIGH"  # the road part keeps its band


def test_c1_a_route_with_a_pedestrian_tail_is_still_ranked():
    """The trap: 1.1 km of 1.9 km is on foot. Counted as unscored road, the route
    would be under half scored and drop out of the safety ranking."""
    tail = score_geometry(SHORT_TAIL, _cell, _scorer(walk_east_of=ROAD_END_LON), duration_min=5)
    plain = score_geometry(PLAIN, _cell, _scorer(), duration_min=4)
    routes = [tail, plain]
    tag_routes(routes)
    assert tail["exposure_compared"] is True and plain["exposure_compared"] is True
    assert {route["rank"] for route in routes} == {1, 2}
    assert any(route["is_safest"] for route in routes)


def test_c1_the_same_tail_as_unscored_road_would_have_dropped_the_route():
    """Control: the same geometry with the tail unscored instead of on foot."""
    unscored = score_geometry(SHORT_TAIL, _cell, _scorer(unscored_east_of=ROAD_END_LON), duration_min=5)
    plain = score_geometry(PLAIN, _cell, _scorer(), duration_min=4)
    mark_compared([unscored, plain])
    assert unscored["exposure_compared"] is False
    assert plain["exposure_compared"] is True


def test_a_road_only_route_keeps_its_old_shape():
    route = score_geometry([(21.42, 39.80), (21.42, 39.81)], _cell, _scorer())
    assert "walk_length_m" not in route
    assert not any(segment.get("on_foot") for segment in route["segments"])
