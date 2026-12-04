"""The response-gap map: where crash risk is high and a hospital is far.

Each scored place is sorted by two questions: is the crash risk here high at
this hour, and is a mapped hospital far away? The answer that matters to a
planner is the corner where both are true.

What this is not is as important as what it is. The distance is a straight line
from the middle of a map cell, not a drive, so it says nothing about ambulance
times. A mapped hospital may not have an emergency department: OpenStreetMap
says so for few of them. Both limits go to the user with the numbers.
"""
from __future__ import annotations

import os
from typing import Callable, Iterable, Sequence

import numpy as np
import pandas as pd

HOSPITALS_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "global_model", "artifacts", "hospitals.csv")
#: Design choices, not response-time standards: both are shown to the user.
FAR_KM = 5.0
HIGH_PERCENTILE = 75.0
RANKED = 8
#: The map asks for the cells around what it is looking at.
MAP_RADIUS_KM = 15.0
EARTH_KM = 6371.0

NOTE = (
    "Distance is a straight line to the nearest hospital on OpenStreetMap, so it can "
    "cross water. It is not a drive or an ambulance time, and not every mapped hospital "
    "has an emergency department."
)


class Hospitals:
    """The mapped hospitals of the regions the map serves."""

    def __init__(self, path: str = HOSPITALS_FILE):
        self.table = pd.read_csv(path, keep_default_na=False) if os.path.exists(path) else None

    @property
    def available(self) -> bool:
        return self.table is not None and len(self.table) > 0

    def region(self, key: str) -> pd.DataFrame:
        if self.table is None:
            return pd.DataFrame()
        return self.table[self.table["region"] == key]


def nearest(lats: Sequence[float], lons: Sequence[float], hospitals: pd.DataFrame) -> tuple[np.ndarray, np.ndarray]:
    """Straight-line km to the nearest hospital for each point, and which one."""
    lat = np.radians(np.asarray(lats, dtype=float))[:, None]
    lon = np.radians(np.asarray(lons, dtype=float))[:, None]
    h_lat = np.radians(hospitals["lat"].to_numpy(dtype=float))[None, :]
    h_lon = np.radians(hospitals["lon"].to_numpy(dtype=float))[None, :]
    half = np.sin((h_lat - lat) / 2.0) ** 2 + np.cos(lat) * np.cos(h_lat) * np.sin((h_lon - lon) / 2.0) ** 2
    km = 2.0 * EARTH_KM * np.arcsin(np.sqrt(np.clip(half, 0.0, 1.0)))
    return km.min(axis=1), km.argmin(axis=1)


def quadrant(km: float, percentile: float) -> str:
    high, far = percentile >= HIGH_PERCENTILE, km >= FAR_KM
    if high:
        return "gap" if far else "covered"
    return "remote" if far else "near"


def summarise(cells: Iterable[dict], hospitals: pd.DataFrame, *, centre: Sequence[float]) -> dict:
    """Sort every scored place, and rank the gaps by risk."""
    cells = list(cells)
    if not cells or hospitals.empty:
        return {"counts": {}, "cells": [], "ranked": []}
    km, which = nearest([cell["lat"] for cell in cells], [cell["lon"] for cell in cells], hospitals)
    names = hospitals["name"].tolist()
    counts = {"gap": 0, "covered": 0, "remote": 0, "near": 0}
    rows = []
    for cell, distance, index in zip(cells, km, which):
        kind = quadrant(float(distance), float(cell["percentile"]))
        counts[kind] += 1
        rows.append(
            {
                "cell": cell["cell"],
                "lat": float(cell["lat"]),
                "lon": float(cell["lon"]),
                "name": cell.get("name"),
                "percentile": round(float(cell["percentile"]), 1),
                "km": round(float(distance), 1),
                "quadrant": kind,
                "hospital": names[int(index)] or "an unnamed hospital",
            }
        )
    # With no gaps the honest list is the high-risk places furthest from help: the
    # line stays where it is rather than moving until something falls outside it.
    gaps = [row for row in rows if row["quadrant"] == "gap"]
    if gaps:
        ranked = sorted(gaps, key=lambda row: (row["percentile"], row["km"]), reverse=True)[:RANKED]
    else:
        high = [row for row in rows if row["quadrant"] == "covered"]
        ranked = sorted(high, key=lambda row: (row["km"], row["percentile"]), reverse=True)[:RANKED]
    near, _ = nearest([row["lat"] for row in rows], [row["lon"] for row in rows], pd.DataFrame({"lat": [centre[0]], "lon": [centre[1]]}))
    shown = [
        {key: row[key] for key in ("cell", "km", "quadrant", "hospital")}
        for row, distance in zip(rows, near)
        if distance <= MAP_RADIUS_KM
    ]
    return {"counts": counts, "cells": shown, "ranked": ranked}


