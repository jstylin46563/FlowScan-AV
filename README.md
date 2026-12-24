# FlowScan (self-hosted) v2

Files
- index.html: the dashboard. Reads data.json.
- fetch_data.py: builds data.json and history.json from end-of-day prices and the next ~6 option expirations.
- symbols.txt: your ticker list. Edit it on GitHub to add or remove names (sections [ETF], [SECTOR], [STOCK]).
- .github/workflows/update-data.yml: runs fetch_data.py every weekday after the close and commits data.json + history.json.
- data.json: a DEMO file so the page works before the first real run. It is overwritten automatically.
- history.json: created by the first real run. One snapshot per trading day (kept 90 days). It powers day-over-day arrows,
  IV / option-volume / skew z-scores against each symbol's own history (after 10 days), and the "history" counter.

Run locally
  pip install yfinance
  python fetch_data.py            # or: python fetch_data.py --demo  (never touches history.json)
  python -m http.server 8000      # then open http://localhost:8000

Notes
- Data comes from Yahoo Finance through the unofficial yfinance library: free, but it can break or throttle, and Yahoo's terms apply.
  A run now makes several requests per symbol. If Yahoo throttles you, set FLOWSCAN_MAX_EXP (default 6) lower, e.g. 3.
- Flow is a call-minus-put dollar-volume proxy, not institutional sweep data. GEX assumes dealers are long calls and short puts.
- Score weights are the author's own and have not been back-tested.
