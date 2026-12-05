#!/usr/bin/env python3
"""poly5m_data.py — the data for Polymarket's 5-minute BTC Up/Down market (the owner, 2026-10-24: "theres a 5 min btc window
betting in polymarket lets figure out a strategy for it with backtest"). PUBLIC endpoints only, no key, never an order.

TWO VENUES, measured 2026-10-24:
  polymarket.com (international, series btc-up-or-down-5m, slug btc-updown-5m-<window start unix>): windows since 2025-12-18,
    trades since ~2026-02. Geo-restricted ("restricted": true): US persons may not trade it. Settles on Chainlink BTC/USD,
    end vs start, until ~2026-08 when it moved to Chainlink's 60-s TWAP stream (cryptoMarketConfig.twapLookbackSeconds 60).
    Taker fee 0.07 x p x (1-p) per share (docs.polymarket.com/trading/fees), tick 0.001 since ~2026-03 (0.01 before).
  polymarket.us (CFTC venue, the owner's account, slug cpc-btc-updown-5m-YYYY-MM-DD-HHMMz = window START): listed from
    2026-10-22 ~17:00Z. Settles on CF Benchmarks BRTI, the 60-s average before each of start and end (Kalshi's own method).
    feeCoefficient 0.0695, tick 0.01. Its /v1/price-history gives both sides' price each minute.

    python3 scripts/poly5m_data.py index  --start 2026-02-01 --end 2026-10-23      # cache/poly5m/index.jsonl (gamma, 100 a call)
    python3 scripts/poly5m_data.py trades --start 2026-02-01 --end 2026-10-23 -j 8 # cache/poly5m/trades/<day>.jsonl.gz
    python3 scripts/poly5m_data.py binance --start 2026-02-01 --end 2026-10-23     # cache/poly5m/btc1s/<day>.npy (1-s closes)
    python3 scripts/poly5m_data.py us                                              # cache/poly5m/us_history.jsonl
    python3 scripts/poly5m_data.py books --minutes 120                             # cache/poly5m/books.jsonl.gz (live depth)

TRADES are compacted per (window, second, outcome) from TAKER trades: a taker BUY at p lifted an ask at p, so the lowest taker
BUY price in a second is a price someone actually paid. Row: [sec, outcome (0 Up / 1 Down), min BUY px, BUY size at <= min+0.01,
all BUY size, max SELL px]. Only seconds 30..330 and rows where some price >= 0.80 are kept (the rule never looks lower).
Bulky: gitignored (cache/poly5m/), rebuilt by this script.
"""
import argparse, concurrent.futures as cf, datetime as dt, gzip, io, json, os, subprocess, sys, time, urllib.request, zipfile

HERE = os.path.dirname(os.path.abspath(__file__)); ROOT = os.path.abspath(os.path.join(HERE, ".."))
OUT = os.path.join(ROOT, "cache", "poly5m")
GAMMA, DATA = "https://gamma-api.polymarket.com", "https://data-api.polymarket.com"
US = "https://gateway.polymarket.us"
UA = {"User-Agent": "Mozilla/5.0 (desk research; poly5m_data.py)"}
STEP = 300


def get(url, tries=5, timeout=30):
    for k in range(tries):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=timeout) as r:
                return json.loads(r.read())
        except Exception as e:  # noqa: BLE001 — retry with backoff, then give up loudly
            if k == tries - 1:
                raise
            time.sleep(1.5 * 2 ** k if "429" in str(e) else 1 + k)


def days(a, b):
    d = dt.date.fromisoformat(a)
    while d <= dt.date.fromisoformat(b):
        yield d
        d += dt.timedelta(days=1)


def day_starts(d):
    t0 = int(dt.datetime(d.year, d.month, d.day, tzinfo=dt.timezone.utc).timestamp())
    return list(range(t0, t0 + 86400, STEP))


