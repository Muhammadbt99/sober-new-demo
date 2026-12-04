from flask import Flask, Response, request, jsonify
from flask_cors import CORS
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
from werkzeug.middleware.proxy_fix import ProxyFix

from main import (
    get_routes, get_via_route, get_weather_ex, get_bars_ex, init_db, log_risk,
    log_route, DB_PATH, active_alerts, alert_status, alert_lock, check_weather_alerts,
    start_alert_poller, get_crash_hotspots, get_crash_hotspots_near, get_cached_route, cache_route,
    get_nearest_safe, validate_coordinates, evaluate_weather_alerts,
    evaluate_weather_alerts_ex,
    data_source_status, get_model_metrics, get_time_features,
    BARS_INDEX, CRASH_INDEX, MODULE_DIR, severity_model,
    predict_severity,
)
from features import NYC_BBOX, in_model_area
from crash_model import risk_model
from crash_model.model import action_for_band, risk_band
from crash_model.danger_types import GROUP_IDS as DANGER_GROUP_IDS, Area, DangerTypes
from route_engine import (
    departure_centre,
    RoutePlanningError,
    current_route_hint,
    departure_slots,
    haversine_m,
    plan_departures,
    name_from_guidance,
    plan_routes,
    slim_long_trip,
    tag_routes,
    uncovered_km,
    weigh_routes,
)
import context_model
import providers
import night_plan
import response_gap
import traffic
from global_model.serve import GlobalModel, design_rows, rel_dow
from severity_features import CLASS_NAMES, SEVERITY_FEATURES

import concurrent.futures
import math
import threading
import time
import os
import json
import sqlite3
import numpy as np
from datetime import datetime

HEATMAP_MAX_SPAN_DEG = 0.25
SCHEMA_VERSION = "1.0.0"
# Remembered so ``safe_route`` can tell when the provider has been replaced (a
# test double, a different backend). Waypoint alternatives talk to the real
# routing service, so they only run alongside the real provider.
_STOCK_GET_ROUTES = get_routes
# Bump when the route response changes shape so stale cached routes are not served.
ROUTE_CACHE_VERSION = "v8"
#: How long a live trip's routes and times are reused. The app asks every 3 min.
LIVE_ROUTE_TTL_S = 170.0
MODEL_METRICS = get_model_metrics()

try:
    init_db()
except Exception as exc:  # pragma: no cover - degraded start
    # The API still serves risk scores without the request log. Failing to open
    # the SQLite file must not abort the import, otherwise a read-only
    # filesystem or a bad SOBER_DB_PATH takes the whole service down.
    print(f"[app] WARNING: could not initialise the risk log at {DB_PATH} "
          f"({type(exc).__name__}: {exc}). Request logging is disabled.")
start_alert_poller(interval_minutes=30)


def _warm_up_model() -> None:
    # The first prediction in a process pays a one-off cost of over a second
    # (scikit-learn counts CPU cores by shelling out). Pay it at startup, in the
    # background, instead of on the first user's request.
    try:
        risk_model.warm_up()
    except Exception as exc:  # pragma: no cover - warm-up is best-effort
        print(f"[app] model warm-up skipped: {type(exc).__name__}: {exc}")
    try:
        if GLOBAL_MODEL is not None:
            GLOBAL_MODEL.warm_up()
            # Then every other hour of the week, so changing the hour in the
            # UAE never waits. Off with SOBER_WARM_WEEK=0 (the tests do).
            if os.environ.get("SOBER_WARM_WEEK", "1") != "0":
                GLOBAL_MODEL.warm_week()
    except Exception as exc:  # pragma: no cover - warm-up is best-effort
        print(f"[app] global model warm-up skipped: {type(exc).__name__}: {exc}")


# Off with SOBER_CONTEXT_MODEL=0: outside NYC the API then reports "no coverage"
# exactly as it did before the context estimate existed.
CONTEXT_ENABLED = os.environ.get("SOBER_CONTEXT_MODEL", "1") != "0"
# The global crash model (global_model/): learned from six cities' crash
# records (Dubai among them) and OpenStreetMap, served where a region has a feature table (the UAE).
# Places outside every region keep the context estimate. Off with
# SOBER_GLOBAL_MODEL=0.
GLOBAL_ENABLED = os.environ.get("SOBER_GLOBAL_MODEL", "1") != "0"
GLOBAL_MODEL = GlobalModel() if GLOBAL_ENABLED else None
if GLOBAL_MODEL is not None and not GLOBAL_MODEL.available:
    print(f"[app] global crash model unavailable: {GLOBAL_MODEL.error}")


def global_covers(lat, lon):
    """Is the point in a region the global crash model serves?"""
    return bool(
        GLOBAL_ENABLED
        and GLOBAL_MODEL is not None
        and GLOBAL_MODEL.available
        and not in_model_area(lat, lon)
        and GLOBAL_MODEL.region_at(lat, lon) is not None
    )


def is_global_answer(result):
    return (result.get("context") or {}).get("method") == "global_model"


#: ``coverage_reason`` of a point with no mapped road: open water or empty land.
NO_ROAD_REASON = "no_road_here"


def no_road_answer(cell):
    """The honest "nothing to score" answer: no risk band, so the app shows no signal."""
    return {
        "cell": cell,
        "coverage": "rule_based_only",
        "coverage_reason": NO_ROAD_REASON,
        "model_available": True,
        "model_version": None,
        "expected_rate": None,
        "expected_rate_per_km2_hour": None,
        "percentile": None,
        "model_points": 0,
        "nightlife_points": 0,
        "risk_score": 0,
        "risk_level": risk_band(0),
        "action": action_for_band(risk_band(0)),
        "reasons": ["No mapped road here (open water or empty land), so there is nothing to score"],
        "cell_area_km2": None,
    }


#: ``coverage_reason`` of a point in a pedestrian area: a footpath, a square or a
#: mosque courtyard with no road for cars near it (``providers.pedestrian_area``).
PEDESTRIAN_REASON = "pedestrian_area"


def pedestrian_answer(cell, walk):
    """A pedestrian area is not a road: no score, no risk band, no road reasons."""
    return {
        "cell": cell,
        "coverage": "rule_based_only",
        "coverage_reason": PEDESTRIAN_REASON,
        "model_available": True,
        "model_version": None,
        "expected_rate": None,
        "expected_rate_per_km2_hour": None,
        "percentile": None,
        "model_points": 0,
        "nightlife_points": 0,
        "risk_score": 0,
        # No band: "LOW" would read as an all-clear for a place nobody drives.
        "risk_level": "UNKNOWN",
        "action": "Nothing to score here: this is a place for people on foot, not a road.",
        "reasons": [
            "Pedestrian area: the nearest road for cars is about "
            f"{walk['car_road_m']} m away, so there is no road here to score"
        ],
        "cell_area_km2": None,
        "pedestrian": {
            "car_road_m": walk["car_road_m"],
            "walkway_m": walk["walkway_m"],
            "name": walk.get("name"),
        },
    }


def pedestrian_here(lat, lon, road=None):
    """The pedestrian-area verdict for one looked-up point, or None (``providers.pedestrian_area``).

    Only for a single point someone asked about. Never inside the NYC crash
    model, whose answer is a map cell's crash count with no road lookup, and
    never on a route, whose stretches come from a car router.
    """
    if not CONTEXT_ENABLED or in_model_area(lat, lon):
        return None
    if road is None:
        providers.road_at(lat, lon)  # cached; the verdict needs a finished lookup
    return providers.pedestrian_area(lat, lon)


#: A route that stops this far or more from the point asked for leaves a walk.
WALK_END_MIN_M = 40.0
#: How long a trip waits for its two ends' pedestrian checks, counted from the
#: request's start. They run while the routers work, so usually cost nothing.
WALK_END_DEADLINE_S = 4.0
#: Inside a pedestrian end's "no car road" circle a route point is walked. The
#: circle's radius is the distance to the nearest car road, less this much for
#: where the router and OpenStreetMap draw that road a little apart.
WALK_EDGE_TOLERANCE_M = 15.0


def trip_walk_areas(origin, destination):
    """Start the pedestrian checks of a trip's two ends; returns a function that waits for them.

    The function returns ``{point: verdict}`` for the ends that are pedestrian
    areas (``providers.pedestrian_area``); an unanswered check counts as not.
    """
    started = time.time()
    futures = {point: _PREFETCH.submit(pedestrian_here, point[0], point[1]) for point in {origin, destination}}
    answer: dict = {}

    def result():
        if not answer.get("done"):
            concurrent.futures.wait(futures.values(), timeout=max(0.0, WALK_END_DEADLINE_S - (time.time() - started)))
            areas = {}
            for point, future in futures.items():
                try:
                    verdict = future.result() if future.done() else None
                except Exception:  # noqa: BLE001 - an unanswered check leaves the trip as it was
                    verdict = None
                if verdict:
                    areas[point] = verdict
            answer.update(done=True, areas=areas, finished=all(future.done() for future in futures.values()))
        return answer["areas"]

    # False when a check was still running at the deadline: the trip is then
    # scored without it and not kept as complete, so the next ask tries again.
    result.finished = lambda: answer.get("finished", True)
    return result


def walked_at(areas):
    """``(lat, lon) -> bool``: is a route point inside a pedestrian end's "no car road" circle?

    The nearest car road to the end is ``car_road_m`` away, so no car road comes
    nearer to it than that: a route point nearer than that is on a walkway.
    """
    circles = [
        (lat, lon, verdict["car_road_m"] - WALK_EDGE_TOLERANCE_M) for (lat, lon), verdict in areas.items()
    ]

    def inside(lat, lon):
        return any(haversine_m(lat, lon, clat, clon) < radius for clat, clon, radius in circles)

    return inside


def mark_walk_ends(routes, origin, destination, areas):
    """Say how far each route is walked at an end that is a pedestrian area.

    Some routers stop at the last road a car can use (OSRM: 227 m short of the
    Kaaba); others draw on into the pedestrian area (TomTom: to 4 m from it),
    and that part is scored as walked (``walk_length_m``). Either way,
    ``walk_from_origin_m`` and ``walk_to_destination_m`` give the distance on
    foot: the walked stretches at that end plus any gap to the point asked for.
    """
    for route in routes:
        geometry = route.get("geometry") or []
        segments = route.get("segments") or []
        if len(geometry) < 2:
            continue
        for key, point, end, ordered in (
            ("walk_from_origin_m", origin, geometry[0], segments),
            ("walk_to_destination_m", destination, geometry[-1], list(reversed(segments))),
        ):
            if point not in areas:
                continue
            walked = 0.0
            for segment in ordered:
                if not segment.get("on_foot"):
                    break
                walked += float(segment.get("length_m") or 0.0)
            gap = haversine_m(point[0], point[1], end[0], end[1])
            total = walked + gap
            if walked > 0 or gap >= WALK_END_MIN_M:
                route[key] = round(total)


def nothing_here(lat, lon, hint, lookup_road, road=None):
    """True when a point is open water or empty land: no road, nothing to score.

    A point on a real route is always scored. Inside the UAE the global model's
    table holds every cell with a mapped road (and its neighbours), so a point
    the table does not reach has none. Elsewhere a point must be off the land map
    and have no road: the land map alone is too coarse at the coast. A bulk caller
    has only the road it sampled nearby; a single point needs a finished empty
    lookup, because a failed lookup proves nothing.
    """
    if hint:
        return False
    if (
        providers.country_offline(lat, lon) == "AE"
        and GLOBAL_ENABLED and GLOBAL_MODEL is not None and GLOBAL_MODEL.available
    ):
        return True
    if providers.on_land(lat, lon) is not False:
        return False
    if not lookup_road:
        return not road
    if road == {}:
        # The caller's lookup came back empty, maybe unfinished: ask once (cached when done).
        providers.road_at(lat, lon)
    return providers.no_road_found(lat, lon)


# Started once both models exist (the warm-up uses them).
threading.Thread(target=_warm_up_model, name="model-warm-up", daemon=True).start()

# This machine's resolver drops out for a minute at a time; reuse the last good
# address rather than fail every provider at once.
providers.install_dns_fallback()
providers.warm_up_dns()
# Background lookups that overlap with routing (nightlife venues for a trip).
_PREFETCH = concurrent.futures.ThreadPoolExecutor(max_workers=16, thread_name_prefix="prefetch")
# A trip box larger than this is not worth downloading every venue for.
TRIP_VENUE_MAX_KM2 = 900.0
NIGHTLIFE_RADIUS_M = 1000.0
# How long a route request waits for nightlife, counted from its start. The
# lookups overlap with routing, so within this they usually cost nothing extra;
# past it the trip is scored without nightlife (and not cached).
NIGHTLIFE_ROUTE_BUDGET_S = 4.5