def here(lat: float, lon: float, hospitals: pd.DataFrame) -> dict | None:
    """The nearest hospital to one place."""
    if hospitals.empty:
        return None
    km, which = nearest([lat], [lon], hospitals)
    row = hospitals.iloc[int(which[0])]
    return {
        "km": round(float(km[0]), 1),
        "hospital": row["name"] or "an unnamed hospital",
        "emergency_tagged": row["emergency"] == "yes",
    }


NO_HOSPITAL_DATA = "Hospital data covers New York and the UAE only."


def route_help(
    segments: list[dict],
    region_of: Callable[[float, float], str | None],
    hospitals_for: Callable[[str], pd.DataFrame],
) -> dict:
    """If something goes wrong on this route, how far away is help?

    Each stretch inside a region with a hospital list gets ``hospital_km``, the
    straight line from its middle to the nearest mapped hospital. The summary
    says how far the route gets from help, how much of it is far, and how much
    is both far and high-risk: the stretches where a crash is likeliest and help
    is furthest. Information only: it never changes a score or a recommendation.
    """
    total_m = sum(float(segment.get("length_m") or 0.0) for segment in segments)
    groups: dict[str, list[dict]] = {}
    for segment in segments:
        midpoint = segment.get("midpoint") or []
        if len(midpoint) < 2:
            continue
        region = region_of(float(midpoint[0]), float(midpoint[1]))
        if region is not None:
            groups.setdefault(region, []).append(segment)
    for region, items in groups.items():
        hospitals = hospitals_for(region)
        if hospitals.empty:
            continue
        km, _ = nearest([s["midpoint"][0] for s in items], [s["midpoint"][1] for s in items], hospitals)
        for segment, distance in zip(items, km):
            segment["hospital_km"] = round(float(distance), 1)

    known = [segment for segment in segments if segment.get("hospital_km") is not None]
    if not known or total_m <= 0:
        return {"available": False, "reason": NO_HOSPITAL_DATA}

    def metres(items: Iterable[dict]) -> float:
        return sum(float(item.get("length_m") or 0.0) for item in items)

    def km_of(items: Iterable[dict]) -> float:
        return round(metres(items) / 1000.0, 1)

    far = [s for s in known if s["hospital_km"] >= FAR_KM]
    gap = [s for s in far if (s.get("percentile") or 0.0) >= HIGH_PERCENTILE]
    furthest = max(known, key=lambda s: s["hospital_km"])
    # The longest unbroken run of road far from help, in route order.
    longest = run = 0.0
    for segment in segments:
        if segment.get("hospital_km") is not None and segment["hospital_km"] >= FAR_KM:
            run += float(segment.get("length_m") or 0.0)
            longest = max(longest, run)
        else:
            run = 0.0
    return {
        "available": True,
        "coverage": round(min(1.0, metres(known) / total_m), 3),
        "max_km": furthest["hospital_km"],
        "max_at_km": furthest.get("from_km"),
        "max_street": furthest.get("street"),
        "far_km": km_of(far),
        "longest_far_km": round(longest / 1000.0, 1),
        "gap_km": km_of(gap),
        "far_threshold_km": FAR_KM,
        "high_percentile": HIGH_PERCENTILE,
        "note": NOTE,
    }
