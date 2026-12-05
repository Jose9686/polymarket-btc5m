"""Whole-system replay: runs the LIVE server Auto (app/mgauto.py, class Auto, step() as the live loop calls it)
on recorded windows, with fake exchange / journal / account modules, a fake clock, and every window in order so that
earlier bets change later sizing (balance %, WOD score, profit lock, day stops, auto-tune, wc_hist, late halt).

the owner, 2026-12-02: "whenever we test out new rules it's with the whole system" and "test out all of the ideas I had this
week as a system". RESEARCH ONLY: no network, no key, nothing is sent anywhere.

Execution model (stated, not hidden):
  * Auto.step() runs every DT seconds of fake time (live: 0.15 s). It sees the book and the BTC ticks received at or
    before now.
  * An order fills LAT seconds later at the recorded top of book (BUY at the ask, SELL at the bid; Down = 1 - Up),
    IOC, only inside its limit, for the whole quantity (no depth model: the thin recorder has no sizes).
  * Fee 0.0695 x q x p x (1 - p) on every fill (Polymarket US, measured on 616 real fills). The possible 70% API rebate
    is reported after the fact (fees x 0.3), it does not change decisions.
  * Server gates kept: one order a second, daily loss lock (daily_loss, hard floor 2x), max_usd per order, the window's
    Max stake (at-risk after the buy, 0.085 fee as trade.py), no entry in the last 5 s, the day stop (mg_ystop).
  * S2 is simulated here from its written rule (s2live.py: 2:00-4:30, 15 bps, 95-98c, $2 or 2% of balance, $10 day cap,
    3 losses stop), as its own bet, reported separately.
"""
import bisect
import json
import math
import os
import sys
import types
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

HERE = os.path.dirname(os.path.abspath(__file__))
UI = os.path.join(HERE, "..", "..", "app")
sys.path.insert(0, UI)

TZ = ZoneInfo("America/Chicago")
FEE_K = 0.0695
CLK = [0.0]


class Refused(Exception):
    pass


def fin(x):
    return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)


def day_of(ts):
    return datetime.fromtimestamp(ts, TZ).strftime("%Y-%m-%d")


def r2(x):
    return round(x + 1e-12, 2)


# ------------------------------------------------------------------ run state (one per process run)
class Run:
    def __init__(self, S, data, lat=0.5, bal=500.0, extra=None):
        self.S = dict(S)
        self.D = data
        self.lat = lat
        self.cash = bal
        self.start_bal = bal
        self.events = {}            # slug -> [fill events]
        self.closed = []            # settled bet rows {book, pnl, closed_at, strategy}
        self.last_order = -9.0
        self.wins = {}              # start -> per-window record
        self.extra = extra or {}
        self.cur = None             # current Window
        self.refusals = {}

    # ---- book
    def book(self, ms):
        w = self.cur
        if w is None:
            return None, None
        i = bisect.bisect_right(w.q_ms, ms) - 1
        if i < 0 or ms - w.q_ms[i] > 30000:
            return None, None
        return w.bid[i], w.ask[i]


R = None
AUTO = [None]


# ------------------------------------------------------------------ fake modules
def _num(x):
    try:
        v = float(x)
        return v if math.isfinite(v) else None
    except (TypeError, ValueError):
        return None


def window_real(slug, events=None, exclude=("s2", "coinauto"), only=None):
    legs, usd, fee, sold, n, last, tap_sold = {}, 0.0, 0.0, 0.0, 0, 0.0, 0.0
    for e in (events if events is not None else R.events.get(slug, ())):
        if e.get("slug") != slug:
            continue
        if (only is not None and e.get("strategy") != only) or (only is None and e.get("strategy") in exclude):
            continue
        q = e.get("qty") or 0
        if e.get("action") == "BUY":
            legs[e["side"]] = legs.get(e["side"], 0) + q
            usd += e.get("usd") or 0; fee += e.get("fee") or 0; n += 1; last = max(last, e.get("at") or 0)
        else:
            legs[e["side"]] = max(0.0, legs.get(e["side"], 0) - q)
            sold += (e.get("usd") or 0) - (e.get("fee") or 0)
    return {"legs": {k: round(v, 4) for k, v in legs.items() if v > 1e-9}, "usd": round(usd, 2), "fee": round(fee, 2),
            "sold": round(sold, 2), "n": n, "last_at": last, "tap_sold_at": tap_sold}


