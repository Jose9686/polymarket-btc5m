#!/usr/bin/env python3
"""Six months of Polymarket International BTC 5-minute windows, trade by trade (the owner, 2026-12-02: "get the 6 month of data
Tik by Tik"). PUBLIC endpoints only, no key, never an order.

What exists, measured 2026-12-02:
  * Gamma /events (batched by slug, gzip): conditionId, token ids, the official result (outcomePrices) and Chainlink's
    priceToBeat / finalPrice for every window.
  * data-api /v2/trades?conditionId=: EVERY taker trade of the window (one row per transaction, second timestamps),
    cursor-paged 1,000 at a time, no 10,000 cap (the v1 API that scripts/poly5m_data.py used is retired).
What does NOT exist anywhere public: the order BOOK (best bid / ask at every change) before the desk's own recorder started
on 2026-11-19, and anything for Polymarket US before it listed on 2026-10-22. Trade prints are the finest history there is:
they say what someone actually paid each second, not what was on offer.

    python3 replay/wod_replay/fetch_intl6m.py --start 2026-06-01 --end 2026-11-30 --out ~/data/intl6m -j 8
Writes <out>/index.jsonl (one row per window) and <out>/trades/<day>.jsonl.gz (one row per window: {"s", "t": [[ts,
outcome 0 Up / 1 Down, side B/S, price, size], ...]}). Resumable: finished days are skipped.
"""
import argparse
import concurrent.futures as cf
import datetime as dt
import gzip
import json
import os
import time
import urllib.parse
import urllib.request

GAMMA, DATA = "https://gamma-api.polymarket.com", "https://data-api.polymarket.com"
UA = {"User-Agent": "research-replay/1.0", "Accept-Encoding": "gzip"}


def get(url, tries=8):
    for k in range(tries):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=60) as r:
                raw = r.read()
                if r.headers.get("Content-Encoding") == "gzip":
                    raw = gzip.decompress(raw)
                return json.loads(raw)
        except Exception as e:  # noqa: BLE001 - retry with backoff, then fail loudly
            if k == tries - 1:
                raise
            time.sleep(min(60, (2 ** k) * (3 if "429" in str(e) else 1)))


def starts(day):
    t0 = int(dt.datetime(day.year, day.month, day.day, tzinfo=dt.timezone.utc).timestamp())
    return list(range(t0, t0 + 86400, 300))


def index_day(day):
    rows = []
    ss = starts(day)
    for i in range(0, len(ss), 50):
        q = "".join(f"&slug=btc-updown-5m-{s}" for s in ss[i:i + 50])
        for e in get(f"{GAMMA}/events?limit=50{q}"):
            m = (e.get("markets") or [{}])[0]
            try:
                op = json.loads(m.get("outcomePrices") or "[]")
                tok = json.loads(m.get("clobTokenIds") or "[]")
            except ValueError:
                op, tok = [], []
            md = e.get("eventMetadata") or {}
            win = 0 if op[:1] == ["1"] else 1 if op[1:2] == ["1"] else None
            cfg = m.get("cryptoMarketConfig") or {}
            rows.append({"s": int(e["slug"].rsplit("-", 1)[1]), "c": m.get("conditionId"), "tok": tok, "win": win,
                         "ptb": md.get("priceToBeat"), "final": md.get("finalPrice"), "res": m.get("umaResolutionStatus"),
                         "twap": bool(cfg.get("twapEnabled")), "tick": m.get("orderPriceMinTickSize")})
    return rows


def trades(cond):
    out, cur = [], None
    while True:
        u = f"{DATA}/v2/trades?conditionId={cond}&limit=1000" + (f"&cursor={urllib.parse.quote(cur)}" if cur else "")
        d = get(u)
        for t in d.get("data") or []:
            out.append([int(t["timestamp"]), int(t["outcome_index"]), "B" if t["side"] == "BUY" else "S",
                        float(t["price"]), float(t["size"])])
        p = d.get("pagination") or {}
        if not p.get("has_more"):
            break
        cur = p["next_cursor"]
    out.sort()
    return out


def do_day(day, out, jobs):
    fn = os.path.join(out, "trades", f"{day}.jsonl.gz")
    if os.path.exists(fn):
        return day, "skip", 0
    rows = index_day(day)
    with cf.ThreadPoolExecutor(jobs) as ex:
        tr = list(ex.map(lambda r: trades(r["c"]) if r["c"] else [], rows))
    tmp = fn + ".tmp"
    with gzip.open(tmp, "wt") as fh:
        for r, t in zip(rows, tr):
            fh.write(json.dumps({"s": r["s"], "t": t}) + "\n")
    with open(os.path.join(out, "index.jsonl"), "a") as fh:
        for r, t in zip(rows, tr):
            fh.write(json.dumps(dict(r, n=len(t), day=str(day))) + "\n")
    os.replace(tmp, fn)
    return day, "ok", sum(len(t) for t in tr)


def manifest(out):
    """{file: sha256} for every day file (of its decompressed lines, sorted, so two machines' gzip headers don't matter) and
    every Binance zip (raw bytes). Compare two machines' copies with `--manifest DIR` on each."""
    import hashlib
    res = {}
    for root, _, files in os.walk(out):
        for f in sorted(files):
            p = os.path.join(root, f)
            if f.endswith(".jsonl.gz"):
                with gzip.open(p, "rt") as fh:
                    lines = sorted(fh.read().splitlines())
                res[f] = hashlib.sha256("\n".join(lines).encode()).hexdigest()
            elif f.endswith(".zip"):
                h = hashlib.sha256()
                with open(p, "rb") as fh:
                    for b in iter(lambda: fh.read(1 << 20), b""):
                        h.update(b)
                res[f] = h.hexdigest()
    return res


def main():
    if len(os.sys.argv) == 3 and os.sys.argv[1] == "--manifest":
        print(json.dumps(manifest(os.path.expanduser(os.sys.argv[2])), indent=0, sort_keys=True))
        return
    ap = argparse.ArgumentParser()
    ap.add_argument("--start", required=True); ap.add_argument("--end", required=True)
    ap.add_argument("--out", required=True); ap.add_argument("-j", "--jobs", type=int, default=8)
    a = ap.parse_args()
    out = os.path.expanduser(a.out)
    os.makedirs(os.path.join(out, "trades"), exist_ok=True)
    d, last = dt.date.fromisoformat(a.start), dt.date.fromisoformat(a.end)
    while d <= last:
        t0 = time.time()
        try:
            day, st, n = do_day(d, out, a.jobs)
            print(f"{day} {st} trades {n} ({time.time() - t0:.0f} s)", flush=True)
        except Exception as e:  # noqa: BLE001 - a failed day is named, never filled
            print(f"{d} FAILED {str(e)[:120]}", flush=True)
        d += dt.timedelta(days=1)


if __name__ == "__main__":
    main()
