#!/usr/bin/env python3
"""
Free multi-bot tips with human tipster-style reasons.

Uses everything available on a free Sporting Life card:
  form string, trainer, jockey, odds/rank, field size, going, distance,
  surface (turf vs AW), and day-level trainer/jockey books built from the
  full card (how busy the yard/jockey is today).

Reasons vary by bot and by what data actually exists — no filler about
empty form, and no identical sentences across bots.
"""

from __future__ import annotations

import argparse
import json
import random
import re
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path

DATA_DIR = Path(__file__).resolve().parent

try:
    from history_store import load_index, lookup, horse_history_bits
    HAS_HISTORY = True
except Exception:
    HAS_HISTORY = False
    def load_index():
        return {"runs": 0}
    def lookup(table, *parts, default=0.12):
        return default, 0
    def horse_history_bits(*a, **k):
        return []

# Optional history-trained probability engine
try:
    from predict_engine import (
        load_model as _pe_load_model,
        WIN_MODEL as _PE_WIN,
        PLACE_MODEL as _PE_PLACE,
        build_stats_through_history as _pe_build_stats,
        score_race_runners as _pe_score_race,
        FEATURE_NAMES as _PE_FEATURES,
    )
    HAS_PREDICT_ENGINE = True
except Exception:
    HAS_PREDICT_ENGINE = False


BOT_NAMES = [
    "BloodlineBetty",  # win — form/trip/going; fade soft short favs with penalties
    "PlaceHunter",     # EW — 8+ runners (3–5 places), odds 8/1+
    "ValueFinder",     # value — model % vs price; weight/penalty; any odds
]

WEIGHTS = {
    "BloodlineBetty": {"form": 0.20, "trend": 0.12, "trainer": 0.12, "jockey": 0.06, "combo": 0.08, "value": 0.06, "field": 0.04, "going": 0.16, "trip": 0.16},
    "PlaceHunter":    {"form": 0.22, "trend": 0.08, "trainer": 0.16, "jockey": 0.08, "combo": 0.10, "value": 0.10, "field": 0.14, "going": 0.06, "trip": 0.06},
    "ValueFinder":    {"form": 0.14, "trend": 0.08, "trainer": 0.14, "jockey": 0.08, "combo": 0.08, "value": 0.28, "field": 0.04, "going": 0.08, "trip": 0.08},
}

# Common UK/IRE all-weather tracks
AW_COURSES = {
    "newcastle", "wolverhampton", "lingfield", "chelmsford", "chelmsford city",
    "southwell", "kempton", "dundalk",
}


def parse_date(arg: str) -> date:
    if arg.lower() == "today":
        return date.today()
    if arg.lower() == "tomorrow":
        return date.today() + timedelta(days=1)
    return datetime.strptime(arg, "%Y-%m-%d").date()


def parse_form_tokens(form: str):
    if not form:
        return []
    s = str(form).strip().upper().replace("-", " ").replace("/", " ")
    return re.findall(r"[1-9]|0|F|P|U|R|B|C|S", s)[:8]


def form_metrics(form: str):
    tokens = parse_form_tokens(form)
    if not tokens:
        return 0.38, 0.48
    score = 0.30
    for i, t in enumerate(tokens[:6]):
        w = 1.0 - i * 0.1
        if t == "1":
            score += 0.12 * w
        elif t == "2":
            score += 0.08 * w
        elif t == "3":
            score += 0.05 * w
        elif t in ("4", "5"):
            score += 0.025 * w
        elif t in ("F", "P", "U", "R", "B"):
            score -= 0.07 * w
        elif t == "0":
            score -= 0.025 * w
    score = max(0.15, min(0.9, score))

    def half(chunk):
        if not chunk:
            return 0.45
        sc = 0.38
        for t in chunk:
            if t == "1":
                sc += 0.1
            elif t in ("2", "3"):
                sc += 0.05
            elif t in ("F", "P", "U"):
                sc -= 0.07
        return max(0.2, min(0.85, sc))

    trend = max(0.2, min(0.85, 0.5 + (half(tokens[:3]) - half(tokens[3:6])) * 0.75))
    return score, trend


def distance_furlongs(dist: str) -> float | None:
    if not dist:
        return None
    d = dist.lower().replace("½", ".5").replace("¼", ".25").replace("¾", ".75")
    miles = 0.0
    m = re.search(r"(\d+(?:\.\d+)?)\s*m(?:ile)?s?\b", d)
    if m:
        miles += float(m.group(1))
    f = re.search(r"(\d+(?:\.\d+)?)\s*f", d)
    if f:
        miles += float(f.group(1)) / 8.0
    y = re.search(r"(\d+)\s*y", d)
    if y and not m and not f:
        miles = float(y.group(1)) / 1760.0
    if miles <= 0:
        return None
    return miles * 8.0  # furlongs


def trip_label(dist: str) -> str:
    f = distance_furlongs(dist)
    if f is None:
        return (dist or "").strip()
    if f < 6.5:
        return f"sprint ({dist.strip()})"
    if f < 9.5:
        return f"mile trip ({dist.strip()})"
    if f < 12.5:
        return f"middle distance ({dist.strip()})"
    if f < 16:
        return f"staying trip ({dist.strip()})"
    return f"marathon trip ({dist.strip()})"



def race_code_from_name(race_name: str) -> str:
    """Classify flat / hurdle / chase / nh_flat from race title. Never prefer unknown when name is clear."""
    n = (race_name or "").lower()
    if re.search(r"\bchase\b|steeplechase|hunter chase|beginners'?\s*chase|novice(?:s)?\s*chase", n):
        return "chase"
    if re.search(r"\bhurdle\b|hurdles|novice(?:s)?\s*hurdle|maiden\s*hurdle", n):
        return "hurdle"
    if re.search(r"\bbumper\b|n\.?h\.?\s*flat|national hunt flat", n):
        return "nh_flat"
    if re.search(
        r"\b(maiden|novice|nursery|handicap|stakes|conditions|listed|group\s*[123]|fillies|selling|claiming)\b",
        n,
    ) and not re.search(r"hurdle|chase|bumper|steeple", n):
        return "flat"
    if re.search(r"\bfurlongs?\b|\b\d+f\b", n) and not re.search(r"hurdle|chase|bumper", n):
        return "flat"
    return "unknown"


def surface_from(course: str, going: str) -> str:
    g = (going or "").lower()
    c = (course or "").lower().strip()
    if any(x in g for x in ("standard", "polytrack", "tapeta", "fibresand", "dirt", "all weather", "all-weather")):
        return "AW"
    if c in AW_COURSES:
        # Kempton/Lingfield can be turf jumps; prefer going when present
        if g and any(x in g for x in ("good", "soft", "firm", "heavy", "yielding", "yielding")):
            if "standard" not in g:
                return "turf"
        return "AW"
    if g:
        return "turf"
    return "unknown"


def going_family(going: str) -> str:
    g = (going or "").lower()
    if not g:
        return ""
    if "heavy" in g or "soft" in g or "yielding" in g:
        return "softish"
    if "firm" in g or "hard" in g:
        return "quick"
    if "standard" in g or "poly" in g or "tapeta" in g:
        return "AW"
    if "good" in g:
        return "good"
    return g[:20]


def norm_name(s: str) -> str:
    return re.sub(r"\s+", " ", (s or "").strip().lower())


def build_day_books(flat_races: list[dict]) -> dict:
    """Aggregate today's card: trainer/jockey volume and mean odds."""
    trainers = defaultdict(lambda: {"n": 0, "odds": [], "courses": set()})
    jockeys = defaultdict(lambda: {"n": 0, "odds": [], "courses": set()})
    combos = defaultdict(lambda: {"n": 0, "odds": []})

    for race in flat_races:
        course = race.get("course") or ""
        for r in race.get("runners") or []:
            t = norm_name(r.get("trainer") or "")
            j = norm_name(r.get("jockey") or "")
            try:
                o = float(r.get("odds") or 0) or 0
            except Exception:
                o = 0
            if t:
                trainers[t]["n"] += 1
                if o:
                    trainers[t]["odds"].append(o)
                trainers[t]["courses"].add(course)
            if j:
                jockeys[j]["n"] += 1
                if o:
                    jockeys[j]["odds"].append(o)
                jockeys[j]["courses"].add(course)
            if t and j:
                combos[(j, t)]["n"] += 1
                if o:
                    combos[(j, t)]["odds"].append(o)

    def pack(d):
        out = {}
        for k, v in d.items():
            odds = v["odds"]
            out[k] = {
                "n": v["n"],
                "avg_odds": round(sum(odds) / len(odds), 2) if odds else None,
                "courses": len(v.get("courses") or []),
            }
        return out

    return {
        "trainers": pack(trainers),
        "jockeys": pack(jockeys),
        "combos": {
            f"{j}|{t}": {"n": v["n"], "avg_odds": round(sum(v["odds"]) / len(v["odds"]), 2) if v["odds"] else None}
            for (j, t), v in combos.items()
        },
    }


