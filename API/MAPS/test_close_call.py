"""A slower road near the line where it is worth taking is a close call (audit H-1).

The recommendation rule asks a slower road to cut risk by 5%, and 1% for each
extra minute, within 30% more time. Times Square to Brooklyn on a Saturday at
23:00 sat right on that line (4.8% less risk for 2.1 more minutes), so live
weather and traffic flipped the advice between "take the safer road" and "take
the fastest" for the same trip and time within 15 minutes. Near the line the
answer is now a close call: the fastest stays the default and the other road is
named as an equally fair choice.
"""
from __future__ import annotations

import pytest

import app as app_module
import main
import night_plan
import traffic
from app import app
from route_engine import (
    RECOMMEND_CLOSE_CALL_POINTS,
    choose_recommended,
    recommendation_slack,
    slim_long_trip,
    weigh_routes,
)


def option(minutes, risk, compared=True):
    return {"duration_min": minutes, "expected_crashes_total": risk, "exposure_compared": compared}


def with_cut(cut_percent, extra_min, fastest_min=22.6, base=0.13):
    """A fastest road and a slower one cutting risk by ``cut_percent``."""
    return [
        option(fastest_min + extra_min, base * (1.0 - cut_percent / 100.0)),
        option(fastest_min, base),
    ]


def verdict(routes):
    pick, close = weigh_routes(routes)
    fastest = min(range(len(routes)), key=lambda i: (routes[i]["duration_min"], routes[i]["expected_crashes_total"]))
    if close is not None:
        assert pick == fastest
        return "close"
    return "fastest" if pick == fastest else "slower"


# ------------------------------------------------------------------ the engine


def test_the_nyc_demo_trip_is_a_close_call_on_every_load_seen():
    # Loads seen on 2026-12-03 and 12-04, and the audit's two loads 15 minutes apart.
    for safer, fastest in (
        (option(24.7, 0.124092), option(22.6, 0.130341)),  # 4.8% for 2.1 min
        (option(25.0, 0.122), option(23.0, 0.128)),  # 4.7%, called "worth it" at 16:50
        (option(25.0, 0.119), option(23.0, 0.126)),  # 5.6%, called "take the fastest" at 17:05
        (option(24.7, 0.119691), option(22.6, 0.126115)),  # 5.1%, 2026-12-04 11:33
        (option(24.7, 0.116862), option(22.6, 0.124898)),  # 6.4%, six minutes later: new weather
    ):
        assert weigh_routes([safer, fastest]) == (1, 0)


def test_the_same_inputs_give_the_same_advice():
    routes = with_cut(4.9, 2.0)
    assert {weigh_routes(routes) for _ in range(20)} == {(1, 0)}


def test_just_under_and_just_over_five_percent_give_the_same_advice():
    assert weigh_routes(with_cut(4.9, 2.0)) == weigh_routes(with_cut(5.1, 2.0)) == (1, 0)


@pytest.mark.parametrize("extra_min", [0.5, 2.0, 8.0, 15.0])
def test_a_sweep_of_the_cut_never_jumps_from_take_the_fastest_to_take_the_slower(extra_min):
    seen = [verdict(with_cut(step / 10.0, extra_min, fastest_min=60.0)) for step in range(0, 401)]
    for before, after in zip(seen, seen[1:]):
        assert {before, after} != {"fastest", "slower"}
    # And the answer only ever moves one way as the cut grows.
    order = {"fastest": 0, "close": 1, "slower": 2}
    assert [order[item] for item in seen] == sorted(order[item] for item in seen)
    assert seen[0] == "fastest" and seen[-1] == "slower" and "close" in seen


def test_the_time_cap_has_the_same_band():
    # 40% less risk, for 25% to 35% more time: past 30% it is too long.
    seen = [verdict(with_cut(40.0, 100.0 * share / 1000.0, fastest_min=100.0)) for share in range(250, 351)]
    for before, after in zip(seen, seen[1:]):
        assert {before, after} != {"fastest", "slower"}
    assert seen[0] == "slower" and seen[-1] == "fastest" and "close" in seen


def test_the_band_is_measured_in_points_of_the_rule():
    fastest = option(100.0, 1.0)
    # Exactly the rule: 5% for 2 minutes.
    assert recommendation_slack(option(102.0, 0.95), fastest) == pytest.approx(0.0)
    # 10% for 8 minutes: 8% asked, 2 points over.
    assert recommendation_slack(option(108.0, 0.90), fastest) == pytest.approx(2.0)
    # 40% for 29 minutes: well over the cut asked, 1 point inside the 30% cap.
    assert recommendation_slack(option(129.0, 0.60), fastest) == pytest.approx(1.0)


