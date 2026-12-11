#!/usr/bin/env python3
"""
UK & Ireland Racecard Scraper (Sporting Life)
Saves racecards-YYYY-MM-DD.json with going, distance, runners.
"""

import argparse
import json
import re
import sys
import time
from datetime import date, datetime, timedelta
from pathlib import Path
import requests

ROOT_DIR = Path(__file__).resolve().parent

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-GB,en;q=0.9",
}

UK_IRE = {
    "ENG", "IRE", "EIRE", "SCO", "WAL", "WALE", "GB", "UK", "IE", "NI",
    "United Kingdom", "Ireland", "Northern Ireland", "England", "Scotland", "Wales",
    # Sporting Life sometimes truncates country short_name (e.g. "Wale" for Wales)
    "Wale",
}

def is_uk_ire_country(country) -> bool:
    """Accept UK/Ireland meetings even when country codes are truncated/odd."""
    if country is None:
        return True  # unknown → keep (better than dropping Bangor etc.)
    if isinstance(country, dict):
        short = str(country.get("short_name") or country.get("code") or "").strip()
        long = str(country.get("long_name") or country.get("name") or "").strip()
    else:
        short = str(country).strip()
        long = ""
    if not short and not long:
        return True
    u_short = short.upper()
    u_long = long.upper()
    if short in UK_IRE or long in UK_IRE:
        return True
    if u_short in {x.upper() for x in UK_IRE}:
        return True
    # prefix / contains for truncations: Wale→Wales, Scot→Scotland
    for token in ("ENG", "IRE", "SCOT", "WAL", "WALE", "GB", "UK", "NI", "EIRE"):
        if u_short.startswith(token) or token.startswith(u_short[:3]) and len(u_short) >= 3:
            return True
    for token in ("ENGLAND", "IRELAND", "SCOTLAND", "WALES", "BRITAIN"):
        if token in u_long or token in u_short:
            return True
    return False



def parse_date(arg: str) -> date:
    if arg.lower() == "today":
        return date.today()
    if arg.lower() == "tomorrow":
        return date.today() + timedelta(days=1)
    return datetime.strptime(arg, "%Y-%m-%d").date()


def extract_next_data(html: str) -> dict:
    m = re.search(r'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>', html, re.DOTALL)
    if not m:
        return {}
    try:
        return json.loads(m.group(1))
    except json.JSONDecodeError:
        return {}


def slugify(text: str) -> str:
    text = text.lower().strip()
    text = re.sub(r"[^\w\s-]", "", text)
    text = re.sub(r"[\s_]+", "-", text)
    return text.strip("-")



def detect_race_code(race_name: str, distance: str = "", course: str = "") -> str:
    """
    Classify race as flat | hurdle | chase | nh_flat | unknown from title text.
    Free-card heuristic only — based on race name wording.
    """
    n = f"{race_name or ''} {distance or ''}".lower()
    # Order matters: chase before hurdle (some titles mention both rarely)
    if re.search(r"chase|steeplechase|beginners'? chase|novice(?:s)? chase", n):
        return "chase"
    if re.search(r"hurdle|hurdles|novice(?:s)? hurdle|maiden hurdle", n):
        return "hurdle"
    if re.search(r"n\.?h\.?\s*flat|bumper|national hunt flat", n):
        return "nh_flat"
    if re.search(r"flat|handicap|maiden|stakes|nursery|listed|group", n):
        # Handicap/maiden alone are ambiguous (can be jumps), so require non-jumps context
        if re.search(r"(hurdle|chase|bumper)", n):
            pass
        elif re.search(r"(flat|nursery|group\s*[123]|listed|sprint)", n):
            return "flat"
    # Course-level hint: known AW flat tracks often flat when not jumps meeting
    # Leave unknown if unclear rather than guess wrong
    if re.search(r"(handicap|maiden|stakes)", n) and not re.search(r"(hurdle|chase|bumper)", n):
        # Many UK winter "handicap" on AW are flat; on turf winter often jumps — leave unknown if mixed
        return "unknown"
    return "unknown"


