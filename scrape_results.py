#!/usr/bin/env python3
"""Scrape UK/IRE race results from Sporting Life for a date."""

import argparse
import json
import re
import sys
import time
from datetime import date, datetime, timedelta
from pathlib import Path
import requests

ROOT = Path(__file__).resolve().parent
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36",
    "Accept-Language": "en-GB,en;q=0.9",
}
UK_IRE = {"ENG", "IRE", "EIRE", "SCO", "WAL", "GB", "UK", "IE", "NI", "England", "Ireland", "Scotland", "Wales"}


def parse_date(arg: str) -> date:
    if arg.lower() == "today":
        return date.today()
    if arg.lower() == "yesterday":
        return date.today() - timedelta(days=1)
    return datetime.strptime(arg, "%Y-%m-%d").date()


def extract_next(html: str) -> dict:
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


def parse_odds(s) -> float:
    if not s:
        return 0.0
    s = str(s).strip().upper()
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
        return v if v > 1 else 0.0
    except ValueError:
        return 0.0


def find_rides(node):
    if isinstance(node, dict):
        if "rides" in node and isinstance(node["rides"], list) and node["rides"]:
            return node["rides"]
        for v in node.values():
            found = find_rides(v)
            if found:
                return found
    elif isinstance(node, list):
        for item in node:
            found = find_rides(item)
            if found:
                return found
    return None


def fetch_race_result(date_str, course, race_id, race_name):
    course_slug = slugify(course)
    race_slug = slugify(race_name)[:90] or "race"
    url = f"https://www.sportinglife.com/racing/results/{date_str}/{course_slug}/{race_id}/{race_slug}"
    try:
        r = requests.get(url, headers=HEADERS, timeout=15)
        if r.status_code != 200:
            url2 = f"https://www.sportinglife.com/racing/results/{date_str}/{course_slug}/{race_id}"
            r = requests.get(url2, headers=HEADERS, timeout=15)
            if r.status_code != 200:
                return []
        data = extract_next(r.text)
        rides = find_rides(data) or []
        out = []
        for ride in rides:
            horse = ride.get("horse") or {}
            name = horse.get("name") or ride.get("horse_name")
            if not name:
                continue
            pos = ride.get("finish_position")
            try:
                pos = int(pos) if pos is not None else None
            except (TypeError, ValueError):
                pos = None
            status = str(ride.get("ride_status") or ride.get("status") or "").upper()
            # Normalise common non-runner flags from Sporting Life
            if not status or status in ("NONE", "NULL"):
                # Some payloads put NR in position text / horse status
                hs = str((ride.get("horse") or {}).get("status") or "").upper()
                if hs:
                    status = hs
            if any(x in status for x in ("NON_RUNNER", "NON-RUNNER", "WITHDRAWN")) or status in ("NR", "WD"):
                status = "NON_RUNNER"
                pos = 0
            sp = ""
            betting = ride.get("betting") or {}
            sp = betting.get("starting_price") or betting.get("current_odds") or ""
            out.append({
                "name": name,
                "position": pos,
                "status": status,
                "sp": parse_odds(sp) or None,
            })
        return out
    except Exception as e:
        print(f"  result fetch fail {course} {race_id}: {e}", file=sys.stderr)
        return []


# Common non-UK course name fragments to skip when country is missing on the feed
FOREIGN_HINTS = (
    "cagnes", "vincennes", "lyon", "croise", "mahoning", "mountaineer", "zia park",
    "chaumont", "auteuil", "longchamp", "chantilly", "deauville", "meadowlands",
    "gulfstream", "santa anita", "flemington", "moonee", "randwick", "happy valley",
    "sha tin", "kenilworth", "durham", "philadelphia", "charles town", "penn national",
)


def is_uk_ire_course(course: str, country: str) -> bool:
    ctry = (country or "").upper().strip()
    if ctry in UK_IRE:
        return True
    if ctry and ctry not in UK_IRE and ctry not in ("", "NONE", "NULL"):
        # explicit foreign country
        if ctry in ("FRA", "FR", "USA", "US", "AUS", "HK", "SAF", "JPN", "GER", "ITY", "SPA"):
            return False
    name = (course or "").lower()
    if any(h in name for h in FOREIGN_HINTS):
        return False
    # No country (common on SL results list) — keep unless foreign hint matched
    return True


