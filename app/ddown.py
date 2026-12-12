"""Double down on PAPER (the owner, 2026-12-11 12:17Z: "Can we do double down?" / "No like if we are extremely is going our
way we do another bet").

Once per 5-minute BTC window, when Auto already holds a side and the window is going strongly that way, a SECOND bet on
the same side, held to the result:
  from 2:00 to 4:45, at least 5 s after Auto's bet, BTC on our side of the target by dd_lead bps or more (the projected
  60-s settlement average from 4:00, as Auto reads it), and our side's ask inside dd_lo..dd_hi cents.
Backtest 2026-12-11 (research/us_filters/doubledown.py, 10,760 US windows): 0 of 200 setups pass; the least bad family is
lead 15+ bps at 90-95c (+2.5% / +1.3% per dollar by half, not significant), which is the default here.

PAPER ONLY. It never calls trade.place and never sends an order: the fill is simulated at the live book (trade.paper_fill)
and written to the journal's PAPER book as strategy "ddown", its own row. Auto, S2 and late99 never count it or sell it.
  dd_paper  its switch, OFF by default.
  dd_stake  paper dollars a bet (default $1, the size of Auto's first bet).
  dd_lead   bps BTC must be on our side (default 15).
  dd_lo, dd_hi  the price band in cents (default 90-95).

REAL (the owner, 2026-12-12 04:43Z: "Then let's turn it on when it's favorable then like automatically"; 04:44Z "Let's do 1.5"),
beside the paper bet, its own switch and its own money, like late99: one real order a window through trade.place as
strategy "ddown" (every server guard applies), and ONLY IN A CALM WINDOW: BTC has crossed the target at most dd_maxcross
times so far in this window (counted here on every loop tick from the window's first seconds; a window not watched from
its start is skipped). Backtest by window type: +9% per dollar with no crossings, -18% with 5+.
  dd_real        its switch, OFF by default. Needs the live switch on and the Paper switch off.
  dd_real_stake  real dollars a bet (default $1, $1-$10).
  dd_real_cap    the most it may lose in a day (default $10): realized losses today + open bets at full cost.
  dd_maxcross    the most crossings so far for a real bet (default 1; 0-20).
The paper bet is NOT filtered by crossings, so the two can be compared.
"""
import os
import threading
import time

import journal
import late99
import mgauto
import trade

T0, T1, GAP = 120, 285, 5.0
EPS = 1e-9
fin = mgauto.fin
NOT_AUTO = ("s2", "coinauto", "late99", "ddown", "app")


def params(s):
    num = lambda k, d, lo, hi: float(s[k]) if fin(s.get(k)) and lo <= s[k] <= hi else d
    lo, hi = num("dd_lo", 90.0, 50.0, 99.0), num("dd_hi", 95.0, 50.0, 99.0)
    if lo > hi:
        lo, hi = 90.0, 95.0
    return {"stake": num("dd_stake", 1.0, 1.0, 100.0), "lead": num("dd_lead", 15.0, 5.0, 50.0), "lo": lo / 100, "hi": hi / 100}


def real_stake(s):
    v = s.get("dd_real_stake")
    return float(v) if fin(v) and 1.0 <= v <= 10.0 else 1.0


def real_cap(s):
    v = s.get("dd_real_cap")
    return float(v) if fin(v) and 1.0 <= v <= 50.0 else 10.0


def max_cross(s):
    v = s.get("dd_maxcross")
    return int(v) if fin(v) and 0 <= v <= 20 else 1


def real_room(s, now=None, rows=None):
    """Dollars the real double down may still put at risk today (Chicago day): cap + realized loss (wins never raise it) - open bets."""
    now = now or time.time()
    rows = rows if rows is not None else journal.bets(now=now)
    d = journal.day_of(now)
    mine = [b for b in rows if b["book"] == "real" and b.get("strategy") == "ddown"]
    pnl = sum(b["pnl"] for b in mine if b["pnl"] is not None and b["closed_at"] and journal.day_of(b["closed_at"]) == d)
    open_usd = sum((b["buy_usd"] or 0) + (b["fee"] or 0) for b in mine if b["pnl"] is None)
    return round(real_cap(s) + min(0.0, pnl) - open_usd, 2)


