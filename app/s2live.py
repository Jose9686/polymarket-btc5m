"""S2 real: the paper trader's S2_flat15 rule with real money, $2 a trade (the owner, 2026-11-26: "Cmon let's make money").

S2_flat15 is the one book that made money in the 7-day paper run (paper/poly5m_papertrade.py, PR #335): +$160.70 on 382
trades, +2.10% per dollar, 98% won, every loss the whole stake. This runs the same rule on Polymarket US, beside the paper
run (which continues to Dec 10), so the two can be compared window by window.

THE RULE, once per 5-minute BTC window:
  between 2:00 and 4:30 into the window, when BTC is at least 15 bps from the window's target and the side it favours
  costs 95-98c, buy that side for the stake (default $2) and hold it to the result. Never more than 98c.
  The price is the one Polymarket US settles on: Coinbase moved onto the app's target (mgauto.inputs), and from 4:00 the
  projected 60-second settlement average (mgauto.settle_projection), the same inputs martingale Auto uses.

ITS OWN LIMITS (on top of every server gate in trade.check: live switch, the day's loss lock, Max stake):
  s2_live   its own switch and kill switch, OFF by default. OFF = no S2 order, whatever else is on.
  s2_stake  dollars a trade (default $2, at most $5).
  s2_cap    the most S2 may lose in a day (default $10): realized S2 losses today + every open S2 bet at full cost + this
            order. Reaching it stops S2 until midnight Chicago.
  3 losing S2 bets in a day also stop it (the paper book's own halt), so the two books follow the same rule.

KEPT APART FROM MARTINGALE AUTO (the owner, 2026-11-30: "Why can't we just do both of the favorite rule and s2? Just make another
bet with it"): S2 bets in any window it qualifies for, beside martingale and the favourite rule, as its own $2 bet. Its fills
are left out of martingale's window maths (journal.window_real excludes "s2"), so Auto never counts, sizes against or recovers
an S2 bet, and the journal keeps it as its own row. Polymarket US nets one position per window, so an S2 buy on the side
opposite martingale's holding settles the same money but shows as a smaller net position in the app. Every S2 order is tagged
strategy "s2" in orders.jsonl and the journal.
"""
import json
import os
import re
import threading
import time

import journal
import mgauto
import trade

S2 = {"t0": 120, "t1": 270, "lo": 0.95, "hi": 0.98, "bps": 15.0, "halt": 3}
STAKE_MAX, CAP_MAX = 5.0, 50.0
EPS = 1e-9


def fin(x):
    return mgauto.fin(x)


def signal(t, lead, ask_up, ask_down):
    """-> (side or None, why). t seconds into the window; lead = BTC vs the target in bps (signed)."""
    if not fin(t) or not S2["t0"] <= t <= S2["t1"]:
        return None, "starts at 2:00" if fin(t) and t < S2["t0"] else "ended for this window"
    if not fin(lead) or lead == 0:
        return None, "no price vs target yet"
    side = "Up" if lead > 0 else "Down"
    if abs(lead) < S2["bps"] - EPS:
        return None, f"{side} ahead {abs(lead):.1f} bps, needs {S2['bps']:.0f}"
    a = ask_up if side == "Up" else ask_down
    if not fin(a):
        return None, f"{side}: no live ask"
    if not S2["lo"] - EPS <= a <= S2["hi"] + EPS:
        return None, f"{side} ask {a * 100:.0f}c, needs 95-98c"
    return side, f"{side} ahead {abs(lead):.0f} bps at {a * 100:.0f}c"


def stake_of(s):
    v = s.get("s2_stake")
    return float(v) if fin(v) and 1.0 <= v <= STAKE_MAX else 2.0


