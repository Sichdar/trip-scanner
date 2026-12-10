"""Scan Google Flights for cheap trips from Lisbon and write docs/results.json.

Three trip types (see settings.toml):
  weekend       Friday -> Sunday, with departure/landing hours
  long_weekend  4-5 days that include Saturday and Sunday
  week          Saturday -> Saturday or Sunday -> Sunday

How: one one-way search per (city, direction, day). Each search returns every
flight that day with times and the price for all passengers. Trips are then
built locally by pairing the cheapest allowed outbound with the cheapest
allowed return, so one search serves every trip type that uses that day.

Usage:  uv run python scanner/scan.py            full scan
        uv run python scanner/scan.py --quick    3 cities, 3 weekends (test)
"""

from __future__ import annotations

import argparse
import concurrent.futures as cf
import gzip
import datetime as dt
import json
import logging
import sys
import threading
import time
import tomllib
import urllib.parse
import warnings
from pathlib import Path

warnings.filterwarnings("ignore")
logging.disable(logging.WARNING)

from fli.models import Airport, FlightSearchFilters, FlightSegment, PassengerInfo, TripType  # noqa: E402
from fli.search import SearchFlights  # noqa: E402


ROOT = Path(__file__).resolve().parent.parent
OUT_FILE = ROOT / "docs" / "results.json"
CACHE_FILE = ROOT / "docs" / "cache.json.gz"
STATUS_FILE = ROOT / "docs" / "status.json"
WORKERS = 3
ATTEMPTS = 4
MIN_INTERVAL = 0.35  # seconds between searches, all threads together (~3 a second)
KEEP_PER_TYPE = 400

# Airlines whose cheapest fare usually allows only a small under-seat bag,
# so a wheeled cabin bag costs extra (checked 10/12/2026, Likely; fares change).
CABIN_BAG_EXTRA = {"FR", "RK", "U2", "EC", "DS", "W6", "W4", "W9", "VY", "HV", "TO", "V7"}

WEEKDAY = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]

# Offsets from each Saturday: (label, out offset, back offset)
PATTERNS = {
    "weekend": [("Fri–Sun", -1, 1)],
    "long_weekend": [
        ("Thu–Sun", -2, 1), ("Fri–Mon", -1, 2), ("Sat–Tue", 0, 3),
        ("Wed–Sun", -3, 1), ("Thu–Mon", -2, 2), ("Fri–Tue", -1, 3),
    ],
    "week": [("Sat–Sat", 0, 7), ("Sun–Sun", 1, 8)],
}


def airport(code: str) -> Airport:
    a = getattr(Airport, code, None) or getattr(Airport, "_" + code, None)
    if a is None:
        raise SystemExit(f"Unknown airport code in settings.toml: {code}")
    return a


def code_of(enum_value) -> str:
    return getattr(enum_value, "name", str(enum_value)).lstrip("_")


_local = threading.local()


def searcher() -> SearchFlights:
    if not hasattr(_local, "s"):
        _local.s = SearchFlights()
    return _local.s


def simplify(fr) -> dict | None:
    if fr.price is None or not fr.legs:
        return None
    legs = fr.legs
    airlines = []
    for leg in legs:
        c = code_of(leg.airline) if leg.airline else "?"
        if c not in airlines:
            airlines.append(c)
    first = legs[0].airline
    return {
        "price": round(float(fr.price)),
        "dep": legs[0].departure_datetime.isoformat(timespec="minutes"),
        "arr": legs[-1].arrival_datetime.isoformat(timespec="minutes"),
        "from": code_of(legs[0].departure_airport),
        "to": code_of(legs[-1].arrival_airport),
        "stops": fr.stops,
        "airlines": airlines,
        "airline": fr.primary_airline_name or (first.value if first else "?"),
        "flights": [f"{code_of(l.airline) if l.airline else ''}{l.flight_number}" for l in legs],
        "minutes": fr.duration,
        "self_transfer": bool(fr.self_transfer),
    }


