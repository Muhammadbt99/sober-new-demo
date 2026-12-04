"""Routes are only compared on safety where the crash model can see them (audit A-27).

Distance outside the crash model's coverage adds no crash exposure. Next to New
York, a road that ran mostly through New Jersey (inside the NYC box but outside
its model cells) therefore came out "safest", and the answer claimed a 40% cut
against the fastest road, on the strength of kilometres where nothing was counted.
"""
from __future__ import annotations

import pytest

import app as app_module
import main
from app import app
from route_engine import (
    COMPARE_GAP_MIN_KM,
    choose_recommended,
    mark_compared,
    plan_routes,
    tag_routes,
)


# --------------------------------------------------------------------------
# Pure engine: a scorer that cannot see west of a line ("New Jersey")
# --------------------------------------------------------------------------

BLIND_WEST_OF = -74.02


def blind_west(lat, lon):
    """Constant risk where the model sees; nothing at all west of the line."""
    if lon < BLIND_WEST_OF:
        return {"cell": None, "coverage": "rule_based_only", "expected_rate": None, "percentile": None}
    return {
        "cell": f"c{round(lat, 3)}{round(lon, 3)}",
        "coverage": "model",
        "expected_rate": 0.02,
        "expected_rate_per_km2_hour": 0.02 / 0.737,
        "percentile": 80.0,
        "risk_score": 70.0,
        "risk_level": "HIGH",
        "cell_area_km2": 0.737,
    }


def cell_for(lat, lon):
    return f"c{round(lat, 3)}{round(lon, 3)}"


def factory(lat, lon):
    return blind_west, {"weather": "offline", "bars": "offline"}


def raw(points, minutes):
    return {
        "geometry": {"coordinates": [[lon, lat] for lat, lon in points]},
        "distance": 1000.0,
        "duration": minutes * 60.0,
    }


# Same ends. One road swings far west, out of the model's sight; the other
# stays in view the whole way.
START, END = (40.70, -74.00), (40.76, -74.00)
MOSTLY_BLIND = [START, (40.70, -74.10), (40.76, -74.10), END]
IN_VIEW = [START, (40.73, -73.995), END]


def plan(mostly_blind_minutes=12.0, in_view_minutes=10.0):
    def provider(*_):
        return [raw(MOSTLY_BLIND, mostly_blind_minutes), raw(IN_VIEW, in_view_minutes)], "fake"

    return plan_routes(provider, START, END, factory, cell_for)


def by_shape(routes):
    blind = next(route for route in routes if route["uncovered_length_m"] > 1000)
    seen = next(route for route in routes if route is not blind)
    return blind, seen


def test_the_trap_is_real_a_mostly_unscored_road_counts_less_exposure():
    blind, seen = by_shape(plan().routes)
    # The precondition of A-27: on raw totals the blind road looks safer.
    assert blind["expected_crashes_total"] < seen["expected_crashes_total"]
    assert blind["uncovered_length_m"] / (blind["distance_km"] * 1000) > 0.5


def test_a_mostly_unscored_road_is_never_called_safest_or_listed_first():
    routes = plan().routes
    blind, seen = by_shape(routes)
    assert blind["exposure_compared"] is False
    assert blind["is_safest"] is False and blind["route_type"] != "safest"
    assert seen["exposure_compared"] is True
    # Without traffic the first route is the recommendation.
    assert routes[0] is seen


def test_a_quicker_mostly_unscored_road_stays_the_pick_on_time_alone_but_is_never_safest():
    routes = plan(mostly_blind_minutes=9.0, in_view_minutes=10.0).routes
    blind, seen = by_shape(routes)
    assert blind["is_fastest"] is True and blind["is_safest"] is False
    # With traffic: the cut against an unscored fastest road cannot be measured.
    assert routes[choose_recommended(routes)] is blind


def test_with_traffic_a_road_that_cannot_be_compared_never_earns_the_pick():
    # The unranked road is slower and "cuts" 60% on raw totals, well past the rule.
    fastest = {"duration_min": 20.0, "expected_crashes_total": 1.0, "exposure_compared": True}
    blind = {"duration_min": 21.0, "expected_crashes_total": 0.4, "exposure_compared": False}
    assert choose_recommended([blind, fastest]) == 1
    # The same road, once it can be compared, does earn it: only eligibility changed.
    blind["exposure_compared"] = True
    assert choose_recommended([blind, fastest]) == 0


def test_roads_with_the_same_unscored_stretch_are_still_compared():
    # Jersey City: four roads share the same 3.4 km of New Jersey.
    routes = [
        {"distance_km": 10.3, "uncovered_length_m": 3440.0, "expected_crashes_total": 0.13, "duration_min": 18.6},
        {"distance_km": 12.4, "uncovered_length_m": 3440.0, "expected_crashes_total": 0.24, "duration_min": 23.6},
        {"distance_km": 11.5, "uncovered_length_m": 8690.0, "expected_crashes_total": 0.076, "duration_min": 19.3},
    ]
    mark_compared(routes)
    assert [route["exposure_compared"] for route in routes] == [True, True, False]


