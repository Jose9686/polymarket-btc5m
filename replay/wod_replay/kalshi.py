"""Kalshi KXBTC15M port of the Window of Doom replay (the owner, 2026-12-01: "Even in the kalshi?" ... "let's get the things to
accurately make the backtest").

RESEARCH ONLY, like the rest of replay/wod_replay: no network (except `fetch_binance`, public daily archives), no key,
no order path. The strategy is the same server Auto (app/mgauto.py) the Polymarket replay runs. Kalshi's BTC
market is a 15-minute window, so the port has to say how a 5-minute rule maps onto 15 minutes. The rule used here:

  * WINDOW PHASES scale x3 (they say "how far into the window"): the last entry 295 -> 895 s, the late favourite from
    1:00 -> 3:00 and to 4:30 -> 13:30 (stricter bps from 3:30 -> 10:30), the chop re-entry before 4:00 -> 12:00, the
    settlement projection from 4:00 -> 14:00 (Kalshi, like Polymarket US, settles on a 60-s average before the close), the
    chop pause binds the 75c switch the whole window (live: whole window).
  * REACTION TIMES stay in real seconds (they say "how fast the bot reacts"): the 0.25 s loop, the 60 s chop count, the
    10 s Wait, the 7 s Hold, 15 s after a buy before a chop sell, order latency.
  * z (the sd distance to the target used by the 1-sd bar, the 75c switch and the chop lift) is mgauto's own formula
    with the REAL time left in a 15-minute window: log(price/target) / (sigma_per_s x sqrt(max(900 - t - 40, 1))).
  * The ADVISOR (first bet only) is a model fitted on Polymarket 5-minute windows. It is called on the scaled clock:
    t/3, with sigma scaled by sqrt(3) (so its z equals the real one), the price 3 minutes ago in place of 1, and 3-minute
    candles in place of 1-minute ones. It was never fitted on Kalshi: its first-bet side is a port, not a measured model.
  * Thresholds in cents and bps (55c, 75c, 80c cap, late 15/10 bps, 3 crossings) are kept as live.
  * Fee: Kalshi taker 0.07 x C x P x (1-P) rounded up to the cent per order. Fills: IOC at the recorded touch, capped by
    the size the recorder saw at the touch (fill_model "book").
  * Strike = the market's floor_strike; outcome = the market's own `result`; the BTC spot source is moved onto the
    strike's scale by basis_at_open (strike minus the spot's 60-s average before the open, the same 60-s average Kalshi
    uses for its target; mgauto.app_basis's +/- $100 clamp would drop Binance's USDT discount). A window without a basis
    is excluded (tier "no_basis"), never run on raw Binance prices.
"""
from __future__ import annotations

import bisect
import contextlib
import csv
import datetime as dt
import glob
import gzip
import io
import json
import math
import os
import zipfile

import features as F
import engine as E
from features import M, Prepared, crossings_on_grid
from data import Btc, Window, STALE_MS, quote_stale_ms

SERIES = "KXBTC15M"
SEC = 900
SCALE = SEC / M.SEC          # 3.0 (M.SEC is read at import, before any clock patch)
END = SEC - (M.SEC - M.END_SEC)   # 895: the last entry 5 s before the close, as live
VENUE = "kalshi"


@contextlib.contextmanager
def clock():
    """Patch the window-phase constants of mgauto / features / engine to the 15-minute window for the duration of a
    Kalshi prepare or replay, then restore them. Reaction times are untouched."""
    saved = {"SEC": M.SEC, "END_SEC": M.END_SEC, "AVG_FROM": M.AVG_FROM, "REENTRY_T1": M.REENTRY_T1,
             "LATE_CHOP_SEC": M.LATE_CHOP_SEC, "LATE": dict(M.LATE)}
    eend, fend = E.END, F.END
    try:
        M.SEC, M.END_SEC = SEC, END
        M.AVG_FROM = SEC - M.AVG_LEN
        M.REENTRY_T1 = saved["REENTRY_T1"] * SCALE
        M.LATE_CHOP_SEC = saved["LATE_CHOP_SEC"] * SCALE
        M.LATE = dict(saved["LATE"], t0=saved["LATE"]["t0"] * SCALE, t1=saved["LATE"]["t1"] * SCALE,
                      late_from=saved["LATE"]["late_from"] * SCALE)
        E.END = F.END = END
        yield
    finally:
        for k, v in saved.items():
            setattr(M, k, v)
        E.END, F.END = eend, fend


