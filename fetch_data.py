#!/usr/bin/env python3
"""FlowScan data builder (v2). Pulls end-of-day prices and options chains for the
next ~6 expirations, then computes GEX by strike and expiry, gamma flip, call/put walls,
max pain, skew, term-structure IV, price zones, unusual-flow labels and day-over-day
changes. Writes data.json (for index.html) and history.json (daily snapshots).

  python fetch_data.py          # real data (pip install yfinance)
  python fetch_data.py --demo   # synthetic data for testing; never touches history.json
Symbols come from symbols.txt. Set FLOWSCAN_MAX_EXP to fetch fewer expirations.
"""
import csv, datetime as dt, io, json, math, os, random, sys, time
import urllib.parse, urllib.request

SYMFILE, OUT = "symbols.txt", "data.json"
DEMO = "--demo" in sys.argv
HIST = "history.demo.json" if DEMO else "history.json"
RISK_FREE, MAX_DTE, HIST_DAYS, DEEP_ITM = 0.04, 45, 90, 10.0  # DEEP_ITM: % in the money beyond which a contract is left out of "robust" flow
MAX_EXP = int(os.environ.get("FLOWSCAN_MAX_EXP", "6"))
AV_KEY = os.environ.get("ALPHAVANTAGE_API_KEY", "").strip()
AV_URL = os.environ.get("FLOWSCAN_AV_URL", "https://www.alphavantage.co/query")  # overridable for tests
DEFAULTS = ([(s, "etf") for s in "SPY QQQ DIA IWM GLD SLV USO SOXL SOXS".split()] +
            [(s, "sec") for s in "XLK XLF XLE XLV XLY XLP XLI XLU".split()] +
            [(s, "stk") for s in ("AAPL MSFT NVDA AMZN GOOGL META TSLA AMD AVGO NFLX CRM ORCL COST JPM "
                                  "BAC XOM CVX LLY UNH V MA DIS UBER PLTR COIN SHOP SNOW INTC BA").split()])


def read_symbols():
    groups, cur, out = {"ETF": "etf", "SECTOR": "sec", "STOCK": "stk"}, "stk", []
    try:
        for line in open(SYMFILE):
            line = line.split("#")[0].strip()
            if line.startswith("["):
                cur = groups.get(line.strip("[]").upper(), "stk")
            else:
                for s in line.replace(",", " ").split():
                    if s.upper() not in [x for x, _ in out]:
                        out.append((s.upper(), cur))
    except FileNotFoundError:
        pass
    return out or DEFAULTS


