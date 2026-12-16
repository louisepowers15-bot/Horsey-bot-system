#!/usr/bin/env python3
"""
History-trained probability engine (win + place) using only free stored results.

- Logistic regression (numpy) with walk-forward-safe feature stats
- Saves history/win_model.json and history/place_model.json
- Used by backtest.py and optionally generate_tips.py
"""
from __future__ import annotations

import argparse
import json
import math
import re
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

import numpy as np

ROOT = Path(".").resolve()
HIST = ROOT / "history"
RUNS = HIST / "runs.jsonl"
WIN_MODEL = HIST / "win_model.json"
PLACE_MODEL = HIST / "place_model.json"

FEATURE_NAMES = [
    "bias",
    "log_odds",
    "inv_odds",
    "rank_frac",
    "form_score",
    "won_last",
    "placed_last",
    "place_rate_3",
    "avg_pos_3",
    "course_win_rate",
    "course_n",
    "course_place_rate",
    "going_win_rate",
    "trip_win_rate",
    "code_win_rate",
    "trainer_course_rate",
    "jockey_trainer_rate",
    "field_size_norm",
    "is_hurdle",
    "is_chase",
    "is_aw",
    "is_nh_flat",
]


def sigmoid(x):
    x = np.clip(x, -30, 30)
    return 1.0 / (1.0 + np.exp(-x))


def norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", (s or "").lower())


def form_score(form: str) -> float:
    if not form:
        return 0.35
    score = 0.0
    n = 0
    for ch in str(form)[:6]:
        if ch.isdigit():
            p = int(ch)
            score += max(0.0, 1.0 - (p - 1) * 0.12)
            n += 1
        elif ch.upper() in "PUFRB":
            score += 0.05
            n += 1
        elif ch.upper() == "0":
            score += 0.15
            n += 1
    return score / n if n else 0.35


