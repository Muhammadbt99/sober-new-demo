"""Per-hex road and land-use features from an OpenStreetMap extract.

For every H3 resolution-8 cell (about 0.74 km2) inside a bounding box:

* road length in km by class (motorway, trunk, primary, secondary, tertiary,
  local streets, service roads) plus footways and cycleways;
* junctions: nodes where three or more street ends meet (service roads such as
  parking aisles and driveways are left out, so car parks do not look like a
  street grid);
* counts of traffic signals, pedestrian crossings, bus stops, roundabouts and
  stations, and of nightlife, food, shops, schools, fuel and parking places;
* speed limits and lanes, as ``km_fast`` (km of street with a limit of
  FAST_KMH or more), ``lane_km`` (km x lanes) and ``fast_road`` (motorway or
  trunk in the cell, the flag the app shows).

Speed limits and lanes are not mapped everywhere, and a model trained where
they are would read a missing tag as a property of the road. So an untagged
street takes its class's typical value *in the same extract* (the
length-weighted median of the tagged streets of that class, or FALLBACK_* if
fewer than MIN_TAGGED_KM are tagged), in exactly the same code for the training
cities and the served region. ``km_major*`` columns record how much of the
major roads was really tagged, for the mapping check in train_global.py; they
are not model inputs.
"""
from __future__ import annotations

import math
import re
import time
from array import array
from collections import defaultdict

import h3
import numpy as np
import osmium
import pandas as pd

RESOLUTION = 8
PIECE_M = 120.0  # long segments are split so each piece lands in its own cell

DRIVE_CLASS = {
    "motorway": "motorway",
    "motorway_link": "motorway",
    "trunk": "trunk",
    "trunk_link": "trunk",
    "primary": "primary",
    "primary_link": "primary",
    "secondary": "secondary",
    "secondary_link": "secondary",
    "tertiary": "tertiary",
    "tertiary_link": "tertiary",
    "unclassified": "local",
    "residential": "local",
    "living_street": "local",
    "road": "local",
    "service": "service",
}
WALK = {"footway", "pedestrian", "path", "steps"}
CYCLE = {"cycleway"}

ROAD_FEATURES = [
    "km_motorway",
    "km_trunk",
    "km_primary",
    "km_secondary",
    "km_tertiary",
    "km_local",
    "km_service",
    "km_walk",
    "km_cycle",
]
POINT_FEATURES = [
    "junctions",
    "signals",
    "crossings",
    "bus_stops",
    "roundabouts",
    "stations",
    "nightlife",
    "food",
    "shops",
    "schools",
    "fuel",
    "parking",
]
#: Speed-limit and lane features (see the module docstring). Additive, so they
#: also get a ring_ version.
ATTRIBUTE_FEATURES = ["km_fast", "lane_km", "fast_road"]
FEATURES = ROAD_FEATURES + POINT_FEATURES + ATTRIBUTE_FEATURES
#: Tag coverage of major roads (motorway to secondary, ramps left out), km.
#: Not model inputs: they feed the km-share mapping check.
COVERAGE_COLUMNS = ["km_major", "km_major_maxspeed", "km_major_lanes"]
MAJOR = {"motorway", "trunk", "primary", "secondary"}

