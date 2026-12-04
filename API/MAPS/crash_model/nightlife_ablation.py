"""Does nightlife add anything the crash model does not already know?

    python -u -m crash_model.nightlife_ablation temporal   (from API/MAPS)
    python -u -m crash_model.nightlife_ablation holdout
    python -u -m crash_model.nightlife_ablation report

Each part runs in its own process and saves when it ends: the two frames do not
fit in memory together on a 16 GB machine.

The served score is model points (0-60, from the crash model's percentile) plus
nightlife points (0-40, from mapped bars within 1 km). The 40 was set by hand,
never tested. Three versions are compared on the same held-out data:

  A  the crash model as it is (no nightlife input)
  B  the same model and settings with one more input: bars within 1 km
  C  the score users see: A's points from its percentile plus nightlife points

A and B are rates, so they get deviance, lift, ranking and calibration. C is a
points score, so it gets ranking only (deviance needs a rate).

Safeguards: the settings are the ones already chosen in metadata, not tuned
here; the test rows (2026) and Brooklyn never touch training or any choice; the
same rows and weights score every version; uncertainty comes from resampling
whole cells (cell-hours of one cell are not independent).

Limits, said up front: the bar list is today's OpenStreetMap, not the bars that
were open in 2020-2025, and bars are not traffic. If B beats A, nightlife adds
information beyond the crash history and housing density the model has. If it
does not, that does not show bars are unrelated to crashes, only that this
feature adds no usable prediction here.
"""
from __future__ import annotations

import gc
import json
import os
import sys

import h3
import numpy as np
import pandas as pd
from sklearn.ensemble import HistGradientBoostingRegressor

HERE = os.path.dirname(os.path.abspath(__file__))
MAPS = os.path.dirname(HERE)
for path in (HERE, MAPS):
    if path not in sys.path:
        sys.path.insert(0, path)

import dataset  # noqa: E402
import train  # noqa: E402
from bars import BarsIndex  # noqa: E402
from model import nightlife_points, points_from_percentile  # noqa: E402
from weather import ensure_weather  # noqa: E402

RADIUS_KM = 1.0  # as served (app.NIGHTLIFE_RADIUS_M)
BOOTSTRAP = 200
SEED = 20261107
OUTPUT = os.path.join(HERE, "nightlife_ablation.json")
BOROUGHS = {code: name for name, code in dataset.BOROUGH_CODE.items()} if hasattr(dataset, "BOROUGH_CODE") else {}


def selected_config() -> dict:
    with open(os.path.join(HERE, "crash_risk_metadata.json"), encoding="utf-8") as handle:
        return json.load(handle)["selected_config"]


def add_bars(frame: pd.DataFrame, index: BarsIndex, cache: dict) -> pd.DataFrame:
    """Bars within 1 km of each row's cell centre, the way the app counts them."""
    cells = [cell for cell in frame["cell"].unique() if cell not in cache]
    if cells:
        centres = [h3.cell_to_latlng(cell) for cell in cells]
        counts = index.counts([lat for lat, _ in centres], [lon for _, lon in centres], radius_km=RADIUS_KM)
        cache.update(zip(cells, map(int, counts)))
    frame = frame.copy()
    frame["bars"] = frame["cell"].map(cache).astype(float)
    return frame


def fit(config: dict, frame: pd.DataFrame, features: list[str]):
    model = HistGradientBoostingRegressor(
        loss="poisson",
        learning_rate=config["learning_rate"],
        max_iter=config["max_iter"],
        max_leaf_nodes=config["max_leaf_nodes"],
        min_samples_leaf=config["min_samples_leaf"],
        l2_regularization=config["l2_regularization"],
        random_state=20261029,
    )
    model.fit(frame[features].astype(float), frame["count"].to_numpy(float), sample_weight=frame["weight"].to_numpy())
    return model


def predict(model, frame: pd.DataFrame, features: list[str]) -> np.ndarray:
    return np.clip(model.predict(frame[features].astype(float)), 1e-9, None)


def weighted_percentile(score: np.ndarray, w: np.ndarray) -> np.ndarray:
    """Each row's percentile (0-100) among all rows by cell-hour weight; ties share one."""
    order = np.argsort(score, kind="stable")
    cum = np.cumsum(w[order])
    below = cum - w[order]
    sorted_score = score[order]
    # Ties take the weight below the whole tie group, as a percentile reference would.
    first = np.searchsorted(sorted_score, sorted_score, side="left")
    pct = np.empty_like(score, dtype=float)
    pct[order] = 100.0 * below[first] / cum[-1]
    return pct


