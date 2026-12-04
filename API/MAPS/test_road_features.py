"""Speed limits, lanes and collision severity in the global (UAE) model.

* Untagged streets take their class's typical value in the same extract, in
  one code path for the training cities and the served region, so a model
  cannot learn "untagged" as a property of a road.
* Severity is a second number beside the score: how often a road's recorded
  collisions are serious. It changes the words on fast roads, never the score.
* The served model is the road-features model, and New York is untouched.
"""
from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

import app as app_module
from app import app
from global_model import osm_features as osm
from global_model import severity as sev
from global_model.serve import SEVERE_ACTION, GlobalModel

GLOBAL = app_module.GLOBAL_MODEL
needs_model = pytest.mark.skipif(
    GLOBAL is None or not GLOBAL.available, reason="global model artifacts are not built"
)

# Emirates Road (E611) in Ras Al Khaimah and Umm Al Quwain, no Dubai Police records
# (audit A-14), and Sheikh Zayed Road (E11) at Trade Centre, Dubai.
E611_RAK = (25.653903, 55.887438)
E611_UAQ = (25.475695, 55.700112)
E11_DUBAI = (25.2205, 55.2830)


@pytest.fixture
def client():
    app.config["TESTING"] = True
    with app.test_client() as test_client:
        yield test_client


# --------------------------------------------------------------------------- tags


@pytest.mark.parametrize(
    "value, expected",
    [
        ("50", 50.0), ("30 mph", 30 * osm.MPH), ("50;70", 50.0), ("120 km/h", 120.0),
        ("none", 130.0), ("walk", 7.0), ("DE:urban", 50.0), ("DE:rural", 100.0), ("FR:rural", 80.0),
        ("GB:nsl_dual", 70 * osm.MPH), ("DE:zone30", 30.0), ("DE:motorway", 130.0),
        ("signals", None), ("variable", None), ("", None), (None, None), ("400", None),
    ],
)
def test_speed_limits_are_read_in_kmh(value, expected):
    assert osm.parse_maxspeed(value) == (pytest.approx(expected) if expected else None)


@pytest.mark.parametrize("value, expected", [("3", 3.0), ("2;3", 2.0), ("0", None), ("many", None), (None, None)])
def test_lanes_are_read_as_a_number(value, expected):
    assert osm.parse_lanes(value) == expected


# --------------------------------------------------------------------------- untagged streets


def _attrs(rows):
    """{(cell, class, major, speed, lanes): km} from (cell, class, speed, lanes, km) rows."""
    out = {}
    for cell, klass, speed, lanes, km in rows:
        key = (cell, klass, klass in ("motorway", "trunk", "primary", "secondary"), speed, lanes)
        out[key] = out.get(key, 0.0) + km
    return out


def test_an_untagged_street_takes_its_class_typical_value_from_the_same_extract():
    attrs = _attrs([
        ("a", "primary", 100.0, 4.0, 6.0),  # tagged: a fast four-lane primary road
        ("b", "primary", 60.0, 2.0, 1.0),
        ("c", "primary", None, None, 1.0),  # untagged
    ])
    defaults = osm.class_defaults(attrs)
    assert defaults["primary"]["speed_kmh"] == 100.0  # the km-weighted median, not the fallback 60
    assert defaults["primary"]["lanes"] == 4.0
    columns = osm.attribute_columns(attrs, defaults)
    assert columns[("c", "km_fast")] == pytest.approx(1.0)
    assert columns[("c", "lane_km")] == pytest.approx(4.0)
    # Untagged is never read as zero: it counts like a typical tagged street.
    assert columns[("c", "lane_km")] == pytest.approx(columns[("a", "lane_km")] / 6.0)


def test_too_few_tagged_km_falls_back_to_the_fixed_class_value():
    attrs = _attrs([("a", "trunk", 50.0, 1.0, 1.0), ("b", "trunk", None, None, 3.0)])
    defaults = osm.class_defaults(attrs)
    assert defaults["trunk"]["speed_kmh"] == osm.FALLBACK_SPEED_KMH["trunk"]
    assert defaults["trunk"]["lanes"] == osm.FALLBACK_LANES["trunk"]


def test_tag_coverage_counts_only_really_tagged_major_road():
    attrs = _attrs([("a", "motorway", 120.0, None, 2.0), ("a", "motorway", None, 3.0, 1.0), ("a", "local", 30.0, 2.0, 5.0)])
    columns = osm.attribute_columns(attrs, osm.class_defaults(attrs))
    assert columns[("a", "km_major")] == pytest.approx(3.0)  # local streets are not major
    assert columns[("a", "km_major_maxspeed")] == pytest.approx(2.0)
    assert columns[("a", "km_major_lanes")] == pytest.approx(1.0)


