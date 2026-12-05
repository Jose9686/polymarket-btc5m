#!/usr/bin/env python3
"""poly5m_papertrade.py — PAPER trader for Polymarket's BTC 5-minute Up/Down windows (btc-updown-5m-<start>).

the owner, 2026-11-16: "start paper trading the 5 min markets in order to predict and make money", then "Yes" to the plan and a
review of it whose tweaks are built in here. NEVER AN ORDER: no key is read, nothing is sent to any venue except websocket
subscribe messages and public GETs. The ledger is a new file no gate reads (state/poly5m_papertrade.jsonl).

FEEDS (public; reuses paper/poly5m_ticks.py's parsers and socket loop):
  Polymarket CLOB market channel for the live window's Up/Down tokens: full book, level changes, trades.
  Coinbase BTC-USD ticker (the trigger feed) and Polymarket's Chainlink BTC/USD feed (what the window settles on).
  Gamma: the window's tokens, its fee schedule (feeSchedule.rate, default 0.07), and later the winner.

STRATEGIES (each is its own book: $20 stake, at most one trade per window, its own daily halt):
  S1 open-seconds momentum, seconds 1-20 after the open. Move = Coinbase now vs Coinbase's own open (same feed, so the
     Coinbase-Chainlink basis cancels; the basis at the open is logged). Fires when |move| >= max(10 bps, 0.5 x sigma_5m),
     sigma_5m = std of 1-min Coinbase returns over the last hour x sqrt(5), and Chainlink's own move is not the other way.
       S1_taker_hold    buy the side at the ask, cap 0.60, hold to settlement
       S1_taker_stop30  same entry, sell at the bid if the bid falls to 0.30
       S1_taker_stop50  same entry, sell at the bid if the bid falls to 0.50 (the original plan, kept to compare)
       S1_maker_hold    rest a limit buy at min(0.60, ask - 1c) (never crosses); cancelled at second 90; no fee; hold
     Halt: 15 losing windows in a UTC day, per strategy.
  S2 late favourite, seconds 120-270. Lead = Chainlink now vs Chainlink's open. The favourite's ask must be 0.95-0.98.
       S2_tight   lead >= 25 bps before second 210, >= 15 bps from second 210 (minute 3.5), and Chainlink's last 30 s not
                  moving back toward the open by more than 3 bps
       S2_flat15  lead >= 15 bps anywhere in 120-270 (the original plan, kept to compare)
     Halt: 3 losing windows in a UTC day, per strategy.
  S3 follow the crossing (the owner, 2026-11-28; research/btc5m_chop/follow.py, backtests/btc5m_follow_6m_2026-11-28.md).
     Strike = Chainlink at the open (Coinbase's open if Chainlink is missing 5 s in), as in the tick study. On the window's
     FIRST crossing of Coinbase through the strike (more than 5 bps above -> more than 5 bps below, or back) before second 285,
     buy the side it crossed TO with $10, only if the ask on arrival is 30-70c; hold. One signal, three order delays, each its
     own book, so the report shows how fast the edge decays live:
       S3_follow_300ms / S3_follow_1s / S3_follow_2s   order arrives 0.3 / 1 / 2 s after the crossing tick
     No halt (flat $10 paper).

FILLS (the review's point 1): a signal's order "arrives" LATENCY_MS (100) later and fills against the book AS IT IS THEN,
walking the ask levels up to the cap with the stake; what the depth cannot fill is not filled. A signal whose order finds the
ask above the cap is a MISS, and misses are settled too, so the report shows whether we miss the winners and get the losers
(adverse selection). Taker fee = shares x rate x p x (1 - p) at each fill price (Polymarket docs, trading/fees); makers pay 0.
A maker limit fills when a trade prints below it, when the ask comes down to it, or when trades AT it exceed the size that was
already queued there when we posted.

    python3 paper/poly5m_papertrade.py --run            # forever (server unit desk-poly5m-papertrade)
    python3 paper/poly5m_papertrade.py --report [--day YYYY-MM-DD|all]   # per-strategy summary, never blended
    python3 paper/poly5m_papertrade.py --status         # feed ages, clock sync, open positions
NOT VERIFIED LIVE from the cloud (it cannot reach Polymarket). Tests: tests/test_poly5m_papertrade.py.
"""
import argparse, asyncio, collections, datetime as dt, json, math, os, statistics, subprocess, sys, time, urllib.request

HERE = os.path.dirname(os.path.abspath(__file__)); ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)
import poly5m_ticks as pt  # noqa: E402

