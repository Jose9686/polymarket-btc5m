"""Deterministic offline replay of the live server Auto (app/mgauto.py Auto.step) on one venue's recorded data.

RESEARCH ONLY: no network, no key, no order path. It imports mgauto for every decision function and constant and ports the
ORDER of Auto.step and the bodies of Auto.recover / late / chop_sell / over_sell / fast_ok / trending / reentry_ok line by
line, replacing the exchange with the recorded book:

  step order (live): next_at gate -> 55c timers -> window-crossing chop SELL (WIN_CHOP_K) -> overbuy sell-back ->
  chop pause (60 s crossings >= mg_chop; lifted by trending, the 75c switch before LATE_CHOP_SEC, the one re-entry)
  -> late favourite -> recovery switch -> advisor entry (first bet only).

EXECUTION MODEL (all parameters in the config and its hash):
  * a decision at t sees only data received at or before t (features.prepare);
  * the order arrives latency_ms later and meets the book recorded at arrival: a BUY fills at the ask (Down: 1 - Up bid),
    a SELL at the bid (Down: 1 - Up ask), IOC, only if that price is inside the order's limit (ask + slip at decision,
    capped at 80c on switches, +3c per retry as live);
  * fill_model "top": the whole quantity fills (no depth in the thin recorder; the measured live full-fill rate on 5,390
    real buy orders was 85.4%, any-fill 86.6%). "flow": quantity capped by `participation` x the taker volume printed on
    that side at or inside the limit in the 1 s after arrival (pessimistic; partial fills then trigger the live retry path);
  * fill_model "book" (Kalshi): the quantity is capped by the size displayed at the touch on arrival;
  * fee = venue coefficient x q x p x (1 - p) on every fill (US 0.085 measured, international 0.07 assumed, Kalshi 0.07
    taker rounded up to the cent per order, as scripts/kalshi_trade.py computes it);
  * settlement = the venue's official outcome only; a window without one is never scored.

EXPOSURE: the strategy's own Max stake (mg_max, capped by max_usd) is part of its sizing. A SEPARATE hard cap (hard_cap)
is checked on every buy at the order's limit price: a buy that would take the window's worst case past it is cut to fit
and logged as a cap breach attempt. With hard_cap None and the strategy's Max stake removed ("unlimited" variants) nothing
is cut and the replay reports the exposure unlimited recovery would have needed. No order is ever sent anywhere.
"""
from __future__ import annotations

import copy
import hashlib
import json
import math

from features import M, END
from data import FEE, FEE_ROUND_CENT, quote_stale_ms

# The live settings on 2026-12-01 18:25Z (the server orders.jsonl settings rows; see README): start/goal $4.37,
# mg_max $87.43 capped by max_usd $60, Wait (mg_gap) 10 s, Hold (mg_dwell) 0 = off, slip 3c, chop sell on pause OFF,
# instant 62c OFF. Keys never saved there use mgauto's defaults (mg_steps 4, mg_recz 1.0, mg_chop 3, every other button ON).
LIVE = {
    "startBid": 4.37, "target": 4.37, "maxSteps": 4, "mg_max": 87.43, "max_usd": 60.0, "cover_extra": 10.93,
    "gap": 10.0, "dwell": 0.0, "recz": M.RECOVER_MIN_Z, "slip": 0.03, "chop_min": M.CHOP_MIN,
    "late": True, "late_half": True, "late_halt": M.LATE["halt"], "recover": True, "fast75": True, "cap80": True,
    "chopsell_pause": False, "chopsell_win": True, "overbuy": True, "entry": True,
    "hard_cap": 100.0, "latency_ms": 500, "fill_model": "top", "participation": 0.5,
}
GUARDS = ("chop_pause", "chopsell_win", "cap80", "sd_bar", "dwell_hold")


def config_hash(cfg):
    return hashlib.sha256(json.dumps(cfg, sort_keys=True, default=str).encode()).hexdigest()[:12]


