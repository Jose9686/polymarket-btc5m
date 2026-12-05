"""Polymarket US data for the whole-system replay, read on the server with rdata (pmdata.dev L2 books, Binance 1-s BTC).

Per window: the Up token's top of book at every change (pmdata L2, receive time), the winner from pmdata's last book before
the close (100% = journal result on 1,199 of 1,199 real windows, research/polyus_pmdata), and the strike: the US target
from our journal when it was recorded, else Binance at the window start (an approximation, tagged strike_src="binance").
BTC is Binance BTCUSDT 1-s closes; mgauto.app_basis moves it onto the target exactly as the live loop moves Coinbase.
Windows whose largest book gap is over 30 s are dropped (index_quality.py)."""
import glob
import os
import sys
import types

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "wod_replay"))
import data as WD  # noqa: E402


def build(start, end, home=None, progress=True):
    import numpy as np
    import pyarrow.parquet as pq
    import rdata
    home = home or os.environ.get("RDATA_HOME", os.path.expanduser("~"))
    a, b = rdata._ts(start), rdata._ts(end)
    targets = {}
    for e in rdata.journal(start=a - 600, end=b + 900, ev="result"):
        if e.get("src") == "us" and e.get("slug") and e.get("target"):
            targets[e["slug"]] = float(e["target"])
    files = sorted(glob.glob(os.path.join(home, "research_us/pmdata/raw/l2/*/*.parquet")))
    wins, dropped = [], {"gap": 0, "no_winner": 0, "short": 0, "range": 0}
    for k, f in enumerate(files):
        slug = os.path.basename(f)[:-8]
        st = rdata._us_start(slug)
        if st is None or not a <= st <= b:
            dropped["range"] += 1
            continue
        st = int(st)
        t = pq.read_table(f, columns=["timestamp", "bid_prices", "offer_prices"]).to_pydict()
        q_ms, bid, ask = [], [], []
        last = None
        for ts, bp, op in zip(t["timestamp"], t["bid_prices"], t["offer_prices"]):
            if not bp or not op:
                continue
            ms = int(ts.timestamp() * 1000) if hasattr(ts, "timestamp") else int(ts // 1_000_000)
            top = (float(bp[0]), float(op[0]))
            if top != last:
                q_ms.append(ms); bid.append(top[0]); ask.append(top[1]); last = top
        if len(q_ms) < 100:
            dropped["short"] += 1
            continue
        gaps = np.diff([st * 1000] + [m for m in q_ms if m <= (st + 300) * 1000])
        if len(gaps) and gaps.max() > 30000:
            dropped["gap"] += 1
            continue
        i = max(j for j, m in enumerate(q_ms) if m <= (st + 300) * 1000 - 1) if q_ms[0] < (st + 300) * 1000 else None
        if i is None:
            dropped["no_winner"] += 1
            continue
        mid = (bid[i] + ask[i]) / 2
        if not (mid >= 0.9 or mid <= 0.1):
            dropped["no_winner"] += 1
            continue
        winner = "Up" if mid > 0.5 else "Down"
        tgt = targets.get(slug)
        wins.append(WD.Window("us", "pmdata", st, winner, tgt, st * 1000, "journal" if tgt else "binance", q_ms, bid, ask, "event"))
        if progress and k % 500 == 0:
            print(f"PROGRESS {k}/{len(files)} book files", flush=True)
    wins.sort(key=lambda w: w.start)
    px = rdata.btc_1s(wins[0].start - 4000, wins[-1].start + 400)
    btc = WD.Btc((px["t"].to_numpy() * 1000).astype("int64"), px["price"].to_numpy(), source="Binance BTCUSDT 1 s")
    for w in wins:
        if w.strike is None:
            p = btc.at(w.start * 1000)
            w.strike = p[1] if p else None
    wins = [w for w in wins if w.strike]
    return types.SimpleNamespace(windows=wins, btc=btc, venue="us",
                                 info={"windows": len(wins), "dropped": dropped,
                                       "strike_src": {s: sum(1 for w in wins if w.strike_src == s) for s in ("journal", "binance")}})
