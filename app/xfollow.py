"""Follow-the-crossing PAPER test on Polymarket US (the owner, 2026-11-28: "right now its choppy we should have a strategy for when
its choppy"; he picked "Yes, build the paper test"). NO ORDERS: this module never imports or calls trade.place.

The study (research/btc5m_chop, polymarket.com ticks): each time BTC crosses the window's target, buying the side it crossed
TO at 30-70c, $10 flat, held, made money only when filled fast: +$142 on 57 fresh bets at 0.3 s, +$91 at 1 s (CI spans 0),
about $0 at 2 s, -$46 at 3 s. The edge is the book reacting late. This measures the same thing on the US app.

WHAT IT RECORDS, for every crossing in every BTC 5-minute window (spot = Coinbase moved onto the app's target, 5 bps
hysteresis: price must go from 5 bps above the target to 5 bps below, or back):
  the Coinbase tick time of the crossing, the US ask of the side crossed TO at detection and 0.3 / 1 / 2 / 3 s after the
  tick, and the US mid at each, so the book's lag can be measured directly.
THE PAPER BET: the window's FIRST crossing only, before 4:45, priced at the 1 s ask, taken if that ask is 30-70c. $10, held
to the US result, fee 0.085 x q x p x (1-p). The same bet is also scored at the 0.3 / 2 / 3 s asks, so the report shows how
much each second of delay costs on this venue.
Ledger: <cache>/xfollow_paper.jsonl (its own file; never the trade journal, so no paper or real limit is touched).
Status + running score: GET /api/xfollow.
"""
import json
import os
import threading
import time

import journal
import mgauto

RULE = {"H": 5.0, "lo": 0.30, "hi": 0.70, "T": 285.0, "stake": 10.0, "fee": 0.085}
DELAYS = (0.0, 0.3, 1.0, 2.0, 3.0)
BET_DELAY = 1.0
FILE = None
EPS = 1e-9


def fin(x):
    return mgauto.fin(x)


def _append(rec):
    if not FILE:
        return
    with open(FILE, "a") as f:
        f.write(json.dumps(rec) + "\n")


def events(path=None):
    path = path or FILE
    out = []
    if not path or not os.path.exists(path):
        return out
    with open(path) as f:
        for line in f:
            try:
                out.append(json.loads(line))
            except ValueError:
                pass
    return out


class Cross:
    """Crossing detector for one window: feed (ms, spot) ticks in order; returns the new side on a crossing, else None."""

    def __init__(self, strike, H=RULE["H"]):
        self.k, self.h, self.side, self.n = strike, H / 1e4, 0, 0

    def tick(self, px):
        d = (px - self.k) / self.k
        s = 1 if d > self.h + EPS else (-1 if d < -self.h - EPS else 0)
        hit = None
        if s and self.side and s != self.side:
            self.n += 1
            hit = "Up" if s > 0 else "Down"
        if s:
            self.side = s
        return hit


def pnl(ask, won, rule=RULE):
    """Paper P&L of a $stake buy at ask held to the result, or None if the ask is outside the band."""
    if not fin(ask) or not rule["lo"] - EPS <= ask <= rule["hi"] + EPS:
        return None
    q = rule["stake"] / ask
    return round((q if won else 0.0) - rule["stake"] - rule["fee"] * q * ask * (1 - ask), 4)