def clock_table():
    """The phase mapping as recorded in every run (so the port is visible, not implied)."""
    with clock():
        return {"window_s": M.SEC, "last_entry_s": M.END_SEC, "settle_avg_from_s": M.AVG_FROM, "reentry_before_s": M.REENTRY_T1,
                "chop_binds_75c_last_s": M.LATE_CHOP_SEC, "late": {k: M.LATE[k] for k in ("t0", "t1", "late_from")},
                "real_seconds": {"loop": M.CHOP_STEP, "chop_win": M.CHOP_WIN, "chop_sell_after": M.CHOP_SELL_AFTER,
                                 "dwell": M.DWELL_SEC}}


# ============================================================ loaders
def _ts(v):
    if v is None:
        return None
    if isinstance(v, (int, float)):
        return int(v)
    return int(dt.datetime.fromisoformat(str(v).replace("Z", "+00:00")).timestamp())


def load_settled(paths):
    """ticker -> {open, close, strike, winner, value}. Accepts the desk's compact rows (ticker, open_ts, close_ts, strike,
    result, value) and Kalshi API market objects (open_time, close_time, floor_strike, result, expiration_value). A market
    whose result is not yes/no has no official outcome and is kept with winner None (never scored)."""
    out = {}
    for p in paths:
        op = gzip.open if p.endswith(".gz") else open
        with op(p, "rt") as fh:
            txt = fh.read()
        rows = json.loads(txt) if txt.lstrip().startswith("[") else [json.loads(x) for x in txt.splitlines() if x.strip()]
        for r in rows:
            t = r.get("ticker") or ""
            if not t.startswith(SERIES + "-"):
                continue
            o, c = _ts(r.get("open_ts") or r.get("open_time")), _ts(r.get("close_ts") or r.get("close_time"))
            k = r.get("strike", r.get("floor_strike"))
            res = (r.get("result") or "").lower()
            if o is None or c is None or c - o != SEC:
                continue
            out[t] = {"open": o, "close": c, "strike": float(k) if k not in (None, "") else None,
                      "winner": "Up" if res == "yes" else "Down" if res == "no" else None,
                      "value": r.get("value", r.get("expiration_value"))}
    return out


def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def iter_tick_rows(paths):
    """Recorder rows [ts_ms, ticker, yes_bid, yes_ask, yes_bid_size, yes_ask_size] (or dicts with those names)."""
    for p in paths:
        op = gzip.open if p.endswith(".gz") else open
        with op(p, "rt") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                if isinstance(r, dict):
                    r = [r.get("ts_ms"), r.get("ticker"), r.get("yes_bid"), r.get("yes_ask"), r.get("yes_bid_size"), r.get("yes_ask_size")]
                if len(r) < 4 or not isinstance(r[1], str) or not r[1].startswith(SERIES + "-"):
                    continue
                yield int(r[0]), r[1], _num(r[2]), _num(r[3]), _num(r[4]) if len(r) > 4 else None, _num(r[5]) if len(r) > 5 else None


def load_windows(tick_paths, settled):
    """One Window per settled KXBTC15M market that has ticks. Quotes are the YES (= Up) book; Down = 1 - Up as on Kalshi
    (buying NO at 1 - yes_bid matches the yes bids)."""
    by = {}
    for ms, t, yb, ya, bs, as_ in iter_tick_rows(tick_paths):
        if t in settled:
            by.setdefault(t, []).append((ms, yb, ya, bs, as_))
    wins = []
    for t, rows in by.items():
        s = settled[t]
        rows.sort(key=lambda r: r[0])
        # an EMPTY book (no bid and no ask: 0 / 1) or an unreadable row ends the previous quote: it is kept as a "no price"
        # row (bid/ask None), so the old price is never carried across it
        q = []
        for r in rows:
            ok = r[1] is not None and r[2] is not None and 0 <= r[1] < r[2] <= 1 and not (r[1] <= 0 and r[2] >= 1)
            q.append(r if ok else (r[0], None, None, None, None))
        w = Window(VENUE, "kalshi_ticks", s["open"], s["winner"], s["strike"], s["open"] * 1000 if s["strike"] else None,
                   "kalshi floor_strike" if s["strike"] else None, [r[0] for r in q], [r[1] for r in q], [r[2] for r in q],
                   "event", settle_src=None,
                   meta={"ticker": t, "bid_size": [r[3] for r in q], "ask_size": [r[4] for r in q], "rows": len(rows),
                         "value": s["value"]})
        wins.append(w)
    return sorted(wins, key=lambda w: w.start)


def load_binance_1s(paths):
    """Binance BTCUSDT 1-second klines (data.binance.vision daily zips). Each second becomes one tick at its CLOSE time
    (open + 999 ms) at the close price, so nothing is seen before the second ends. Timestamps in the 2025+ files are
    microseconds; older ones milliseconds."""
    ms, px = [], []
    for p in sorted(paths):
        with zipfile.ZipFile(p) as z:
            for name in z.namelist():
                with z.open(name) as fh:
                    for row in csv.reader(io.TextIOWrapper(fh)):
                        if not row or not row[0][:1].isdigit():
                            continue
                        o = int(row[0])
                        o = o // 1000 if o > 10 ** 14 else o
                        ms.append(o + 999); px.append(float(row[4]))
    return Btc(ms, px, source="binance BTCUSDT 1s klines (close at second end)")


