#!/usr/bin/env python3
"""Reference values for the chart's indicator tests, computed independently in Python/NumPy.

Input: REAL Polymarket trades (data-api activity rows already cached in cache/polycopy/) for one
outcome token: "Will the Fed increase interest rates by 25 bps after the September 2026 meeting?"
(Yes). These are the trades of the wallets the desk tracks, so they are a real but partial trade
record of that market; the tests use them as a real Polymarket price/size series, not as the
market's full volume.

Output: tests/fixtures/fed_trades.json (the trades) and tests/fixtures/reference.json (15-minute
bars built here with the documented aggregation rule, and each indicator computed from them with
the textbook formula). The JS engine must reproduce these numbers.

    python3 app/tests/make_reference.py
"""
import glob
import json
import math
import os

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, "..", "..", ".."))
TOKEN_CONDITION = "0x876506d8b2bd7a0d3fa4fe18c024eee6e1dd81ee24c26795dadd6cfe4a7b5d0d"
JUVE_CONDITION = "0x023434c9d6b8f799eebeed555fd1897754896ac198b557d1b3bdeac94aa62ebc"
TF = 900


def load_trades(outcome="Yes", condition=TOKEN_CONDITION):
    rows = {}
    for f in glob.glob(os.path.join(ROOT, "cache", "polycopy", "*activity*.json")):
        try:
            d = json.load(open(f))
        except Exception:
            continue
        for r in d if isinstance(d, list) else []:
            if r.get("type") == "TRADE" and r.get("conditionId") == condition and r.get("outcome") == outcome:
                k = (r["transactionHash"], r["asset"], r["price"], r["size"], r["timestamp"], r.get("side"))
                rows[k] = {"t": int(r["timestamp"]), "price": float(r["price"]), "size": float(r["size"]),
                           "side": r.get("side"), "asset": r["asset"], "tx": r["transactionHash"]}
    return sorted(rows.values(), key=lambda x: (x["t"], x["tx"], x["price"], x["size"]))


def bars_from(trades):
    out = {}
    for tr in trades:
        b = tr["t"] // TF * TF
        if b not in out:
            out[b] = {"time": b, "open": tr["price"], "high": tr["price"], "low": tr["price"], "close": tr["price"], "n": 0, "volume": 0.0, "pv": 0.0}
        x = out[b]
        x["high"] = max(x["high"], tr["price"]); x["low"] = min(x["low"], tr["price"]); x["close"] = tr["price"]
        x["n"] += 1; x["volume"] += tr["size"]; x["pv"] += tr["price"] * tr["size"]
    return [out[k] for k in sorted(out)]


def nan_list(a):
    return [None if (v is None or (isinstance(v, float) and math.isnan(v))) else float(v) for v in a]


def sma(x, n):
    x = np.asarray(x, float); o = np.full(len(x), np.nan)
    for i in range(n - 1, len(x)):
        o[i] = x[i - n + 1:i + 1].mean()
    return o


def ema(x, n, alpha=None):
    a = 2 / (n + 1) if alpha is None else alpha
    o = np.full(len(x), np.nan)
    first = next((i for i in range(len(x)) if not np.isnan(x[i])), None)
    if first is None or first + n > len(x):
        return o
    o[first + n - 1] = np.mean(x[first:first + n])
    for i in range(first + n, len(x)):
        o[i] = a * x[i] + (1 - a) * o[i - 1]
    return o


def wma(x, n):
    w = np.arange(1, n + 1); o = np.full(len(x), np.nan)
    for i in range(n - 1, len(x)):
        o[i] = np.dot(x[i - n + 1:i + 1], w) / w.sum()
    return o


def stdev(x, n, ddof=0):
    o = np.full(len(x), np.nan)
    for i in range(n - 1, len(x)):
        w = x[i - n + 1:i + 1]
        if not np.isnan(w).any():
            o[i] = np.std(w, ddof=ddof)
    return o


def rsi(c, n):
    d = np.diff(c); up = np.maximum(d, 0); dn = np.maximum(-d, 0)
    au = ema(up, n, 1 / n); ad = ema(dn, n, 1 / n)
    r = np.full(len(c), np.nan)
    for i in range(len(d)):
        if np.isnan(au[i]):
            continue
        if au[i] == 0 and ad[i] == 0:
            r[i + 1] = np.nan
        elif ad[i] == 0:
            r[i + 1] = 100
        else:
            r[i + 1] = 100 - 100 / (1 + au[i] / ad[i])
    return r