def score(evs):
    """Running score of the paper bets by fill delay, from the ledger."""
    res = {e["slug"]: e["winner"] for e in evs if e.get("ev") == "result"}
    wl = [e for e in evs if e.get("ev") == "window"]
    out = {"crossings": sum(1 for e in evs if e.get("ev") == "cross"), "windows_settled": len(res), "by_delay": {},
           "windows_logged": len(wl), "windows_with_crossing": sum(1 for e in wl if e.get("crossings")),
           "windows_no_ticks": sum(1 for e in wl if not e.get("ticks"))}
    firsts = [e for e in evs if e.get("ev") == "cross" and e.get("n") == 1 and e.get("t", 999) <= RULE["T"]]
    lags = [e["lag_ms"] for e in evs if e.get("ev") == "cross" and fin(e.get("lag_ms"))]
    if lags:
        lags = sorted(lags)
        out["book_lag_ms_median"] = lags[len(lags) // 2]
        out["book_lag_n"] = len(lags)
    for d in DELAYS:
        xs = []
        for e in firsts:
            if e["slug"] not in res:
                continue
            p = pnl((e.get("ask") or {}).get(str(d)), res[e["slug"]] == e["side"])
            if p is not None:
                xs.append(p)
        out["by_delay"][str(d)] = {"bets": len(xs), "net": round(sum(xs), 2), "won": sum(1 for x in xs if x > 0),
                                   "per_dollar": round(sum(xs) / (len(xs) * RULE["stake"]), 4) if xs else None}
    return out


class Runner:
    """Reads prices through its own mgauto.Auto (feed + inputs + top only; Auto.step is never called)."""

    def __init__(self, relay=None, clock=time.time, cb=None, fetch_result=None):
        self.clock = clock
        self.px = mgauto.Auto(relay, clock=clock, cb=cb)
        self.fetch_result = fetch_result or journal.fetch_result
        self.win = None  # (start, Cross, last tick ms)
        self.pending = []  # crossing records still sampling their later asks
        self.unsettled = {}  # slug -> window end
        self.tried = {}
        self.lock = threading.Lock()
        self.status = {"why": "starting", "at": None}
        self.diag = {"windows_watched": 0, "ticks": 0, "lead_bps": None, "max_abs_lead_bps": None,
                     "errors": 0}

    def say(self, why):
        with self.lock:
            self.status = {"why": why, "at": round(self.clock(), 1), **self.diag}

    def close_window(self):
        """Log the window just watched (also the ones with no crossing), so the score has its denominator."""
        if not self.win:
            return
        st, cr, _ = self.win
        _append({"ev": "window", "slug": mgauto.slug_for(st), "start": st, "crossings": cr.n, "ticks": self.diag["ticks"],
                 "max_abs_lead_bps": self.diag["max_abs_lead_bps"], "strike": round(cr.k, 2)})

    def quote(self, slug, side):
        bid, ask = self.px.top(slug)
        if side == "Up":
            a = ask
        else:
            a = 1 - bid if fin(bid) else None
        mid = (bid + ask) / 2 if fin(bid) and fin(ask) else None
        return (round(a, 4) if fin(a) else None), (round(mid, 4) if fin(mid) else None)

    def sample(self, now_ms):
        keep = []
        for rec in self.pending:
            for d in DELAYS:
                k = str(d)
                if k not in rec["ask"] and now_ms >= rec["cb_ms"] + d * 1000:
                    a, m = self.quote(rec["slug"], rec["side"])
                    rec["ask"][k], rec["up_mid"][k] = a, m
                    rec["at_ms"][k] = now_ms - rec["cb_ms"]
            # lag: the first moment the book's mid shows the new side ahead (Up mid over 50c after an Up crossing)
            _, m = self.quote(rec["slug"], "Up")
            if rec.get("lag_ms") is None and fin(m) and ((m > 0.5) == (rec["side"] == "Up")) and m != 0.5:
                rec["lag_ms"] = now_ms - rec["cb_ms"]
            if all(str(d) in rec["ask"] for d in DELAYS) and (rec.get("lag_ms") is not None or now_ms - rec["cb_ms"] > 10000):
                rec["bet"] = rec["n"] == 1 and rec["t"] <= RULE["T"] and pnl(rec["ask"].get(str(BET_DELAY)), True) is not None
                _append(rec)
            else:
                keep.append(rec)
        self.pending = keep

    def settle(self, now):
        for slug, end in list(self.unsettled.items()):
            if now < end + 20 or now - self.tried.get(slug, 0) < 45:
                continue
            if now > end + 86400:
                self.unsettled.pop(slug)
                continue
            self.tried[slug] = now
            try:
                r = self.fetch_result(slug)
            except Exception:
                r = None
            if r:
                _append({"ev": "result", "slug": slug, "winner": r[0], "settle": r[1], "target": r[2], "at": round(now, 1)})
                self.unsettled.pop(slug)

    def step(self):
        now = self.clock()
        now_ms = int(now * 1000)
        self.px.feed()
        start = int(now // mgauto.SEC * mgauto.SEC)
        slug = mgauto.slug_for(start)
        if self.pending:
            self.sample(now_ms)
        self.settle(now)
        if now - start < 1:
            return self.say("waiting for the window to open")
        if self.win is None or self.win[0] != start:
            _, inp = self.px.inputs(start, now)  # pins the basis; strike = the app's target
            if not fin(inp.get("strike")) or start not in self.px.basis:
                return self.say("no target yet")
            self.close_window()
            self.win = [start, Cross(inp["strike"]), start * 1000]
            self.diag = {"windows_watched": self.diag["windows_watched"] + 1, "ticks": 0, "lead_bps": None, "max_abs_lead_bps": None,
                         "errors": self.diag.get("errors", 0)}
        st, cr, last_ms = self.win
        b = self.px.basis.get(st, 0.0)
        for ms, p in self.px.ticks:
            if ms <= last_ms or ms < st * 1000 or ms >= (st + mgauto.SEC) * 1000:
                continue
            side = cr.tick(p + b)
            self.win[2] = last_ms = ms
            lead = round((p + b - cr.k) / cr.k * 1e4, 1)
            self.diag["ticks"] += 1
            self.diag["lead_bps"] = lead
            self.diag["max_abs_lead_bps"] = max(abs(lead), self.diag["max_abs_lead_bps"] or 0.0)
            if side:
                a, m = self.quote(slug, side)
                rec = {"ev": "cross", "slug": slug, "start": st, "n": cr.n, "side": side, "t": round(ms / 1000 - st, 2),
                       "cb_ms": ms, "det_ms": now_ms - ms, "spot": round(p + b, 2), "strike": round(cr.k, 2),
                       "ask": {}, "up_mid": {}, "at_ms": {}, "lag_ms": None}
                self.pending.append(rec)
                self.unsettled[slug] = st + mgauto.SEC
        if self.pending:
            self.sample(now_ms)
        return self.say(f"watching: {cr.n} crossings this window")

    def run(self, period=0.1):
        while True:
            t0 = self.clock()
            try:
                self.step()
            except Exception as e:
                self.diag["errors"] = self.diag.get("errors", 0) + 1
                self.say(f"error: {type(e).__name__}")
            time.sleep(max(0.05, period - (self.clock() - t0)))


RUNNER = None


def start_thread(cache_dir, relay=None, cb=None):
    global RUNNER, FILE
    FILE = os.path.join(cache_dir, "xfollow_paper.jsonl")
    RUNNER = Runner(relay, cb=cb)
    threading.Thread(target=RUNNER.run, name="xfollow", daemon=True).start()
    return RUNNER


def status():
    out = {"running": bool(RUNNER), "paper_only": True, "rule": RULE}
    if RUNNER:
        with RUNNER.lock:
            out.update(RUNNER.status)
    try:
        out["score"] = score(events())
    except Exception as e:
        out["score_error"] = type(e).__name__
    return out