def capture(score: np.ndarray, y: np.ndarray, w: np.ndarray, share: float) -> float:
    """Share of observed crashes in the riskiest `share` of cell-hours.

    Rows tied at the cut are split pro rata, so a tiered score (C) is not
    flattered or punished by an arbitrary tie order.
    """
    crashes = w * y
    total_w, total_c = w.sum(), crashes.sum()
    frame = pd.DataFrame({"s": score, "w": w, "c": crashes}).groupby("s", sort=True)[["w", "c"]].sum()[::-1]
    budget, got = share * total_w, 0.0
    for weight, count in zip(frame["w"].to_numpy(), frame["c"].to_numpy()):
        if budget <= 0:
            break
        take = min(1.0, budget / weight) if weight > 0 else 1.0
        got += take * count
        budget -= take * weight
    return got / total_c if total_c > 0 else float("nan")


def cell_rank_correlation(score: np.ndarray, frame: pd.DataFrame) -> float:
    """Spearman correlation, across cells, of mean predicted score and observed crash rate."""
    w = frame["weight"].to_numpy(float)
    table = pd.DataFrame({"cell": frame["cell"].to_numpy(), "sw": score * w, "c": frame["count"].to_numpy(float) * w, "w": w})
    per_cell = table.groupby("cell")[["sw", "c", "w"]].sum()
    per_cell = per_cell[per_cell["w"] > 0]
    predicted = per_cell["sw"] / per_cell["w"]
    observed = per_cell["c"] / per_cell["w"]
    return float(predicted.rank().corr(observed.rank()))


def rate_metrics(mu: np.ndarray, frame: pd.DataFrame, name: str) -> dict:
    y, w = frame["count"].to_numpy(float), frame["weight"].to_numpy(float)
    base = train.evaluate(y, mu, w, name)
    top = base["calibration"][-1]
    return {
        "poisson_deviance": base["poisson_deviance"],
        "top_decile_lift": base["top_decile_lift"],
        "top_decile_observed_over_predicted": top["observed_rate"] / top["predicted_rate"] if top["predicted_rate"] else None,
        "monotonic_deciles": base["monotonic_deciles"],
        "capture_top_10pct": capture(mu, y, w, 0.10),
        "capture_top_1pct": capture(mu, y, w, 0.01),
        "cell_rank_correlation": cell_rank_correlation(mu, frame),
    }


def rank_metrics(score: np.ndarray, frame: pd.DataFrame) -> dict:
    y, w = frame["count"].to_numpy(float), frame["weight"].to_numpy(float)
    return {
        "capture_top_10pct": capture(score, y, w, 0.10),
        "capture_top_1pct": capture(score, y, w, 0.01),
        "cell_rank_correlation": cell_rank_correlation(score, frame),
    }


def model_points_only(mu: np.ndarray, frame: pd.DataFrame) -> np.ndarray:
    """C0: the app's model points (0/15/30/50/60 from the percentile), no nightlife.

    The control for C: it separates what the point steps cost from what the
    nightlife points cost.
    """
    pct = weighted_percentile(mu, frame["weight"].to_numpy(float))
    return np.array([points_from_percentile(p) for p in np.round(pct, 1)])


def served_score(mu: np.ndarray, frame: pd.DataFrame) -> np.ndarray:
    """C: model points from the percentile, plus nightlife points, as the app adds them."""
    night = frame["bars"].map(nightlife_points).to_numpy(float)
    return np.minimum(100.0, model_points_only(mu, frame) + night)


def bootstrap(frame: pd.DataFrame, mu_a: np.ndarray, mu_b: np.ndarray, score_c: np.ndarray, score_c0: np.ndarray, reps: int = BOOTSTRAP) -> dict:
    """95% intervals for B - A and C - A, resampling whole cells."""
    rng = np.random.default_rng(SEED)
    y, w = frame["count"].to_numpy(float), frame["weight"].to_numpy(float)
    codes, cells = pd.factorize(frame["cell"])
    rows_of = pd.Series(np.arange(len(frame))).groupby(codes).apply(np.asarray).to_list()
    out = {"deviance_b_minus_a": [], "capture10_b_minus_a": [], "capture10_c_minus_a": [], "capture10_c_minus_c0": []}
    for _ in range(reps):
        pick = rng.integers(0, len(cells), len(cells))
        rows = np.concatenate([rows_of[i] for i in pick])
        yy, ww = y[rows], w[rows]
        out["deviance_b_minus_a"].append(
            train.weighted_poisson_deviance(yy, mu_b[rows], ww) - train.weighted_poisson_deviance(yy, mu_a[rows], ww)
        )
        cap_a = capture(mu_a[rows], yy, ww, 0.10)
        out["capture10_b_minus_a"].append(capture(mu_b[rows], yy, ww, 0.10) - cap_a)
        cap_c = capture(score_c[rows], yy, ww, 0.10)
        out["capture10_c_minus_a"].append(cap_c - cap_a)
        out["capture10_c_minus_c0"].append(cap_c - capture(score_c0[rows], yy, ww, 0.10))
    return {
        key: {"mean": float(np.mean(v)), "low_95": float(np.percentile(v, 2.5)), "high_95": float(np.percentile(v, 97.5))}
        for key, v in out.items()
    }


