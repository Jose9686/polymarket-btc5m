"""Decision-grid features for one window, computed ONLY from data received at or before each step (no lookahead).

The live server Auto (app/mgauto.py) runs once every CHOP_STEP = 0.25 s. The replay evaluates the same grid:
t = 0.25, 0.50, ... 295 s into the window. At each step it builds the same `inp` the live loop builds (mgauto.Auto.inputs:
Coinbase price moved onto the venue's target with app_basis, the projected 60-s settlement average from 4:00, 1-minute
candles for sigma, the book's bid/ask) from the recorded streams cut at `now`. Quotes or BTC ticks older than 5 s are
missing, not carried: such a step has no executable price and the engine does nothing on it.

The functions that decide are imported from mgauto itself (strike_features, entry, late_check, sigma5m_bps, closes_before,
app_basis, settle_projection), so a change to the live logic changes the replay too. config_hash() records which.
"""
from __future__ import annotations

import bisect
import hashlib
import inspect
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "..", "app"))


def _no_order_path():
    """mgauto imports the desk UI's account / journal / trade modules (keys, positions, orders) for its live loop. The
    replay uses none of them: it installs inert stand-ins BEFORE importing mgauto, so nothing in this process can read
    a key, reach Polymarket or place an order. Any attribute access on them raises."""
    import types

    class _Blocked(types.ModuleType):
        def __getattr__(self, name):
            raise RuntimeError(f"research replay: {self.__name__}.{name} is not available (no order path)")
    for name in ("account", "journal", "trade"):
        if name not in sys.modules:
            sys.modules[name] = _Blocked(name)


_no_order_path()
import mgauto as M  # noqa: E402

from data import STALE_MS, quote_stale_ms  # noqa: E402

STEP = M.CHOP_STEP          # 0.25 s, the live loop
END = M.END_SEC             # 295: last entry


def logic_hash():
    """sha256 of the mgauto source the replay calls (the strategy's exact version)."""
    return hashlib.sha256(inspect.getsource(M).encode()).hexdigest()


class Prepared:
    """steps[i] = None (no live quote / no BTC) or a list:
    [t, bid, ask, price, z, chop60, wcross, lead_bps, back30_bps, inp]  (inp kept for the lazy advisor call)."""
    __slots__ = ("w", "steps", "_adv", "basis", "missing_quote", "missing_btc", "pre", "adv_last")

    def __init__(self, w):
        self.w, self.steps, self._adv, self.basis = w, [], {}, 0.0
        self.missing_quote = self.missing_btc = 0
        self.pre = {}
        self.adv_last = None       # None = M.END_SEC (Polymarket); the Kalshi port sets its scaled clock's last entry

    def adv(self, i):
        """mgauto.entry() for step i (memoized: only evaluated when a variant has no position)."""
        if i not in self._adv:
            st = self.steps[i]
            self._adv[i] = M.entry(st[9], self.adv_last or M.END_SEC) if st is not None else {"side": None}
        return self._adv[i]


def crossings_on_grid(signs, win_steps):
    """chop60[i] and wcross[i] from a sign series (+1 / -1 / 0 = on the line or unknown), exactly as mgauto counts them:
    chop_count samples the last `win` s and counts a crossing when a nonzero sign differs from the previous nonzero sign
    INSIDE that span; win_cross counts every such change since the window opened."""
    n = len(signs)
    cross = [0] * n            # 1 where the sign flips vs the last nonzero sign before it (since the open)
    prev = 0
    for i, s in enumerate(signs):
        if s:
            if prev and s != prev:
                cross[i] = 1
            prev = s
    pref = [0] * (n + 1)
    for i in range(n):
        pref[i + 1] = pref[i] + cross[i]
    nxt = [n] * (n + 1)        # first nonzero index at or after i
    for i in range(n - 1, -1, -1):
        nxt[i] = i if signs[i] else nxt[i + 1]
    chop, wc = [0] * n, [0] * n
    for i in range(n):
        lo = max(0, i - win_steps)          # chop_count samples now-win .. now inclusive: win/step + 1 points
        f = nxt[lo]
        chop[i] = pref[i + 1] - pref[f + 1] if f <= i else 0
        wc[i] = pref[i + 1]
    return chop, wc


