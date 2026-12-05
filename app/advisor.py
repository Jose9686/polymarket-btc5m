"""The bet-sizing advisor's PAPER shadow book (the owner, 2026-11-20: "run the new system alongside the existing strategy and compare").

The page's advisor (js/advisor.js) posts each BUY it recommends; this module records it as a paper bet at the live ask, holds it to the
official Polymarket US result, and scores it beside the owner's real bets and the paper martingale book from journal.py. It never sends an
order. The rules are enforced HERE, on the server, so two open phones or a buggy page cannot break them:
  - 5-minute windows only (the model is not validated on 15 minutes), at most ONE bet per window (the no-recovery baseline),
    no entry after 4:00 into the window, $10 per bet, and only with a positive edge after the model's error margin;
  - a $100 daily loss budget, worst case: realized loss today + every unsettled bet at full cost + the new bet <= $100.
    The day is America/Chicago and resets at midnight there (journal.py's clock), never at a new window.
Log: <cache>/advisor.jsonl, append-only (bet / result events).
"""
import json
import os
import threading
import time

import journal
from journal import Refused, _f

FILE = None
FEE = 0.06
PER_BET, DAILY, LAST_ENTRY = 10.0, 100.0, 240
_lock = threading.RLock()


def _append(rec):
    if not FILE:
        return
    with _lock:
        os.makedirs(os.path.dirname(FILE), exist_ok=True)
        with open(FILE, "a") as f:
            f.write(json.dumps(rec, separators=(",", ":")) + "\n")


def _events():
    if not FILE or not os.path.exists(FILE):
        return []
    out = []
    with open(FILE) as f:
        for line in f:
            try:
                e = json.loads(line)
                if isinstance(e, dict):
                    out.append(e)
            except ValueError:
                continue
    return out


def bets(now=None, events=None):
    """The log folded into bets, newest first: status open | waiting | won | lost, and pnl once settled."""
    now = now or time.time()
    evs = _events() if events is None else events
    res = {e["slug"]: e["winner"] for e in evs if e.get("ev") == "result" and e.get("winner") in ("Up", "Down")}
    out = []
    for e in evs:
        if e.get("ev") != "bet":
            continue
        b = dict(e)
        w = res.get(b["slug"])
        if w:
            won = w == b["side"]
            b.update(status="won" if won else "lost", winner=w, pnl=round((b["qty"] - b["usd"]) if won else -b["usd"], 2), closed_at=b["end"])
        else:
            b.update(status="open" if now < b["end"] else "waiting", winner=None, pnl=None, closed_at=None)
        b["day"] = journal.day_of(b["closed_at"] or b["at"])
        out.append(b)
    out.sort(key=lambda b: -b["at"])
    return out


def today(now=None, rows=None):
    now = now or time.time()
    rows = bets(now) if rows is None else rows
    d = journal.day_of(now)
    pnl = round(sum(b["pnl"] for b in rows if b["pnl"] is not None and b["day"] == d), 2)
    open_usd = round(sum(b["usd"] for b in rows if b["pnl"] is None), 2)
    left = round(max(0.0, DAILY + min(0.0, pnl) - open_usd), 2)
    return {"day": d, "pnl": pnl, "open_usd": open_usd, "budget": DAILY, "budget_left": left, "locked": left < 1, "resets_at": journal.next_midnight(now)}


def add_bet(d, now=None):
    """Validate one recommended bet and record it. Raises Refused with the reason."""
    now = now or time.time()
    if not isinstance(d, dict):
        raise Refused("bad request")
    slug, side = d.get("slug"), d.get("side")
    w = journal.window_of(slug or "")
    if side not in ("Up", "Down") or not w:
        raise Refused("unknown window or side")
    start, end, iv = w[0], w[1], w[2]
    if iv != "5m":
        raise Refused("the advisor is validated on 5-minute windows only")
    if now > start + LAST_ENTRY or now < start - 5:
        raise Refused("outside the window's entry time (first 4:00)")
    ask, usd, p, p_lo = _f(d.get("ask")), _f(d.get("usd")), _f(d.get("p")), _f(d.get("p_lo"))
    if ask is None or not 0 < ask < 0.995 or usd is None or usd <= 0:
        raise Refused("bad price or stake")
    if usd > PER_BET + 1e-9:
        raise Refused(f"over ${PER_BET:.0f} per bet")
    if p is None or p_lo is None or not 0 <= p_lo <= p <= 1:
        raise Refused("bad probability")
    per_share = ask + FEE * ask * (1 - ask)
    if p_lo - per_share <= 0:
        raise Refused("no edge after fees and the error margin")
    with _lock:
        rows = bets(now)
        if any(b["slug"] == slug for b in rows):
            raise Refused("this window already has its advisor bet")
        t = today(now, rows)
        if usd > t["budget_left"] + 1e-9:
            raise Refused(f"daily budget: ${t['budget_left']:.2f} of ${DAILY:.0f} left (realized {t['pnl']:+.2f}, open ${t['open_usd']:.2f})")
        qty = usd / per_share
        rec = {"ev": "bet", "at": round(now, 3), "slug": slug, "start": start, "end": end, "iv": iv, "side": side, "usd": round(usd, 2),
               "ask": round(ask, 4), "qty": round(qty, 4), "fee": round(FEE * qty * ask * (1 - ask), 4), "p": round(p, 4), "p_lo": round(p_lo, 4),
               "t": round(now - start, 1), "reason": str(d.get("reason") or "")[:300]}
        _append(rec)
    return rec