# ---------------------------------------------------------------- index
def cmd_index(a):
    os.makedirs(OUT, exist_ok=True)
    path = os.path.join(OUT, "index.jsonl")
    have = set()
    if os.path.exists(path):
        have = {json.loads(l)["s"] for l in open(path)}
    todo = [s for d in days(a.start, a.end) for s in day_starts(d) if s not in have]
    chunks = [todo[i:i + 100] for i in range(0, len(todo), 100)]

    def one(ch):
        q = "".join(f"&slug=btc-updown-5m-{s}" for s in ch)
        rows = []
        for m in get(f"{GAMMA}/markets?limit=200&closed=true{q}"):
            try:
                op = json.loads(m.get("outcomePrices") or "[]"); tok = json.loads(m.get("clobTokenIds") or "[]")
            except ValueError:
                continue
            s = int(m["slug"].rsplit("-", 1)[1])
            win = 0 if op[:1] == ["1"] else 1 if op[1:2] == ["1"] else None
            cfg = m.get("cryptoMarketConfig") or {}
            rows.append({"s": s, "c": m.get("conditionId"), "tok": tok, "win": win, "vol": float(m.get("volume") or 0),
                         "tick": m.get("orderPriceMinTickSize"), "fee": m.get("feeType"),
                         "twap": bool(cfg.get("twapEnabled")), "res": m.get("umaResolutionStatus")})
        return rows

    n = 0
    with open(path, "a") as f, cf.ThreadPoolExecutor(a.jobs) as ex:
        for rows in ex.map(one, chunks):
            for r in rows:
                f.write(json.dumps(r) + "\n"); n += 1
    print(f"index: +{n} windows ({len(todo)} asked) -> {path}")


def load_index():
    out = {}
    for l in open(os.path.join(OUT, "index.jsonl")):
        r = json.loads(l); out[r["s"]] = r
    return out


# ---------------------------------------------------------------- trades
def window_trades(r):
    s, c = r["s"], r["c"]
    cells = {}
    off, pages = 0, 0
    while True:
        page = get(f"{DATA}/trades?market={c}&limit=1000&offset={off}&takerOnly=true")
        pages += 1
        if not isinstance(page, list) or not page:
            break
        for t in page:
            sec = int(t["timestamp"]) - s
            if sec < 30 or sec > 330:
                continue
            o = int(t.get("outcomeIndex", 0)); p = float(t["price"]); z = float(t["size"])
            k = (sec, o)
            cell = cells.setdefault(k, [[], 0.0, None])
            if t["side"] == "BUY":
                cell[0].append((p, z)); cell[1] += z
            else:
                cell[2] = p if cell[2] is None else max(cell[2], p)
        if len(page) < 1000 or min(int(t["timestamp"]) for t in page) - s < 30 or off >= 9000:
            break
        off += 1000
    rows = []
    for (sec, o), (buys, tot, ms) in sorted(cells.items()):
        mb = min(p for p, _ in buys) if buys else None
        near = round(sum(z for p, z in buys if p <= mb + 0.0101), 2) if buys else 0.0
        if max(mb or 0, ms or 0) < 0.80:
            continue
        rows.append([sec, o, mb, near, round(tot, 2), ms])
    return {"s": s, "win": r["win"], "twap": r["twap"], "vol": r["vol"], "pages": pages, "rows": rows}


def cmd_trades(a):
    idx = load_index()
    os.makedirs(os.path.join(OUT, "trades"), exist_ok=True)
    for d in sorted(days(a.start, a.end), reverse=True):     # newest first: the most relevant data lands first
        path = os.path.join(OUT, "trades", f"{d}.jsonl.gz")
        if os.path.exists(path):
            continue
        ws = [idx[s] for s in day_starts(d) if s in idx and idx[s].get("c") and idx[s]["win"] is not None and idx[s]["vol"] > 0]
        if not ws:
            continue
        t0 = time.time()
        with cf.ThreadPoolExecutor(a.jobs) as ex:
            res = list(ex.map(window_trades, ws))
        tmp = path + ".tmp"
        with gzip.open(tmp, "wt") as f:
            for w in res:
                f.write(json.dumps(w, separators=(",", ":")) + "\n")
        os.replace(tmp, path)
        print(f"trades {d}: {len(res)} windows, {sum(w['pages'] for w in res)} pages, {time.time() - t0:.0f}s", flush=True)


# ---------------------------------------------------------------- binance 1-s
def cmd_binance(a):
    import numpy as np
    os.makedirs(os.path.join(OUT, "btc1s"), exist_ok=True)
    for d in days(a.start, a.end):
        path = os.path.join(OUT, "btc1s", f"{d}.npy")
        if os.path.exists(path):
            continue
        url = f"https://data.binance.vision/data/spot/daily/klines/BTCUSDT/1s/BTCUSDT-1s-{d}.zip"
        try:
            raw = urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=120).read()
        except Exception as e:  # noqa: BLE001
            print(f"binance {d}: MISSING ({e})"); continue
        t0 = int(dt.datetime(d.year, d.month, d.day, tzinfo=dt.timezone.utc).timestamp())
        px = np.full(86400, np.nan)
        with zipfile.ZipFile(io.BytesIO(raw)) as z:
            for line in z.open(z.namelist()[0]):
                f = line.split(b",")
                ts = int(f[0]); ts = ts // 1_000_000 if ts > 1e14 else ts // 1000
                i = ts - t0
                if 0 <= i < 86400:
                    px[i] = float(f[4])
        for i in range(1, 86400):             # forward-fill the odd silent second
            if px[i] != px[i]:
                px[i] = px[i - 1]
        np.save(path, px.astype("float64"))
        print(f"binance {d}: {int((~np.isnan(px)).sum())} s")


