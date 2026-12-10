"""Turn costs.toml (easy to edit) into costs.json (what the page reads).

Usage: python scanner/costs_json.py [output file]   (default docs/costs.json)
Standard library only, so it runs on GitHub without installing anything.
"""
import json
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FIELDS = {"stay_budget", "stay_mid", "bus", "taxi", "level", "how", "passport"}


def main() -> int:
    out = Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / "docs" / "costs.json"
    costs = tomllib.loads((ROOT / "costs.toml").read_text(encoding="utf-8"))
    settings = tomllib.loads((ROOT / "settings.toml").read_text(encoding="utf-8"))
    cities = settings["destinations"] | settings.get("far", {})
    clean = {}
    for city, c in costs.items():
        unknown = set(c) - FIELDS
        if unknown:
            print(f"costs.toml: {city}: unknown fields {sorted(unknown)} ignored")
        missing = {"stay_budget", "stay_mid", "taxi", "level"} - set(c)
        if missing:
            print(f"costs.toml: {city}: missing {sorted(missing)}, city skipped")
            continue
        clean[city] = {k: v for k, v in c.items() if k in FIELDS}
    for city in cities:
        if city not in clean:
            print(f"costs.toml: no costs for {city}: the page shows flights only for it")
    out.parent.mkdir(exist_ok=True)
    out.write_text(json.dumps({"cities": clean}, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    print(f"Wrote {out} ({len(clean)} cities)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