#: km/h from which a street counts as fast: 50 mph, the limit of urban
#: expressways in New York and Chicago, and of most UAE trunk roads.
FAST_KMH = 80.0
#: A cell with this much motorway or trunk road is a fast road (as serve.py).
FAST_ROAD_KM = 0.3
#: Below this many tagged km of a class in an extract, the fallback is used.
MIN_TAGGED_KM = 5.0
FALLBACK_SPEED_KMH = {"motorway": 110.0, "trunk": 90.0, "primary": 60.0, "secondary": 50.0, "tertiary": 50.0, "local": 30.0}
FALLBACK_LANES = {"motorway": 2.0, "trunk": 2.0, "primary": 2.0, "secondary": 2.0, "tertiary": 2.0, "local": 2.0}
MPH = 1.609344
#: Implicit limits written as a code instead of a number.
SPEED_CODES = {
    "none": 130.0,  # German motorways without a limit: the advisory 130
    "walk": 7.0,
    "living_street": 7.0,
    "urban": 50.0,
    "rural": None,  # differs by country: handled below
    "motorway": None,
    "nsl_single": 60 * MPH,
    "nsl_dual": 70 * MPH,
    "nsl_restricted": 30 * MPH,
}
RURAL = {"de": 100.0, "fr": 80.0, "at": 100.0}
MOTORWAY = {"de": 130.0, "fr": 130.0, "gb": 70 * MPH, "uk": 70 * MPH}


def parse_maxspeed(value: str | None) -> float | None:
    """A maxspeed tag in km/h, or None when it says nothing usable.

    Handles "50", "30 mph", "50;70" (the first value), "none", "walk" and
    country codes such as "DE:urban", "DE:rural", "GB:nsl_dual", "DE:zone30".
    """
    if not value:
        return None
    text = str(value).strip().lower().split(";")[0].split("|")[0].strip()
    country, _, code = text.rpartition(":")
    if code in SPEED_CODES:
        speed = SPEED_CODES[code]
        if code == "rural":
            speed = RURAL.get(country[:2])
        elif code == "motorway":
            speed = MOTORWAY.get(country[:2])
        return speed
    zone = re.search(r"zone:?(\d+)", text)
    if zone:
        return float(zone.group(1))
    number = re.match(r"^(\d+(?:\.\d+)?)\s*(mph|km/h|kmh|kph)?$", text)
    if not number:
        return None
    speed = float(number.group(1)) * (MPH if number.group(2) == "mph" else 1.0)
    return speed if 5.0 <= speed <= 160.0 else None


def parse_lanes(value: str | None) -> float | None:
    """A lanes tag as a number ("3", "2;3" -> the first), or None."""
    if not value:
        return None
    match = re.match(r"^\s*(\d+)", str(value))
    if not match:
        return None
    lanes = float(match.group(1))
    return lanes if 1.0 <= lanes <= 12.0 else None


def _weighted_median(pairs: list[tuple[float, float]]) -> float:
    """Median of values weighted by km: [(value, km), ...]."""
    pairs = sorted(pairs)
    half = sum(km for _, km in pairs) / 2.0
    running = 0.0
    for value, km in pairs:
        running += km
        if running >= half:
            return value
    return pairs[-1][0]


def class_defaults(attrs: dict) -> dict:
    """Typical speed and lanes per class from the tagged streets of one extract.

    ``attrs`` maps (cell, class, major, speed, lanes) to km, with None for an
    untagged value.
    """
    speeds: dict[str, list] = defaultdict(list)
    lanes: dict[str, list] = defaultdict(list)
    for (_, klass, _, speed, lane), km in attrs.items():
        if speed is not None:
            speeds[klass].append((speed, km))
        if lane is not None:
            lanes[klass].append((lane, km))
    out = {}
    for klass in FALLBACK_SPEED_KMH:
        tagged_speed = sum(km for _, km in speeds[klass])
        tagged_lanes = sum(km for _, km in lanes[klass])
        out[klass] = {
            "speed_kmh": _weighted_median(speeds[klass]) if tagged_speed >= MIN_TAGGED_KM else FALLBACK_SPEED_KMH[klass],
            "lanes": _weighted_median(lanes[klass]) if tagged_lanes >= MIN_TAGGED_KM else FALLBACK_LANES[klass],
            "tagged_km_speed": round(tagged_speed, 1),
            "tagged_km_lanes": round(tagged_lanes, 1),
        }
    return out