def fetch_binance(dest, first, last):
    """Download data.binance.vision BTCUSDT 1s daily zips first..last (dates) into dest, checking each published sha256.
    The only network call in the Kalshi port."""
    import hashlib
    import urllib.request
    os.makedirs(dest, exist_ok=True)
    d, got, missing = first, [], []
    while d <= last:
        f = f"BTCUSDT-1s-{d.isoformat()}.zip"
        url = f"https://data.binance.vision/data/spot/daily/klines/BTCUSDT/1s/{f}"
        p = os.path.join(dest, f)
        try:
            if not os.path.exists(p):
                with urllib.request.urlopen(url, timeout=120) as r:
                    blob = r.read()
                with urllib.request.urlopen(url + ".CHECKSUM", timeout=30) as r:
                    want = r.read().decode().split()[0]
                if hashlib.sha256(blob).hexdigest() != want:
                    raise ValueError("checksum mismatch")
                with open(p, "wb") as fh:
                    fh.write(blob)
            got.append(d.isoformat())
        except Exception as e:  # noqa: BLE001 - a missing day is reported, never filled
            missing.append((d.isoformat(), str(e)[:80]))
        d += dt.timedelta(days=1)
    return got, missing


# ============================================================ coverage
def first_quote_s(w):
    """Seconds after the open of the first live quote. The recorder subscribes new windows once a minute, so the first
    ~1 minute of most windows has no book (median 57 s measured on Oct 25-28): no decision is made there."""
    for m, b in zip(w.q_ms, w.bid):
        if b is not None and m >= w.start * 1000 - 30_000:
            return max(0.0, (m - w.start * 1000) / 1000)
    return None


def coverage(w, step=M.CHOP_STEP, from_s=0.0):
    """Share of the 0.25 s grid (from_s .. 895 s) with a quote no older than the stale limit."""
    n = live = 0
    t = step
    lim = quote_stale_ms(w.resolution)
    while t <= END + 1e-9:
        if t >= from_s:
            n += 1
            b, a, age = w.book_at(w.start * 1000 + int(round(t * 1000)))
            if b is not None and age <= lim:
                live += 1
        t += step
    return live / n if n else 0.0


LATE_SUBSCRIBE_MAX_S = 120.0


def tier(w, btc_cov, basis=0.0):
    """exact_tick: the book is live on >= 95% of the grid from its first quote, and that first quote came within 2 minutes
    of the open (the recorder's once-a-minute subscription). approx_tick: 50-95% live, or a later first quote. The
    missing opening minute is reported per window (first_quote_s), never filled."""
    if w.winner is None:
        return None, "no_official_outcome"
    if not w.strike:
        return None, "no_strike"
    f = first_quote_s(w)
    if f is None or f > END - 60:
        return None, "no_quote"
    c = coverage(w, from_s=f)
    if c < 0.5:
        return None, "quote_coverage_lt_50pct"
    if btc_cov < 0.95:
        return None, "btc_spot_gap"
    if basis is None:
        return None, "no_basis"
    return ("exact_tick" if c >= 0.95 and f <= LATE_SUBSCRIBE_MAX_S else "approx_tick"), round(c, 4)


def btc_coverage(btc, start):
    """Share of the window's seconds with a spot tick no older than 5 s (1-s klines: ~1.0 unless Binance was down)."""
    ok = 0
    for s in range(1, SEC + 1):
        x = btc.at((start + s) * 1000)
        if x and (start + s) * 1000 - x[0] < STALE_MS:
            ok += 1
    return ok / SEC


# ============================================================ decision grid
def _real_z(price, strike, sig5, t):
    if not (M.fin(price) and price > 0 and M.fin(strike) and strike > 0 and M.fin(sig5) and sig5 > 0):
        return None
    sig_sec = sig5 / 1e4 / math.sqrt(5) / math.sqrt(60)
    return M.clamp(math.log(price / strike) / (sig_sec * math.sqrt(max(SEC - t - 40, 1))), -8, 8)


def basis_at_open(ticks, s_ms, strike):
    """strike minus the spot's 60-s time-weighted average before the open (mgauto.twap, the same window Kalshi averages
    for its target). Unlike mgauto.app_basis there is no +/- $100 clamp: Binance BTCUSDT sits ~$80-100 under the USD
    reference (USDT/USD), which the live clamp would throw away. Kept only within 1% of the price."""
    if not (strike and ticks):
        return None
    a = s_ms - 60000
    if ticks[0][0] > a + 3000 or ticks[-1][0] < s_ms - 3000:
        return None
    avg = M.twap([x for x in ticks if x[0] <= s_ms + 1000], a, s_ms)
    if not (avg and avg > 0):
        return None
    g = strike - avg
    return g if abs(g) <= 0.01 * strike else None