def with_guards(cfg, on):
    """cfg with each risk guard switched on (True) or off. Guards: the chop pause (WOD blocking, mg_chop), the whole-window
    crossing sell (mg_chopsell_win), the 80c switch cap (mg_cap80), the 1-sd bar on switches (mg_recz) and the 7 s Hold
    (mg_dwell). The live config has the first four on and the Hold off (mg_dwell 0)."""
    c = dict(cfg)
    c["chop_min"] = M.CHOP_MIN if on.get("chop_pause") else 0
    c["chopsell_win"] = bool(on.get("chopsell_win"))
    c["cap80"] = bool(on.get("cap80"))
    c["recz"] = M.RECOVER_MIN_Z if on.get("sd_bar") else 0.0
    c["dwell"] = M.DWELL_SEC if on.get("dwell_hold") else 0.0
    return c


class Run:
    """State shared across windows of one variant (the late rule's daily halt)."""

    def __init__(self, cfg):
        self.cfg = cfg
        self.late_losses = {}       # Chicago day -> late bets lost


CDT_END_2026 = 1793516400   # 2026-11-01 07:00Z: Chicago leaves daylight time (UTC-5 before, UTC-6 after)


def chicago_day(start):
    """Chicago calendar day of a window start (the late rule's daily halt resets at Chicago midnight). The Kalshi tick data
    start 2026-10-05, inside daylight time."""
    return (start - (5 if start < CDT_END_2026 else 6) * 3600) // 86400


