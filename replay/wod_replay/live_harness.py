"""Run the LIVE server Auto (app/mgauto.py Auto.step) and S2 real (s2live.Runner.step) unchanged, against a
simulated Polymarket built from recorded data. Research only.

Instead of re-writing the strategy (engine.py ports an older Auto by hand), this harness imports the live modules and
replaces only the edges where they touch the world:

  * account   a stand-in module (installed BEFORE trade/mgauto import it): no key file is read, there is no signer; it
              answers "balance" and "positions" from the simulated ledger.
  * network   urllib.request.urlopen is replaced by a function that raises: nothing in the process can reach the internet.
              mgauto._get and trade._get are routed to the recorded data (Coinbase candles / ticker, the gateway's market,
              book and meta reads); trade._post (the ONLY order path) executes against the recorded data.
  * time      a simulated clock replaces time.time in mgauto, trade, journal and s2live.
  * journal   the real journal module, its file in a temp folder, its event list kept in memory (rotated after 2 days).
  * settings  the real trade.settings(), reading a temp settings file the harness writes.
Everything else (every rule, gate, size, day stop, profit lock, max bets, S2's own stops) is the live code at this commit.

Book sources (both labelled in every result):
  * "book"  the poly5m-ticks recorder: International top of book at every change (2026-11-19 on). A buy fills at the ask
            on arrival (latency later), whole quantity (no recorded size).
  * "tape"  six months of International TRADE prints (fetch_intl6m.py): no book exists before 2026-11-19. The quote
            the strategy sees is trade-implied: the Up ask = the last taker buy of Up (or 1 - the last taker sell of
            Down), the Up bid likewise, from completed seconds only, at most 10 s old, missing when crossed. A buy fills
            only against real taker trades printed at or inside its limit in the 1 s after it arrives, at most
            `participation` of their size, at their prices. Spikes and 0.5-s rules see 1-s data.
"""
from __future__ import annotations

import bisect
import copy
import gzip
import json
import math
import os
import sys
import tempfile
import threading
import time as _time
import types
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
UI = os.path.join(HERE, "..", "..", "app")


# ============================================================ isolation (before any live module is imported)
class Clock:
    def __init__(self, t=0.0):
        self.now = float(t)

    def __call__(self):
        return self.now


CLOCK = Clock()


class _TimeShim(types.ModuleType):
    """time module with time() answered by the simulated clock; sleep is a no-op; everything else is the real module."""

    def __init__(self):
        super().__init__("time")

    def time(self):
        return CLOCK.now

    def sleep(self, s):
        return None

    def __getattr__(self, k):
        return getattr(_time, k)


TIME = _TimeShim()


def _no_network(*a, **k):
    raise RuntimeError("live_harness: network is disabled in the replay")


class _Account(types.ModuleType):
    """Stand-in for app/account.py: no key, no signer, answers from the simulated ledger."""
    API = "sim://account"
    KEYFILE = "/nonexistent"
    SHADOW = False  # account.SHADOW (the paper-only shadow copy, 2026-12-11): the replay is never that copy

    def __init__(self):
        super().__init__("account")
        self.ledger = None

    def configured(self):
        return True

    def forget_reads(self):  # account.forget_reads (shared reads, 2026-12-11): the simulated ledger is always fresh
        pass

    def read(self, what, now_ms=None):
        if self.ledger is None:
            return 503, b"{}"
        if what == "balance":
            return 200, json.dumps({"balances": [{"currentBalance": round(self.ledger.cash, 2)}]}).encode()
        if what == "positions":
            return 200, json.dumps({"positions": self.ledger.positions()}).encode()
        return 404, b"{}"

    def _load(self):
        raise RuntimeError("live_harness: no key in the replay")

    def sign(self, *a, **k):
        raise RuntimeError("live_harness: no signer in the replay")


ACCOUNT = _Account()


