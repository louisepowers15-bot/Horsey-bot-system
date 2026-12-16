#!/usr/bin/env python3
"""
Build free trainer/jockey day boards from today's racecards + history/stats_index.json.

Writes connections-YYYY-MM-DD.json for the site Trainers / Jockeys tabs.
No paid data — only what we scrape and accumulate in history/.
"""
from __future__ import annotations

import argparse
import json
import re
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
HIST = ROOT / "history"
INDEX = HIST / "stats_index.json"


def parse_date(arg: str) -> date:
    if arg.lower() == "today":
        return date.today()
    if arg.lower() == "tomorrow":
        return date.today() + timedelta(days=1)
    return datetime.strptime(arg, "%Y-%m-%d").date()


def norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", (s or "").lower())



def load_horse_last_trainers(max_lines: int = 250000) -> dict[str, str]:
    """Most recent trainer we have stored for each horse (from history/runs.jsonl)."""
    path = HIST / "runs.jsonl"
    if not path.exists():
        return {}
    last: dict[str, tuple[str, str]] = {}  # horse -> (date, trainer)
    try:
        with path.open(encoding="utf-8") as f:
            for i, line in enumerate(f):
                if i > max_lines:
                    break
                line = line.strip()
                if not line:
                    continue
                try:
                    r = json.loads(line)
                except Exception:
                    continue
                h = norm(r.get("horse") or "")
                t = (r.get("trainer") or "").strip()
                d = (r.get("date") or "")
                if not h or not t:
                    continue
                prev = last.get(h)
                if not prev or d >= prev[0]:
                    last[h] = (d, t)
    except Exception:
        return {}
    return {h: t for h, (_d, t) in last.items()}


def pure_pct(wins: int, n: int) -> float:
    return (wins / n) if n else 0.0

def load_index() -> dict:
    if INDEX.exists():
        try:
            return json.loads(INDEX.read_text(encoding="utf-8"))
        except Exception:
            return {}
    return {}


def rate_n(table: dict, *parts: str) -> tuple[float, int, int]:
    """Return (display_rate, wins, n). display_rate = true wins/n (not Bayesian prior)."""
    if not table:
        return 0.0, 0, 0
    key = "|".join(norm(p) for p in parts if p)
    rec = table.get(key)
    if not rec:
        return 0.0, 0, 0
    wins = int(rec.get("wins") or 0)
    n = int(rec.get("n") or 0)
    # Prefer true strike rate for UI (0/2 = 0%, not 10% from prior)
    if "win_pct" in rec:
        rate = float(rec.get("win_pct") or 0)
    else:
        rate = (wins / n) if n else 0.0
    return rate, wins, n


def aggregate_person(table: dict, person_key: str) -> dict:
    """Sum all course (or other) rows for one trainer/jockey prefix."""
    wins = n = 0
    pk = norm(person_key)
    best_courses = []
    for key, rec in (table or {}).items():
        parts = key.split("|", 1)
        if not parts or parts[0] != pk:
            continue
        w = int(rec.get("wins") or 0)
        nn = int(rec.get("n") or 0)
        wins += w
        n += nn
        if len(parts) == 2 and nn >= 3:
            best_courses.append({
                "course": parts[1],
                "wins": w,
                "n": nn,
                "rate": float(rec.get("rate") or 0),
            })
    best_courses.sort(key=lambda x: (-x["wins"], -x["rate"], -x["n"]))
    rate = (wins / n) if n else 0.0
    return {"wins": wins, "n": n, "rate": round(rate, 4), "win_pct": round(rate, 4), "top_courses": best_courses[:8]}


