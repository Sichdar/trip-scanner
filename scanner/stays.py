"""Live prices for places to stay, for the trips worth looking at.

Reads docs/results.json (made by scan.py), picks the trips the page shows first
(cheapest per city, cheapest overall, cheapest a day, good-value ones), and looks
up Google Hotels for each trip's city and dates. Writes docs/stays.json:

  {"generated": ..., "stays": {"Paris|2027-02-19|2027-02-21":
      {"t": when checked, "n": hotels, "low": a night, "mid": a night, "p": [every price, a night]}}}

  Only hotels of 2+ stars, rated 3.5+/5, no hostels or capsule rooms, in the city centre.
  low = budget    = the 2nd cheapest of them (a decent budget hotel)
  mid = mid-range = the middle (median) price of those hotels
  p   = all their prices, cheapest first, so the rule can change without new lookups
Prices are a night for a room for 2 adults, with taxes and fees.

How (tested 10/12/2026): a plain request to google.com/travel/search?q=hotels in
CITY from DATE to DATE for 2 adults returns ~18 hotels with prices in the page
text. Google sometimes answers without the list: then we retry once.

Usage:  uv run python scanner/stays.py --minutes 12
        uv run python scanner/stays.py --test Funchal 2027-02-19 2027-02-21
"""

from __future__ import annotations

import argparse
import datetime as dt
import html
import json
import re
import statistics
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

from curl_cffi import requests

ROOT = Path(__file__).resolve().parent.parent
RESULTS = ROOT / "docs" / "results.json"
OUT_FILE = ROOT / "docs" / "stays.json"
FRESH_HOURS = 44        # a stay checked less than this long ago is not looked up again
GAP = 1.5               # seconds between lookups
MIN_RATING = 3.5        # hotels rated below this (out of 5) are left out
DEAL = 0.65             # same rule as the page's gold ring
PER_KIND = 25           # cheapest N trips in total and N a day, per trip type
COOKIES = {"CONSENT": "YES+cb", "SOCS": "CAESHAgBEhJnd3NfMjAyMzA4MTAtMF9SQzIaAmVuIAEaBgiAo_CmBg"}


def fetch(city: str, checkin: str, checkout: str, adults: int = 2) -> str:
    # "central": without it London's list was mostly suburbs and Heathrow hotels (tested 10/12/2026)
    q = f"hotels in central {city} from {checkin} to {checkout} for {adults} adults"
    url = f"https://www.google.com/travel/search?q={urllib.parse.quote(q)}&hl=en&gl=PT&curr=EUR"
    r = requests.get(url, impersonate="chrome", timeout=40, cookies=COOKIES,
                     headers={"Accept-Language": "en-GB,en;q=0.9"})
    r.raise_for_status()
    return r.text


def page_lines(page: str) -> list[str]:
    body = re.sub(r"<script.*?</script>|<style.*?</style>", "", page, flags=re.S)
    return [s.strip() for s in html.unescape(re.sub(r"<[^>]+>", "\n", body)).split("\n") if s.strip()]


CURRENCY = {"€": "EUR", "$": "USD", "US$": "USD", "£": "GBP"}
_rates: dict[str, float] = {}


def to_eur(amount: float, cur: str) -> float | None:
    """Google shows prices in the currency of the computer's country, whatever the link asks
    for: euros on this PC, dollars on GitHub's US servers (found 10/12/2026). Other currencies
    are turned into euros with the European Central Bank's rate of the day."""
    if cur == "EUR":
        return amount
    if not _rates:
        # Frankfurter republishes the ECB rates; the ECB itself is the backup (curl_cffi cannot
        # resolve its name on this PC, so plain urllib, tested 10/12/2026)
        try:
            _rates.update(json.loads(urllib.request.urlopen(
                "https://api.frankfurter.dev/v1/latest?symbols=USD,GBP", timeout=30).read())["rates"])
        except Exception as e:
            try:
                xml = urllib.request.urlopen("https://www.ecb.europa.eu/stats/eurofxref/eurofxref-daily.xml",
                                             timeout=30).read().decode()
                _rates.update({c: float(r) for c, r in re.findall(r"currency='(\w+)' rate='([\d.]+)'", xml)})
            except Exception as e2:
                print(f"  no exchange rates: {type(e).__name__}, {type(e2).__name__} {str(e2)[:100]}", flush=True)
                _rates["none"] = 0
        if _rates.get("USD"):
            print(f"  prices not in euros: converting, 1 EUR = {_rates['USD']} USD", flush=True)
    return amount / _rates[cur] if _rates.get(cur) else None