def test_a_small_unscored_gap_does_not_unrank_a_road():
    routes = [
        {"distance_km": 9.0, "uncovered_length_m": 0.0},
        {"distance_km": 9.5, "uncovered_length_m": COMPARE_GAP_MIN_KM * 1000.0 - 50.0},
    ]
    mark_compared(routes)
    assert all(route["exposure_compared"] for route in routes)


def test_when_every_road_is_mostly_unscored_none_is_ranked_and_the_quickest_leads():
    # Newark to Times Square: at least 14.7 km of every ~22 km road is unscored.
    routes = [
        {"distance_km": 21.6, "uncovered_length_m": 14700.0, "expected_crashes_total": 0.129, "duration_min": 30.3},
        {"distance_km": 22.4, "uncovered_length_m": 19540.0, "expected_crashes_total": 0.077, "duration_min": 27.5},
    ]
    tag_routes(routes)
    assert not any(route["exposure_compared"] for route in routes)
    assert not any(route["is_safest"] for route in routes)
    assert routes[0]["duration_min"] == 27.5 and routes[0]["is_fastest"]


def test_fully_scored_trips_rank_exactly_as_before():
    routes = [
        {"distance_km": 10.0, "uncovered_length_m": 0.0, "expected_crashes_total": 0.2, "duration_min": 18.0},
        {"distance_km": 11.0, "uncovered_length_m": -0.0, "expected_crashes_total": 0.1, "duration_min": 20.0},
    ]
    tag_routes(routes)
    assert [route["expected_crashes_total"] for route in routes] == [0.1, 0.2]
    assert routes[0]["is_safest"] and routes[1]["is_fastest"]


# --------------------------------------------------------------------------
# The live answer, on the real NYC model, with the A-27 roads
# --------------------------------------------------------------------------

# Router geometry from the 2026-12-03 run, thinned to within 25 m of the road.
# 11.52 km, 19.3 min, 8.7 km of it in New Jersey with no crash points.
JC_MOSTLY_NJ = [
    (40.71809, -74.04304), (40.71818, -74.04376), (40.71952, -74.04301), (40.72069, -74.04667),
    (40.72161, -74.0461), (40.72421, -74.05051), (40.7281, -74.0546), (40.72994, -74.05525),
    (40.73277, -74.0515), (40.75128, -74.03961), (40.75112, -74.03868), (40.75502, -74.03572),
    (40.75391, -74.02963), (40.7607, -74.02743), (40.76435, -74.02363), (40.76641, -74.02227),
    (40.7668, -74.02112), (40.76664, -74.01988), (40.75731, -73.99771), (40.75682, -73.99588),
    (40.75697, -73.99533), (40.75898, -73.99394), (40.75963, -73.99547), (40.76219, -73.99361),
    (40.7586, -73.98508), (40.758, -73.98551),
]
# 10.32 km, 18.6 min: the Holland Tunnel, mostly in Manhattan.
JC_FASTEST = [
    (40.71809, -74.04304), (40.71818, -74.04376), (40.71952, -74.04301), (40.71901, -74.04135),
    (40.72951, -74.03973), (40.72992, -74.03922), (40.72976, -74.03638), (40.7288, -74.03208),
    (40.72829, -74.02634), (40.72606, -74.01179), (40.72562, -74.01066), (40.72257, -74.00665),
    (40.72176, -74.00672), (40.72232, -74.01164), (40.73599, -74.00992), (40.73653, -74.00582),
    (40.73917, -74.00294), (40.75979, -73.98793), (40.7586, -73.98508), (40.758, -73.98551),
]
# Newark: 22.36 km, 27.5 min, nearly all of it in New Jersey.
NEWARK_FASTEST = [
    (40.73567, -74.17241), (40.72991, -74.14594), (40.73023, -74.144), (40.73221, -74.13898),
    (40.7323, -74.13428), (40.73358, -74.13112), (40.73445, -74.12802), (40.73452, -74.12652),
    (40.73057, -74.11045), (40.72928, -74.11013), (40.73913, -74.10424), (40.73892, -74.09416),
    (40.74027, -74.09071), (40.74072, -74.08795), (40.74244, -74.08447), (40.73973, -74.07908),
    (40.73911, -74.07665), (40.74007, -74.06485), (40.74125, -74.06338), (40.74685, -74.06183),
    (40.74956, -74.06035), (40.75682, -74.0543), (40.75954, -74.05151), (40.77118, -74.04298),
    (40.77465, -74.04114), (40.77609, -74.03988), (40.77606, -74.03958), (40.77431, -74.03996),
    (40.77429, -74.03938), (40.77494, -74.03858), (40.7736, -74.0349), (40.76758, -74.02192),
    (40.76551, -74.02234), (40.76275, -74.02526), (40.76435, -74.02363), (40.7663, -74.02243),
    (40.76679, -74.02049), (40.75682, -73.99588), (40.75697, -73.99533), (40.75898, -73.99394),
    (40.75963, -73.99547), (40.76219, -73.99361), (40.7586, -73.98508), (40.758, -73.98551),
]
# Newark: 21.57 km, 30.3 min, the best-scored road and still mostly unscored.
NEWARK_BEST_SCORED = [
    (40.73567, -74.17241), (40.73373, -74.16436), (40.73017, -74.16026), (40.7281, -74.15582),
    (40.72152, -74.14935), (40.72085, -74.14801), (40.72342, -74.14483), (40.73369, -74.12695),
    (40.73486, -74.12381), (40.7351, -74.12127), (40.73448, -74.10159), (40.7355, -74.09016),
    (40.7388, -74.07207), (40.73924, -74.06521), (40.73889, -74.06195), (40.73818, -74.06029),
    (40.73174, -74.05271), (40.73121, -74.05164), (40.72977, -74.03647), (40.7288, -74.03208),
    (40.72829, -74.02634), (40.72613, -74.01207), (40.72562, -74.01066), (40.72257, -74.00665),
    (40.72169, -74.00692), (40.72232, -74.01164), (40.73599, -74.00992), (40.73653, -74.00582),
    (40.73917, -74.00294), (40.75979, -73.98793), (40.7586, -73.98508), (40.758, -73.98551),
]