def main():
    trades = load_trades()
    bars = bars_from(trades)
    c = np.array([b["close"] for b in bars]); h = np.array([b["high"] for b in bars]); l = np.array([b["low"] for b in bars])
    v = np.array([b["volume"] for b in bars])
    ref = {"tf": TF, "bars": bars, "ind": {}}
    I = ref["ind"]
    I["sma_10"] = nan_list(sma(c, 10)); I["ema_10"] = nan_list(ema(c, 10)); I["wma_10"] = nan_list(wma(c, 10))
    m = sma(c, 20); s = stdev(c, 20)
    I["bb_20_2"] = {"basis": nan_list(m), "upper": nan_list(m + 2 * s), "lower": nan_list(m - 2 * s)}
    I["bbw_20_2"] = nan_list((4 * s) / m)
    I["rsi_14"] = nan_list(rsi(c, 14))
    f, sl = ema(c, 12), ema(c, 26); mac = f - sl; sig = ema(mac, 9)
    I["macd_12_26_9"] = {"macd": nan_list(mac), "sig": nan_list(sig), "hist": nan_list(mac - sig)}
    k = np.full(len(c), np.nan)
    for i in range(13, len(c)):
        hh, ll = h[i - 13:i + 1].max(), l[i - 13:i + 1].min()
        if hh != ll:
            k[i] = 100 * (c[i] - ll) / (hh - ll)
    I["stoch_14_1_3"] = {"k": nan_list(k), "d": nan_list(sma(k, 3))}
    tr = np.empty(len(c)); tr[0] = h[0] - l[0]
    for i in range(1, len(c)):
        tr[i] = max(h[i] - l[i], abs(h[i] - c[i - 1]), abs(l[i] - c[i - 1]))
    I["atr_14"] = nan_list(ema(tr, 14, 1 / 14))
    roc = np.full(len(c), np.nan); roc[9:] = 100 * (c[9:] - c[:-9]) / c[:-9]
    I["roc_9"] = nan_list(roc)
    lr = np.full(len(c), np.nan); lr[1:] = np.log(c[1:] / c[:-1])
    I["hv_10"] = nan_list(100 * stdev(lr, 10) * math.sqrt(365 * 86400 / TF))
    obv = np.zeros(len(c))
    for i in range(1, len(c)):
        obv[i] = obv[i - 1] + (v[i] if c[i] > c[i - 1] else -v[i] if c[i] < c[i - 1] else 0)
    I["obv"] = nan_list(obv)
    vw = []; key = None; spv = sv = 0
    for b in bars:
        d = b["time"] // 86400
        if d != key:
            key, spv, sv = d, 0, 0
        spv += b["pv"]; sv += b["volume"]; vw.append(spv / sv if sv else None)
    I["vwap_session"] = vw
    os.makedirs(os.path.join(HERE, "fixtures"), exist_ok=True)
    json.dump(trades, open(os.path.join(HERE, "fixtures", "fed_trades.json"), "w"))
    json.dump(load_trades("No"), open(os.path.join(HERE, "fixtures", "fed_trades_no.json"), "w"))
    json.dump(ref, open(os.path.join(HERE, "fixtures", "reference.json"), "w"))
    # Browser-test fixture: two real markets, both outcome tokens, their real trades and titles.
    e2e = []
    for cond, slug in ((TOKEN_CONDITION, "fed-25bps-sept-2026"), (JUVE_CONDITION, "juventus-2026-01-25")):
        yes, no = load_trades("Yes", cond), load_trades("No", cond)
        title = next((r.get("title") for f in glob.glob(os.path.join(ROOT, "cache", "polycopy", "*activity*.json")) for r in (json.load(open(f)) or []) if isinstance(r, dict) and r.get("conditionId") == cond), slug)
        e2e.append({"slug": slug, "conditionId": cond, "question": title, "tokens": [yes[0]["asset"], no[0]["asset"] if no else "0"], "trades": [yes, no]})
    json.dump(e2e, open(os.path.join(HERE, "fixtures", "e2e_markets.json"), "w"))
    print(f"{len(trades)} real trades -> {len(bars)} bars of {TF // 60} min; e2e: " + ", ".join(f"{m['slug']} {len(m['trades'][0])}+{len(m['trades'][1])}" for m in e2e))


if __name__ == "__main__":
    main()