def _trip_venues(origin, destination):
    """Every nightlife venue around a trip (``providers.VenueGrid``), or None.

    The box is the trip's, widened for alternatives that swing wide and for the
    1 km counting radius. None when no Overpass server covers the region or
    answers in time, or when the box is too big to fetch.
    """
    (olat, olon), (dlat, dlon) = origin, destination
    mid_lat = (olat + dlat) / 2.0
    pad_lat = max(0.025, 0.25 * max(abs(dlat - olat), abs(dlon - olon))) + 0.009
    pad_lon = pad_lat / max(0.2, math.cos(math.radians(mid_lat)))
    south, north = min(olat, dlat) - pad_lat, max(olat, dlat) + pad_lat
    west, east = min(olon, dlon) - pad_lon, max(olon, dlon) + pad_lon
    area_km2 = (north - south) * 111.32 * (east - west) * 111.32 * math.cos(math.radians(mid_lat))
    if area_km2 > TRIP_VENUE_MAX_KM2:
        return None
    return providers.nightlife_venues((south, west, north, east))


def score_point(lat, lon, hour, day_of_week, *, weather=None, bars=None, road=None,
                country=None, weather_detail=None, lookup_road=True):
    """The crash model where it covers the point, a labelled estimate elsewhere.

    Inside the NYC bounding box an uncovered cell (a river, a park) keeps the
    honest "no coverage" answer. In a region the global crash model serves (the
    UAE) the answer is that model's. Elsewhere ``context_model`` estimates risk
    from road, time, weather, nightlife and the country's road-death rate. On a
    route the router's speed and junction density stand in for the road class.
    """
    result = risk_model.score(lat, lon, hour, day_of_week, weather=weather, bars=bars)
    if result.get("coverage") != "rule_based_only" or in_model_area(lat, lon):
        return result
    # One point asked about (not a route stretch or a map tile): a footpath or a
    # square far from any car road is not a road, whichever model covers it.
    if lookup_road and current_route_hint(lat, lon) is None:
        walk = pedestrian_here(lat, lon, road)
        if walk:
            return pedestrian_answer(result.get("cell"), walk)
    # A region the global crash model serves: a learned answer, offline.
    if global_covers(lat, lon):
        learned = GLOBAL_MODEL.score(lat, lon, hour, day_of_week, road=road)
        if learned is not None:
            return learned
    if not CONTEXT_ENABLED:
        return result
    hint = current_route_hint(lat, lon) or {}
    if lookup_road:
        if road is None and not hint:
            road = providers.road_at(lat, lon)
        if country is None:
            country = (road or {}).get("country") or providers.country_at(lat, lon)
        if weather_detail is None:
            weather_detail = providers.current_weather(lat, lon)
    else:
        # Bulk scoring (a heatmap, a route): everything was fetched once by the
        # caller. Never look anything up per point here.
        country = country or (road or {}).get("country")
    if nothing_here(lat, lon, hint, lookup_road, road):
        return no_road_answer(result.get("cell"))
    return context_model.estimate(
        lat, lon, hour, day_of_week,
        cell=result.get("cell"),
        weather=weather_detail,
        bars=bars,
        road=road,
        country=country,
        speed_kmh=hint.get("speed_kmh"),
        junctions_per_km=hint.get("junctions_per_km"),
        maneuvers=hint.get("maneuvers"),
    )


# How long a location waits for its live conditions. Free providers can stall
# for many seconds (throttling, overload); past this the answer goes out
# without what is missing, and the lookups finish in the background so the
# next request for the place finds them cached.
CONDITIONS_DEADLINE_S = 3.0


def _conditions(lat, lon):
    """Weather, nightlife and (outside NYC) the road at a point, fetched together."""
    weather_future = _PREFETCH.submit(get_weather_ex, lat, lon)
    # The global model counts nightlife from its own OpenStreetMap extract.
    offline_region = global_covers(lat, lon)
    bars_future = None if offline_region else _PREFETCH.submit(get_bars_ex, lat, lon)
    road_future = None if in_model_area(lat, lon) else _PREFETCH.submit(providers.road_at, lat, lon)
    pending = [f for f in (weather_future, bars_future, road_future) if f is not None]
    concurrent.futures.wait(pending, timeout=CONDITIONS_DEADLINE_S)

    def ready(future, fallback):
        if future is None or not future.done():
            return fallback
        try:
            return future.result()
        except Exception:  # noqa: BLE001 - a failed optional lookup is "unavailable"
            return fallback

    weather, weather_source = ready(weather_future, ((20, 0, 0), "fallback"))
    bars, bars_source = (None, "offline") if offline_region else ready(bars_future, (0, "fallback"))
    road = ready(road_future, None)
    return weather, weather_source, bars, bars_source, road


#: What kind of injury crash is over-represented in a modelled cell at an hour
#: (crash_model/danger_types.py). Explains the score; never changes it.
DANGER_TYPES = DangerTypes()
DANGER_TYPES_GROUPS = list(DANGER_GROUP_IDS)


def danger_profile(result, hour, day_of_week, *, compact=False):
    """The danger-type profile of a scored point, or None.

    Only inside the crash model: the shares come from NYC crash records, so a
    river, Newark or London has none rather than a borrowed one.
    """
    if result.get("coverage") != "model" or not DANGER_TYPES.available:
        return None
    area = area_for_cell(result.get("cell"))
    if area is None:
        return None
    return DANGER_TYPES.profile(
        area, hour, day_of_week, result.get("expected_rate"), compact=compact
    )


def _text(value):
    if value is None or (isinstance(value, float) and math.isnan(value)):
        return None
    text = str(value).strip()
    return None if text in ("", "nan", "UNKNOWN") else text


def area_for_cell(cell):
    """The neighbourhood (2020 NTA) and borough of a modelled cell, or None."""
    cells = risk_model.cells
    if not cell or cells is None or cell not in cells.index:
        return None
    row = cells.loc[cell]
    return Area(
        nta=_text(row.get("nta_code")),
        nta_name=_text(row.get("nta_name")),
        borough=_text(row.get("borough")),
    )


def place_for(lat, lon, result):
    """A human name for a scored point, without another network call.

    Inside the model: the cell's 2020 neighbourhood (NTA) and borough. Outside
    NYC: the road and country the global estimate already looked up. A river or
    park beside the city borrows the nearest neighbourhood ("Near ..."). None
    when nothing nearby has a name; the app then shows coordinates.
    """
    coverage = result.get("coverage")
    if result.get("coverage_reason") == PEDESTRIAN_REASON:
        name = (result.get("pedestrian") or {}).get("name")
        return {"name": name or "Pedestrian area", "area": "Pedestrian area" if name else None, "source": "walkway"}
    if coverage == "model":
        info = risk_model.cell_info(result.get("cell"))
        if info and info.get("name"):
            return {"name": info["name"], "area": info.get("borough"), "source": "neighbourhood"}
    if coverage == "context":
        context = result.get("context") or {}
        road, country = context.get("road_name"), context.get("country_name")
        if road or country:
            return {
                "name": road or country,
                "area": country if road else None,
                "source": "road" if road else "country",
            }
        return None
    near = risk_model.nearest_cell_info(lat, lon) if risk_model.available else None
    if near:
        return {"name": f"Near {near['name']}", "area": near.get("borough"), "source": "nearest_neighbourhood"}
    return None

app = Flask(__name__)
# X-Forwarded-For is whatever the sender types unless a proxy we run overwrites
# it. Trusting it by default let anyone pick a fresh rate-limit bucket per
# request, so it is believed only for the number of proxies we say are in front.
try:
    TRUSTED_PROXY_HOPS = max(0, int(os.environ.get("TRUSTED_PROXY_HOPS") or 0))
except ValueError:
    TRUSTED_PROXY_HOPS = 0
if TRUSTED_PROXY_HOPS:
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=TRUSTED_PROXY_HOPS)

cors_origins = os.environ.get(
    "CORS_ORIGINS", "http://localhost:8080,http://127.0.0.1:8080"
).strip()
if cors_origins == "*":
    cors_origins = "*"
else:
    cors_origins = [o.strip() for o in cors_origins.split(",") if o.strip()]
CORS(app, origins=cors_origins, expose_headers=["Content-Type"])

limiter = Limiter(
    get_remote_address,
    app=app,
    default_limits=["120/minute"],
    storage_uri=os.environ.get("RATE_LIMIT_STORAGE", "memory://"),
    enabled=os.environ.get("RATE_LIMIT_ENABLED", "1") != "0",
)

# The map scrubs the hour and pans, so the heatmap needs a much higher budget
# than a one-shot API. Keep the limit in one place so the regression test can
# derive its request count instead of hard-coding it.
HEATMAP_RATE_LIMIT = "60/minute"


@app.after_request
def attach_schema_version(response):
    """Every JSON response carries the contract version, including errors."""
    # A body that already names its version (the large /surface payload does)
    # is left alone: parsing and re-dumping 1,120 cells cost ~200 ms.
    if response.is_json and b'"schema_version"' not in response.get_data():
        payload = response.get_json(silent=True)
        if isinstance(payload, dict) and "schema_version" not in payload:
            payload["schema_version"] = SCHEMA_VERSION
            response.set_data(json.dumps(payload))
            response.headers["Content-Length"] = str(len(response.get_data()))
    return response


def error(message, status=400):
    return jsonify({"error": message}), status


def parse_coords(lat_key="lat", lon_key="lon"):
    """Return ((lat, lon), None) or (None, error_response)."""
    lat = request.args.get(lat_key)
    lon = request.args.get(lon_key)
    if lat is None or lon is None:
        return None, error(f"Missing required parameters: {lat_key}, {lon_key}")
    ok, message = validate_coordinates(lat, lon)
    if not ok:
        return None, error(message)
    return (float(lat), float(lon)), None


def parse_int_arg(name, default, minimum, maximum):
    raw = request.args.get(name, default)
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return None, error(f"{name} must be an integer")
    return max(minimum, min(maximum, value)), None


def parse_count_arg(name, default, minimum, maximum):
    """Like parse_int_arg, but a negative value is rejected instead of clamped.

    Clamping a negative count or radius answers a different question than
    the one that was asked (and can return an empty result that looks like
    "nothing is nearby").
    """
    raw = request.args.get(name, default)
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return None, error(f"{name} must be an integer")
    if value < 0:
        return None, error(f"{name} must not be negative")
    return max(minimum, min(maximum, value)), None


def parse_time_args():
    """Parse optional client-local time overrides.

    ``hour`` is 0-23 and ``day`` is 0 (Monday) through 6 (Sunday).  When both
    are omitted the server clock is used.
    """
    raw_hour = request.args.get("hour")
    raw_day = request.args.get("day")
    if raw_hour is None and raw_day is None:
        return (None, None), None

    hour = day = None
    if raw_hour is not None:
        try:
            hour = int(raw_hour)
        except (TypeError, ValueError):
            return None, error("hour must be an integer between 0 and 23")
        if not 0 <= hour <= 23:
            return None, error("hour must be between 0 and 23")

    if raw_day is not None:
        try:
            day = int(raw_day)
        except (TypeError, ValueError):
            return None, error("day must be an integer between 0 (Monday) and 6 (Sunday)")
        if not 0 <= day <= 6:
            return None, error("day must be between 0 (Monday) and 6 (Sunday)")

    return (hour, day), None


STATS_CACHE_EXPIRY = 60
_stats_cache = {"data": None, "time": 0.0}


@app.route("/health")
def health():
    deep = request.args.get("deep") in ("1", "true", "yes")
    # Read from the router itself, so the list cannot drift from what is served.
    endpoints = sorted(
        {rule.rule for rule in app.url_map.iter_rules() if rule.endpoint != "static"}
    )
    checks = data_source_status(deep=deep)
    checks["global_model"] = (
        GLOBAL_MODEL.health() if GLOBAL_MODEL is not None
        else {"available": False, "error": "switched off (SOBER_GLOBAL_MODEL=0)", "regions": {}}
    )
    checks["danger_types"] = {
        "available": DANGER_TYPES.available,
        "version": getattr(DANGER_TYPES, "version", None),
        "error": DANGER_TYPES.error,
        "validated": [
            group for group, spec in (DANGER_TYPES.meta.get("groups") or {}).items()
            if spec.get("status") == "validated"
        ],
    }
    return jsonify({
        "status": "ok",
        "endpoints": endpoints,
        "endpoint_count": len(endpoints),
        "coverage": {"bounding_box": list(NYC_BBOX), "model_area": "New York City"},
        "checks": checks,
    })


