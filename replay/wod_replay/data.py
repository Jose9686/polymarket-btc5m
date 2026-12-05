"""Historical data for the Window of Doom (WOD) replay: loaders, venue separation and a coverage audit.

RESEARCH ONLY. Reads files, never a network, never a key, never an order path.

Every dataset is tagged with its VENUE and kept apart. Polymarket International (polymarket.com CLOB, settles on Chainlink,
resolved by Gamma) and Polymarket US (polymarket.us, settles on a 60-s average, its own `settlement` field) are different
markets with different books, fees and settlement rules; nothing here mixes their quotes or their outcomes.

| dataset id            | venue | resolution                    | source                                                        |
|-----------------------|-------|-------------------------------|---------------------------------------------------------------|
| intl_ticks            | intl  | every top-of-book change (ms) | git branch `poly5m-ticks` (paper/poly5m_ticks.py --export)  |
| us_quotes_2s          | us    | ~2 s, from second 30          | research/btc5m_data/poly_us_quotes_*.jsonl.gz                 |
| us_minute             | us    | 60 s (CLOB price history)     | branch diag/btc5m-data-20261030 btc5m_data/poly_us_history    |
| intl_minute           | intl  | 60 s (CLOB price history)     | research/btc5m_data/btc5m_odds.csv.gz                         |
| btc_1m                | -     | 60 s Coinbase candles         | research/btc5m_data/btc_1m_*.csv.gz                           |

Nothing is interpolated or filled. A window without an official venue outcome is kept in the audit and excluded from
P&L. A step without a quote younger than STALE_MS has no executable price, and the replay does not trade on it.
"""
from __future__ import annotations

import bisect
import csv
import glob
import gzip
import hashlib
import io
import json
import os
from collections import defaultdict

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.abspath(os.path.join(HERE, "..", ".."))
REPO_DATA = os.path.join(REPO, "research", "btc5m_data")
SEC = 300
STALE_MS = 5000          # a BTC tick (or a 2-s US quote) older than this is not a live price (the live loop's 5 s rule)
STALE_QUOTE_MS = 30000   # the thin tick export writes a row only when the top of book CHANGES: an unchanged book is
                         # still the book. At 20-80c the p99.9 gap between changes is 6.7 s (measured on 733,623 gaps),
                         # so a quote is carried at most 30 s; longer silences (a dropped socket, a dead 99c book) are
                         # missing data and the replay does not trade on them.


def quote_stale_ms(resolution):
    return STALE_QUOTE_MS if resolution == "event" else STALE_MS
STRIKE_MAX_MS = 5000     # the Chainlink print that sets an international strike must land within 5 s of the open

VENUE = {"intl_ticks": "intl", "intl_minute": "intl", "us_quotes_2s": "us", "us_minute": "us"}
SETTLEMENT = {
    "intl": "Polymarket International: Gamma resolution of btc-updown-5m-<start> (Chainlink BTC/USD end vs start)",
    "us": "Polymarket US: the market's own `settlement` field (60-s average of the reference price vs price to beat)",
    "kalshi": "Kalshi KXBTC15M: the market's own `result` (yes = Up) from the settled-markets file",
}
FEE = {"us": 0.085, "intl": 0.07, "kalshi": 0.07}   # taker fee coefficient x q x p x (1-p): US matched every real fill (mgauto.REAL_FEE,
FEE_SRC = {"us": "measured on Polymarket US fills 2026-11-22 (mgauto.REAL_FEE)",          # 2026-11-22); intl from lab.py
           "intl": "assumed 0.07 x p x (1-p), the lab's international convention (research/btc5m_lab/lab.py FEE)",
           "kalshi": "Kalshi taker 0.07 x C x P x (1-P) rounded up to the cent per order (scripts/kalshi_trade.py)"}
FEE_ROUND_CENT = {"kalshi": True}