def detect_surface(course: str, going: str) -> str:
    """turf | AW | unknown"""
    g = (going or "").lower()
    c = (course or "").lower().strip()
    aw_courses = {
        "newcastle", "wolverhampton", "lingfield", "chelmsford", "chelmsford city",
        "southwell", "kempton", "dundalk",
    }
    if any(x in g for x in ("standard", "polytrack", "tapeta", "fibresand", "dirt", "all weather", "all-weather")):
        return "AW"
    if c in aw_courses:
        if g and any(x in g for x in ("good", "soft", "firm", "heavy", "yielding")) and "standard" not in g:
            return "turf"
        return "AW"
    if g:
        return "turf"
    return "unknown"


def parse_odds(odds_str) -> float:
    if not odds_str:
        return 0.0
    s = str(odds_str).strip().upper()
    if s in ("EVS", "EVENS"):
        return 2.0
    if "/" in s:
        try:
            n, d = s.split("/")
            return round(float(n) / float(d) + 1.0, 2)
        except ValueError:
            return 0.0
    try:
        v = float(s)
        return v if v > 1.0 else 0.0
    except ValueError:
        return 0.0


def find_rides(node):
    if isinstance(node, dict):
        if "rides" in node and isinstance(node["rides"], list) and node["rides"]:
            return node["rides"]
        for v in node.values():
            res = find_rides(v)
            if res:
                return res
    elif isinstance(node, list):
        for item in node:
            res = find_rides(item)
            if res:
                return res
    return None


def find_first(node, keys):
    """Find first value for any of keys in nested structure."""
    if isinstance(node, dict):
        for k in keys:
            if k in node and node[k] not in (None, "", []):
                return node[k]
        for v in node.values():
            found = find_first(v, keys)
            if found is not None:
                return found
    elif isinstance(node, list):
        for item in node[:5]:
            found = find_first(item, keys)
            if found is not None:
                return found
    return None



def weight_to_lbs(w) -> float | None:
    """Parse '11-4' or '9-9' stone-lbs into total pounds."""
    if w is None:
        return None
    s = str(w).strip()
    if not s:
        return None
    if "-" in s:
        try:
            st, lb = s.split("-", 1)
            return int(st) * 14 + int(lb)
        except Exception:
            return None
    try:
        return float(s)
    except Exception:
        return None



def parse_race_class(value, race_name: str = "") -> int | None:
    """
    UK/IRE class as int (1 = highest, 7 = lowest).
    Group/Listed map to 1. Returns None if unknown.
    """
    if value is not None and str(value).strip() != "":
        s = str(value).strip()
        try:
            n = int(re.sub(r"[^0-9]", "", s) or "")
            if 1 <= n <= 7:
                return n
        except ValueError:
            pass
        low = s.lower()
        if "group 1" in low or "grade 1" in low:
            return 1
        if "group 2" in low or "grade 2" in low:
            return 1
        if "group 3" in low or "grade 3" in low:
            return 1
        if "listed" in low:
            return 1
    n = race_name or ""
    m = re.search(r"\bclass\s*([1-7])\b", n, re.I)
    if m:
        return int(m.group(1))
    low = n.lower()
    if re.search(r"\bgroup\s*1\b|\bgrade\s*1\b", low):
        return 1
    if re.search(r"\bgroup\s*2\b|\bgrade\s*2\b", low):
        return 1
    if re.search(r"\bgroup\s*3\b|\bgrade\s*3\b", low):
        return 1
    if re.search(r"\blisted\b", low):
        return 1
    return None


def summarise_previous_results(horse_obj: dict, limit: int = 6) -> list[dict]:
    """Compact previous runs for weight/surface/code analysis."""
    prev = horse_obj.get("previous_results") or []
    out = []
    for p in prev[:limit]:
        if not isinstance(p, dict):
            continue
        cas = _casualty_reason(p.get("casualty"))
        rn = str(p.get("race_name") or "")[:80]
        rc = parse_race_class(p.get("race_class") or p.get("class"), rn)
        out.append({
            "date": p.get("date") or "",
            "course": p.get("course_name") or p.get("course_shortcode") or "",
            "distance": str(p.get("distance") or ""),
            "weight": p.get("weight") or "",
            "weight_lbs": weight_to_lbs(p.get("weight")),
            "position": p.get("position"),
            "casualty": cas,
            "going": p.get("going") or p.get("going_shortcode") or "",
            "run_type": str(p.get("run_type") or ""),
            "race_name": rn,
            "race_class": rc,
            "odds": p.get("odds"),
        })
    return out