def install():
    """Import the live modules with the stand-ins in place. Idempotent."""
    if "mgauto" in sys.modules and getattr(sys.modules["mgauto"], "_HARNESS", False):
        return sys.modules["mgauto"], sys.modules["trade"], sys.modules["journal"], sys.modules["s2live"]
    # features._no_order_path installs raising stubs for account/journal/trade (and an mgauto bound to them) when the
    # hand-ported replay is imported in the same process: drop them all and import the live modules fresh
    for name in ("account", "journal", "trade", "mgauto", "s2live", "autotune"):
        sys.modules.pop(name, None)
    sys.modules["account"] = ACCOUNT
    urllib.request.urlopen = _no_network
    if UI not in sys.path:
        sys.path.insert(0, UI)
    import journal  # noqa: E402
    import trade  # noqa: E402
    import mgauto  # noqa: E402
    import s2live  # noqa: E402
    for m in (journal, trade, mgauto, s2live):
        m.time = TIME
    mgauto._HARNESS = True
    return mgauto, trade, journal, s2live


# ============================================================ market data
FEE_US = 0.085      # the fee every real Polymarket US fill matched (mgauto.REAL_FEE); the strategy trades US


class TapeWindow:
    """One International window from the trade tape. trades: [[ts, outcome 0/1, 'B'/'S', price, size], ...]."""
    QUOTE_MAX_AGE = 10.0

    def __init__(self, start, ptb, winner, trades, lag=0):
        self.start, self.ptb, self.winner = int(start), ptb, winner
        self.kind, self.lag = "tape", lag
        # the data-api stamps a trade with its Polygon BLOCK time, which trails the match by a few seconds (measured
        # 2026-12-02: the tape's price moves follow Binance BTC by 3-4 s on every day checked). Unshifted, the replay would
        # see BTC before the market did and buy prices that were already gone. `lag` moves every print back to its match.
        if lag:
            trades = [[ts - lag, o, sd, p, z] for ts, o, sd, p, z in trades]
        # per second (relative to start, -120 .. 300): Up-ask and Up-bid evidence, and fill liquidity
        ask_t, ask_p, bid_t, bid_p = [], [], [], []
        self.sec = {}
        for ts, o, sd, p, z in trades:
            if not (0 < p < 1) or z <= 0:
                continue
            up_px = p if o == 0 else 1 - p
            # a taker BUY of Up or SELL of Down hit the Up ASK side; a taker SELL of Up or BUY of Down hit the Up BID side
            hits_ask = (o == 0 and sd == "B") or (o == 1 and sd == "S")
            (ask_t if hits_ask else bid_t).append(ts)
            (ask_p if hits_ask else bid_p).append(up_px)
            self.sec.setdefault(ts, []).append(("ask" if hits_ask else "bid", up_px, z))
        self.ask_t, self.ask_p, self.bid_t, self.bid_p = ask_t, ask_p, bid_t, bid_p
        self.n_trades = len(trades)

    def _last(self, ts, px, now):
        # a trade stamped second S is known only once that second is over (S + 1 <= now)
        i = bisect.bisect_right(ts, math.floor(now) - 1) - 1
        if i < 0 or now - (ts[i] + 1) > self.QUOTE_MAX_AGE:
            return None, None
        return px[i], now - (ts[i] + 1)

    def top(self, now):
        a, aa = self._last(self.ask_t, self.ask_p, now)
        b, ba = self._last(self.bid_t, self.bid_p, now)
        if a is not None and b is not None and b >= a:
            return None, None            # crossed: the two prints are from different moments; no quote, not a guess
        return b, a

    def fill(self, arr, side, action, limit, qty, participation):
        """Real prints in the 1 s after arrival that our IOC could have matched. -> (qty, avg side-price)."""
        want_up_side = "ask" if (side == "Up") == (action == "BUY") else "bid"
        got, notional = 0.0, 0.0
        for s_ in (math.ceil(arr), math.ceil(arr) + 1):
            for kind, up_px, z in self.sec.get(s_, ()):
                if kind != want_up_side:
                    continue
                px = up_px if side == "Up" else 1 - up_px
                ok = px <= limit + 1e-9 if action == "BUY" else px >= limit - 1e-9
                if not ok:
                    continue
                take = min(qty - got, participation * z)
                if take <= 0:
                    break
                got += take
                notional += take * px
        return (round(got, 4), notional / got) if got > 0 else (0.0, None)


class BookWindow:
    """One International window from the poly5m-ticks recorder (data.Window): real top of book, no size."""

    def __init__(self, w):
        self.w, self.start, self.ptb, self.winner = w, w.start, w.strike, w.winner
        self.kind = "book"

    def top(self, now):
        b, a, age = self.w.book_at(int(now * 1000))
        if b is None or age > 30_000:
            return None, None
        return b, a

    def fill(self, arr, side, action, limit, qty, participation):
        b, a = self.top(arr)
        if b is None:
            return 0.0, None
        if action == "BUY":
            px = a if side == "Up" else 1 - b
            return (qty, px) if px <= limit + 1e-9 and 0 < px < 1 else (0.0, None)
        px = b if side == "Up" else 1 - a
        return (qty, px) if px >= limit - 1e-9 and 0 < px < 1 else (0.0, None)