# ---------------------------------------------------------------- polymarket.us history (since launch 2026-10-22)
def cmd_us(a):
    path = os.path.join(OUT, "us_history.jsonl")
    have = set()
    if os.path.exists(path):
        have = {json.loads(l)["slug"] for l in open(path)}
    now = int(time.time()) // STEP * STEP - STEP
    t = int(dt.datetime(2026, 10, 22, 12, tzinfo=dt.timezone.utc).timestamp())
    with open(path, "a") as f:
        while t < now:
            slug = dt.datetime.fromtimestamp(t, dt.timezone.utc).strftime("cpc-btc-updown-5m-%Y-%m-%d-%H%Mz")
            t += STEP
            if slug in have:
                continue
            try:
                m = get(f"{US}/v1/market/slug/{slug}", tries=2).get("market") or {}
            except Exception:  # noqa: BLE001 — not listed yet / never listed
                continue
            hist = get(f"{US}/v1/price-history?symbol={slug}&fixedInterval=INTERVAL_ALL&fidelity=1").get("history", [])
            st = None
            try:
                st = get(f"{US}/v1/markets/{slug}/settlement", tries=2).get("settlement")
            except Exception:  # noqa: BLE001
                pass
            terms = m.get("assetPriceTerms") or {}
            f.write(json.dumps({"slug": slug, "s": t - STEP, "price_to_beat": (terms.get("priceToBeat") or {}).get("value"),
                                "settle_px": terms.get("settlementPrice"), "outcomes": m.get("outcomePrices"),
                                "settlement": st, "fee": m.get("feeCoefficient"), "tick": m.get("orderPriceMinTickSize"),
                                "hist": [[int(p["timestamp"]), p.get("longPrice"), p.get("shortPrice")] for p in hist]}) + "\n")
            time.sleep(1.1)                 # the gateway's 60 req/min
    print(f"us: -> {path}")


# ---------------------------------------------------------------- live book depth (international CLOB)
def cmd_books(a):
    path = os.path.join(OUT, "books.jsonl.gz")
    end = time.time() + 60 * a.minutes
    tok_cache = {}
    with gzip.open(path, "at") as f:
        while time.time() < end:
            now = int(time.time()); s = now // STEP * STEP
            if s not in tok_cache:
                try:
                    ev = get(f"{GAMMA}/events?slug=btc-updown-5m-{s}")
                    tok_cache[s] = json.loads(ev[0]["markets"][0]["clobTokenIds"])
                except Exception:  # noqa: BLE001
                    time.sleep(2); continue
            for o, tok in enumerate(tok_cache[s]):
                try:
                    b = get(f"https://clob.polymarket.com/book?token_id={tok}", tries=2, timeout=10)
                except Exception:  # noqa: BLE001
                    continue
                asks = sorted(((float(x["price"]), float(x["size"])) for x in b.get("asks", [])))[:15]
                bids = sorted(((float(x["price"]), float(x["size"])) for x in b.get("bids", [])), reverse=True)[:15]
                f.write(json.dumps({"t": now, "s": s, "o": o, "asks": asks, "bids": bids}, separators=(",", ":")) + "\n")
            f.flush()
            time.sleep(max(0.0, a.every - (time.time() - now)))
    print(f"books: -> {path}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["index", "trades", "binance", "us", "books"])
    ap.add_argument("--start", default="2026-02-01"); ap.add_argument("--end", default="2026-10-23")
    ap.add_argument("-j", "--jobs", type=int, default=6)
    ap.add_argument("--minutes", type=float, default=120); ap.add_argument("--every", type=float, default=5)
    a = ap.parse_args()
    {"index": cmd_index, "trades": cmd_trades, "binance": cmd_binance, "us": cmd_us, "books": cmd_books}[a.cmd](a)


if __name__ == "__main__":
    main()