def load_runs(path: Path = RUNS) -> list[dict]:
    if not path.exists():
        return []
    rows = []
    with path.open(encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except Exception:
                continue
    rows.sort(key=lambda r: (r.get("date") or "", r.get("course") or "", r.get("time") or ""))
    return rows


def group_races(runs: list[dict]) -> list[list[dict]]:
    buckets: dict[tuple, list] = defaultdict(list)
    for r in runs:
        key = (r.get("date"), r.get("course"), r.get("time"), r.get("race"))
        buckets[key].append(r)
    races = []
    for key in sorted(buckets.keys(), key=lambda k: (k[0] or "", k[1] or "", k[2] or "")):
        race = buckets[key]
        if any(r.get("won") or int(r.get("position") or 99) == 1 for r in race):
            races.append(race)
    return races


def places_paid(field_size: int) -> int:
    n = int(field_size or 0)
    if n >= 16:
        return 4
    if n >= 8:
        return 3
    if n >= 5:
        return 2
    return 1


class RunningStats:
    def __init__(self):
        self.horse_course = defaultdict(lambda: [0, 0, 0])  # wins, places, n
        self.horse_going = defaultdict(lambda: [0, 0])
        self.horse_trip = defaultdict(lambda: [0, 0])
        self.horse_code = defaultdict(lambda: [0, 0])
        self.trainer_course = defaultdict(lambda: [0, 0])
        self.jockey_trainer = defaultdict(lambda: [0, 0])
        self.horse_form_hist = defaultdict(list)

    def rate(self, table, key, prior=0.12, prior_n=6.0, place=False):
        rec = table.get(key)
        if not rec:
            return prior, 0
        if len(rec) == 3:
            w, places, n = rec
            a = places if place else w
        else:
            w, n = rec
            a = w
        if n <= 0:
            return prior, 0
        return (a + prior * prior_n) / (n + prior_n), n

    def observe(self, r: dict):
        h, c = norm(r.get("horse")), norm(r.get("course"))
        g = norm(r.get("going_bucket") or r.get("going"))
        trip = norm(r.get("distance_bucket") or "")
        code = norm(r.get("code") or "unknown")
        t, j = norm(r.get("trainer")), norm(r.get("jockey"))
        pos = int(r.get("position") or 99)
        won = 1 if r.get("won") or pos == 1 else 0
        field = int(r.get("field_size") or 8)
        placed = 1 if r.get("placed") or (pos <= places_paid(field) and pos > 0) else 0
        if h and c:
            self.horse_course[(h, c)][0] += won
            self.horse_course[(h, c)][1] += placed
            self.horse_course[(h, c)][2] += 1
        if h and g:
            self.horse_going[(h, g)][0] += won
            self.horse_going[(h, g)][1] += 1
        if h and trip:
            self.horse_trip[(h, trip)][0] += won
            self.horse_trip[(h, trip)][1] += 1
        if h and code and code != "unknown":
            self.horse_code[(h, code)][0] += won
            self.horse_code[(h, code)][1] += 1
        if t and c:
            self.trainer_course[(t, c)][0] += won
            self.trainer_course[(t, c)][1] += 1
        if j and t:
            self.jockey_trainer[(j, t)][0] += won
            self.jockey_trainer[(j, t)][1] += 1
        if h and pos < 90:
            self.horse_form_hist[h].append(pos)


def features_for_runner(r: dict, race: list[dict], stats: RunningStats) -> np.ndarray:
    odds = float(r.get("odds") or 0) or 0.0
    if odds < 1.01:
        odds = 10.0
    odds_list = sorted(float(x.get("odds") or 99) or 99 for x in race)
    try:
        rank = odds_list.index(float(r.get("odds") or 99) or 99) + 1
    except ValueError:
        rank = max(1, len(race) // 2)
    rank_frac = (rank - 1) / max(1, len(race) - 1)

    h = norm(r.get("horse"))
    form = str(r.get("form") or "")
    fs = form_score(form)
    hist = stats.horse_form_hist.get(h) or []
    last3 = hist[-3:] if hist else []
    if not last3 and form:
        last3 = [int(ch) for ch in form[:3] if ch.isdigit()]
    won_last = 1.0 if last3 and last3[-1] == 1 else 0.0
    placed_last = 1.0 if last3 and last3[-1] <= 3 else 0.0
    place_rate_3 = (sum(1 for p in last3 if p <= 3) / len(last3)) if last3 else 0.3
    avg_pos_3 = (sum(last3) / len(last3) / 10.0) if last3 else 0.5

    c = norm(r.get("course"))
    g = norm(r.get("going_bucket") or r.get("going"))
    trip = norm(r.get("distance_bucket") or "")
    code = norm(r.get("code") or "unknown")
    t, j = norm(r.get("trainer")), norm(r.get("jockey"))

    cr, cn = stats.rate(stats.horse_course, (h, c))
    cpr, _ = stats.rate(stats.horse_course, (h, c), prior=0.28, place=True)
    gr, _ = stats.rate(stats.horse_going, (h, g))
    tr, _ = stats.rate(stats.horse_trip, (h, trip))
    cdr, _ = stats.rate(stats.horse_code, (h, code))
    tcr, _ = stats.rate(stats.trainer_course, (t, c))
    jtr, _ = stats.rate(stats.jockey_trainer, (j, t))

    field = float(r.get("field_size") or len(race) or 8)
    surface = (r.get("surface") or "").lower()
    code_raw = (r.get("code") or "").lower()

    return np.array([
        1.0,
        math.log(odds),
        1.0 / odds,
        rank_frac,
        fs,
        won_last,
        placed_last,
        place_rate_3,
        min(1.0, avg_pos_3),
        cr,
        min(1.0, cn / 10.0),
        cpr,
        gr,
        tr,
        cdr,
        tcr,
        jtr,
        min(1.0, field / 16.0),
        1.0 if code_raw == "hurdle" else 0.0,
        1.0 if code_raw == "chase" else 0.0,
        1.0 if surface in ("aw", "all-weather", "all weather") else 0.0,
        1.0 if code_raw in ("nh_flat", "bumper") else 0.0,
    ], dtype=float)


def build_dataset(races: list[list[dict]], place: bool = False):
    stats = RunningStats()
    X, y, meta = [], [], []
    for race in races:
        field = len(race)
        pp = places_paid(field)
        for r in race:
            X.append(features_for_runner(r, race, stats))
            pos = int(r.get("position") or 99)
            if place:
                lab = 1 if r.get("placed") or (0 < pos <= pp) else 0
            else:
                lab = 1 if r.get("won") or pos == 1 else 0
            y.append(lab)
            meta.append({"date": r.get("date"), "horse": r.get("horse"), "odds": r.get("odds"), "label": lab})
        for r in race:
            stats.observe(r)
    return np.array(X), np.array(y, dtype=float), meta, stats


def train_logistic(X, y, l2: float = 1.0, epochs: int = 450, lr: float = 0.08) -> np.ndarray:
    n, d = X.shape
    w = np.zeros(d)
    pos = max(1.0, float(y.sum()))
    neg = max(1.0, float(len(y) - pos))
    w_pos = neg / pos
    for _ in range(epochs):
        p = sigmoid(X @ w)
        weights = np.where(y > 0.5, w_pos, 1.0)
        grad = (X.T @ ((p - y) * weights)) / n + l2 * w
        grad[0] -= l2 * w[0]
        w -= lr * grad
    return w


def predict_proba(X, w) -> np.ndarray:
    return sigmoid(X @ w)


def save_model(w: np.ndarray, path: Path, meta: dict | None = None):
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "weights": w.tolist(),
        "features": FEATURE_NAMES,
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "meta": meta or {},
    }
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")


def load_model(path: Path) -> np.ndarray | None:
    if not path.exists():
        return None
    try:
        d = json.loads(path.read_text(encoding="utf-8"))
        w = np.array(d.get("weights") or [], dtype=float)
        if len(w) != len(FEATURE_NAMES):
            return None
        return w
    except Exception:
        return None


def train_from_history(min_races: int = 30) -> dict:
    runs = load_runs()
    races = group_races(runs)
    if len(races) < min_races:
        return {"ok": False, "error": f"Need >= {min_races} races, have {len(races)}"}

    Xw, yw, _, _ = build_dataset(races, place=False)
    ww = train_logistic(Xw, yw)
    pw = predict_proba(Xw, ww)
    save_model(ww, WIN_MODEL, {
        "type": "win",
        "n_races": len(races),
        "n_runners": int(len(yw)),
        "n_pos": int(yw.sum()),
        "mean_pred_pos": float(pw[yw > 0.5].mean()) if (yw > 0.5).any() else None,
        "mean_pred_neg": float(pw[yw < 0.5].mean()) if (yw < 0.5).any() else None,
    })

    Xp, yp, _, _ = build_dataset(races, place=True)
    wp = train_logistic(Xp, yp)
    pp = predict_proba(Xp, wp)
    save_model(wp, PLACE_MODEL, {
        "type": "place",
        "n_races": len(races),
        "n_runners": int(len(yp)),
        "n_pos": int(yp.sum()),
        "mean_pred_pos": float(pp[yp > 0.5].mean()) if (yp > 0.5).any() else None,
        "mean_pred_neg": float(pp[yp < 0.5].mean()) if (yp < 0.5).any() else None,
    })

    return {
        "ok": True,
        "n_races": len(races),
        "win_model": str(WIN_MODEL),
        "place_model": str(PLACE_MODEL),
        "win_pos": int(yw.sum()),
        "place_pos": int(yp.sum()),
    }


def score_race_runners(runners: list[dict], stats: RunningStats | None = None) -> list[dict]:
    """
    Attach model_win_p and model_place_p to each runner dict (mutates copies).
    runners need: name/horse, odds, form, trainer, jockey, course, going, code, surface, field_size
    """
    win_w = load_model(WIN_MODEL)
    place_w = load_model(PLACE_MODEL)
    if win_w is None and place_w is None:
        return runners
    if stats is None:
        # cold stats from empty — still use odds/form features
        stats = RunningStats()
    # normalize field
    race = []
    for r in runners:
        rr = dict(r)
        if "horse" not in rr and rr.get("name"):
            rr["horse"] = rr["name"]
        race.append(rr)
    out = []
    for r in race:
        x = features_for_runner(r, race, stats)
        if win_w is not None:
            r["model_win_p"] = float(predict_proba(x.reshape(1, -1), win_w)[0])
        if place_w is not None:
            r["model_place_p"] = float(predict_proba(x.reshape(1, -1), place_w)[0])
        out.append(r)
    # softmax win probs within race for calibrated-ish ranking
    if out and out[0].get("model_win_p") is not None:
        raw = np.array([r["model_win_p"] for r in out])
        raw = np.clip(raw, 1e-6, 1.0)
        sm = raw / raw.sum()
        for i, r in enumerate(out):
            r["model_win_p_race"] = float(sm[i])
    return out


def build_stats_through_history() -> RunningStats:
    """Fit running stats on all history (for live tip day)."""
    stats = RunningStats()
    for race in group_races(load_runs()):
        for r in race:
            stats.observe(r)
    return stats


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--train", action="store_true")
    args = ap.parse_args()
    if args.train:
        print(json.dumps(train_from_history(), indent=2))
    else:
        print("Usage: python predict_engine.py --train")


if __name__ == "__main__":
    main()