LEDGER = os.path.join(ROOT, "state", "poly5m_papertrade.jsonl")
STATUS = os.path.join(ROOT, "cache", "poly5m_papertrade", "status.json")
STEP = 300
STAKE = 20.0
LATENCY_MS = 100
CL_FRESH_MS = 10_000          # Chainlink older than this -> S1/S2 use Coinbase as the reference (row says ref_src)
DEFAULT_FEE = 0.07
EPS = 1e-9

STRATS = {
    "S1_taker_hold":   {"fam": "S1", "mode": "taker", "stop": None},
    "S1_taker_stop30": {"fam": "S1", "mode": "taker", "stop": 0.30},
    "S1_taker_stop50": {"fam": "S1", "mode": "taker", "stop": 0.50},
    "S1_maker_hold":   {"fam": "S1", "mode": "maker", "stop": None},
    "S2_tight":        {"fam": "S2", "mode": "taker", "stop": None, "tight": True},
    "S2_flat15":       {"fam": "S2", "mode": "taker", "stop": None, "tight": False},
    # S3 follow the crossing (the owner, 2026-11-28, research/btc5m_chop/follow.py): same signal, three order delays
    "S3_follow_300ms": {"fam": "S3", "mode": "taker", "stop": None, "lat": 300, "stake": 10.0},
    "S3_follow_1s":    {"fam": "S3", "mode": "taker", "stop": None, "lat": 1000, "stake": 10.0},
    "S3_follow_2s":    {"fam": "S3", "mode": "taker", "stop": None, "lat": 2000, "stake": 10.0},
}
HALT = {"S1": 15, "S2": 3, "S3": 10**6}     # S3: no halt, flat $10 paper, so the sample is not cut short
S1 = {"t0": 1, "t1": 20, "min_bps": 10.0, "vol_mult": 0.5, "cap": 0.60, "maker_cancel": 90}
S2 = {"t0": 120, "t1": 270, "lo": 0.95, "hi": 0.98, "early_bps": 25.0, "late_bps": 15.0, "late_from": 210,
      "flat_bps": 15.0, "against_bps": 3.0, "lookback": 30}
S3 = {"band_bps": 5.0, "t1": 285, "lo": 0.30, "hi": 0.70, "strike_wait": 5}


# ---------------------------------------------------------------- pure pieces (tested)
def fee(shares, p, rate):
    return shares * rate * p * (1 - p)


def buy_walk(asks, cap, stake, rate):
    """Walk ask levels {price: size} cheapest first, up to `cap`, spending at most `stake` including the taker fee.
    -> (shares, cost, fee)."""
    shares = cost = fees = 0.0
    for p in sorted(asks):
        if p > cap + EPS:
            break
        left = stake - cost - fees
        per = p + rate * p * (1 - p)
        q = min(asks[p], left / per)
        if q <= EPS:
            break
        shares += q; cost += q * p; fees += fee(q, p, rate)
    return shares, cost, fees


def sell_walk(bids, shares, rate):
    """Sell `shares` into bid levels {price: size}, best first. -> (sold, proceeds before fee, fee)."""
    sold = gross = fees = 0.0
    for p in sorted(bids, reverse=True):
        q = min(bids[p], shares - sold)
        if q <= EPS:
            break
        sold += q; gross += q * p; fees += fee(q, p, rate)
    return sold, gross, fees


def bps(now, ref):
    return None if now is None or not ref else (now / ref - 1) * 1e4


def sigma5m_bps(closes):
    """closes: 1-minute closes, oldest first (up to 61). std of the 1-min log returns x sqrt(5), in bps; None below 30 returns."""
    r = [math.log(b / a) for a, b in zip(closes, closes[1:]) if a and b]
    if len(r) < 30:
        return None
    return statistics.pstdev(r) * math.sqrt(5) * 1e4


def s1_threshold(sig5):
    return None if sig5 is None else max(S1["min_bps"], S1["vol_mult"] * sig5)


def s1_signal(elapsed, cb_move, cl_move, thr):
    """-> 'U' / 'D' / None."""
    if thr is None or cb_move is None or cl_move is None or not S1["t0"] <= elapsed <= S1["t1"]:
        return None
    if abs(cb_move) < thr:
        return None
    side = "U" if cb_move > 0 else "D"
    if (cl_move < 0 and side == "U") or (cl_move > 0 and side == "D"):
        return None                              # Chainlink, the settlement feed, says the other way
    return side


def s2_signal(elapsed, lead, back30, asks, tight):
    """lead: Chainlink vs its open, bps. back30: Chainlink's change over the last 30 s, bps. asks: {'U': a, 'D': a}."""
    if lead is None or not S2["t0"] <= elapsed <= S2["t1"] or lead == 0:
        return None
    side = "U" if lead > 0 else "D"
    if tight:
        need = S2["early_bps"] if elapsed < S2["late_from"] else S2["late_bps"]
        if back30 is None or (back30 if side == "U" else -back30) < -S2["against_bps"]:
            return None
    else:
        need = S2["flat_bps"]
    if abs(lead) < need:
        return None
    a = asks.get(side)
    if a is None or not S2["lo"] - EPS <= a <= S2["hi"] + EPS:
        return None
    return side


