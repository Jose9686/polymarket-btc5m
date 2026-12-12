"""late99 on PAPER (the owner, 2026-12-08 22:22Z "sure", to "Want me to paper trade late99 next to S2 now?").

The rule from the study of the owner's own hand bets (research/owner_manual, rule 19; picked on Oct 22-Nov 15, passed on
Nov 16-Dec 2), once per 5-minute BTC window:
  from 4:00, when the favourite's ask is 97-99c, its ask 30 s earlier was 96c or more, and BTC's lead toward it is at
  least 0.216 bps for every second left, buy it for the stake at no more than 99c and hold it to the result.

The PAPER bet never calls trade.place and never sends an order: the fill is simulated at the live book (trade.paper_fill,
the same walk paper Auto uses) and written to the journal's PAPER book as strategy "late99", its own row. It runs beside
real Auto and S2 whatever the Paper switch says, and nothing real counts or sizes against it.
  l99_paper  its switch, OFF by default.
  l99_stake  paper dollars a bet (default $60, the size the whole-system replay was run at).

REAL (the owner, 2026-12-08 22:41Z: "just do it with money lets be minimal ... a dollar here 2 dollars there"), beside the paper
bet, its own switch and its own money, like S2: one real order a window through trade.place as strategy "late99".
  l99_real        its switch, OFF by default. Needs the live switch on and the Paper switch off.
  l99_real_stake  real dollars a bet (default $2, $1-$10; the owner 22:43Z: "the ones that are really good put 10 bcks").
  l99_real_cap    the most it may lose in a day (default $10; set it above the stake or no bet fits): realized losses today + open bets at full cost.
"""
import json
import os
import re
import threading
import time

import journal
import mgauto
import trade

L99 = {"t0": 240, "t1": 294, "lo": 0.97, "hi": 0.99, "ask30": 0.96, "look": 30.0, "lps": 0.216}
EPS = 1e-9
fin = mgauto.fin


def stake_of(s):
    v = s.get("l99_stake")
    return float(v) if fin(v) and 1.0 <= v <= 1000.0 else 60.0


def real_stake(s):
    v = s.get("l99_real_stake")
    return float(v) if fin(v) and 1.0 <= v <= 10.0 else 2.0


def real_cap(s):
    v = s.get("l99_real_cap")
    return float(v) if fin(v) and 1.0 <= v <= 50.0 else 10.0


def real_room(s, now=None, rows=None):
    """Dollars real late99 may still put at risk today (Chicago day): cap + realized loss (wins never raise it) - open bets."""
    now = now or time.time()
    rows = rows if rows is not None else journal.bets(now=now)
    d = journal.day_of(now)
    mine = [b for b in rows if b["book"] == "real" and b.get("strategy") == "late99"]
    pnl = sum(b["pnl"] for b in mine if b["pnl"] is not None and b["closed_at"] and journal.day_of(b["closed_at"]) == d)
    open_usd = sum((b["buy_usd"] or 0) + (b["fee"] or 0) for b in mine if b["pnl"] is None)
    return round(real_cap(s) + min(0.0, pnl) - open_usd, 2)


def has_real(slug, events=None):
    return any(e.get("ev") == "fill" and e.get("book") == "real" and e.get("slug") == slug and e.get("strategy") == "late99"
               and e.get("action") == "BUY" for e in (events if events is not None else journal._events()))


def check_order(req, s, qty, limit, slug, now):
    """trade.check's gate for strategy "late99": its own switch, the server only, BTC 5m, 4:00-4:54, at most 99c, its stake, one a window, its day cap."""
    if s.get("l99_real") is not True:
        raise trade.Refused("late99 real is OFF")
    if req.get("server") is not True:
        raise trade.Refused("late99 orders come from the server only")
    if journal.BOOK == "paper":
        raise trade.Refused("late99 real does not run while the Paper switch is on")
    w = journal.window_of(slug)
    if not w or w[2] != "5m" or w[3] != "btc":
        raise trade.Refused("late99 trades BTC 5-minute windows only")
    if not w[0] + L99["t0"] <= now <= w[0] + L99["t1"] + 2:
        raise trade.Refused("late99 enters between 4:00 and 4:54 only")
    if limit > L99["hi"] + EPS:
        raise trade.Refused(f"late99 never pays over {L99['hi'] * 100:.0f}c")
    if qty * limit > real_stake(s) + 0.01:
        raise trade.Refused(f"late99 order ${qty * limit:.2f} is over its ${real_stake(s):.2f} stake")
    if has_real(slug):
        raise trade.Refused("late99 already bought this window")
    cost = qty * limit + trade.FEE_COEF * qty * limit * (1 - limit)
    left = real_room(s, now)
    if cost > left + 0.005:
        raise trade.Refused(f"late99 day cap: ${max(0.0, left):.2f} left of ${real_cap(s):.0f}")