def add_result(slug, winner, now=None):
    if winner not in ("Up", "Down"):
        raise Refused("bad result")
    rec = {"ev": "result", "at": round(now or time.time(), 3), "slug": slug, "winner": winner}
    _append(rec)
    return rec


def _stats(rows):
    done = [b for b in rows if b.get("pnl") is not None]
    staked = sum(b.get("usd", b.get("buy_usd")) or 0 for b in done)
    pnl = sum(b["pnl"] for b in done)
    won = sum(1 for b in done if b["pnl"] > 0)
    return {"n": len(done), "won": won, "win_pct": round(100 * won / len(done), 1) if done else None, "staked": round(staked, 2),
            "pnl": round(pnl, 2), "per_dollar_pct": round(100 * pnl / staked, 2) if staked else None}


def stats(days=30, now=None):
    now = now or time.time()
    cut = journal.day_of(now - days * 86400)
    rows = [b for b in bets(now) if b["day"] >= cut]
    out = _stats(rows)
    by = {}
    for b in rows:
        if b["pnl"] is not None:
            by.setdefault(b["day"], []).append(b)
    out["by_day"] = [{"day": d, **_stats(v)} for d, v in sorted(by.items(), reverse=True)]
    return out


def compare(days=30, now=None):
    """The advisor's paper book beside the owner's real bets and the paper martingale book, same days."""
    now = now or time.time()
    cut = journal.day_of(now - days * 86400)
    j = [b for b in journal.bets(now=now) if b["day"] >= cut]
    return {"days": days, "advisor": stats(days, now), "real": _stats([b for b in j if b["book"] == "real"]),
            "paper_martingale": _stats([b for b in j if b["book"] == "paper"]), "today": today(now), "recent": bets(now)[:50]}


def account_state(slug=None, now=None, daily_loss=0.0):
    """What the live panel needs about the owner's REAL account: today's realized P&L, every open position at full cost (the worst
    case), and this window's realized P&L and advisor spend. Orders are immediate-or-cancel, so nothing is ever pending."""
    now = now or time.time()
    rows = journal.bets(now=now)
    t = journal.today(daily_loss, now, rows)
    real = [b for b in rows if b["book"] == "real"]
    open_cost = sum((b["held"] or 0) * (b["entry"] or 1.0) for b in real if b["pnl"] is None and b["status"] in ("open", "waiting"))
    win = [b for b in real if slug and b["slug"] == slug]
    realized = 0.0
    for b in win:  # shares already sold in this window: proceeds minus what those shares cost, minus fees
        if b["sell_qty"] and b["sell_usd"] is not None and b["buy_usd"] is not None and b["buy_qty"]:
            realized += b["sell_usd"] - b["buy_usd"] * b["sell_qty"] / b["buy_qty"] - (b["fee"] or 0)
    return {"realized_today": t["real"]["pnl"], "locked": t["real"]["locked"], "daily_loss": daily_loss, "open_worst": round(open_cost, 2),
            "pending": 0.0, "window_realized": round(realized, 2), "window_spent": round(sum(b["buy_usd"] or 0 for b in win), 2),
            "advisor_spent_window": round(sum(b["buy_usd"] or 0 for b in win if b["strategy"] == "advisor"), 2), "resets_at": t["resets_at"]}


def tick(now=None, fetch=None, _tried={}):
    """Settle finished bets from Polymarket US (journal.fetch_result), at most once per 45 s per window."""
    now = now or time.time()
    fetch = fetch or journal.fetch_result
    for b in bets(now):
        if b["pnl"] is not None or now < b["end"] + 20 or now > b["end"] + 3 * 86400:
            continue
        if now - _tried.get(b["slug"], 0) < 45:
            continue
        _tried[b["slug"]] = now
        try:
            r = fetch(b["slug"])
        except Exception:
            r = None
        if r:
            add_result(b["slug"], r[0], now)


def start_thread(root, period=20):
    global FILE
    FILE = os.path.join(root, "advisor.jsonl")

    def run():
        while True:
            try:
                tick()
            except Exception:
                pass
            time.sleep(period)
    threading.Thread(target=run, name="advisor", daemon=True).start()