def test_clear_wins_and_clear_losses_are_unchanged():
    margin = RECOMMEND_CLOSE_CALL_POINTS
    assert weigh_routes(with_cut(5.0 + margin + 0.5, 2.0)) == (0, None)
    assert weigh_routes(with_cut(5.0 - margin - 0.5, 2.0)) == (1, None)
    # The cases the rule was set by (test_traffic.TestWhichRouteToRecommend).
    assert weigh_routes([option(22.6, 0.167), option(21.4, 0.183)]) == (0, None)  # 9% for 1.2 min
    assert weigh_routes([option(25.4, 0.458), option(24.9, 0.465)]) == (1, None)  # 1.5%
    assert weigh_routes([option(146, 0.55), option(103, 1.0)]) == (1, None)  # 42% longer


def test_a_clear_win_is_not_called_a_close_call():
    # One road clears the rule well; a safer one sits in the band. The clear one is taken.
    clear = option(104.0, 0.80)  # 20% for 4 min: 15 points over
    near = option(120.0, 0.785)  # 21.5% for 20 min: 1.5 points over
    fastest = option(100.0, 1.0)
    assert weigh_routes([near, clear, fastest]) == (1, None)


def test_the_close_call_is_the_lowest_risk_road_in_the_band():
    fastest = option(20.0, 1.0)
    a = option(22.0, 0.955)  # 4.5% for 2 min
    b = option(22.5, 0.945)  # 5.5% for 2.5 min
    assert weigh_routes([a, b, fastest]) == (2, 1)


def test_a_road_that_cannot_be_compared_is_never_the_close_call():
    fastest = option(22.6, 0.130341)
    unranked = option(24.7, 0.124092, compared=False)
    assert weigh_routes([unranked, fastest]) == (1, None)
    # An unranked fastest road: no cut can be measured, so nothing is close.
    assert weigh_routes([option(24.7, 0.124092), option(22.6, 0.130341, compared=False)]) == (1, None)


def test_choose_recommended_is_the_same_pick():
    for routes in (with_cut(4.9, 2.0), with_cut(9.0, 2.0), with_cut(1.0, 2.0)):
        assert choose_recommended(routes) == weigh_routes(routes)[0]


def test_a_long_trip_keeps_its_close_call_road():
    def road(minutes, risk, **flags):
        return {
            "distance_km": 700.0,
            "duration_min": minutes,
            "expected_crashes_total": risk,
            "exposure_compared": True,
            "segments": [],
            **flags,
        }

    fastest = road(400.0, 1.0, is_fastest=True)
    near = road(404.0, 0.96)  # 4% for 4 min: 1 point under the rule
    safest = road(900.0, 0.5, is_safest=True)
    spare = road(500.0, 1.2)
    kept = slim_long_trip([safest, near, fastest, spare])
    assert any(route is near for route in kept)
    assert not any(route is spare for route in kept)


# ---------------------------------------------------------------------- words


def text_for(other_minutes, measure="crash exposure", route_type="safest"):
    fastest = {"duration_min": 22.6, "expected_crashes_total": 0.130341, "route_type": "fastest"}
    other = {"duration_min": other_minutes, "expected_crashes_total": 0.124092, "route_type": route_type}
    return app_module._close_call_text(other, fastest, measure)


def test_the_close_call_says_both_are_fair_and_gives_the_trade():
    assert text_for(24.7) == (
        "Close call: the safest route has 5% less crash exposure than the fastest for 2 more minutes. "
        "That is about the line where the extra time is worth it, so either road is a fair choice"
    )


def test_the_close_call_minutes_read_naturally():
    assert "for under a minute more." in text_for(23.2)
    assert "for 1 more minute." in text_for(23.8)
    assert "5% less estimated risk" in text_for(24.7, measure="estimated risk")
    assert text_for(24.7, route_type="alternative").startswith("Close call: another route has")