@app.route("/risk", methods=["GET"])
def risk():
    coords, err = parse_coords()
    if err:
        return err
    lat, lon = coords

    time_override, err = parse_time_args()
    if err:
        return err
    hour_override, day_override = time_override
    hour, day_of_week, is_weekend = get_time_features(
        hour=hour_override, day=day_override
    )

    (temperature, rain, wind_speed), weather_source, bars, bars_source, road = _conditions(lat, lon)

    result = score_point(
        lat,
        lon,
        hour,
        day_of_week,
        weather=(temperature, rain, wind_speed),
        bars=bars,
        road=road if road is not None else {},
    )
    learned = is_global_answer(result)
    if learned:
        bars, bars_source = result.get("bars", 0), "offline"

    warnings = []
    if weather_source == "fallback":
        warnings.append("Live weather unavailable - the model used a missing-value path")
    elif weather_source == "stale":
        warnings.append("Weather refresh failed - using the last cached reading")
    if bars_source == "fallback":
        warnings.append("Nightlife data unavailable - bars treated as 0")
    if result["coverage"] == "context" and learned:
        warnings.append(
            "Outside the NYC crash model: scored by the global crash model, which "
            "learned from six cities' crash records, including Dubai's"
        )
    elif result["coverage"] == "context":
        warnings.append(
            "Outside the NYC crash model: this is an estimate from road, time, "
            "weather, nightlife and country data, not a trained crash model"
        )
    elif result["coverage"] != "model" and result.get("coverage_reason") != PEDESTRIAN_REASON:
        warnings.append(
            "No learned crash surface for this location - model points are unavailable"
        )

    log_risk(
        "/risk", hour, is_weekend,
        result["risk_score"], result["risk_level"],
        bars, result["expected_rate"] or 0.0,
        temperature, rain, wind_speed,
    )

    return jsonify({
        "risk_score": result["risk_score"],
        "risk_level": result["risk_level"],
        "reasons": result["reasons"],
        "action": result["action"],
        "risk_breakdown": {
            "model": result["model_points"],
            "nightlife": result["nightlife_points"],
            "total": result["risk_score"],
            "model_max": 60,
            "nightlife_max": 40,
            "percentile": result["percentile"],
            "expected_rate": result["expected_rate"],
            "expected_rate_per_km2_hour": result["expected_rate_per_km2_hour"],
        },
        "expected_rate": result["expected_rate"],
        "expected_rate_per_km2_hour": result["expected_rate_per_km2_hour"],
        "percentile": result["percentile"],
        "model_points": result["model_points"],
        "nightlife_points": result["nightlife_points"],
        "model_version": result["model_version"],
        "cell": result["cell"],
        "place": place_for(lat, lon, result),
        "danger_types": danger_profile(result, hour, day_of_week),
        "local_time": {
            "hour": hour,
            "day_of_week": day_of_week,
            "is_weekend": bool(is_weekend),
        },
        "coverage": result["coverage"],
        "coverage_reason": result["coverage_reason"],
        "context": result.get("context"),
        # A pedestrian area: how far the nearest car road and walkway are.
        "pedestrian": result.get("pedestrian"),
        "data_quality": {
            "model": "live" if result["model_available"] else "unavailable",
            "weather": weather_source,
            "bars": bars_source,
        },
        "warnings": warnings,
        "features": {
            "hour": hour,
            "day_of_week": day_of_week,
            "is_weekend": bool(is_weekend),
            "latitude": lat,
            "longitude": lon,
            "temperature": temperature,
            "rain": rain,
            "wind_speed": wind_speed,
            "bars": bars,
            "cell": result["cell"],
        },
    })


#: No route is half scored, so none can be called safer than another.
NO_FAIR_COMPARISON = (
    "No route can be called safer: most of each route is outside the crash "
    "model's coverage, where no crashes are counted, so their crash exposure "
    "cannot be compared fairly"
)


def _unranked_sentence(routes: list[dict]) -> str:
    """Which roads were left out of the safety ranking, and why, in one line."""
    km = sorted(uncovered_km(route) for route in routes)
    if len(km) == 1:
        return (
            f"One route is not ranked on safety: {km[0]:.1f} km of it is outside "
            "the crash model's coverage, where no crashes are counted"
        )
    amount = f"{km[0]:.1f} km" if f"{km[0]:.1f}" == f"{km[-1]:.1f}" else f"{km[0]:.1f} to {km[-1]:.1f} km"
    return (
        f"{len(km)} routes are not ranked on safety: {amount} of each is outside "
        "the crash model's coverage, where no crashes are counted"
    )


def _coverage_fair_text(routes, best, fastest, measure, text, reduction, reduction_percent):
    """The recommendation's text and saving, with no claim built on unscored distance.

    ``text`` and the saving were worked out on crash exposure alone. A saving
    is only claimed when both the pick and the fastest route are ranked; roads
    left out of the ranking are named in the text.
    """
    unranked = [route for route in routes if not route.get("exposure_compared", True)]
    if not unranked:
        return text, reduction, reduction_percent
    ranked = [route for route in routes if route.get("exposure_compared", True)]
    if not ranked:
        return NO_FAIR_COMPARISON, 0.0, 0.0
    if not best.get("exposure_compared", True):
        # Only with traffic: the fastest stays the pick when it cannot be compared.
        return (
            "Fastest route recommended on time alone: "
            f"{uncovered_km(best):.1f} km of it is outside the crash model's coverage, "
            "where no crashes are counted, so it cannot be compared on safety",
            0.0,
            0.0,
        )
    if len(ranked) == 1:
        text = "Only the recommended route can be ranked on safety"
        reduction, reduction_percent = 0.0, 0.0
    elif not fastest.get("exposure_compared", True):
        text = f"{best['route_type'].title()} route has the lowest {measure} of the routes the crash model can compare"
        reduction, reduction_percent = 0.0, 0.0
    return f"{text}. {_unranked_sentence(unranked)}", reduction, reduction_percent


def _close_call_text(other: dict, fastest: dict, measure: str) -> str:
    """The advice when a slower route sits near the line where it is worth it (H-1)."""
    base = fastest["expected_crashes_total"]
    cut = (base - other["expected_crashes_total"]) / base * 100.0 if base > 0 else 0.0
    extra = (other["duration_min"] or 0) - (fastest["duration_min"] or 0)
    name = "another" if other["route_type"] in ("alternative", "detour") else f"the {other['route_type']}"
    minutes = (
        "under a minute more" if extra < 1
        else "1 more minute" if round(extra) == 1
        else f"{extra:.0f} more minutes"
    )
    return (
        f"Close call: {name} route has {cut:.0f}% less {measure} than the fastest "
        f"for {minutes}. That is about the line where the extra time is worth it, "
        "so either road is a fair choice"
    )