def runners_from_top_horses(race: dict) -> list:
    out = []
    for th in race.get("top_horses") or []:
        if not th.get("name"):
            continue
        out.append({
            "name": th.get("name"),
            "position": th.get("position"),
            "status": "FINISHED",
            "sp": parse_odds(th.get("odds")) or None,
        })
    return out


def fetch_results(d: date) -> dict:
    """Scrape all UK/IRE results for a date.

    Prefer list-page top_horses (fast, reliable). Optionally enrich with full
    result pages — but never drop a race just because the detail page failed.
    """
    date_str = d.isoformat()
    url = f"https://www.sportinglife.com/racing/results/{date_str}"
    print(f"Fetching {url}")
    r = requests.get(url, headers=HEADERS, timeout=25)
    r.raise_for_status()
    data = extract_next(r.text)
    try:
        raw = data["props"]["pageProps"]["meetings"]
    except (KeyError, TypeError):
        print("No meetings in results page", file=sys.stderr)
        return {"date": date_str, "meetings": []}

    meetings = []
    for m in raw:
        summary = m.get("meeting_summary") or {}
        course_info = summary.get("course") or {}
        if isinstance(course_info, dict):
            country = (course_info.get("country") or {}).get("short_name") or course_info.get("country_code") or ""
            course = course_info.get("name") or summary.get("course_name") or "Unknown"
        else:
            country = ""
            course = str(course_info or summary.get("course_name") or "Unknown")

        if not is_uk_ire_course(course, country):
            print(f"  skip foreign meeting: {course} ({country})")
            continue

        races_out = []
        for race in m.get("races") or []:
            stage = str(race.get("race_stage") or "").upper()
            top = runners_from_top_horses(race)
            if stage and stage not in ("WEIGHEDIN", "RESULT", "FINISHED", "OFF", "FINAL"):
                if not top:
                    continue

            country_r = (race.get("country_short_name") or country or "").upper()
            course_r = race.get("course_name") or course
            if not is_uk_ire_course(course_r, country_r):
                continue

            ref = race.get("race_summary_reference") or {}
            race_id = str(ref.get("id") or race.get("race_id") or "")
            race_name = race.get("name") or ""
            race_time = race.get("time") or race.get("off_time") or ""

            # Start from top_horses so we never miss a finished race
            runners = list(top)

            # Optional full-field enrich (slow). Default off — top_horses covers
            # win/place settlement for tipped horses that finished in the frame.
            # Set FULL_RESULTS=1 in env to enable detail pages.
            import os
            if os.environ.get("FULL_RESULTS") == "1" and race_id and len(runners) < 4:
                try:
                    print(f"  {course_r} {race_time} …")
                    full = fetch_race_result(date_str, course_r, race_id, race_name)
                    if full and len(full) >= len(runners):
                        runners = full
                    time.sleep(0.2)
                except Exception as e:
                    print(f"  detail fail {course_r} {race_time}: {e}", file=sys.stderr)
            else:
                print(f"  {course_r} {race_time} top_horses={len(runners)}")

            if runners:
                races_out.append({
                    "time": race_time,
                    "name": race_name,
                    "course": course_r,
                    "distance": race.get("distance") or "",
                    "going": race.get("going") or summary.get("going") or "",
                    "field_size": max(len(runners), int(race.get("field_size") or 0) or len(runners)),
                    "runners": runners,
                })

        if races_out:
            meetings.append({"course": course, "races": races_out})
            print(f"  kept {course}: {len(races_out)} races")

    return {
        "date": date_str,
        "source": "sportinglife",
        "scraped_at": datetime.utcnow().isoformat() + "Z",
        "meetings": meetings,
    }


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--date", default="yesterday")
    args = p.parse_args()
    d = parse_date(args.date)
    data = fetch_results(d)
    n = sum(len(r["runners"]) for m in data["meetings"] for r in m["races"])
    path = ROOT / f"results-{d.isoformat()}.json"
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    print(f"Wrote {path} meetings={len(data['meetings'])} runners={n}")


if __name__ == "__main__":
    main()