def test_get_home_safe_says_it_is_a_close_call():
    fastest = {"duration_min": 22.6, "expected_crashes_total": 0.130341, "is_fastest": True}
    safer = {"duration_min": 24.7, "expected_crashes_total": 0.124092, "is_safest": True}
    line = night_plan.why_best(fastest, fastest, safer)
    assert line == (
        "It is the fastest. A close call: the safest road has 5% less risk for 2 more min, "
        "so either is a fair choice."
    )
    assert "do not save enough" not in line
    # Without a close call the old lines stand.
    assert "do not save enough" in night_plan.why_best(fastest, fastest)


# ------------------------------------------------------------------ the answer

START = (40.7580, -73.9855)
END = (40.7300, -73.9800)
TRIP = "olat=40.7580&olon=-73.9855&dlat=40.7300&dlon=-73.9800&hour=23&day=5"
WEST = [START, (40.7450, -73.9990), END]
EAST = [START, (40.7450, -73.9700), END]


def router(*_):
    return [
        {
            "geometry": {"coordinates": [[lon, lat] for lat, lon in points]},
            "distance": 3300.0,
            "duration": 600.0,
        }
        for points in (WEST, EAST)
    ], "fake"


def timed_to(slack_points):
    """Traffic times that leave the safer road ``slack_points`` from the rule."""

    def route_times(routes, **_):
        ordered = sorted(range(len(routes)), key=lambda i: routes[i]["expected_crashes_total"])
        safer, riskier = ordered[0], ordered[-1]
        base = routes[riskier]["expected_crashes_total"]
        cut = (base - routes[safer]["expected_crashes_total"]) / base * 100.0
        assert cut - slack_points >= 5.0, "the two test roads must differ more in risk"
        minutes = {riskier: 1000.0, safer: 1000.0 + cut - slack_points}
        return {
            "available": True,
            "mode": "typical",
            "routes": [
                {
                    "route_index": index,
                    "traffic_min": minutes.get(index, 5000.0),
                    "no_traffic_min": minutes.get(index, 5000.0),
                    "length_m": route["distance_km"] * 1000.0,
                }
                for index, route in enumerate(routes)
            ],
        }

    return route_times


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(app_module, "get_routes", router)
    monkeypatch.setattr(app_module, "get_via_route", lambda *a: ([], "fake"))
    monkeypatch.setattr(app_module.limiter, "enabled", False)
    monkeypatch.setattr(traffic, "route_options", lambda *a: [])
    main.active_routes.clear()
    with app.test_client() as test_client:
        yield test_client
    main.active_routes.clear()


def ask(client, monkeypatch, slack_points):
    monkeypatch.setattr(traffic, "route_times", timed_to(slack_points))
    main.active_routes.clear()
    return client.get(f"/safe_route?{TRIP}&date=2026-12-05").get_json()


def test_near_the_line_the_answer_is_a_close_call_either_side(client, monkeypatch):
    answers = [ask(client, monkeypatch, slack) for slack in (-0.3, 0.0, 0.4)]
    for body in answers:
        routes, recommendation = body["routes"], body["recommendation"]
        assert recommendation["close_call"] is True
        assert routes[body["recommended_route"]]["is_fastest"] is True
        assert routes[recommendation["close_call_route"]]["is_safest"] is True
        assert recommendation["text"].startswith("Close call: the safest route has")
        assert "Worth the extra time" not in recommendation["text"]
        assert "do not save enough" not in recommendation["text"]
        # The pick is the fastest, so no cut is claimed for it.
        assert recommendation["risk_reduction_percent"] == 0.0
    assert len({body["recommended_route"] for body in answers}) == 1


def test_clear_answers_keep_their_words(client, monkeypatch):
    margin = RECOMMEND_CLOSE_CALL_POINTS
    win = ask(client, monkeypatch, margin + 1.0)
    assert win["recommendation"]["close_call"] is False and win["recommendation"]["close_call_route"] is None
    assert win["routes"][win["recommended_route"]]["is_safest"] is True
    assert win["recommendation"]["text"].startswith("Worth the extra time:")
    lose = ask(client, monkeypatch, -margin - 1.0)
    assert lose["recommendation"]["close_call"] is False
    assert lose["routes"][lose["recommended_route"]]["is_fastest"] is True
    assert lose["recommendation"]["text"].startswith("Take the fastest route")


def test_without_traffic_nothing_is_a_close_call(client):
    body = client.get(f"/safe_route?{TRIP}").get_json()
    assert body["recommended_route"] == 0
    assert body["recommendation"]["close_call"] is False
    assert body["recommendation"]["close_call_route"] is None