def scaled(s, bal):
    """Auto adjust (switch s2_pct; the owner 2026-12-07 06:35Z "can we do an auto adjust"): S2's stake and day cap as a share of
    the balance, inside the same limits as the dollar boxes ($1 to $5 a bet, $1 to $50 a day). {} when off or no balance."""
    if s.get("s2_pct") is not True or not fin(bal) or bal <= 0:
        return {}
    sp, cp = s.get("s2_stake_pct"), s.get("s2_cap_pct")
    out = {}
    if fin(sp) and sp > 0:
        out["s2_stake"] = round(min(STAKE_MAX, max(1.0, bal * sp / 100)), 2)
    if fin(cp) and cp > 0:
        out["s2_cap"] = round(min(CAP_MAX, max(1.0, bal * cp / 100)), 2)
    return out


def cap_of(s):
    v = s.get("s2_cap")
    return float(v) if fin(v) and 1.0 <= v <= CAP_MAX else 10.0


def day_state(now=None, rows=None):
    """S2's day so far (Chicago): realized P&L, bets closed, losses, and the cost of S2 bets still open."""
    now = now or time.time()
    rows = rows if rows is not None else journal.bets(now=now)
    d = journal.day_of(now)
    mine = [b for b in rows if b["book"] == journal.BOOK and b.get("strategy") == "s2"]
    closed = [b for b in mine if b["pnl"] is not None and b["closed_at"] and journal.day_of(b["closed_at"]) == d]
    open_ = [b for b in mine if b["pnl"] is None]
    return {"day": d, "pnl": round(sum(b["pnl"] for b in closed), 2), "n": len(closed),
            "won": sum(1 for b in closed if b["pnl"] > 0), "lost": sum(1 for b in closed if b["pnl"] <= 0),
            "open_usd": round(sum((b["buy_usd"] or 0) + (b["fee"] or 0) for b in open_), 2), "open_n": len(open_)}


def room(s, now=None, rows=None):
    """Dollars S2 may still put at risk today: cap + realized loss (wins never raise it) - open S2 bets."""
    st = day_state(now, rows)
    return round(cap_of(s) + min(0.0, st["pnl"]) - st["open_usd"], 2), st


def has_s2(slug, events=None):
    return any(e.get("ev") == "fill" and e.get("book") == journal.BOOK and e.get("slug") == slug and e.get("strategy") == "s2"
               and e.get("action") == "BUY" for e in (events if events is not None else journal._events()))


def check_order(req, s, qty, limit, slug, now):
    """trade.check's gate for strategy "s2": its own switch, 5m only, 2:00-4:30, at most 98c, the stake and the day cap."""
    if not s.get("s2_live"):
        raise trade.Refused("S2 real is OFF")
    if req.get("server") is not True:
        raise trade.Refused("S2 orders come from the server only")
    w = journal.window_of(slug)
    if not w or w[2] != "5m" or w[3] != "btc":
        raise trade.Refused("S2 trades BTC 5-minute windows only")
    if s.get("s2_any") is True:  # any time in the window (the owner 09:11Z "No s2 is all the time"), not in the last 5 s
        if not w[0] <= now <= w[0] + mgauto.END_SEC:
            raise trade.Refused("S2 does not enter in the last 5 s of the window")
    elif not w[0] + S2["t0"] <= now <= w[0] + S2["t1"]:
        raise trade.Refused("S2 enters between 2:00 and 4:30 only")
    if limit > S2["hi"] + EPS:
        raise trade.Refused(f"S2 never pays over {S2['hi'] * 100:.0f}c")
    cost = qty * limit + trade.FEE_COEF * qty * limit * (1 - limit)
    if qty * limit > stake_of(s) + 0.01:
        raise trade.Refused(f"S2 order ${qty * limit:.2f} is over its ${stake_of(s):.2f} stake")
    if has_s2(slug):
        raise trade.Refused("S2 already bought this window")
    left, st = room(s, now)
    if st["lost"] >= S2["halt"]:
        raise trade.Refused(f"S2 lost {st['lost']} today: stopped until midnight Chicago")
    if cost > left + 0.005:
        raise trade.Refused(f"S2 day cap: ${max(0.0, left):.2f} of ${cap_of(s):.0f} left (realized {st['pnl']:+.2f}, open ${st['open_usd']:.2f})")