def ask_before(hist, side, at):
    """The side's ask from the newest sample at or before `at` (and no more than 10 s older), else None."""
    k = 1 if side == "Up" else 2
    old = [h for h in hist if at - 10 <= h[0] <= at and fin(h[k])]
    return old[-1][k] if old else None


WIDE = {"lo": 0.95, "ask30": 0.94}  # l99_from95 (OFF until switched on): the owner 2026-12-10 02:03Z "why not do it at 95% ... 95-99 ... in mine too",
# 02:05Z "no backtest". NOT backtested as a rule; the study's nearest result (92-97c late favourite) lost 0.3-1.6% per dollar.


def band(s):
    """(lowest ask, lowest ask 30 s earlier) the rule accepts: 97c/96c, or 95c/94c with l99_from95."""
    return (WIDE["lo"], WIDE["ask30"]) if (s or {}).get("l99_from95") is True else (L99["lo"], L99["ask30"])


def signal(t, lead, ask_up, ask_down, hist, now, s=None):
    """-> (side or None, why). lead = BTC vs the target in bps (signed); hist = [(time, askUp, askDown)]."""
    lo, lo30 = band(s)
    if not fin(t) or not L99["t0"] <= t <= L99["t1"]:
        return None, "starts at 4:00" if fin(t) and t < L99["t0"] else "ended for this window"
    if not (fin(ask_up) and fin(ask_down)):
        return None, "no live ask"
    side, a = ("Up", ask_up) if ask_up >= ask_down else ("Down", ask_down)
    if not lo - EPS <= a <= L99["hi"] + EPS:
        return None, f"{side} ask {a * 100:.0f}c, needs {lo * 100:.0f}-99c"
    a30 = ask_before(hist, side, now - L99["look"])
    if a30 is None:
        return None, f"{side}: no ask from 30 s ago yet"
    if a30 < lo30 - EPS:
        return None, f"{side} was {a30 * 100:.0f}c 30 s ago, needs {lo30 * 100:.0f}c"
    if not fin(lead):
        return None, "no price vs target yet"
    toward = lead if side == "Up" else -lead
    need = L99["lps"] * max(1.0, 300 - t)
    if toward < need - EPS:
        return None, f"{side} ahead {toward:.1f} bps, needs {need:.1f} with {300 - t:.0f} s left"
    return side, f"{side} ahead {toward:.0f} bps at {a * 100:.0f}c"


def has_bet(slug, events=None):
    return any(e.get("ev") == "fill" and e.get("book") == "paper" and e.get("slug") == slug and e.get("strategy") == "late99"
               for e in (events if events is not None else journal._events()))


