"""How severe recorded collisions are, per UAE hex: a second number beside the score.

The served score already counts only the collisions Dubai Police rate serious
(the label ends in "بليغ", or the rare "متوسط"), so it is as severity-weighted
as this label allows: counting minor collisions too, at any weight, ranks
Emirates Road *lower* (it has fewer minor bumps for each serious crash). What
the score cannot show is that on fast roads a larger share of collisions is
serious, and more of them are rollovers. This module measures that, for the
app to say in words, without changing the score or its band:

* ``sev_road``: the numbered road (OSM ``ref``, e.g. E611) most of the hex's
  length belongs to, if any.
* ``sev_collisions``: Dubai Police collisions behind the shares below.
* ``sev_serious_share`` / ``sev_rollover_share``: the shares of those
  collisions rated serious, and that were rollovers.
* ``sev_basis``: where they come from.
  3 = the whole road's Dubai stretch, pooled (a hex on a numbered road with at
  least ROAD_MIN_COLLISIONS records along it in Dubai, wherever the hex is:
  this is what the RAK stretch of Emirates Road, with no records of its own,
  is described by);
  1 = this hex's own records, shrunk towards the Dubai-wide share with the
  weight of PRIOR_COLLISIONS collisions;
  2 = no records, a fast road: the average of Dubai's fast-road hexes;
  0 = no records: the Dubai average.
* ``truck_all_hours``: the hex is on a road open to heavy trucks at every hour
  while the others close at peak times: Emirates Road (E611), exempt from the
  truck restrictions of 1 October 2026 (RTA press release, 26 September 2026:
  https://www.rta.ae/wps/portal/rta/ae/home/news-and-media/all-news/NewsDetails/truck-movement-restrictions-during-peak-periods-on-dubai-roads-from-1-october-2026).
"""
from __future__ import annotations

import math
import os
import re
from collections import defaultdict

import h3
import numpy as np
import pandas as pd

from global_model.osm_features import RESOLUTION
from global_model.sources import RAW, YEARS

PRIOR_COLLISIONS = 100.0
ROAD_MIN_COLLISIONS = 500
ROLLOVER = re.compile("تدهور|انقلاب")
#: Numbered UAE roads: E (federal / inter-emirate) and D (Dubai) routes.
ROAD_REF = re.compile(r"\b([ED])\s?(\d{1,3})\b")
#: Roads open to heavy trucks at every hour, see the docstring.
TRUCK_ALL_HOURS = {"E611"}
ROAD_CLASSES = {"motorway", "motorway_link", "trunk", "trunk_link", "primary", "primary_link"}
COLUMNS = ["sev_road", "sev_collisions", "sev_serious_share", "sev_rollover_share", "sev_basis", "truck_all_hours"]
SOURCE = "Dubai Police traffic incidents (data.dubai), collisions 2021-2025"