def _casualty_reason(casualty) -> str:
    """Sporting Life sends casualty as dict {'reason': 'PulledUp'} or a plain string."""
    if not casualty:
        return ""
    if isinstance(casualty, dict):
        return str(
            casualty.get("reason") or casualty.get("code") or casualty.get("type") or ""
        ).strip()
    return str(casualty).strip()


def _position_char(pos, casualty="") -> str:
    """Map finish position / casualty to a single form character (UK style)."""
    cas = _casualty_reason(casualty).upper().replace(" ", "").replace("_", "")
    if cas in ("F", "FELL", "FALL", "FEL") or "FELL" in cas:
        return "F"
    if cas in ("P", "PU", "PULLEDUP", "PULLED") or "PULL" in cas:
        return "P"
    if cas in ("U", "UR", "UNSEATED", "UNSEATEDRIDER") or "UNSEAT" in cas:
        return "U"
    if cas in ("R", "REF", "REFUSED") or "REFUS" in cas:
        return "R"
    if cas in ("B", "BD", "BROUGHTDOWN") or "BROUGHT" in cas:
        return "B"
    if cas in ("RO", "RANOUT") or "RANOUT" in cas:
        return "R"
    if pos is None or pos == "":
        return ""
    try:
        pi = int(pos)
        if pi <= 0:
            return "0"
        if pi >= 10:
            return "0"
        return str(pi)
    except Exception:
        s = str(pos).strip().upper()
        if s[:1] in "1234567890FPURB":
            return s[:1]
        return ""


def form_from_previous_results(previous_results: list, limit: int = 8) -> str:
    """Most-recent-first form string from structured previous_results.

    Always includes casualties (P/F/U/R/B). Never skip a run just because
    position is null when the horse failed to complete.
    """
    chars = []
    for p in (previous_results or [])[:limit]:
        if not isinstance(p, dict):
            continue
        ch = _position_char(p.get("position"), p.get("casualty"))
        if ch:
            chars.append(ch)
    return "".join(chars)