def one_way(origin: list[str], dest: list[str], date: str, adults: int, currency: str) -> list[dict]:
    f = FlightSearchFilters(
        trip_type=TripType.ONE_WAY,
        passenger_info=PassengerInfo(adults=adults),
        flight_segments=[FlightSegment(
            departure_airport=[[airport(c), 0] for c in origin],
            arrival_airport=[[airport(c), 0] for c in dest],
            travel_date=date,
        )],
    )
    last = None
    for attempt in range(ATTEMPTS):
        pace()
        try:
            res = searcher().search(f, currency=currency, language="en", country="PT") or []
            calm_down()
            return [s for s in (simplify(r) for r in res) if s]
        except Exception as e:  # Google refusal or network hiccup: everyone pauses, then retry
            last = e
            refused()
    raise last  # type: ignore[misc]


# Pacing shared by all threads. Test on 10/12/2026: ~8 searches a second was
# refused after ~800 searches ("no ds:1 payload" = blocked page) and then only
# let through slowly. So keep a steady pace and pause everyone after a refusal.
_pace_lock = threading.Lock()
_next_slot = 0.0
_pause = 0.0  # current pause after a refusal, seconds


def pace() -> None:
    global _next_slot
    with _pace_lock:
        now = time.monotonic()
        wait = max(0.0, _next_slot - now)
        _next_slot = max(now, _next_slot) + MIN_INTERVAL
    if wait:
        time.sleep(wait)


def refused() -> None:
    global _next_slot, _pause
    with _pace_lock:
        _pause = min(max(_pause * 2, 20.0), 300.0)
        _next_slot = max(_next_slot, time.monotonic() + _pause)


def calm_down() -> None:
    global _pause
    with _pace_lock:
        _pause = max(0.0, _pause * 0.9 - 1)


def gf_link(origin, city, codes, out, back, max_stops, adults, currency) -> str:
    """Google Flights round-trip search with these dates, passengers and stops.

    Uses the plain-text ``q=`` form: checked 10/12/2026 in a browser, it opens
    with the right passengers, dates and Nonstop filter (a hand-built ``tfs``
    token opened with "Oops, something went wrong").
    """
    to = codes[0] if len(codes) == 1 else city
    frm = origin[0] if len(origin) == 1 else "Lisbon"
    q = f"Flights to {to} from {frm} on {out} through {back} for {adults} adults"
    if max_stops == 0:
        q += " nonstop"
    return (f"https://www.google.com/travel/flights?q={urllib.parse.quote(q)}"
            f"&curr={currency}&hl=en&gl=PT")


def hour_of(iso: str) -> float:
    t = dt.datetime.fromisoformat(iso)
    return t.hour + t.minute / 60