JERSEY_CITY = "olat=40.7178&olon=-74.0431&dlat=40.758&dlon=-73.9855&hour=18&day=4"
NEWARK = "olat=40.7357&olon=-74.1724&dlat=40.758&dlon=-73.9855&hour=18&day=4"


def router(*roads):
    def get_routes(*_):
        return [
            {
                "geometry": {"coordinates": [[lon, lat] for lat, lon in points]},
                "distance": km * 1000.0,
                "duration": minutes * 60.0,
            }
            for points, km, minutes in roads
        ], "fake"

    return get_routes


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(app_module, "get_via_route", lambda *a: ([], "fake"))
    monkeypatch.setattr(app_module.limiter, "enabled", False)
    main.active_routes.clear()
    with app.test_client() as test_client:
        yield test_client
    main.active_routes.clear()


def test_jersey_city_the_new_jersey_road_is_not_safest_and_no_cut_is_claimed(client, monkeypatch):
    monkeypatch.setattr(
        app_module, "get_routes", router((JC_MOSTLY_NJ, 11.52, 19.3), (JC_FASTEST, 10.32, 18.6))
    )
    body = client.get(f"/safe_route?{JERSEY_CITY}").get_json()
    routes = body["routes"]
    mostly_nj = max(routes, key=lambda route: route["uncovered_length_m"])
    fastest = next(route for route in routes if route["is_fastest"])
    assert mostly_nj is not fastest
    # The trap: unscored New Jersey makes the raw total look far lower.
    assert mostly_nj["expected_crashes_total"] < fastest["expected_crashes_total"] * 0.8
    assert mostly_nj["exposure_compared"] is False and mostly_nj["is_safest"] is False
    pick = routes[body["recommended_route"]]
    assert pick is not mostly_nj and pick["exposure_compared"] is True
    recommendation = body["recommendation"]
    assert recommendation["risk_reduction"] == 0.0 and recommendation["risk_reduction_percent"] == 0.0
    assert "reduces" not in recommendation["text"]
    assert "not ranked on safety" in recommendation["text"]
    assert "outside the crash model's coverage" in recommendation["text"]


def test_newark_no_road_is_called_safer(client, monkeypatch):
    monkeypatch.setattr(
        app_module,
        "get_routes",
        router((NEWARK_FASTEST, 22.36, 27.5), (NEWARK_BEST_SCORED, 21.57, 30.3)),
    )
    body = client.get(f"/safe_route?{NEWARK}").get_json()
    routes = body["routes"]
    assert not any(route["is_safest"] for route in routes)
    assert not any(route["exposure_compared"] for route in routes)
    assert routes[body["recommended_route"]]["is_fastest"] is True
    assert body["recommendation"]["text"] == app_module.NO_FAIR_COMPARISON
    assert body["recommendation"]["risk_reduction"] == 0.0


