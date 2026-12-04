"""Add speed limits, lanes and the fast-road flag to the served model, only if they earn it.

The served model (``global-2026.11.04-1``, six cities, the "roads" features)
stays unless ALL of these pass. Rules fixed before any score of the new model
was seen; they are retrain_with_dubai.py's four rules with today's served model
as the "before", plus the mapping rule for the new tags:

0. Mapping: on major roads the UAE has speed limits and lane counts tagged on
   at least half the share of road km of the least-mapped training city
   (``tag_coverage_check``). Untagged streets take their class's typical value
   in the same extract, in training and serving alike.
A. Later years: six cities 2021-2023 with "roads_speed" beats "roads" on Dubai
   2024-2025 (lower deviance and higher top-decile lift).
B. Unseen districts: the same, on Dubai hexes held out of training (5 folds by
   H3 resolution-5 parent), both feature sets trained the same way.
C. No harm: leave-one-city-out across six cities, 2021-2023 -> 2024-2025,
   passes the original gate (beating the baseline in at least 5 of 6).
D. Untouched year: the final "roads_speed" model (every city, 2021-2025) beats
   the served model on Dubai 2026 (January to the newest export), which no
   model trained on.

Usage (after build_cities.py has added the new columns):
    python retrain_road_features.py
    python publish_regions.py        # only if it printed "adopted: True"
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import time
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

import h3  # noqa: E402
import joblib  # noqa: E402
import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402

from global_model.retrain_with_dubai import Part, better, brief, build_dubai, show  # noqa: E402
from global_model.sources import CITIES, WORK, YEARS  # noqa: E402
from global_model.train_global import (  # noqa: E402
    ARTIFACTS, BASELINE, CANDIDATES, GATE, TIME_FEATURES, CityData, evaluate, fit, leave_one_out, predict,
    summary, tag_coverage_check,
)
from global_model.validate_dubai import TEST_YEARS, TRAIN_YEARS, counts_for, load  # noqa: E402

VERSION = "global-2026.12.04-1"
OLD, NEW = "roads", "roads_speed"
FOLDS = 5
BACKUP = os.path.join(WORK, "before_road_features")
FILES = ["global_crash_model.joblib", "global_crash_metadata.json", "dubai_retrain.json"]
REPORT = "road_features_retrain.json"


def log(message: str) -> None:
    print(message, flush=True)


def main() -> None:
    started = time.time()
    # The served model, kept for rule D and as the backup.
    os.makedirs(BACKUP, exist_ok=True)
    if not os.path.exists(os.path.join(BACKUP, FILES[0])):
        for name in FILES:
            shutil.copy2(os.path.join(ARTIFACTS, name), os.path.join(BACKUP, name))
    with open(os.path.join(BACKUP, FILES[1]), encoding="utf-8") as handle:
        served_meta = json.load(handle)
    served = joblib.load(os.path.join(BACKUP, FILES[0]))
    log(f"served: {served_meta['version']} ({served_meta['feature_set']})")

    dubai = build_dubai()
    five = {key: CityData(key) for key in CITIES}
    six = {**five, "dubai": dubai}

    # 0: mapping.
    region = pd.read_csv(os.path.join(WORK, "uae_cells.csv.gz"), index_col="cell")
    coverage = tag_coverage_check({key: city.table for key, city in five.items()}, region)
    for tag, row in coverage.items():
        log(
            f"0 mapping {tag}: UAE {row['region']:.0%} of major-road km, least-mapped city "
            f"{min(row['training_cities'].values()):.0%} -> {'usable' if row['usable'] else 'NOT usable'}"
        )
    mapping_ok = all(row["usable"] for row in coverage.values())

    old_features, new_features = CANDIDATES[OLD], CANDIDATES[NEW]
    base = [(c, c.years(TRAIN_YEARS)) for c in five.values()]
    dubai_train = dubai.years(TRAIN_YEARS)
    dubai_test = dubai.years(TEST_YEARS)
    train = base + [(dubai, dubai_train)]

    # A: later years.
    a_old = evaluate(predict(fit(train, old_features), dubai, old_features), dubai_test)
    a_new = evaluate(predict(fit(train, new_features), dubai, new_features), dubai_test)
    show("A later years", a_old, a_new)

    # B: unseen districts, both feature sets on the same folds.
    parents = sorted({h3.cell_to_parent(c, 5) for c in dubai.table.index})
    rng = np.random.default_rng(7)
    fold_of = dict(zip(rng.permutation(parents), np.arange(len(parents)) % FOLDS))
    folds = np.array([fold_of[h3.cell_to_parent(c, 5)] for c in dubai.table.index])
    oof = {OLD: np.zeros(dubai_test.shape), NEW: np.zeros(dubai_test.shape)}
    for fold in range(FOLDS):
        out = folds == fold
        for name, features in ((OLD, old_features), (NEW, new_features)):
            model = fit(base + [(Part(dubai, ~out), dubai_train[~out])], features)
            oof[name][out] = predict(model, Part(dubai, out), features)
        log(f"  fold {fold}: {int(out.sum())} cells")
    b_old, b_new = evaluate(oof[OLD], dubai_test), evaluate(oof[NEW], dubai_test)
    show("B unseen districts", b_old, b_new)

    # C: no harm.
    per_city = leave_one_out(six, TRAIN_YEARS, TEST_YEARS, ["time_only", BASELINE, NEW])
    gate_summary = summary(per_city, NEW, list(six))
    checks = {
        "beats_baseline": gate_summary["beats_baseline_in"] >= GATE["beats_baseline_in_at_least"] + 1,
        "mean_top_decile_lift": gate_summary["mean_top_decile_lift"] >= GATE["mean_top_decile_lift"],
        "min_top_decile_lift": gate_summary["min_top_decile_lift"] >= GATE["min_top_decile_lift"],
        "mean_cell_spearman": gate_summary["mean_cell_spearman"] >= GATE["mean_cell_spearman"],
    }
    checks["passed"] = all(checks.values())
    log(f"C six-city gate: {gate_summary} {checks}")

    # D: the untouched year, served model against the final new model.
    final = fit([(c, c.counts.sum(axis=1)) for c in six.values()], new_features)
    raw, notes_2026 = load(years=(2026,))
    observed = counts_for(raw[raw["severe"]], list(dubai.table.index))
    d_old = evaluate(predict(served, dubai, list(served_meta["static_features"])), observed)
    d_new = evaluate(predict(final, dubai, new_features), observed)
    show("D Dubai 2026", d_old, d_new)

    rules = {
        "mapping": mapping_ok,
        "later_years": better(a_new, a_old),
        "unseen_districts": better(b_new, b_old),
        "six_city_gate": checks["passed"],
        "untouched_2026": better(d_new, d_old),
    }
    adopted = all(rules.values())
    road_defaults = {}
    for key in [*CITIES, "uae"]:
        with open(os.path.join(WORK, f"{key}_meta.json"), encoding="utf-8") as handle:
            road_defaults[key] = json.load(handle).get("road_defaults")
    report = {
        "version": VERSION,
        "replaces": served_meta["version"],
        "adopted": adopted,
        "rules": rules,
        "features_added": [f for f in new_features if f not in old_features],
        "tag_coverage": coverage,
        "road_defaults": road_defaults,
        "dubai_2026": {
            "newest_file": notes_2026.get("newest_file"),
            "serious_records": int(observed.sum()),
        },
        "later_years": {"before": brief(a_old), "after": brief(a_new)},
        "unseen_districts": {"before": brief(b_old), "after": brief(b_new)},
        "six_city_gate": {"summary": gate_summary, "checks": checks},
        "untouched_2026": {"before": brief(d_old), "after": brief(d_new)},
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    with open(os.path.join(ARTIFACTS, REPORT), "w", encoding="utf-8") as handle:
        json.dump(report, handle, indent=2)
    log(f"rules {rules}; adopted: {adopted}")

    if adopted:
        meta = dict(served_meta)
        meta["version"] = VERSION
        meta["created_at"] = report["created_at"]
        meta["status"] = "approved"
        meta["feature_set"] = NEW
        meta["static_features"] = new_features
        meta["features"] = new_features + TIME_FEATURES
        meta["training"] = dict(served_meta["training"])
        meta["training"]["dubai"] = {
            "name": "Dubai", "country": "AE", "cells": len(dubai.table),
            "crashes": int(dubai.counts.sum()), "years": list(YEARS),
        }
        meta["mapping_check"] = dict(served_meta["mapping_check"])
        meta["mapping_check"]["tag_coverage"] = {
            "rule": "speed limit and lanes: the region's share of tagged major-road km is at least "
            "0.5x the least-mapped training city's; untagged streets take their class's typical value",
            "tags": coverage,
            "road_defaults": road_defaults,
        }
        meta["protocol"] = dict(served_meta["protocol"])
        meta["protocol"]["gate"] = "other cities 2021-2023 -> held-out city 2024-2025 (six cities)"
        meta["gate"] = dict(served_meta["gate"])
        meta["gate"].update(summary=gate_summary, checks=checks, per_city=per_city, best_summary=None)
        meta["road_features_retrain"] = {k: report[k] for k in ("replaces", "rules", "features_added")}
        joblib.dump(final, os.path.join(ARTIFACTS, FILES[0]), compress=3)
        with open(os.path.join(ARTIFACTS, FILES[1]), "w", encoding="utf-8") as handle:
            json.dump(meta, handle, indent=2)
        # The card's "retrain" block: the four rules of the model now served.
        with open(os.path.join(BACKUP, FILES[2]), encoding="utf-8") as handle:
            previous = json.load(handle)
        card = {
            "version": VERSION,
            "adopted": True,
            "rules": {k: v for k, v in rules.items() if k != "mapping"},
            "later_years": report["later_years"],
            "unseen_districts": report["unseen_districts"],
            "untouched_2026": report["untouched_2026"],
            "before": "the served six-city model without speed limits and lanes (" + served_meta["version"] + ")",
            "previous": previous,
        }
        with open(os.path.join(ARTIFACTS, FILES[2]), "w", encoding="utf-8") as handle:
            json.dump(card, handle, indent=2)
        log(f"adopted {VERSION}; now run publish_regions.py")
    log(f"done in {time.time() - started:.0f}s")


if __name__ == "__main__":
    main()