def window_at_risk_after(slug, side, qty, cost):
    w = window_real(slug)
    res = {sd: w["legs"].get(sd, 0) + w["sold"] - w["usd"] - w["fee"] - cost + (qty if sd == side else 0) for sd in ("Up", "Down")}
    return round(max(0.0, -min(res.values())), 2)


def _events():
    out = []
    if R.cur is not None:
        for st in (R.cur.start - 300, R.cur.start):
            out += R.events.get(slug_for(st), [])
    return out


def today(limit, now=None, rows=None, reset_at=False, hard=None):
    now = now if now is not None else CLK[0]
    d = day_of(now)
    closed = [b for b in R.closed if day_of(b["closed_at"]) == d]
    day_pnl = round(sum(b["pnl"] for b in closed), 2)
    by = {}
    for b in closed:
        x = by.setdefault(b["strategy"], {"pnl": 0.0, "n": 0, "won": 0})
        x["pnl"] += b["pnl"]; x["n"] += 1; x["won"] += b["pnl"] > 0
    hl = (float(hard) if fin(hard) and hard > 0 else 2.0 * limit) if limit and limit > 0 else 0.0
    return {"day": d, "limit": limit, "hard_limit": hl,
            "real": {"pnl": day_pnl, "day_pnl": day_pnl, "locked": bool(limit and day_pnl <= -limit + 1e-9),
                     "hard_locked": bool(hl and day_pnl <= -hl + 1e-9), "by_strategy": by}}


def slug_for(start):
    return f"cpc-btc-updown-5m-{datetime.utcfromtimestamp(start).strftime('%Y-%m-%d-%H%Mz')}"


journal = types.ModuleType("journal")
journal.FILE = None
journal._events = _events
journal.window_real = window_real
journal.window_at_risk_after = window_at_risk_after
journal.today = today
journal.day_of = day_of
journal.bets = lambda now=None: list(R.closed)
journal.Refused = Refused

account = types.ModuleType("account")
account.configured = lambda: True


def _acct_read(kind):
    if kind == "balance":
        return 200, json.dumps({"balances": [{"currentBalance": R.cash}]})
    if kind == "positions":
        return 200, json.dumps({"positions": {}})
    return 404, "{}"


account.read = _acct_read

trade = types.ModuleType("trade")
trade.GATEWAY = ""
trade.Refused = Refused
trade._num = _num
trade.FEE_COEF = 0.06
trade.ORDER_LOG = None
trade.settings = lambda: R.S


def _save(new):
    R.S.update(new)
    return R.S


trade.save_settings = _save


def _fetch_top(slug):
    return R.book(int(CLK[0] * 1000))


trade.fetch_top = _fetch_top


def _floor(x, step=0.01):
    return math.floor(x / step + 1e-9) * step


def _quote(req):
    s = R.S
    side, action = req["side"], req["action"]
    bid, ask = R.book(int(CLK[0] * 1000))
    plan = {"qty": 0.0}
    if bid is None or ask is None:
        plan["why_none"] = "no book"
        return {"live": True, "plan": plan}
    if action == "BUY":
        best = ask if side == "Up" else round(1 - bid, 4)
        usd = min(float(req["usd"]), s["max_usd"])
        if not 0 < best < 1:
            plan["why_none"] = "no offer"
            return {"live": True, "plan": plan}
        lim = min(0.99, _floor(best + s["slip"] / 100 + 1e-9))
        qty = _floor(usd / lim)
        plan = {"qty": round(qty, 2), "limit": round(lim, 2), "best": best, "avg": best}
        if qty <= 0:
            plan["why_none"] = "too small"
    else:
        best = bid if side == "Up" else round(1 - ask, 4)
        held = (window_real(req["slug"])["legs"].get(side) or 0)
        if req.get("usd") is not None:
            want = min(held, float(req["usd"]) / best) if best > 0 else 0
        else:
            want = held * float(req.get("pct", 100)) / 100
        want = _floor(want)
        lim = max(0.01, round(math.ceil((best - s["slip"] / 100) * 100 - 1e-9) / 100, 2))
        plan = {"qty": round(want, 2), "limit": lim, "best": best}
        if want <= 0 or best <= 0:
            plan = {"qty": 0.0, "why_none": "nothing held / no bid"}
    return {"live": True, "plan": plan, "settings": s}