@app.route("/safe_route", methods=["GET"])
@limiter.limit("60/minute")
def safe_route():
    origin, err = parse_coords("olat", "olon")
    if err:
        return error(f"Invalid origin: {err[0].get_json()['error']}", 400)
    destination, err = parse_coords("dlat", "dlon")
    if err:
        return error(f"Invalid destination: {err[0].get_json()['error']}", 400)

    origin_lat, origin_lon = origin
    dest_lat, dest_lon = destination

    time_override, err = parse_time_args()
    if err:
        return err
    hour_override, day_override = time_override
    hour, day_of_week, is_weekend = get_time_features(
        hour=hour_override, day=day_override
    )

    # With live=1 or a date the answer uses traffic. Without them it never calls
    # the traffic service: the plain answer stays free and offline-testable.
    live = request.args.get("live") == "1"
    date = request.args.get("date")
    if date and not live:
        try:
            datetime.strptime(date, "%Y-%m-%d")
        except ValueError:
            return error("date must be YYYY-MM-DD", 400)
    wants_traffic = live or bool(date)
    depart = traffic.depart_for(live, date, hour) if wants_traffic else None

    route_id = (f"{round(origin_lat, 3)}_{round(origin_lon, 3)}_"
                f"{round(dest_lat, 3)}_{round(dest_lon, 3)}_"
                f"{hour}_{day_of_week}")
    cache_key = f"{route_id}:{depart or 'plain'}:{ROUTE_CACHE_VERSION}"
    cached = get_cached_route(cache_key)
    # Live traffic goes stale in minutes. A question about a route already on
    # screen keeps the list it was asked about.
    keep = request.environ.get("sober.keep_route")
    fresh = cached is not None and cached.get("complete", True) and (
        not live or time.time() - cached["last_updated"] < LIVE_ROUTE_TTL_S
    )
    if cached and (keep or fresh):
        return jsonify(cached["routes"])

    # Outside NYC, nightlife for the whole trip is fetched while the router
    # works: every venue in the trip's box (counted per stretch), and one count
    # halfway along as the fallback. Both start now so their waits overlap.
    # A trip inside a global-model region counts nightlife offline: nothing to fetch.
    global_trip = global_covers(origin_lat, origin_lon) and global_covers(dest_lat, dest_lon)
    outside_trip = CONTEXT_ENABLED and not global_trip and not (
        in_model_area(origin_lat, origin_lon) and in_model_area(dest_lat, dest_lon)
    )
    nightlife_deadline = time.time() + NIGHTLIFE_ROUTE_BUDGET_S
    # Is either end a pedestrian area (the Haram, a square)? Asked while the routers work.
    walk_areas = trip_walk_areas((origin_lat, origin_lon), (dest_lat, dest_lon))
    trip_venues = (
        _PREFETCH.submit(_trip_venues, (origin_lat, origin_lon), (dest_lat, dest_lon))
        if outside_trip else None
    )
    trip_count = (
        _PREFETCH.submit(get_bars_ex, (origin_lat + dest_lat) / 2.0, (origin_lon + dest_lon) / 2.0)
        if outside_trip else None
    )

    def venue_grid():
        if trip_venues is None:
            return None
        try:
            return trip_venues.result(timeout=max(0.0, nightlife_deadline - time.time()))
        except Exception:  # noqa: BLE001 - nightlife falls back to one count
            return None

    def trip_level_bars():
        if trip_count is None:
            return get_bars_ex((origin_lat + dest_lat) / 2.0, (origin_lon + dest_lon) / 2.0)
        try:
            return trip_count.result(timeout=max(0.0, nightlife_deadline - time.time()))
        except Exception:  # noqa: BLE001 - no nightlife data for this trip
            return 0, "fallback"

    def score_factory(mid_lat, mid_lon):
        (temperature, rain, wind_speed), weather_source = get_weather_ex(
            mid_lat, mid_lon
        )
        # The offline nightlife index only covers NYC. Elsewhere one live lookup
        # halfway along the trip stands for every route of it.
        outside = not in_model_area(mid_lat, mid_lon)
        in_region = global_covers(mid_lat, mid_lon)
        bars_available = in_region or (
            BARS_INDEX is not None and getattr(BARS_INDEX, "available", False) and not outside
        )
        estimated = outside and not in_region
        country = providers.country_at(mid_lat, mid_lon) if estimated else None
        weather_detail = providers.current_weather(mid_lat, mid_lon) if estimated else None
        fixed_bars = None
        bars_source = "offline" if bars_available else None
        grid = None if bars_available else venue_grid()
        if grid is not None:
            bars_source = "live"
        elif not bars_available:
            # No venue list: one count halfway along stands for the whole trip.
            fixed_bars = trip_level_bars()
            bars_source = fixed_bars[1]

        def score_at(lat, lon):
            if in_region:
                # The global model counts its own nightlife; never a live lookup.
                bars, source = None, "offline"
            elif grid is not None and grid.covers(lat, lon, NIGHTLIFE_RADIUS_M):
                bars, source = grid.count(lat, lon, NIGHTLIFE_RADIUS_M), "live"
            elif grid is not None:
                # A detour beyond the downloaded box: one count for the trip.
                bars, source = trip_level_bars()
            elif fixed_bars is not None:
                bars, source = fixed_bars
            else:
                bars, source = get_bars_ex(lat, lon)
            result = score_point(
                lat,
                lon,
                hour,
                day_of_week,
                weather=(temperature, rain, wind_speed),
                bars=bars,
                country=country,
                weather_detail=weather_detail,
                lookup_road=False,
            )
            result["_bars_source"] = source
            # Per stretch: which kinds of crash are over-represented there now.
            result["danger_types"] = danger_profile(result, hour, day_of_week, compact=True)
            return result

        if GLOBAL_ENABLED and GLOBAL_MODEL is not None:
            score_at.prepare = GLOBAL_MODEL.prepare_points
        # Where the route runs on into a pedestrian area at either end, it is walked (H-3).
        areas = walk_areas()
        if areas:
            score_at.on_foot = walked_at(areas)

        return score_at, {
            "weather": weather_source,
            "bars": bars_source or "offline",
            "temperature": temperature,
            "rain": rain,
            "wind_speed": wind_speed,
        }

    # Extra, road-snapped alternatives through waypoints beside the fastest
    # route. Skipped when the provider has been swapped out, and switchable off.
    via_provider = (
        get_via_route
        if get_routes is _STOCK_GET_ROUTES
        and os.environ.get("SOBER_VIA_ALTERNATIVES", "1") != "0"
        else None
    )

    def routes_with_traffic(olat, olon, dlat, dlon):
        """The routers' roads plus TomTom's, and TomTom alone if the routers are down."""
        options = traffic.route_options((olat, olon), (dlat, dlon), depart)
        try:
            raw, source = get_routes(olat, olon, dlat, dlon)
        except Exception:  # noqa: BLE001 - TomTom may still have an answer
            if not options:
                raise
            return options, "tomtom"
        if not raw:
            return options, "tomtom" if options else source
        return list(raw) + options, source

    try:
        plan = plan_routes(
            routes_with_traffic if wants_traffic else get_routes,
            (origin_lat, origin_lon),
            (dest_lat, dest_lon),
            score_factory,
            risk_model.cell_for,
            model_version=risk_model.info.version if risk_model.info else None,
            via_provider=via_provider,
        )
    except RoutePlanningError as exc:
        return error(str(exc), exc.status)

    scored_routes = plan.routes
    traffic_status = None
    untimed_roads = 0
    if wants_traffic:
        timed = traffic.route_times(scored_routes, date=date, hour=hour, live=live)
        dropped = set(timed.get("dropped") or ()) if timed["available"] else set()
        if dropped and all(
            route.get("synthetic") for index, route in enumerate(scored_routes) if index not in dropped
        ):
            # Only nudged copies were timed: no real road has a traffic time.
            timed = {"available": False, "reason": "The traffic service timed a different road"}
            dropped = set()
        traffic_status = {key: value for key, value in timed.items() if key not in ("routes", "dropped")}
        if timed["available"]:
            for item in timed["routes"]:
                route = scored_routes[item["route_index"]]
                route["duration_min"] = item["traffic_min"]
                route["traffic_min_added"] = round(max(0.0, item["traffic_min"] - item["no_traffic_min"]), 1)
                # English street names from the same call (Dubai's routers answer in Arabic).
                if item.get("streets"):
                    name_from_guidance(route.get("segments", []), item["streets"], item["length_m"])
            # A road TomTom could not follow has no traffic time. It leaves the
            # list, so every road left is timed the same way.
            if dropped:
                scored_routes = [route for index, route in enumerate(scored_routes) if index not in dropped]
                untimed_roads = len(dropped)
            tag_routes(scored_routes)
        else:
            # Nothing was timed, so the routers' roads show empty-road times.
            # TomTom's own roads arrived with traffic times: beside the others
            # they would compare two different things, so they leave the list
            # unless they are all there is (a nudged copy of one is not a
            # router's road: it borrows that road's time).
            routed = any(
                not route.get("live_reroute") and not route.get("synthetic") for route in scored_routes
            )
            plain = [route for route in scored_routes if not route.get("live_reroute")]
            if routed and len(plain) < len(scored_routes):
                scored_routes = plain
                tag_routes(scored_routes)
        scored_routes = slim_long_trip(scored_routes)

    for route in scored_routes:
        context = route.pop("context", {})
        route["data_quality"] = {**route.get("data_quality", {}), **context}
        route["bars"] = route.get("data_quality", {}).get("bars")
        # If something goes wrong on this road, how far away is help? Information only.
        route["help"] = response_gap.route_help(route.get("segments", []), help_region, HOSPITALS.region)
    # Car roads stop short of a pedestrian area (the Haram, a square, a park):
    # the rest is on foot. Said on the route, never scored (H-3).
    mark_walk_ends(scored_routes, (origin_lat, origin_lon), (dest_lat, dest_lon), walk_areas())

    coverage_values = {route["coverage"] for route in scored_routes}
    if coverage_values == {"model"}:
        coverage = "model"
    elif coverage_values == {"context"}:
        coverage = "context"
    elif coverage_values & {"model", "mixed"}:
        coverage = "mixed"
    else:
        coverage = "rule_based_only"

    # Two lists. ``warnings`` is for the person planning the trip: what the
    # answer is missing. ``diagnostics`` is how the list of roads was put
    # together (copies dropped, detours tried), which the app keeps behind
    # "How this was worked out". Each line is said once.
    diagnostics = list(dict.fromkeys(plan.warnings))
    warnings = []
    if untimed_roads:
        # How the list was put together, not something the driver must act on.
        diagnostics.append(
            "A road was left out because the traffic service could not time it"
            if untimed_roads == 1
            else f"{untimed_roads} roads were left out because the traffic service could not time them"
        )
    weather_sources = {
        route["data_quality"].get("weather") for route in scored_routes
    }
    if "fallback" in weather_sources:
        warnings.append("Live weather unavailable - missing-value path")
    if "stale" in weather_sources:
        warnings.append("Weather refresh failed - cached readings were used")
    bars_sources = {route["data_quality"].get("bars") for route in scored_routes}
    if "fallback" in bars_sources:
        warnings.append("Nightlife data unavailable for part of this trip - counted as none")
    learned_trip = any(
        segment.get("method") == "global_model"
        for route in scored_routes
        for segment in route.get("segments", [])
    )
    # Which model scored the trip is a fact about the answer, not a fault in it:
    # a note, shown calmly. In a Dubai pitch a yellow "outside the model"
    # warning on every UAE trip read as if Dubai were the fallback.
    notes = []
    if coverage == "context" and learned_trip:
        notes.append(
            "Scored by the global crash model, which learned from six cities' crash "
            "records, Dubai Police's among them. It ranks roads and hours against each "
            "other; it does not count crashes"
        )
    elif coverage == "context":
        warnings.append(
            "Outside the crash models: route risk is an estimate from routed "
            "speed, junctions, time, weather, nightlife and the country's road-death rate"
        )
    elif coverage != "model":
        warnings.append(
            "Part of this route is outside the model's training coverage; "
            "uncovered distance has no crash points"
        )
    if plan.detour_synthesis["attempted"]:
        if plan.detour_synthesis["scored_count"]:
            diagnostics.append(
                f"Synthesized {plan.detour_synthesis['scored_count']} detour "
                "candidate(s) because the provider returned fewer than two "
                "distinct routes"
            )
        else:
            diagnostics.append(
                "Fewer than two distinct routes were returned and no synthetic "
                "detour could be scored"
            )

    # Without traffic the plain answer keeps its old meaning: lowest risk first.
    # With it, a slower road near the line is a close call, not a verdict (H-1).
    recommended_index, close_call_index = weigh_routes(scored_routes) if wants_traffic else (0, None)
    best = scored_routes[recommended_index]
    fastest = next(
        (route for route in scored_routes if route.get("is_fastest")),
        scored_routes[0],
    )
    reduction = fastest["expected_crashes_total"] - best["expected_crashes_total"]
    reduction_percent = (
        reduction / fastest["expected_crashes_total"] * 100.0
        if fastest["expected_crashes_total"] > 0
        else 0.0
    )
    detour = plan.detour_synthesis
    estimated = coverage == "context"
    # Outside the trained area the totals are relative-risk units, not crash
    # counts, so say "estimated risk" and quote the percentage only.
    measure = "estimated risk" if estimated else "crash exposure"
    amount = (
        f"{reduction_percent:.1f}%" if estimated
        else f"{reduction:.4f} ({reduction_percent:.1f}%)"
    )
    if detour["attempted"] and detour["scored_count"]:
        if detour["improved"]:
            text = (
                f"A sketched detour around the riskiest stretch cuts {measure} by "
                f"{amount} versus the fastest route. It is drawn beside the road, "
                "not checked against real streets"
            )
        else:
            text = (
                "No sketched detour around the riskiest stretch reduced crash "
                "exposure; the fastest route remains the lowest-exposure option"
            )
    elif len(scored_routes) > 1:
        if reduction <= 1e-9:
            text = "The fastest route is also the lowest-exposure route"
        else:
            text = (
                f"{best['route_type'].title()} route reduces {measure} by "
                f"{amount} versus the fastest route"
            )
    else:
        text = "Only one route is available; there is no alternative to compare"

    if wants_traffic and len(scored_routes) > 1:
        if best is fastest and close_call_index is not None:
            text = _close_call_text(scored_routes[close_call_index], fastest, measure)
        elif best is fastest:
            text = (
                "The fastest route is also the lowest-exposure route"
                if fastest["is_safest"]
                else "Take the fastest route: the safer roads do not save enough risk for the time"
            )
        else:
            extra = (best["duration_min"] or 0) - (fastest["duration_min"] or 0)
            text = (
                f"Worth the extra time: {reduction_percent:.0f}% less {measure} "
                f"than the fastest route for {extra:.0f} more minutes"
            )

    # Unscored distance counts as no crashes, so a road mostly outside the crash
    # model only looks safe. Such roads are not ranked (``exposure_compared``)
    # and no saving is claimed against them (audit A-27).
    if len(scored_routes) > 1:
        text, reduction, reduction_percent = _coverage_fair_text(
            scored_routes, best, fastest, measure, text, reduction, reduction_percent
        )

    log_route(
        len(scored_routes), best["average_risk"], best["risk_level"],
        best["distance_km"], best["duration_min"],
    )

    response_data = {
        "route_id": route_id,
        "origin": {"lat": origin_lat, "lon": origin_lon},
        "destination": {"lat": dest_lat, "lon": dest_lon},
        "recommended_route": recommended_index,
        "total_routes": len(scored_routes),
        "provider_routes": plan.distinct_provider_routes,
        "routing_source": plan.provider_source,
        "provider_source": plan.provider_source,
        "model_version": (
            GLOBAL_MODEL.version if estimated and learned_trip and GLOBAL_MODEL is not None
            else context_model.VERSION if estimated
            else risk_model.info.version if risk_model.info else None
        ),
        "local_time": {
            "hour": hour,
            "day_of_week": day_of_week,
            "is_weekend": bool(is_weekend),
        },
        "coverage": coverage,
        "detour_synthesis": detour,
        "via_alternatives": plan.via_alternatives,
        "warnings": warnings,
        "notes": notes,
        "diagnostics": diagnostics,
        "recommendation": {
            "text": text,
            "risk_reduction": round(reduction, 6),
            "risk_reduction_percent": round(reduction_percent, 1),
            "detour_improved": bool(detour["improved"]),
            "basis": "relative_risk_estimate" if estimated else "expected_injury_crashes",
            # A slower road about as worth taking as the recommended one (H-1).
            "close_call": close_call_index is not None,
            "close_call_route": close_call_index,
        },
        "routes": scored_routes,
    }
    if traffic_status is not None:
        response_data["traffic"] = traffic_status

    # A trip scored without live weather, nightlife or traffic it asked for is
    # marked incomplete, so asking for the trip again tries again. Questions about
    # the list on screen (its chart, plan and directions) still reuse it: redoing
    # a 2,000 km trip for each would take minutes and could change the list.
    missing_traffic = traffic_status is not None and not traffic_status["available"] and traffic.configured()
    complete = (
        "fallback" not in weather_sources and "fallback" not in bars_sources and not missing_traffic
        and walk_areas.finished()
    )
    cache_route(cache_key, {"routes": response_data, "last_updated": time.time(), "complete": complete})
    return jsonify(response_data)



def _route_response():
    """This request's ``/safe_route`` answer as ``(body, None)``, or ``(None, error)``.

    A planned trip is normally in the route cache, so nothing is routed twice.
    """
    request.environ["sober.keep_route"] = True
    answer = safe_route()
    if isinstance(answer, tuple):
        return None, answer
    return answer.get_json(), None


# Printed under the departure chart: what the comparison can and cannot say.
DEPARTURE_NOTE = (
    "Compares how many crashes these roads usually see at each hour, which also "
    "reflects how busy they are, so a time is only suggested if this route improves "
    "more than the city does. It is not your personal odds. Drive time and today's "
    "weather are held the same at every hour."
)
# The global crash model ranks places and hours; it does not count crashes.
DEPARTURE_NOTE_RELATIVE = (
    "Compares how risky these roads usually are at each hour, which also reflects "
    "how busy they are. It is not your personal odds. Drive time and today's "
    "weather are held the same at every hour."
)


_CITY_RATES = {}
#: A week of hours for a few regions and weather readings.
CITY_RATES_MAX = 2000