def sha256_file(path, chunk=1 << 20):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            b = f.read(chunk)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def dataset_version(paths):
    """ds-wod-<12 hex>: hash of every input's relative name, size and sha256 (the same recipe as btc5m_lab)."""
    inputs = []
    for p in sorted(set(paths)):
        rel = os.path.relpath(p, REPO) if p.startswith(REPO) else os.path.basename(p)
        inputs.append({"path": rel, "bytes": os.path.getsize(p), "sha256": sha256_file(p)})
    v = "ds-wod-" + hashlib.sha256(json.dumps(inputs, sort_keys=True).encode()).hexdigest()[:12]
    return v, inputs


# ============================================================ windows (one normalized shape for every dataset)
class Window:
    """One 5-minute window on ONE venue. Times are unix ms. quotes are the Up token's best bid/ask as the recorder saw
    them (receipt time); Down = 1 - Up (both venues: a Down order matches the complementary Up book)."""
    __slots__ = ("venue", "dataset", "start", "winner", "settle_src", "strike", "strike_ms", "strike_src", "q_ms", "bid",
                 "ask", "trades", "resolution", "meta")

    def __init__(self, venue, dataset, start, winner, strike, strike_ms, strike_src, q_ms, bid, ask, resolution,
                 trades=None, settle_src=None, meta=None):
        self.venue, self.dataset, self.start = venue, dataset, int(start)
        self.winner = winner            # "Up" / "Down" / None (no official outcome: excluded from P&L)
        self.settle_src = settle_src or SETTLEMENT[venue]
        self.strike, self.strike_ms, self.strike_src = strike, strike_ms, strike_src
        self.q_ms, self.bid, self.ask = q_ms, bid, ask
        self.trades = trades or []      # [(ms, token 'U'/'D', taker side, price, size)]
        self.resolution = resolution
        self.meta = meta or {}

    @property
    def id(self):
        return f"{self.venue}-{self.start}"

    def size_at(self, ms, which):
        """Displayed size at the best bid or ask of the newest quote at or before ms (Kalshi only), or None."""
        arr = self.meta.get("bid_size" if which == "bid" else "ask_size")
        if not arr:
            return None
        i = bisect.bisect_right(self.q_ms, ms) - 1
        return arr[i] if i >= 0 else None

    def book_at(self, ms):
        """(bid, ask, age_ms) of the newest quote received at or before ms, or (None, None, None)."""
        i = bisect.bisect_right(self.q_ms, ms) - 1
        if i < 0:
            return None, None, None
        return self.bid[i], self.ask[i], ms - self.q_ms[i]


class Btc:
    """BTC price ticks (unix ms, price) for one source, with 1-minute candles [minute_start_s, low, high, open, close]
    built from the same ticks (the live loop reads Coinbase 1-minute candles)."""

    def __init__(self, ms, px, candles=None, source=""):
        o = np.argsort(np.asarray(ms, dtype=np.int64), kind="stable")
        self.ms = np.asarray(ms, dtype=np.int64)[o]
        self.px = np.asarray(px, dtype=np.float64)[o]
        self.source = source
        self.candles = candles if candles is not None else self._candles()
        self.c_t = [c[0] for c in self.candles]

    def _candles(self):
        out, cur = [], None
        for ms, p in zip(self.ms.tolist(), self.px.tolist()):
            m = ms // 60000 * 60
            if cur is None or cur[0] != m:
                if cur:
                    out.append(cur)
                cur = [m, p, p, p, p]
            else:
                cur[1] = min(cur[1], p); cur[2] = max(cur[2], p); cur[4] = p
        if cur:
            out.append(cur)
        return out

    def at(self, ms):
        """(tick_ms, price) of the newest tick at or before ms, or None."""
        i = int(np.searchsorted(self.ms, ms, side="right")) - 1
        return (int(self.ms[i]), float(self.px[i])) if i >= 0 else None

    def window_ticks(self, a_ms, b_ms):
        i, j = np.searchsorted(self.ms, a_ms, side="left"), np.searchsorted(self.ms, b_ms, side="right")
        return list(zip(self.ms[i:j].tolist(), self.px[i:j].tolist()))

    def candles_between(self, a_s, b_s):
        i, j = bisect.bisect_left(self.c_t, a_s), bisect.bisect_right(self.c_t, b_s)
        return self.candles[i:j]