trade.quote = _quote


def _place(req):
    s, now = R.S, CLK[0]
    slug, side, action = req["slug"], req["side"], req["action"]
    qty, limit = float(req["qty"]), float(req["limit"])
    strat = req.get("strategy")
    w = R.cur
    if now - R.last_order < 1.0:
        raise Refused("one order a second; wait a moment")
    if action == "BUY":
        t = today(s.get("daily_loss") or 0.0, now, hard=s.get("daily_hard_loss"))
        if t["real"]["hard_locked"] or t["real"]["locked"]:
            R.refusals["daily_loss"] = R.refusals.get("daily_loss", 0) + 1
            raise Refused("daily loss limit hit")
        if strat not in ("s2", "coinauto") and s.get("mg_ystop") is True:
            lim, tp = ystop(s, now)
            if lim is not None and tp <= -lim + 1e-9:
                R.refusals["ystop"] = R.refusals.get("ystop", 0) + 1
                raise Refused("day stop")
        if qty * limit > s["max_usd"] + 0.005:
            R.refusals["max_usd"] = R.refusals.get("max_usd", 0) + 1
            raise Refused("over max per order")
        if now > w.start + 295 or now < w.start:
            raise Refused("last 5 s")
        if strat == "martingale" and R.extra.get("wod_block"):
            st = getattr(AUTO[0], "wodst", None) or {}
            if st.get("slug") == slug and st.get("trip"):
                R.refusals["wod_block"] = R.refusals.get("wod_block", 0) + 1
                raise Refused("WOD block")
        if strat == "martingale" and req.get("rule") == "edge" and R.extra.get("prewin_skip") and R.cur.start in R.skip_starts:
            R.refusals["prewin_skip"] = R.refusals.get("prewin_skip", 0) + 1
            raise Refused("pre-window spike skip")
        if R.extra.get("whale") and strat in ("martingale", "late"):
            flow = whale_flow(side, int(now * 1000))
            mode = R.extra["whale"]
            if (mode == "veto" and flow < -1e-9) or (mode == "confirm" and flow <= 1e-9):
                R.refusals["whale_" + mode] = R.refusals.get("whale_" + mode, 0) + 1
                raise Refused("whales")
        if R.extra.get("no_buy_after4") and req.get("rule") in ("recovery", "rebalance") and now - w.start > 240:
            R.refusals["no_buy_after4"] = R.refusals.get("no_buy_after4", 0) + 1
            raise Refused("no switches or bot buys after 4:00")
        if R.extra.get("late_near_sec") and req.get("rule") == "recovery" and now - w.start > 300 - R.extra["late_near_sec"]:
            a = AUTO[0]
            tk = a.ticks
            if tk and fin(R.cur_strike) and R.cur_strike > 0:
                px = tk[-1][1] + (a.basis.get(w.start, 0.0) or 0.0)
                if abs(px / R.cur_strike - 1) * 1e4 < R.extra.get("late_near_bps", 2.0):
                    R.refusals["late_near"] = R.refusals.get("late_near", 0) + 1
                    raise Refused("no late switch near the target")
        if R.extra.get("freeze") and strat in ("martingale", "late") and window_real(slug)["n"]:
            a = AUTO[0]
            c = M.chop_count(a.ticks, a.basis.get(w.start, 0.0), R.cur_strike, w.start, now)
            if c >= (M.chop_of(s) or 3):
                R.refusals["freeze"] = R.refusals.get("freeze", 0) + 1
                raise Refused("chop freeze")
        if R.extra.get("auto_chop_k") and strat == "martingale" and req.get("rule") in ("edge", "instant"):
            st0 = R.cur.start
            h = [n for t, n in getattr(AUTO[0], "wc_hist", []) if fin(t) and st0 - 1500 <= t < st0]
            if sum(h) >= R.extra["auto_chop_k"]:
                R.refusals["auto_chop_skip"] = R.refusals.get("auto_chop_skip", 0) + 1
                raise Refused("choppy: skip the window")
        if R.extra.get("rec_flat") and req.get("rule") == "recovery":
            first = [e["usd"] for e in R.events.get(slug, []) if e["strategy"] == "martingale" and e["action"] == "BUY"]
            if first:
                cap_usd = R.extra["rec_flat"] * first[0]
                if qty * limit > cap_usd:
                    qty = math.floor(cap_usd / limit * 100) / 100
                    R.refusals["rec_flat_cut"] = R.refusals.get("rec_flat_cut", 0) + 1
                    if qty <= 0:
                        raise Refused("flat recovery")
        if R.extra.get("steps_cap") and strat == "martingale":
            nb = sum(1 for e in R.events.get(slug, []) if e["strategy"] == "martingale" and e["action"] == "BUY")
            if nb >= int(s.get("mg_steps") or 99):
                R.refusals["steps_cap"] = R.refusals.get("steps_cap", 0) + 1
                raise Refused("max steps")
        mx = s.get("mg_max")
        if fin(mx) and mx > 0 and strat not in ("s2", "coinauto"):
            cost = qty * limit + 0.085 * qty * limit * (1 - limit)
            if window_at_risk_after(slug, side, qty, cost) > mx + 0.01:
                R.refusals["max_stake"] = R.refusals.get("max_stake", 0) + 1
                raise Refused("over max stake")
    R.last_order = now
    arr = int((now + R.lat) * 1000)
    bid, ask = R.book(arr)
    out = {"filled": 0.0, "avg": None, "usd": 0.0, "error": None}
    if bid is None:
        out["error"] = "no book"
        return out
    if action == "BUY":
        px = ask if side == "Up" else 1 - bid
        ok = 0 < px <= limit + 1e-9
    else:
        px = bid if side == "Up" else 1 - ask
        ok = 0 < px < 1 and px >= limit - 1e-9
    if not ok:
        out["error"] = "expired: the price moved"
        return out
    px = round(px, 4)
    f = FEE_K * qty * px * (1 - px)
    usd = qty * px
    ev = {"ev": "fill", "book": "real", "slug": slug, "strategy": strat, "rule": req.get("rule"), "side": side, "action": action,
          "qty": qty, "avg": px, "usd": round(usd, 4), "fee": round(f, 4), "at": now, "auto": True, "t": now - w.start}
    sp = getattr(AUTO[0], "_spike_now", None) if AUTO else None
    if req.get("rule") == "recovery" and sp and abs(sp[0] - now) < 1.5 and sp[1] == side:
        ev["spike"] = True
    R.events.setdefault(slug, []).append(ev)
    R.cash += (-usd - f) if action == "BUY" else (usd - f)
    return {"filled": qty, "avg": px, "usd": round(usd, 2), "error": None}