def test_with_traffic_the_new_jersey_road_cannot_win_on_a_measured_cut(client, monkeypatch):
    import traffic

    monkeypatch.setattr(
        app_module, "get_routes", router((JC_MOSTLY_NJ, 11.52, 19.3), (JC_FASTEST, 10.32, 18.6))
    )
    monkeypatch.setattr(traffic, "route_options", lambda *a: [])
    # Traffic leaves the router's times: the New Jersey road a minute slower.
    monkeypatch.setattr(
        traffic,
        "route_times",
        lambda routes, **_: {
            "available": True,
            "mode": "live",
            "routes": [
                {
                    "route_index": index,
                    "traffic_min": route["duration_min"],
                    "no_traffic_min": route["duration_min"],
                    "length_m": route["distance_km"] * 1000.0,
                }
                for index, route in enumerate(routes)
            ],
        },
    )
    body = client.get(f"/safe_route?{JERSEY_CITY}&live=1").get_json()
    pick = body["routes"][body["recommended_route"]]
    assert pick["is_fastest"] is True and pick["exposure_compared"] is True
    assert "Worth the extra time" not in body["recommendation"]["text"]
    assert body["recommendation"]["risk_reduction_percent"] == 0.0


def test_the_text_never_claims_a_cut_against_an_unranked_fastest_road():
    best = {"route_type": "safest", "exposure_compared": True, "uncovered_length_m": 0.0}
    other = {"route_type": "alternative", "exposure_compared": True, "uncovered_length_m": 0.0}
    fastest = {"route_type": "fastest", "exposure_compared": False, "uncovered_length_m": 9000.0}
    text, cut, percent = app_module._coverage_fair_text(
        [best, other, fastest], best, fastest, "crash exposure",
        "Safest route reduces crash exposure by 0.0500 (40.0%) versus the fastest route", 0.05, 40.0,
    )
    assert "reduces" not in text and cut == 0.0 and percent == 0.0
    assert text.startswith("Safest route has the lowest crash exposure of the routes the crash model can compare")
    assert "9.0 km" in text


def test_with_traffic_an_unranked_fastest_pick_is_recommended_on_time_alone():
    fastest = {"route_type": "fastest", "exposure_compared": False, "uncovered_length_m": 8690.0}
    other = {"route_type": "alternative", "exposure_compared": True, "uncovered_length_m": 3440.0}
    another = {"route_type": "alternative", "exposure_compared": True, "uncovered_length_m": 3440.0}
    text, cut, percent = app_module._coverage_fair_text(
        [other, another, fastest], fastest, fastest, "crash exposure",
        "The fastest route is also the lowest-exposure route", 0.0, 0.0,
    )
    assert text.startswith("Fastest route recommended on time alone: 8.7 km of it")
    assert "cannot be compared on safety" in text and cut == 0.0 and percent == 0.0


def test_one_ranked_road_among_unranked_ones_claims_nothing():
    best = {"route_type": "fastest", "exposure_compared": True, "uncovered_length_m": 3440.0}
    blind = {"route_type": "alternative", "exposure_compared": False, "uncovered_length_m": 8690.0}
    text, cut, _ = app_module._coverage_fair_text(
        [best, blind], best, best, "crash exposure", "The fastest route is also the lowest-exposure route", 0.0, 0.0,
    )
    assert text == (
        "Only the recommended route can be ranked on safety. One route is not ranked on safety: "
        "8.7 km of it is outside the crash model's coverage, where no crashes are counted"
    )


def test_get_home_safe_gives_no_risk_figure_for_an_unranked_road():
    import night_plan

    fastest = {"duration_min": 20.0, "expected_crashes_total": 0.13, "segments": [], "exposure_compared": True}
    blind = {"duration_min": 21.0, "expected_crashes_total": 0.07, "segments": [], "exposure_compared": False}
    line = night_plan.why_not(blind, fastest)
    assert "%" not in line and "outside the crash model" in line
    assert "%" not in night_plan.why_not(fastest, blind)


def test_get_home_safe_explains_a_pick_that_cannot_be_compared():
    import night_plan

    blind_fastest = {"duration_min": 20.0, "expected_crashes_total": 0.07, "exposure_compared": False}
    assert "outside the crash model" in night_plan.why_best(blind_fastest, blind_fastest)
    ranked = {"duration_min": 22.0, "expected_crashes_total": 0.10, "exposure_compared": True}
    assert "%" not in night_plan.why_best(ranked, blind_fastest)


def test_fully_scored_trips_keep_their_text():
    routes = [{"exposure_compared": True}, {"exposure_compared": True}]
    sentence = "Safest route reduces crash exposure by 0.0690 (40.2%) versus the fastest route"
    assert app_module._coverage_fair_text(routes, routes[0], routes[1], "crash exposure", sentence, 0.069, 40.2) == (
        sentence, 0.069, 40.2,
    )