class Runner:
    """The S2 loop. It reads prices through its own mgauto.Auto (feed + inputs only: its step() is never called), so it runs
    whether martingale Auto is on or off."""

    def __init__(self, relay=None, clock=time.time, cb=None):
        self.clock = clock
        self.px = mgauto.Auto(relay, clock=clock, cb=cb)
        self.done = set()  # slugs S2 has finished with (bought, or found another bet there)
        self.next_at = 0.0
        self.lock = threading.Lock()
        self.status = {"on": False, "why": "starting", "at": None, "last": None}
        self.last_kind = None

    def say(self, why, **kw):
        with self.lock:
            self.status = {**self.status, "why": why, "at": round(self.clock(), 1), **kw}
        self.log_why(why, kw.get("lead"))
        return None

    def log_why(self, why, lead=None):
        """One line in <cache>/s2_reasons.jsonl each time the reason S2 is (not) betting changes kind within a window, so a
        day with no S2 bets can be explained afterwards (2026-11-29: 0 bets in 22 h and nothing on disk said why)."""
        if not trade.ORDER_LOG:
            return
        now = self.clock()
        start = int(now // mgauto.SEC * mgauto.SEC)
        kind = re.sub(r"[-+]?\d+(\.\d+)?", "#", why)
        if self.last_kind == (start, kind):
            return
        self.last_kind = (start, kind)
        try:
            with open(os.path.join(os.path.dirname(trade.ORDER_LOG), "s2_reasons.jsonl"), "a") as f:
                f.write(json.dumps({"at": round(now, 1), "slug": mgauto.slug_for(start), "t": round(now - start, 1), "why": why, "lead": lead}) + "\n")
        except OSError:
            pass

    def step(self):
        now = self.clock()
        s = trade.settings()
        import account
        on = bool(s.get("s2_live") and (s.get("mg_paper") is True or s.get("live") and account.configured()))  # PAPER: simulated fills
        with self.lock:
            self.status["on"] = on
            self.status["stake"], self.status["cap"] = stake_of(s), cap_of(s)
        if not on:
            return self.say("S2 real is OFF" if not s.get("s2_live") else "trading is OFF" if not s.get("live") else "no key saved")
        start = int(now // mgauto.SEC * mgauto.SEC)
        if s.get("s2_pct") is True and getattr(self, "scaled_for", None) != start and s.get("mg_paper") is not True:
            self.scaled_for = start  # once a window, like Auto's Size by balance
            try:
                code, body = account.read("balance")
                bal = float(((json.loads(body).get("balances") or [{}])[0]).get("currentBalance")) if code == 200 else None
            except Exception:
                bal = None
            new = scaled(s, bal)
            if new and any(s.get(k) != v for k, v in new.items()):
                s = trade.save_settings(new)
        t = now - start
        slug = mgauto.slug_for(start)
        self.px.feed()  # every loop, so the REST fallback keeps its one-a-second ticks
        if t >= 1 and start not in self.px.basis:
            self.px.inputs(start, now)  # pins the window's basis (Coinbase vs the app's target) while the minute before the open is still in the ticks
        t0, t1 = (0, mgauto.END_SEC) if s.get("s2_any") is True else (S2["t0"], S2["t1"])  # the owner 09:11Z: "No s2 is all the time"
        if t < t0 - 5 or t > t1:
            return self.say(f"waiting for {t0 // 60:.0f}:{t0 % 60:02.0f}" if t < t0 else "waiting for the next window")
        if now < self.next_at or slug in self.done:
            return None
        slug, inp = self.px.inputs(start, now)
        lead = (inp["price"] / inp["strike"] - 1) * 1e4 if fin(inp.get("price")) and fin(inp.get("strike")) and inp["strike"] > 0 else None
        if s.get("s2_any") is True:  # the owner 2026-12-02 09:09-09:18Z: any time, any price, the side Auto holds
            side, _, why = mgauto.any_fav(inp, slug, t0=0)
        else:
            side, why = signal(inp["t"], lead, inp.get("askUp"), inp.get("askDown"))
        if not side:
            return self.say(why, lead=None if lead is None else round(lead, 1))
        left, st = room(s, now)
        if st["lost"] >= S2["halt"]:
            self.done.add(slug)
            return self.say(f"S2 lost {st['lost']} today: stopped until midnight Chicago")
        stake = min(stake_of(s), left)
        if stake < 1.0:
            self.done.add(slug)
            return self.say(f"S2 day cap reached (${cap_of(s):.0f}): stopped until midnight Chicago")
        self.next_at = now + 2
        tq = time.time()  # fast: the socket's bid/ask as the second feed and no positions read (order-path speed, 2026-12-08)
        q = trade.quote({"slug": slug, "side": side, "action": "BUY", "usd": stake, "market": True, "fast": True, "strategy": "s2"})
        lat = {"quote": round((time.time() - tq) * 1000)}
        plan, tick, mq = q.get("plan") or {}, q.get("tick") or 0.01, q.get("min_qty") or 1.0
        if not q.get("live") or not (plan.get("qty") or 0) > 0:
            return self.say(f"{side}: no order, {plan.get('why_none') or 'nothing to buy at the price'}")
        limit = min(plan["limit"], trade.floor_to(S2["hi"] + EPS, tick))
        qty = min(plan["qty"], trade.floor_to(stake / limit + EPS, mq))
        if (plan.get("best") or 0) > S2["hi"] + EPS or qty <= 0:
            return self.say(f"{side}: best offer {(plan.get('best') or 0) * 100:.0f}c is over 98c")
        r = trade.place({"rule": "s2", "slug": slug, "side": side, "action": "BUY", "qty": qty, "limit": limit,
                         "nonce": f"s2-{os.urandom(6).hex()}", "strategy": "s2", "auto": True, "server": True, "lat": lat,
                         "price": plan.get("best"), "ctx": {"lead_bps": None if lead is None else round(lead, 2), "t": round(inp["t"], 1)}})
        last = {"slug": slug, "side": side, "stake": stake, "lead_bps": None if lead is None else round(lead, 1), "filled": r.get("filled"), "avg": r.get("avg"),
                "usd": r.get("usd"), "error": r.get("error"), "at": round(now, 1)}
        if r.get("http") == -1:  # no answer: it MAY have filled, so never send a second one into this window
            self.done.add(slug)
        if r.get("filled"):
            self.done = {x for x in self.done if x >= mgauto.slug_for(int(now) - 3600)} | {slug}
            return self.say(f"bought {r['filled']:.2f} {side} at {r['avg'] * 100:.0f}c = ${r['usd']:.2f}", last=last)
        return self.say(f"{side}: not filled, {r.get('error') or 'the price moved'}", last=last)

    def run(self, period=0.25):
        while True:
            t0 = self.clock()
            try:
                self.step()
            except trade.Refused as e:
                self.say(f"refused: {e}")
                self.next_at = self.clock() + (1.1 if "one order a second" in str(e) else 30)
            except Exception as e:  # never echo anything that could hold the key
                self.say(f"error: {type(e).__name__}")
                self.next_at = self.clock() + 5
            time.sleep(max(0.2, period - (self.clock() - t0)))


RUNNER = None


def start_thread(relay=None, cb=None):
    global RUNNER
    RUNNER = Runner(relay, cb=cb)
    threading.Thread(target=RUNNER.run, name="s2live", daemon=True).start()
    return RUNNER


def status(now=None):
    out = {"running": bool(RUNNER)}
    if RUNNER:
        with RUNNER.lock:
            out.update(RUNNER.status)
    try:
        s = trade.settings()
        left, st = room(s, now)
        out.update({"today": st, "room": left, "stake": stake_of(s), "cap": cap_of(s), "s2_live": bool(s.get("s2_live"))})
    except Exception as e:
        out["today_error"] = type(e).__name__
    return out