def enrich(runner, field_size, all_odds, going, distance, course, day_books):
    r = dict(runner)
    odds = max(1.15, float(r.get("odds") or 10.0))
    r["odds"] = odds
    form = str(r.get("form") or "").strip()
    fscore, trend = form_metrics(form)
    if r.get("form_score"):
        try:
            fscore = max(fscore, float(r["form_score"]) * 0.75)
        except Exception:
            pass
    r["_form"] = fscore
    r["_trend"] = trend
    r["_form_raw"] = form

    # Weight (today vs last win when available)
    r["_weight"] = str(r.get("weight") or "").strip()
    try:
        r["_weight_lbs"] = float(r["weight_lbs"]) if r.get("weight_lbs") is not None else None
    except Exception:
        r["_weight_lbs"] = None
    try:
        r["_last_win_weight_lbs"] = float(r["last_win_weight_lbs"]) if r.get("last_win_weight_lbs") is not None else None
    except Exception:
        r["_last_win_weight_lbs"] = None
    try:
        r["_weight_delta_lbs"] = float(r["weight_delta_lbs"]) if r.get("weight_delta_lbs") is not None else None
    except Exception:
        r["_weight_delta_lbs"] = None
    r["_previous_results"] = r.get("previous_results") or []
    r["_headgear"] = str(r.get("headgear") or "").strip()
    try:
        r["_days_off"] = int(r["days_off"]) if r.get("days_off") is not None else None
    except Exception:
        r["_days_off"] = None
    try:
        r["_age"] = int(r["age"]) if r.get("age") is not None else None
    except Exception:
        r["_age"] = None
    try:
        r["_or"] = int(r["official_rating"]) if r.get("official_rating") is not None else None
    except Exception:
        r["_or"] = None

    # Race class today vs recent runs (1 = top, 7 = bottom)
    today_class = r.get("_race_class")
    if today_class is None:
        today_class = parse_race_class(r.get("race_class"), str(r.get("_race_name") or ""))
    try:
        today_class = int(today_class) if today_class is not None else None
    except (TypeError, ValueError):
        today_class = None
    tc, recent_c, move = class_move(today_class, r.get("_previous_results") or [])
    r["_race_class"] = tc
    r["_recent_class"] = recent_c
    r["_class_move"] = move  # up | down | similar | ""

    # Carrying more than last winning weight is a real negative, especially over longer trips
    delta = r["_weight_delta_lbs"]
    furlongs = r.get("_furlongs")  # may not be set yet

    trainer = (r.get("trainer") or "").strip()
    jockey = (r.get("jockey") or "").strip()
    tn, jn = norm_name(trainer), norm_name(jockey)

    # Base connection scores from card fields + day book strength
    t_base = float(r.get("trainer_score") or (0.52 if trainer else 0.4))
    j_base = float(r.get("jockey_score") or (0.52 if jockey else 0.4))
    t_day = day_books.get("trainers", {}).get(tn) or {}
    j_day = day_books.get("jockeys", {}).get(jn) or {}
    c_day = day_books.get("combos", {}).get(f"{jn}|{tn}") or {}

    # Busy credible books on the day nudge scores up slightly
    if t_day.get("n", 0) >= 3:
        t_base = min(0.82, t_base + 0.06)
    if j_day.get("n", 0) >= 3:
        j_base = min(0.82, j_base + 0.05)
    if c_day.get("n", 0) >= 2:
        combo = min(0.85, (t_base + j_base) / 2 + 0.12)
    else:
        combo = min(0.8, (t_base + j_base) / 2 + (0.06 if (trainer and jockey) else 0.0))

    r["_trainer"] = t_base
    r["_jockey"] = j_base
    r["_combo"] = combo
    r["_t_day_n"] = int(t_day.get("n") or 0)
    r["_j_day_n"] = int(j_day.get("n") or 0)
    r["_c_day_n"] = int(c_day.get("n") or 0)

    implied = 1.0 / odds
    edge = r["_form"] - implied
    r["_value"] = max(0.08, min(0.85, 0.42 + edge * 0.85))
    if odds >= 15:
        r["_value"] *= 0.55 if r["_form"] < 0.55 else 0.85
    if odds >= 25:
        r["_value"] *= 0.5 if r["_form"] < 0.6 else 0.75

    if field_size >= 11 and 4.5 <= odds <= 12:
        r["_field"] = 0.62
    elif field_size <= 4:
        r["_field"] = 0.58 if r["_form"] >= 0.5 else 0.34
    else:
        r["_field"] = 0.5

    surface = surface_from(course, going)
    gf = going_family(going)
    # Soft preference signals from surface match — free proxy only
    r["_surface"] = surface
    r["_code"] = "unknown"
    r["_going_family"] = gf
    r["_going"] = 0.56 if gf in ("good", "AW") else (0.53 if gf else 0.5)
    r["_trip"] = 0.54 if distance else 0.5
    r["_going_txt"] = going or ""
    r["_trip_txt"] = distance or ""
    r["_trip_label"] = trip_label(distance) if distance else ""
    r["_course"] = course or ""
    r["_furlongs"] = distance_furlongs(distance)

    # Apply weight penalty/bonus once we know trip length
    delta = r.get("_weight_delta_lbs")
    fur = r.get("_furlongs")
    if delta is not None:
        # +7lb over a staying trip hurts more than over a sprint
        scale = 0.012
        if fur and fur >= 16:
            scale = 0.02
        elif fur and fur >= 12:
            scale = 0.016
        elif fur and fur < 8:
            scale = 0.008
        # delta positive = carries more than last win
        r["_form"] = max(0.12, min(0.92, r["_form"] - delta * scale))
        if delta <= -3:
            r["_form"] = min(0.92, r["_form"] + 0.03)  # nice drop in weight

    # Past runs surface/code hints from previous_results on the card
    prev = r.get("_previous_results") or []
    aw_runs = sum(1 for p in prev if any(x in str(p.get("going") or "").lower() for x in ("st", "standard", "aw"))
                  or "aw" in str(p.get("course") or "").lower())
    turf_runs = sum(1 for p in prev if p.get("going") and not any(
        x in str(p.get("going") or "").lower() for x in ("st", "standard", "aw")))
    r["_prev_aw_runs"] = aw_runs
    r["_prev_turf_runs"] = turf_runs

    # Freshness / absence
    days = r.get("_days_off")
    if days is not None:
        if 14 <= days <= 45:
            r["_form"] = min(0.92, r["_form"] + 0.02)  # typical spacing
        elif days > 180:
            r["_form"] = max(0.12, r["_form"] - 0.06)  # long absence caution
        elif days > 100:
            r["_form"] = max(0.12, r["_form"] - 0.03)
        elif days < 7:
            r["_form"] = max(0.12, r["_form"] - 0.02)  # very quick reappearance

    # First-time headgear is information, not automatically good
    hg = (r.get("_headgear") or "").lower()
    if hg and any(x in hg for x in ("blinker", "hood", "visor", "tongue", "cheek")):
        r["_has_headgear"] = True
    else:
        r["_has_headgear"] = False

    sorted_odds = sorted(all_odds)
    try:
        r["_rank"] = sorted_odds.index(odds) + 1
    except ValueError:
        r["_rank"] = max(1, len(sorted_odds) // 2)
    return r



def parse_race_class(value, race_name: str = "") -> int | None:
    """UK/IRE class 1 (top) .. 7 (bottom). Group/Listed -> 1."""
    if value is not None and str(value).strip() != "":
        s = str(value).strip()
        try:
            n = int(re.sub(r"[^0-9]", "", str(s)) or 0)
            if 1 <= n <= 7:
                return n
        except ValueError:
            pass
        low = s.lower()
        if any(x in low for x in ("group 1", "group 2", "group 3", "grade 1", "grade 2", "grade 3", "listed")):
            return 1
    n = race_name or ""
    m = re.search(r"\bclass\s*([1-7])\b", n, re.I)
    if m:
        return int(m.group(1))
    low = n.lower()
    if re.search(r"\b(group|grade)\s*[123]\b|\blisted\b", low):
        return 1
    return None


def class_move(today: int | None, previous: list) -> tuple:
    """(today_class, typical_recent_class, label) label in up|down|similar|''."""
    if today is None:
        return None, None, ""
    recent = []
    for p in previous or []:
        if not isinstance(p, dict):
            continue
        c = p.get("race_class")
        if c is None:
            c = parse_race_class(None, str(p.get("race_name") or ""))
        try:
            c = int(c) if c is not None else None
        except (TypeError, ValueError):
            c = None
        if c is not None and 1 <= c <= 7:
            recent.append(c)
    if not recent:
        return today, None, ""
    sample = recent[:4]
    mid = sorted(sample)[len(sample) // 2]
    delta = mid - today  # +ve => tougher today
    if delta >= 2:
        return today, mid, "up"
    if delta <= -2:
        return today, mid, "down"
    return today, mid, "similar"


def _jockey_wins_on_horse(r) -> list[str]:
    """Past wins with today's jockey from card previous_results (free data)."""
    j = norm_name(r.get("jockey") or "")
    if not j:
        return []
    bits = []
    for p in (r.get("_previous_results") or r.get("previous_results") or []):
        if not isinstance(p, dict):
            continue
        pj = norm_name(p.get("jockey") or "")
        if not pj or pj != j:
            continue
        try:
            pos = int(p.get("position"))
        except (TypeError, ValueError):
            continue
        if pos != 1:
            continue
        course = (p.get("course") or "").strip()
        dist = (p.get("distance") or "").strip()
        when = (p.get("date") or "").strip()
        bit = "won"
        if course:
            bit += f" at {course}"
        if dist:
            bit += f" over {dist}"
        if when:
            bit += f" ({when})"
        bits.append(bit)
    return bits[:3]


def _course_distance_bits(r) -> tuple[list[str], list[str]]:
    """Course and similar-trip place/win lines from previous_results."""
    course = (r.get("_course") or "").strip()
    fur = r.get("_furlongs")
    course_bits, trip_bits = [], []
    for p in (r.get("_previous_results") or r.get("previous_results") or []):
        if not isinstance(p, dict):
            continue
        try:
            pos = int(p.get("position"))
        except (TypeError, ValueError):
            pos = None
        if pos is None or pos <= 0 or pos > 4:
            continue
        place = f"{pos}{'st' if pos==1 else 'nd' if pos==2 else 'rd' if pos==3 else 'th'}"
        pc = (p.get("course") or "").strip()
        dist = (p.get("distance") or "").strip()
        when = (p.get("date") or "").strip()
        line = place
        if dist:
            line += f" over {dist}"
        if when:
            line += f" ({when})"
        if course and pc and course.lower() in pc.lower():
            course_bits.append(line)
        # similar trip: within ~2f if we can parse
        if fur and dist:
            pf = distance_furlongs(dist)
            if pf and abs(pf - fur) <= 2.0:
                trip_bits.append(f"{place} over {dist}" + (f" at {pc}" if pc else "") + (f" ({when})" if when else ""))
    return course_bits[:3], trip_bits[:3]



def score_bot(bot, r, rng):
    w = WEIGHTS[bot]
    s = (
        w["form"] * r["_form"]
        + w["trend"] * r["_trend"]
        + w["trainer"] * r["_trainer"]
        + w["jockey"] * r["_jockey"]
        + w["combo"] * r["_combo"]
        + w["value"] * r["_value"]
        + w["field"] * r["_field"]
        + w["going"] * r["_going"]
        + w["trip"] * r["_trip"]
    )
    if r["_rank"] <= 2 and r["_form"] >= 0.55:
        s += 0.035
    if r.get("_rank") == 1 and r["_form"] >= 0.60:
        s += 0.02
    # Punish short prices with soft form (market fav we don't trust)
    odds_now = float(r.get("odds") or 99)
    if r.get("_rank") == 1 and r["_form"] < 0.48:
        s -= 0.08
    if r.get("_rank") == 1 and odds_now <= 2.5 and r["_form"] < 0.55:
        s -= 0.06
    delta_w = r.get("_weight_delta_lbs")
    try:
        delta_w = float(delta_w) if delta_w is not None else None
    except (TypeError, ValueError):
        delta_w = None
    form_raw = str(r.get("_form_raw") or r.get("form") or "")
    recent_wins = sum(1 for ch in form_raw[:4] if ch == "1")
    if odds_now <= 3.5 and delta_w is not None and delta_w >= 3 and recent_wins >= 2:
        s -= 0.10  # serial winner now carrying a real penalty
    elif odds_now <= 4.0 and delta_w is not None and delta_w >= 5:
        s -= 0.07
    if odds_now <= 2.2 and (r.get("_class_move") or "") == "up":
        s -= 0.05
    if odds_now >= 12 and r["_form"] < 0.60:
        s -= 0.05

    # --- History rates (hard factors when samples exist) ---
    # enrich may set _hist_trainer_course, _hist_combo, _hist_going, _hist_trip, _hist_n_*
    def _hr(key, nkey, weight=0.08, min_n=4):
        nonlocal s
        n = int(r.get(nkey) or 0)
        rate = r.get(key)
        if rate is None or n < min_n:
            return
        # rate is win rate ~0.05-0.35; centre around 0.12
        s += weight * (float(rate) - 0.12)

    _hr("_hist_tc_rate", "_hist_tc_n", weight=0.14, min_n=4)
    _hr("_hist_combo_rate", "_hist_combo_n", weight=0.11, min_n=4)
    _hr("_hist_going_rate", "_hist_going_n", weight=0.09, min_n=3)
    _hr("_hist_trip_rate", "_hist_trip_n", weight=0.10, min_n=3)
    # Horse at this course — critical for EW place cases
    _hr("_hist_course_rate", "_hist_course_n", weight=0.16, min_n=2)

    # Card-level previous_results: jockey has won on this horse; course places
    jwins = _jockey_wins_on_horse(r)
    if jwins:
        s += 0.05
    cbits, tbits = _course_distance_bits(r)
    if cbits:
        s += 0.06  # placed/won at course before
        if any("1st" in x for x in cbits):
            s += 0.04
        if any("2nd" in x or "3rd" in x for x in cbits):
            s += 0.03
    if tbits:
        s += 0.04

    # --- Class move + OR interaction ---
    move = r.get("_class_move") or ""
    if move == "up":
        s -= 0.06
        if r.get("_race_class") is not None and r.get("_recent_class") is not None:
            gap = int(r["_recent_class"]) - int(r["_race_class"])
            if gap >= 3:
                s -= 0.05
        if r["_form"] < 0.5:
            s -= 0.03
        # up in class AND carrying more weight vs last win
        if r.get("_weight_delta_lbs") is not None and float(r["_weight_delta_lbs"]) >= 3:
            s -= 0.03
    elif move == "down":
        s += 0.04
        if r["_form"] >= 0.55:
            s += 0.02
        if r.get("_weight_delta_lbs") is not None and float(r["_weight_delta_lbs"]) <= -2:
            s += 0.02  # class drop + weight drop

    # --- Last-run fail ---
    last = (r.get("_form_raw") or r.get("form") or "")[:1]
    if last == "P":
        s -= 0.08
    elif last in ("F", "U", "R", "B"):
        s -= 0.07

    # --- Debut / blank form: tip rarely ---
    form = (r.get("_form_raw") or r.get("form") or "").strip()
    if not form:
        s -= 0.12  # strong caution unless connections rescue it
        if int(r.get("_t_day_n") or 0) >= 3 or int(r.get("_j_day_n") or 0) >= 3:
            s += 0.04  # busy yard/jockey can offset a little

    # --- Race shape ---
    fs = int(r.get("_field_size") or r.get("field_size") or 0)
    if fs >= 12:
        s -= 0.015  # luck in running
        if r["_rank"] <= 2:
            s += 0.01
    elif 0 < fs <= 6:
        s += 0.02 if r["_form"] >= 0.5 else 0.0

    # --- Market vs model (value edge) ---
    # implied win prob from decimal odds; compare to soft model score
    odds = float(r.get("odds") or 10)
    implied = 1.0 / odds if odds > 1 else 0.1
    # map s roughly to 0.05-0.45 chance
    model_p = max(0.04, min(0.45, s * 0.42))
    edge = model_p - implied
    r["_edge"] = round(edge, 4)
    if False and bot == "DevilAdvocate":
        s += max(-0.03, min(0.06, edge * 0.35))
        if r["_rank"] == 1 and r["_form"] < 0.55:
            s += 0.03

    # Long absence with form evidence only
    days = r.get("_days_off")
    try:
        days = int(days) if days is not None else None
    except (TypeError, ValueError):
        days = None
    if days is not None and days > 180:
        s -= 0.04
    elif days is not None and days > 100:
        s -= 0.02

    # --- PlaceHunter EW-specific factors ---
    if bot == "PlaceHunter":
        odds = float(r.get("odds") or 99)
        furlongs = r.get("_furlongs")
        try:
            furlongs = float(furlongs) if furlongs is not None else None
        except (TypeError, ValueError):
            furlongs = None
        # Weight: lighter vs field avg helps more in longer races (staying / jumping)
        w_lbs = r.get("_weight_lbs")
        w_avg = r.get("_field_avg_weight_lbs")
        try:
            w_lbs = float(w_lbs) if w_lbs is not None else None
            w_avg = float(w_avg) if w_avg is not None else None
        except (TypeError, ValueError):
            w_lbs, w_avg = None, None
        if w_lbs is not None and w_avg is not None and w_avg > 0:
            rel = w_avg - w_lbs  # positive = this horse lighter than field avg
            long_race = furlongs is not None and furlongs >= 12  # ~1m4f+
            mid_race = furlongs is not None and furlongs >= 8
            if long_race:
                if rel >= 4:
                    s += 0.07
                elif rel >= 2:
                    s += 0.04
                elif rel <= -4:
                    s -= 0.06
                elif rel <= -2:
                    s -= 0.03
            elif mid_race:
                if rel >= 3:
                    s += 0.03
                elif rel <= -3:
                    s -= 0.03
        # Carrying more than last winning weight hurts more over a trip
        delta = r.get("_weight_delta_lbs")
        try:
            delta = float(delta) if delta is not None else None
        except (TypeError, ValueError):
            delta = None
        if delta is not None and furlongs is not None and furlongs >= 12:
            if delta >= 5:
                s -= 0.06
            elif delta >= 3:
                s -= 0.03
            elif delta <= -3:
                s += 0.03
        # Age: very young in marathon NH / very old in sharp sprints
        age = r.get("_age")
        try:
            age = int(age) if age is not None else None
        except (TypeError, ValueError):
            age = None
        code = (r.get("_code") or r.get("_race_code") or "").lower()
        if age is not None:
            if furlongs is not None and furlongs >= 16 and age <= 4:
                s -= 0.03  # green for a real test of stamina
            if furlongs is not None and furlongs <= 6 and age >= 9:
                s -= 0.02
            if 5 <= age <= 7 and furlongs is not None and furlongs >= 10:
                s += 0.02  # prime age for many trips
        # Trainer impact already weighted higher; boost busy in-form day books
        if int(r.get("_t_day_n") or 0) >= 4:
            s += 0.03
        # Must have a place-shaped story for longer prices
        has_course = bool(cbits) or int(r.get("_hist_course_n") or 0) >= 2
        has_form = float(r.get("_form") or 0) >= 0.52
        if odds >= 14 and not has_course and not has_form:
            s -= 0.08
        # Prefer mid-band EW prices over extreme longshots
        if 8.0 <= odds <= 14.0:
            s += 0.03
        elif odds >= 25.0 and not has_course:
            s -= 0.05

    # Blend history-trained model probabilities (when present)
    mw = r.get("_model_win_p_race")
    if mw is None:
        mw = r.get("_model_win_p")
    mp = r.get("_model_place_p")
    try:
        mw = float(mw) if mw is not None else None
        mp = float(mp) if mp is not None else None
    except (TypeError, ValueError):
        mw, mp = None, None
    if bot == "BloodlineBetty" and mw is not None:
        s = 0.65 * s + 0.35 * max(0.05, min(0.9, mw * 3.0))
    if bot == "PlaceHunter" and mp is not None:
        s = 0.60 * s + 0.40 * max(0.05, min(0.9, mp))
        if mw is not None:
            s += 0.05 * max(0.0, min(0.5, mw))
    if bot == "ValueFinder":
        implied = 1.0 / max(1.01, float(r.get("odds") or 10))
        model_p = mw if mw is not None else max(0.04, min(0.40, s * 0.38))
        edge = model_p - implied
        r["_edge"] = round(edge, 4)
        r["_model_p_est"] = round(float(model_p), 4)
        s = 0.45 * s + 0.55 * max(0.05, min(0.92, 0.5 + edge * 2.2))
        w_lbs, w_avg = r.get("_weight_lbs"), r.get("_field_avg_weight_lbs")
        try:
            w_lbs = float(w_lbs) if w_lbs is not None else None
            w_avg = float(w_avg) if w_avg is not None else None
        except (TypeError, ValueError):
            w_lbs, w_avg = None, None
        fur = r.get("_furlongs")
        try:
            fur = float(fur) if fur is not None else None
        except (TypeError, ValueError):
            fur = None
        if w_lbs is not None and w_avg is not None:
            rel = w_avg - w_lbs
            if rel >= 5:
                s += 0.08
            elif rel >= 3:
                s += 0.05
            elif rel <= -5:
                s -= 0.05
            if fur is not None and fur >= 12 and rel >= 3:
                s += 0.04
        if delta_w is not None and delta_w <= -3:
            s += 0.04
        if delta_w is not None and delta_w >= 4 and odds_now <= 4:
            s -= 0.06

    s += rng.uniform(-0.015, 0.015)
    return max(0.05, min(0.93, s))




def choose_type(bot, r, field_size, prob):
    """EW only when place terms are realistic and form supports a place angle."""
    odds = float(r.get("odds") or 99)
    form = float(r.get("_form") or 0)
    # PlaceHunter is EW-only by design (caller already filtered odds/field)
    if bot == "PlaceHunter":
        return "ew"
    if bot == "ValueFinder":
        return "win"
    # Betty is a win tipster — stay on win bets (short favs allowed)
    if field_size < 7 or odds < 6.0:
        return "win"
    if form < 0.48:
        return "win"
    if field_size >= 8 and 6.5 <= odds <= 14 and prob >= 0.34 and form >= 0.50:
        return "ew"
    return "win"


def pick_for_bot(bot, ranked, field_size, used_names=None, force_diversity=True):
    """
    Pick for this bot. Prefer the best horse on its model.
    Only diversify when the top choice is already taken AND a close second exists
    (within 0.04) — otherwise consensus is allowed and desired for the user.
    """
    used_names = used_names or set()
    candidates = []
    for prob, r in ranked:
        odds = float(r.get("odds") or 99)
        form = float(r.get("_form") or 0)
        rank = int(r.get("_rank") or 99)
        if bot == "PlaceHunter":
            # EW: 8+ runners for 3+ places (12→4, 16→5 enhanced)
            if field_size < 8:
                continue
            if odds < 8.0:
                continue
            if odds > 80.0:
                continue
            if odds > 25.0 and form < 0.52:
                continue
            if form < 0.45:
                continue
            if rank == 1 and odds < 8.5:
                continue
            if not (r.get("_form_raw") or r.get("form") or "").strip() and form < 0.50:
                continue
            candidates.append((prob, r))
            continue
        if bot == "ValueFinder":
            edge = r.get("_edge")
            try:
                edge = float(edge) if edge is not None else None
            except (TypeError, ValueError):
                edge = None
            if odds < 1.5:
                continue
            if edge is not None and edge < 0.02:
                continue
            if form < 0.30 and odds < 8:
                continue
            candidates.append((prob, r))
            continue
        if odds >= 14 and form < 0.58:
            continue
        if odds >= 18:
            continue
        if odds >= 12 and rank >= 5 and form < 0.62:
            continue
        if rank == 1 and form < 0.42:
            continue
        if not (r.get("_form_raw") or r.get("form") or "").strip() and prob < 0.50:
            continue
        if bot == "DevilAdvocate" and r.get("_edge") is not None and r["_edge"] < -0.03 and odds < 6:
            continue
        candidates.append((prob, r))
    if not candidates:
        if bot in ("PlaceHunter", "ValueFinder"):
            return None, None, None  # signal: pass the race
        # Betty may tip short favs; do not drop sub-2.4 prices here
        candidates = list(ranked[:5]) or list(ranked[:3])

    best_p, best_r = candidates[0]
    best_name = (best_r.get("name") or "").strip()

    # Default: take the model best (consensus OK)
    if not force_diversity or best_name not in used_names:
        return best_p, best_r, choose_type(bot, best_r, field_size, best_p)

    # Top already used: only switch if a near-equal alternative exists
    for prob, r in candidates[1:]:
        if best_p - prob > 0.04:
            break  # drop-off too big — stick with consensus horse
        name = (r.get("name") or "").strip()
        if name not in used_names:
            return prob, r, choose_type(bot, r, field_size, prob)

    # No close alternative — allow duplicate (user sees agreement)
    return best_p, best_r, choose_type(bot, best_r, field_size, best_p)








def _h(seed: str, *opts: str) -> str:
    opts = [o for o in opts if o]
    if not opts:
        return ""
    return opts[sum(ord(c) for c in seed) % len(opts)]


def _form_facts(form: str) -> list[str]:
    tokens = parse_form_tokens(form)
    if not tokens:
        return []
    facts = []
    last = tokens[0]
    last_map = {
        "1": "won last time",
        "2": "finished second last time",
        "3": "finished third last time",
        "0": "was out of the first three last time",
        "F": "fell last time",
        "P": "was pulled up last time",
        "U": "unseated last time",
        "R": "failed to complete last time",
        "B": "failed to complete last time",
    }
    if last in last_map:
        facts.append(last_map[last])
    wins = sum(1 for t in tokens[:6] if t == "1")
    places = sum(1 for t in tokens[:6] if t in ("1", "2", "3"))
    if wins >= 2:
        facts.append(f"has {wins} recent wins in the figures")
    elif places >= 3:
        facts.append(f"has been top-three {places} times recently")
    elif wins == 1:
        facts.append("has a win in the recent figures")
    return facts


def _wc(t: str) -> int:
    return len(t.split())



def tipster_reason(bot, r, tip_type, conf, field_size, rivals: list | None = None):
    """
    In-depth tip note (target 50+ words) using only card + history facts.
    Always includes form figures when present, plus concrete race context.
    """

    
    if bot == "ValueFinder":
        name = (r.get("name") or "This horse").strip()
        odds = float(r.get("odds") or 0)
        form = str(r.get("_form_raw") or r.get("form") or "").strip()
        trainer = (r.get("trainer") or "").strip()
        edge = r.get("_edge")
        model_p = r.get("_model_p_est") or r.get("_model_win_p_race") or r.get("_model_win_p")
        try:
            edge = float(edge) if edge is not None else None
            model_p = float(model_p) if model_p is not None else None
        except (TypeError, ValueError):
            edge, model_p = None, None
        implied = (1.0 / odds * 100) if odds > 1 else 0
        bits = []
        bits.append(f"{name} is the value angle at {odds:.1f}.")
        if model_p is not None:
            bits.append(f"Our model puts the win chance around {model_p*100:.0f}% versus the market's ~{implied:.0f}% implied by the price.")
        if edge is not None and edge > 0:
            bits.append(f"That is roughly {edge*100:.0f} points of edge before the book.")
        delta = r.get("_weight_delta_lbs")
        try:
            delta = float(delta) if delta is not None else None
        except (TypeError, ValueError):
            delta = None
        w_lbs, w_avg = r.get("_weight_lbs"), r.get("_field_avg_weight_lbs")
        try:
            w_lbs = float(w_lbs) if w_lbs is not None else None
            w_avg = float(w_avg) if w_avg is not None else None
        except (TypeError, ValueError):
            w_lbs, w_avg = None, None
        if w_lbs is not None and w_avg is not None and (w_avg - w_lbs) >= 3:
            bits.append(f"They are about {w_avg-w_lbs:.0f}lb lighter than the field average — a real help if this develops into a stamina test.")
        if delta is not None and delta <= -2:
            bits.append(f"They are down about {abs(delta):.0f}lb versus a recent winning mark.")
        if delta is not None and delta >= 4 and odds <= 5:
            bits.append("The market still loves them despite a clear rise in the weights — that is often a trap for short prices, not a value ticket.")
        if trainer:
            bits.append(f"{trainer}'s runners and the trip/going signals on the card are part of why the model price is above the board.")
        if form:
            bits.append(f"Form figures {form} are only one input; value is the gap between chance and odds, not a beauty contest of recent wins.")
        bits.append(f"Conf {conf}% — this is a price play, not a 'must be favourite' play.")
        text = " ".join(bits)
        return text

    if bot == "PlaceHunter":
        name = (r.get("name") or "This horse").strip()
        odds = float(r.get("odds") or 0)
        form = str(r.get("_form_raw") or r.get("form") or "").strip()
        trainer = (r.get("trainer") or "").strip()
        jockey = (r.get("jockey") or "").strip()
        course = (r.get("_course") or "").strip()
        going = (r.get("_going_txt") or "").strip()
        trip = (r.get("_trip_txt") or "").strip()
        hist_facts = list(r.get("_hist_facts") or [])
        sentences = []
        sentences.append(
            f"{name} is the each-way pick at about {odds:.2f} because the place case is stronger than a blind stab at a big price."
        )
        if form:
            ff = _form_facts(form)
            detail = "; ".join(ff[:3]) if ff else "enough recent solid runs to keep a place live"
            sentences.append(f"Form on the card is {form} — {detail}.")
        course_bits, trip_bits = _course_distance_bits(r)
        if course_bits:
            sentences.append(f"At {course or 'this course'}: " + "; ".join(course_bits[:2]) + " — that course form is a real reason to expect another place.")
        if trip_bits:
            sentences.append("At a similar trip: " + "; ".join(trip_bits[:2]) + ".")
        jwins = _jockey_wins_on_horse(r)
        if jwins and jockey:
            sentences.append(f"{jockey} has already won on this horse (" + "; ".join(jwins[:2]) + ") — that partnership matters for a place shot.")
        if trainer:
            t_rate = r.get("_hist_tc_rate")
            t_n = int(r.get("_hist_tc_n") or 0)
            if t_rate is not None and t_n >= 4 and course:
                sentences.append(f"Trainer {trainer} is {float(t_rate)*100:.0f}% at {course} from {t_n} runs in our results store — a positive yard signal here.")
            else:
                t_day = int(r.get("_t_day_n") or 0)
                if t_day >= 2:
                    sentences.append(f"Trained by {trainer} ({t_day} on the card today).")
                else:
                    sentences.append(f"Trained by {trainer}.")
        if jockey and not jwins:
            sentences.append(f"Ridden by {jockey}.")
        for hf in hist_facts[:3]:
            if hf and hf not in " ".join(sentences):
                sentences.append(hf)
        # Place-specific: why THIS horse, not generic field waffle
        rank = int(r.get("_rank") or 0)
        form_s = float(r.get("_form") or 0)
        if form_s >= 0.52 and odds >= 8:
            sentences.append("The figures support a place better than the double-figure price implies, which is the each-way edge.")
        elif rank and rank <= 6 and odds >= 8:
            sentences.append("Still close enough to the market frame that a place is realistic, while the odds pay for the risk.")
        if going or trip:
            sentences.append("Race conditions: " + ", ".join(x for x in (course, trip, going) if x) + f"; field {field_size}.")
        sentences.append(f"Each-way only at this price (confidence {conf}%).")
        text = " ".join(sentences)
        # ensure length without filler about "big field alone"
        if len(text.split()) < 50 and form:
            text += f" Taken together, the form line and the price on {name} are why this is the EW selection rather than a random longshot in the field."
        return text

    name = (r.get("name") or "This horse").strip()
    odds = float(r.get("odds") or 10)
    form = (r.get("_form_raw") or r.get("form") or "").strip()
    trainer = (r.get("trainer") or "").strip()
    jockey = (r.get("jockey") or "").strip()
    course = (r.get("_course") or "").strip()
    going = (r.get("_going_txt") or "").strip()
    trip = (r.get("_trip_txt") or "").strip()
    surface = r.get("_surface") or "unknown"
    rank = int(r.get("_rank") or 0)
    form_s = float(r.get("_form") or 0.4)
    t_day = int(r.get("_t_day_n") or 0)
    j_day = int(r.get("_j_day_n") or 0)
    hist_facts = list(r.get("_hist_facts") or [])
    hist_bits = list(r.get("_hist_bits") or [])
    weight = (r.get("_weight") or r.get("weight") or "").strip()
    wdelta = r.get("_weight_delta_lbs")
    days = r.get("_days_off")
    try:
        days = int(days) if days is not None else None
    except (TypeError, ValueError):
        days = None
    orating = r.get("_or") if r.get("_or") is not None else r.get("official_rating")
    try:
        orating = int(orating) if orating is not None else None
    except (TypeError, ValueError):
        orating = None
    headgear = r.get("_headgear") or r.get("headgear") or ""
    first_time_hg = bool(r.get("headgear_first_time") or r.get("_headgear_first_time"))
    if isinstance(headgear, dict):
        hg_name = str(headgear.get("name") or headgear.get("symbol") or "").strip()
        try:
            if int(headgear.get("count") or 0) == 1:
                first_time_hg = True
        except (TypeError, ValueError):
            pass
        headgear = hg_name
    else:
        headgear = str(headgear).strip()

    last_code = (form[:1] if form else "") or str(r.get("last_run_code") or "")
    last_cas = str(r.get("last_run_casualty") or "").strip()
    prev = r.get("_previous_results") or r.get("previous_results") or []
    if not isinstance(prev, list):
        prev = []
    move = r.get("_class_move") or ""
    tc = r.get("_race_class")
    recent_c = r.get("_recent_class")
    ff = _form_facts(form)
    seed = f"{bot}|{name}|{course}|{rank}|{odds:.2f}"

    # Favourite context
    fav_name, fav_odds, fav_form = "", 0.0, ""
    if rivals:
        try:
            ordered = sorted(rivals, key=lambda x: float(x.get("odds") or 99))
            if ordered:
                fav = ordered[0]
                fav_name = (fav.get("name") or "").strip()
                fav_odds = float(fav.get("odds") or 0)
                fav_form = (fav.get("_form_raw") or fav.get("form") or "").strip()
        except Exception:
            pass

    # Course form from previous_results
    course_bits = []
    for p in prev:
        if not isinstance(p, dict):
            continue
        pc = str(p.get("course") or "")
        if course and pc and course.lower() in pc.lower():
            pos = p.get("position")
            try:
                pi = int(pos)
            except (TypeError, ValueError):
                pi = None
            dist = str(p.get("distance") or "")
            when = str(p.get("date") or "")
            if pi is not None:
                place = f"{pi}{'st' if pi==1 else 'nd' if pi==2 else 'rd' if pi==3 else 'th'}"
                course_bits.append(f"{place} over {dist} on {when}" if dist else f"{place} ({when})")

    sentences = []

    # Opening — bot voice + horse
    openers = {
        "FormFox": f"{name} is the form pick on this card.",
        "HotTrainer": f"Connections angle points me at {name}.",
        "DevilAdvocate": f"I prefer {name} to the more obvious names in the market.",
        "BloodlineBetty": f"{name} fits this trip and ground better than a cold reading of the headlines suggests.",
    }
    sentences.append(openers.get(bot, f"{name} is the selection."))

    # FORM — always spell out figures when we have them
    if form:
        detail = "; ".join(ff[:3]) if ff else "mixed recent efforts"
        sentences.append(
            f"The form figures on the card are {form} — {detail}."
        )
        if last_code == "P":
            sentences.append(
                f"That includes a pull-up last time"
                + (f" ({last_cas})" if last_cas else "")
                + ", which is a serious flag and keeps confidence honest."
            )
        elif last_code in ("F", "U", "R", "B"):
            sentences.append(
                f"Last time out the horse failed to complete (recorded as '{last_code}'), so any case has to allow for that risk."
            )
        elif form_s >= 0.55 and ff:
            sentences.append(
                "Those recent runs are solid enough that the form is a genuine reason to be involved, not just a name on the sheet."
            )
        elif form_s < 0.45:
            sentences.append(
                "The figures are only ordinary, so this is not a pure napkin selection — price and setup have to do more of the work."
            )
    else:
        sentences.append(
            "There is little or no form string on the card (debut or sparsely raced), so this rests on connections and the race conditions rather than a proven sequence of runs."
        )

    # Last run detail from previous_results
    if prev and isinstance(prev[0], dict):
        p0 = prev[0]
        pos, c0, d0, g0, dt = p0.get("position"), p0.get("course"), p0.get("distance"), p0.get("going"), p0.get("date")
        try:
            pi = int(pos)
            place = f"{pi}{'st' if pi==1 else 'nd' if pi==2 else 'rd' if pi==3 else 'th'}"
        except (TypeError, ValueError):
            place = last_cas or "unplaced/incomplete"
        bit = f"Latest recorded start: {place}"
        if c0:
            bit += f" at {c0}"
        if d0:
            bit += f" over {d0}"
        if g0:
            bit += f" ({g0})"
        if dt:
            bit += f" on {dt}"
        bit += "."
        sentences.append(bit)

    # Course form
    if course_bits:
        sentences.append(
            f"Course evidence at {course}: " + "; ".join(course_bits[:2]) + " — highlight this if you're weighing the tip."
        )

    # Similar trip form from card previous runs
    _cb, trip_bits = _course_distance_bits(r)
    if trip_bits:
        sentences.append("Similar-trip evidence: " + "; ".join(trip_bits[:2]) + ".")

    # Jockey has won on this horse before
    jwins = _jockey_wins_on_horse(r)
    if jwins and jockey:
        sentences.append(
            f"Key positive: {jockey} has won on {name} before (" + "; ".join(jwins[:2]) + ")."
        )

    # Strong trainer-at-course from our history store
    t_rate = r.get("_hist_tc_rate")
    t_n = int(r.get("_hist_tc_n") or 0)
    if trainer and t_rate is not None and t_n >= 4:
        sentences.append(
            f"Trainer signal: {trainer} is {float(t_rate)*100:.0f}% at {course or 'this course'} from {t_n} runs we have logged — that is a genuine yard edge, not fluff."
        )

    # Race setup
    setup = []
    if course:
        setup.append(course)
    if trip:
        setup.append(trip)
    if going:
        setup.append(f"going {going}")
    if tc is not None:
        setup.append(f"Class {tc}")
    elif surface and surface != "unknown":
        setup.append(surface)
    if setup:
        sentences.append("Today's race: " + ", ".join(setup) + f", field of {field_size}." if field_size else "Today's race: " + ", ".join(setup) + ".")
    elif field_size:
        sentences.append(f"Field size today: {field_size}.")

    # Class move
    if move == "up" and tc is not None and recent_c is not None:
        sentences.append(
            f"This is a step up in grade (Class {tc} today versus recent Class {recent_c} form), so improvement is required rather than assumed."
        )
    elif move == "down" and tc is not None and recent_c is not None:
        sentences.append(
            f"Eased in class (Class {tc} today vs recent Class {recent_c}), which can help if the ability is still there."
        )

    # OR, weight, headgear, days
    extras = []
    if orating is not None:
        extras.append(f"official rating {orating}")
    if weight:
        extras.append(f"carries {weight}")
    if wdelta is not None and abs(float(wdelta)) <= 12 and abs(float(wdelta)) >= 3:
        if float(wdelta) <= -3:
            extras.append(f"about {abs(float(wdelta)):.0f}lb lower than a comparable winning weight on the card")
        else:
            extras.append(f"about {float(wdelta):.0f}lb higher than a comparable winning weight on the card")
    if headgear:
        extras.append(("first-time " if first_time_hg else "") + headgear.lower())
    if days is not None and days > 100:
        extras.append(f"off {days} days since last run on the card")
    if extras:
        sentences.append("Also on the card: " + "; ".join(extras) + ".")

    # Connections
    conn = []
    if trainer:
        conn.append(f"trained by {trainer}" + (f" ({t_day} on the card today)" if t_day >= 2 else ""))
    if jockey:
        conn.append(
            f"{jockey} rides"
            + (f" and has {j_day} booked today" if j_day >= 2 else "")
        )
    if conn:
        sentences.append("Connections: " + "; ".join(conn) + ".")

    # History
    for h in (hist_facts or hist_bits)[:2]:
        h = h.strip()
        if h and not h.endswith("."):
            h += "."
        if h:
            sentences.append(h)

    # Market
    if fav_name and fav_name != name and fav_odds and rank > 1:
        sentences.append(
            f"The market is led by {fav_name} around {fav_odds:.2f}"
            + (f" (form {fav_form})" if fav_form else "")
            + f"; {name} is available at about {odds:.2f}, which is the price this case is built on."
        )
    elif rank == 1:
        sentences.append(
            f"{name} is at the head of the market around {odds:.2f} on our prices."
        )

    # Close
    if tip_type == "ew":
        sentences.append(
            f"Each-way at around {odds:.2f} is the sensible way to use the case in a {field_size}-runner field."
            if field_size >= 7 else
            f"Each-way at around {odds:.2f} looks the practical play."
        )
    else:
        sentences.append(f"Worth a win bet at around {odds:.2f} on the evidence above.")

    text = " ".join(sentences)
    text = " ".join(text.split())

    # Enforce ~50 words using only leftover real facts (no filler fluff about "algorithms")
    def wc(s):
        return len(s.split())

    if wc(text) < 50:
        pad = []
        if form and form not in text:
            pad.append(f"Form line again for clarity: {form}.")
        if course and trip and course not in text:
            pad.append(f"The trip is {trip} at {course}.")
        if trainer and trainer not in text:
            pad.append(f"Yard: {trainer}.")
        if jockey and jockey not in text:
            pad.append(f"Jockey: {jockey}.")
        if field_size and "field" not in text.lower():
            pad.append(f"There are {field_size} runners.")
        if orating is not None and "rating" not in text.lower():
            pad.append(f"OR {orating} is on the card.")
        pad.append(
            "All of the above is taken from today's racecard fields and any saved results history we have — nothing beyond that is invented."
        )
        text = " ".join([text] + pad)
        text = " ".join(text.split())

    return text



def build_tips_for_races(d, flat_races):
    races_out = []
    meetings = sorted({r.get("course") or "Unknown" for r in flat_races})
    day_books = build_day_books(flat_races)
    hist_index = load_index()
    print(f"History index: {int(hist_index.get('runs') or 0)} past runs")
    pe_stats = None
    if HAS_PREDICT_ENGINE:
        try:
            pe_stats = _pe_build_stats()
            print(f"Predict engine ready (stats built)")
        except Exception as e:
            print(f"Predict engine stats skip: {e}")


    for idx, race in enumerate(flat_races):
        raw = [x for x in (race.get("runners") or []) if x.get("name")]
        if not raw:
            continue
        field_size = len(raw)
        all_odds = [max(1.15, float(x.get("odds") or 10)) for x in raw]
        going = race.get("going") or ""
        distance = race.get("distance") or ""
        course = race.get("course") or ""
        race_surface = race.get("surface") or ""
        race_code = race.get("code") or race_code_from_name(race.get("name") or "")
        runners = []
        for x in raw:
            er = enrich(x, field_size, all_odds, going, distance, course, day_books)
            if race_surface:
                er["_surface"] = race_surface
            if race_code and race_code != "unknown":
                er["_code"] = race_code
            else:
                derived = race_code_from_name(race.get("name") or "")
                er["_code"] = derived if derived != "unknown" else (race_code or er.get("_code") or "unknown")
            # Attach today's race class (from meeting list / race name)
            rc_today = race.get("race_class")
            if rc_today is None:
                rc_today = parse_race_class(None, race.get("name") or "")
            er["_race_class"] = rc_today
            er["_race_name"] = race.get("name") or ""
            # Recompute class move now that today class is known
            tc, recent_c, move = class_move(rc_today, er.get("_previous_results") or [])
            er["_race_class"] = tc
            er["_recent_class"] = recent_c
            er["_class_move"] = move
            # History pattern hints (neutral when empty)
            er["_hist_bits"] = []
            er["_hist_used"] = False
            if HAS_HISTORY and int(hist_index.get("runs") or 0) > 0:
                er["_hist_bits"] = horse_history_bits(
                    hist_index,
                    er.get("name") or "",
                    course,
                    er.get("_surface") or "",
                    er.get("_code") or "",
                    going,
                    distance,
                )
                hs = hist_index.get("horse_surface") or {}
                hc = hist_index.get("horse_code") or {}
                hg = hist_index.get("horse_going") or {}
                hd = hist_index.get("horse_distance") or {}
                hcourse = hist_index.get("horse_course") or {}
                tcourse = hist_index.get("trainer_course") or {}
                jtrain = hist_index.get("jockey_trainer") or {}

                rate_s, n_s = lookup(hs, er.get("name") or "", er.get("_surface") or "unknown")
                rate_c, n_c = lookup(hc, er.get("name") or "", er.get("_code") or "unknown")
                if n_s >= 3:
                    er["_form"] = min(0.9, er["_form"] + (rate_s - 0.12) * 0.18)
                    er["_hist_used"] = True
                if n_c >= 3:
                    er["_form"] = min(0.9, er["_form"] + (rate_c - 0.12) * 0.14)
                    er["_hist_used"] = True

                # Align buckets with history_store.going_bucket / distance_bucket
                gf = going_family(going)
                if gf == "softish":
                    gb = "soft"
                elif gf == "quick":
                    gb = "firm"
                elif gf == "AW":
                    gb = "aw"
                elif gf == "good":
                    gb = "good"
                else:
                    gb = "unknown"
                fur = distance_furlongs(distance)
                if fur is None:
                    db = "unknown"
                elif fur < 8.8:   # ~1.1m
                    db = "sprint"
                elif fur < 12.8:  # ~1.6m
                    db = "mile"
                elif fur < 17.6:  # ~2.2m
                    db = "middle"
                elif fur < 22.4:  # ~2.8m
                    db = "staying"
                else:
                    db = "extreme"

                rate_g, n_g = lookup(hg, er.get("name") or "", gb)
                rate_d, n_d = lookup(hd, er.get("name") or "", db)
                rate_hc, n_hc = lookup(hcourse, er.get("name") or "", course)
                if n_g >= 3:
                    er["_going"] = min(0.85, max(0.2, er.get("_going", 0.5) + (rate_g - 0.12) * 0.35))
                    er["_hist_used"] = True
                if n_d >= 3:
                    er["_trip"] = min(0.85, max(0.2, er.get("_trip", 0.5) + (rate_d - 0.12) * 0.35))
                    er["_hist_used"] = True
                if n_hc >= 2:
                    er["_form"] = min(0.9, er["_form"] + (rate_hc - 0.12) * 0.2)
                    er["_hist_used"] = True

                tn = norm_name(er.get("trainer") or "")
                jn = norm_name(er.get("jockey") or "")
                rate_tc, n_tc = lookup(tcourse, tn, course)
                rate_jt, n_jt = lookup(jtrain, jn, tn)
                if n_tc >= 4:
                    er["_trainer"] = min(0.88, max(0.2, er.get("_trainer", 0.5) + (rate_tc - 0.12) * 0.4))
                    er["_hist_used"] = True
                if n_jt >= 4:
                    er["_combo"] = min(0.88, max(0.2, er.get("_combo", 0.5) + (rate_jt - 0.12) * 0.4))
                    er["_hist_used"] = True

                er["_hist_tc_rate"] = rate_tc if n_tc else None
                er["_hist_tc_n"] = n_tc
                er["_hist_combo_rate"] = rate_jt if n_jt else None
                er["_hist_combo_n"] = n_jt
                er["_hist_course_rate"] = rate_hc if n_hc else None
                er["_hist_course_n"] = n_hc
                er["_hist_going_rate"] = rate_g if n_g else None
                er["_hist_going_n"] = n_g
                er["_hist_trip_rate"] = rate_d if n_d else None
                er["_hist_trip_n"] = n_d

                # Plain-English history facts for the tip write-up
                hf = []
                if n_tc >= 4:
                    hf.append(f"{er.get('trainer') or 'This trainer'} is {rate_tc*100:.0f}% (n={n_tc}) at {course} in our results store.")
                if n_jt >= 4:
                    hf.append(f"Jockey–trainer combo {rate_jt*100:.0f}% together from {n_jt} runs we have logged.")
                if n_hc >= 2:
                    hf.append(f"{er.get('name') or 'This horse'} is {rate_hc*100:.0f}% at {course} from {n_hc} runs on file.")
                if n_g >= 3:
                    hf.append(f"On this going band, {rate_g*100:.0f}% from {n_g} runs in our history.")
                if n_d >= 3:
                    hf.append(f"At this sort of trip, {rate_d*100:.0f}% from {n_d} recorded runs.")
                if n_s >= 3:
                    hf.append(f"Surface record in our data: {rate_s*100:.0f}% from {n_s} runs.")
                er["_hist_facts"] = hf
            else:
                er["_hist_facts"] = []
            runners.append(er)
        # Field average weight (lbs) for relative light/heavy in score_bot
        w_list = [float(r["_weight_lbs"]) for r in runners if r.get("_weight_lbs") is not None]
        w_avg = (sum(w_list) / len(w_list)) if w_list else None
        for r in runners:
            r["_field_avg_weight_lbs"] = w_avg
        # Attach trained model probabilities when available
        if HAS_PREDICT_ENGINE and pe_stats is not None:
            try:
                scored = _pe_score_race(runners, pe_stats)
                # map back by name
                by_name = {(x.get("name") or x.get("horse") or "").strip(): x for x in scored}
                for r in runners:
                    s = by_name.get((r.get("name") or "").strip())
                    if not s:
                        continue
                    r["_model_win_p"] = s.get("model_win_p")
                    r["_model_win_p_race"] = s.get("model_win_p_race")
                    r["_model_place_p"] = s.get("model_place_p")
            except Exception:
                pass
        rng = random.Random(f"{d.isoformat()}|{course}|{race.get('time')}|{idx}")

        tips = []
        used = set()
        for bot in BOT_NAMES:
            ranked = sorted(((score_bot(bot, r, rng), r) for r in runners), key=lambda x: -x[0])
            # recompute edges for value after ranking list built
            for prob, r in ranked:
                if r.get("_edge") is None:
                    odds = float(r.get("odds") or 10)
                    implied = 1.0 / odds if odds > 1 else 0.1
                    model_p = max(0.04, min(0.45, prob * 0.42))
                    r["_edge"] = round(model_p - implied, 4)
            picked = pick_for_bot(bot, ranked, field_size, used_names=used, force_diversity=True)
            if picked[0] is None:
                continue  # PlaceHunter (or empty) pass
            prob, best, tip_type = picked
            second = 0.0
            for p2, r2 in ranked:
                if (r2.get("name") or "") != (best.get("name") or ""):
                    second = p2
                    break
            margin = max(0.0, float(prob) - float(second))
            conf = int(round(48 + margin * 220 + max(0, float(prob) - 0.35) * 40))
            # Nudge confidence toward model race probability when present
            mwp = best.get("_model_win_p_race") or best.get("_model_win_p")
            try:
                mwp = float(mwp) if mwp is not None else None
            except (TypeError, ValueError):
                mwp = None
            if mwp is not None and bot == "BloodlineBetty":
                conf = int(round(0.7 * conf + 0.3 * max(40, min(85, mwp * 100 * 2.2))))
            if bot == "ValueFinder":
                edge_c = best.get("_edge")
                try:
                    edge_c = float(edge_c) if edge_c is not None else 0.0
                except (TypeError, ValueError):
                    edge_c = 0.0
                conf = int(round(min(82, max(48, conf + edge_c * 120))))
            if bot == "PlaceHunter":
                mpp = best.get("_model_place_p")
                try:
                    mpp = float(mpp) if mpp is not None else None
                except (TypeError, ValueError):
                    mpp = None
                if mpp is not None:
                    conf = int(round(0.7 * conf + 0.3 * max(40, min(80, mpp * 100))))

            if float(best.get("odds") or 99) >= 10:
                conf = min(conf, 62)
            if float(best.get("_form") or 0) < 0.50:
                conf = min(conf, 58)
            conf = max(42, min(78, conf))
            odds_f = float(best.get("odds") or 99)
            form_f = float(best.get("_form") or 0)
            edge = best.get("_edge")
            # --- Selective: each bot may PASS this race ---
            pass_reason = None
            if bot == "PlaceHunter":
                # EW: 8+ runners (3 places; 12→4; 16→5 enhanced)
                if field_size < 8:
                    pass_reason = "need 8+ runners for solid EW place terms"
                elif odds_f < 8.0:
                    pass_reason = "price under 8/1 — not an EW target"
                elif odds_f > 80.0:
                    pass_reason = "price over 80/1 — lottery territory"
                elif odds_f > 25.0 and form_f < 0.52:
                    pass_reason = "huge price needs solid form for EW"
                elif odds_f > 25.0 and conf < 62:
                    pass_reason = "huge price needs conf 62%+"
                elif form_f < 0.45:
                    pass_reason = "form too soft for EW at the price"
                elif conf < 58:
                    pass_reason = "confidence below PlaceHunter bar (need 58%+)"
                else:
                    tip_type = "ew"
            elif bot == "ValueFinder":
                edge_f = best.get("_edge")
                try:
                    edge_f = float(edge_f) if edge_f is not None else None
                except (TypeError, ValueError):
                    edge_f = None
                if odds_f < 1.5:
                    pass_reason = "price too short for a value play"
                elif edge_f is not None and edge_f < 0.025:
                    pass_reason = "no value edge vs market implied odds"
                elif conf < 55:
                    pass_reason = "confidence below ValueFinder bar (need 55%+)"
                else:
                    tip_type = "win"
            elif conf < 66:
                pass_reason = "confidence below threshold (need 66%+)"
            elif form_f < 0.48:
                pass_reason = "form too soft"
            elif odds_f < 1.30:
                # Only block absurd odds-on with almost no run-up
                pass_reason = "price shorter than 3/10 — skip"
            elif odds_f < 2.0 and form_f < 0.55:
                pass_reason = "short favourite but form not strong enough"
            elif odds_f < 2.0 and conf < 70:
                pass_reason = "short favourite needs higher confidence (70%+)"
            elif odds_f > 14 and tip_type == "win":
                pass_reason = "win tip too long for Betty — leave big prices to PlaceHunter EW"
            elif tip_type == "ew" and bot != "PlaceHunter":
                # Betty should stay win-focused
                tip_type = "win"
            elif edge is not None and float(edge) < -0.04 and 2.0 <= odds_f < 4.5:
                pass_reason = "no price edge vs implied odds"
            if pass_reason is None and bot != "PlaceHunter" and conf < 66 and odds_f > 8:
                pass_reason = "longish price needs higher confidence"

            if pass_reason:
                continue  # this bot has no tip in this race

            tips.append({
                "bot": bot,
                "horse": best["name"],
                "odds": round(best["odds"], 2),
                "conf": conf,
                "type": tip_type,
                "edge": best.get("_edge"),
                "class_move": best.get("_class_move") or "",
                "reason": tipster_reason(bot, best, tip_type, conf, field_size, rivals=runners),
            })
            used.add((best.get("name") or "").strip())

        # Stars = how many bots independently chose this horse
        counts = Counter(t["horse"] for t in tips)
        for t in tips:
            t["stars"] = counts[t["horse"]]

        # Win tips = BloodlineBetty only; PlaceHunter may still post EW alone
        ph_tips = [x for x in tips if x.get("bot") == "PlaceHunter"]
        betty_tips = [x for x in tips if x.get("bot") == "BloodlineBetty"]
        no_bet = len(betty_tips) == 0 and len(ph_tips) == 0
        no_bet_reason = None
        if len(betty_tips) == 0 and len(ph_tips) > 0:
            no_bet_reason = None  # EW-only race card line is fine
        elif no_bet:
            no_bet_reason = "No tip — Betty passed and PlaceHunter saw no EW value."

        # Consensus = BloodlineBetty's tip when she speaks (sole win voice)
        consensus = None
        if betty_tips:
            t0 = max(betty_tips, key=lambda x: int(x.get("conf") or 0))
            consensus = {
                "horse": t0.get("horse"),
                "odds": t0.get("odds"),
                "bot_count": 1,
                "avg_conf": t0.get("conf"),
                "bots": ["BloodlineBetty"],
                "type": t0.get("type") or "win",
                "strength": "betty",
            }

        races_out.append({
            "course": course or "Unknown",
            "time": race.get("time") or "",
            "name": race.get("name") or "",
            "going": going,
            "distance": distance,
            "surface": race.get("surface") or surface_from(course, going),
            "code": race.get("code") or "unknown",
            "race_class": race.get("race_class"),
            "no_bet": no_bet,
            "no_bet_reason": no_bet_reason,
            "consensus": consensus,
            "tips": tips,
        })

    # --- ONE Hot Pick of the day = BloodlineBetty's highest-confidence win tip ---
    betty_day = []
    for race in races_out:
        for t in race.get("tips") or []:
            if t.get("bot") != "BloodlineBetty":
                continue
            if (t.get("type") or "win") == "ew":
                continue
            odds = float(t.get("odds") or 99)
            if odds < 2.2 or odds > 16:
                continue
            betty_day.append({
                "course": race.get("course"),
                "time": race.get("time"),
                "name": race.get("name"),
                "horse": t.get("horse"),
                "odds": t.get("odds"),
                "bots": ["BloodlineBetty"],
                "bot_count": 1,
                "avg_conf": int(t.get("conf") or 0),
                "type": "win",
                "score": float(t.get("conf") or 0) + max(0, 8 - abs(odds - 5.0)),
            })
    betty_day.sort(key=lambda x: (-x["avg_conf"], -x["score"]))
    hot = betty_day[:1]

    return {
        "date": d.isoformat(),
        "meetings": meetings,
        "races": races_out,
        "hot_picks": hot,
        "generated_at": datetime.utcnow().isoformat() + "Z",
        "note": "Live tipsters: BloodlineBetty (wins) + PlaceHunter (EW, 8/1–100/1). Hot Pick = Betty's best of the day.",
        "meta": {
            "history_runs": int(hist_index.get("runs") or 0),
            "active_bots": ["BloodlineBetty", "PlaceHunter"],
            "hot_pick_rules": "BloodlineBetty single best win tip of the day",
            "placehunter_rules": "EW only, odds 8.0–100, field 8+ (3–5 places), form required",
            "valuefinder_rules": "Win bets where model win% beats market implied; weight/penalty aware; any odds",
        },
    }


def load_scraped_races(d):
    path = DATA_DIR / f"racecards-{d.isoformat()}.json"
    if not path.exists():
        print(f"No racecards file: {path}")
        return []
    data = json.loads(path.read_text(encoding="utf-8"))
    flat = []
    for m in data.get("meetings") or []:
        course = m.get("course") or "Unknown"
        m_going = m.get("going") or ""
        for r in m.get("races") or []:
            if not r.get("runners"):
                continue
            going = r.get("going") or m_going
            flat.append({
                "course": course,
                "time": r.get("time") or "",
                "name": r.get("name") or "",
                "going": going,
                "distance": r.get("distance") or "",
                "surface": r.get("surface") or "",
                "code": r.get("code") or "",
                "race_class": r.get("race_class"),
                "runners": r["runners"],
            })
    return flat


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--date", default="today")
    parser.add_argument(
        "--force",
        action="store_true",
        help="Overwrite existing tips file. Default: keep first tips of the day (frozen).",
    )
    args = parser.parse_args()
    d = parse_date(args.date)
    out = DATA_DIR / f"tips-{d.isoformat()}.json"

    # --- FROZEN TIPS: first successful file for the day sticks ---
    if out.exists() and not args.force:
        try:
            existing = json.loads(out.read_text(encoding="utf-8"))
        except Exception:
            existing = {}
        n = len(existing.get("races") or [])
        if n > 0:
            print(
                f"SKIP: {out.name} already has {n} races — tips are frozen for the day. "
                f"Use --force only if you deliberately want to regenerate."
            )
            return
        # Empty / unpublished placeholder may be overwritten once real card appears
        if existing.get("published") is False or n == 0:
            print(f"Existing {out.name} is empty/unpublished — will generate if card is ready.")

    print(f"Generating tips for {d.isoformat()}")
    scraped = load_scraped_races(d)
    rc_path = DATA_DIR / f"racecards-{d.isoformat()}.json"
    rc_note = None
    rc_published = True
    if rc_path.exists():
        try:
            rc = json.loads(rc_path.read_text(encoding="utf-8"))
            rc_note = rc.get("note")
            if rc.get("published") is False:
                rc_published = False
        except Exception:
            pass

    if not scraped or not rc_published:
        tips = {
            "date": d.isoformat(),
            "meetings": [],
            "races": [],
            "generated_at": datetime.utcnow().isoformat() + "Z",
            "published": False,
            "frozen": False,
            "note": rc_note or "No scraped racecards available — card may not be published yet.",
        }
    else:
        tips = build_tips_for_races(d, scraped)
        tips["published"] = True
        tips["frozen"] = True
        tips["note"] = (tips.get("note") or "") + " Tips frozen after first successful generation; re-runs will not overwrite unless --force."
        meta = tips.setdefault("meta", {})
        meta["frozen"] = True
        meta["freeze_policy"] = "first_write_wins"

    out.write_text(json.dumps(tips, indent=2), encoding="utf-8")
    print(f"Wrote {out} races={len(tips.get('races') or [])} frozen={tips.get('frozen')}")
    if tips.get("races"):
        for race in tips["races"]:
            if race.get("tips"):
                t0 = race["tips"][0]
                print("Sample reason:", t0["bot"], t0["horse"], "→", t0["reason"][:180])
                break


if __name__ == "__main__":
    main()