def attribute_columns(attrs: dict, defaults: dict) -> dict[tuple[str, str], float]:
    """{(cell, column): value} for ATTRIBUTE_FEATURES (bar fast_road) and COVERAGE_COLUMNS."""
    out: dict[tuple[str, str], float] = defaultdict(float)
    for (cell, klass, major, speed, lane), km in attrs.items():
        typical = defaults[klass]
        if (typical["speed_kmh"] if speed is None else speed) >= FAST_KMH:
            out[(cell, "km_fast")] += km
        out[(cell, "lane_km")] += km * (typical["lanes"] if lane is None else lane)
        if major:
            out[(cell, "km_major")] += km
            if speed is not None:
                out[(cell, "km_major_maxspeed")] += km
            if lane is not None:
                out[(cell, "km_major_lanes")] += km
    return out

NIGHTLIFE = {"bar", "pub", "nightclub", "biergarten"}
FOOD = {"restaurant", "fast_food", "cafe", "food_court"}
SCHOOLS = {"school", "college", "university", "kindergarten"}

EARTH_M = 6_371_008.8


def _haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * EARTH_M * math.asin(min(1.0, math.sqrt(a)))


def _point_categories(tags) -> list[str]:
    out = []
    highway = tags.get("highway")
    if highway == "traffic_signals":
        out.append("signals")
    elif highway == "crossing":
        out.append("crossings")
    elif highway == "bus_stop":
        out.append("bus_stops")
    amenity = tags.get("amenity")
    if amenity in NIGHTLIFE:
        out.append("nightlife")
    elif amenity in FOOD:
        out.append("food")
    elif amenity in SCHOOLS:
        out.append("schools")
    elif amenity == "fuel":
        out.append("fuel")
    elif amenity == "parking":
        out.append("parking")
    if "shop" in tags:
        out.append("shops")
    if tags.get("railway") == "station" or tags.get("public_transport") == "station":
        out.append("stations")
    return out