def road_cells(pbf: str | None = None) -> dict[str, dict[str, int]]:
    """{cell: {road ref: number of 100 m points}} for numbered motorway, trunk and primary roads."""
    import osmium

    path = pbf or os.path.join(RAW, "osm", "gcc-states.osm.pbf")
    out: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))

    class Handler(osmium.SimpleHandler):
        def way(self, way):
            if way.tags.get("highway") not in ROAD_CLASSES:
                return
            refs = {f"{letter}{number}" for letter, number in ROAD_REF.findall(way.tags.get("ref", ""))}
            if not refs:
                return
            try:
                points = [(node.lat, node.lon) for node in way.nodes]
            except osmium.InvalidLocationError:
                return
            for (a, b), (c, d) in zip(points, points[1:]):
                steps = max(1, int(math.hypot((c - a) * 111_200, (d - b) * 101_000) // 100))
                for i in range(steps):
                    cell = h3.latlng_to_cell(a + (c - a) * i / steps, b + (d - b) * i / steps, RESOLUTION)
                    for ref in refs:
                        out[cell][ref] += 1

    Handler().apply_file(path, locations=True)
    return {cell: dict(refs) for cell, refs in out.items()}


def shrunk(part: np.ndarray, total: np.ndarray, prior: float) -> np.ndarray:
    """(part + k * prior) / (total + k): a share pulled towards ``prior``."""
    return (part + PRIOR_COLLISIONS * prior) / (total + PRIOR_COLLISIONS)


def severity_columns(
    table: pd.DataFrame, collisions: pd.DataFrame, roads: dict[str, dict[str, int]]
) -> tuple[pd.DataFrame, dict]:
    """COLUMNS for every row of ``table`` (indexed by cell, with ``fast_road``).

    ``collisions``: one row per Dubai Police collision with ``cell``, ``severe``
    (as validate_dubai.load) and ``acci_name``. ``roads``: ``road_cells()``.
    """
    index = {cell: i for i, cell in enumerate(table.index)}
    rows = collisions["cell"].map(index)
    kept = collisions[rows.notna()]
    rows = rows[rows.notna()].astype(int).to_numpy()
    n = len(table)
    total = np.bincount(rows, minlength=n).astype(float)
    serious = np.bincount(rows, weights=kept["severe"].to_numpy(dtype=float), minlength=n)
    rollover = np.bincount(
        rows, weights=kept["acci_name"].astype(str).str.contains(ROLLOVER).to_numpy(dtype=float), minlength=n
    )
    fast = table["fast_road"].to_numpy() > 0
    recorded = total > 0
    dubai = {
        "serious_share": float(serious.sum() / total.sum()),
        "rollover_share": float(rollover.sum() / total.sum()),
        "collisions": int(total.sum()),
    }
    on_fast = recorded & fast
    dubai["fast_road_serious_share"] = float(serious[on_fast].sum() / total[on_fast].sum())
    dubai["fast_road_rollover_share"] = float(rollover[on_fast].sum() / total[on_fast].sum())
    dubai["fast_road_collisions"] = int(total[on_fast].sum())

    # The road each hex mostly belongs to, and each road's pooled Dubai records.
    main_road = np.array(
        [max(roads[c].items(), key=lambda kv: (kv[1], kv[0]))[0] if c in roads else "" for c in table.index],
        dtype=object,
    )
    per_road: dict[str, dict] = {}
    for ref in sorted(set(main_road) - {""}):
        on = main_road == ref
        if total[on].sum() >= ROAD_MIN_COLLISIONS:
            per_road[ref] = {
                "collisions": int(total[on].sum()),
                "serious_share": float(serious[on].sum() / total[on].sum()),
                "rollover_share": float(rollover[on].sum() / total[on].sum()),
                "hexes_with_records": int((on & recorded).sum()),
            }

    basis = np.where(recorded, 1, np.where(fast, 2, 0))
    count = total.copy()
    serious_share = np.where(recorded, shrunk(serious, total, dubai["serious_share"]), dubai["serious_share"])
    rollover_share = np.where(recorded, shrunk(rollover, total, dubai["rollover_share"]), dubai["rollover_share"])
    no_record_fast = basis == 2
    serious_share[no_record_fast] = dubai["fast_road_serious_share"]
    rollover_share[no_record_fast] = dubai["fast_road_rollover_share"]
    count[no_record_fast] = dubai["fast_road_collisions"]
    count[basis == 0] = dubai["collisions"]
    for ref, row in per_road.items():
        on = main_road == ref
        basis[on] = 3
        serious_share[on] = row["serious_share"]
        rollover_share[on] = row["rollover_share"]
        count[on] = row["collisions"]
    out = pd.DataFrame(
        {
            "sev_road": main_road,
            "sev_collisions": count.astype(int),
            "sev_serious_share": np.round(serious_share, 4),
            "sev_rollover_share": np.round(rollover_share, 4),
            "sev_basis": basis.astype(int),
            "truck_all_hours": [int(any(ref in TRUCK_ALL_HOURS for ref in roads.get(c, {}))) for c in table.index],
        },
        index=table.index,
    )
    dubai.update(source=SOURCE, years=list(YEARS), prior_collisions=PRIOR_COLLISIONS,
                 road_min_collisions=ROAD_MIN_COLLISIONS, roads=per_road)
    return out, dubai