def clean(o):
    """Replace NaN/inf with None so the output is always valid JSON."""
    if isinstance(o, float):
        return None if math.isnan(o) or math.isinf(o) else o
    if isinstance(o, dict):
        return {k: clean(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [clean(v) for v in o]
    return o


def num(x):
    try:
        x = float(x)
        return 0.0 if math.isnan(x) or math.isinf(x) else x
    except (TypeError, ValueError):
        return 0.0


def bs_gamma(S, K, T, iv, r=RISK_FREE):
    if S <= 0 or K <= 0 or T <= 0 or iv <= 0:
        return 0.0
    d1 = (math.log(S / K) + (r + 0.5 * iv * iv) * T) / (iv * math.sqrt(T))
    return math.exp(-0.5 * d1 * d1) / math.sqrt(2 * math.pi) / (S * iv * math.sqrt(T))


def net_gex_at(cons, sp):
    """Net dealer GEX ($M per 1%) if spot were sp. cons: (strike, +1 call/-1 put, T, iv, oi)."""
    return sum(sg * bs_gamma(sp, k, T, iv) * oi * 100 * sp * sp * 0.01 / 1e6 for k, sg, T, iv, oi in cons)


def find_flip(cons, S):
    """Spot level (within +/-10%) where net GEX crosses zero, nearest to S; None if none."""
    if not cons:
        return None
    grid = [S * (0.90 + 0.005 * i) for i in range(41)]
    vals = [net_gex_at(cons, x) for x in grid]
    best = None
    for i in range(40):
        a, b = vals[i], vals[i + 1]
        if a == 0 or a * b < 0:
            x = grid[i] if a == 0 else grid[i] + (grid[i + 1] - grid[i]) * abs(a) / (abs(a) + abs(b))
            if best is None or abs(x - S) < abs(best - S):
                best = x
    return best


def weekly(hi, lo, cl):
    H, L, C, i = [], [], [], len(cl)
    while i > 0:
        j = max(0, i - 5)
        H.append(max(hi[j:i])); L.append(min(lo[j:i])); C.append(cl[i - 1]); i = j
    return H[::-1], L[::-1], C[::-1]


def zones(hi, lo, cl, k, look, atrn=14):
    """Nearest swing-high supply and swing-low demand zones, each about half an ATR deep."""
    n = len(cl)
    if n < 2 * k + 3:
        return {"sup": None, "dem": None}
    tr = [max(hi[i] - lo[i], abs(hi[i] - cl[i - 1]), abs(lo[i] - cl[i - 1])) for i in range(max(1, n - atrn), n)]
    atr, price = sum(tr) / len(tr), cl[-1]
    rng = range(max(k, n - look), n - k)
    ph = [hi[i] for i in rng if hi[i] == max(hi[i - k:i + k + 1]) and hi[i] > price]
    pl = [lo[i] for i in rng if lo[i] == min(lo[i - k:i + k + 1]) and lo[i] < price]
    return {"sup": [round(min(ph) - 0.5 * atr, 2), round(min(ph), 2)] if ph else None,
            "dem": [round(max(pl), 2), round(max(pl) + 0.5 * atr, 2)] if pl else None}


def compute_symbol(sym, grp, asof, px, chains, earn=None):
    """px: dict c,h,l,v daily lists. chains: [(expiry_iso, rows)]; rows: type,strike,oi,vol,iv,mark."""
    cl, hi, lo, vol = px["c"], px["h"], px["l"], px["v"]
    S, prev, ad = cl[-1], cl[-2], dt.date.fromisoformat(asof)
    by, cons, heat, ivs, fx = {}, [], {}, [], []
    flowr, cand, ltds = 0.0, [], []
    flow = tv = coi = poi = cvol = pvol = 0.0
    for ex, rows in chains:
        dte = (dt.date.fromisoformat(ex) - ad).days
        T, hk = max(dte, 1) / 365.0, {}
        fe = {"net": 0.0, "gross": 0.0, "fb": 0.0, "top": None, "netr": 0.0}
        for o in rows:
            k, call = o["strike"], o["type"] == "call"
            iv = o["iv"] if o["iv"] >= 0.02 else 0.0
            g = bs_gamma(S, k, T, iv) * o["oi"] * 100 * S * S * 0.01 / 1e6 if iv else 0.0
            usd, sg = o["vol"] * o["mark"] * 100 / 1e6, (1 if call else -1)
            fe["net"] += sg * usd; fe["gross"] += usd
            itm = ((S - k) if call else (k - S)) / S * 100  # % in the money (negative = out of the money)
            if itm <= DEEP_ITM:
                fe["netr"] += sg * usd; flowr += sg * usd
            if usd > 0:
                cand.append((usd, ex, k, call, o, itm))
            if o.get("ltd") and o["vol"] > 0:
                ltds.append(o["ltd"])
            if o.get("fb"):
                fe["fb"] += usd
            if usd > 0 and (fe["top"] is None or usd > fe["top"]["usd"]):
                fe["top"] = {"k": k, "t": "C" if call else "P", "usd": usd, "vol": int(o["vol"])}
            b = by.setdefault(k, {"g": 0.0, "c": 0.0, "p": 0.0, "co": 0.0, "po": 0.0})
            b["g"] += sg * g; hk[k] = hk.get(k, 0.0) + sg * g
            if call:
                b["c"] += g; b["co"] += o["oi"]; coi += o["oi"]; cvol += o["vol"]
            else:
                b["p"] += g; b["po"] += o["oi"]; poi += o["oi"]; pvol += o["vol"]
            flow += sg * usd; tv += usd
            if iv and o["oi"] > 0:
                cons.append((k, sg, T, iv, o["oi"]))
        heat[ex] = hk
        if fe["top"]:
            fe["top"]["usd"] = round(fe["top"]["usd"], 3)
        fx.append({"exp": ex, "dte": dte, "net": round(fe["net"], 3), "netr": round(fe["netr"], 3), "gross": round(fe["gross"], 3),
                   "fb": round(fe["fb"] / fe["gross"], 3) if fe["gross"] > 0 else 0.0, "top": fe["top"]})
        if rows:
            k0 = min((o["strike"] for o in rows), key=lambda k: abs(k - S))
            v = [o["iv"] for o in rows if o["strike"] == k0 and o["iv"] >= 0.02]
            if v:
                ivs.append({"exp": ex, "dte": dte, "iv": round(sum(v) / len(v), 4)})
    ks = sorted(by)
    if not ks or not ivs:
        return None
    i0 = min(range(len(ks)), key=lambda i: abs(ks[i] - S))
    lo13 = max(0, min(i0 - 6, len(ks) - 13)); sel = ks[lo13:lo13 + 13]
    up, dn = [k for k in ks if k > S], [k for k in ks if k < S]
    cw = max(up, key=lambda k: by[k]["c"]) if up else S
    pw = max(dn, key=lambda k: by[k]["p"]) if dn else S
    tc, tp = sum(b["c"] for b in by.values()), sum(b["p"] for b in by.values())
    mp = min(ks, key=lambda K: sum(max(0, K - k) * by[k]["co"] + max(0, k - K) * by[k]["po"] for k in ks))
    m30 = min(ivs, key=lambda e: abs(e["dte"] - 30))
    exp30 = m30["exp"]; rows30 = dict(chains)[exp30]
    def near(typ, target):
        c = [o for o in rows30 if o["type"] == typ and o["iv"] >= 0.02]
        return min(c, key=lambda o: abs(o["strike"] - target))["iv"] if c else None
    pi_, ci_ = near("put", 0.95 * S), near("call", 1.05 * S)
    flip = find_flip(cons, S)
    chg = (S / prev - 1) * 100
    vv = vol[-21:-1]
    rvol = vol[-1] / (sum(vv) / len(vv)) if len(vv) >= 10 and sum(vv) > 0 else 1.0
    exps = [e for e, _ in chains]
    wh, wl_, wc = weekly(hi, lo, cl)
    return {
        "s": sym, "g": grp, "p": round(S, 2), "chg": round(chg, 3), "trend": round(max(-1.0, min(1.0, chg / 2)), 3),
        "flow": round(flow, 3), "tv": round(tv, 3), "flowr": round(flowr, 3), "odate": max(ltds) if ltds else None,
        "tc": [{"x": x, "k": k, "t": "C" if c else "P", "v": int(o["vol"]), "oi": int(o["oi"]), "b": round(o.get("bid", 0.0), 2),
                "a": round(o.get("ask", 0.0), 2), "m": round(o["mark"], 2), "fb": bool(o.get("fb")), "usd": round(u, 3), "itm": round(i, 1)}
               for u, x, k, c, o, i in sorted(cand, key=lambda t: -t[0])[:10]], "gex": round(sum(b["g"] for b in by.values()), 2),
        "flip": round(flip, 2) if flip else None, "fd": round((flip / S - 1) * 100, 2) if flip else None,
        "cw": cw, "pw": pw, "ags": max(ks, key=lambda k: by[k]["c"] + by[k]["p"]),
        "tilt": round(tc / tp, 2) if tp > 0 else None, "mp": mp,
        "pcoi": round(poi / coi, 2) if coi > 0 else None, "pcv": round(pvol / cvol, 2) if cvol > 0 else None,
        "skew": round((pi_ - ci_) * 100, 2) if pi_ and ci_ else None,
        "aiv": m30["iv"], "ivs": ivs, "exps": exps, "dtes": [(dt.date.fromisoformat(e) - ad).days for e in exps], "fx": fx,
        "strikes": [{"k": k, "g": round(by[k]["g"], 3)} for k in sel],
        "heat": [[round(heat[e].get(k, 0.0), 2) for e in exps] for k in sel],
        "zones": {"day": zones(hi, lo, cl, 2, 30), "wk": zones(wh, wl_, wc, 2, 52), "q90": zones(hi, lo, cl, 3, 90)},
        "px": [round(c, 2) for c in cl[-252:]], "pxd": (px.get("d") or [])[-252:], "rvol": round(rvol, 2), "earn": earn,
    }


def zscore(cur, vals):
    if len(vals) < 10:
        return None
    m = sum(vals) / len(vals); sd = math.sqrt(sum((v - m) ** 2 for v in vals) / len(vals))
    return (cur - m) / sd if sd > 0 else None


def finalize(items, hist, asof):
    dates = sorted(d for d in hist if d < asof)
    prev = hist[dates[-1]] if dates else {}
    L = [d for d in items if d["aiv"] > 0]; n = len(L) or 1
    m = sum(d["aiv"] for d in L) / n
    sd = math.sqrt(sum((d["aiv"] - m) ** 2 for d in L) / n) or 1.0
    mf = max([abs(d["flow"]) for d in items] + [1e-9])
    sgn = lambda a, b: None if a is None or b is None else (a > b) - (a < b)
    for d in items:
        past = [hist[x][d["s"]] for x in dates if d["s"] in hist[x]]
        zi = zscore(d["aiv"], [p["aiv"] for p in past if p.get("aiv")])
        if zi is not None:
            d["iv"], d["ivsrc"] = round(zi, 2), "own %dd" % len(past)
        else:
            d["iv"], d["ivsrc"] = round((d["aiv"] - m) / sd, 2), "list"
        tvz = zscore(d["tv"], [p["tv"] for p in past if p.get("tv") is not None])
        d["tvz"] = round(tvz, 2) if tvz is not None else None
        d["skewz"] = None
        if d["skew"] is not None:
            z = zscore(d["skew"], [p["skew"] for p in past if p.get("skew") is not None])
            d["skewz"] = round(z, 2) if z is not None else None
        bias = d["flow"] / d["tv"] if d["tv"] > 0 else 0.0
        unusual = tvz >= 1.5 if tvz is not None else d["rvol"] >= 1.5
        d["surge"] = "CALL SURGE" if unusual and bias >= 0.15 else "PUT SURGE" if unusual and bias <= -0.15 else ""
        p = prev.get(d["s"], {})
        d["cwd"], d["pwd"], d["fdd"] = sgn(d["cw"], p.get("cw")), sgn(d["pw"], p.get("pw")), sgn(d["flip"], p.get("flip"))
        d["gexd"] = round(d["gex"] - p["gex"], 2) if "gex" in p else None
        c = {"trend": d["trend"] * 18, "flow": d["flow"] / mf * 15, "move": d["chg"] * 3,
             "gamma": 4 if d["gex"] > 0 else -4, "iv": -abs(d["iv"]) * 2}
        d["comp"] = {k: round(v, 1) for k, v in c.items()}
        d["score"] = int(max(1, min(99, round(50 + sum(c.values())))))
    return items


def snapshot(items):
    return {d["s"]: {k: d[k] for k in ("aiv", "flow", "tv", "gex", "flip", "cw", "pw", "skew")} for d in items}


# ---------------- data sources ----------------
def demo_px(rnd, n=260):
    p = rnd.uniform(30, 700); c, h, l, v = [], [], [], []
    for _ in range(n):
        p *= 1 + rnd.gauss(0.0003, 0.015); c.append(p)
        h.append(p * (1 + abs(rnd.gauss(0, .007)))); l.append(p * (1 - abs(rnd.gauss(0, .007))))
        v.append(rnd.uniform(1e6, 5e6))
    end = dt.date.today()
    return {"c": c, "h": h, "l": l, "v": v, "d": [(end - dt.timedelta(days=n - 1 - i)).isoformat() for i in range(n)]}


def demo_chains(rnd, S, asof):
    step = 10 if S > 300 else 5 if S > 100 else 2.5 if S > 20 else 0.5
    atm, out = round(S / step) * step, []
    for off in (3, 7, 14, 21, 35):
        ex, rows = (dt.date.fromisoformat(asof) + dt.timedelta(days=off)).isoformat(), []
        for i in range(-12, 13):
            k = atm + i * step
            if k <= 0:
                continue
            w = math.exp(-i * i / 40)
            for typ in ("call", "put"):
                m = max(0.05, rnd.uniform(0.2, 8) * w); fbk = rnd.random() < .15
                rows.append({"type": typ, "strike": k, "oi": rnd.randint(50, 20000) * w, "vol": rnd.randint(0, 4000) * w,
                             "iv": rnd.uniform(0.2, 0.6), "mark": m, "fb": fbk, "bid": 0.0 if fbk else m * 0.95,
                             "ask": 0.0 if fbk else m * 1.05, "ltd": asof})
        out.append((ex, rows))
    return out


def demo_all(syms):
    today, hist, base = dt.date.today(), {}, {}
    rnd = random.Random(11)
    for s, _ in syms:
        base[s] = demo_px(random.Random(s))
    for back in range(14, -1, -1):
        asof = (today - dt.timedelta(days=back)).isoformat(); items = []
        for s, g in syms:
            b = base[s]; px = {k: v[:len(v) - back] for k, v in b.items()}
            earn = (today + dt.timedelta(days=rnd.randint(3, 30))).isoformat() if g == "stk" and rnd.random() < .25 else None
            d = compute_symbol(s, g, asof, px, demo_chains(rnd, px["c"][-1], asof), earn)
            if d: items.append(d)
        if back: hist[asof] = snapshot(items)
    return items, asof, hist


def choose_expiries(exps, asof, n):
    """Last expiry of each calendar week inside the window (handles holiday Thursdays), plus the nearest one."""
    ds = sorted(dt.date.fromisoformat(e) for e in exps if 1 <= (dt.date.fromisoformat(e) - asof).days <= MAX_DTE)
    if not ds:
        ds = sorted(dt.date.fromisoformat(e) for e in exps if (dt.date.fromisoformat(e) - asof).days >= 14)[:1]
    weeks = {}
    for e in ds:
        weeks[e.isocalendar()[:2]] = e
    picked = sorted(weeks.values())[:n]
    if ds and ds[0] not in picked:
        picked = [ds[0]] + picked[:n - 1]
    return [e.isoformat() for e in sorted(set(picked))]


def with_retry(fn, tries=3, base=4):
    for i in range(tries):
        try:
            return fn()
        except Exception:
            if i == tries - 1:
                raise
            time.sleep(base * 2 ** i)


def av_get(params, text=False, tries=int(os.environ.get("FLOWSCAN_AV_TRIES", "4"))):
    """One Alpha Vantage REST call with retries. Raises with Alpha Vantage's own message on failure."""
    url = AV_URL + "?" + urllib.parse.urlencode(dict(params, apikey=AV_KEY))
    last = None
    for i in range(tries):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "flowscan"}), timeout=180) as r:
                body = r.read().decode("utf-8")
            if text and not body.lstrip().startswith("{"):
                return body
            j = json.loads(body)
            msg = j.get("Note") or j.get("Information") or j.get("Error Message")
            if msg:
                raise RuntimeError(str(msg)[:200])
            return j
        except Exception as e:
            last = e
            time.sleep(float(os.environ.get("FLOWSCAN_AV_PAUSE", "3")) * 2 ** i)
    raise RuntimeError("Alpha Vantage request failed: %s" % last)