def fetch_race_detail(date_str, course_name, race_id, race_name):
    """Return (runners, distance, going_override). Form always prefers previous_results."""
    if not race_id:
        return [], "", ""
    course_slug = slugify(course_name)
    race_slug = slugify(race_name)[:80] or "race"
    urls = [
        f"https://www.sportinglife.com/racing/racecards/{date_str}/{course_slug}/racecard/{race_id}/{race_slug}",
        f"https://www.sportinglife.com/racing/racecards/{date_str}/{course_slug}/racecard/{race_id}",
    ]
    for url in urls:
        try:
            r = requests.get(url, headers=HEADERS, timeout=15, allow_redirects=True)
            if r.status_code != 200:
                continue
            # Reject redirects onto the generic /racecards hub (pollutes with other meetings)
            final = (r.url or "").lower()
            if final.rstrip("/").endswith("/racing/racecards") or "/racecard/" not in final:
                if f"/racecard/{race_id}" not in final and f"/{race_id}" not in final:
                    continue
            data = extract_next_data(r.text)
            if not data or (data.get("props") or {}).get("pageProps", {}).get("statusCode") == 404:
                continue
            rides = find_rides(data) or []
            if not rides:
                continue
            # Prefer race summary / pageProps fields for THIS racecard only.
            distance = ""
            going = ""
            try:
                pp = (data.get("props") or {}).get("pageProps") or {}
                for key in ("race", "raceSummary", "race_summary", "racecard"):
                    block = pp.get(key)
                    if isinstance(block, dict):
                        distance = str(
                            block.get("distance")
                            or block.get("distance_text")
                            or (block.get("race_summary") or {}).get("distance")
                            or ""
                        )
                        going = str(
                            block.get("going")
                            or block.get("going_text")
                            or (block.get("race_summary") or {}).get("going")
                            or ""
                        )
                        if distance:
                            break
                if not distance:
                    # Last resort: do not scan entire tree (cross-race pollution)
                    summary = pp.get("raceSummary") or pp.get("meeting") or {}
                    if isinstance(summary, dict):
                        distance = str(summary.get("distance") or "")
                        going = going or str(summary.get("going") or "")
            except Exception:
                distance, going = "", ""

            runners = []
            for ride in rides:
                if str(ride.get("ride_status", "")).upper() in ("NON_RUNNER", "WITHDRAWN", "NR"):
                    continue
                horse = ride.get("horse") or {}
                if not isinstance(horse, dict):
                    horse = {}
                name = horse.get("name") or ride.get("horse_name")
                if not name:
                    continue

                betting = ride.get("betting") or {}
                # Prefer LIVE bookmaker prices over Sporting Life's "current_odds"
                # (current_odds is often a forecast/paper price — e.g. 15/2 when the
                # horse is actually 6/5 with bookmakers).
                dec = 0.0
                bm_list = ride.get("bookmakerOdds") or ride.get("bookmaker_odds") or []
                if isinstance(bm_list, list) and bm_list:
                    bm_decs = []
                    for bm in bm_list:
                        if not isinstance(bm, dict):
                            continue
                        d = bm.get("decimalOdds") or bm.get("decimal") or bm.get("odds")
                        if d is None:
                            frac = bm.get("fractionalOdds") or bm.get("fractional")
                            d = parse_odds(frac) if frac else 0.0
                        else:
                            try:
                                d = float(d)
                            except (TypeError, ValueError):
                                d = parse_odds(d)
                        if d and d > 1.0:
                            bm_decs.append(d)
                    if bm_decs:
                        # shortest price = market favourite signal
                        dec = round(min(bm_decs), 2)

                if dec <= 1.0:
                    odds_str = (
                        betting.get("current_odds")
                        or betting.get("forecast_odds")
                        or betting.get("decimal_odds")
                        or ""
                    )
                    dec = parse_odds(odds_str)

                if dec <= 1.0:
                    dec = 8.0

                # --- form: ALWAYS prefer previous_results over formsummary ---
                prev_raw = horse.get("previous_results") or []
                if not isinstance(prev_raw, list):
                    prev_raw = []
                form_figs = form_from_previous_results(prev_raw, limit=8)
                form_summary = ""
                try:
                    form_summary = str((horse.get("formsummary") or {}).get("display_text") or "")
                except Exception:
                    form_summary = ""
                if not form_figs and form_summary:
                    # last resort only — mark as summary-sourced
                    form_figs = form_summary.replace(" ", "")
                form_source = "previous_results" if form_from_previous_results(prev_raw, limit=8) else (
                    "formsummary" if form_summary else "none"
                )
                # If structured form is empty/short but formsummary has data, merge carefully
                if form_summary and (not form_figs or len(form_figs) < 3):
                    # formsummary is often oldest→newest; reverse to newest-first
                    cleaned = form_summary.replace(" ", "").replace("-", "")
                    if cleaned and len(cleaned) > len(form_figs):
                        form_figs = cleaned[::-1]
                        form_source = "formsummary_reversed"


                wins = form_figs.count("1")
                places = form_figs.count("2") + form_figs.count("3")
                form_score = min(0.9, 0.35 + wins * 0.12 + places * 0.06)
                if form_figs[:1] == "1":
                    form_score = min(0.9, form_score + 0.05)
                elif form_figs[:1] in ("0", "5", "6", "7", "8", "9", "F", "P", "U", "R", "B"):
                    form_score = max(0.15, form_score - 0.08)

                jockey = ""
                if isinstance(ride.get("jockey"), dict):
                    jockey = ride.get("jockey", {}).get("name", "") or ""
                trainer = ""
                if isinstance(ride.get("trainer"), dict):
                    trainer = ride.get("trainer", {}).get("name", "") or ""
                combo = 0.55 if (jockey and trainer) else 0.45

                weight_raw = ride.get("handicap") or ride.get("weight") or ""
                if isinstance(weight_raw, dict):
                    weight_raw = weight_raw.get("display") or weight_raw.get("value") or ""
                weight_raw = str(weight_raw).strip()
                weight_lbs = weight_to_lbs(weight_raw)

                prev = summarise_previous_results(horse, limit=8)

                # Weight delta only vs a *comparable* last win:
                # same broad run_type (FLAT / HURDLE / CHASE), valid weights, not wild gaps.
                race_rt = str(
                    (ride.get("run_type") or horse.get("run_type") or "")
                ).upper()
                # Infer from race name later if needed — stored on runner as code elsewhere
                def _rt_bucket(rt: str, race_name: str = "") -> str:
                    s = f"{rt} {race_name}".upper()
                    if "CHASE" in s:
                        return "CHASE"
                    if "HURDLE" in s:
                        return "HURDLE"
                    if "BUMPER" in s or "N.H. FLAT" in s or "NH FLAT" in s:
                        return "NH_FLAT"
                    if "FLAT" in s or not s.strip():
                        return "FLAT"
                    return "FLAT"

                # Today's bucket unknown here; match against previous run_type only
                last_win_weight_lbs = None
                last_win_meta = None
                for p in prev:
                    if p.get("position") not in (1, "1", 1.0):
                        continue
                    if not p.get("weight_lbs"):
                        continue
                    rn = str(p.get("race_name") or "")
                    # Skip novelty / amateur / celebrity weights — not comparable
                    if re.search(
                        r"amateur|celebrity|professional jump jockey|lady|ladies|charity",
                        rn,
                        re.I,
                    ):
                        continue
                    last_win_weight_lbs = p["weight_lbs"]
                    last_win_meta = p
                    break

                weight_delta = None
                if (
                    weight_lbs is not None
                    and last_win_weight_lbs is not None
                    and last_win_meta is not None
                ):
                    # Require same run_type bucket when previous has one
                    prev_rt = _rt_bucket(str(last_win_meta.get("run_type") or ""), str(last_win_meta.get("race_name") or ""))
                    # Only set delta if within a believable handicap range
                    raw_delta = round(weight_lbs - last_win_weight_lbs, 1)
                    if abs(raw_delta) <= 12:
                        weight_delta = raw_delta
                    else:
                        # Too large to trust as a normal handicap move — leave unset
                        weight_delta = None
                        last_win_weight_lbs = None  # don't advertise a bad comparison

                # Headgear: list of dicts {symbol,name,count} or strings
                hg = ride.get("headgear") or []
                headgear = ""
                headgear_first_time = False
                if isinstance(hg, list) and hg:
                    names = []
                    for item in hg:
                        if isinstance(item, dict):
                            nm = str(item.get("name") or item.get("symbol") or "").strip()
                            if nm:
                                names.append(nm)
                            try:
                                c = int(item.get("count") or 0)
                            except (TypeError, ValueError):
                                c = 0
                            if c == 1:
                                headgear_first_time = True
                        elif item:
                            names.append(str(item))
                    headgear = ", ".join(names)
                elif isinstance(hg, dict):
                    headgear = str(hg.get("name") or hg.get("symbol") or "").strip()
                    try:
                        headgear_first_time = int(hg.get("count") or 0) == 1
                    except (TypeError, ValueError):
                        headgear_first_time = False
                else:
                    headgear = str(hg).strip() if hg else ""

                # Days since last run: API field, else compute from previous_results[0].date
                days_off = None
                try:
                    if horse.get("last_ran_days") is not None:
                        days_off = int(horse.get("last_ran_days"))
                except Exception:
                    days_off = None
                if days_off is None and prev:
                    d0 = str(prev[0].get("date") or "")
                    if re.match(r"\d{4}-\d{2}-\d{2}", d0):
                        try:
                            from datetime import date as _date
                            d_last = _date.fromisoformat(d0)
                            # race date is in outer scope as date_str
                            d_race = _date.fromisoformat(date_str)
                            days_off = (d_race - d_last).days
                            if days_off < 0 or days_off > 900:
                                days_off = None
                        except Exception:
                            days_off = None
                try:
                    age = int(horse.get("age")) if horse.get("age") is not None else None
                except Exception:
                    age = None
                official_rating = ride.get("official_rating")
                if official_rating is None:
                    official_rating = horse.get("official_rating") or horse.get("rating")
                try:
                    official_rating = int(official_rating) if official_rating is not None else None
                except Exception:
                    official_rating = None

                runners.append({
                    "name": name,
                    "odds": dec,
                    "jockey": jockey,
                    "trainer": trainer,
                    "form": form_figs,
                    "form_source": form_source,
                    "form_summary_raw": form_summary,
                    "last_run_code": form_figs[:1] if form_figs else "",
                    "last_run_casualty": _casualty_reason((prev_raw[0] or {}).get("casualty")) if prev_raw else "",
                    "form_score": round(form_score, 2),
                    "trainer_score": round(min(0.85, 0.4 + wins * 0.08), 2),
                    "jockey_score": round(combo, 2),
                    "pedigree_score": 0.5,
                    "value_score": round(min(0.85, max(0.15, 1.0 / dec + 0.1)), 2),
                    "weight": weight_raw,
                    "weight_lbs": weight_lbs,
                    "last_win_weight_lbs": last_win_weight_lbs,
                    "weight_delta_lbs": weight_delta,
                    "previous_results": prev,
                    "headgear": headgear,
                    "days_off": days_off,
                    "age": age,
                    "official_rating": official_rating,
                })
            if runners:
                return runners, distance, going
        except Exception as e:
            print(f"  detail error {race_id}: {e}", file=sys.stderr)
    return [], "", ""