trade.place = _place


def whale_flow(side, now_ms, look_ms=30000, min_usd=200.0):
    """Net $ of whale taker trades (one trade >= $200, the top 1% on this book) toward `side` over the last 30 s, from the
    recorded trade tape only (no wallet ids: the wallet-rating signal cannot be replayed on this data)."""
    tr = R.cur.trades
    if not tr:
        return 0.0
    j = bisect.bisect_right(R.cur_tr_ms, now_ms)
    i = bisect.bisect_left(R.cur_tr_ms, now_ms - look_ms)
    tok = "U" if side == "Up" else "D"
    f = 0.0
    for ms, tk, ts, p, z in tr[i:j]:
        usd = p * z
        if usd < min_usd:
            continue
        toward = (tk == tok) == (ts == "BUY")
        f += usd if toward else -usd
    return f


def ystop(s, now):
    """trade.ystop: half of yesterday's non-S2 profit, never under $10, never looser than the Daily loss box."""
    skip = ("s2", "coinauto")
    yd, td = day_of(now - 86400), day_of(now)
    yp = sum(b["pnl"] for b in R.closed if day_of(b["closed_at"]) == yd and b["strategy"] not in skip)
    tp = sum(b["pnl"] for b in R.closed if day_of(b["closed_at"]) == td and b["strategy"] not in skip)
    if yp <= 0:
        return None, tp
    lim = max(10.0, 0.5 * yp)
    base = s.get("daily_loss") or 0.0
    return (min(lim, base) if base > 0 else lim), tp


