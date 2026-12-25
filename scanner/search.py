"""One-city search, started by hand from the page's "Search now" button (search.yml).

Looks up every departure day in a month (or the next months) and every return day that fits
the number of nights, for the chosen number of adults, and writes one small file the page shows
in its Flexible tab. Same shape as one city of flex.json.

Usage:  uv run python scanner/search.py --city Zurich --month 2027-02 --nights 2-5 --adults 4 --out search.json
City: a name from docs/cities.json (English or Portuguese) or airport codes such as ZRH or JFK,EWR.
"""

from __future__ import annotations

import argparse
import concurrent.futures as cf
import datetime as dt
import json
import re
import sys
import time
import tomllib
import unicodedata
from pathlib import Path

import scan
from flex import best

ROOT = Path(__file__).resolve().parent.parent
MAX_NIGHTS = 30


def plain(s: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFD", s) if not unicodedata.combining(c)).strip().lower()


def resolve(text: str) -> tuple[str, list[str]]:
    cities = json.loads((ROOT / "docs" / "cities.json").read_text(encoding="utf-8"))
    for name, c in cities.items():
        if plain(text) in [plain(x) for x in [name, *c.get("also", [])]]:
            return name, c["codes"]
    codes = [c.strip().upper() for c in text.split(",")]
    if codes and len(codes) <= 5 and all(re.fullmatch(r"[A-Z]{3}", c) for c in codes):
        for c in codes:
            scan.airport(c)  # stops with a clear message if the code doesn't exist
        for name, c in cities.items():
            if set(codes) <= set(c["codes"]):
                return name, codes
        return ", ".join(codes), codes
    raise SystemExit(f"Unknown city: {text[:40]}. Use a name from docs/cities.json or a 3-letter airport code.")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--city", required=True)
    ap.add_argument("--month", default="all", help="departure month YYYY-MM, or all")
    ap.add_argument("--nights", default="2-7", help="fewest-most nights, e.g. 2-7")
    ap.add_argument("--adults", type=int, default=2, choices=range(1, 10))
    ap.add_argument("--minutes", type=float, default=10)
    ap.add_argument("--out", required=True)
    a = ap.parse_args()

    cfg = tomllib.loads((ROOT / "settings.toml").read_text(encoding="utf-8"))
    name, codes = resolve(a.city)
    m = re.fullmatch(r"(\d{1,2})-(\d{1,2})", a.nights)
    if not m or not 1 <= int(m[1]) <= int(m[2]) <= MAX_NIGHTS:
        raise SystemExit(f"Nights must look like 2-7 (at most {MAX_NIGHTS})")
    lo, hi = int(m[1]), int(m[2])

    first = dt.date.today() + dt.timedelta(days=1)
    last = dt.date.today() + dt.timedelta(days=round(cfg["months_ahead"] * 30.5))
    if a.month != "all":
        y, mo = map(int, re.fullmatch(r"(\d{4})-(\d{2})", a.month).groups())
        first = max(first, dt.date(y, mo, 1))
        last = min(dt.date(y + mo // 12, mo % 12 + 1, 1) - dt.timedelta(days=1),
                   dt.date.today() + dt.timedelta(days=330))
    span = (last - first).days
    if span < 0:
        raise SystemExit(f"No days left to search in {a.month}")
    outs = [first + dt.timedelta(days=i) for i in range(span + 1)]
    backs = [first + dt.timedelta(days=i) for i in range(lo, span + hi + 1)]
    # alternate out and back, spread over the period, so a search cut short still gives useful pairs
    jobs = [("out", x.isoformat()) for x in outs] + [("back", x.isoformat()) for x in backs]
    jobs.sort(key=lambda j: (dt.date.fromisoformat(j[1]).toordinal() % 7, j[1]))
    print(f"{name} {codes}: {len(jobs)} searches, {outs[0]} to {outs[-1]}, {lo}-{hi} nights, {a.adults} adults", flush=True)

    t0 = time.time()
    deadline = t0 + a.minutes * 60

    def run(job):
        if time.time() > deadline:
            raise TimeoutError("out of time")
        direction, day = job
        frm, to = (cfg["origin"], codes) if direction == "out" else (codes, cfg["origin"])
        return scan.one_way(frm, to, day, a.adults, cfg["currency"])

    found: dict[str, dict] = {"out": {}, "back": {}}
    failed = 0
    now = dt.datetime.now(dt.timezone.utc).isoformat(timespec="minutes")
    with cf.ThreadPoolExecutor(scan.WORKERS) as pool:
        futures = {pool.submit(run, j): j for j in jobs}
        for i, fut in enumerate(cf.as_completed(futures), 1):
            direction, day = futures[fut]
            try:
                f = best(fut.result())
                if f:
                    found[direction][day] = {"t": now[:10], "f": f}
            except Exception as e:
                failed += 1
                if failed <= 3:
                    print(f"  {direction} {day}: {type(e).__name__} {str(e)[:120]}", flush=True)
            if i % 25 == 0:
                print(f"  {i}/{len(jobs)}, {failed} failed, {time.time() - t0:.0f} s", flush=True)

    result = {"city": name, "to": codes[0] if len(codes) == 1 else name, "codes": codes, "adults": a.adults,
              "month": a.month, "nights": [lo, hi], "generated": now, "searches": len(jobs), "failed": failed,
              "seconds": round(time.time() - t0), **found}
    Path(a.out).parent.mkdir(parents=True, exist_ok=True)
    Path(a.out).write_text(json.dumps(result, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    print(f"Done: {len(jobs) - failed} of {len(jobs)} searches, {result['seconds']} s, "
          f"{len(found['out'])} days out, {len(found['back'])} days back")
    return 0


if __name__ == "__main__":
    sys.exit(main())