def prepare(w, btc, step=STEP, end=END, approx_minute=False):
    """Build the decision grid for one window. btc: data.Btc for the same clock (Coinbase ticks or minute closes)."""
    P = Prepared(w)
    s_ms = w.start * 1000
    strike = w.strike
    if approx_minute and strike is None:
        prev = btc.candles_between(w.start - 60, w.start - 60)
        if prev:
            c = prev[0]
            strike = (c[3] + c[2] + c[1] + c[4]) / 4      # lab convention: typical price of the minute before the open
    ticks = btc.window_ticks(s_ms - 3_700_000, s_ms + 300_000)
    tk_ms = [x[0] for x in ticks]
    # app basis: computed once, as live, from ticks up to 1 s after the open
    b = M.app_basis([x for x in ticks if x[0] <= s_ms + 1000], s_ms, strike) if strike and not approx_minute else None
    P.basis = b or 0.0
    rows = btc.candles_between(w.start - 3700, w.start + 300)
    sig_cache, c30_cache, min_cache = {}, {}, {}
    grid = []
    t = step
    while t <= end + 1e-9:
        grid.append(round(t, 4)); t += step
    signs = []
    for t in grid:
        now_ms = s_ms + int(round(t * 1000))
        i = bisect.bisect_right(tk_ms, now_ms) - 1
        last = ticks[i] if i >= 0 else None
        if last is not None and strike:
            d = last[1] + P.basis - strike
            signs.append(1 if d > 0 else -1 if d < 0 else 0)
        else:
            signs.append(0)
    chop, wc = crossings_on_grid(signs, int(round(M.CHOP_WIN / step)))
    for k, t in enumerate(grid):
        now_ms = s_ms + int(round(t * 1000))
        bid, ask, age = w.book_at(now_ms)
        if bid is None or (not approx_minute and age > quote_stale_ms(w.resolution)) or not (0 < ask <= 1 and 0 <= bid < 1):
            P.steps.append(None); P.missing_quote += 1
            continue
        i = bisect.bisect_right(tk_ms, now_ms) - 1
        last = ticks[i] if i >= 0 else None
        if last is None or now_ms - last[0] >= (61_000 if approx_minute else STALE_MS):
            P.steps.append(None); P.missing_btc += 1
            continue
        known_strike = strike if (strike and (w.strike_ms is None or w.strike_ms <= now_ms or approx_minute)) else None
        price = spot = last[1] + P.basis
        if t > M.AVG_FROM and not approx_minute:
            price = M.settle_projection(ticks, w.start, now_ms / 1000, price, P.basis)   # reads only ticks <= now
        j60 = bisect.bisect_right(tk_ms, now_ms - 60000) - 1
        p60 = ticks[j60][1] + P.basis if j60 >= 0 and now_ms - ticks[j60][0] < 70000 else None
        j30 = bisect.bisect_right(tk_ms, now_ms - 30000) - 1
        p30 = ticks[j30][1] + P.basis if j30 >= 0 and now_ms - ticks[j30][0] < 40000 else None
        nows = now_ms / 1000
        cur_min = int(nows // 60 * 60)
        if cur_min not in sig_cache:
            sig_cache[cur_min] = M.sigma5m_bps(M.closes_before(rows, cur_min, 61))
            c30_cache[cur_min] = [x + P.basis for x in M.closes_before(rows, cur_min, 31)]
        done = int((nows - w.start) // 60)              # completed minutes of this window
        if done not in min_cache:
            min_cache[done] = [{"low": r[1] + P.basis, "high": r[2] + P.basis, "close": r[4] + P.basis}
                               for r in rows if r[0] >= w.start and r[0] + 60 <= nows]
        mins = min_cache[done]
        inp = {"t": t, "price": price, "spot": spot, "strike": known_strike, "sig5": sig_cache[cur_min], "price60": p60,
               "minutes": mins, "closes30": c30_cache[cur_min], "askUp": ask, "bidUp": bid, "askDown": 1 - bid,
               "bidDown": 1 - ask}
        f = M.strike_features(t, price, known_strike, inp["sig5"], p60, mins, inp["closes30"]) if known_strike else {}
        z = f.get("z")
        lead = (price / known_strike - 1) * 1e4 if known_strike else None
        back30 = (price / p30 - 1) * 1e4 if p30 else None
        P.steps.append([t, bid, ask, price, z, chop[k], wc[k], lead, back30, inp])
    # pre-window signs (observable before the open): realized 1-min vol over the previous hour and last hour's range
    closes = [r[4] for r in rows if r[0] < w.start][-61:]
    P.pre = {"sig5_at_open": M.sigma5m_bps(closes) if len(closes) >= 31 else None}
    return P
