"""Flexible dates: turn the flights already collected by scan.py into flex.json.

No Google searches: it only reads cache.json.gz, so it can run any time (page.yml runs it too).
For every city, direction and day it keeps the cheapest flight for each choice the page offers:
direct or up to one change, with or without the airlines that charge for a cabin bag. The page
then pairs any way out with any way back for the number of nights you pick.

  {"generated": ..., "adults": 2, "cities": {"Madrid": {"to": "MAD",
      "out":  {"2027-02-19": {"t": "2026-12-24", "f": [[price, dep, arr, airline, stops, from, to, bag extra, self transfer], ...]}},
      "back": {...}}}}

Usage:  python3 scanner/flex.py docs/cache.json.gz docs/flex.json
"""

from __future__ import annotations

import datetime as dt
import gzip
import json
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
# same list as scan.py (not imported: that needs the flight library, which page.yml doesn't install)
CABIN_BAG_EXTRA = {"FR", "RK", "U2", "EC", "DS", "W6", "W4", "W9", "VY", "HV", "TO", "V7"}


def best(flights: list[dict]) -> list[list]:
    keep: list[dict] = []
    for max_stops in (0, 1):
        for bags_ok in (True, False):
            fits = [f for f in flights if f["stops"] <= max_stops
                    and (bags_ok or not set(f["airlines"]) & CABIN_BAG_EXTRA)]
            if fits:
                f = min(fits, key=lambda f: (f["price"], f["minutes"] or 0))
                if f not in keep:
                    keep.append(f)
    return [[f["price"], f["dep"], f["arr"], f["airline"], f["stops"], f["from"], f["to"],
             int(bool(set(f["airlines"]) & CABIN_BAG_EXTRA)), int(f["self_transfer"])] for f in keep]


def main(cache_file: str, out_file: str) -> int:
    cfg = tomllib.loads((ROOT / "settings.toml").read_text(encoding="utf-8"))
    codes = {**cfg["destinations"], **cfg.get("far", {})}
    cache = json.loads(gzip.decompress(Path(cache_file).read_bytes()))
    today = dt.date.today().isoformat()
    cities = {c: {"to": a[0] if len(a) == 1 else c, "out": {}, "back": {}} for c, a in codes.items()}
    days = 0
    for key, v in sorted(cache.items()):
        direction, city, day = key.split("|")
        if city not in cities or day <= today:
            continue
        f = best(v["f"])
        if f:
            cities[city][direction][day] = {"t": v["t"][:10], "f": f}
            days += 1
    out = {"generated": dt.datetime.now(dt.timezone.utc).isoformat(timespec="minutes"),
           "adults": cfg["adults"], "cities": cities}
    Path(out_file).write_text(json.dumps(out, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    print(f"flex: {len(cities)} cities, {days} city-days, {Path(out_file).stat().st_size // 1024} KB")
    return 0


if __name__ == "__main__":
    sys.exit(main(*sys.argv[1:3]))