for _m in (journal, account, trade):
    sys.modules[_m.__name__] = _m

import autotune  # noqa: E402


class _SyncThread:
    def __init__(self, target=None, args=(), kwargs=None, **_):
        self.t, self.a, self.k = target, args, kwargs or {}

    def start(self):
        self.t(*self.a, **self.k)


autotune.threading = types.SimpleNamespace(Thread=_SyncThread, Lock=__import__("threading").Lock)
import mgauto as M  # noqa: E402

M.time = types.SimpleNamespace(time=lambda: CLK[0], sleep=lambda x: None, gmtime=__import__("time").gmtime, strftime=__import__("time").strftime)
autotune.time = M.time


# BTC feed delay in seconds (SR_BNLAG): the sixm thread found that an on-time BTC feed lets the replay buy cheap sides that
# the live loop could not (its feed is ~2 s behind the book's reaction); 2 s matched live first-bet win rates there.
BNLAG = float(os.environ.get("SR_BNLAG", "0") or 0)


def _candles_get(url, timeout=5):
    if "candles" not in url:
        raise RuntimeError("no network in the replay")
    b = R.D.btc
    now = CLK[0] - BNLAG
    j = bisect.bisect_right(b.c_t, now)
    i = max(0, j - 70)
    rows = b.candles[i:j]   # [minute_s, low, high, open, close] incl. the minute in progress
    nowms = int(now * 1000)
    out = []
    for c in rows:
        if c[0] + 60 > now:  # in-progress minute: only ticks at or before now
            tk = b.window_ticks(c[0] * 1000, nowms)
            if not tk:
                continue
            ps = [p for _, p in tk]
            c = [c[0], min(ps), max(ps), ps[0], ps[-1]]
        out.append([c[0], c[1], c[2], c[3], c[4], 1.0])
    return out[::-1]


M._get = _candles_get


class Relay:
    def get(self, slug):
        bid, ask = R.book(int(CLK[0] * 1000))
        if bid is None:
            return None
        return {"bid": bid, "ask": ask, "recv_ms": int(CLK[0] * 1000)}


class CB:
    def snapshot(self, now_ms=None):
        b = R.D.btc
        now_ms = int(now_ms - BNLAG * 1000)
        tk = b.window_ticks(now_ms - 200000, now_ms)
        return tk if tk and now_ms - tk[-1][0] < 5000 else None


# ------------------------------------------------------------------ patches for ideas that are not live switches
ORIG_RECOVER = M.Auto.recover
ORIG_LATE = M.Auto.late
ORIG_LATE_CHECK = M.late_check
ORIG_SPIKE = M.Auto.spike


def spike_patched(self, s, side, ask, inp, now):
    """loss review 1630z 2026-12-02: spike switch at most once a window (spike_max1) / never back to a side we left (spike_noback)."""
    slug = slug_for(R.cur.start) if R.cur is not None else None
    evs = [e for e in R.events.get(slug, []) if e["action"] == "BUY" and e["strategy"] == "martingale"]
    if R.extra.get("spike_max1") and any(e.get("spike") for e in evs):
        R.refusals["spike_max1"] = R.refusals.get("spike_max1", 0) + 1
        return False
    if R.extra.get("spike_noback") and evs and evs[-1]["side"] != side and any(e["side"] == side for e in evs[:-1]):
        R.refusals["spike_noback"] = R.refusals.get("spike_noback", 0) + 1
        return False
    ok = ORIG_SPIKE(self, s, side, ask, inp, now)
    if ok:
        self._spike_now = (now, side)
    return ok