# ============================================================ loaders
def load_intl_ticks(root):
    """The `poly5m-ticks` thin timeline: data/<date>/<HH>.jsonl.gz. -> (windows, Btc coinbase, chainlink list, info)."""
    files = sorted(glob.glob(os.path.join(root, "data", "*", "*.jsonl.gz")))
    q = defaultdict(list); tr = defaultdict(list); winner = {}; listed = set()
    cb_ms, cb_px, cl = [], [], []
    bad = 0
    for f in files:
        with gzip.open(f, "rt") as fh:
            for line in fh:
                try:
                    r = json.loads(line)
                except ValueError:
                    bad += 1
                    continue
                k = r[1]
                if k == "q":
                    if r[3] == "U" and r[4] is not None and r[5] is not None:
                        q[r[2]].append((r[0], float(r[4]), float(r[5])))
                elif k == "cb":
                    cb_ms.append(r[0]); cb_px.append(float(r[2]))
                elif k == "t":
                    tr[r[2]].append((r[0], r[3], r[4], float(r[5]), float(r[6])))
                elif k == "cl":
                    cl.append((int(r[3]) if r[3] is not None else r[0], r[0], float(r[2])))   # (src_ms, recv_ms, px)
                elif k == "w":
                    listed.add(r[3])
                    if r[5] is not None:
                        winner[r[3]] = "Up" if int(r[5]) == 1 else "Down"
    cl.sort()
    cl_src = [c[0] for c in cl]
    btc = Btc(cb_ms, cb_px, source="Coinbase BTC-USD ticker (recorder receipt time)")
    wins = []
    for start in sorted(set(q) | listed):
        rows = sorted(q.get(start, []))
        s_ms = start * 1000
        rows = [r for r in rows if s_ms - 60000 <= r[0] <= s_ms + SEC * 1000]
        i = bisect.bisect_left(cl_src, s_ms)
        strike = strike_ms = None; src = "none"
        if i < len(cl) and cl[i][0] - s_ms <= STRIKE_MAX_MS:
            strike, strike_ms, src = cl[i][2], max(cl[i][1], s_ms), "chainlink"
        else:                          # Chainlink silent: Coinbase at the open as a PROXY strike (approximation tier)
            j = int(np.searchsorted(btc.ms, s_ms, side="right")) - 1
            if j >= 0 and s_ms - btc.ms[j] <= STALE_MS:
                strike, strike_ms, src = float(btc.px[j]), s_ms, "coinbase_proxy"
        wins.append(Window("intl", "intl_ticks", start, winner.get(start), strike, strike_ms, src,
                           [r[0] for r in rows], [r[1] for r in rows], [r[2] for r in rows], "event",
                           trades=sorted(tr.get(start, []))))
    info = {"files": files, "bad_lines": bad, "chainlink_rows": len(cl), "coinbase_rows": len(cb_ms),
            "chainlink_gaps_s": _gaps([c[1] for c in cl], 60000), "coinbase_gaps_s": _gaps(cb_ms, 60000)}
    return wins, btc, cl, info


