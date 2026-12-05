"""Data for the whole-system replay.
intl: branch poly5m-ticks (polymarket.com top of book at every change + Coinbase ticks + Gamma winner), Nov 19-29.
us:   the daily data export advisor_ticks.jsonl (Polymarket US Up bid/ask + Coinbase moved onto the US target, 1/s), from 2026-12-02 07:15Z,
      winners from the journal's "result" rows (US official) or, where none, the projected 60 s average vs the target."""
import glob
import gzip
import json
import os
import pickle
import sys
import types

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "wod_replay"))
import data as WD  # noqa: E402


def intl(root, cache):
    if os.path.exists(cache):
        return pickle.load(open(cache, "rb"))
    wins, btc, cl, info = WD.load_intl_ticks(root)
    keep = [w for w in wins if w.winner and w.strike and len(w.q_ms) >= 100]
    d = types.SimpleNamespace(windows=keep, btc=btc, venue="intl", info={"listed": len(wins), "kept": len(keep),
                                                                           "strike_src": {s: sum(1 for w in keep if w.strike_src == s) for s in ("chainlink", "coinbase_proxy")}})
    pickle.dump(d, open(cache, "wb"))
    return d


def us(rd_root):
    rows = []
    for f in sorted(glob.glob(os.path.join(rd_root, "*", "raw", "advisor_ticks.jsonl.gz"))):
        with gzip.open(f, "rt") as fh:
            for line in fh:
                try:
                    rows.append(json.loads(line))
                except ValueError:
                    pass
    res = {}
    for f in sorted(glob.glob(os.path.join(rd_root, "*", "raw", "journal.jsonl.gz"))):
        with gzip.open(f, "rt") as fh:
            for line in fh:
                e = json.loads(line)
                if e.get("ev") == "result" and e.get("winner"):
                    res[int(e["start"])] = e["winner"]
    by = {}
    for r in rows:
        st = int(r["at"] // 300 * 300)
        by.setdefault(st, []).append(r)
    ms, px = [], []
    wins = []
    for st in sorted(by):
        rr = sorted(by[st], key=lambda r: r["at"])
        for r in rr:
            if r.get("spot"):
                ms.append(int(r["at"] * 1000)); px.append(float(r["spot"]))
        q = [(int(r["at"] * 1000), r["bidUp"], r["askUp"]) for r in rr if r.get("bidUp") is not None and r.get("askUp") is not None]
        strike = rr[0].get("strike")
        win = res.get(st)
        src = "us_result"
        if win is None:
            last = [r["spot"] for r in rr if r["at"] - st >= 240 and r.get("spot")]
            if len(last) >= 40 and strike:
                win = "Up" if sum(last) / len(last) > strike else "Down"
                src = "projected_avg"
        if not win or not strike or len(q) < 200:
            continue
        w = WD.Window("us", "advisor_ticks", st, win, float(strike), st * 1000, src, [a for a, _, _ in q], [b for _, b, _ in q],
                      [c for _, _, c in q], "1s")
        wins.append(w)
    btc = WD.Btc(ms, px, source="advisor_ticks spot (Coinbase on the US target)")
    return types.SimpleNamespace(windows=wins, btc=btc, venue="us", info={"windows": len(wins)})


def thin(d, ms_bucket=250):
    """Keep the last BTC tick in each 250 ms bucket (the decision grid is 0.25 s): same prices the loop would act on."""
    import numpy as np
    b = d.btc
    k = b.ms // ms_bucket
    last = np.r_[k[1:] != k[:-1], True]
    d.btc = WD.Btc(b.ms[last], b.px[last], source=b.source + " (last tick per 250 ms)")
    return d