def parse(page: str, nights: int | None = None) -> list[dict]:
    """Each hotel shows: name, '€123', ['$88 nightly' on US pages,] '€245 total',
    '2 nights with taxes + fees', then its rating ('4.5') and kind ('4-star hotel'). The same
    price block repeats after 'View prices', which is skipped. The night price is the total /
    nights, because the US 'nightly' price leaves out taxes ($88 nightly, $229 for 2 nights).
    Prices come back in euros. With `nights`, prices for another length of stay are left out:
    Google sometimes ignores the dates asked for and shows its default stay (Dec 15-16, 1 night,
    seen 10/12/2026)."""
    lines = page_lines(page)
    money = re.compile(r"(US\$|[€$£])\s?([\d,]+)")
    hotels = []
    for i in range(1, len(lines) - 3):
        if not money.fullmatch(lines[i]) or lines[i - 1] == "View prices":
            continue
        j = i + 1 + bool(re.fullmatch(r"(?:US\$|[€$£])\s?[\d,]+ nightly", lines[i + 1]))
        tot = re.fullmatch(r"(US\$|[€$£])\s?([\d,]+) total", lines[j])
        stay = re.match(r"(\d+) nights? with taxes", lines[j + 1])
        if not (tot and stay) or (nights and int(stay.group(1)) != nights):
            continue
        block = lines[i:i + 40]
        nxt = next((k for k in range(j + 2, len(block)) if money.fullmatch(block[k]) and block[k - 1] != "View prices"
                    and k + 1 < len(block) and re.search(r"total|nightly", block[k + 1])), len(block))
        block = block[:nxt]
        rating = next((float(x) for x in block[2:15] if re.fullmatch(r"[1-5]\.\d", x)), None)
        stars = next((int(m.group(1)) for x in block if (m := re.fullmatch(r"(\d)-star (?:tourist )?(?:hotel|residence)", x))), None)
        eur = to_eur(int(tot.group(2).replace(",", "")) / int(stay.group(1)), CURRENCY[tot.group(1)])
        if eur is not None:
            hotels.append({"name": lines[i - 1], "night": round(eur), "rating": rating, "stars": stars})
    return hotels


NOT_A_ROOM = re.compile(r"hostel|capsule|dorm|meininger|generator|a&o|st christopher|next house|backpack", re.I)


def summary(hotels: list[dict]) -> dict | None:
    """Hotels of 2+ stars rated 3.5+, no hostels or capsules (their 'room for 2' can be two dorm beds)."""
    p = sorted(h["night"] for h in hotels if (h["rating"] or 0) >= MIN_RATING
               and (h["stars"] or 0) >= 2 and not NOT_A_ROOM.search(h["name"]))
    if len(p) < 5:
        return None
    return {"n": len(p), "low": p[1], "mid": round(statistics.median(p)), "p": p}


_told = False


def look_up(city: str, checkin: str, checkout: str) -> dict | None:
    global _told
    nights = (dt.date.fromisoformat(checkout) - dt.date.fromisoformat(checkin)).days
    for attempt in range(2):
        try:
            page = fetch(city, checkin, checkout)
            s = summary(parse(page, nights))
            if s:
                return s
            if not _told:  # say once what Google sent instead of a hotel list
                _told = True
                lines = page_lines(page)
                # the whole page's text, for the workflow to keep as a downloadable file
                (ROOT / "stays-debug.txt").write_text("\n".join(lines), encoding="utf-8")
                prices = [n for n, x in enumerate(lines) if re.search(r"\d", x) and re.search(r"[€$£]|EUR|USD", x)
                          and "Under" not in x]
                first = prices[0] if prices else 0
                print(f"  no hotel list for {city}: {len(page)} bytes, {page.count('€')} €, {page.count('$')} $, "
                      f"{len(parse(page))} hotels parsed; around the first price: "
                      f"{' | '.join(lines[max(0, first - 3):first + 12])[:500]}", flush=True)
        except Exception as e:  # network hiccup or refusal
            print(f"  {city} {checkin}: {type(e).__name__} {str(e)[:100]}", flush=True)
        time.sleep(GAP * 4)
    return None