def fetch_av(syms):
    """End-of-day prices, earnings dates and full option chains from Alpha Vantage (premium key required)."""
    earn = {}
    try:
        for r in csv.DictReader(io.StringIO(av_get({"function": "EARNINGS_CALENDAR", "horizon": "3month"}, text=True))):
            if r["symbol"] not in earn or r["reportDate"] < earn[r["symbol"]]:
                earn[r["symbol"]] = r["reportDate"]
    except Exception as e:
        print("note: earnings calendar unavailable (%s)" % e, file=sys.stderr)
    out, asof_max = [], ""
    for sym, grp in syms:
        try:
            ts = av_get({"function": "TIME_SERIES_DAILY", "symbol": sym, "outputsize": "full"})["Time Series (Daily)"]
            days = sorted(ts)[-260:]
            if len(days) < 30:
                raise ValueError("short price history")
            px = {"c": [float(ts[d]["4. close"]) for d in days], "h": [float(ts[d]["2. high"]) for d in days],
                  "l": [float(ts[d]["3. low"]) for d in days], "v": [float(ts[d]["5. volume"]) for d in days], "d": days}
            asof = days[-1]; ad = dt.date.fromisoformat(asof)
            data = av_get({"function": "HISTORICAL_OPTIONS", "symbol": sym}).get("data") or []
            by = {}
            for o in data:
                by.setdefault(o["expiration"], []).append(o)
            chains = []
            for e in choose_expiries(list(by), ad, MAX_EXP):
                rows = []
                for o in by[e]:
                    bid, ask, last = num(o.get("bid")), num(o.get("ask")), num(o.get("last"))
                    mark = num(o.get("mark")) or ((bid + ask) / 2 if bid > 0 and ask > 0 else last)
                    rows.append({"type": o["type"].lower(), "strike": num(o["strike"]), "oi": num(o.get("open_interest")),
                                 "vol": num(o.get("volume")), "iv": num(o.get("implied_volatility")), "mark": mark,
                                 "fb": not (bid > 0 and ask > 0), "bid": bid, "ask": ask, "ltd": o.get("date")})
                chains.append((e, rows))
            if not chains:
                raise ValueError("no option expirations in the window")
            fut = earn.get(sym)
            d = compute_symbol(sym, grp, asof, px, chains, fut if fut and fut >= asof else None)
            if d:
                out.append(d); asof_max = max(asof_max, asof); print(f"ok   {sym:5s} {len(chains)} expiries (Alpha Vantage)")
        except Exception as e:
            print(f"skip {sym:5s} {type(e).__name__}: {e}", file=sys.stderr)
        time.sleep(0.3)
    return out, asof_max