def extract(path: str, bbox: tuple[float, float, float, float], *, log=print) -> pd.DataFrame:
    """Features for every cell with any mapped road or place inside ``bbox``.

    ``bbox`` is (south, west, north, east). Returns a frame indexed by H3 cell
    id with one column per name in FEATURES.
    """
    south, west, north, east = bbox

    def inside(lat: float, lon: float) -> bool:
        return south <= lat <= north and west <= lon <= east

    lengths: dict[tuple[str, str], float] = defaultdict(float)
    #: (cell, class, major, speed or None, lanes or None) -> km, streets only.
    attrs: dict[tuple, float] = defaultdict(float)
    points: dict[tuple[str, str], int] = defaultdict(int)
    # Street ends per node, for junctions: interior nodes count twice.
    node_ids = array("q")
    node_lat = array("d")
    node_lon = array("d")

    started = time.time()
    seen_ways = 0
    processor = (
        osmium.FileProcessor(path)
        .with_locations()
        .with_filter(osmium.filter.KeyFilter("highway", "amenity", "shop", "railway", "public_transport", "junction"))
    )
    for obj in processor:
        if obj.is_node():
            categories = _point_categories(obj.tags)
            if not categories:
                continue
            location = obj.location
            if not location.valid() or not inside(location.lat, location.lon):
                continue
            cell = h3.latlng_to_cell(location.lat, location.lon, RESOLUTION)
            for category in categories:
                points[(cell, category)] += 1
            continue

        if not obj.is_way():
            continue
        tags = obj.tags
        highway = tags.get("highway")
        nodes = obj.nodes
        if len(nodes) < 2:
            continue
        try:
            first, last = nodes[0].location, nodes[len(nodes) - 1].location
        except osmium.InvalidLocationError:
            continue
        if not (first.valid() and last.valid()):
            continue
        if not inside(first.lat, first.lon) and not inside(last.lat, last.lon):
            continue

        # Places drawn as areas (a restaurant's building) count once, at their centre.
        if highway is None:
            categories = _point_categories(tags)
            if categories:
                lats = [n.location.lat for n in nodes if n.location.valid()]
                lons = [n.location.lon for n in nodes if n.location.valid()]
                if lats:
                    cell = h3.latlng_to_cell(sum(lats) / len(lats), sum(lons) / len(lons), RESOLUTION)
                    for category in categories:
                        points[(cell, category)] += 1
            continue

        if highway in DRIVE_CLASS:
            feature = "km_" + DRIVE_CLASS[highway]
        elif highway in WALK:
            feature = "km_walk"
        elif highway in CYCLE:
            feature = "km_cycle"
        else:
            continue
        seen_ways += 1

        if tags.get("junction") in ("roundabout", "circular") and feature != "km_service":
            location = first
            points[(h3.latlng_to_cell(location.lat, location.lon, RESOLUTION), "roundabouts")] += 1

        street = highway in DRIVE_CLASS and highway != "service"
        if street:
            attr_key = (
                DRIVE_CLASS[highway],
                highway in MAJOR,
                parse_maxspeed(tags.get("maxspeed") or tags.get("maxspeed:forward")),
                parse_lanes(tags.get("lanes")),
            )
        previous = None
        count = len(nodes)
        for index, node in enumerate(nodes):
            location = node.location
            if not location.valid():
                previous = None
                continue
            lat, lon = location.lat, location.lon
            if street:
                ends = 1 if index in (0, count - 1) else 2
                for _ in range(ends):
                    node_ids.append(node.ref)
                    node_lat.append(lat)
                    node_lon.append(lon)
            if previous is not None:
                plat, plon = previous
                metres = _haversine_m(plat, plon, lat, lon)
                pieces = max(1, math.ceil(metres / PIECE_M))
                share = metres / pieces / 1000.0
                for k in range(pieces):
                    t = (k + 0.5) / pieces
                    mlat, mlon = plat + (lat - plat) * t, plon + (lon - plon) * t
                    if inside(mlat, mlon):
                        cell = h3.latlng_to_cell(mlat, mlon, RESOLUTION)
                        lengths[(cell, feature)] += share
                        if street:
                            attrs[(cell, *attr_key)] += share
            previous = (lat, lon)

    log(f"    ways {seen_ways:,}, street ends {len(node_ids):,} ({time.time() - started:.0f}s)")

    # Junctions: three or more street ends at one node.
    if len(node_ids):
        ids = np.frombuffer(node_ids, dtype=np.int64)
        unique, first_index, ends = np.unique(ids, return_index=True, return_counts=True)
        junction_index = first_index[ends >= 3]
        lat_arr = np.frombuffer(node_lat, dtype=np.float64)[junction_index]
        lon_arr = np.frombuffer(node_lon, dtype=np.float64)[junction_index]
        for lat, lon in zip(lat_arr.tolist(), lon_arr.tolist()):
            if inside(lat, lon):
                points[(h3.latlng_to_cell(lat, lon, RESOLUTION), "junctions")] += 1

    defaults = class_defaults(attrs)
    log("    untagged streets take: " + ", ".join(
        f"{k} {v['speed_kmh']:.0f} km/h x{v['lanes']:g}" for k, v in defaults.items()
    ))
    rows: dict[str, dict[str, float]] = defaultdict(dict)
    for (cell, feature), value in lengths.items():
        rows[cell][feature] = value
    for (cell, feature), value in points.items():
        rows[cell][feature] = value
    for (cell, feature), value in attribute_columns(attrs, defaults).items():
        rows[cell][feature] = value
    frame = pd.DataFrame.from_dict(rows, orient="index").reindex(columns=FEATURES + COVERAGE_COLUMNS).fillna(0.0)
    frame["fast_road"] = ((frame["km_motorway"] + frame["km_trunk"]) >= FAST_ROAD_KM).astype(float)
    frame.index.name = "cell"
    frame.attrs["road_defaults"] = defaults
    log(f"    {len(frame):,} cells with features ({time.time() - started:.0f}s)")
    return frame