def _city_rate_for(segments, weather):
    """The mean rate of the city a route runs through, by hour, or None.

    Each value is a whole-city prediction, kept because a week has only 168 hours.
    """
    region = None
    if any(segment.get("method") == "global_model" for segment in segments):
        lat, lon = segments[len(segments) // 2]["midpoint"]
        found = GLOBAL_MODEL.region_at(lat, lon)
        if found is None:
            return None
        region = found[0]

    def rate(hour, day):
        key = (region.region.key if region else "nyc", hour, day, None if region else weather)
        if key not in _CITY_RATES:
            # New York's rates are kept per weather reading, and the weather
            # never stops changing: start over rather than grow for ever.
            if len(_CITY_RATES) >= CITY_RATES_MAX:
                _CITY_RATES.clear()
            if region is not None:
                # The reference cells only: a slot would predict all 34,000.
                relative_day = rel_dow(day, region.region.weekend_start)
                static = region.static[region.reference_rows()]
                _CITY_RATES[key] = float(region.model.predict(design_rows(static, hour, relative_day)).mean())
            else:
                cells = risk_model.score_cells(hour, day, weather=weather)
                _CITY_RATES[key] = sum(cell["expected_rate"] for cell in cells) / max(len(cells), 1)
        return _CITY_RATES[key]

    return rate


def _global_departure_rates(segments, hour, day_of_week):
    """Global-model rates for a route's cells at each departure hour, in one batch.

    ``GlobalModel.score`` also predicts the cell's whole week for its reasons,
    which a long route would repeat for every cell at every hour (over a minute
    for Sharjah to Abu Dhabi). Same model and inputs, so the same rates.
    """
    by_region = {}
    for segment in segments:
        if segment.get("method") != "global_model":
            continue
        lat, lon = segment["midpoint"]
        found = GLOBAL_MODEL.region_at(lat, lon)
        if found is not None:
            region, row = found
            by_region.setdefault(region.region.key, (region, []))[1].append((lat, lon, row))

    rates = {}
    for region, points in by_region.values():
        rows = [row for _, _, row in points]
        static = region.static[rows]
        for _, slot_hour, slot_day in departure_slots(hour, day_of_week):
            relative_day = rel_dow(slot_day, region.region.weekend_start)
            predicted = region.model.predict(design_rows(static, slot_hour, relative_day))
            for (lat, lon, _), rate in zip(points, predicted):
                rates[(lat, lon, slot_hour, slot_day)] = (
                    context_model.REFERENCE_RATE * max(float(rate), 1e-9)
                )
    return rates


def _departure_plan(body, route, route_index, hour, day_of_week, anchor=None):
    """One route scored at each hour around the planned departure."""
    segments = route["segments"]

    # The rule-of-thumb estimate has an assumed time curve, not a learned one:
    # ranking departure hours on it would dress an assumption up as a finding.
    learned = all(
        segment.get("coverage") == "model" or segment.get("method") == "global_model"
        for segment in segments
        if segment.get("expected_rate") is not None
    )
    if not learned:
        return {
            "available": False,
            "reason": "Departure times need a crash model trained on real crashes, and this trip is outside one.",
            "slots": [],
        }

    quality = route.get("data_quality") or {}
    weather = (quality.get("temperature"), quality.get("rain"), quality.get("wind_speed"))

    global_rates = _global_departure_rates(segments, *departure_centre(hour, day_of_week, anchor))

    def rate_at(lat, lon, slot_hour, slot_day):
        known = global_rates.get((lat, lon, slot_hour, slot_day))
        if known is not None:
            return {"expected_rate": known, "cell_area_km2": context_model.CELL_AREA_KM2}
        # Bars only add score points, never crash rate, so none are looked up.
        return score_point(lat, lon, slot_hour, slot_day, weather=weather, bars=0, lookup_road=False)

    basis = (body.get("recommendation") or {}).get("basis", "expected_injury_crashes")
    plan = plan_departures(
        segments,
        hour,
        day_of_week,
        rate_at,
        basis=basis,
        city_rate=_city_rate_for(segments, weather),
        anchor=anchor,
        can_leave_earlier=request.args.get("live") != "1",
    )
    return {
        **plan,
        "route_index": route_index,
        "model_version": route.get("model_version"),
        "note": DEPARTURE_NOTE_RELATIVE if basis == "relative_risk_estimate" else DEPARTURE_NOTE,
    }


@app.route("/safe_route/departures", methods=["GET"])
@limiter.limit("60/minute")
def safe_route_departures():
    """The same route scored at each hour around the planned departure."""
    time_override, err = parse_time_args()
    if err:
        return err
    try:
        route_index = int(request.args.get("route", 0))
    except ValueError:
        return error("route must be an integer", 400)
    if route_index < 0:
        return error("route must not be negative", 400)
    hour, day_of_week, _ = get_time_features(hour=time_override[0], day=time_override[1])
    anchor = None
    if request.args.get("from_hour") is not None or request.args.get("from_day") is not None:
        try:
            anchor = (int(request.args.get("from_hour", "")), int(request.args.get("from_day", "")))
        except ValueError:
            return error("from_hour and from_day must be integers", 400)
        if not (0 <= anchor[0] <= 23 and 0 <= anchor[1] <= 6):
            return error("from_hour must be 0-23 and from_day 0-6", 400)

    body, failure = _route_response()
    if failure is not None:
        return failure
    routes = body["routes"]
    if route_index >= len(routes):
        return error("route is past the end of this trip's routes", 400)
    return jsonify(_departure_plan(body, routes[route_index], route_index, hour, day_of_week, anchor))


#: How long the night plan waits for a place to stop before going without one.
NIGHT_STOP_DEADLINE_S = 2.5
NIGHT_GUIDANCE_DEADLINE_S = 9.0


def _pickup_cells(lat, lon, hour, day_of_week):
    """Scored places near a start, for the walk to a calmer pickup."""
    if in_model_area(lat, lon):
        return risk_model.score_cells(hour, day_of_week)
    if not global_covers(lat, lon):
        return []
    found = GLOBAL_MODEL.surface(lat, lon, 1.2, hour, day_of_week)
    if found is None:
        return []
    # Open desert ranks low too, and nobody can be collected there.
    table = GLOBAL_MODEL.region_at(lat, lon)[0].table
    return [cell for cell in found["cells"] if int(table.loc[cell["cell"], "junctions"]) >= 5]


@app.route("/night_plan", methods=["GET"])
@limiter.limit("60/minute")
def night_plan_route():
    """A trip after dark as a plan in order, from what is already scored."""
    origin, err = parse_coords("olat", "olon")
    if err:
        return err
    _, err = parse_coords("dlat", "dlon")
    if err:
        return err
    time_override, err = parse_time_args()
    if err:
        return err
    hour, day_of_week, _ = get_time_features(hour=time_override[0], day=time_override[1])
    if not night_plan.is_night(hour):
        return jsonify({"applies": False, "steps": [], "options": []})

    body, failure = _route_response()
    if failure is not None:
        return failure
    routes = body["routes"]
    # The same pick as the recommendation above it, whichever card is selected.
    best_index = body["recommended_route"]
    best = routes[best_index]
    fastest = next((item for item in routes if item.get("is_fastest")), best)
    close_index = (body.get("recommendation") or {}).get("close_call_route")
    close_call = routes[close_index] if close_index is not None else None

    segments = best["segments"]
    start = next((item for item in segments if item.get("percentile") is not None), None)
    here = {
        "risk_level": (start or {}).get("risk_level", "UNKNOWN"),
        "percentile": (start or {}).get("percentile"),
    }
    live = request.args.get("live") == "1"
    date = request.args.get("date")
    depart = traffic.depart_for(live, date, hour) if live or date else "now"
    middle = segments[len(segments) // 2]["midpoint"]
    stops_future = _PREFETCH.submit(get_nearest_safe, middle[0], middle[1], 3000)
    guidance_future = _PREFETCH.submit(traffic.route_guidance, best, depart)
    try:
        stops = stops_future.result(timeout=NIGHT_STOP_DEADLINE_S)
    except Exception:  # noqa: BLE001 - the plan goes on without a stop
        stops = []
    try:
        guidance = guidance_future.result(timeout=NIGHT_GUIDANCE_DEADLINE_S)
    except Exception:  # noqa: BLE001 - street names stand in for directions
        guidance = {}
    pickup = night_plan.choose_pickup(
        origin, here["percentile"], _pickup_cells(origin[0], origin[1], hour, day_of_week)
    )
    route_type = best.get("route_type", "suggested")
    legs = night_plan.build_legs(best, guidance.get("instructions") or [], guidance.get("length_m"))
    return jsonify({
        "applies": True,
        "best_index": best_index,
        "scanned": len(routes),
        "options": night_plan.scan_options(routes, best_index),
        "steps": night_plan.build_steps(
            here=here,
            fastest_danger=night_plan.danger_on_route(fastest["segments"]),
            scanned=len(routes),
            best_label="suggested" if route_type in ("alternative", "detour") else route_type,
            best=best,
            why=night_plan.why_best(best, fastest, close_call),
            timing=_departure_plan(body, best, best_index, hour, day_of_week),
            avoided=night_plan.streets_avoided(fastest, best),
            legs=legs,
            destination_note=f"About {best['distance_km']:.1f} km in all.",
            pickup=pickup,
            stop=night_plan.rest_stop(stops or []),
        ),
        "pickup": pickup,
    })


HOSPITALS = response_gap.Hospitals()
_gap_cache = {}


def help_region(lat, lon):
    """Which hospital list answers for a point: New York, the UAE, or none."""
    if in_model_area(lat, lon):
        return "nyc"
    if global_covers(lat, lon):
        return "uae"
    return None


def _gap_cells(region, hour, day_of_week):
    """Every scored place of a region at an hour, for the response-gap sort."""
    key = (region, hour, day_of_week)
    if key in _gap_cache:
        return _gap_cache[key]
    if region == "nyc":
        cells = [
            {"cell": item["cell"], "lat": item["lat"], "lon": item["lon"], "name": item["name"], "percentile": item["percentile"]}
            for item in risk_model.score_cells(hour, day_of_week)
        ]
    else:
        model = GLOBAL_MODEL.regions[region]
        rel_day = rel_dow(day_of_week, model.region.weekend_start)
        # Street-grid cells only: open desert is far from everything and nobody is there.
        rows = np.flatnonzero(model.table["junctions"].to_numpy() >= 5)
        percentiles = model.percentile(model.slot(hour, rel_day)[rows])
        cells = [
            {"cell": model.table.index[row], "lat": float(model.lat[row]), "lon": float(model.lon[row]), "name": None, "percentile": float(percentile)}
            for row, percentile in zip(rows, percentiles)
        ]
    if len(_gap_cache) > 48:
        _gap_cache.clear()
    _gap_cache[key] = cells
    return cells


@app.route("/response_gap", methods=["GET"])
@limiter.limit("60/minute")
def response_gap_route():
    """If something goes wrong here, how far away is help?"""
    coords, err = parse_coords()
    if err:
        return err
    lat, lon = coords
    time_override, err = parse_time_args()
    if err:
        return err
    hour, day_of_week, _ = get_time_features(hour=time_override[0], day=time_override[1])
    if in_model_area(lat, lon):
        region, name = "nyc", "New York"
    elif global_covers(lat, lon):
        region, name = "uae", "the UAE"
    else:
        return jsonify({"available": False, "reason": "Hospital data covers New York and the UAE only."})
    hospitals = HOSPITALS.region(region)
    if hospitals.empty:
        return jsonify({"available": False, "reason": "The hospital list is not available."})
    return jsonify({
        "available": True,
        "region": region,
        "region_name": name,
        "hour": hour,
        "day_of_week": day_of_week,
        "far_km": response_gap.FAR_KM,
        "high_percentile": response_gap.HIGH_PERCENTILE,
        "hospitals": len(hospitals),
        "note": response_gap.NOTE,
        "here": response_gap.here(lat, lon, hospitals),
        **response_gap.summarise(_gap_cells(region, hour, day_of_week), hospitals, centre=(lat, lon)),
    })


@app.route("/safe_route/guidance", methods=["GET"])
@limiter.limit("30/minute")
def safe_route_guidance():
    """Turn-by-turn directions for one route of the trip on screen."""
    try:
        route_index = int(request.args.get("route", 0))
    except ValueError:
        return error("route must be an integer", 400)
    if route_index < 0:
        return error("route must not be negative", 400)
    body, failure = _route_response()
    if failure is not None:
        return failure
    routes = body["routes"]
    if route_index >= len(routes):
        return error("route is past the end of this trip's routes", 400)
    time_override, err = parse_time_args()
    if err:
        return err
    hour, _, _ = get_time_features(hour=time_override[0], day=time_override[1])
    live = request.args.get("live") == "1"
    date = request.args.get("date")
    depart = traffic.depart_for(live, date, hour) if live or date else "now"
    return jsonify(traffic.route_guidance(routes[route_index], depart))


#: A screen asks for dozens of tiles at once and a pan asks again, so the limit
#: is far above the API's. It still has one: every tile spends the TomTom key.
SATELLITE_RATE_LIMIT = "600/minute"


@app.route("/tiles/satellite/<int:z>/<int:x>/<int:y>.jpg", methods=["GET"])
@limiter.limit(SATELLITE_RATE_LIMIT)
def satellite_tile(z, x, y):
    """A satellite map tile, fetched here so the provider's key stays on the server."""
    if z > 19 or x >= 2 ** z or y >= 2 ** z:
        return error("No such tile", 404)
    tile = traffic.satellite_tile(z, x, y)
    if tile is None:
        return error("Satellite imagery is not available", 503)
    return Response(tile, mimetype="image/jpeg", headers={"Cache-Control": "public, max-age=2592000"})


@app.route("/geocode", methods=["GET"])
@limiter.limit("90/minute")
def geocode():
    """Place search for the app's search boxes, Nominatim-shaped.

    Photon, then Nominatim, then an offline list of major cities, all inside a
    few seconds; 503 only when none of them has anything.
    """
    text = (request.args.get("q") or "").strip()
    if len(text) < 2:
        return jsonify([])
    if len(text) > 200:
        return error("Search text is too long", 400)
    limit, err = parse_int_arg("limit", request.args.get("limit", 6), 1, 10)
    if err:
        return err
    results = providers.search_places(text, limit)
    if results is None:
        return error("Place search is unavailable right now", 503)
    return jsonify(results)


@app.route("/heatmap", methods=["GET"])
@limiter.limit(HEATMAP_RATE_LIMIT)
def heatmap():
    point_a, err = parse_coords("lat1", "lon1")
    if err:
        return err
    point_b, err = parse_coords("lat2", "lon2")
    if err:
        return err

    lat1, lon1 = point_a
    lat2, lon2 = point_b

    if abs(lat2 - lat1) > HEATMAP_MAX_SPAN_DEG or abs(lon2 - lon1) > HEATMAP_MAX_SPAN_DEG:
        return error(
            f"Area too large (max {HEATMAP_MAX_SPAN_DEG} degrees per side)", 400
        )

    grid_size, err = parse_int_arg("grid_size", request.args.get("grid", 6), 2, 8)
    if err:
        return err

    lat_steps = np.linspace(lat1, lat2, grid_size)
    lon_steps = np.linspace(lon1, lon2, grid_size)
    grid_points = [
        {"lat": round(float(lat), 4), "lon": round(float(lon), 4)}
        for lat in lat_steps for lon in lon_steps
    ]

    time_override, err = parse_time_args()
    if err:
        return err
    hour_override, day_override = time_override
    hour, day_of_week, is_weekend = get_time_features(
        hour=hour_override, day=day_override
    )
    # Weather is effectively constant across one heatmap tile. Fetch it once
    # at the centre instead of once per cell.
    (temperature, rain, wind_speed), weather_source = get_weather_ex(
        (lat1 + lat2) / 2, (lon1 + lon2) / 2
    )

    centre_lat, centre_lon = (lat1 + lat2) / 2, (lon1 + lon2) / 2
    tile_outside = not in_model_area(centre_lat, centre_lon)
    tile_global = global_covers(centre_lat, centre_lon)
    cell_bars = None
    if tile_global:
        # Learned and offline: no venue or road lookups for this tile.
        tile_bars, road_at_point, tile_country, tile_weather = (None, "offline"), {}, None, None
    elif tile_outside and CONTEXT_ENABLED:
        # Outside NYC: nightlife for every cell in one Overpass request, running
        # while the road types are looked up; one count for the tile if that fails.
        counts_future = _PREFETCH.submit(
            providers.nightlife_counts,
            [(p["lat"], p["lon"]) for p in grid_points],
            NIGHTLIFE_RADIUS_M,
        )
        # Road type at a sparse sample (at most 4 x 4) shared by nearby cells:
        # 64 reverse lookups per tile is more than a free geocoder should take.
        step = max(1, grid_size // 4)
        sample = [
            grid_points[row * grid_size + col]
            for row in range(0, grid_size, step)
            for col in range(0, grid_size, step)
        ]
        sampled = providers.roads_many([(p["lat"], p["lon"]) for p in sample], deadline_s=4.0)
        road_at_point = {}
        for p in grid_points:
            nearest = min(
                range(len(sample)),
                key=lambda i: (sample[i]["lat"] - p["lat"]) ** 2 + (sample[i]["lon"] - p["lon"]) ** 2,
            )
            road_at_point[(p["lat"], p["lon"])] = sampled[nearest]
        tile_country = next(
            (r["country"] for r in sampled if r and r.get("country")), None
        ) or providers.country_at(centre_lat, centre_lon)
        tile_weather = providers.current_weather(centre_lat, centre_lon)
        try:
            counts = counts_future.result(timeout=6.0)
        except Exception:  # noqa: BLE001 - fall back to one count for the tile
            counts = None
        if counts is not None:
            cell_bars = {(p["lat"], p["lon"]): n for p, n in zip(grid_points, counts)}
            tile_bars = None
        else:
            tile_bars = get_bars_ex(centre_lat, centre_lon)
    else:
        tile_bars, road_at_point, tile_country, tile_weather = None, {}, None, None

    def score_cell(point):
        try:
            if cell_bars is not None:
                bars, bars_source = cell_bars[(point["lat"], point["lon"])], "live"
            elif tile_bars is not None:
                bars, bars_source = tile_bars
            else:
                bars, bars_source = get_bars_ex(point["lat"], point["lon"])
            result = score_point(
                point["lat"],
                point["lon"],
                hour,
                day_of_week,
                weather=(temperature, rain, wind_speed),
                bars=bars,
                road=road_at_point.get((point["lat"], point["lon"])),
                country=tile_country,
                weather_detail=tile_weather,
                lookup_road=False,
            )
            return {
                "lat": point["lat"],
                "lon": point["lon"],
                "cell": result["cell"],
                "expected_rate": result["expected_rate"],
                "expected_rate_per_km2_hour": result["expected_rate_per_km2_hour"],
                "percentile": result["percentile"],
                "model_points": result["model_points"],
                "nightlife_points": result["nightlife_points"],
                "risk_score": result["risk_score"],
                "risk_level": result["risk_level"],
                "coverage": result["coverage"],
                "data_quality": {
                    "model": "live" if result["model_available"] else "unavailable",
                    "weather": weather_source,
                    "bars": bars_source,
                },
                "error": False,
            }
        except Exception as e:
            print(f"Heatmap point error: {e}")
            return {
                "lat": point["lat"],
                "lon": point["lon"],
                "cell": None,
                "expected_rate": None,
                "expected_rate_per_km2_hour": None,
                "percentile": None,
                "model_points": 0,
                "nightlife_points": 0,
                "risk_score": None,
                "risk_level": "UNKNOWN",
                "coverage": "rule_based_only",
                "data_quality": {},
                "error": True,
            }

    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as executor:
        results = list(executor.map(score_cell, grid_points))

    failed = sum(1 for r in results if r["error"])
    model_cells = sum(1 for r in results if r["coverage"] == "model")
    context_cells = sum(1 for r in results if r["coverage"] == "context")
    if model_cells == len(results):
        coverage = "model"
    elif context_cells and not model_cells:
        coverage = "context"
    elif model_cells == 0:
        coverage = "rule_based_only"
    else:
        coverage = "mixed"

    warnings = []
    if failed:
        warnings.append(f"{failed} of {len(results)} cells could not be scored")
    if coverage == "rule_based_only":
        warnings.append("No learned crash surface for this area - no model points")
    elif coverage == "mixed":
        warnings.append(
            f"{len(results) - model_cells} of {len(results)} cells are outside the model's training coverage"
        )

    return jsonify({
        "grid_size": grid_size,
        "total_points": len(results),
        "model_cells": model_cells,
        "failed_points": failed,
        "coverage": coverage,
        "model_version": risk_model.info.version if risk_model.info else None,
        "warnings": warnings,
        "bounds": {"lat1": lat1, "lon1": lon1, "lat2": lat2, "lon2": lon2},
        "heatmap": results,
    })


@app.route("/model_card", methods=["GET"])
def crash_model_card():
    """The crash model's validation numbers, straight from its metadata."""
    if not risk_model.available:
        return error(f"The crash model is not available: {risk_model.error}", 503)
    return jsonify(risk_model.model_card())


@app.route("/global_model", methods=["GET"])
def global_model_card():
    """The global crash model's card: training cities, protocol and held-out results."""
    if GLOBAL_MODEL is None or not GLOBAL_MODEL.available:
        reason = GLOBAL_MODEL.error if GLOBAL_MODEL is not None else "switched off"
        return error(f"The global crash model is not available: {reason}", 503)
    meta = GLOBAL_MODEL.metadata
    gate = meta.get("gate") or {}

    def finite(value):
        # A constant prediction (time only) has no rank correlation: NaN in the
        # metadata, which is not valid JSON for a browser.
        return None if isinstance(value, float) and not math.isfinite(value) else value

    def city_rows(per_city):
        return {
            city: {key: finite(value) for key, value in metrics.items() if key != "deciles"}
            for city, metrics in (per_city or {}).items()
        }

    chosen = meta.get("feature_set")
    per_city = gate.get("per_city") or {}
    return jsonify({
        "version": meta.get("version"),
        "created_at": meta.get("created_at"),
        "target": meta.get("target"),
        "feature_set": chosen,
        "best_on_training_cities": meta.get("best_on_training_cities"),
        "static_features": meta.get("static_features"),
        "mapping_check": {
            "region": (meta.get("mapping_check") or {}).get("region"),
            "rule": (meta.get("mapping_check") or {}).get("rule"),
            "features": {
                feature: {
                    "share_of_least_mapped_city": row.get("share_of_least_mapped_city"),
                    "usable": row.get("usable"),
                }
                for feature, row in ((meta.get("mapping_check") or {}).get("features") or {}).items()
            },
        },
        "training": meta.get("training"),
        "protocol": meta.get("protocol"),
        "selection": (meta.get("selection") or {}).get("ranking"),
        "gate": {
            "summary": gate.get("summary"),
            "checks": gate.get("checks"),
            "held_out": city_rows(per_city.get(chosen)),
            "baseline": city_rows(per_city.get((meta.get("protocol") or {}).get("baseline"))),
            "time_only": city_rows(per_city.get("time_only")),
            "best": city_rows(per_city.get(meta.get("best_on_training_cities")))
            if meta.get("best_on_training_cities") != chosen
            else None,
            "best_summary": gate.get("best_summary"),
        },
        "dubai_validation": dubai_validation(),
        "regions": GLOBAL_MODEL.health().get("regions"),
    })


def dubai_validation() -> dict | None:
    """The served feature set scored on Dubai Police records (validate_dubai.py)."""
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "global_model", "artifacts", "dubai_validation.json")
    try:
        with open(path, encoding="utf-8") as handle:
            saved = json.load(handle)
    except (OSError, ValueError):
        return None
    served = saved["served_feature_set"]
    primary = saved["results"]["serious_or_moderate_collisions"]
    every = saved["results"]["all_collisions"]
    row = {key: value for key, value in primary[served].items() if key != "deciles"}
    row["protocol"] = saved["protocol"]
    row["baseline_top_decile_lift"] = primary["population"]["top_decile_lift"]
    row["baseline_cell_spearman"] = primary["population"]["cell_spearman"]
    row["all_collisions_top_decile_lift"] = every[served]["top_decile_lift"]
    row["all_collisions_cell_spearman"] = every[served]["cell_spearman"]
    row["all_collisions"] = every[served]["crashes"]
    try:
        with open(os.path.join(os.path.dirname(path), "dubai_retrain.json"), encoding="utf-8") as handle:
            row["retrain"] = json.load(handle)
    except (OSError, ValueError):
        row["retrain"] = None
    return row


GLOBAL_SURFACE_MAX_KM = 25.0


@app.route("/surface/global", methods=["GET"])
@limiter.limit("90/minute")
def global_surface():
    """Every global-model cell within ``radius_km`` of a point, at one hour.

    The UAE has ~34,000 cells, too many to send at once, so the map asks for
    the cells around what it is looking at.
    """
    coords, err = parse_coords()
    if err:
        return err
    lat, lon = coords
    try:
        radius_km = float(request.args.get("radius_km", 12))
    except ValueError:
        return error("radius_km must be a number", 400)
    if not 0 < radius_km <= GLOBAL_SURFACE_MAX_KM:
        return error(f"radius_km must be between 0 and {GLOBAL_SURFACE_MAX_KM:g}", 400)
    time_override, err = parse_time_args()
    if err:
        return err
    hour_override, day_override = time_override
    hour, day_of_week, is_weekend = get_time_features(hour=hour_override, day=day_override)
    if not global_covers(lat, lon):
        return error("No global crash model region covers this point", 404)
    region = GLOBAL_MODEL.surface(lat, lon, radius_km, hour, day_of_week)
    if region is None:
        return error("No global crash model region covers this point", 404)
    return jsonify({
        "danger_layer": None,
        "region": region["region"],
        "region_name": region["region_name"],
        "centre": {"lat": lat, "lon": lon},
        "radius_km": radius_km,
        "hour": hour,
        "day_of_week": day_of_week,
        "is_weekend": bool(is_weekend),
        "coverage": "context",
        "model_version": GLOBAL_MODEL.version,
        "cell_count": len(region["cells"]),
        "data_quality": {"model": "live", "weather": "unavailable", "bars": "offline"},
        "warnings": [],
        "cells": region["cells"],
    })


@app.route("/danger_types", methods=["GET"])
def danger_types_card():
    """The danger-type model card: definitions, gate and held-out metrics.

    Everything the Method screen shows about danger types comes from here,
    straight out of the trained artifact; the raw counts stay on the server.
    """
    if not DANGER_TYPES.available:
        return error(f"Danger types are not available: {DANGER_TYPES.error}", 503)
    meta = DANGER_TYPES.meta
    return jsonify({
        "version": meta.get("version"),
        "created_at": meta.get("created_at"),
        "target": meta.get("target"),
        "inputs": meta.get("inputs"),
        "data": meta.get("data"),
        "bands": meta.get("bands"),
        "definitions": meta.get("definitions"),
        "gate_rules": meta.get("gate_rules"),
        "city_share": {
            group: DANGER_TYPES.city_share(group) for group in DANGER_TYPES_GROUPS
        },
        "groups": {
            group: {
                key: spec.get(key)
                for key in ("status", "level", "validation_choice", "gate", "test", "test_deciles")
            }
            for group, spec in (meta.get("groups") or {}).items()
        },
    })


SURFACE_RATE_LIMIT = "90/minute"
#: Where the surface's single weather reading is taken (the city is ~50 km
#: across; one reading per hour is what /heatmap does per tile).
SURFACE_WEATHER_POINT = (40.7580, -73.9855)
SURFACE_CACHE_S = 300
_surface_cache: dict = {}
_surface_lock = threading.Lock()
_surface_bars = None


def _surface_bar_counts():
    """Nightlife venues within 1 km of every model cell's centre (offline, static)."""
    global _surface_bars
    if _surface_bars is None:
        cells = risk_model.cells
        if cells is None:
            return None
        if BARS_INDEX is not None and getattr(BARS_INDEX, "available", False):
            _surface_bars = BARS_INDEX.counts(
                cells["lat"].to_numpy(dtype=float),
                cells["lon"].to_numpy(dtype=float),
                radius_km=NIGHTLIFE_RADIUS_M / 1000.0,
            )
        else:
            _surface_bars = np.zeros(len(cells), dtype=int)
    return _surface_bars


@app.route("/surface", methods=["GET"])
@limiter.limit(SURFACE_RATE_LIMIT)
def surface():
    """Every cell of the NYC crash-model surface at one hour: the whole city.

    /heatmap samples an 8 x 8 grid, which leaves the map as scattered dots a
    few kilometres apart. The model only covers 1,120 cells, so this scores all
    of them in one batched prediction (tens of milliseconds) and the map shows
    the real surface. Each cell carries the numbers /risk gives for a point at
    its centre.
    """
    time_override, err = parse_time_args()
    if err:
        return err
    hour_override, day_override = time_override
    hour, day_of_week, is_weekend = get_time_features(hour=hour_override, day=day_override)
    if not risk_model.available:
        return error("The crash model is not loaded", 503)
    # Optional danger-type layer: each cell's expected rate of one kind of crash.
    danger = (request.args.get("danger") or "").strip() or None
    if danger is not None and danger not in DANGER_TYPES_GROUPS:
        return error(f"danger must be one of: {', '.join(DANGER_TYPES_GROUPS)}", 400)

    (temperature, rain, wind_speed), weather_source = get_weather_ex(*SURFACE_WEATHER_POINT)
    key = (hour, day_of_week, datetime.now().date().isoformat(), temperature, rain, wind_speed, danger)
    with _surface_lock:
        cached = _surface_cache.get(key)
        if cached and time.time() - cached[0] < SURFACE_CACHE_S:
            return app.response_class(cached[1], mimetype="application/json")

    bars = _surface_bar_counts()
    cells = [
        # The map needs a few fields per hex; rounding halves the payload.
        {
            "cell": cell["cell"],
            "lat": cell["lat"],
            "lon": cell["lon"],
            "name": cell["name"],
            "borough": cell["borough"],
            "expected_rate": float(f"{cell['expected_rate']:.6g}"),
            "percentile": round(cell["percentile"], 2),
            "model_points": cell["model_points"],
            "nightlife_points": cell["nightlife_points"],
            "bars": cell["bars"],
            "risk_score": cell["risk_score"],
            "risk_level": cell["risk_level"],
            "coverage": cell["coverage"],
        }
        for cell in risk_model.score_cells(
            hour, day_of_week, weather=(temperature, rain, wind_speed), bars=bars
        )
    ]
    warnings = []
    if weather_source == "fallback":
        warnings.append("Live weather unavailable - neutral weather was assumed")
    layer = None
    if danger is not None:
        spec = (DANGER_TYPES.meta.get("groups") or {}).get(danger) or {}
        layer = {
            "group": danger,
            "status": spec.get("status", "unavailable") if DANGER_TYPES.available else "unavailable",
        }
        for cell in cells:
            area = area_for_cell(cell["cell"])
            value = (
                DANGER_TYPES.layer_value(danger, area, hour, day_of_week, cell["expected_rate"])
                if DANGER_TYPES.available and area is not None
                else {"rate_ratio": None, "status": "unavailable"}
            )
            cell["danger_rate_ratio"] = value.get("rate_ratio")
            cell["danger_status"] = value["status"]
    payload = {
        "schema_version": SCHEMA_VERSION,
        "danger_layer": layer,
        "hour": hour,
        "day_of_week": day_of_week,
        "is_weekend": bool(is_weekend),
        "coverage": "model",
        "model_version": risk_model.info.version if risk_model.info else None,
        "cell_count": len(cells),
        "data_quality": {
            "model": "live",
            "weather": weather_source,
            "bars": "offline" if BARS_INDEX is not None and getattr(BARS_INDEX, "available", False) else "unavailable",
        },
        "warnings": warnings,
        "cells": cells,
    }
    body = json.dumps(payload, separators=(",", ":"))
    with _surface_lock:
        # One entry per hour/day/weather; drop the rest so it cannot grow.
        if len(_surface_cache) > 200:
            _surface_cache.clear()
        _surface_cache[key] = (time.time(), body)
    return app.response_class(body, mimetype="application/json")


@app.route("/stats", methods=["GET"])
def stats():
    if (
        _stats_cache["data"] is not None
        and time.time() - _stats_cache["time"] < STATS_CACHE_EXPIRY
    ):
        return jsonify(_stats_cache["data"])
    conn = None
    try:
        conn = sqlite3.connect(DB_PATH)
        c = conn.cursor()

        c.execute("SELECT COUNT(*) FROM risk_logs")
        total_risk_requests = c.fetchone()[0]

        c.execute("SELECT COUNT(*) FROM route_logs")
        total_route_requests = c.fetchone()[0]

        c.execute("SELECT AVG(risk_score) FROM risk_logs")
        avg_risk = round(c.fetchone()[0] or 0, 1)

        c.execute("""
            SELECT hour, AVG(risk_score) as avg_score
            FROM risk_logs
            GROUP BY hour
            ORDER BY avg_score DESC LIMIT 1
        """)
        dangerous_hour = c.fetchone()

        c.execute("""
            SELECT risk_level, COUNT(*)
            FROM risk_logs
            GROUP BY risk_level
        """)
        breakdown = dict(c.fetchall())

        data = {
            "total_requests": {"risk": total_risk_requests, "routes": total_route_requests},
            "average_risk_score": avg_risk,
            "most_dangerous_hour": {
                "hour": dangerous_hour[0] if dangerous_hour else None,
                "average_score": round(dangerous_hour[1], 1) if dangerous_hour else None,
            },
            "risk_level_breakdown": breakdown,
            "scope": "NYC demo build; aggregate request outcomes only",
            "privacy_note": "No coordinates are stored. The log holds endpoint, hour, score and band only.",
        }
        _stats_cache["data"] = data
        _stats_cache["time"] = time.time()
        return jsonify(data)
    except Exception as e:
        print(f"Stats error: {e}")
        return error("Unable to read usage statistics", 500)
    finally:
        if conn is not None:
            conn.close()


@app.route("/alerts", methods=["GET"])
def alerts():
    with alert_lock:
        current_alerts = list(active_alerts)
        status = dict(alert_status)

    return jsonify({
        "total_alerts": len(current_alerts),
        "alerts": current_alerts,
        "monitored_locations": status.get("locations_checked") or 3,
        "next_check": "Every 30 minutes",
        "last_checked": status.get("last_checked"),
        "data_quality": status.get("data_quality", "unknown"),
        "warning": status.get("warning"),
    })


@app.route("/alerts/check_location", methods=["GET"])
def alerts_check_location():
    coords, err = parse_coords()
    if err:
        return err

    lat, lon = coords
    name = request.args.get("name") or "this location"
    # The source matters: when the weather provider is unreachable the values
    # fall back to neutral defaults (20 C, no rain, no wind), which cross no
    # threshold and therefore produce zero alerts. Without reporting the source
    # a failed lookup is indistinguishable from genuinely clear weather.
    alerts_for_loc, weather_source = evaluate_weather_alerts_ex(name, lat, lon)

    return jsonify({
        "location": {"name": name, "lat": lat, "lon": lon},
        "total_alerts": len(alerts_for_loc),
        "alerts": alerts_for_loc,
        "message": "Location check completed",
        "weather_source": weather_source,
    })


@app.route("/ml/stats", methods=["GET"])
def ml_stats():
    if severity_model is not None:
        permutation = MODEL_METRICS.get("permutation_importance") or {}
        if permutation:
            importance = {
                feat: round(
                    float(values.get("mean", 0)) if isinstance(values, dict) else float(values),
                    4,
                )
                for feat, values in permutation.items()
            }
            importance_method = "permutation importance (drop in macro-F1)"
        else:
            importances = getattr(severity_model, "feature_importances_", None)
            if importances is None:
                importance = {}
                importance_method = "unavailable"
            else:
                importance = {
                    feat: round(float(imp), 3)
                    for feat, imp in zip(SEVERITY_FEATURES, importances)
                }
                importance_method = "model impurity importance"
        # HistGradientBoosting exposes max_iter; forests expose n_estimators.
        n_estimators = int(
            getattr(severity_model, "n_estimators", 0)
            or getattr(severity_model, "max_iter", 0)
            or 0
        )
    else:
        importance = {}
        importance_method = "unavailable"
        n_estimators = 0

    ablation = MODEL_METRICS.get("ablation_context_only") or {}

    return jsonify({
        "model": MODEL_METRICS.get("model") or "Unavailable",
        "version": "3.0",
        "experimental": True,
        "used_for_risk_scoring": False,
        "status": MODEL_METRICS.get(
            "status",
            "research only - retrospective severity model, excluded from /risk",
        ),
        "n_estimators": n_estimators,
        "features": SEVERITY_FEATURES,
        "training_records": MODEL_METRICS.get("training_records", 0),
        "cross_validation_accuracy": MODEL_METRICS.get("cv_accuracy_mean", 0),
        "cv_std": MODEL_METRICS.get("cv_accuracy_std", 0),
        "baseline_accuracy": MODEL_METRICS.get("baseline_accuracy"),
        "macro_f1": MODEL_METRICS.get("macro_f1"),
        "baseline_macro_f1": MODEL_METRICS.get("baseline_macro_f1"),
        "roc_auc_macro": MODEL_METRICS.get("roc_auc_macro"),
        "fatal_pr_auc": MODEL_METRICS.get("fatal_pr_auc"),
        "balanced_accuracy": MODEL_METRICS.get("balanced_accuracy"),
        "brier_score": MODEL_METRICS.get("brier_score"),
        "per_class_recall": MODEL_METRICS.get("per_class_recall", {}),
        "per_class_precision": MODEL_METRICS.get("per_class_precision", {}),
        "confusion_matrix": MODEL_METRICS.get("confusion_matrix"),
        "target": "crash_severity",
        "classes": CLASS_NAMES,
        "feature_importance": importance,
        "importance_method": importance_method,
        "dataset": MODEL_METRICS.get("dataset"),
        "ablation_context_only": (
            {
                "accuracy": ablation.get("accuracy"),
                "macro_f1": ablation.get("macro_f1"),
                "roc_auc_macro": ablation.get("roc_auc_macro"),
                "fatal_recall": (ablation.get("per_class_recall") or {}).get("fatal_risk"),
                "features": MODEL_METRICS.get("context_features", []),
            }
            if ablation
            else None
        ),
        # Measured on held-out data by train.py. Class weighting makes the fatal
        # score much larger than the real fatality rate; publishing the ratio is
        # the difference between a documented trade-off and a misleading number.
        "calibration": MODEL_METRICS.get("calibration"),
        "honesty": MODEL_METRICS.get("honesty", []),
        "limitations": MODEL_METRICS.get("limitations", [
            "Trained only on NYC crash records; no non-crash examples.",
            "Severity labels describe crashes that already happened, not crash likelihood.",
            "Reported metrics must be read next to the majority-class baseline.",
        ]),
    })


@app.route("/ml/severity", methods=["GET"])
@limiter.limit("60/minute")
def ml_severity():
    """Score one described crash scenario with the severity model.

    This is the only endpoint that calls the model. It is deliberately separate
    from ``/risk``: the model needs post-crash attributes (vehicle type,
    contributing factor), so it describes a crash that has already happened
    rather than predicting one.
    """
    try:
        hour = int(request.args.get("hour", datetime.now().hour))
    except (TypeError, ValueError):
        return error("hour must be an integer between 0 and 23", 400)
    if not 0 <= hour <= 23:
        return error("hour must be between 0 and 23", 400)

    try:
        month = int(request.args.get("month", datetime.now().month))
    except (TypeError, ValueError):
        return error("month must be an integer between 1 and 12", 400)
    if not 1 <= month <= 12:
        return error("month must be between 1 and 12", 400)

    day_arg = request.args.get("day")
    if day_arg is None:
        is_weekend = 1 if datetime.now().weekday() >= 5 else 0
    else:
        try:
            day = int(day_arg)
        except (TypeError, ValueError):
            return error("day must be an integer between 0 and 6 (Monday=0)", 400)
        if not 0 <= day <= 6:
            return error("day must be between 0 and 6 (Monday=0)", 400)
        is_weekend = 1 if day >= 5 else 0

    if request.args.get("lat") is None and request.args.get("lon") is None:
        # Times Square: the app is NYC-only, and a scenario endpoint should be
        # usable without hunting for coordinates first.
        lat, lon = 40.758, -73.9855
    else:
        coords, err = parse_coords()
        if err:
            return err
        lat, lon = coords

    vehicles = request.args.getlist("vehicle")
    factors = request.args.getlist("factor")
    borough = request.args.get("borough")

    result = predict_severity(
        hour=hour,
        is_weekend=is_weekend,
        lat=lat,
        lon=lon,
        month=month,
        borough=borough,
        vehicles=vehicles,
        factors=factors,
    )
    if result is None:
        return error("The severity model is not loaded", 503)

    fatal_ratio = (
        (MODEL_METRICS.get("calibration") or {})
        .get("per_class", {})
        .get("fatal_risk", {})
        .get("ratio")
    )
    inflation = (
        f" On held-out data the fatal score averages about {fatal_ratio}x the "
        "observed fatality rate."
        if fatal_ratio
        else ""
    )

    return jsonify({
        "predicted": result["predicted"],
        "confidence": result["confidence"],
        "probabilities": result["probabilities"],
        "input": {
            "hour": hour,
            "month": month,
            "is_weekend": is_weekend,
            "lat": lat,
            "lon": lon,
            "borough": borough,
            "vehicles": vehicles,
            "factors": factors,
        },
        "model": MODEL_METRICS.get("model", "unknown"),
        "experimental": True,
        "used_for_risk_scoring": False,
        "probability_semantics": "class_weighted",
        "note": (
            "Retrospective model: vehicle type and contributing factor are "
            "recorded after a crash, so this describes a crash rather than "
            "predicting one. Probabilities are class-weighted, not calibrated, "
            "so compare scenarios against each other instead of reading "
            "fatal_risk as a real-world fatality rate." + inflation
        ),
    })


@app.route("/ml/confusion_matrix", methods=["GET"])
def confusion_matrix_img():
    from flask import send_file
    path = os.path.join(MODULE_DIR, "confusion_matrix.png")
    if not os.path.exists(path):
        return error("confusion_matrix.png not generated yet", 404)
    return send_file(path, mimetype="image/png")


@app.route("/ml/feature_importance", methods=["GET"])
def feature_importance_img():
    from flask import send_file
    path = os.path.join(MODULE_DIR, "feature_importance.png")
    if not os.path.exists(path):
        return error("feature_importance.png not generated yet", 404)
    return send_file(path, mimetype="image/png")


@app.route("/risk/trend", methods=["GET"])
def risk_trend():
    coords, err = parse_coords()
    if err:
        return err
    lat, lon = coords

    time_override, err = parse_time_args()
    if err:
        return err
    _, day_override = time_override
    day = day_override if day_override is not None else datetime.now().weekday()
    is_weekend = 1 if day >= 5 else 0
    day_names = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]

    (temperature, rain, wind_speed), weather_source, bars, bars_source, road = _conditions(lat, lon)

    # In a global-model region the whole day comes from one prediction; a
    # pedestrian area has no road to predict for (score_point says so per hour).
    walk = None if in_model_area(lat, lon) else pedestrian_here(lat, lon, road if road is not None else {})
    day_answers = (
        GLOBAL_MODEL.score_day(lat, lon, day) if global_covers(lat, lon) and not walk else None
    )
    trend = []
    for hour in range(24):
        result = day_answers[hour] if day_answers else score_point(
            lat,
            lon,
            hour,
            day,
            weather=(temperature, rain, wind_speed),
            bars=bars,
            road=road if road is not None else {},
        )
        trend.append({
            "hour": hour,
            "hour_label": f"{hour:02d}:00",
            "expected_rate": result["expected_rate"],
            "expected_rate_per_km2_hour": result["expected_rate_per_km2_hour"],
            "percentile": result["percentile"],
            "model_points": result["model_points"],
            "nightlife_points": result["nightlife_points"],
            "risk_score": result["risk_score"],
            "risk_level": result["risk_level"],
            "coverage": result["coverage"],
            "reasons": result["reasons"],
            "action": result["action"],
        })

    peak = max(trend, key=lambda x: x["risk_score"])
    safest = min(trend, key=lambda x: x["risk_score"])
    first = trend[0]

    warnings = []
    if weather_source == "fallback":
        warnings.append("Live weather unavailable - the model used a missing-value path")
    elif weather_source == "stale":
        warnings.append("Weather refresh failed - using the last cached reading")
    if first["model_points"] == 0 and risk_model.available and not walk:
        warnings.append("No learned crash surface for this location")

    return jsonify({
        "location": {"lat": lat, "lon": lon},
        "day": day_names[day],
        "is_weekend": bool(is_weekend),
        "coverage": first["coverage"],
        "coverage_reason": PEDESTRIAN_REASON if walk else None,
        "model_version": risk_model.info.version if risk_model.info else None,
        "data_quality": {
            "model": "live" if risk_model.available else "unavailable",
            "weather": weather_source,
            "bars": bars_source,
        },
        "warnings": warnings,
        "trend": trend,
        "peak_risk": {
            "hour": peak["hour"],
            "hour_label": peak["hour_label"],
            "risk_score": peak["risk_score"],
            "risk_level": peak["risk_level"],
            "percentile": peak["percentile"],
        },
        "safest_time": {
            "hour": safest["hour"],
            "hour_label": safest["hour_label"],
            "risk_score": safest["risk_score"],
            "risk_level": safest["risk_level"],
            "percentile": safest["percentile"],
        },
        "average_risk": round(sum(h["risk_score"] for h in trend) / 24, 1),
    })


@app.route("/hotspots", methods=["GET"])
def hotspots():
    """Historical crash clusters: the city's busiest, or the busiest near a point.

    With ``lat`` and ``lon`` the list is local (within ``radius`` metres, 2 km
    by default) and each entry carries its distance. Outside New York it is
    empty: the crash records only cover the city.
    """
    near = None
    if request.args.get("lat") is not None or request.args.get("lon") is not None:
        coords, err = parse_coords()
        if err:
            return err
        radius, err = parse_count_arg("radius", 2000, 100, 10000)
        if err:
            return err
        near = {"lat": coords[0], "lon": coords[1], "radius_m": radius}
    try:
        top_k, err = parse_count_arg("top_k", 10, 0, 50)
        if err:
            return err
        if near is None:
            data = get_crash_hotspots(top_k=top_k)
        else:
            data = get_crash_hotspots_near(near["lat"], near["lon"], near["radius_m"], top_k=top_k)
    except Exception as e:
        print(f"Hotspots error: {e}")
        return error("Unable to load crash hotspots", 500)

    payload = {
        "source": "crashes.csv (offline analysis, NYC only)",
        "total_hotspots": len(data),
        "hotspots": data,
    }
    if near is not None:
        payload["near"] = near
    return jsonify(payload)


def stops_to_send(stops_by_distance, closest=10, per_kind=3):
    """The closest stops, plus the nearest police and hospitals however far down they are.

    Without the extra rows, ten car parks nearer than the hospital hide it from the client.
    """
    keep = list(stops_by_distance[:closest])
    for kind in ("police", "hospital"):
        extra = [s for s in stops_by_distance if s.get("type") == kind][:per_kind]
        keep.extend(s for s in extra if s not in keep)
    return sorted(keep, key=lambda stop: stop["distance_m"])


@app.route("/nearest_safe", methods=["GET"])
def nearest_safe():
    coords, err = parse_coords()
    if err:
        return err
    lat, lon = coords

    radius, err = parse_count_arg("radius", 3000, 100, 10000)
    if err:
        return err

    stops = get_nearest_safe(lat, lon, radius)
    if not stops:
        return jsonify({
            "message": "No safe stops found nearby (or Overpass is unavailable)",
            "suggestion": "Increase radius or try a different location",
            "stops": [],
        })

    # get_nearest_safe() returns the stops ordered by safety priority first and
    # distance second. That priority ranking is still useful, but this endpoint
    # is "nearest_safe" and it publishes `nearest_stop` plus a "Nearest safe
    # stop" message - both of which promise the *closest* stop. Ordering the
    # payload by distance makes that promise true and keeps the list
    # self-consistent (stops[0] IS nearest_stop, and no client can be misled
    # by a nearer stop being listed further down). safety_priority stays on
    # every entry so a client can still re-rank by type if it wants to.
    stops_by_distance = sorted(stops, key=lambda stop: stop["distance_m"])
    nearest = stops_by_distance[0]
    return jsonify({
        "location": {"lat": lat, "lon": lon},
        "nearest_stop": nearest,
        "total_found": len(stops),
        "search_radius_m": radius,
        "stops": stops_to_send(stops_by_distance),
        "message": f"Nearest safe stop: {nearest['name']} ({nearest['distance_m']}m away)",
    })


@app.route("/risk/compare", methods=["GET"])
def risk_compare():
    point_a, err = parse_coords("lat1", "lon1")
    if err:
        return error(f"Invalid location A: {err[0].get_json()['error']}", 400)
    point_b, err = parse_coords("lat2", "lon2")
    if err:
        return error(f"Invalid location B: {err[0].get_json()['error']}", 400)

    lat1, lon1 = point_a
    lat2, lon2 = point_b

    time_override, err = parse_time_args()
    if err:
        return err
    hour_override, day_override = time_override

    hour, day_of_week, _ = get_time_features(hour=hour_override, day=day_override)

    def location_payload(lat, lon):
        (temperature, rain, wind_speed), weather_source, bars, bars_source, road = _conditions(lat, lon)
        result = score_point(
            lat,
            lon,
            hour,
            day_of_week,
            weather=(temperature, rain, wind_speed),
            bars=bars,
            road=road if road is not None else {},
        )
        warnings = []
        if weather_source == "fallback":
            warnings.append("Live weather unavailable - the model used a missing-value path")
        elif weather_source == "stale":
            warnings.append("Weather refresh failed - using the last cached reading")
        if bars_source == "fallback":
            warnings.append("Nightlife data unavailable - bars treated as 0")
        if result["coverage"] != "model" and result.get("coverage_reason") != PEDESTRIAN_REASON:
            warnings.append("No learned crash surface for this location")
        return {
            "lat": lat,
            "lon": lon,
            "risk_score": result["risk_score"],
            "risk_level": result["risk_level"],
            "reasons": result["reasons"],
            "action": result["action"],
            "risk_breakdown": {
                "model": result["model_points"],
                "nightlife": result["nightlife_points"],
                "total": result["risk_score"],
                "model_max": 60,
                "nightlife_max": 40,
                "percentile": result["percentile"],
                "expected_rate": result["expected_rate"],
                "expected_rate_per_km2_hour": result["expected_rate_per_km2_hour"],
            },
            "expected_rate": result["expected_rate"],
            "expected_rate_per_km2_hour": result["expected_rate_per_km2_hour"],
            "percentile": result["percentile"],
            "model_points": result["model_points"],
            "nightlife_points": result["nightlife_points"],
            "model_version": result["model_version"],
            "cell": result["cell"],
            "place": place_for(lat, lon, result),
            "coverage": result["coverage"],
            "coverage_reason": result.get("coverage_reason"),
            "data_quality": {
                "model": "live" if result["model_available"] else "unavailable",
                "weather": weather_source,
                "bars": bars_source,
            },
            "warnings": warnings,
        }

    payload_a = location_payload(lat1, lon1)
    payload_b = location_payload(lat2, lon2)
    score_a = payload_a["risk_score"]
    score_b = payload_b["risk_score"]

    safer = "A" if score_a < score_b else "B" if score_b < score_a else "EQUAL"
    difference = abs(score_a - score_b)
    no_road = [
        tag for tag, payload in (("A", payload_a), ("B", payload_b))
        if payload["coverage_reason"] in (NO_ROAD_REASON, PEDESTRIAN_REASON)
    ]
    if no_road:
        # A 0 here means "nothing to score", so it must not read as "safer".
        safer, difference = "EQUAL", 0.0
        walking = {
            tag for tag, payload in (("A", payload_a), ("B", payload_b))
            if payload["coverage_reason"] == PEDESTRIAN_REASON
        }
        if len(no_road) == 1:
            what = "is a pedestrian area with no road" if no_road[0] in walking else "has no mapped road"
            recommendation = f"Location {no_road[0]} {what}, so there is nothing to compare"
        else:
            recommendation = (
                "Neither location is on a road, so there is nothing to compare" if walking
                else "Neither location has a mapped road, so there is nothing to compare"
            )
    elif safer == "A":
        recommendation = f"Location A is safer by {difference:.1f} points"
    elif safer == "B":
        recommendation = f"Location B is safer by {difference:.1f} points"
    else:
        recommendation = "Both locations have equal risk"

    return jsonify({
        "location_a": payload_a,
        "location_b": payload_b,
        "safer_location": safer,
        "risk_difference": round(difference, 1),
        "recommendation": recommendation,
    })


@app.errorhandler(404)
def not_found(_):
    return error("Not found", 404)


@app.errorhandler(405)
def method_not_allowed(_):
    return error("Method not allowed", 405)


@app.errorhandler(429)
def too_many_requests(_):
    # JSON like every other error: the app cannot read the limiter's HTML page.
    return error("Too many requests. Wait a moment and try again.", 429)


@app.errorhandler(500)
def server_error(_):
    return error("Internal server error", 500)


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port, debug=False)