def fetch_all(syms):
    import yfinance as yf
    out, asof_max, fails, cooled = [], "", 0, False
    for sym, grp in syms:
        try:
            t = yf.Ticker(sym)
            h = with_retry(lambda: t.history(period="1y")).dropna(subset=["Close", "High", "Low"])
            if len(h) < 30:
                raise ValueError("short price history")
            px = {"c": h["Close"].tolist(), "h": h["High"].tolist(), "l": h["Low"].tolist(), "v": h["Volume"].fillna(0).tolist(),
                  "d": [t.date().isoformat() for t in h.index]}
            asof = h.index[-1].date().isoformat(); ad = dt.date.fromisoformat(asof)
            ex = choose_expiries(list(t.options), ad, MAX_EXP)
            chains = []
            for e in ex:
                ch = with_retry(lambda e=e: t.option_chain(e)); rows = []
                for df, typ in ((ch.calls, "call"), (ch.puts, "put")):
                    for r in df.itertuples():
                        bid, ask = num(r.bid), num(r.ask)
                    try:
                        ltd = r.lastTradeDate.date().isoformat()
                    except Exception:
                        ltd = None
                        rows.append({"type": typ, "strike": float(r.strike), "oi": num(r.openInterest), "vol": num(r.volume),
                                     "iv": num(r.impliedVolatility), "mark": (bid + ask) / 2 if bid > 0 and ask > 0 else num(r.lastPrice),
                                     "fb": not (bid > 0 and ask > 0), "bid": bid, "ask": ask, "ltd": ltd})
                chains.append((e, rows)); time.sleep(0.4)
            earn = None
            try:
                ed = t.calendar.get("Earnings Date") or []
                fut = sorted(x for x in ed if x >= ad)
                earn = fut[0].isoformat() if fut else None
            except Exception:
                pass
            d = compute_symbol(sym, grp, asof, px, chains, earn)
            if d:
                out.append(d); asof_max = max(asof_max, asof); print(f"ok   {sym:5s} {len(chains)} expiries")
                fails = 0
        except Exception as e:
            print(f"skip {sym:5s} {type(e).__name__}: {e}", file=sys.stderr)
            fails += 1
            if fails >= 6 and not cooled:
                print("many consecutive failures; pausing 60s in case Yahoo is throttling", file=sys.stderr); time.sleep(60); cooled = True
            if fails >= 12:
                print("giving up: Yahoo is probably blocking this IP address (try again later or use Alpha Vantage)", file=sys.stderr); break
        time.sleep(0.6)
    return out, asof_max