def proxy_check(frame: pd.DataFrame) -> dict:
    """Is the bar count mostly a stand-in for housing density or the crash history?"""
    cells = frame.groupby("cell")[["bars", "housing_density", "hist_rate"]].mean()
    rank = cells.rank()
    return {
        "cells": int(len(cells)),
        "cells_with_bars": int((cells["bars"] > 0).sum()),
        "spearman_bars_housing_density": float(rank["bars"].corr(rank["housing_density"])),
        "spearman_bars_hist_rate": float(rank["bars"].corr(rank["hist_rate"])),
    }


def compare(frame: pd.DataFrame, mu_a: np.ndarray, mu_b: np.ndarray, label: str) -> dict:
    score_c = served_score(mu_a, frame)
    score_c0 = model_points_only(mu_a, frame)
    result = {
        "rows": int(len(frame)),
        "crashes": float((frame["count"] * frame["weight"]).sum()),
        "A_model": rate_metrics(mu_a, frame, "A"),
        "B_model_plus_bars": rate_metrics(mu_b, frame, "B"),
        "C0_model_points_only": rank_metrics(score_c0, frame),
        "C_served_score": rank_metrics(score_c, frame),
    }
    if "borough_code" in frame:
        by_area = {}
        for code, part in frame.groupby("borough_code"):
            rows = frame.index.get_indexer(part.index)
            y, w = part["count"].to_numpy(float), part["weight"].to_numpy(float)
            by_area[BOROUGHS.get(code, str(code))] = {
                "deviance_A": train.weighted_poisson_deviance(y, mu_a[rows], w),
                "deviance_B": train.weighted_poisson_deviance(y, mu_b[rows], w),
                "capture10_A": capture(mu_a[rows], y, w, 0.10),
                "capture10_B": capture(mu_b[rows], y, w, 0.10),
                "capture10_C0": capture(score_c0[rows], y, w, 0.10),
                "capture10_C": capture(score_c[rows], y, w, 0.10),
            }
        result["by_borough"] = by_area
    print(f"  bootstrapping {label} ({BOOTSTRAP} resamples of cells)...", flush=True)
    result["uncertainty"] = bootstrap(frame, mu_a, mu_b, score_c, score_c0)
    return result


def load_result() -> dict:
    if os.path.exists(OUTPUT):
        with open(OUTPUT, encoding="utf-8") as handle:
            return json.load(handle)
    return {}


def save_result(update: dict) -> None:
    result = load_result()
    result.update(update)
    with open(OUTPUT, "w", encoding="utf-8") as handle:
        json.dump(result, handle, indent=2)


def main() -> int:
    part = sys.argv[1] if len(sys.argv) > 1 else "report"
    if part == "report":
        return report()
    config = selected_config()
    features_a = list(dataset.FEATURES)
    features_b = features_a + ["bars"]
    index = BarsIndex()
    cache: dict = {}
    save_result({
        "question": "Do bars within 1 km add predictive information beyond the crash model?",
        "radius_km": RADIUS_KM,
        "settings": config,
        "bars_source": "bars_nyc.csv (OpenStreetMap today, not historical)",
    })

    print("loading crashes...", flush=True)
    crashes = dataset.load_crashes()
    weather = ensure_weather()
    if part == "holdout":
        return run_holdout(config, features_a, features_b, index, cache, crashes, weather)

    print("building the frame...", flush=True)
    frame = add_bars(dataset.build_events(crashes, weather), index, cache)
    split = dataset.temporal_split(frame, train.TRAIN_END, train.VALIDATION_END)
    del frame
    # Only what fitting needs, in float32: the full frame twice over did not fit in memory.
    keep = features_b + ["count", "weight"]
    combined = pd.concat([split.train[keep], split.validation[keep]], ignore_index=True).astype("float32")
    test = split.test.reset_index(drop=True)
    del split
    gc.collect()

    print("temporal test: fitting A and B on 2020-2025...", flush=True)
    model_a = fit(config, combined, features_a)
    gc.collect()
    model_b = fit(config, combined, features_b)
    del combined
    gc.collect()
    mu_a = predict(model_a, test, features_a)
    mu_b = predict(model_b, test, features_b)
    temporal = compare(test, mu_a, mu_b, "temporal test")
    save_result({"temporal_test_2026": temporal, "proxy_check": proxy_check(test)})
    return report()