def build_for_day(d: date) -> dict:
    ds = d.isoformat()
    rc_path = ROOT / f"racecards-{ds}.json"
    if not rc_path.exists():
        return {
            "date": ds,
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "trainers": [],
            "jockeys": [],
            "note": f"No racecards-{ds}.json — run scrape first.",
        }

    rc = json.loads(rc_path.read_text(encoding="utf-8"))
    index = load_index()
    last_trainers = load_horse_last_trainers()
    tc = index.get("trainer_course") or {}
    tcode = index.get("trainer_code") or {}
    tsurf = index.get("trainer_surface") or {}
    jtr = index.get("jockey_trainer") or {}
    hcourse = index.get("horse_course") or {}

    trainers: dict[str, dict] = {}
    jockeys: dict[str, dict] = {}

    for m in rc.get("meetings") or []:
        course = (m.get("course") or m.get("name") or "").strip()
        going = (m.get("going") or "").strip()
        for race in m.get("races") or []:
            rname = (race.get("name") or "").strip()
            rtime = (race.get("time") or "").strip()
            dist = (race.get("distance") or "").strip()
            for h in race.get("runners") or race.get("horses") or []:
                tname = (h.get("trainer") or "").strip()
                jname = (h.get("jockey") or "").strip()
                hname = (h.get("name") or "").strip()
                odds = h.get("odds")
                try:
                    odds_f = float(odds) if odds is not None else None
                except (TypeError, ValueError):
                    odds_f = None

                entry = {
                    "horse": hname,
                    "course": course,
                    "time": rtime,
                    "race": rname,
                    "distance": dist,
                    "going": going or (race.get("going") or ""),
                    "odds": odds_f,
                    "jockey": jname,
                    "trainer": tname,
                }

                if tname:
                    key = norm(tname)
                    if key not in trainers:
                        hist = aggregate_person(tc, tname)
                        # code splits
                        codes = []
                        for code in ("hurdle", "chase", "flat", "nh_flat"):
                            rate, w, n = rate_n(tcode, tname, code)
                            if n >= 3:
                                codes.append({"code": code, "wins": w, "n": n, "rate": rate})
                        codes.sort(key=lambda x: -x["wins"])
                        rate_c, w_c, n_c = rate_n(tc, tname, course)
                        trainers[key] = {
                            "name": tname,
                            "runners_today": [],
                            "n_today": 0,
                            "hist_wins": hist["wins"],
                            "hist_runs": hist["n"],
                            "hist_rate": hist["rate"],
                            "top_courses": hist["top_courses"],
                            "codes": codes[:4],
                            "today_course_hist": {
                                "course": course,
                                "wins": w_c,
                                "n": n_c,
                                "rate": rate_c,
                            } if n_c else None,
                            "highlight_courses": [
                                c for c in hist["top_courses"]
                                if c["wins"] >= 2 and c["n"] >= 5 and c["rate"] >= 0.15
                            ][:5],
                        }
                    # per-runner course hist for this race course
                    rate_c, w_c, n_c = rate_n(tc, tname, course)
                    rate_jt, w_jt, n_jt = rate_n(jtr, jname, tname)
                    e2 = dict(entry)
                    e2["trainer_course_hist"] = {"wins": w_c, "n": n_c, "rate": rate_c} if n_c else None
                    e2["jockey_trainer_hist"] = {
                        "jockey": jname, "wins": w_jt, "n": n_jt, "rate": rate_jt
                    } if n_jt else None
                    e2["race_code"] = (race.get("code") or "").lower()
                    prev = h.get("previous_results") or []
                    prev_trainers = {str(p.get("trainer") or "").strip().lower() for p in prev if isinstance(p, dict)}
                    # New yard = horse's last stored trainer differs from today's (horse angle)
                    prev_tr = last_trainers.get(norm(hname), "")
                    e2["new_yard"] = bool(prev_tr) and bool(tname) and norm(prev_tr) != norm(tname)
                    e2["prev_trainer"] = prev_tr if e2["new_yard"] else ""

                    # Flags for the UI: course form + good jockey match
                    # Horse course form (the important one — this specific horse)
                    rate_hc, w_hc, n_hc = rate_n(hcourse, hname, course)
                    e2["horse_course_hist"] = {"wins": w_hc, "n": n_hc, "rate": rate_hc} if n_hc else None
                    flags = []
                    # Horse at this course — meaningful sample only
                    if n_hc >= 3 and w_hc >= 1 and rate_hc >= 0.20:
                        flags.append("horse_course")
                    elif n_hc >= 5 and w_hc >= 2:
                        flags.append("horse_course")
                    # Course yard: need real volume (not 1-from-5 noise)
                    if n_c >= 8 and w_c >= 2 and rate_c >= 0.18:
                        flags.append("course_yard")
                    elif n_c >= 12 and w_c >= 3 and rate_c >= 0.15:
                        flags.append("course_yard")
                    # Jockey–trainer combo: same idea
                    if n_jt >= 8 and w_jt >= 2 and rate_jt >= 0.18:
                        flags.append("combo")
                    elif n_jt >= 12 and w_jt >= 3 and rate_jt >= 0.15:
                        flags.append("combo")
                    if e2.get("new_yard"):
                        flags.append("new_yard")
                    # Dream team = strong yard AND strong combo (not barely-15%)
                    if "course_yard" in flags and "combo" in flags and rate_c >= 0.18 and rate_jt >= 0.18:
                        flags = [f for f in flags if f not in ("course_yard", "combo")] + ["dream_team"]
                    e2["flags"] = flags
                    trainers[key]["runners_today"].append(e2)
                    trainers[key]["n_today"] = len(trainers[key]["runners_today"])
                    # refresh today_course if better sample
                    if n_c and (
                        not trainers[key].get("today_course_hist")
                        or n_c > (trainers[key]["today_course_hist"] or {}).get("n", 0)
                    ):
                        trainers[key]["today_course_hist"] = {
                            "course": course, "wins": w_c, "n": n_c, "rate": rate_c
                        }

                if jname:
                    key = norm(jname)
                    if key not in jockeys:
                        # combo partners
                        partners = []
                        jk = norm(jname)
                        for ck, rec in (jtr or {}).items():
                            if not ck.startswith(jk + "|"):
                                continue
                            parts = ck.split("|", 1)
                            if len(parts) != 2:
                                continue
                            partners.append({
                                "trainer": parts[1],
                                "wins": int(rec.get("wins") or 0),
                                "n": int(rec.get("n") or 0),
                                "rate": float(rec.get("rate") or 0),
                            })
                        partners.sort(key=lambda x: (-x["wins"], -x["n"]))
                        jockeys[key] = {
                            "name": jname,
                            "rides_today": [],
                            "n_today": 0,
                            "top_trainer_combos": partners[:6],
                            "hist_combo_wins": sum(p["wins"] for p in partners),
                            "hist_combo_runs": sum(p["n"] for p in partners),
                        }
                    e3 = dict(entry)
                    rate_h, w_h, n_h = rate_n(hcourse, hname, course)
                    e3["horse_course_hist"] = {"wins": w_h, "n": n_h, "rate": rate_h} if n_h else None
                    rate_jt, w_jt, n_jt = rate_n(jtr, jname, tname)
                    e3["jockey_trainer_hist"] = {
                        "trainer": tname, "wins": w_jt, "n": n_jt, "rate": rate_jt
                    } if n_jt else None
                    # Trainer's record at this course (so jockey tab shows yard course form too)
                    rate_tc, w_tc, n_tc = rate_n(tc, tname, course)
                    e3["trainer_course_hist"] = {
                        "trainer": tname, "wins": w_tc, "n": n_tc, "rate": rate_tc
                    } if n_tc else None
                    # jockey–horse from history if available
                    jh = index.get("jockey_horse") or {}
                    rate_jh, w_jh, n_jh = rate_n(jh, jname, hname)
                    e3["jockey_horse_hist"] = {"wins": w_jh, "n": n_jh, "rate": rate_jh} if n_jh else None
                    # horse distance / code from card previous_results when present
                    prev = h.get("previous_results") or []
                    dist_wins = dist_n = 0
                    codes_seen = set()
                    for p in prev:
                        if not isinstance(p, dict):
                            continue
                        codes_seen.add(str(p.get("code") or p.get("race_type") or "").lower())
                        # crude distance match via string
                        pd = str(p.get("distance") or "")
                        if dist and pd and (dist[:3] in pd or pd[:3] in dist):
                            dist_n += 1
                            try:
                                if int(p.get("position") or 99) == 1:
                                    dist_wins += 1
                            except Exception:
                                pass
                    e3["horse_distance_hist"] = {"wins": dist_wins, "n": dist_n} if dist_n else None
                    race_code = (race.get("code") or "").lower()
                    e3["race_code"] = race_code
                    # new yard: trainer not seen on previous results
                    prev_trainers = {str(p.get("trainer") or "").strip().lower() for p in prev if isinstance(p, dict)}
                    prev_tr = last_trainers.get(norm(hname), "")
                    e3["new_yard"] = bool(prev_tr) and bool(tname) and norm(prev_tr) != norm(tname)
                    e3["prev_trainer"] = prev_tr if e3["new_yard"] else ""

                    flags = []
                    if n_tc >= 8 and w_tc >= 2 and rate_tc >= 0.18:
                        flags.append("course_yard")
                    elif n_tc >= 12 and w_tc >= 3 and rate_tc >= 0.15:
                        flags.append("course_yard")
                    if n_jt >= 8 and w_jt >= 2 and rate_jt >= 0.18:
                        flags.append("combo")
                    elif n_jt >= 12 and w_jt >= 3 and rate_jt >= 0.15:
                        flags.append("combo")
                    if n_h >= 3 and w_h >= 1 and rate_h >= 0.20:
                        flags.append("horse_course")
                    elif n_h >= 5 and w_h >= 2:
                        flags.append("horse_course")
                    if n_jh >= 3 and w_jh >= 1:
                        flags.append("jockey_horse")
                    if e3.get("new_yard"):
                        flags.append("new_yard")
                    if "course_yard" in flags and "combo" in flags and rate_tc >= 0.18 and rate_jt >= 0.18:
                        flags = [f for f in flags if f not in ("course_yard", "combo")] + ["dream_team"]
                    e3["flags"] = flags
                    jockeys[key]["rides_today"].append(e3)
                    jockeys[key]["n_today"] = len(jockeys[key]["rides_today"])

    # Sort trainers: highlight those with hist wins + busy today
    tlist = list(trainers.values())
    for t in tlist:
        dream = sum(1 for r in t.get("runners_today") or [] if "dream_team" in (r.get("flags") or []))
        course_flags = sum(1 for r in t.get("runners_today") or [] if "course_yard" in (r.get("flags") or []) or "dream_team" in (r.get("flags") or []))
        t["dream_team_count"] = dream
        t["course_flag_count"] = course_flags
        t["score"] = (
            t["n_today"] * 2
            + t["hist_wins"] * 3
            + (10 if t.get("highlight_courses") else 0)
            + int(t["hist_rate"] * 20)
            + dream * 12
            + course_flags * 4
        )
        t["runners_today"].sort(key=lambda x: (x.get("time") or "", x.get("course") or ""))
    tlist.sort(key=lambda x: (-x["score"], -x["n_today"], -x["hist_wins"]))

    jlist = list(jockeys.values())
    for j in jlist:
        dream = sum(1 for r in j.get("rides_today") or [] if "dream_team" in (r.get("flags") or []))
        j["dream_team_count"] = dream
        j["score"] = j["n_today"] * 2 + j.get("hist_combo_wins", 0) * 2 + dream * 12
        j["rides_today"].sort(key=lambda x: (x.get("time") or "", x.get("course") or ""))
    jlist.sort(key=lambda x: (-x["score"], -x["n_today"]))

    return {
        "date": ds,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "history_runs": int(index.get("runs") or 0),
        "trainers": tlist,
        "jockeys": jlist,
        "note": (
            "Free connections board from today's racecards + our results history. "
            "Rates only shown where we have stored runs — not a full lifetime career book. "
            "Highlight = 2+ wins at a course from 5+ runs in our store."
        ),
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", default="today")
    args = ap.parse_args()
    d = parse_date(args.date)
    out = build_for_day(d)
    path = ROOT / f"connections-{d.isoformat()}.json"
    path.write_text(json.dumps(out, indent=2), encoding="utf-8")
    print(
        f"Wrote {path} trainers={len(out.get('trainers') or [])} "
        f"jockeys={len(out.get('jockeys') or [])}"
    )


if __name__ == "__main__":
    main()