def main():
    syms = read_symbols()
    try:
        hist = json.load(open(HIST))
    except (FileNotFoundError, ValueError):
        hist = {}
    if DEMO:
        items, asof, hist = demo_all(syms)
    else:
        items, asof = [], ""
        if AV_KEY:
            print("source: Alpha Vantage")
            items, asof = fetch_av(syms)
            if not items:
                print("Alpha Vantage returned nothing; falling back to Yahoo Finance", file=sys.stderr)
        if not items:
            print("source: Yahoo Finance")
            items, asof = fetch_all(syms)
    if not items:
        sys.exit("No symbols loaded; leaving the existing data.json untouched.")
    finalize(items, hist, asof)
    hist[asof] = snapshot(items)
    for old in sorted(hist)[:-HIST_DAYS]:
        del hist[old]
    json.dump(clean(hist), open(HIST, "w"), separators=(",", ":"), allow_nan=False)
    payload = {"generated": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M UTC"), "asof": asof, "demo": DEMO,
               "hist_days": len(hist), "symbols": items}
    json.dump(clean(payload), open(OUT, "w"), separators=(",", ":"), allow_nan=False)
    print(f"wrote {OUT}: {len(items)} of {len(syms)} symbols, {len(hist)} history days")


if __name__ == "__main__":
    main()