def run_holdout(config, features_a, features_b, index, cache, crashes, weather) -> int:
    print("Brooklyn holdout: fitting A and B without Brooklyn...", flush=True)
    mapping = dataset.cell_borough_map(crashes)
    held = sorted(mapping[mapping == train.HOLDOUT_BOROUGH].index)
    others = crashes[~crashes["cell"].isin(held)]
    hold_train = dataset.build_events(others, weather, yearly_crashes=others, cells=sorted(others["cell"].unique()), borough_map=mapping)
    hold_train = add_bars(hold_train[hold_train["timestamp"] < pd.Timestamp(train.TRAIN_END)], index, cache)
    hold_eval = dataset.build_events(
        crashes[crashes["cell"].isin(held) & (crashes["timestamp"] >= pd.Timestamp(train.TRAIN_END))],
        weather, yearly_crashes=others, cells=held, borough_map=mapping,
    )
    hold_eval = add_bars(hold_eval, index, cache).reset_index(drop=True)
    hold_a = predict(fit(config, hold_train, features_a), hold_eval, features_a)
    hold_b = predict(fit(config, hold_train, features_b), hold_eval, features_b)
    holdout = compare(hold_eval, hold_a, hold_b, "Brooklyn holdout")
    holdout.pop("by_borough", None)
    save_result({"brooklyn_holdout": holdout})
    return report()


def report() -> int:
    result = load_result()

    def line(name, block):
        a, b, c = block["A_model"], block["B_model_plus_bars"], block["C_served_score"]
        c0 = block.get("C0_model_points_only", {})
        u = block["uncertainty"]
        print(f"\n{name}: rows {block['rows']:,}, crashes {block['crashes']:,.0f}")
        print(f"  deviance       A {a['poisson_deviance']:.6f}  B {b['poisson_deviance']:.6f}")
        print(f"  top-10% lift   A {a['top_decile_lift']:.2f}  B {b['top_decile_lift']:.2f}")
        print(f"  capture top10% A {a['capture_top_10pct']:.3f}  B {b['capture_top_10pct']:.3f}  C0 {c0.get('capture_top_10pct', float('nan')):.3f}  C {c['capture_top_10pct']:.3f}")
        print(f"  capture top1%  A {a['capture_top_1pct']:.3f}  B {b['capture_top_1pct']:.3f}  C0 {c0.get('capture_top_1pct', float('nan')):.3f}  C {c['capture_top_1pct']:.3f}")
        print(f"  cell rank corr A {a['cell_rank_correlation']:.3f}  B {b['cell_rank_correlation']:.3f}  C0 {c0.get('cell_rank_correlation', float('nan')):.3f}  C {c['cell_rank_correlation']:.3f}")
        print(f"  calib top dec  A {a['top_decile_observed_over_predicted']:.2f}  B {b['top_decile_observed_over_predicted']:.2f}  (observed / predicted)")
        for key, v in u.items():
            print(f"  {key:22} {v['mean']:+.6f}  95% [{v['low_95']:+.6f}, {v['high_95']:+.6f}]")

    temporal = result.get("temporal_test_2026")
    holdout = result.get("brooklyn_holdout")
    if not temporal:
        print("no temporal result yet")
        return 0
    line("TEMPORAL TEST 2026", temporal)
    for area, v in temporal.get("by_borough", {}).items():
        print(f"    {area:14} dev A {v['deviance_A']:.5f} B {v['deviance_B']:.5f} | top10% A {v['capture10_A']:.3f} B {v['capture10_B']:.3f} C0 {v.get('capture10_C0', float('nan')):.3f} C {v['capture10_C']:.3f}")
    if holdout:
        line("BROOKLYN HOLDOUT", holdout)
    print("\nproxy check:", json.dumps(result.get("proxy_check")))
    print(f"\nwritten {OUTPUT}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