def has_real(slug, events=None):
    return any(e.get("ev") == "fill" and e.get("book") == "real" and e.get("slug") == slug and e.get("strategy") == "ddown"
               and e.get("action") == "BUY" for e in (events if events is not None else journal._events()))


def check_order(req, s, qty, limit, slug, now):
    """trade.check's gate for strategy "ddown": its own switch, the server only, BTC 5m, 2:00-4:45, inside its price band, its
    stake, one a window, only on the side Auto already holds, its day cap."""
    if s.get("dd_real") is not True:
        raise trade.Refused("double down real is OFF")
    if req.get("server") is not True:
        raise trade.Refused("double down orders come from the server only")
    if journal.BOOK == "paper":
        raise trade.Refused("double down real does not run while the Paper switch is on")
    w = journal.window_of(slug)
    if not w or w[2] != "5m" or w[3] != "btc":
        raise trade.Refused("double down trades BTC 5-minute windows only")
    if not w[0] + T0 <= now <= w[0] + T1 + 2:
        raise trade.Refused("double down enters between 2:00 and 4:45 only")
    p = params(s)
    if limit > min(0.99, p["hi"] + 0.01) + EPS:
        raise trade.Refused(f"double down never pays over {min(99, p['hi'] * 100 + 1):.0f}c")
    if qty * limit > real_stake(s) + 0.01:
        raise trade.Refused(f"double down order ${qty * limit:.2f} is over its ${real_stake(s):.2f} stake")
    if has_real(slug):
        raise trade.Refused("double down already bought this window")
    mine = held(slug, now)
    if not mine or mine[0] != req.get("side"):
        raise trade.Refused("double down buys only the side Auto already holds")
    cost = qty * limit + trade.FEE_COEF * qty * limit * (1 - limit)
    left = real_room(s, now)
    if cost > left + 0.005:
        raise trade.Refused(f"double down day cap: ${max(0.0, left):.2f} left of ${real_cap(s):.0f}")


def crossings(path, basis, strike, start):
    """Times BTC crossed the target so far this window. path = [(time, Coinbase price)] kept by the loop. None when the
    window was not watched from its first 15 s (a restart mid-window): no count, no real bet."""
    if not path or not fin(strike) or strike <= 0 or path[0][0] > start + 15:
        return None
    n, prev = 0, None
    for _, px in path:
        d = px + (basis or 0.0) - strike
        sg = 1 if d > 0 else -1 if d < 0 else 0
        if sg and prev and sg != prev:
            n += 1
        if sg:
            prev = sg
    return n


def held(slug, now=None, rows=None):
    """Auto's own open bet in this window -> (side, when it was first bought) or None. The book Auto trades in (real, or
    paper while the Paper switch is on); S2, late99, the other coins, app bets and this rule's own bets do not count."""
    best = None
    for b in (rows if rows is not None else journal.recent_bets(now=now)):
        if b.get("slug") != slug or b.get("book") != journal.BOOK or b.get("strategy") in NOT_AUTO:
            continue
        if (b.get("buy_qty") or 0) - (b.get("sell_qty") or 0) <= 0.01 or b.get("first_at") is None:
            continue
        if best is None or b["first_at"] < best[1]:
            best = (b["side"], b["first_at"])
    return best


def signal(t, lead, ask_up, ask_down, mine, now, p):
    """-> (side or None, why). mine = held(); lead = BTC vs the target in bps (signed)."""
    if not fin(t) or not T0 <= t <= T1:
        return None, "starts at 2:00" if fin(t) and t < T0 else "ended for this window"
    if not mine:
        return None, "Auto holds nothing in this window"
    side, at = mine
    if now - at < GAP:
        return None, f"{side}: Auto's bet is under {GAP:.0f} s old"
    if not fin(lead):
        return None, "no price vs target yet"
    toward = lead if side == "Up" else -lead
    if toward < p["lead"] - EPS:
        return None, f"{side} ahead {toward:.1f} bps, needs {p['lead']:.0f}"
    a = ask_up if side == "Up" else ask_down
    if not fin(a):
        return None, "no live ask"
    if not p["lo"] - EPS <= a <= p["hi"] + EPS:
        return None, f"{side} ask {a * 100:.0f}c, needs {p['lo'] * 100:.0f}-{p['hi'] * 100:.0f}c"
    return side, f"{side} ahead {toward:.0f} bps at {a * 100:.0f}c"