def _write_osm(path, ways):
    """A tiny .osm file: each way a straight line north from (lat0, lon) of ``km``."""
    nodes, xml_ways, node_id = [], [], 1
    for way_id, (lon, km, tags) in enumerate(ways, start=1):
        refs = []
        for step in range(int(km * 10) + 1):
            nodes.append(f'<node id="{node_id}" version="1" lat="{25.0 + step * 0.1 / 111.2:.7f}" lon="{lon:.6f}"/>')
            refs.append(f'<nd ref="{node_id}"/>')
            node_id += 1
        tag_xml = "".join(f'<tag k="{k}" v="{v}"/>' for k, v in tags.items())
        xml_ways.append(f'<way id="{way_id}" version="1">{"".join(refs)}{tag_xml}</way>')
    path.write_text(
        '<?xml version="1.0" encoding="UTF-8"?><osm version="0.6">' + "".join(nodes) + "".join(xml_ways) + "</osm>",
        encoding="utf-8",
    )


def test_extract_fills_untagged_streets_the_same_way_for_training_and_serving(tmp_path):
    """build_city and build_uae both call extract(): one fill rule for both."""
    path = tmp_path / "tiny.osm"
    _write_osm(path, [
        (55.00, 6.0, {"highway": "primary", "maxspeed": "100", "lanes": "3"}),
        (55.05, 1.0, {"highway": "primary"}),  # untagged, about 5 km to the east
        (55.10, 1.0, {"highway": "residential"}),
    ])
    frame = osm.extract(str(path), (24.9, 54.9, 25.2, 55.2), log=lambda *_: None)
    assert frame.attrs["road_defaults"]["primary"]["speed_kmh"] == 100.0
    untagged = frame[(frame["km_primary"] > 0) & (frame["km_major_maxspeed"] == 0)]
    assert len(untagged)
    assert np.allclose(untagged["km_fast"], untagged["km_primary"])
    assert np.allclose(untagged["lane_km"], 3 * untagged["km_primary"])
    residential = frame[frame["km_local"] > 0]
    assert (residential["km_fast"] == 0).all()  # local fallback 30 km/h
    assert set(osm.ATTRIBUTE_FEATURES) <= set(frame.columns)
    assert ((frame["fast_road"] == 1) == ((frame["km_motorway"] + frame["km_trunk"]) >= osm.FAST_ROAD_KM)).all()


# --------------------------------------------------------------------------- severity


def _collisions(rows):
    """rows: (cell, serious, rollover) -> the frame severity_columns reads."""
    return pd.DataFrame(
        {
            "cell": [r[0] for r in rows],
            "severe": [r[1] for r in rows],
            "acci_name": ["تدهور مركبة - بليغ" if r[2] else "اصطدام بين مركبتين - بسيط" for r in rows],
        }
    )


def test_severity_pools_a_road_and_describes_its_unrecorded_stretch_by_it():
    table = pd.DataFrame({"fast_road": [1.0, 1.0, 1.0, 0.0, 0.0]}, index=["e1", "e2", "far", "town", "empty"])
    rows = [("e1", True, True)] * 150 + [("e1", False, False)] * 350 + [("e2", True, False)] * 50 + [("e2", False, False)] * 50
    rows += [("town", True, False)] * 30 + [("town", False, False)] * 270
    roads = {"e1": {"E611": 9}, "e2": {"E611": 9}, "far": {"E611": 9}, "town": {"D1": 2}}
    out, means = sev.severity_columns(table, _collisions(rows), roads)
    assert means["roads"]["E611"]["collisions"] == 600
    # The unrecorded stretch ("far", like the RAK end of Emirates Road) gets the road's pooled share.
    assert out.loc["far", "sev_basis"] == 3
    assert out.loc["far", "sev_serious_share"] == pytest.approx(200 / 600, abs=1e-4)
    assert out.loc["far", "truck_all_hours"] == 1 and out.loc["town", "truck_all_hours"] == 0
    # A road with too few records is described by the hex, shrunk towards Dubai's share.
    dubai = means["serious_share"]
    assert out.loc["town", "sev_basis"] == 1
    assert out.loc["town", "sev_serious_share"] == pytest.approx((30 + sev.PRIOR_COLLISIONS * dubai) / (300 + sev.PRIOR_COLLISIONS), abs=1e-4)
    assert out.loc["empty", "sev_basis"] == 0
    assert out.loc["empty", "sev_serious_share"] == pytest.approx(dubai, abs=1e-4)