class Runner:
    """Reads prices through its own mgauto.Auto (feed + inputs only, like S2), so it runs whatever Auto and S2 are doing."""
    REASONS = "late99_reasons.jsonl"

    def __init__(self, relay=None, clock=time.time, cb=None):
        self.clock = clock
        self.px = mgauto.Auto(relay, clock=clock, cb=cb)
        self.done = set()
        self.done_real = set()
        self.next_real = 0.0
        self.hist = []
        self.next_at = 0.0
        self.lock = threading.Lock()
        self.status = {"on": False, "why": "starting", "at": None, "last": None}
        self.last_kind = None

    def say(self, why, **kw):
        with self.lock:
            self.status = {**self.status, "why": why, "at": round(self.clock(), 1), **kw}
        if trade.ORDER_LOG:
            now = self.clock()
            start = int(now // mgauto.SEC * mgauto.SEC)
            kind = (start, re.sub(r"[-+]?\d+(\.\d+)?", "#", why))
            if kind != self.last_kind:
                self.last_kind = kind
                try:
                    with open(os.path.join(os.path.dirname(trade.ORDER_LOG), self.REASONS), "a") as f:
                        f.write(json.dumps({"at": round(now, 1), "slug": mgauto.slug_for(start), "t": round(now - start, 1), "why": why}) + "\n")
                except OSError:
                    pass
        return None

    def fill(self, slug, side, stake, now, ctx):
        """The paper bet: walk the live book up to 99c, as paper Auto's fills do. Nothing is sent anywhere."""
        s = trade.settings()
        tick, mq = trade.fetch_meta(slug)
        limit = trade.floor_to(L99["hi"] + EPS, tick)
        qty = trade.floor_to(stake / limit + EPS, mq)
        if qty <= 0:
            return None
        scen = s.get("paper_exec") if s.get("paper_exec") in trade.SCENARIOS else "realistic"
        nonce = f"l99-{os.urandom(6).hex()}"
        with trade._lock:
            if trade.PAPER_LATENCY > 0:
                time.sleep(trade.PAPER_LATENCY)
            book, top = trade.fetch_book(slug), trade.fetch_top(slug)
            lv = trade.LIVE_TOP(slug) if trade.LIVE_TOP else None
            live = (lv.get("bid"), lv.get("ask")) if isinstance(lv, dict) and (lv.get("bid") or lv.get("ask")) else None
            filled, avg = trade.paper_fill(slug, side, "BUY", qty, limit, book=book, top=top, scenario=scen, tick=tick, seed=nonce, live=live)
        out = {"filled": filled, "avg": avg, "usd": round(filled * avg, 2) if filled else 0.0,
               "fee": round(trade.PAPER_FEE * filled * avg * (1 - avg), 2) if filled else 0.0}
        trade._log({"event": "order", "paper": True, "slug": slug, "side": side, "action": "BUY", "qty": qty, "limit": limit, "strategy": "late99",
                    "auto": True, "rule": "late99", "http": 200, "order_id": f"paper-{nonce}", "paper_exec": scen, "paper_live": bool(live), **out})
        if filled:
            journal.add_fill("paper", "late99", slug, side, "BUY", filled, avg, out["usd"], out["fee"], oid=f"paper-{nonce}", ctx=ctx, auto=True)
        return out

    def real(self, slug, side, s, now, ctx):
        """The real bet: one small order at no more than 99c through trade.place (every server guard applies). -> a note."""
        import account
        if not s.get("live") or not account.configured() or journal.BOOK == "paper":
            return "real: needs the live switch on and Paper off"
        stake = min(real_stake(s), real_room(s, now))
        if stake < 1.0:
            self.done_real.add(slug)
            return f"real: day cap reached (${real_cap(s):.0f})"
        self.next_real = now + 2
        tq = time.time()  # fast: the socket's bid/ask as the second feed and no positions read (order-path speed, 2026-12-08)
        q = trade.quote({"slug": slug, "side": side, "action": "BUY", "usd": stake, "market": True, "fast": True, "strategy": "late99"})
        lat = {"quote": round((time.time() - tq) * 1000)}
        plan, tick, mq = q.get("plan") or {}, q.get("tick") or 0.01, q.get("min_qty") or 1.0
        if not q.get("live") or not (plan.get("qty") or 0) > 0:
            return f"real: no order, {plan.get('why_none') or 'nothing to buy at the price'}"
        limit = min(plan["limit"], trade.floor_to(L99["hi"] + EPS, tick))
        qty = min(plan["qty"], trade.floor_to(stake / limit + EPS, mq))
        if (plan.get("best") or 0) > L99["hi"] + EPS or qty <= 0:
            return f"real: best offer {(plan.get('best') or 0) * 100:.0f}c is over 99c, or ${stake:.2f} buys under one share"
        try:
            r = trade.place({"rule": "late99", "slug": slug, "side": side, "action": "BUY", "qty": qty, "limit": limit,
                             "nonce": f"l99r-{os.urandom(6).hex()}", "strategy": "late99", "auto": True, "server": True, "lat": lat,
                             "price": plan.get("best"), "ctx": ctx})
        except trade.Refused as e:
            self.next_real = now + (1.1 if "one order a second" in str(e) else 15)
            return f"real refused: {e}"
        if r.get("http") == -1 or r.get("filled"):  # no answer MAY have filled: never a second one into this window
            self.done_real = {x for x in self.done_real if x >= mgauto.slug_for(int(now) - 3600)} | {slug}
        if r.get("filled"):
            with self.lock:
                self.status["last_real"] = {"slug": slug, "side": side, "filled": r["filled"], "avg": r["avg"], "usd": r["usd"], "at": round(now, 1)}
            return f"real: bought {r['filled']:.2f} {side} at {r['avg'] * 100:.0f}c = ${r['usd']:.2f}"
        return f"real: not filled, {r.get('error') or 'the price moved'}"

    def step(self):
        now = self.clock()
        s = trade.settings()
        paper, real = s.get("l99_paper") is True, s.get("l99_real") is True
        with self.lock:
            self.status["on"], self.status["stake"] = paper, stake_of(s)
            self.status["real_on"], self.status["real_stake"] = real, real_stake(s)
        if not (paper or real):
            return self.say("late99 is OFF")
        start = int(now // mgauto.SEC * mgauto.SEC)
        t = now - start
        slug = mgauto.slug_for(start)
        self.px.feed()
        if t >= 1 and start not in self.px.basis:
            self.px.inputs(start, now)
        if t < L99["t0"] - L99["look"] - 5 or t > L99["t1"]:
            return self.say("waiting for 4:00" if t < L99["t0"] else "waiting for the next window")
        do_paper = paper and slug not in self.done and now >= self.next_at
        do_real = real and slug not in self.done_real and now >= self.next_real
        if not (do_paper or do_real):
            return None
        slug, inp = self.px.inputs(start, now)
        self.hist = [h for h in self.hist if now - h[0] <= L99["look"] + 15] + [(now, inp.get("askUp"), inp.get("askDown"))]
        if t < L99["t0"]:
            return self.say("waiting for 4:00")
        lead = (inp["price"] / inp["strike"] - 1) * 1e4 if fin(inp.get("price")) and fin(inp.get("strike")) and inp["strike"] > 0 else None
        side, why = signal(inp["t"], lead, inp.get("askUp"), inp.get("askDown"), self.hist, now, s)
        if not side:
            return self.say(why)
        ctx = {"lead_bps": round(lead, 2), "t": round(inp["t"], 1)}
        notes = []
        if do_real:  # the real order first: it is the one racing the clock
            if has_real(slug):
                self.done_real.add(slug)
            else:
                notes.append(self.real(slug, side, s, now, ctx))
        if do_paper:
            if has_bet(slug):
                self.done.add(slug)
            else:
                self.next_at = now + 2
                r = self.fill(slug, side, stake_of(s), now, ctx)
                if r and r.get("filled"):
                    self.done = {x for x in self.done if x >= mgauto.slug_for(int(now) - 3600)} | {slug}
                    with self.lock:
                        self.status["last"] = {"slug": slug, "side": side, "filled": r["filled"], "avg": r["avg"], "usd": r["usd"], "at": round(now, 1)}
                    notes.append(f"paper: bought {r['filled']:.2f} {side} at {r['avg'] * 100:.0f}c = ${r['usd']:.2f}")
                else:
                    notes.append(f"paper: {side} no fill at 99c or under")
        return self.say("; ".join(notes)) if notes else None

    def run(self, period=0.25):
        while True:
            t0 = self.clock()
            try:
                self.step()
            except Exception as e:  # never echo anything that could hold the key
                self.say(f"error: {type(e).__name__}")
                self.next_at = self.clock() + 5
            time.sleep(max(0.2, period - (self.clock() - t0)))


RUNNER = None


def start_thread(relay=None, cb=None):
    global RUNNER
    RUNNER = Runner(relay, cb=cb)
    threading.Thread(target=RUNNER.run, name="late99", daemon=True).start()
    return RUNNER


def status():
    out = {"running": bool(RUNNER)}
    if RUNNER:
        with RUNNER.lock:
            out.update(RUNNER.status)
    return out