def fetch_meetings(d: date) -> list:
    date_str = d.isoformat()
    url = f"https://www.sportinglife.com/racing/racecards/{date_str}"
    print(f"Fetching {url}")
    try:
        r = requests.get(url, headers=HEADERS, timeout=20)
        r.raise_for_status()
    except Exception as e:
        print(f"Request failed: {e}", file=sys.stderr)
        return []

    next_data = extract_next_data(r.text)
    try:
        raw_meetings = next_data["props"]["pageProps"]["meetings"]
    except (KeyError, TypeError):
        print("Could not find meetings in page data", file=sys.stderr)
        return []

    meetings = []
    for m in raw_meetings:
        summary = m.get("meeting_summary") or {}
        course_info = summary.get("course") or {}
        country = (
            (course_info.get("country") or {}).get("short_name")
            or course_info.get("country_code")
            or ""
        )
        course_name = course_info.get("name") or summary.get("course_name") or "Unknown"
        # Also pass full country object when available for robust matching
        country_obj = course_info.get("country")
        if country_obj:
            if not is_uk_ire_country(country_obj):
                continue
        elif country and not is_uk_ire_country(country):
            continue

        meeting_going = summary.get("going") or ""
        races = []
        for race in m.get("races") or []:
            ref = race.get("race_summary_reference") or {}
            race_id = str(ref.get("id") or race.get("id") or "")
            race_time = race.get("time") or race.get("off_time") or ""
            race_name = race.get("name") or ""
            race_class = race.get("race_class") or ""
            if race_class and f"Class {race_class}" not in race_name:
                race_name = f"{race_name} (Class {race_class})"
            # distance sometimes on list page
            list_distance = str(race.get("distance") or race.get("distance_text") or "")

            print(f"  {course_name} {race_time} – fetching…")
            runners, dist, going_ov = fetch_race_detail(date_str, course_name, race_id, race_name)
            time.sleep(0.35)

            dist_final = (list_distance or dist or "").strip()
            going_final = going_ov or meeting_going or ""
            rc_today = parse_race_class(race_class, race_name)
            races.append({
                "time": race_time,
                "name": race_name,
                "distance": dist_final,
                "going": going_final,
                "surface": detect_surface(course_name, going_final),
                "code": detect_race_code(race_name, dist_final, course_name),
                "race_class": rc_today,
                "runners": runners,  # may be [] if SL has not published the full card yet
                "race_id": race_id,
                "runners_pending": not bool(runners),
            })

        if races:
            meetings.append({
                "course": course_name,
                "going": meeting_going,
                "races": races,
            })
    return meetings


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--date", default="today")
    args = parser.parse_args()
    d = parse_date(args.date)
    print(f"Scraping UK & IRE racecards for {d.isoformat()}")
    meetings = fetch_meetings(d)
    total = sum(len(r["runners"]) for m in meetings for r in m["races"])
    print(f"Found {len(meetings)} meetings, {total} runners")

    # Fingerprint race ids — detect when SL still serves an older day's card
    race_ids = []
    for m in meetings:
        for r in m.get("races") or []:
            if r.get("race_id"):
                race_ids.append(str(r["race_id"]))
    race_ids = sorted(set(race_ids))

    note = None
    unpublished = False

    # Only for FUTURE dates: if race ids are identical to a previous day file,
    # Sporting Life is probably still serving the previous card.
    # Never blank out *today* when we already scraped runners — SL date URLs
    # are unreliable and morning tips must still publish.
    if d > date.today():
        for back in (1, 2, 3):
            other = (d - timedelta(days=back)).isoformat()
            opath = ROOT_DIR / f"racecards-{other}.json"
            if not opath.exists() or not race_ids:
                continue
            try:
                odata = json.loads(opath.read_text(encoding="utf-8"))
                o_ids = sorted({
                    str(r.get("race_id"))
                    for m in odata.get("meetings") or []
                    for r in m.get("races") or []
                    if r.get("race_id")
                })
                if o_ids and o_ids == race_ids:
                    unpublished = True
                    note = (
                        f"Tomorrow's card is not on Sporting Life yet "
                        f"(still showing {other}'s races). "
                        "Betting sites sometimes list early markets before full racecards "
                        "appear here. Tips will fill once the real card is published — "
                        "usually late evening or early morning."
                    )
                    print(note)
                    break
            except Exception:
                pass

        # Extra: meeting date stamped on scrape object
        if not unpublished and meetings:
            stamped = [m.get("meeting_date") for m in meetings if m.get("meeting_date")]
            if stamped and all(str(x) != d.isoformat() for x in stamped):
                unpublished = True
                note = (
                    f"Sporting Life returned meetings dated {sorted(set(map(str, stamped)))} "
                    f"for requested {d.isoformat()}. Treating as not published yet."
                )
                print(note)

        if not unpublished and total == 0:
            unpublished = True
            note = (
                f"No runners found for {d.isoformat()}. "
                "Card may not be published yet — try again later this evening."
            )
            print(note)

    # No fake cards: if we have no real runners, clear the day.
    # Tomorrow tab stays empty until a free source publishes full runner lists.
    if total == 0 and d > date.today():
        meetings = []
        race_ids = []
        unpublished = True
        note = (
            f"No full runner lists for {d.isoformat()} on free Sporting Life yet "
            "(meetings may be listed as DORMANT). Tomorrow tab stays empty until "
            "real runners are available — usually late evening or morning of race day."
        )
        print(note)
    elif unpublished and total == 0:
        meetings = []
        race_ids = []
    elif total == 0 and d == date.today():
        note = (
            f"Scrape returned 0 runners for today ({d.isoformat()}). "
            "Check Sporting Life / scraper."
        )
        print(note)

    out = {
        "date": d.isoformat(),
        "source": "sportinglife",
        "scraped_at": datetime.utcnow().isoformat() + "Z",
        "race_id_fingerprint": race_ids[:40],
        "published": not unpublished,
        "note": note,
        "meetings": meetings,
    }
    path = ROOT_DIR / f"racecards-{d.isoformat()}.json"
    path.write_text(json.dumps(out, indent=2), encoding="utf-8")
    print(f"Wrote {path}")


if __name__ == "__main__":
    main()