def build_trips(kind, cfg, saturdays, cities, flights, start, end):
    rules = cfg.get(kind, {})
    max_stops = rules.get("max_stops", 1)
    trips = []
    for sat in saturdays:
        for label, o, b in PATTERNS[kind]:
            out_d, back_d = sat + dt.timedelta(days=o), sat + dt.timedelta(days=b)
            if out_d < start or back_d > end:
                continue
            for city, codes in cities.items():
                outs = flights.get(("out", city, out_d.isoformat()))
                backs = flights.get(("back", city, back_d.isoformat()))
                if not outs or not backs:
                    continue
                outs = [f for f in outs if f["stops"] <= max_stops]
                backs = [f for f in backs if f["stops"] <= max_stops]
                if kind == "weekend":
                    outs = [f for f in outs if hour_of(f["dep"]) >= rules.get("leave_friday_from", 0)]
                    backs = [f for f in backs if f["arr"][:10] == back_d.isoformat()
                             and hour_of(f["dep"]) >= rules.get("leave_sunday_from", 0)
                             and hour_of(f["arr"]) <= rules.get("land_sunday_by", 24)]
                if not outs or not backs:
                    continue
                fo = min(outs, key=lambda f: (f["price"], f["minutes"]))
                fb = min(backs, key=lambda f: (f["price"], f["minutes"]))
                total = fo["price"] + fb["price"]
                trips.append({
                    "city": city,
                    "sat": sat.isoformat(),
                    "kind": label,
                    "days": (back_d - out_d).days + 1,
                    "out": fo,
                    "back": fb,
                    "total": total,
                    "pp": round(total / cfg["adults"]),
                    "bag_extra": bool(set(fo["airlines"] + fb["airlines"]) & CABIN_BAG_EXTRA),
                    "link": gf_link(cfg["origin"], city, codes, out_d.isoformat(), back_d.isoformat(),
                                    max_stops, cfg["adults"], cfg["currency"]),
                })
    trips.sort(key=lambda t: t["total"])
    if kind == "long_weekend":  # keep the cheapest pattern per city and weekend
        seen, kept = set(), []
        for t in trips:
            wk = (t["city"], t["sat"])
            if wk in seen:
                continue
            seen.add(wk)
            kept.append(t)
        trips = kept
    # keep the cheapest N, plus the cheapest trip of every city
    keep = trips[:KEEP_PER_TYPE]
    cities_in = {t["city"] for t in keep}
    for t in trips[KEEP_PER_TYPE:]:
        if t["city"] not in cities_in:
            keep.append(t)
            cities_in.add(t["city"])
    return keep


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--quick", action="store_true", help="3 cities, 3 weekends")
    ap.add_argument("--minutes", type=float, default=0,
                    help="stop starting new searches after this many minutes (0 = no limit)")
    args = ap.parse_args()

    cfg = tomllib.loads((ROOT / "settings.toml").read_text(encoding="utf-8"))
    cities: dict[str, list[str]] = dict(cfg["destinations"])
    far: dict[str, list[str]] = dict(cfg.get("far", {}))  # far away: week trips only
    for codes in [*cities.values(), *far.values()]:
        for c in codes:
            airport(c)  # fail early on a typo
    if args.quick:
        cities, far = dict(list(cities.items())[:3]), {}
    every = cities | far
    cities_for = {k: every if k == "week" else cities for k in PATTERNS}

    today = dt.date.today()
    start = today + dt.timedelta(days=1)
    end = today + dt.timedelta(days=round(cfg["months_ahead"] * 30.5))
    first_sat = start + dt.timedelta(days=(5 - start.weekday()) % 7)
    saturdays = []
    s = first_sat
    while s <= end:
        saturdays.append(s)
        s += dt.timedelta(days=7)
    # also the Saturday before, so a Wed-Sun etc. starting this week is included
    saturdays.insert(0, first_sat - dt.timedelta(days=7))
    if args.quick:
        saturdays = saturdays[1:4]

    # which (direction, city, day) searches are needed
    needed: set[tuple[str, str, str]] = set()
    for kind, pats in PATTERNS.items():
        for sat in saturdays:
            for _, o, b in pats:
                out_d, back_d = sat + dt.timedelta(days=o), sat + dt.timedelta(days=b)
                if out_d < start or back_d > end:
                    continue
                for city in cities_for[kind]:
                    needed.add(("out", city, out_d.isoformat()))
                    needed.add(("back", city, back_d.isoformat()))

    # Searches already done on earlier runs (key -> fetched time + flights).
    # A GitHub run is slowed down by Google after ~750 searches (10/12/2026:
    # 2,250 of 6,900 in 2 hours), so each run refreshes the oldest searches
    # for up to --minutes and reuses the rest from this cache.
    cache: dict[str, dict] = {}
    if CACHE_FILE.exists() and not args.quick:
        try:
            cache = json.loads(gzip.decompress(CACHE_FILE.read_bytes()))
        except Exception as e:
            print(f"Cache unreadable, starting empty: {e}")
    ck = lambda k: "|".join(k)  # noqa: E731
    stale_after = dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=20)

    def age_order(k):
        c = cache.get(ck(k))
        return (c["t"] if c else "", k[2], k[1], k[0])  # missing first, then oldest, then nearest date

    todo = [k for k in sorted(needed, key=age_order)
            if ck(k) not in cache or dt.datetime.fromisoformat(cache[ck(k)]["t"]) < stale_after]
    print(f"{len(every)} cities ({len(far)} far, week only), {len(saturdays)} weekends, {len(needed)} searches needed, "
          f"{len(needed) - len(todo)} fresh in cache, {len(todo)} to do", flush=True)
    t0 = time.time()
    deadline = t0 + args.minutes * 60 if args.minutes else float("inf")

    class OutOfTime(Exception):
        pass

    def run(key):
        if time.time() > deadline:
            raise OutOfTime
        direction, city, day = key
        if direction == "out":
            return key, one_way(cfg["origin"], every[city], day, cfg["adults"], cfg["currency"])
        return key, one_way(every[city], cfg["origin"], day, cfg["adults"], cfg["currency"])

    done = failed = 0
    for round_no in (1, 2):  # round 2 retries what failed, after a pause
        if round_no == 2:
            if not todo or time.time() + 180 > deadline:
                break
            print(f"Retrying {len(todo)} failed searches after a 2-minute pause", flush=True)
            time.sleep(120)
        failed_keys = []
        with cf.ThreadPoolExecutor(WORKERS) as pool:
            futures = {pool.submit(run, k): k for k in todo}
            for i, fut in enumerate(cf.as_completed(futures), 1):
                try:
                    key, res = fut.result()
                    cache[ck(key)] = {"t": dt.datetime.now(dt.timezone.utc).isoformat(timespec="minutes"),
                                      "f": res}
                    done += 1
                except OutOfTime:
                    pass
                except Exception as e:
                    failed_keys.append(futures[fut])
                    if len(failed_keys) <= 3:
                        print(f"  search failed: {type(e).__name__}: {str(e)[:150]}", flush=True)
                if i % 250 == 0:
                    print(f"  {i}/{len(todo)} tried, {done} done, {len(failed_keys)} failed, "
                          f"{time.time() - t0:.0f} s", flush=True)
        todo = failed_keys
    failed = len(todo)
    secs = round(time.time() - t0)

    # keep only what is still needed, so the cache doesn't grow forever
    cache = {k: v for k, v in cache.items() if tuple(k.split("|")) in needed}
    if not args.quick:
        CACHE_FILE.parent.mkdir(exist_ok=True)
        CACHE_FILE.write_bytes(gzip.compress(json.dumps(cache, separators=(",", ":")).encode()))
    flights = {tuple(k.split("|")): v["f"] for k, v in cache.items()} if not args.quick else {}
    fetched = {tuple(k.split("|")): v["t"] for k, v in cache.items()}
    coverage = len(cache) / len(needed) if needed else 0
    print(f"Searches done {done}, failed {failed}, {secs} s; cache covers {coverage:.0%}")
    if not args.quick:  # small file the page reads to show how the last scan went
        STATUS_FILE.write_text(json.dumps({
            "finished": dt.datetime.now(dt.timezone.utc).isoformat(timespec="minutes"),
            "searches": done, "failed": failed, "seconds": secs,
            "needed": len(needed), "coverage": round(coverage, 3)}), encoding="utf-8")
    if args.quick:  # quick test: use this run's results only
        flights = {tuple(k.split("|")): v["f"] for k, v in cache.items()}
    elif coverage < 0.9 and OUT_FILE.exists():
        print("Less than 90% of searches available yet: keeping the previous page results.")
        return 0
    elif done == 0 and OUT_FILE.exists():
        print("Nothing needed refreshing: keeping the previous page results (and its price changes).")
        return 0

    previous = {}
    if OUT_FILE.exists() and not args.quick:
        try:
            old = json.loads(OUT_FILE.read_text(encoding="utf-8"))
            for kind, lst in old.get("trips", {}).items():
                for t in lst:
                    previous[(kind, t["city"], t["out"]["dep"][:10], t["back"]["dep"][:10])] = t["total"]
        except Exception:
            pass

    trips = {}
    for kind in PATTERNS:
        lst = build_trips(kind, cfg, saturdays, cities_for[kind], flights, start, end)
        for t in lst:
            was = previous.get((kind, t["city"], t["out"]["dep"][:10], t["back"]["dep"][:10]))
            if was is not None and was != t["total"]:
                t["was"] = was
            t["checked"] = min(fetched.get(("out", t["city"], t["out"]["dep"][:10]), ""),
                               fetched.get(("back", t["city"], t["back"]["dep"][:10]), ""))[:10]
        trips[kind] = lst
        print(f"{kind}: {len(lst)} trips, cheapest "
              + (f"{lst[0]['city']} {lst[0]['total']} {cfg['currency']}" if lst else "none"))

    result = {
        "generated": dt.datetime.now(dt.timezone.utc).isoformat(timespec="minutes"),
        "settings": {k: cfg[k] for k in ("origin", "adults", "months_ahead", "currency")}
        | {k: cfg.get(k, {}) for k in PATTERNS},
        "stats": {"searches": done, "needed": len(needed), "coverage": round(coverage, 3),
                  "failed": failed, "seconds": secs, "cities": len(every), "quick": args.quick},
        "trips": trips,
    }
    out = OUT_FILE if not args.quick else OUT_FILE.with_name("results-quick.json")
    out.parent.mkdir(exist_ok=True)
    out.write_text(json.dumps(result, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    print(f"Wrote {out} ({out.stat().st_size // 1024} KB)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