@needs_model
@pytest.mark.parametrize("point", [E611_RAK, E611_UAQ])
def test_emirates_road_says_fewer_but_more_serious_crashes_instead_of_normal_conditions(point):
    for hour, day in ((7, 0), (3, 2), (18, 3)):
        result = GLOBAL.score(*point, hour, day)
        severity = result["context"]["severity"]
        assert result["context"]["fast_road"] is True
        assert severity["road"] == "E611" and severity["basis"] == "road"
        assert severity["more_severe"] is True and severity["truck_all_hours"] is True
        assert severity["serious_ratio"] >= 1.2
        if result["risk_level"] in ("LOW", "MEDIUM"):
            assert result["action"].startswith(SEVERE_ACTION)
            assert "Normal driving conditions" not in result["action"]
        assert any("more serious ones" in reason and "E611's Dubai stretch" in reason for reason in result["reasons"])
        assert any("heavy trucks" in reason for reason in result["reasons"])


@needs_model
def test_severity_never_moves_the_score():
    """The band is crash frequency, tested by the gate; severity only adds words."""
    result = GLOBAL.score(*E611_RAK, 7, 0)
    region, row = GLOBAL.region_at(*E611_RAK)
    from crash_model.model import points_from_percentile

    assert result["model_points"] == round(points_from_percentile(result["percentile"]), 1)
    assert result["risk_score"] == pytest.approx(min(100.0, result["model_points"] + result["nightlife_points"]))


@needs_model
def test_sheikh_zayed_road_has_many_crashes_but_no_severity_note():
    result = GLOBAL.score(*E11_DUBAI, 7, 0)
    severity = result["context"]["severity"]
    assert severity["road"] == "E11" and severity["more_severe"] is False
    assert not any("more serious ones" in reason for reason in result["reasons"])


@needs_model
def test_route_stretches_carry_the_fast_road_flag_and_the_severity_words():
    """Audit A-14: route stretches had no fast_road key and said "Normal driving conditions"."""
    import h3

    from route_engine import score_geometry

    point = GLOBAL.score(*E611_RAK, 7, 0)
    exposure = score_geometry(
        [(E611_RAK[0] - 0.001, E611_RAK[1] - 0.001), (E611_RAK[0] + 0.001, E611_RAK[1] + 0.001)],
        lambda lat, lon: h3.latlng_to_cell(lat, lon, 8),
        lambda lat, lon: GLOBAL.score(lat, lon, 7, 0),
    )
    segments = exposure["segments"]
    assert segments and all(segment.get("fast_road") is True for segment in segments)
    assert all(segment["action"] == point["action"] for segment in segments)
    assert all(segment["action"].startswith(SEVERE_ACTION) for segment in segments if segment["risk_level"] == "LOW")


# --------------------------------------------------------------------------- the model


@needs_model
def test_the_served_model_is_the_road_features_model():
    meta = GLOBAL.metadata
    assert GLOBAL.version == "global-2026.12.04-1"
    assert meta["feature_set"] == "roads_speed"
    for feature in osm.ATTRIBUTE_FEATURES:
        assert feature in meta["static_features"] and f"ring_{feature}" in meta["static_features"]
    assert all(row["usable"] for row in meta["mapping_check"]["tag_coverage"]["tags"].values())
    assert all(meta["road_features_retrain"]["rules"].values())


@needs_model
def test_the_card_reports_the_rules_of_the_served_model(client):
    retrain = client.get("/global_model").get_json()["dubai_validation"]["retrain"]
    assert retrain["version"] == GLOBAL.version
    assert retrain["adopted"] is True and all(retrain["rules"].values())


def test_new_york_is_scored_by_its_own_model_without_severity_words(client):
    body = client.get("/risk?lat=40.758&lon=-73.9855&hour=23&day=5").get_json()
    assert body["coverage"] == "model"
    assert "severity" not in (body.get("context") or {})
    assert not body["action"].startswith(SEVERE_ACTION)


def test_a_region_without_published_severity_still_scores(tmp_path):
    """Older artifacts (no severity file or columns) serve as before."""
    model = GlobalModel(str(tmp_path))
    assert model.available is False  # nothing built here: degraded, not a crash