def _gaps(ms, thr):
    """[(from_utc_s, seconds)] for every silence longer than thr ms in a sorted list of receipt times."""
    ms = sorted(ms)
    return [(ms[i - 1] // 1000, round((ms[i] - ms[i - 1]) / 1000)) for i in range(1, len(ms)) if ms[i] - ms[i - 1] > thr]


def load_us_quotes(paths):
    """polymarket.us best bid/ask every ~2 s from second 30 (scripts/poly5m_paper.py). No outcome is in these files."""
    by = defaultdict(list); btc = []; ptb = {}
    for p in paths:
        with gzip.open(p, "rt") as fh:
            for line in fh:
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                if r.get("bid") is None or r.get("ask") is None:
                    continue
                by[r["s"]].append((int(r["t"]) * 1000, float(r["bid"]), float(r["ask"])))
                if r.get("btc"):
                    btc.append((int(r["t"]) * 1000, float(r["btc"])))
                if r.get("ptb") not in (None, ""):
                    ptb[r["s"]] = float(r["ptb"])
    wins = []
    for s in sorted(by):
        rows = sorted(set(by[s]))
        wins.append(Window("us", "us_quotes_2s", s, None, ptb.get(s), s * 1000 if s in ptb else None,
                           "price_to_beat" if s in ptb else "none", [r[0] for r in rows], [r[1] for r in rows],
                           [r[2] for r in rows], "2s"))
    return wins, btc


def load_us_minute(path):
    """polymarket.us minute price history with the market's own settlement (branch diag/btc5m-data-20261030)."""
    wins = []
    with gzip.open(path, "rt") as fh:
        for line in fh:
            try:
                r = json.loads(line)
            except ValueError:
                continue
            st = r.get("settlement")
            winner = None if st is None else ("Up" if int(st) == 1 else "Down")
            # hist rows are [t, Up price, Down price] per minute (the Up column ends at the settlement value). Read as
            # Up ask = Up price and Up bid = 1 - Down price; their semantics (last trade vs ask) are not documented, so
            # this dataset is an APPROXIMATION tier, never an executable quote.
            pts = []
            for h in r.get("hist") or []:
                if len(h) >= 3 and r["s"] * 1000 <= int(h[0]) * 1000 < (r["s"] + SEC) * 1000:
                    a, b = float(h[1]), 1 - float(h[2])
                    pts.append((int(h[0]) * 1000, min(a, b), max(a, b)))
            pts.sort()
            ptb = r.get("price_to_beat")
            wins.append(Window("us", "us_minute", r["s"], winner, float(ptb) if ptb else None, r["s"] * 1000 if ptb else None,
                               "price_to_beat" if ptb else "none", [p[0] for p in pts], [p[1] for p in pts],
                               [p[2] for p in pts], "60s", meta={"fee": r.get("fee"), "slug": r.get("slug"),
                                                                 "settle_px": (r.get("settle_px") or {}).get("value")}))
    return wins


def load_intl_minute(path=os.path.join(REPO_DATA, "btc5m_odds.csv.gz")):
    """btc5m_odds.csv.gz: Polymarket International 1-minute Up price + Gamma `winner` for six months. The CLOB price
    history is a traded/mid price, NOT a bid and an ask: any replay on it assumes a spread and is an approximation."""
    wins = []
    with gzip.open(path, "rt") as fh:
        for r in csv.DictReader(fh):
            ts = int(r["ts"])
            w = r.get("winner")
            winner = None if w in (None, "") else ("Up" if int(float(w)) == 1 else "Down")
            pts = []
            for k in range(5):
                v = r.get(f"up_m{k}")
                if v not in (None, ""):
                    pts.append(((ts + 60 * k) * 1000, float(v)))
            wins.append(Window("intl", "intl_minute", ts, winner, None, None, "minute_typical_price",
                               [p[0] for p in pts], [p[1] for p in pts], [p[1] for p in pts], "60s",
                               meta={"src": r.get("src"), "n_pts": r.get("n_pts")}))
    return wins


def load_btc_1m(paths):
    """Coinbase 1-minute candles -> Btc whose ticks are the candle closes stamped at the minute END (known only then)."""
    rows = {}
    for p in paths:
        with gzip.open(p, "rt", errors="replace") as fh:
            for line in fh:
                parts = line.strip().split(",")
                if len(parts) < 5 or not parts[0].isdigit():
                    continue
                try:
                    ts, o, h, l, c = int(parts[0]), *map(float, parts[1:5])
                except ValueError:
                    continue
                rows[ts] = [ts, l, h, o, c]
    cand = [rows[k] for k in sorted(rows)]
    return Btc([(c[0] + 60) * 1000 for c in cand], [c[4] for c in cand], candles=cand,
               source="Coinbase BTC-USD 1-minute candles (close known at the minute end)")


# ============================================================ coverage audit
def audit_windows(wins, btc=None, step_ms=250, end_s=295):
    """Per dataset: windows, outcomes, strikes, timestamp resolution, quote coverage over the decision grid, gaps."""
    n = len(wins)
    if not n:
        return {"windows": 0}, {}
    inter = []
    cov, reach, gap5 = [], 0, 0
    per = {}
    for w in wins:
        s_ms = w.start * 1000
        qs = [m for m in w.q_ms if s_ms <= m <= s_ms + end_s * 1000]
        inter += [b - a for a, b in zip(qs, qs[1:])]
        grid = range(s_ms + step_ms, s_ms + end_s * 1000 + 1, step_ms)
        if w.resolution == "event" or w.resolution == "2s":
            ok = 0
            j = 0
            last = None
            for g in grid:
                while j < len(w.q_ms) and w.q_ms[j] <= g:
                    last = w.q_ms[j]; j += 1
                if last is not None and g - last <= quote_stale_ms(w.resolution):
                    ok += 1
            c = ok / len(grid)
        else:
            c = None
        cov.append(c)
        last_ok = bool(w.q_ms) and w.q_ms[-1] >= s_ms + end_s * 1000 - quote_stale_ms(w.resolution)
        reach += last_ok
        g5 = any(b - a > quote_stale_ms(w.resolution) for a, b in zip(qs, qs[1:]))
        gap5 += g5
        per[w.id] = {"coverage": c, "reaches_295": last_ok, "gap_over_5s": g5}
    inter = np.array(inter) if inter else np.array([0])
    covs = [c for c in cov if c is not None]
    out = {"venue": wins[0].venue, "dataset": wins[0].dataset, "resolution": wins[0].resolution, "windows": n,
           "first_start_utc": _utc(wins[0].start), "last_start_utc": _utc(wins[-1].start),
           "with_official_outcome": sum(1 for w in wins if w.winner), "without_outcome": sum(1 for w in wins if not w.winner),
           "strike_sources": _count(w.strike_src for w in wins),
           "quote_interarrival_ms": {"median": float(np.median(inter)), "p90": float(np.percentile(inter, 90)),
                                     "p99": float(np.percentile(inter, 99)), "max": float(inter.max())},
           "windows_reaching_295s": reach, "windows_with_quote_gap_over_stale_limit": gap5,
           "stale_limit_ms": quote_stale_ms(wins[0].resolution)}
    if covs:
        out["decision_grid_coverage"] = {"mean": round(float(np.mean(covs)), 4), "windows_ge_95pct": sum(1 for c in covs if c >= 0.95),
                                         "windows_lt_50pct": sum(1 for c in covs if c < 0.5)}
    return out, per


def _count(it):
    d = {}
    for x in it:
        d[x] = d.get(x, 0) + 1
    return d


def _utc(s):
    import datetime as dt
    return dt.datetime.fromtimestamp(s, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def eighty_cent_filter_finding():
    """The archive collector that throws away low-price observations, located and measured from its own source."""
    src = os.path.join(REPO, "scripts", "poly5m_data.py")
    lines = open(src).read().splitlines()
    hits = [(i + 1, l.strip()) for i, l in enumerate(lines) if "0.80" in l or "offset >= 9000" in l or "sec < 30 or sec > 330" in l]
    return {"file": "scripts/poly5m_data.py", "lines": hits,
            "finding": ("window_trades() keeps a (second, outcome) cell only if its lowest BUY price or highest SELL price "
                        "is >= 0.80, and only seconds 30..330. Every taker trade below 80c, and everything in the first 30 s, "
                        "is discarded before the file is written, so the trades archive (cache/poly5m/trades/*.jsonl.gz, "
                        "65k windows since Feb) cannot reconstruct the 55-80c switches, the 62c first bets or a chop "
                        "window's mid-price path. It also stops paging at offset 9000 (10 pages x 1000), so the busiest "
                        "windows are truncated. It is a TRADE archive (taker prints), not quotes: no bid, no ask, no depth."),
            "consequence": "Not usable for the WOD replay. Recovery needs a re-fetch without the filter (data-api /trades is "
                           "public) from a box with internet; the cloud container is blocked (proxy 403)."}