def has_bet(slug, events=None):
    return any(e.get("ev") == "fill" and e.get("book") == "paper" and e.get("slug") == slug and e.get("strategy") == "ddown"
               for e in (events if events is not None else journal._events()))


class Runner(late99.Runner):
    """late99's runner (own price reader, reasons log) with this rule's signal and paper fill."""
    REASONS = "ddown_reasons.jsonl"

    def __init__(self, relay=None, clock=time.time, cb=None):
        super().__init__(relay, clock=clock, cb=cb)
        self.path, self.path_start = [], None

    def watch(self, start, now):
        """One BTC sample a loop tick, for the crossings count (the feed itself keeps only ~200 s)."""
        if self.path_start != start:
            self.path, self.path_start = [], start
        ticks = getattr(self.px, "ticks", None)
        if ticks:
            try:
                self.path.append((now, float(ticks[-1][1])))
            except (TypeError, ValueError, IndexError):
                pass

    def real(self, slug, side, s, p, now, ctx, cross):
        """The real bet: one small order inside the band through trade.place (every server guard applies). -> a note."""
        import account
        if not s.get("live") or not account.configured() or journal.BOOK == "paper":
            return "real: needs the live switch on and Paper off"
        if cross is None:
            self.done_real.add(slug)
            return "real: this window was not watched from its start, no crossings count"
        if cross > max_cross(s):
            return f"real: BTC crossed the target {cross} times so far, calm means {max_cross(s)} or fewer"
        stake = min(real_stake(s), real_room(s, now))
        if stake < 1.0:
            self.done_real.add(slug)
            return f"real: day cap reached (${real_cap(s):.0f})"
        self.next_real = now + 2
        tq = time.time()
        q = trade.quote({"slug": slug, "side": side, "action": "BUY", "usd": stake, "market": True, "fast": True, "strategy": "ddown"})
        lat = {"quote": round((time.time() - tq) * 1000)}
        plan, tick, mq = q.get("plan") or {}, q.get("tick") or 0.01, q.get("min_qty") or 1.0
        if not q.get("live") or not (plan.get("qty") or 0) > 0:
            return f"real: no order, {plan.get('why_none') or 'nothing to buy at the price'}"
        top = trade.floor_to(min(0.99, p["hi"] + 0.01) + EPS, tick)
        limit = min(plan["limit"], top)
        qty = min(plan["qty"], trade.floor_to(stake / limit + EPS, mq))
        if (plan.get("best") or 0) > top + EPS or qty <= 0:
            return f"real: best offer {(plan.get('best') or 0) * 100:.0f}c is over {top * 100:.0f}c, or ${stake:.2f} buys under one share"
        try:
            r = trade.place({"rule": "ddown", "slug": slug, "side": side, "action": "BUY", "qty": qty, "limit": limit,
                             "nonce": f"ddr-{os.urandom(6).hex()}", "strategy": "ddown", "auto": True, "server": True, "lat": lat,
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

    def fill(self, slug, side, p, now, ctx):
        s = trade.settings()
        tick, mq = trade.fetch_meta(slug)
        limit = trade.floor_to(min(0.99, p["hi"] + 0.01) + EPS, tick)
        qty = trade.floor_to(p["stake"] / limit + EPS, mq)
        if qty <= 0:
            return None
        scen = s.get("paper_exec") if s.get("paper_exec") in trade.SCENARIOS else "realistic"
        nonce = f"dd-{os.urandom(6).hex()}"
        with trade._lock:
            if trade.PAPER_LATENCY > 0:
                time.sleep(trade.PAPER_LATENCY)
            book, top = trade.fetch_book(slug), trade.fetch_top(slug)
            lv = trade.LIVE_TOP(slug) if trade.LIVE_TOP else None
            live = (lv.get("bid"), lv.get("ask")) if isinstance(lv, dict) and (lv.get("bid") or lv.get("ask")) else None
            filled, avg = trade.paper_fill(slug, side, "BUY", qty, limit, book=book, top=top, scenario=scen, tick=tick, seed=nonce, live=live)
        out = {"filled": filled, "avg": avg, "usd": round(filled * avg, 2) if filled else 0.0,
               "fee": round(trade.PAPER_FEE * filled * avg * (1 - avg), 2) if filled else 0.0}
        trade._log({"event": "order", "paper": True, "slug": slug, "side": side, "action": "BUY", "qty": qty, "limit": limit, "strategy": "ddown",
                    "auto": True, "rule": "ddown", "http": 200, "order_id": f"paper-{nonce}", "paper_exec": scen, "paper_live": bool(live), **out})
        if filled:
            journal.add_fill("paper", "ddown", slug, side, "BUY", filled, avg, out["usd"], out["fee"], oid=f"paper-{nonce}", ctx=ctx, auto=True)
        return out

    def step(self):
        now = self.clock()
        s = trade.settings()
        paper, real = s.get("dd_paper") is True, s.get("dd_real") is True
        p = params(s)
        with self.lock:
            self.status["on"], self.status["stake"] = paper, p["stake"]
            self.status["real_on"], self.status["real_stake"], self.status["max_cross"] = real, real_stake(s), max_cross(s)
        if not (paper or real):
            return self.say("double down is OFF")
        start = int(now // mgauto.SEC * mgauto.SEC)
        t = now - start
        slug = mgauto.slug_for(start)
        self.px.feed()
        self.watch(start, now)
        if t >= 1 and start not in self.px.basis:
            self.px.inputs(start, now)
        if t < T0 or t > T1:
            return self.say("waiting for 2:00" if t < T0 else "waiting for the next window")
        do_paper = paper and slug not in self.done and now >= self.next_at
        do_real = real and slug not in self.done_real and now >= self.next_real
        if not (do_paper or do_real):
            return None
        mine = held(slug, now)
        if not mine:
            self.next_at = self.next_real = now + 1
            return self.say("Auto holds nothing in this window")
        slug, inp = self.px.inputs(start, now)
        lead = (inp["price"] / inp["strike"] - 1) * 1e4 if fin(inp.get("price")) and fin(inp.get("strike")) and inp["strike"] > 0 else None
        side, why = signal(inp["t"], lead, inp.get("askUp"), inp.get("askDown"), mine, now, p)
        if not side:
            return self.say(why)
        cross = crossings(self.path, getattr(self.px, "basis", {}).get(start, 0.0), inp.get("strike"), start)
        with self.lock:
            self.status["cross"] = cross
        ctx = {"lead_bps": round(lead, 2), "t": round(inp["t"], 1), "cross": cross}
        notes = []
        if do_real:  # the real order first
            if has_real(slug):
                self.done_real.add(slug)
            else:
                notes.append(self.real(slug, side, s, p, now, ctx, cross))
        if do_paper:
            if has_bet(slug):
                self.done.add(slug)
            else:
                self.next_at = now + 2
                r = self.fill(slug, side, p, now, ctx)
                if r and r.get("filled"):
                    self.done = {x for x in self.done if x >= mgauto.slug_for(int(now) - 3600)} | {slug}
                    with self.lock:
                        self.status["last"] = {"slug": slug, "side": side, "filled": r["filled"], "avg": r["avg"], "usd": r["usd"], "at": round(now, 1)}
                    notes.append(f"paper: bought {r['filled']:.2f} {side} at {r['avg'] * 100:.0f}c = ${r['usd']:.2f}")
                else:
                    notes.append(f"paper: {side} no fill at {min(99, p['hi'] * 100 + 1):.0f}c or under")
        return self.say("; ".join(notes)) if notes else None


RUNNER = None


def start_thread(relay=None, cb=None):
    global RUNNER
    RUNNER = Runner(relay, cb=cb)
    threading.Thread(target=RUNNER.run, name="ddown", daemon=True).start()
    return RUNNER


def status():
    out = {"running": bool(RUNNER)}
    if RUNNER:
        with RUNNER.lock:
            out.update(RUNNER.status)
    return out