class Spot:
    """BTC ticks (ms, price) shifted onto the window's Chainlink target scale: offset = priceToBeat minus the spot's 60-s
    average before the open (known at the open, as the live app_basis is). Binance BTCUSDT sits ~$100 under USD, which the
    live +/- $100 basis clamp would otherwise throw away."""

    def __init__(self, btc):
        self.btc = btc
        self.offset = 0.0

    def set_window(self, start, ptb):
        t = self.btc.window_ticks((start - 60) * 1000, start * 1000)
        self.offset = (ptb - sum(p for _, p in t) / len(t)) if (t and ptb) else None
        return self.offset

    def ticks(self, now_ms, back_ms=200_000):
        return [(m, p + (self.offset or 0.0)) for m, p in self.btc.window_ticks(now_ms - back_ms, now_ms)]

    def candles(self, now):
        """Coinbase /candles?granularity=60 shape: [[time, low, high, open, close, volume]] newest first, the minute in
        progress included (from ticks seen so far)."""
        out = []
        cur = int(now // 60 * 60)
        for c in self.btc.candles_between(cur - 70 * 60, cur):   # Auto reads at most 61 closes; Coinbase sends 300
            if c[0] < cur:
                out.append([c[0], c[1] + self.offset, c[2] + self.offset, c[3] + self.offset, c[4] + self.offset, 0.0])
        part = self.btc.window_ticks(cur * 1000, int(now * 1000))
        if part:
            ps = [p + self.offset for _, p in part]
            out.append([cur, min(ps), max(ps), ps[0], ps[-1], 0.0])
        return sorted(out, key=lambda r: -r[0])


class CbFeed:
    """cbstream.Feed stand-in: snapshot(now_ms) -> the last ~200 s of ticks."""

    def __init__(self, spot):
        self.spot = spot

    def snapshot(self, now_ms=None):
        return self.spot.ticks(now_ms)


# ============================================================ the simulated exchange
class Ledger:
    def __init__(self, cash, journal):
        self.cash, self.j = float(cash), journal
        self.min_cash = self.cash

    def positions(self):
        out = {}
        evs = self.j._events()
        slugs = {e["slug"] for e in evs if e.get("ev") == "fill" and e.get("book") == "real"}
        for slug in slugs:
            w = self.j.window_real(slug, exclude=())
            if self.j_result(slug, evs):
                continue
            net = (w["legs"].get("Up") or 0) - (w["legs"].get("Down") or 0)
            out[slug] = {"netPosition": str(round(net, 4)), "cost": str(round(w["usd"], 2)), "realized": str(round(w["sold"], 2))}
        return out

    @staticmethod
    def j_result(slug, evs):
        return any(e.get("ev") == "result" and e.get("slug") == slug for e in evs)


class Sim:
    """One simulation: settings, a data source per window, the live Auto and S2, the exchange."""

    def __init__(self, settings, start_cash=500.0, latency_ms=500, participation=0.5, fee=FEE_US, veto=None,
                 step=0.25, s2=True, workdir=None):
        self.M, self.T, self.J, self.S2 = install()
        self.wd = workdir or tempfile.mkdtemp(prefix="live_harness_")
        self.settings_path = os.path.join(self.wd, "settings.json")
        with open(self.settings_path, "w") as f:
            json.dump(dict(settings, plan=self.T.SETTINGS_PLAN), f)
        self.T.SETTINGS_FILE = self.settings_path
        self.T.ORDER_LOG = None
        self.J.FILE = os.path.join(self.wd, "journal.jsonl")
        self.events = []
        self._patch_journal()
        self._patch_settings()
        self._patch_autotune()
        self.T._meta_cache.clear()
        self.T._seen.clear()
        self.T._last_order[0] = 0.0
        self.ledger = Ledger(start_cash, self.J)
        ACCOUNT.ledger = self.ledger
        self.latency, self.part, self.fee = latency_ms / 1000.0, participation, fee
        self.veto = veto or (lambda sim, req, side, action: None)
        self.step_s, self.with_s2 = step, s2
        self.win = None
        self.spot = None
        self.windows = {}
        self.orders = []
        self.errors = {}
        self.results = []
        self.M._get = self.route
        self.T._get = self.route
        self.T._post = self.post
        self.auto = None
        self.s2 = None

    # -- journal in memory (the file-cache re-reads the whole file on every append: O(n^2) over months)
    def _patch_journal(self):
        J, sim = self.J, self

        def _events():
            return sim.events          # append-only between rotations; nothing in the live code mutates the list it reads

        def _append(rec):
            sim.events.append(rec)
        J._events = _events
        J._append = _append
        # window_real is called ~3,000 times a window with the same answer between fills: memoise on the journal's length
        orig_wr = getattr(J, "_window_real_orig", None) or J.window_real
        J._window_real_orig = orig_wr
        memo = {}

        def window_real(slug, events=None, exclude=("s2", "coinauto"), only=None, book=None):
            if events is not None:
                return orig_wr(slug, events, exclude, only, book)
            key = (slug, tuple(exclude or ()), only, book, len(sim.events), id(sim.events))
            r = memo.get(key)
            if r is None:
                if len(memo) > 5000:
                    memo.clear()
                r = memo[key] = orig_wr(slug, sim.events, exclude, only, book)
            return dict(r, legs=dict(r["legs"]))
        J.window_real = window_real

    # -- settings read from disk once per write (the live code re-reads the file ~600 times a window)
    def _patch_settings(self):
        T = self.T
        orig_s = getattr(T, "_settings_orig", None) or T.settings
        orig_w = getattr(T, "_write_orig", None) or T._write
        T._settings_orig, T._write_orig = orig_s, orig_w
        cache = []

        def settings():
            if not cache:
                cache.append(orig_s())
            out = dict(cache[0])
            for k, v in out.items():
                if isinstance(v, (dict, list)):
                    out[k] = copy.deepcopy(v)
            return out

        def _write(s):
            cache.clear()
            return orig_w(s)
        T.settings, T._write = settings, _write

    # -- autotune: the live pick runs in a thread for ~3 s of wall time; here it runs at once on the simulated clock, so a
    #    run is repeatable (a real thread would land its save at a different simulated second every run)
    @staticmethod
    def _patch_autotune():
        import autotune

        class _SyncThread:
            def __init__(self, target=None, args=(), kwargs=None, **_):
                self.f, self.a, self.k = target, args, kwargs or {}

            def start(self):
                self.f(*self.a, **self.k)
        autotune.threading = types.SimpleNamespace(Thread=_SyncThread, Lock=threading.Lock)

    def rotate(self):
        cut = CLOCK.now - 2.5 * 86400
        if self.events and self.events[0].get("at", 0) < cut:
            self.events = [e for e in self.events if e.get("at", 0) >= cut]

    # -- the network, routed to the data
    def route(self, url, timeout=None):
        if "/candles" in url:
            return self.spot.candles(CLOCK.now)
        if "/ticker" in url:
            t = self.spot.ticks(int(CLOCK.now * 1000), 5000)
            return {"price": str(t[-1][1])} if t else {}
        w = self.win
        if w is None:
            return {}
        b, a = w.top(CLOCK.now)
        if "/book" in url:
            lv = lambda px: [{"px": f"{px:.3f}", "qty": "1000000"}] if px is not None else []   # noqa: E731 - size unknown
            return {"marketData": {"bids": lv(b), "offers": lv(a)}}
        if "/bbo" in url:
            return {"marketData": {"bestBidQuote": b, "bestAskQuote": a}}
        if "/market/slug/" in url:
            return {"market": {"assetPriceTerms": {"priceToBeat": w.ptb if CLOCK.now >= w.start else None},
                               "bestBidQuote": b, "bestAskQuote": a, "orderPriceMinTickSize": 0.01, "minimumTradeQty": 1}}
        return {}

    # -- the order path
    def post(self, path, body):
        side = "Up" if body["outcomeSide"] == "OUTCOME_SIDE_YES" else "Down"
        action = "BUY" if body["action"] == "ORDER_ACTION_BUY" else "SELL"
        wire = float(body["price"]["value"])
        limit = wire if side == "Up" else 1 - wire
        qty = float(body["quantity"])
        arr = CLOCK.now + self.latency
        q, px = self.win.fill(arr, side, action, limit, qty, self.part) if self.win else (0.0, None)
        q = math.floor(q * 100) / 100
        rec = {"at": CLOCK.now, "start": self.win.start if self.win else None, "side": side, "action": action, "qty": qty,
               "limit": round(limit, 4), "filled": q, "px": None if px is None else round(px, 4)}
        self.orders.append(rec)
        if q <= 0:
            return 200, {"id": f"sim-{len(self.orders)}", "executions": [{"type": "EXECUTION_TYPE_CANCELED", "order": {"state": "ORDER_STATE_EXPIRED"}}]}
        fee = self.fee * q * px * (1 - px)
        if action == "BUY":
            self.ledger.cash -= q * px + fee
        else:
            self.ledger.cash += q * px - fee
        self.ledger.min_cash = min(self.ledger.min_cash, self.ledger.cash)
        yes_px = px if side == "Up" else 1 - px
        return 200, {"id": f"sim-{len(self.orders)}", "executions": [{
            "type": "EXECUTION_TYPE_FILL", "lastShares": str(q), "lastPx": f"{yes_px:.6f}", "commissionNotionalCollected": str(round(fee, 6)),
            "order": {"state": "ORDER_STATE_FILLED"}}]}

    # -- variant vetoes act like a server gate: trade.place raises Refused, which the live code already handles
    def _wrap_place(self):
        T, sim = self.T, self
        orig = getattr(T, "_place_orig", None) or T.place
        T._place_orig = orig

        def place(req):
            why = sim.veto(sim, req, req.get("side"), req.get("action"))
            if why:
                sim.errors[f"veto: {why}"] = sim.errors.get(f"veto: {why}", 0) + 1
                raise T.Refused(why)
            return orig(req)
        T.place = place

    # -- run
    def start(self, spot):
        self.spot = spot
        self.auto = self.M.Auto(clock=CLOCK, cb=CbFeed(spot))
        self.auto.notify = None
        self.s2 = self.S2.Runner(clock=CLOCK, cb=CbFeed(spot)) if self.with_s2 else None
        self._wrap_place()

    def run_window(self, w):
        self.win = w
        self.windows[w.start] = w
        off = self.spot.set_window(w.start, w.ptb)
        if off is None:
            self.results.append({"start": w.start, "skipped": "no spot before the open"})
            return
        self.rotate()
        t = w.start + self.step_s
        end = w.start + self.M.SEC
        while t < end:
            CLOCK.now = t
            for name, fn in (("auto", self.auto.step), ("s2", self.s2.step if self.s2 else None)):
                if fn is None:
                    continue
                try:
                    fn()
                except Exception as e:  # noqa: BLE001 - counted and reported, never hidden
                    k = f"{name}: {type(e).__name__}: {str(e)[:80]}"
                    self.errors[k] = self.errors.get(k, 0) + 1
            t = round(t + self.step_s, 4)
        CLOCK.now = end + 1
        self.settle(w)

    def settle(self, w):
        slug = self.M.slug_for(w.start)
        per = {}
        for strat in ("martingale_all", "s2"):
            ww = self.J.window_real(slug, exclude=("s2", "coinauto")) if strat == "martingale_all" else self.J.window_real(slug, only="s2")
            pnl = None
            if w.winner:
                pnl = (ww["legs"].get(w.winner) or 0) + ww["sold"] - ww["usd"] - ww["fee"]
            per[strat] = {"pnl": None if pnl is None else round(pnl, 4), "usd": ww["usd"], "fee": ww["fee"], "n": ww["n"],
                          "legs": ww["legs"]}
        allw = self.J.window_real(slug, exclude=())
        if w.winner:
            self.ledger.cash += allw["legs"].get(w.winner) or 0.0
            try:
                self.J.add_result(slug, w.winner, src="sim", at=CLOCK.now)
            except Exception as e:  # noqa: BLE001
                self.errors[f"result: {e}"] = self.errors.get(f"result: {e}", 0) + 1
        self.results.append({"start": w.start, "winner": w.winner, "kind": w.kind, "cash": round(self.ledger.cash, 2), **per})


# ============================================================ variants the owner asked for (2026-12-02 08:59Z)
def _switch_ctx(sim, req, side, action):
    """(is_switch, n_switches_so_far, seconds_into_window, lead_bps) for a martingale-side buy."""
    if action != "BUY" or req.get("strategy") in ("s2", "coinauto"):
        return False, 0, None, None
    slug = req.get("slug")
    buys = [e for e in sim.events if e.get("ev") == "fill" and e.get("book") == "real" and e.get("slug") == slug
            and e.get("action") == "BUY" and e.get("strategy") not in ("s2", "coinauto")]
    if not buys:
        return False, 0, None, None
    n_sw, prev = 0, buys[0]["side"]
    for e in buys[1:]:
        if e["side"] != prev:
            n_sw += 1
        prev = e["side"]
    w = sim.win
    t = CLOCK.now - w.start
    tk = sim.spot.ticks(int(CLOCK.now * 1000), 5000)
    lead = (tk[-1][1] / w.ptb - 1) * 1e4 if tk and w.ptb else None
    return side != prev, n_sw, t, lead


def veto_one_switch(sim, req, side, action):
    """One switch a window: a buy on the side opposite our last buy is refused once the window has switched once."""
    sw, n, _, _ = _switch_ctx(sim, req, side, action)
    return "one switch a window" if sw and n >= 1 else None


LATE_SWITCH_FROM, NEAR_BPS = 240.0, 10.0


def veto_no_late_near(sim, req, side, action):
    """No switch in the last minute (from 4:00) while BTC is within 10 bps of the target."""
    sw, _, t, lead = _switch_ctx(sim, req, side, action)
    if sw and t is not None and t >= LATE_SWITCH_FROM and (lead is None or abs(lead) < NEAR_BPS):
        return "no switch near the target after 4:00"
    return None


def veto_both(sim, req, side, action):
    return veto_one_switch(sim, req, side, action) or veto_no_late_near(sim, req, side, action)


VARIANTS = {"live": None, "one_switch": veto_one_switch, "no_late_near_switch": veto_no_late_near,
            "one_switch_and_no_late_near": veto_both}


# ============================================================ loaders for the six-month tape
def measure_lag(path, btc, max_lag=10):
    """Seconds by which the day's tape trails BTC: the lag L maximising corr(change in the Up price at second t, change in
    BTC at t - L) over the day's in-window seconds. Integer seconds; ties go to the smaller lag."""
    px = {}
    for m, p in zip(btc.ms, btc.px):
        px[(m - 999) // 1000] = p
    up = {}
    with gzip.open(path, "rt") as fh:
        for line in fh:
            r = json.loads(line)
            acc = {}
            for ts, o, sd, p, z in r["t"]:
                if r["s"] <= ts < r["s"] + 280 and 0 < p < 1 and z > 0:
                    a = acc.setdefault(ts, [0.0, 0.0])
                    a[0] += (p if o == 0 else 1 - p) * z
                    a[1] += z
            for ts, (n, z) in acc.items():
                up[ts] = n / z
    best, best_c, table = 0, -2.0, {}
    for L in range(0, max_lag + 1):
        xs, ys = [], []
        for t in up:
            if t - 1 in up and (t - L) in px and (t - L - 1) in px:
                ys.append(up[t] - up[t - 1])
                xs.append(px[t - L] - px[t - L - 1])
        n = len(xs)
        if n < 100:
            continue
        mx, my = sum(xs) / n, sum(ys) / n
        vx = sum((a - mx) ** 2 for a in xs)
        vy = sum((b - my) ** 2 for b in ys)
        c = sum((a - mx) * (b - my) for a, b in zip(xs, ys)) / math.sqrt(vx * vy) if vx > 0 and vy > 0 else 0.0
        table[L] = round(c, 4)
        if c > best_c + 1e-12:
            best, best_c = L, c
    return best, table


def load_tape_day(path, index, lag=0):
    """-> [TapeWindow] for one day file; index: start -> index row (ptb, win)."""
    out = []
    with gzip.open(path, "rt") as fh:
        for line in fh:
            r = json.loads(line)
            ix = index.get(r["s"]) or {}
            win = {0: "Up", 1: "Down"}.get(ix.get("win"))
            out.append(TapeWindow(r["s"], ix.get("ptb"), win, r["t"], lag=lag))
    return sorted(out, key=lambda w: w.start)


def load_index(path):
    out = {}
    with open(path) as fh:
        for line in fh:
            r = json.loads(line)
            out[r["s"]] = r
    return out
