#!/usr/bin/env python3
"""Walk-forward backtest: market fav vs logistic win model; EW place ROI proxy."""
from __future__ import annotations

import argparse
import json
from pathlib import Path

import numpy as np

from predict_engine import (
    RunningStats,
    build_dataset,
    features_for_runner,
    group_races,
    load_runs,
    places_paid,
    predict_proba,
    train_logistic,
)


def evaluate_win(picks: list[dict]) -> dict:
    if not picks:
        return {"n": 0, "wins": 0, "strike": 0.0, "pnl": 0.0, "roi": 0.0}
    wins = sum(1 for p in picks if p.get("won"))
    stakes = float(len(picks))
    returns = sum(float(p.get("odds") or 0) for p in picks if p.get("won"))
    pnl = returns - stakes
    return {
        "n": len(picks),
        "wins": wins,
        "strike": round(100.0 * wins / len(picks), 2),
        "stakes": round(stakes, 2),
        "returns": round(returns, 2),
        "pnl": round(pnl, 2),
        "roi": round(100.0 * pnl / stakes, 2) if stakes else 0.0,
    }


def evaluate_ew(picks: list[dict], place_frac: float = 0.25) -> dict:
    """Level £1 win + £1 place (stake 2). place_frac of odds for place part."""
    if not picks:
        return {"n": 0, "places": 0, "wins": 0, "pnl": 0.0, "roi": 0.0}
    stakes = 0.0
    returns = 0.0
    places = wins = 0
    for p in picks:
        stakes += 2.0
        odds = float(p.get("odds") or 0) or 0
        pos = int(p.get("position") or 99)
        pp = int(p.get("places_paid") or 3)
        if pos == 1:
            wins += 1
            places += 1
            returns += odds  # win part
            returns += 1.0 + (odds - 1.0) * place_frac  # place part
        elif 0 < pos <= pp:
            places += 1
            returns += 1.0 + (odds - 1.0) * place_frac
    pnl = returns - stakes
    return {
        "n": len(picks),
        "wins": wins,
        "places": places,
        "place_pct": round(100.0 * places / len(picks), 2),
        "stakes": round(stakes, 2),
        "returns": round(returns, 2),
        "pnl": round(pnl, 2),
        "roi": round(100.0 * pnl / stakes, 2) if stakes else 0.0,
    }


def by_odds_band(picks: list[dict]) -> dict:
    bands = {"1-3": [], "3-6": [], "6-12": [], "12+": []}
    for p in picks:
        o = float(p.get("odds") or 0) or 0
        if o < 3:
            bands["1-3"].append(p)
        elif o < 6:
            bands["3-6"].append(p)
        elif o < 12:
            bands["6-12"].append(p)
        else:
            bands["12+"].append(p)
    return {k: evaluate_win(v) for k, v in bands.items()}


def walk_forward(train_frac: float = 0.7, min_train: int = 40) -> dict:
    races = group_races(load_runs())
    if len(races) < min_train + 10:
        return {"ok": False, "error": f"Not enough races: {len(races)}"}

    cut = max(min_train, int(len(races) * train_frac))
    Xw, yw, _, _ = build_dataset(races[:cut], place=False)
    ww = train_logistic(Xw, yw)
    Xp, yp, _, _ = build_dataset(races[:cut], place=True)
    wp = train_logistic(Xp, yp)

    stats = RunningStats()
    market, model_win, model_ew = [], [], []

    for i, race in enumerate(races):
        is_test = i >= cut
        field = len(race)
        pp = places_paid(field)
        if is_test:
            fav = min(race, key=lambda r: float(r.get("odds") or 99) or 99)
            market.append({
                "horse": fav.get("horse"),
                "odds": float(fav.get("odds") or 0) or 0,
                "won": bool(fav.get("won") or int(fav.get("position") or 99) == 1),
            })
            feats = np.array([features_for_runner(r, race, stats) for r in race])
            pr_w = predict_proba(feats, ww)
            pr_p = predict_proba(feats, wp)
            bi = int(np.argmax(pr_w))
            br = race[bi]
            pos = int(br.get("position") or 99)
            model_win.append({
                "horse": br.get("horse"),
                "odds": float(br.get("odds") or 0) or 0,
                "won": bool(br.get("won") or pos == 1),
                "p": float(pr_w[bi]),
            })
            # EW: pick best place probability among odds >= 6
            candidates = []
            for j, r in enumerate(race):
                o = float(r.get("odds") or 0) or 0
                if o >= 6.0:
                    candidates.append((pr_p[j], j))
            if candidates:
                candidates.sort(reverse=True)
                j = candidates[0][1]
                r = race[j]
                pos = int(r.get("position") or 99)
                model_ew.append({
                    "horse": r.get("horse"),
                    "odds": float(r.get("odds") or 0) or 0,
                    "position": pos,
                    "places_paid": pp,
                    "p_place": float(pr_p[j]),
                })
        for r in race:
            stats.observe(r)

    out = {
        "ok": True,
        "n_races_total": len(races),
        "n_train": cut,
        "n_test": len(races) - cut,
        "market_favourite_win": evaluate_win(market),
        "model_win": evaluate_win(model_win),
        "model_win_by_odds_band": by_odds_band(model_win),
        "model_ew_long_price": evaluate_ew(model_ew),
        "note": "Walk-forward: train on earlier races only. EW uses place model among odds>=6.",
    }
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--train-frac", type=float, default=0.7)
    args = ap.parse_args()
    out = walk_forward(train_frac=args.train_frac)
    print(json.dumps(out, indent=2))
    path = Path("history") / "backtest_last.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(out, indent=2), encoding="utf-8")
    print(f"Wrote {path}")


if __name__ == "__main__":
    main()