def wanted(results: dict) -> list[tuple[str, str, str]]:
    """(city, check-in, check-out) for the trips the page shows first, most useful first."""
    picks: list[tuple[str, str, str]] = []
    for kind, trips in results["trips"].items():
        per_day = lambda t: t["total"] / t["days"]  # noqa: E731
        by_city: dict[str, list[float]] = {}
        for t in trips:
            by_city.setdefault(t["city"], []).append(per_day(t))
        usual = {c: statistics.median(v) for c, v in by_city.items() if len(v) >= 5}
        groups = [
            sorted(trips, key=lambda t: t["total"])[:PER_KIND],
            sorted(trips, key=per_day)[:PER_KIND],
            [t for t in trips if t["city"] in usual and per_day(t) <= DEAL * usual[t["city"]]],
        ]
        seen = set()
        cheapest_per_city = [t for t in sorted(trips, key=lambda t: t["total"])
                             if not (t["city"] in seen or seen.add(t["city"]))]
        for t in cheapest_per_city + [t for g in groups for t in g]:
            picks.append((t["city"], t["out"]["dep"][:10], t["back"]["dep"][:10]))
    out, seen2 = [], set()
    for p in picks:
        if p not in seen2:
            seen2.add(p)
            out.append(p)
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--minutes", type=float, default=12, help="stop after this many minutes")
    ap.add_argument("--test", nargs=3, metavar=("CITY", "IN", "OUT"), help="look up one stay and print it")
    args = ap.parse_args()

    if args.test:
        hotels = parse(fetch(*args.test))
        for h in sorted(hotels, key=lambda h: h["night"]):
            print(f"  €{h['night']:>4}  {h['rating'] or '-':>3}  {h['name']}")
        print(summary(hotels))
        return 0

    if not RESULTS.exists():
        print("No results.json yet: nothing to look up.")
        return 0
    results = json.loads(RESULTS.read_text(encoding="utf-8"))
    old = {}
    if OUT_FILE.exists():
        try:
            old = json.loads(OUT_FILE.read_text(encoding="utf-8")).get("stays", {})
        except Exception:
            pass
    today = dt.date.today().isoformat()
    now = dt.datetime.now(dt.timezone.utc)
    want = wanted(results)
    stays = {k: v for k, v in old.items() if k.split("|")[1] > today}  # drop past dates
    todo = [w for w in want
            if "|".join(w) not in stays
            or now - dt.datetime.fromisoformat(stays["|".join(w)]["t"]) > dt.timedelta(hours=FRESH_HOURS)]
    todo.sort(key=lambda w: (("|".join(w)) in stays, want.index(w)))  # never looked up first
    print(f"{len(want)} stays wanted, {len(want) - len(todo)} fresh, {len(todo)} to look up", flush=True)

    t0, done, failed, misses = time.time(), 0, 0, 0
    for city, cin, cout in todo:
        if time.time() - t0 > args.minutes * 60:
            break
        s = look_up(city, cin, cout)
        if s:
            stays[f"{city}|{cin}|{cout}"] = {"t": dt.datetime.now(dt.timezone.utc).isoformat(timespec="minutes"), **s}
            done += 1
            misses = 0
        else:
            failed += 1
            misses += 1
            if misses >= 8:
                print("8 lookups in a row without hotels: Google is refusing, stopping for today.")
                break
        if (done + failed) % 25 == 0:
            print(f"  {done + failed}/{len(todo)} tried, {done} found, {time.time() - t0:.0f} s", flush=True)
        time.sleep(GAP)

    OUT_FILE.parent.mkdir(exist_ok=True)
    OUT_FILE.write_text(json.dumps({"generated": now.isoformat(timespec="minutes"), "stays": stays},
                                   ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    covered = sum("|".join(w) in stays for w in want)
    print(f"Stays looked up {done}, failed {failed}, {time.time() - t0:.0f} s; "
          f"{covered} of {len(want)} wanted have live prices. Wrote {OUT_FILE}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