def candles_n(rows, start, now_s, n_min):
    """Completed n-minute candles {low, high, close} of 1-minute rows [m, low, high, open, close] from `start` up to now."""
    out = []
    k = start
    while k + 60 * n_min <= now_s:
        grp = [r for r in rows if k <= r[0] < k + 60 * n_min]
        if grp:
            out.append({"low": min(r[1] for r in grp), "high": max(r[2] for r in grp), "close": grp[-1][4]})
        k += 60 * n_min
    return out


def prepare(w, btc, step=M.CHOP_STEP):
    """Kalshi decision grid. Same step list as features.prepare: [t, bid, ask, price, z, chop60, wcross, lead_bps,
    back30_bps, advisor_inp]. Must run inside clock()."""
    P = Prepared(w)
    s_ms = w.start * 1000
    strike = w.strike
    ticks = btc.window_ticks(s_ms - 4 * 3_600_000, s_ms + SEC * 1000)
    tk_ms = [x[0] for x in ticks]
    b = basis_at_open(ticks, s_ms, strike)
    P.basis = b or 0.0
    P.pre = {"basis": b}
    rows = btc.candles_between(w.start - 4 * 3600, w.start + SEC)
    grid, t = [], step
    while t <= END + 1e-9:
        grid.append(round(t, 4)); t += step
    signs = []
    for t in grid:
        i = bisect.bisect_right(tk_ms, s_ms + int(round(t * 1000))) - 1
        if i >= 0 and strike:
            d = ticks[i][1] + P.basis - strike
            signs.append(1 if d > 0 else -1 if d < 0 else 0)
        else:
            signs.append(0)
    chop, wc = crossings_on_grid(signs, int(round(M.CHOP_WIN / step)))
    sig_cache, adv_cache = {}, {}
    for k, t in enumerate(grid):
        now_ms = s_ms + int(round(t * 1000))
        bid, ask, age = w.book_at(now_ms)
        if bid is None or age > quote_stale_ms(w.resolution) or not (0 < ask <= 1 and 0 <= bid < 1):
            P.steps.append(None); P.missing_quote += 1
            continue
        i = bisect.bisect_right(tk_ms, now_ms) - 1
        if i < 0 or now_ms - ticks[i][0] >= STALE_MS:
            P.steps.append(None); P.missing_btc += 1
            continue
        price = spot = ticks[i][1] + P.basis
        if t > M.AVG_FROM:
            price = M.settle_projection(ticks, w.start, now_ms / 1000, price, P.basis)
        nows = now_ms / 1000
        cur_min = int(nows // 60 * 60)
        if cur_min not in sig_cache:
            sig_cache[cur_min] = M.sigma5m_bps(M.closes_before(rows, cur_min, 61))
        sig5 = sig_cache[cur_min]
        z = _real_z(price, strike, sig5, t)

        def back(sec, slack):
            j = bisect.bisect_right(tk_ms, now_ms - sec * 1000) - 1
            return ticks[j][1] + P.basis if j >= 0 and now_ms - ticks[j][0] < (sec + slack) * 1000 else None
        p30 = back(30, 10)
        lead = (price / strike - 1) * 1e4 if strike else None
        back30 = (price / p30 - 1) * 1e4 if p30 else None
        # advisor input on the scaled clock (see the module docstring)
        c3 = int((nows - w.start) // 180)
        if c3 not in adv_cache:
            b3 = w.start + 180 * c3
            closes3 = [r[4] + P.basis for r in rows if r[0] < b3 and (b3 - r[0]) % 180 == 120][-31:]
            adv_cache[c3] = ([{"low": c["low"] + P.basis, "high": c["high"] + P.basis, "close": c["close"] + P.basis}
                              for c in candles_n(rows, w.start, nows, 3)], closes3)
        mins3, closes3 = adv_cache[c3]
        inp = {"t": t / SCALE, "price": price, "spot": spot, "strike": strike,
               "sig5": sig5 * math.sqrt(SCALE) if sig5 else sig5, "price60": back(180, 30), "minutes": mins3,
               "closes30": closes3, "askUp": ask, "bidUp": bid, "askDown": 1 - bid, "bidDown": 1 - ask}
        P.steps.append([t, bid, ask, price, z, chop[k], wc[k], lead, back30, inp])
    closes = [r[4] for r in rows if r[0] < w.start][-61:]
    P.pre["sig5_at_open"] = M.sigma5m_bps(closes) if len(closes) >= 31 else None
    P.adv_last = END / SCALE      # the advisor's own last-entry gate, on its scaled clock
    return P
