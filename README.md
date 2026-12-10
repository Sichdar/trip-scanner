# Trip scanner: cheap trips from Lisbon for 2

A web page for your phone with three lists sorted by price, refreshed every morning:

- **Weekend:** out Friday from 18:00, back Sunday (leaving from 12:00, landing in Lisbon by 18:00), direct flights.
- **Long weekend:** 4 or 5 days with a Saturday and a Sunday (Thu–Sun, Fri–Mon, Sat–Tue, Wed–Sun, Thu–Mon, Fri–Tue), direct flights.
- **Week:** Saturday to Saturday or Sunday to Sunday, up to one change.

All prices are for 2 adults, round trip, economy, without a cabin bag, for the next 6 months.
A switch on the page shows them for **1 adult** instead (half the price for 2).

Each trip also has a **whole trip** price: flights + nights × a room + airport transport + daily spending.
Rooms use live Google Hotels prices for the trips shown first (about 170 a day, looked up by
[`scanner/stays.py`](scanner/stays.py) after the flight scan), and the estimates in [`costs.toml`](costs.toml) for the rest.

## Using it

Open the page on the phone and add it to the home screen (Safari → Share → Add to Home Screen).
Tap **Check on Google Flights** on a trip to see today's price, add the bags filter and book.

- **Change cities, hours or how far ahead:** edit [`settings.toml`](settings.toml) on GitHub (pencil icon → Commit changes). A new scan starts by itself.
- **Scan now:** Actions tab → *Scan flights* → *Run workflow*.

## How it works

Every morning, GitHub Actions runs [`scanner/scan.py`](scanner/scan.py). It looks up each city one direction and one day at a time on Google Flights (with the [`flights`](https://github.com/punitarani/fli) library: about 7,000 lookups, 15–20 minutes), pairs the cheapest flight out with the cheapest flight back for each trip, and publishes `results.json` with the page to the `gh-pages` branch. GitHub Pages serves it.

Limits to know:

- Google has no official flight-price service. The library reads the normal Google Flights page, so a Google change can break the scan until the library is updated. The page warns when prices are more than 36 hours old.
- Prices with a cabin bag aren't available this way. 🧳 marks airlines whose cheapest fare usually allows only a small under-seat bag.
- The out and back flights are priced as two one-way tickets. Google's round-trip price can differ by a few euros.

Run it on a computer: `uv run python scanner/scan.py` (add `--quick` for a 1-minute test with 3 cities).