CUR_INP = [None]


def system_side(inp, slug):
    """the owner 2026-12-02 09:18Z: "the whole system not the advisor". The side the Auto system is on this window (the side that
    nets more if it wins), or, with no Auto position, the side Auto's recovery would choose: the market favourite."""
    mine = window_real(slug)
    if mine["n"] and mine["legs"]:
        g = {"legs": mine["legs"], "usd": mine["usd"], "fee": mine["fee"], "sold": mine["sold"]}
        u, d = M.if_wins(g, "Up"), M.if_wins(g, "Down")
        if abs(u - d) > 1e-6:
            return "Up" if u > d else "Down"
    au, ad = inp.get("askUp"), inp.get("askDown")
    if not (fin(au) and fin(ad)) or au == ad:
        return None
    return "Up" if au > ad else "Down"


def late_check_after4(t, lead, back30, ask_up, ask_down, t1=None, lo=None):
    """the owner 2026-12-02 09:09Z: "by late favorite I mean after 4:00 and the odds don't matter as long as the system favors it".
    Read here as: from 4:00 to the last entry, the side the advisor's P(Up) favours, at any price up to 99c."""
    inp = CUR_INP[0]
    if not fin(t) or not 240 <= t <= (t1 or 295) or inp is None:
        return None, "after 4:00 only"
    side = system_side(inp, slug_for(int(CLK[0] // 300 * 300)))
    if side is None:
        return None, "the system has no side"
    a = ask_up if side == "Up" else ask_down
    if not fin(a) or not 0 < a <= 0.98:  # PR #556 mg_late_any: any ask up to 98c
        return None, "no ask"
    return side, f"{side} favoured by the system at {a * 100:.0f}c"


def late_check_hold85(t, lead, back30, ask_up, ask_down, t1=None, lo=None):
    """PROFITABLE_SEARCH 2026-12-01 best hold rule, as the late bet: favourite 85-97c, 2:30-4:50, BTC 5+ bps and 1 sd toward it,
    and (the owner 09:18Z) on the side the whole system is on."""
    inp = CUR_INP[0]
    if not fin(t) or not 150 <= t <= 290 or inp is None or not fin(lead):
        return None, "outside 2:30-4:50"
    side = system_side(inp, slug_for(int(CLK[0] // 300 * 300)))
    if side is None or (lead > 0) != (side == "Up") or abs(lead) < 5:
        return None, "needs 5 bps toward the system side"
    z = M.window_z(inp)
    if not fin(z) or (z if side == "Up" else -z) < 1.0:
        return None, "needs 1 sd"
    a = ask_up if side == "Up" else ask_down
    if not fin(a) or not 0.85 <= a <= 0.97:
        return None, "needs 85-97c"
    return side, "hold85"


def late_after4(self, s, slug, inp, now, t1=None):
    CUR_INP[0] = dict(inp, adv_tick=s.get("mg_adv_tick") is not False)
    return ORIG_LATE(self, s, slug, inp, now, t1)


def install_patches(extra):
    """extra: {"one_switch": bool, "late_wide_lo": 0.70|0.80|0.90, "reentry": bool, "fast_ask": float|None}"""
    M.Auto.recover = ORIG_RECOVER
    M.Auto.late = ORIG_LATE
    M.late_check = ORIG_LATE_CHECK
    M.Auto.spike = spike_patched
    M.SWITCH_STOP = extra.get("switch_stop", 0.0)
    M.OPEN_PCT = extra.get("open_pct", 1.0)
    M.LATE_CHOP_SEC = extra.get("late_chop_sec", 300.0)
    M.WOD_PCT = M.OPEN_PCT / 4
    if extra.get("hold85"):
        M.Auto.late = late_after4  # only stores inp for the check
        M.late_check = late_check_hold85
    if extra.get("late_after4"):
        M.Auto.late = late_after4
        M.late_check = late_check_after4
    M.LATE_WIDE_LO = extra.get("late_wide_lo", 0.70)
    M.REENTRY_T1 = 240.0 if extra.get("reentry", True) else -1.0
    if extra.get("late_calm_z"):
        # loss review 2026-12-02: no switches after 4:00 while BTC is within ~0.5 sd of the target
        orig_r = M.Auto.recover
        zc = extra["late_calm_z"]

        def recover_lc(self, s, slug, inp, now):
            if fin(inp.get("t")) and inp["t"] > 240:
                z = M.window_z(inp)
                if not fin(z) or abs(z) < zc:
                    return None
            return orig_r(self, s, slug, inp, now)
        M.Auto.recover = recover_lc
    if extra.get("one_switch"):
        orig = M.Auto.recover

        def recover(self, s, slug, inp, now):
            mine = window_real(slug)
            if mine["n"]:
                au, ad = inp.get("askUp"), inp.get("askDown")
                if fin(au) and fin(ad):
                    side = "Up" if au >= ad else "Down"
                    evs = [e for e in R.events.get(slug, []) if e["action"] == "BUY" and e["strategy"] not in ("s2", "coinauto")]
                    sides = [e["side"] for e in evs]
                    nsw = sum(1 for a, b in zip(sides, sides[1:]) if a != b)
                    if sides and sides[-1] != side and nsw >= 1:
                        z = M.window_z(inp)
                        zs = (z if side == "Up" else -z) if fin(z) else None
                        if not fin(zs) or zs < M.ONE_SWITCH_Z:
                            return None
            return orig(self, s, slug, inp, now)
        M.Auto.recover = recover


# ------------------------------------------------------------------ S2 (its written rule, s2live.py)
def s2_step(st, inp, slug, now):
    s = R.S
    if not s.get("s2_live") or slug in st["done"]:
        return
    t = inp.get("t")
    price, strike = inp.get("price"), inp.get("strike")
    if not (fin(price) and fin(strike)):
        return
    if R.extra.get("s2_any"):  # the owner 09:09Z + 09:11Z ("No s2 is all the time"): any time, any price, the side the system favours
        if not fin(t) or not R.extra.get("s2_t0", 0) <= t <= 294:
            return
        side = system_side(inp, slug)
        if side is None:
            return
        a = inp.get("askUp") if side == "Up" else inp.get("askDown")
        if not fin(a) or not 0 < a <= 0.98:
            return
    else:
        if not fin(t) or not 120 <= t <= 270:
            return
        lead = (price / strike - 1) * 1e4
        if abs(lead) < 15:
            return
        side = "Up" if lead > 0 else "Down"
        a = inp.get("askUp") if side == "Up" else inp.get("askDown")
        if not fin(a) or not 0.95 - 1e-9 <= a <= 0.98 + 1e-9:
            return
    d = day_of(now)
    rows = [b for b in R.closed if b["strategy"] == "s2" and day_of(b["closed_at"]) == d]
    if sum(1 for b in rows if b["pnl"] < 0) >= 3:
        return
    stake = s.get("s2_stake", 2.0)
    if fin(s.get("s2_pct")) and s["s2_pct"] > 0:
        stake = max(1.0, min(1000.0, R.cash * s["s2_pct"] / 100))
    cap = s.get("s2_cap", 10.0)
    if fin(s.get("s2_pct")) and s["s2_pct"] > 0 and fin(s.get("s2_cap_stakes")):
        cap = stake * s["s2_cap_stakes"]
    lost = -sum(min(0.0, b["pnl"]) for b in rows)
    if lost + stake > cap + 0.005:
        return
    st["done"].add(slug)
    lim = min(0.98, _floor(a + 0.01 + 1e-9))
    qty = _floor(stake / lim)
    try:
        _place({"slug": slug, "side": side, "action": "BUY", "qty": qty, "limit": lim, "strategy": "s2", "rule": "s2"})
    except Refused:
        st["done"].discard(slug)


# ------------------------------------------------------------------ settlement
def settle(w):
    slug = slug_for(w.start)
    evs = R.events.get(slug, [])
    out = {"start": w.start, "day": day_of(w.start + 299), "winner": w.winner, "n": 0, "pnl": 0.0, "fee": 0.0, "by": {}, "bought": 0.0,
           "rules": {}}
    if not evs:
        return out
    by = {}
    for e in evs:
        k = "s2" if e["strategy"] == "s2" else "late" if e["strategy"] == "late" else "auto"
        b = by.setdefault(k, {"legs": {}, "cash": 0.0, "fee": 0.0, "bought": 0.0})
        if e["action"] == "BUY":
            b["legs"][e["side"]] = b["legs"].get(e["side"], 0) + e["qty"]
            b["cash"] -= e["usd"]; b["bought"] += e["usd"]
        else:
            b["legs"][e["side"]] = b["legs"].get(e["side"], 0) - e["qty"]
            b["cash"] += e["usd"]
        b["fee"] += e["fee"]; b["cash"] -= e["fee"]
        out["rules"][e["rule"]] = out["rules"].get(e["rule"], 0) + 1
    for k, b in by.items():
        payout = b["legs"].get(w.winner, 0.0)
        pnl = b["cash"] + payout
        R.cash += payout
        out["by"][k] = round(pnl, 4)
        out["pnl"] += pnl; out["fee"] += b["fee"]; out["bought"] += b["bought"]
        R.closed.append({"book": "real", "pnl": pnl, "closed_at": w.start + 300, "strategy": {"auto": "martingale"}.get(k, k)})
    out["n"] = len(evs)
    out["pnl"] = round(out["pnl"], 4)
    return out


# ------------------------------------------------------------------ driver
def run(S, data, extra=None, dt=0.25, lat=0.5, bal=500.0, starts=None, keep_events=False):
    global R
    R = Run(S, data, lat=lat, bal=bal, extra=extra)
    install_patches(extra or {})
    auto = M.Auto(relay=Relay(), clock=lambda: CLK[0], cb=CB())
    AUTO[0] = auto
    auto.target = lambda slug: R.cur_strike
    s2st = {"done": set()}
    R.skip_starts = set()
    if (extra or {}).get("prewin_skip"):
        b = data.btc
        for w in data.windows:
            a, c = b.at(w.start * 1000 - 60000), b.at(w.start * 1000)
            if a and c and abs(c[1] / a[1] - 1) * 1e4 >= extra.get("prewin_bps", 10):
                R.skip_starts.add(w.start)
    res = []
    wins = data.windows if starts is None else [w for w in data.windows if w.start in starts]
    prev_end = None
    day = None
    for w in wins:
        if day_of(w.start) != day:  # the owner keeps ~$500 in Polymarket and moves the rest himself (2026-11-30): top up/sweep to bal each day
            day = day_of(w.start)
            R.cash = bal
        R.cur = w
        R.cur_tr_ms = [t[0] for t in w.trades]
        R.cur_strike = w.strike
        # a gap in the data: the loop was not watching; treat as a fresh start of the clock
        steps = int(round(300 / dt))
        for k in range(1, steps):
            t = k * dt
            CLK[0] = w.start + t
            try:
                auto.step()
            except Refused:
                auto.next_at = CLK[0] + 1.1
            except Exception as e:  # a crash in live code is a finding, not something to hide
                R.refusals["crash:" + type(e).__name__ + ":" + str(e)[:60]] = R.refusals.get("crash:" + type(e).__name__ + ":" + str(e)[:60], 0) + 1
            if R.S.get("s2_live") and k % max(1, int(round(1 / dt))) == 0:
                slug, inp = slug_for(w.start), None
                try:
                    _, inp = auto.inputs(w.start, CLK[0])
                except Exception:
                    inp = None
                if inp:
                    s2_step(s2st, inp, slug, CLK[0])
        CLK[0] = w.start + 300
        r = settle(w)
        r["bal"] = round(R.cash, 2)
        if keep_events:
            r["events"] = R.events.get(slug_for(w.start), [])
        R.events.pop(slug_for(w.start - 600), None)
        res.append(r)
        prev_end = w.start + 300
    return {"windows": res, "refusals": R.refusals, "end_cash": R.cash, "settings_end": {k: R.S.get(k) for k in ("mg_gap", "mg_dwell")}}