class WindowSim:
    def __init__(self, P, cfg, run):
        self.P, self.w, self.c, self.run = P, P.w, cfg, run
        self.s_ms = self.w.start * 1000
        self.fee_k = FEE[self.w.venue]
        self.legs, self.usd, self.fee, self.sold = {}, 0.0, 0.0, 0.0
        self.n, self.last_at, self.next_at = 0, None, 0.0
        self.late_done = self.chop_sold = self.reentered = False
        self.late_side = None
        self.partial_done = None
        self.retry = None
        self.tries = 0
        self.above = {}
        self.asks = []
        self.over_q, self.over_at = {}, -9.0
        self.events = []
        self.max_at_risk = 0.0
        self.cap_breaches = []      # (t, wanted worst case, cap) when the independent cap cut a buy
        self.orders = self.unfilled = self.partials = 0
        self.paused_steps = 0
        self.wanted_beyond_max = 0.0
        self.first_bet = None

    # ---------------------------------------------------------------- book and accounting
    def g(self):
        return {"legs": self.legs, "usd": self.usd, "fee": self.fee, "sold": self.sold, "n": max(1, self.n)}

    def maxstake(self):
        return min(self.c["mg_max"], self.c["max_usd"]) if self.c["max_usd"] else self.c["mg_max"]

    def st(self):
        return {"startBid": self.c["startBid"], "sureX": 2.0, "target": self.c["target"], "maxSteps": self.c["maxSteps"],
                "maxStake": self.maxstake()}

    def worst_after(self, side, qty, px):
        g = copy.deepcopy(self.g())
        g["legs"][side] = g["legs"].get(side, 0) + qty
        g["usd"] += qty * px
        g["fee"] += self.fee_k * qty * px * (1 - px)
        return M.at_risk(g)

    def execute(self, t, side, action, qty, limit, rule):
        """IOC at the recorded book latency_ms after t. -> filled qty (0 if none)."""
        self.orders += 1
        qty = math.floor(qty * 100) / 100
        if qty <= 0:
            return 0.0, None
        if action == "BUY" and self.c["hard_cap"] is not None:
            worst = self.worst_after(side, qty, limit)
            if worst > self.c["hard_cap"] + 0.005:
                self.cap_breaches.append((t, round(worst, 2), self.c["hard_cap"]))
                lo, hi = 0.0, qty                       # largest qty that keeps the worst case inside the cap
                for _ in range(40):
                    mid = (lo + hi) / 2
                    if self.worst_after(side, mid, limit) <= self.c["hard_cap"] + 0.005:
                        lo = mid
                    else:
                        hi = mid
                qty = math.floor(lo * 100) / 100
                if qty < 0.01:
                    self.unfilled += 1
                    return 0.0, None
        arr = self.s_ms + int(round(t * 1000)) + int(self.c["latency_ms"])
        bid, ask, age = self.w.book_at(arr)
        if bid is None or (self.w.resolution != "60s" and age > quote_stale_ms(self.w.resolution)):
            self.unfilled += 1
            return 0.0, None
        if action == "BUY":
            px = ask if side == "Up" else 1 - bid
            ok = px <= limit + 1e-9
        else:
            px = bid if side == "Up" else 1 - ask
            ok = px >= limit - 1e-9
        if not ok or not 0 < px < 1:
            self.unfilled += 1
            return 0.0, None
        q = qty
        if self.c["fill_model"] == "book":
            # displayed size at the touch on arrival (Kalshi's recorder stores it): an Up buy takes the yes ask size, a Down
            # buy matches the yes bid; a sell the opposite. No size recorded = no fill (never assumed).
            size = self.w.size_at(arr, "ask" if (side == "Up") == (action == "BUY") else "bid")
            q = min(qty, math.floor((size or 0) * 100) / 100)
            if q <= 0:
                self.unfilled += 1
                return 0.0, None
            if q < qty - 1e-9:
                self.partials += 1
        if self.c["fill_model"] == "flow":
            q = min(qty, math.floor(self.c["participation"] * self.flow(arr, side, action, limit) * 100) / 100)
            if q <= 0:
                self.unfilled += 1
                return 0.0, None
            if q < qty - 1e-9:
                self.partials += 1
        f = self.fee_k * q * px * (1 - px)
        if FEE_ROUND_CENT.get(self.w.venue):
            f = math.ceil(round(f * 100, 6)) / 100      # Kalshi rounds each order's fee UP to the cent
        if action == "BUY":
            self.legs[side] = self.legs.get(side, 0) + q
            self.usd += q * px
        else:
            self.legs[side] = self.legs.get(side, 0) - q
            self.sold += q * px - f
        if action == "BUY":
            self.fee += f
        self.events.append({"t": t, "rule": rule, "side": side, "action": action, "qty": round(q, 4), "px": round(px, 4),
                            "fee": round(f, 4)})
        self.max_at_risk = max(self.max_at_risk, M.at_risk(self.g()))
        return q, px

    def flow(self, arr, side, action, limit):
        tok, opp = ("U", "D") if side == "Up" else ("D", "U")
        v = 0.0
        for ms, tk, ts, p, z in self.w.trades:
            if ms < arr:
                continue
            if ms > arr + 1000:
                break
            if action == "BUY" and ((tk == tok and ts == "BUY" and p <= limit + 1e-9) or (tk == opp and ts == "SELL" and p >= 1 - limit - 1e-9)):
                v += z
            if action == "SELL" and ((tk == tok and ts == "SELL" and p >= limit - 1e-9) or (tk == opp and ts == "BUY" and p <= 1 - limit + 1e-9)):
                v += z
        return v

    # ---------------------------------------------------------------- live helpers (mgauto.Auto methods, ported)
    @staticmethod
    def fav(st):
        au, ad = st[2], 1 - st[1]
        return ("Up", au) if au >= ad else ("Down", ad)

    def fast_ok(self, st, fast75=None):
        if not (self.c["fast75"] if fast75 is None else fast75):
            return False
        side, ask = self.fav(st)
        if ask < M.FAST_ASK - 1e-9:
            return False
        z = st[4]
        if not M.fin(z):
            return False
        zt = z if side == "Up" else -z
        return zt > -M.FAST_Z_TOL

    def trending(self, st):
        z = st[4]
        side, ask = self.fav(st)
        if not M.fin(z) or abs(z) < M.CHOP_LIFT_Z - 1e-9 or ask < M.CHOP_LIFT_ASK - 1e-9:
            return False
        return (z > 0) == (side == "Up")

    def reentry_ok(self, st):
        return (st[0] < M.REENTRY_T1 and self.chop_sold and not self.reentered and self.c["chopsell_win"]
                and self.fast_ok(st, fast75=True))

    def rate(self, side, t):
        pts = [(a, au if side == "Up" else ad) for a, au, ad in self.asks if t - a <= M.OVER_WIN + 1e-9]
        if len(pts) < 3:
            return 0.0
        mt = sum(a for a, _ in pts) / len(pts); ma = sum(b for _, b in pts) / len(pts)
        den = sum((a - mt) ** 2 for a, _ in pts)
        return sum((a - mt) * (b - ma) for a, b in pts) / den if den else 0.0

    # ---------------------------------------------------------------- actions
    def chop_sell(self, st, why):
        if why is None and not self.c["chopsell_pause"]:
            return None
        if self.chop_sold or not self.n:
            return None
        if M.at_risk(self.g()) <= self.c["startBid"] + 1:
            return None
        if self.last_at is not None and st[0] - self.last_at < M.CHOP_SELL_AFTER:
            return None
        up, dn = self.legs.get("Up", 0), self.legs.get("Down", 0)
        side = "Up" if up > dn else "Down"
        if abs(up - dn) < 1:
            return None
        self.chop_sold = True
        self.partial_done = None
        self.next_at = st[0] + 2
        bid = st[1] if side == "Up" else 1 - st[2]
        held = self.legs.get(side, 0)
        limit = max(0.01, bid - 0.03)               # a market sell walks the bids down to the sell floor
        q, _ = self.execute(st[0], side, "SELL", held, limit, "chop_sell_win" if why else "chop_sell")
        return "sold" if q else "sell_missed"

    def over_sell(self, st):
        if not self.c["overbuy"]:
            return None
        keys = [k for k, v in self.over_q.items() if v > 0.01]
        if not keys:
            return None
        side = keys[0]
        if st[0] - self.over_at < M.OVER_EVERY:
            return None
        held = self.legs.get(side, 0)
        bid = st[1] if side == "Up" else 1 - st[2]
        if held <= 0.01 or not 0 < bid < 1:
            return None
        excess = M.if_wins(self.g(), side) - self.c["target"]
        per = 1 - bid + M.REAL_FEE * bid * (1 - bid)
        can = min(self.over_q[side], held, excess / per if per > 0 else 0)
        if can < 1.0:
            return None
        want = math.floor(min(can, max(1.0, can / 3)) * 100) / 100
        self.over_at = st[0]
        q, _ = self.execute(st[0], side, "SELL", want, max(0.01, bid - 0.03), "over_sell")
        if q:
            self.over_q[side] = max(0.0, self.over_q[side] - q)
        return "over_sell"

    def late(self, st):
        c = self.c
        if not c["late"] or self.late_done:
            return None
        t = st[0]
        if not M.LATE["t0"] <= t <= END:
            return None
        side, _ = M.late_check(t, st[7], st[8], st[2], 1 - st[1], END)
        if not side:
            return None
        if self.run.late_losses.get(chicago_day(self.w.start), 0) >= c["late_halt"]:
            self.late_done = True
            return None
        stake = M.r2(min(c["startBid"], c["max_usd"]) if c["max_usd"] else c["startBid"])
        if c["late_half"]:
            stake = M.r2(max(M.MIN_STAKE, stake / 2))
        if self.n:
            if M.if_wins(self.g(), side) >= c["target"] - 0.005:
                stake = M.r2(c["cover_extra"])
                if stake < M.MIN_STAKE:
                    self.late_done = True
                    return None
            stake = M.r2(min(stake, self.maxstake() - M.at_risk(self.g())))
            if stake < M.MIN_STAKE:
                self.late_done = True
                return None
        self.next_at = t + 5
        ask = st[2] if side == "Up" else 1 - st[1]
        limit = min(0.99, ask + c["slip"])
        q, _ = self.execute(t, side, "BUY", stake / limit, limit, "late")
        if q:
            self.late_done = True
            self.late_side = side
            self.n += 1; self.last_at = t
        return "late"

    def recover(self, st):
        c = self.c
        if not c["recover"] or not self.n:
            return None
        t = st[0]
        reentry = False
        if self.chop_sold and self.sold > 0:
            if not self.reentry_ok(st):
                return None
            reentry = True
        side, ask = self.fav(st)
        px = min(0.99, ask + 0.01)
        cap = M.CAP_PX if c["cap80"] else 0.99
        if ask > cap + 1e-9 or ask < M.RECOVER_MIN_ASK - 1e-9:
            return None
        have = M.if_wins(self.g(), side)
        if (self.legs.get(side) or 0) > 1e-9 and have > 0.005 or have >= c["target"] - 0.005:
            return None
        fast = self.fast_ok(st)
        if self.retry and self.retry != side:
            self.retry, self.tries = None, 0
        pending = bool(self.retry)
        if pending:
            fast = True
        dw = c["dwell"]
        held = t - self.above.get(side, t)
        if dw > 0 and not fast and held < dw - 1e-9:
            return None
        mz = c["recz"]
        held_ok = dw > 0 and held >= dw - 1e-9 and not fast
        if mz > 0:
            z = st[4]
            zs = None if not M.fin(z) else z if side == "Up" else -z
            if held_ok and (not M.fin(zs) or zs <= 0):
                return None
            if not held_ok and not fast and (not M.fin(zs) or zs < mz - 1e-9):
                return None
        retry = bool(self.retry); self.retry = None
        if self.last_at is not None and t - self.last_at < c["gap"] and not fast and not retry:
            return None
        st_ = self.st()
        nx = M.mg_auto_next(st_, px, side, self.g(), M.RECOVER_EXTRA)
        if c["mg_max"] >= 1e8:                       # unlimited variant: never shrink to the cap
            pass
        if not M.fin(nx.get("stake")):
            if M.fin(nx.get("want")):
                self.wanted_beyond_max = max(self.wanted_beyond_max, nx["want"])
            return None
        if self.partial_done == side and not pending:
            return None
        over = 0.0
        if c["overbuy"]:
            mv = self.rate(side, t) * M.OVER_AHEAD
            if mv >= M.OVER_MIN - 1e-9:
                pred = min(0.99, ask + 0.01 + min(M.OVER_CAP, mv))
                nx2 = M.mg_auto_next(st_, pred, side, self.g(), M.RECOVER_EXTRA)
                if M.fin(nx2.get("stake")) and nx2["stake"] > nx["stake"] + 0.5:
                    over, nx = nx2["stake"] - nx["stake"], nx2
        self.next_at = t + 5
        stake = min(nx["stake"], c["max_usd"]) if c["max_usd"] else nx["stake"]
        lim = min(0.99, round(ask + c["slip"] + 1e-9, 2))
        qty = math.floor(stake / lim * 100) / 100
        if over:
            other = "Down" if side == "Up" else "Up"
            room = (st_["maxStake"] + M.if_wins(self.g(), other)) / (1 + M.REAL_FEE * (1 - lim))
            qty = max(qty, math.floor(min(stake / max(ask, 0.01), room / lim) * 100) / 100)
        k = self.tries if retry else 0
        if k:
            lim2 = min(0.99, round(lim + 0.03 * min(k, 3), 2))
            qty = math.floor(qty * lim / lim2 * 100) / 100
            lim = lim2
        lim = min(lim, cap)
        q, _ = self.execute(t, side, "BUY", qty, lim, "reentry" if reentry else "recovery")
        if q:
            self.n += 1; self.last_at = t
        if q < 0.5 * qty:
            self.retry = side
            self.tries = k + 1
            self.next_at = t + 1.1
        else:
            self.tries = 0
            if q:
                self.partial_done = side
        if reentry and q:
            self.reentered = True
        if over and q:
            self.over_q[side] = self.over_q.get(side, 0.0) + q
        return "recovery"

    def enter(self, i, st):
        c = self.c
        if not c["entry"] or self.n or st[0] > END:
            return None
        d = self.P.adv(i)
        side = d.get("side")
        if not side:
            return None
        ask = st[2] if side == "Up" else 1 - st[1]
        nx = M.mg_auto_next(self.st(), min(0.99, ask + c["slip"]), side, None, M.RECOVER_EXTRA)
        if not M.fin(nx.get("stake")):
            return None
        self.next_at = st[0] + 5
        stake = min(nx["stake"], c["max_usd"]) if c["max_usd"] else nx["stake"]
        limit = min(0.99, ask + c["slip"])
        q, px = self.execute(st[0], side, "BUY", stake / limit, limit, "edge")
        if q:
            self.n += 1; self.last_at = st[0]
            self.first_bet = {"t": st[0], "side": side, "px": px, "chop60": st[5], "wcross": st[6],
                              "z": None if st[4] is None else round(st[4], 3)}
        return "edge"

    # ---------------------------------------------------------------- the loop
    def run_window(self):
        c = self.c
        for i, st in enumerate(self.P.steps):
            if st is None:
                continue
            t = st[0]
            if t < self.next_at:
                continue
            self.asks = [x for x in self.asks if t - x[0] <= M.OVER_WIN + 0.5] + [(t, st[2], 1 - st[1])]
            for sd, ak in (("Up", st[2]), ("Down", 1 - st[1])):
                if ak >= M.RECOVER_MIN_ASK - 1e-9:
                    self.above.setdefault(sd, t)
                else:
                    self.above.pop(sd, None)
            cmin = c["chop_min"]
            chop = st[5] if cmin else 0
            if c["chopsell_win"] and st[6] >= M.WIN_CHOP_K and self.n and not self.chop_sold:
                if self.chop_sell(st, why=True) is not None:
                    continue
            if self.over_sell(st) is not None:
                continue
            if cmin and chop >= cmin and self.trending(st):
                chop = 0
            late_chop = t > M.SEC - M.LATE_CHOP_SEC
            if cmin and chop >= cmin and not late_chop and self.fast_ok(st):
                chop = 0
            if cmin and chop >= cmin and self.reentry_ok(st):
                chop = 0
            if cmin and chop >= cmin and self.n and not self.retry:
                if self.chop_sell(st, why=None) is not None:
                    continue
                self.paused_steps += 1
                continue
            if self.late(st) is not None:
                continue
            if self.recover(st) is not None:
                continue
            self.enter(i, st)
        return self.settle()

    def settle(self):
        w = self.w
        pnl = None
        if w.winner:
            pnl = self.legs.get(w.winner, 0) + self.sold - self.usd - self.fee
            if self.late_side and self.late_side != w.winner:
                d = chicago_day(w.start)
                self.run.late_losses[d] = self.run.late_losses.get(d, 0) + 1
        return {"id": w.id, "start": w.start, "venue": w.venue, "winner": w.winner, "pnl": pnl,
                "staked": round(self.usd, 4), "fees": round(self.fee + sum(e["fee"] for e in self.events if e["action"] == "SELL"), 4),
                "buys": sum(1 for e in self.events if e["action"] == "BUY"), "sells": sum(1 for e in self.events if e["action"] == "SELL"),
                "max_at_risk": round(self.max_at_risk, 4), "cap_breaches": len(self.cap_breaches),
                "cap_breach_worst": max([b[1] for b in self.cap_breaches], default=None),
                "orders": self.orders, "unfilled": self.unfilled, "partials": self.partials, "paused_steps": self.paused_steps,
                "wanted_beyond_max": round(self.wanted_beyond_max, 2), "first_bet": self.first_bet, "events": self.events}


def replay(prepared, cfg):
    """Run one variant over prepared windows in chronological order. Deterministic: same inputs + cfg -> same output."""
    run = Run(cfg)
    out = []
    for P in sorted(prepared, key=lambda p: p.w.start):
        out.append(WindowSim(P, cfg, run).run_window())
    return out