def s3_step(side, price, strike):
    """Hysteresis side tracker. -> (new_side, crossed_to). side: +1 above the band, -1 below, 0 not yet out of it.
    A crossing is going from more than band_bps above the strike to more than band_bps below it, or back."""
    d = bps(price, strike)
    if d is None:
        return side, None
    s = 1 if d > S3["band_bps"] else (-1 if d < -S3["band_bps"] else 0)
    if s and side and s != side:
        return s, "U" if s > 0 else "D"
    return (s or side), None


def settle_pnl(t, winner):
    """t: trade dict with side, held, cost, buy_fee, sell_gross, sell_fee. winner 1 = Up."""
    won = (t["side"] == "U") == (winner == 1)
    return round((t["held"] if won else 0.0) + t["sell_gross"] - t["sell_fee"] - t["cost"] - t["buy_fee"], 5)


def utc_day(ms):
    return dt.datetime.fromtimestamp(ms / 1000, dt.timezone.utc).strftime("%Y-%m-%d")


def append(path, row):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "a") as f:
        f.write(json.dumps(row, separators=(",", ":")) + "\n")


def read_ledger(path=LEDGER):
    if not os.path.exists(path):
        return []
    out = []
    with open(path) as f:
        for line in f:
            try:
                out.append(json.loads(line))
            except ValueError:
                pass
    return out


# ---------------------------------------------------------------- the engine (feed-agnostic, clock injected)
class Engine:
    def __init__(self, ledger=LEDGER, clock=pt.now_ms, log=print):
        self.ledger, self.clock, self.log = ledger, clock, log
        self.windows = {}                     # start -> window dict
        self.books = {}                       # (start, 'U'/'D') -> {"bids": {}, "asks": {}}
        self.pending = []                     # (due_ms, kind, start, strat)
        self.cb_last = None; self.cl_last = None          # (src_ms, price)
        self.cb_min = collections.OrderedDict()           # minute -> last Coinbase price in it
        self.cl_hist = collections.deque()                # (src_ms, price), last 120 s
        self.cb_hist = collections.deque()                # (exch_ms, price), last 120 s: the fallback when Chainlink is silent
        self.losses = collections.Counter()               # (strat, day) -> losing windows
        self.halt_noted = set()
        self.seen = {"cb": None, "cl": None, "poly": None}
        self.lag = collections.deque(maxlen=500)          # Coinbase recv - exchange time, ms (clock-sync proxy)
        for r in read_ledger(ledger):
            if r.get("ev") == "final" and r.get("filled") and r.get("pnl", 0) < 0:
                self.losses[(r["strat"], utc_day(r["start"] * 1000))] += 1

    # -- windows
    def add_window(self, start, fee_rate=DEFAULT_FEE, slug=None):
        if start in self.windows:
            return
        self.windows[start] = {"start": start, "slug": slug or pt.slug(start), "fee": fee_rate, "cb_open": None,
                               "cl_open": None, "basis_bps": None, "trades": {}, "winner": None, "done": False,
                               "s3_side": 0, "s3_done": False}
        for o in "UD":
            self.books[(start, o)] = {"bids": {}, "asks": {}}

    def elapsed(self, w, now):
        return (now - w["start"] * 1000) / 1000

    def best(self, start, o, side="asks"):
        b = self.books.get((start, o), {}).get(side) or {}
        if not b:
            return None
        return min(b) if side == "asks" else max(b)

    # -- feeds
    def on_poly(self, rows):
        for r in rows:
            recv, _srv, start, o, kind = r[:5]
            self.seen["poly"] = recv
            bk = self.books.get((start, o))
            if bk is None:
                continue
            if kind == "b":
                bk["bids"] = {p: s for p, s in r[5] if p is not None and s}
                bk["asks"] = {p: s for p, s in r[6] if p is not None and s}
            elif kind == "c":
                side, p, s = r[5], r[6], r[7]
                if p is None:
                    continue
                lv = bk["bids"] if side == "BUY" else bk["asks"]
                if s:
                    lv[p] = s
                else:
                    lv.pop(p, None)
            elif kind == "t":
                self.maker_trade(start, o, r[6], r[7] or 0.0)
            if kind in ("b", "c"):
                self.maker_book(start, o)
                self.check_stops(start)
        now = self.clock()
        for w in self.windows.values():
            self.try_s2(w, now)

    def on_coinbase(self, row):
        recv, exch, p = row[0], row[1] or row[0], row[2]
        self.seen["cb"] = recv
        if row[1]:
            self.lag.append(recv - row[1])
        prev = self.cb_last
        self.cb_last = (exch, p)
        self.cb_min[exch // 60000] = p
        while len(self.cb_min) > 70:
            self.cb_min.popitem(last=False)
        self.cb_hist.append((exch, p))
        while self.cb_hist and self.cb_hist[0][0] < exch - 120000:
            self.cb_hist.popleft()
        now = self.clock()
        for w in self.windows.values():
            if w["cb_open"] is None and exch >= w["start"] * 1000:
                w["cb_open"] = prev[1] if prev and w["start"] * 1000 - prev[0] < 5000 else p
                self.basis(w)
            self.try_s1(w, now)
            self.try_s2(w, now)
            self.try_s3(w, now, exch, p)

    def on_chainlink(self, row):
        recv, src, p = row[0], row[1] or row[0], row[2]
        self.seen["cl"] = recv
        prev = self.cl_last
        self.cl_last = (src, p)
        self.cl_hist.append((src, p))
        while self.cl_hist and self.cl_hist[0][0] < src - 120000:
            self.cl_hist.popleft()
        now = self.clock()
        for w in self.windows.values():
            if w["cl_open"] is None and src >= w["start"] * 1000:
                w["cl_open"] = prev[1] if prev and w["start"] * 1000 - prev[0] < 5000 else p
                self.basis(w)
            self.try_s1(w, now)
            self.try_s2(w, now)

    def basis(self, w):
        if w["cb_open"] and w["cl_open"]:
            w["basis_bps"] = round(bps(w["cb_open"], w["cl_open"]), 2)

    def ref(self, w, now):
        """The settlement reference for a window: (open, price now, 30-s change bps, source). Chainlink when it has the window's
        open and spoke in the last CL_FRESH_MS; otherwise Coinbase (2026-11-30 to 12-04 Chainlink sent nothing and S1/S2 sat
        idle for four days). Median |Coinbase - Chainlink| at the open was 1.0 bps over 987 windows."""
        if w["cl_open"] is not None and self.cl_last is not None and self.seen["cl"] is not None and now - self.seen["cl"] < CL_FRESH_MS:
            return w["cl_open"], self.cl_last[1], self.cl_back(S2["lookback"]), "chainlink"
        if w["cb_open"] is not None and self.cb_last is not None:
            t, p = self.cb_last
            old = [x for x in self.cb_hist if x[0] <= t - S2["lookback"] * 1000]
            return w["cb_open"], p, (bps(p, old[-1][1]) if old else None), "coinbase"
        return None, None, None, None

    def cl_back(self, secs):
        if not self.cl_hist:
            return None
        t, p = self.cl_last
        old = [x for x in self.cl_hist if x[0] <= t - secs * 1000]
        return bps(p, old[-1][1]) if old else None

    def sigma(self, now_min):
        closes = [v for k, v in self.cb_min.items() if now_min - 61 <= k < now_min]
        return sigma5m_bps(closes)

    # -- strategy triggers
    def halted(self, strat, now):
        fam = STRATS[strat]["fam"]
        day = utc_day(now)
        if self.losses[(strat, day)] >= HALT[fam]:
            if (strat, day) not in self.halt_noted:
                self.halt_noted.add((strat, day))
                append(self.ledger, {"ev": "halt", "strat": strat, "day": day, "losses": self.losses[(strat, day)]})
                self.log(f"{strat}: halted for {day} after {self.losses[(strat, day)]} losing windows")
            return True
        return False

    def open_trade(self, w, strat, side, now, feat):
        t = {"strat": strat, "start": w["start"], "slug": w["slug"], "side": side, "sig_ms": now,
             "sig_elapsed": round(self.elapsed(w, now), 3), "sig_ask": self.best(w["start"], side),
             "filled": False, "miss": None, "held": 0.0, "cost": 0.0, "buy_fee": 0.0, "sell_gross": 0.0, "sell_fee": 0.0,
             "shares": 0.0, "avg_px": None, "fill_ms": None, "exit": "settle", "fee_rate": w["fee"],
             "basis_bps": w["basis_bps"], "cb_open": w["cb_open"], "cl_open": w["cl_open"], **feat}
        w["trades"][strat] = t
        self.pending.append((now + STRATS[strat].get("lat", LATENCY_MS), "entry", w["start"], strat))
        return t

    def try_s1(self, w, now):
        el = self.elapsed(w, now)
        if not S1["t0"] <= el <= S1["t1"] or self.cb_last is None:
            return
        todo = [s for s, c in STRATS.items() if c["fam"] == "S1" and s not in w["trades"]]
        if not todo:
            return
        o, px, _, src = self.ref(w, now)
        cb_move, cl_move = bps(self.cb_last[1], w["cb_open"]), bps(px, o)
        thr = s1_threshold(self.sigma(now // 60000))
        side = s1_signal(el, cb_move, cl_move, thr)
        if side is None:
            return
        feat = {"cb_move_bps": round(cb_move, 2), "cl_move_bps": round(cl_move, 2), "thr_bps": round(thr, 2), "ref_src": src}
        for s in todo:
            if not self.halted(s, now):
                self.open_trade(w, s, side, now, feat)

    def try_s2(self, w, now):
        el = self.elapsed(w, now)
        if not S2["t0"] <= el <= S2["t1"]:
            return
        todo = [s for s, c in STRATS.items() if c["fam"] == "S2" and s not in w["trades"]]
        if not todo:
            return
        o, px, back, src = self.ref(w, now)
        if o is None:
            return
        lead = bps(px, o)
        asks = {o: self.best(w["start"], o) for o in "UD"}
        for s in todo:
            side = s2_signal(el, lead, back, asks, STRATS[s]["tight"])
            if side and not self.halted(s, now):
                self.open_trade(w, s, side, now, {"lead_bps": round(lead, 2), "ref_src": src,
                                                  "back30_bps": None if back is None else round(back, 2)})

    def try_s3(self, w, now, exch, price):
        """FIRST crossing of the window only (the owner's spec as written); a crossing after second 285 ends the window's look."""
        if w["s3_done"] or exch < w["start"] * 1000:
            return
        strike = w["cl_open"]
        if strike is None:
            if (exch - w["start"] * 1000) / 1000 < S3["strike_wait"] or w["cb_open"] is None:
                return
            strike = w["cb_open"]
        w["s3_side"], crossed = s3_step(w["s3_side"], price, strike)
        if crossed is None:
            return
        w["s3_done"] = True
        el = self.elapsed(w, now)
        if el > S3["t1"]:
            return
        feat = {"strike": strike, "strike_src": "chainlink" if w["cl_open"] is not None else "coinbase",
                "cross_bps": round(bps(price, strike), 2), "cross_exch_ms": exch}
        for s, c in STRATS.items():
            if c["fam"] == "S3" and s not in w["trades"] and not self.halted(s, now):
                self.open_trade(w, s, crossed, now, feat)

    # -- order handling
    def tick(self):
        now = self.clock()
        due = [x for x in self.pending if x[0] <= now]
        self.pending = [x for x in self.pending if x[0] > now]
        for _, kind, start, strat in due:
            w = self.windows.get(start)
            if not w:
                continue
            t = w["trades"][strat]
            if kind == "entry":
                self.entry(w, t, now)
            elif kind == "stop":
                self.exit_stop(w, t, now)
        for w in self.windows.values():
            for t in w["trades"].values():
                if t.get("resting") and self.elapsed(w, now) >= S1["maker_cancel"]:
                    t["resting"] = False; t["miss"] = "maker_unfilled"
        return now

    def entry(self, w, t, now):
        cfg = STRATS[t["strat"]]
        asks = self.books[(w["start"], t["side"])]["asks"]
        a = min(asks) if asks else None
        t["arr_ask"] = a
        cap = {"S1": S1["cap"], "S2": S2["hi"], "S3": S3["hi"]}[cfg["fam"]]
        stake = cfg.get("stake", STAKE)
        if cfg["fam"] == "S3" and a is not None and a < S3["lo"] - EPS:
            t["miss"] = "ask_below_band"; return
        if cfg["mode"] == "maker":
            if a is None:
                t["miss"] = "no_book"; return
            lim = round(min(cap, a - 0.01), 2)
            if lim < 0.02:
                t["miss"] = "priced_out"; t["limit"] = lim; return
            t["limit"] = lim; t["resting"] = True
            t["queue"] = self.books[(w["start"], t["side"])]["bids"].get(lim, 0.0)
            return
        sh, cost, f = buy_walk(asks, cap, stake, w["fee"])
        if sh * 1 < 1.0 or cost < 1.0:
            t["miss"] = "ask_above_cap" if a is not None and a > cap + EPS else "no_depth"
            return
        self.fill(t, sh, cost, f, now)

    def fill(self, t, sh, cost, f, now):
        t.update(filled=True, shares=round(sh, 5), held=sh, cost=round(cost, 5), buy_fee=round(f, 5),
                 avg_px=round(cost / sh, 5), fill_ms=now,
                 fill_frac=round((cost + f) / STRATS[t["strat"]].get("stake", STAKE), 4))
        append(self.ledger, {"ev": "open", **{k: v for k, v in t.items() if k != "resting"}})

    def maker_book(self, start, o):
        a = self.best(start, o)
        for t in self.windows[start]["trades"].values() if start in self.windows else []:
            if t.get("resting") and t["side"] == o and a is not None and a <= t["limit"] + EPS:
                self.maker_fill(t)

    def maker_trade(self, start, o, px, size):
        if start not in self.windows or px is None:
            return
        for t in self.windows[start]["trades"].values():
            if not (t.get("resting") and t["side"] == o):
                continue
            if px < t["limit"] - EPS:
                self.maker_fill(t)
            elif abs(px - t["limit"]) < EPS:
                t["queue"] -= size
                if t["queue"] < 0:
                    self.maker_fill(t)

    def maker_fill(self, t):
        t["resting"] = False
        sh = STAKE / t["limit"]
        self.fill(t, sh, STAKE, 0.0, self.clock())

    def check_stops(self, start):
        w = self.windows.get(start)
        if not w:
            return
        for t in w["trades"].values():
            stop = STRATS[t["strat"]]["stop"]
            if stop is None or not t["filled"] or t["held"] <= EPS or t.get("stopping"):
                continue
            b = self.best(start, t["side"], "bids")
            if b is not None and b <= stop + EPS:
                t["stopping"] = True; t["stop_bid"] = b
                self.pending.append((self.clock() + LATENCY_MS, "stop", start, t["strat"]))

    def exit_stop(self, w, t, now):
        sold, gross, f = sell_walk(self.books[(w["start"], t["side"])]["bids"], t["held"], w["fee"])
        t["held"] -= sold; t["sell_gross"] += gross; t["sell_fee"] += f
        t["exit"] = "stop" if t["held"] <= EPS else "stop_partial"; t["exit_ms"] = now
        t["stopping"] = False          # any shares the bids could not take: the next book update retries
        t["exit_px"] = round(gross / sold, 5) if sold else None

    # -- settlement
    def settle(self, start, winner):
        w = self.windows.get(start)
        if not w or w["done"]:
            return []
        w["winner"], w["done"] = winner, True
        out = []
        for t in w["trades"].values():
            if t.get("resting"):
                t["resting"] = False; t["miss"] = "maker_unfilled"
            row = {"ev": "final", **{k: v for k, v in t.items() if k not in ("resting", "stopping")}, "winner": winner,
                   "held": round(t["held"], 5), "sell_gross": round(t["sell_gross"], 5), "sell_fee": round(t["sell_fee"], 5),
                   "side_won": (t["side"] == "U") == (winner == 1)}
            row["pnl"] = settle_pnl(t, winner) if t["filled"] else 0.0
            append(self.ledger, row)
            if t["filled"] and row["pnl"] < 0:
                self.losses[(t["strat"], utc_day(start * 1000))] += 1
            out.append(row)
        return out

    def drop_old(self, now):
        for s in [s for s, w in self.windows.items() if w["done"] or now > (s + STEP + 7200) * 1000]:
            del self.windows[s]
            for o in "UD":
                self.books.pop((s, o), None)


# ---------------------------------------------------------------- report
def report(rows, day=None):
    fin = [r for r in rows if r.get("ev") == "final" and (day in (None, "all") or utc_day(r["start"] * 1000) == day)]
    halts = [r for r in rows if r.get("ev") == "halt" and (day in (None, "all") or r.get("day") == day)]
    L = [f"Polymarket BTC 5m PAPER, {day or 'all days'}: {len({r['start'] for r in fin})} windows with a signal. "
         f"Per strategy, never blended. Fees at each fill price; fills {LATENCY_MS} ms after the signal, against the book."]
    L.append(f"{'strategy':<16}{'signals':>8}{'filled':>7}{'fill%':>6}{'won':>5}{'win%':>6}{'net $':>9}{'per $':>8}"
             f"{'missed':>7}{'miss won%':>10}{'stops':>6}")
    for s in STRATS:
        rs = [r for r in fin if r["strat"] == s]
        if not rs:
            L.append(f"{s:<16}{0:>8}"); continue
        f = [r for r in rs if r["filled"]]; m = [r for r in rs if not r["filled"]]
        won = sum(1 for r in f if r["pnl"] > 0)
        net = sum(r["pnl"] for r in f); spent = sum(r["cost"] + r["buy_fee"] for r in f)
        mw = sum(1 for r in m if r["side_won"])
        L.append(f"{s:<16}{len(rs):>8}{len(f):>7}{100 * len(f) / len(rs):>5.0f}%{won:>5}"
                 f"{(100 * won / len(f) if f else 0):>5.0f}%{net:>+9.2f}{(100 * net / spent if spent else 0):>+7.2f}%"
                 f"{len(m):>7}{(100 * mw / len(m) if m else 0):>9.0f}%{sum(1 for r in f if r['exit'].startswith('stop')):>6}")
    s1 = [r for r in fin if r["strat"] == "S1_taker_hold"]
    if s1:
        sl = [r["arr_ask"] - r["sig_ask"] for r in s1 if r.get("arr_ask") is not None and r.get("sig_ask") is not None]
        bs = [abs(r["basis_bps"]) for r in s1 if r.get("basis_bps") is not None]
        L.append(f"S1: ask moved {statistics.mean(sl) * 100:+.2f}c on average in the {LATENCY_MS} ms before arrival (n {len(sl)}); "
                 if sl else "S1: no arrival quotes yet; ")
        L[-1] += f"|Coinbase - Chainlink| at the open median {statistics.median(bs):.1f} bps." if bs else "no basis yet."
        miss = collections.Counter(r["miss"] for r in s1 if r["miss"])
        if miss:
            L.append("S1 taker misses: " + ", ".join(f"{k} {v}" for k, v in miss.most_common()))
    s3 = [r for r in fin if r["strat"].startswith("S3")]
    if s3:
        miss = collections.Counter(r["miss"] for r in s3 if r["miss"])
        L.append("S3 follow-the-crossing ($10, 30-70c, 300 ms / 1 s / 2 s delay): misses " +
                 (", ".join(f"{k} {v}" for k, v in miss.most_common()) or "none"))
    if fin:
        last_any = max(r["start"] for r in fin); cl = [r["start"] for r in fin if r.get("cl_open")]
        if not cl or last_any - max(cl) > 3600:
            since = utc_day(max(cl) * 1000) if cl else "the start"
            L.append(f"WARNING: no Chainlink open price since {since}: S1/S2 are using Coinbase as the reference (ref_src) until it returns")
    for h in halts:
        L.append(f"HALT {h['strat']} on {h['day']} after {h['losses']} losing windows")
    L.append("'miss won%' = how often the side we could NOT buy went on to win. High = we miss the winners (adverse selection).")
    return "\n".join(L)


# ---------------------------------------------------------------- live
def gamma_fee(slug, get=pt.http_get):
    try:
        m = get(f"{pt.GAMMA}/markets/slug/{slug}")
        if isinstance(m, dict):
            if m.get("feesEnabled") is False:
                return 0.0
            r = (m.get("feeSchedule") or {}).get("rate")
            if r is not None:
                return float(r)
    except Exception:  # noqa: BLE001 — the documented crypto rate stands in
        pass
    return DEFAULT_FEE


def clock_check():
    """-> short string: NTP sync state and offset if chrony / timedatectl can tell."""
    for cmd in (["chronyc", "-n", "tracking"], ["timedatectl", "show", "-p", "NTPSynchronized", "-p", "TimeUSec"]):
        try:
            out = subprocess.run(cmd, capture_output=True, text=True, timeout=5).stdout
        except Exception:  # noqa: BLE001
            continue
        if not out:
            continue
        if cmd[0] == "chronyc":
            line = next((x for x in out.splitlines() if x.startswith("System time")), "")
            return "chrony: " + line.split(":", 1)[-1].strip()
        return "timedatectl: " + " ".join(out.split())
    return "clock: no chrony or timedatectl"


async def window_task(eng, start, log):
    info = None
    while info is None and time.time() < start + STEP:
        try:
            info = await asyncio.to_thread(pt.lookup, start)
        except Exception as e:  # noqa: BLE001
            log(f"gamma {pt.slug(start)}: {type(e).__name__}")
        if info is None:
            await asyncio.sleep(3)
    if info is None:
        log(f"{pt.slug(start)}: Gamma never listed it; window skipped"); return
    rate = await asyncio.to_thread(gamma_fee, info["slug"])
    eng.add_window(start, rate, info["slug"])
    tokens = {t: (start, o[0].upper()) for o, t in info["tokens"].items()}
    end = start + STEP + 5
    await pt.feed(f"poly {start}", pt.CLOB_WS, {"assets_ids": list(tokens), "type": "market"},
                  lambda raw, recv: eng.on_poly(pt.parse_poly(raw, tokens, recv)), log, ping_text="PING", ping_every=10,
                  stop=lambda: time.time() >= end)


async def resolve_task(eng, start, log):
    await asyncio.sleep(max(0, start + STEP + 90 - time.time()))
    for _ in range(120):
        try:
            info = await asyncio.to_thread(pt.lookup, start)
            if info and info["winner"] is not None:
                for r in eng.settle(start, info["winner"]):
                    if r["filled"]:
                        log(f"{r['strat']} {r['slug']} {r['side']} @ {r['avg_px']} -> {'WON' if r['side_won'] else 'lost'} {r['pnl']:+.2f}")
                return
        except Exception as e:  # noqa: BLE001
            log(f"resolve {pt.slug(start)}: {type(e).__name__}")
        await asyncio.sleep(30)
    log(f"{pt.slug(start)}: no winner after an hour; its trades stay unsettled")


def recover(ledger=LEDGER, log=print, get=pt.http_get):
    """Settle 'open' rows a restart left without a 'final' (assumed held to settlement; marked recovered)."""
    rows = read_ledger(ledger)
    done = {(r["strat"], r["start"]) for r in rows if r.get("ev") == "final"}
    for r in rows:
        if r.get("ev") != "open" or (r["strat"], r["start"]) in done or time.time() < r["start"] + STEP + 90:
            continue
        info = pt.lookup(r["start"], get)
        if info and info["winner"] is not None:
            t = dict(r, ev="final", winner=info["winner"], exit="recovered",
                     side_won=(r["side"] == "U") == (info["winner"] == 1))
            t["pnl"] = settle_pnl(t, info["winner"])
            append(ledger, t); done.add((r["strat"], r["start"]))
            log(f"recovered {r['strat']} {r['slug']}: {t['pnl']:+.2f}")


def write_status(eng, clock_line):
    now = pt.now_ms()
    age = lambda v: None if v is None else round((now - v) / 1000, 1)
    st = {"at": dt.datetime.now(dt.timezone.utc).isoformat()[:19] + "Z", "feeds_age_s": {k: age(v) for k, v in eng.seen.items()},
          "coinbase_lag_ms_median": statistics.median(eng.lag) if eng.lag else None, "clock": clock_line,
          "windows": sorted(eng.windows), "open": [f"{t['strat']} {t['slug']} {t['side']}" for w in eng.windows.values()
                                                   for t in w["trades"].values() if t["filled"] and not w["done"]]}
    os.makedirs(os.path.dirname(STATUS), exist_ok=True)
    with open(STATUS + ".tmp", "w") as f:
        json.dump(st, f)
    os.replace(STATUS + ".tmp", STATUS)


async def run(log=print):
    log("poly5m_papertrade: PAPER ONLY, no key read, no order sent. " + clock_check())
    await asyncio.to_thread(recover, LEDGER, log)
    eng = Engine(log=log)
    asyncio.create_task(pt.feed("coinbase", pt.CB_WS, {"type": "subscribe", "product_ids": ["BTC-USD"], "channels": ["ticker", "heartbeat"]},
                                lambda raw, recv: (r := pt.parse_coinbase(raw, recv)) and eng.on_coinbase(r), log,
                                max_silence=pt.SILENCE_S, last_ok=lambda: eng.seen["cb"]))
    asyncio.create_task(pt.feed("chainlink", pt.RTDS_WS, pt.CHAINLINK_SUB,
        lambda raw, recv: [eng.on_chainlink(r) for r in pt.parse_chainlink(raw, recv)], log, ping_text="PING", ping_every=5,
        max_silence=pt.SILENCE_S, last_ok=lambda: eng.seen["cl"]))
    started, last_status, last_clock, clock_line = set(), 0, time.time(), clock_check()
    while True:
        t = time.time()
        nxt = int(t) // STEP * STEP + STEP
        for w in (nxt - STEP, nxt):
            if w not in started and t >= w - 60:
                started.add(w)
                asyncio.create_task(window_task(eng, w, log)); asyncio.create_task(resolve_task(eng, w, log))
        started = {w for w in started if w > t - 3 * STEP}
        eng.tick()
        eng.drop_old(pt.now_ms())
        if t - last_clock > 3600:
            clock_line, last_clock = clock_check(), t
        if t - last_status > 10:
            write_status(eng, clock_line); last_status = t
        await asyncio.sleep(0.02)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--run", action="store_true")
    ap.add_argument("--report", action="store_true")
    ap.add_argument("--day", default=None, help="YYYY-MM-DD (default yesterday UTC) or 'all'")
    ap.add_argument("--status", action="store_true")
    a = ap.parse_args(argv)
    if a.run:
        asyncio.run(run(lambda m: print(f"{dt.datetime.now(dt.timezone.utc):%FT%TZ} {m}", flush=True)))
    elif a.report:
        day = a.day or (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=1)).strftime("%Y-%m-%d")
        print(report(read_ledger(), day))
    elif a.status:
        print(open(STATUS).read() if os.path.exists(STATUS) else "no status yet (is --run going?)")
        print(clock_check())
    else:
        ap.print_help()


if __name__ == "__main__":
    main()
