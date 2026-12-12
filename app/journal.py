"""journal.py — the trade journal and the daily loss limit for the window view.

the owner, 2026-11-19 (ideas 2 and 3): log every bet with entry, exit and P&L, so we can see where he actually
wins and loses; and lock the Buy buttons for the rest of the day once the day's realized losses reach a set amount.

WHAT IS LOGGED, one line per event in <cache>/journal.jsonl (append only, never rewritten):
  fill    a bet placed from this page: a real fill from the Buy/Sell buttons (trade.py writes it the moment the
          exchange answers), or a paper martingale bet (the page posts it). It carries the model's chance and the
          best price at the moment of the tap, beside the price actually paid.
  seen    the owner's Polymarket US position in a window, read from his account every 20 s while a key is saved.
          Shares the page's buttons do not explain were bought in the phone app: those are journaled as
          strategy "app". Their cost is the exchange's own cost figure; an app SELL before the close cannot be
          seen (only the shares left), so an app bet sold early is marked approximate.
  result  the window's official result from Polymarket US (settlement price vs price to beat, the same rule the
          page uses). A paper bet on a window US does not list falls back to the page's own Chainlink result.

A BET is one (book, window, side) for the buttons (all their strategies merged), plus one "app" bet per window and side. Realized P&L = shares held at the close x $1 if the side won
+ sale proceeds - cost - fees. A bet is realized when its window has a result, or as soon as it is fully sold.
Days and hours are America/Chicago (the owner's clock), by the time the bet was realized.

DAILY LOSS LIMIT: trade settings `daily_loss` dollars (0 = off). The real book and the paper book are counted
separately against the same number: real losses lock real buys (the server refuses them, whatever the page
sends), paper losses lock paper martingale bets. Sells are never locked. The lock lifts at midnight Chicago.
"""
import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import account
import markets

TZ = ZoneInfo("America/Chicago")
GATEWAY = os.environ.get("POLYUS_GATEWAY", "https://gateway.polymarket.us")
US_SLUG = markets.US_SLUG  # every coin in markets.py
IV_SEC = {"5m": 300, "15m": 900}
STRATEGIES = ("manual", "martingale", "app", "advisor", "late")
FILE = None  # set by serve.py (or start_thread) to <cache>/journal.jsonl
BOOK = "real"  # the book server Auto and S2 trade in: "paper" while the Paper switch (mg_paper) is on (trade.settings sets it)
_lock = threading.RLock()
_fold_cache = {"key": None, "val": None}


class Refused(Exception):
    pass


# ---------- small helpers ----------
def _f(x):
    try:
        v = float(x)
        return v if v == v and abs(v) != float("inf") else None
    except (TypeError, ValueError):
        return None


def _v(x):
    """A number the exchange may send bare, as a string, or as {"value": ...}."""
    return _f(x.get("value") if isinstance(x, dict) else x)


def window_of(slug, start=None, iv=None):
    """(start epoch, end epoch, iv, coin) for a US slug; or from the given start/iv for any other id."""
    m = US_SLUG.match(slug or "")
    if m:
        coin, iv = m.group(1), m.group(2)
        y, mo, d, h, mi = (int(m.group(i)) for i in range(3, 8))
        st = int(datetime(y, mo, d, h, mi, tzinfo=ZoneInfo("UTC")).timestamp())
        return st, st + IV_SEC[iv], iv, coin
    st = _f(start)
    if st is None or iv not in IV_SEC:
        return None
    return int(st), int(st) + IV_SEC[iv], iv, None


_day_spans = []  # [(start, end, "YYYY-MM-DD")] of Chicago days already seen, newest first (day_of speed, 2026-12-08)


def day_of(ts):
    """The Chicago day of a timestamp. Every order's checks call this ~20,000 times (once per journal bet in today()); the
    zoneinfo conversion each time cost ~90 ms before the send (order-path profile 2026-12-08), so a day's span is worked out
    once and later timestamps are compared against it. Same answer as datetime.fromtimestamp(ts, TZ), DST days included."""
    for lo, hi, d in _day_spans:
        if lo <= ts < hi:
            return d
    dt = datetime.fromtimestamp(ts, TZ)
    d = dt.strftime("%Y-%m-%d")
    lo = dt.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    hi = datetime.combine(dt.date() + timedelta(days=1), datetime.min.time(), TZ).timestamp()
    if lo <= ts < hi:
        _day_spans[:] = ([(lo, hi, d)] + _day_spans)[:64]
    return d


def next_midnight(ts):
    d = datetime.fromtimestamp(ts, TZ)
    nxt = (d + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return int(nxt.timestamp())


def _append(rec):
    if not FILE:
        return
    with _lock:
        os.makedirs(os.path.dirname(FILE), exist_ok=True)
        with open(FILE, "a") as f:
            f.write(json.dumps(rec, separators=(",", ":")) + "\n")


_ev_cache = {"key": None, "val": [], "ino": None, "pos": 0}


def _parse_lines(text, out):
    for line in text.splitlines():
        try:
            e = json.loads(line)
            if isinstance(e, dict):
                out.append(e)
        except ValueError:
            continue


def _events():
    """Every journal line, parsed. Cached on (file, size, mtime): Auto's loop asks for this 5-10 times a decision, and
    re-reading the whole file each time slowed every decision (the owner, 2026-11-28: "we are way to slow").
    The file is append-only, so when it grew only the new lines are parsed (2026-12-08 order-path profile: a full re-parse
    of 3 MB took ~75 ms after every fill and positions note, often right before an order). A shorter file or a new inode
    = full re-read. Only complete lines are taken; a half-written last line waits for its newline. A new list each call."""
    if not FILE or not os.path.exists(FILE):
        return []
    try:
        st = os.stat(FILE)
        key = (FILE, st.st_size, st.st_mtime_ns)
    except OSError:
        st, key = None, None
    c = _ev_cache
    if key is not None and c["key"] == key:
        return list(c["val"])
    if st is not None and c["key"] is not None and c["key"][0] == FILE and c["ino"] == st.st_ino and st.st_size >= c["pos"]:
        out, start = c["val"], c["pos"]
    else:
        out, start = [], 0
    with open(FILE, "rb") as f:
        f.seek(start)
        data = f.read()
    end = data.rfind(b"\n") + 1  # through the last complete line
    if end:
        out = list(out)
        _parse_lines(data[:end].decode("utf-8", "replace"), out)
    if key is not None:
        c.update(key=key, val=out, ino=st.st_ino, pos=start + end)
    tail = data[end:].strip()
    if tail:  # a last line with no newline yet is read as before, but not cached: it is parsed again once complete
        out = list(out)
        _parse_lines(tail.decode("utf-8", "replace"), out)
        return out
    return list(out)


# ---------- writing ----------
# what the page showed at the tap (btcview.js tapCtx), kept beside the fill so his manual style can be studied and automated
CTX_KEYS = {"secs_left", "btc", "btc_live", "strike", "target", "dist", "model_up", "poly_up", "us_bid", "us_ask", "mom10", "mom30", "model_mom30"}


def clean_ctx(ctx):
    if not isinstance(ctx, dict):
        return None
    out = {k: round(v, 4) for k, v in ((k, _f(ctx.get(k))) for k in CTX_KEYS) if v is not None}
    return out or None


def add_fill(book, strategy, slug, side, action, qty, avg, usd, fee, model_p=None, price=None, start=None, iv=None, oid=None, at=None, ctx=None, auto=None):
    """One fill (real) or one paper bet. Returns the record."""
    if book not in ("real", "paper") or strategy not in ("manual", "martingale", "follow", "advisor", "peak", "late", "s2", "coinauto", "late99", "ddown") or side not in ("Up", "Down") or action not in ("BUY", "SELL"):
        raise Refused("bad journal entry")
    w = window_of(slug, start, iv)
    if not w:
        raise Refused("unknown window")
    qty, avg, usd, fee = _f(qty), _f(avg), _f(usd), _f(fee) or 0.0
    if not qty or qty <= 0 or avg is None or not (0 < avg < 1) or usd is None or usd < 0:
        raise Refused("bad journal entry")
    if oid and book == "real":  # duplicate-fill protection (the owner 2026-12-02 12:46Z): one order id is journaled once
        sid = str(oid)[:80]
        for e in _events():
            if e.get("ev") == "fill" and e.get("id") == sid and e.get("book") == book:
                return e
    mp, pr = _f(model_p), _f(price)
    rec = {"ev": "fill", "at": round(at or time.time(), 3), "book": book, "strategy": strategy, "slug": slug, "start": w[0], "iv": w[2],
           "side": side, "action": action, "qty": round(qty, 4), "avg": round(avg, 4), "usd": round(usd, 2), "fee": round(fee, 2),
           "model_p": round(mp, 4) if mp is not None and 0 <= mp <= 1 else None, "price": round(pr, 4) if pr is not None and 0 < pr < 1 else None,
           "id": str(oid)[:80] if oid else None}
    if auto is not None:  # True = server Auto, False = a tap on the page (the owner 07:33Z: the server bought back his page sells)
        rec["auto"] = bool(auto)
    c = clean_ctx(ctx)
    if c:
        rec["ctx"] = c
    _append(rec)
    return rec


def add_result(slug, winner, settle=None, target=None, src="us", start=None, iv=None, at=None):
    if winner not in ("Up", "Down"):
        raise Refused("winner must be Up or Down")
    w = window_of(slug, start, iv)
    rec = {"ev": "result", "at": round(at or time.time(), 3), "slug": slug, "start": w[0] if w else None, "winner": winner,
           "settle": _f(settle), "target": _f(target), "src": src}
    _append(rec)
    return rec


def add_seen(positions, at=None):
    """Write a snapshot line for each crypto window position that changed since the last one."""
    at = at or time.time()
    last = _last_seen()
    for slug, p in (positions or {}).items():
        if not US_SLUG.match(slug or "") or not isinstance(p, dict):
            continue
        net = _v(p.get("netPositionDecimal")) or _v(p.get("netPosition")) or 0.0
        cost = _v(p.get("cost"))
        realized = _v(p.get("realized"))  # the exchange's realized P&L on this market (what early sells made)
        prev = last.get(slug)
        side, qty = ("Up" if net > 0 else "Down" if net < 0 else (prev["side"] if prev else "Down")), abs(net)  # flat: keep the side it was
        if prev and prev["side"] == side and abs(prev["qty"] - qty) < 1e-6 and (realized is None or prev.get("realized") == round(realized, 4)):
            continue  # a realized figure that arrives a poll after the sell still gets written
        if not prev and qty < 1e-6:
            continue
        w = window_of(slug)
        if w and at > w[1] + 5:  # after the close the exchange's figure is the payout, not the position
            continue
        rec = {"ev": "seen", "at": round(at, 3), "slug": slug, "side": side, "qty": round(qty, 4), "cost": round(abs(cost), 4) if cost is not None else None}
        if realized is not None:
            rec["realized"] = round(realized, 4)
        _append(rec)
    # a position that vanished before the close was sold in the app: record zero
    for slug, prev in last.items():
        if slug not in (positions or {}) and prev["qty"] > 1e-6:
            w = window_of(slug)
            if w and at < w[1]:
                _append({"ev": "seen", "at": round(at, 3), "slug": slug, "side": prev["side"], "qty": 0.0, "cost": 0.0})


def _last_seen():
    out = {}
    for e in _events():
        if e.get("ev") == "seen":
            out[e["slug"]] = e
    return out


# ---------- reading: bets and stats ----------
def _new_bet(book, strategy, slug, side, start, iv):
    return {"book": book, "strategy": strategy, "slug": slug, "side": side, "start": start, "end": start + IV_SEC.get(iv, 300), "iv": iv,
            "first_at": None, "buy_qty": 0.0, "buy_usd": 0.0, "sell_qty": 0.0, "sell_usd": 0.0, "fee": 0.0, "last_sell": None,
            "model_p": None, "price": None, "approx": False, "strategies": [strategy]}


def bets(events=None, now=None):
    """Fold the event log into bets, newest first."""
    now = now or time.time()
    evs = events if events is not None else _events()
    key = None
    if events is None and FILE and os.path.exists(FILE):
        st = os.stat(FILE)
        key = (st.st_size, st.st_mtime_ns, int(now // 30))
        if _fold_cache["key"] == key:
            return _fold_cache["val"]
        if _fold_cache["key"] is not None and _fold_cache["key"][:2] == key[:2] and _fold_cache["val"] is not None:
            # same journal, only the clock moved: the fold is the same except open/waiting (2026-12-08 order-path profile: the
            # 30-s re-fold cost ~100-170 ms, often inside an order's checks)
            for b in _fold_cache["val"]:
                if b["status"] in ("open", "waiting"):
                    b["status"] = "open" if now < b["end"] else "waiting"
            _fold_cache["key"] = key
            return _fold_cache["val"]
    by, results, seen = {}, {}, {}
    for e in evs:
        ev = e.get("ev")
        if ev == "fill":
            # ONE bet per (book, window, side), whatever buttons bought and sold it. Shares are fungible on the exchange:
            # 2026-11-20 a "follow" buy sold with the manual buttons was booked twice (sale money on the manual row, $1 a
            # share at the close on the follow row) and the journal showed +$576 for a day that was really -$38.95.
            # The bet's strategy is the first buy's; `strategies` lists every one that traded it.
            # S2 real (s2live.py) is its own bet even in a window martingale also traded (the owner, 2026-11-30: "Just make another
            # bet with it"): its own row, its own P&L, never folded into a martingale bet.
            k = (e["book"], e["slug"], e["side"], e["strategy"] if e.get("strategy") in ("s2", "late99", "ddown") else "btn")
            b = by.get(k) or by.setdefault(k, _new_bet(e["book"], e["strategy"], e["slug"], e["side"], e["start"], e["iv"]))
            if e["strategy"] not in b["strategies"]:
                b["strategies"].append(e["strategy"])
            if e["action"] == "BUY" and b["buy_qty"] == 0 and b["strategy"] != e["strategy"] and not b["sell_qty"]:
                b["strategy"] = e["strategy"]
            if e["action"] == "BUY":
                if b["first_at"] is None:
                    b.update(first_at=e["at"], model_p=e.get("model_p"), price=e.get("price"), entry_ctx=e.get("ctx"))
                b["buy_qty"] += e["qty"]; b["buy_usd"] += e["usd"]
            else:
                b["sell_qty"] += e["qty"]; b["sell_usd"] += e["usd"]; b["last_sell"] = e["at"]; b["exit_ctx"] = e.get("ctx")
            b["fee"] += e.get("fee") or 0.0
        elif ev == "result":
            prev = results.get(e["slug"])
            if not prev or (prev.get("src") != "us" and e.get("src") == "us"):  # the exchange's result wins over the page's
                results[e["slug"]] = e
        elif ev == "seen":
            seen.setdefault((e["slug"], e["side"]), []).append(e)
    # app bets: shares on the exchange the buttons do not explain. The real book's shares per (window, side) are summed
    # once here: scanning every bet for every seen window made this fold quadratic, about 2 s on two weeks of journal, and
    # every order paid it before the send (2026-12-02, the five late-switch losses: recovery orders took 1.5-1.9 s to leave)
    ours_by, peak_by = {}, {}
    for (bk, sl, sd, _), b in by.items():
        if bk == "real":
            ours_by[(sl, sd)] = ours_by.get((sl, sd), 0.0) + b["buy_qty"] - b["sell_qty"]
            peak_by[(sl, sd)] = peak_by.get((sl, sd), 0.0) + b["buy_qty"]
    for (slug, side), snaps in seen.items():
        w = window_of(slug)
        if not w:
            continue
        before = [s for s in snaps if s["at"] <= w[1] + 5]
        if not before:
            continue
        peak = max(before, key=lambda s: s["qty"])
        last = before[-1]
        ours = ours_by.get((slug, side), 0.0)
        ours_peak = peak_by.get((slug, side), 0.0)
        app_peak = peak["qty"] - ours_peak
        if app_peak < 0.01:
            continue
        b = _new_bet("real", "app", slug, side, w[0], w[2])
        b["first_at"] = next((s["at"] for s in before if s["qty"] - ours_peak > 0.01), peak["at"])
        b["buy_qty"] = app_peak
        if peak.get("cost") is not None and peak["qty"] > 0:
            b["buy_usd"] = peak["cost"] * app_peak / peak["qty"]
        else:
            b["buy_usd"] = None
        held_end = max(0.0, last["qty"] - max(0.0, ours))
        if held_end < app_peak - 0.01:  # sold some in the app
            b["sell_qty"] = app_peak - held_end
            b["sell_usd"] = None
            b["approx"] = True
            # the owner, 2026-11-20: fill early-sold app bets in from Polymarket's own realized P&L. Only when the buttons did
            # not trade this market too (the exchange's figure covers every trade on it, so it can't be split).
            rz = [s["realized"] for s in before if s.get("realized") is not None]
            if rz and ours_peak < 0.01 and b["buy_usd"] is not None:
                b["sell_usd"] = b["buy_usd"] * b["sell_qty"] / app_peak + rz[-1]
                b["approx"] = False
            if held_end < 0.01:
                b["last_sell"] = last["at"]
        by[("real", slug, side, "app")] = b
    out = []
    for b in by.values():
        held = max(0.0, b["buy_qty"] - b["sell_qty"])
        r = results.get(b["slug"])
        b["held"] = round(held, 4)
        b["winner"] = r["winner"] if r else None
        b["result_src"] = r.get("src") if r else None
        b["entry"] = round(b["buy_usd"] / b["buy_qty"], 4) if b["buy_usd"] is not None and b["buy_qty"] > 0 else None
        if held < 0.01 and b["last_sell"] is not None and b["sell_qty"] > 0:  # fully sold before the close
            b["status"] = "sold"; b["closed_at"] = b["last_sell"]
            b["exit"] = round(b["sell_usd"] / b["sell_qty"], 4) if b["sell_usd"] is not None else None
            payout = 0.0
        elif r:
            won = r["winner"] == b["side"]
            b["status"] = "won" if won else "lost"; b["closed_at"] = b["end"]
            b["exit"] = 1.0 if won else 0.0
            payout = held if won else 0.0
        else:
            b["status"] = "open" if now < b["end"] else "waiting"; b["closed_at"] = None; b["exit"] = None
            payout = None
        if payout is None or b["buy_usd"] is None or (b["sell_qty"] > 0 and b["sell_usd"] is None):
            b["pnl"] = None
        else:
            b["pnl"] = round(payout + b["sell_usd"] - b["buy_usd"] - b["fee"], 2)
        if b["pnl"] is not None and b["status"] == "sold":
            b["status"] = "sold +" if b["pnl"] > 0 else "sold −"
        b["edge"] = round((b["model_p"] - b["entry"]) * 100, 1) if b["model_p"] is not None and b["entry"] is not None else None
        b["day"] = day_of(b["closed_at"] or b["first_at"] or b["start"])
        b["hour"] = datetime.fromtimestamp(b["first_at"] or b["start"], TZ).hour
        for k in ("buy_qty", "buy_usd", "sell_qty", "sell_usd", "fee"):
            if b[k] is not None:
                b[k] = round(b[k], 4 if k.endswith("qty") else 2)
        out.append(b)
    out.sort(key=lambda b: -(b["first_at"] or b["start"]))
    if key:
        _fold_cache.update(key=key, val=out)
    return out


FILL_COLS = ["at", "book", "strategy", "slug", "side", "action", "qty", "avg", "usd", "fee", "model_p", "price"] + sorted(CTX_KEYS) + ["winner", "won"]


def fills(days=1, now=None):
    """Every fill, oldest first, with what the page showed at the tap and the window's result: the raw notes for
    studying (and later automating) the manual style."""
    now = now or time.time()
    evs = _events()
    res = {}
    for e in evs:
        if e.get("ev") == "result" and (e["slug"] not in res or e.get("src") == "us"):
            res[e["slug"]] = e["winner"]
    out = []
    for e in evs:
        if e.get("ev") != "fill" or e["at"] < now - days * 86400:
            continue
        r = {k: e.get(k) for k in FILL_COLS[:12]}
        r.update({k: (e.get("ctx") or {}).get(k) for k in CTX_KEYS})
        r["winner"] = res.get(e["slug"])
        r["won"] = None if r["winner"] is None else r["winner"] == e["side"]
        out.append(r)
    return out


def _agg(rows):
    done = [b for b in rows if b["pnl"] is not None]
    n, won = len(done), sum(1 for b in done if b["pnl"] > 0)
    staked = sum(b["buy_usd"] or 0 for b in done)
    pnl = sum(b["pnl"] for b in done)
    edges = [b["edge"] for b in done if b["edge"] is not None]
    return {"bets": n, "won": won, "win_pct": round(100 * won / n, 1) if n else None, "staked": round(staked, 2), "pnl": round(pnl, 2),
            "roi_pct": round(100 * pnl / staked, 1) if staked else None, "avg_edge": round(sum(edges) / len(edges), 1) if edges else None,
            "open": sum(1 for b in rows if b["pnl"] is None)}


def stats(rows):
    def group(keyf):
        g = {}
        for b in rows:
            g.setdefault(keyf(b), []).append(b)
        return {k: _agg(v) for k, v in g.items()}
    return {"all": _agg(rows), "by_day": dict(sorted(group(lambda b: b["day"]).items(), reverse=True)),
            "by_hour": dict(sorted(group(lambda b: b["hour"]).items())), "by_strategy": group(lambda b: b["strategy"]),
            "by_iv": group(lambda b: b["iv"]), "by_side": group(lambda b: b["side"])}


RECENT_PAD = 7200  # recent_bets keeps events from 2 h before yesterday's Chicago midnight onward
_recent_cache = {"key": None, "val": None}


def recent_bets(now=None):
    """bets() folded from the last ~2 days of the journal only: every bet that closed yesterday or today, or is still open
    (a window lasts at most 15 minutes, so all of its fills and its result are inside the span). For the order path's checks
    (today(), the day stop, the open-exposure ledger), which only read those bets: the whole-history fold took ~100 ms
    after every journal line (order-path profile 2026-12-08), and every order paid it before the send.
    Cached like bets(): same journal and same 30-s step = the same list (do not change its rows)."""
    now = now or time.time()
    if not FILE or not os.path.exists(FILE):
        return bets(now=now)
    st = os.stat(FILE)
    cut = next_midnight(now) - 3 * 86400 - RECENT_PAD  # midnight before yesterday's, minus the pad; DST-safe enough by the pad
    key = (FILE, st.st_size, st.st_mtime_ns, int(now // 30), cut)
    if _recent_cache["key"] == key:
        return _recent_cache["val"]
    evs = [e for e in _events() if not isinstance(e.get("at"), (int, float)) or e["at"] >= cut]
    out = bets(evs, now=now)
    _recent_cache.update(key=key, val=out)
    return out


OWN_ONLY = False  # switch mg_own (trade.settings sets it): Auto's window maths leaves the owner's own page taps (strategy manual) out
_BOTS_OUT = ("s2", "coinauto", "late99", "ddown")


def window_real(slug, events=None, exclude=_BOTS_OUT, only=None, book=None):
    """This window's real fills as the server logged them the moment they filled: {legs, usd, fee, sold, n}. The exchange's
    positions can lag a fill by seconds; on 2026-11-24 23:18Z server Auto re-sized from the stale book and bought one step
    three times ($222.69 against a $180 max)."""
    legs, usd, fee, sold, n, last, tap_sold = {}, 0.0, 0.0, 0.0, 0, 0.0, 0.0
    # mg_own (the owner, 2026-12-12: Auto sold 12.51 Down shares he had bought by hand, 0835z): with the default exclude, his page
    # taps are not Auto's shares, bets or cost. His tap SELL is still noted (tap_sold_at), so Auto keeps out of the way after it.
    hand_out = OWN_ONLY and only is None and exclude is _BOTS_OUT and (book or BOOK) == "real"
    for e in (events if events is not None else _events()):
        if e.get("ev") != "fill" or e.get("book") != (book or BOOK) or e.get("slug") != slug:
            continue
        if hand_out and e.get("strategy") == "manual":
            if e.get("action") != "BUY" and e.get("auto") is False:
                tap_sold = max(tap_sold, e.get("at") or 0)
            continue
        if (only is not None and e.get("strategy") != only) or (only is None and e.get("strategy") in exclude):
            continue  # S2 real's bets are separate: martingale's window maths, Max stake and recovery never count them
        q = e.get("qty") or 0
        if e.get("action") == "BUY":
            legs[e["side"]] = legs.get(e["side"], 0) + q
            usd += e.get("usd") or 0; fee += e.get("fee") or 0; n += 1; last = max(last, e.get("at") or 0)
        else:
            legs[e["side"]] = max(0.0, legs.get(e["side"], 0) - q)
            sold += (e.get("usd") or 0) - (e.get("fee") or 0)
            if e.get("auto") is False:
                tap_sold = max(tap_sold, e.get("at") or 0)
    return {"legs": {k: round(v, 4) for k, v in legs.items() if v > 1e-9}, "usd": round(usd, 2), "fee": round(fee, 2), "sold": round(sold, 2), "n": n, "last_at": last, "tap_sold_at": tap_sold}


def window_at_risk(slug, events=None):
    """What this window can still lose if it settled now: the worse of if-Up and if-Down from our own logged fills."""
    w = window_real(slug, events)
    res = [w["legs"].get(sd, 0) + w["sold"] - w["usd"] - w["fee"] for sd in ("Up", "Down")]
    return round(max(0.0, -min(res)), 2)


def window_at_risk_after(slug, side, qty, cost, events=None, exclude=_BOTS_OUT, book=None):
    """the owner, 2026-11-25 04:56Z ("go ahead and fix it", 0450z missed its Up switch): what the window could lose AFTER buying
    qty of side for cost. A buy on the other side pays back on that side; only the side it does not cover loses the cost."""
    w = window_real(slug, events, exclude=exclude, book=book)
    res = {sd: w["legs"].get(sd, 0) + w["sold"] - w["usd"] - w["fee"] - cost + (qty if sd == side else 0) for sd in ("Up", "Down")}
    return round(max(0.0, -min(res.values())), 2)


def add_budget_reset(at=None):
    """The Reset budget button (the owner, 2026-11-24: "i need a budget reset button"): the daily loss budget counts again from
    zero, from this moment. Bets that closed earlier today still show in the day's P&L (day_pnl) and in the per-strategy
    totals; they just stop counting toward the lock. Midnight Chicago still resets everything as before."""
    rec = {"ev": "budget_reset", "at": round(at or time.time(), 3)}
    _append(rec)
    return rec


def budget_reset_at(now=None, events=None):
    """When the budget was last reset today (Chicago), or None."""
    now = now or time.time()
    d = day_of(now)
    ts = [e["at"] for e in (events if events is not None else _events())
          if e.get("ev") == "budget_reset" and isinstance(e.get("at"), (int, float)) and e["at"] <= now and day_of(e["at"]) == d]
    return max(ts) if ts else None


HARD_MULT = 2.0  # the day's floor when no daily_hard_loss is saved: 2 x the daily loss limit


def hard_limit(limit, hard=None):
    """The whole-day floor that Reset budget cannot lift. On 2026-11-25 the $200 lock was reset 10 times and the real
    book lost $523 that day: a reset re-counted the budget from zero each time, so the lock never held. hard > 0 is the
    saved daily_hard_loss; otherwise it is HARD_MULT x the daily limit; 0 when the daily limit itself is off."""
    if isinstance(hard, (int, float)) and not isinstance(hard, bool) and hard > 0:
        return float(hard)
    return round(HARD_MULT * limit, 2) if limit and limit > 0 else 0.0


def credits(book="real", day=None, events=None):
    """Money the exchange paid us that no fill explains: so far only Polymarket US's 70% API taker fee rebate (promo through
    2026-12-31, paid as a lump about a day later), written by the server's money check (uiops.record_rebates) as
    {"ev": "credit", "book": "real", "usd", "kind": "fee_rebate", "for_day", "expected"}. day = the Chicago day it ARRIVED."""
    evs = events if events is not None else _events()
    return [e for e in evs if e.get("ev") == "credit" and e.get("book") == book and isinstance(e.get("usd"), (int, float))
            and isinstance(e.get("at"), (int, float)) and (day is None or day_of(e["at"]) == day)]


def today(limit, now=None, rows=None, reset_at=False, hard=None):
    """Realized P&L today (Chicago) per book, and whether each book is locked by the daily loss limit. pnl (what the
    lock and every budget read) counts from the last Reset budget tap today; day_pnl is the whole day. The whole-day
    floor (hard_limit) is checked on day_pnl, so no number of resets gets past it until midnight Chicago."""
    now = now or time.time()
    rows = rows if rows is not None else recent_bets(now)  # only today's closed bets are read here
    d = day_of(now)
    if reset_at is False:
        reset_at = budget_reset_at(now)
    hl = hard_limit(limit, hard)
    out = {"day": d, "limit": limit, "hard_limit": hl, "resets_at": next_midnight(now), "budget_reset_at": reset_at}
    for book in ("real", "paper"):
        closed = [b for b in rows if b["book"] == book and b["pnl"] is not None and b["closed_at"] and day_of(b["closed_at"]) == d]
        day_pnl = round(sum(b["pnl"] for b in closed), 2)
        pnl = round(sum(b["pnl"] for b in closed if reset_at is None or b["closed_at"] > reset_at), 2)
        hard_hit = bool(hl and day_pnl <= -hl + 1e-9)
        out[book] = {"pnl": pnl, "day_pnl": day_pnl, "hard_locked": hard_hit,
                     "locked": bool(limit and limit > 0 and pnl <= -limit + 1e-9) or hard_hit}
        # Fee rebates arriving today: real money, so reported (day_net), but NEVER in pnl/day_pnl, which every lock, the day
        # stop and yesterday's-profit stop read. A lump for yesterday's fees must not loosen today's limits.
        cr = round(sum(c["usd"] for c in credits(book, d)), 2)
        out[book]["credits"], out[book]["day_net"] = cr, round(day_pnl + cr, 2)
        by = {}  # the same day's realized P&L per strategy (the page's martingale totals read this, not its own count)
        for r in rows:
            if r["book"] == book and r["pnl"] is not None and r["closed_at"] and day_of(r["closed_at"]) == d:
                e = by.setdefault(r.get("strategy") or "manual", {"pnl": 0.0, "n": 0, "won": 0})
                e["pnl"] = round(e["pnl"] + r["pnl"], 2); e["n"] += 1; e["won"] += 1 if r["pnl"] > 0 else 0
        out[book]["by_strategy"] = by
    return out


OPEN_LOOKBACK = 3600  # a window that ended more than an hour ago with no result logged is not counted as open (no stuck lock)


def open_exposure(book, now=None, events=None, skip=None):
    """The exposure ledger (the owner's improvement plan, 2026-12-02 12:29Z: "All risk calculations should include settled losses,
    open positions, pending orders, fees and exposure across every strategy"). {slug: worst case} for every window of this
    book that is still open, EVERY strategy counted (Auto, late, S2, taps, the other coins): the most each window can still
    lose from our own logged fills, fees included. Orders here fill or cancel at once (trade.place), so nothing rests on the
    book and there is no pending-order line to add. skip = a slug the caller prices itself (the window being bought)."""
    now = now or time.time()
    evs = events if events is not None else _events()
    out = {}
    for b in (bets(evs, now=now) if events is not None else recent_bets(now)):  # windows that ended < 1 h ago only
        sl = b.get("slug")
        if b.get("book") != book or b.get("pnl") is not None or sl == skip or sl in out:
            continue
        w = window_of(sl or "")
        if not w or w[1] < now - OPEN_LOOKBACK:
            continue
        r = window_real(sl, evs, exclude=(), book=book)
        res = [r["legs"].get(sd, 0) + r["sold"] - r["usd"] - r["fee"] for sd in ("Up", "Down")]
        out[sl] = round(max(0.0, -min(res)), 2)
    for sl, c in reservations(book).items():  # orders whose status is UNKNOWN: reserved as if fully filled (orderstate.py)
        if sl != skip:
            out[sl] = round(out.get(sl, 0.0) + c, 2)
    return out


def reservations(book):
    try:
        import orderstate
        return orderstate.reservations(book)
    except Exception:
        return {}


def day_room(book, limit, hard=None, now=None, skip=None, events=None):
    """How much ONE window (skip) may still put at risk before check_buy's daily limit or floor refuses: the tighter of
    (limit - realized loss since the reset) and (floor - the day's realized loss), minus every other open window's worst
    case. None when both are off. Auto sizes a window to this so a switch is bought partly instead of refused outright."""
    now = now or time.time()
    t = today(limit, now, hard=hard)
    rooms = []
    if limit and limit > 0:
        rooms.append(limit + min(0.0, t[book]["pnl"]))
    if t["hard_limit"] and t["hard_limit"] > 0:
        rooms.append(t["hard_limit"] + min(0.0, t[book]["day_pnl"]))
    if not rooms:
        return None
    others = sum(open_exposure(book, now, events, skip=skip).values())
    return round(max(0.0, min(rooms) - others), 2)


def check_buy(book, limit, now=None, order_usd=0.0, hard=None, slug=None, side=None, qty=None, events=None):
    """The daily loss limit and the whole-day floor, both TRUE maximums since 2026-12-02 (the owner's improvement plan, and 12:35Z:
    "Both should account for outstanding exposure"): realized (since the last reset for the limit, the whole day for the
    floor) + the worst case of every other open window (all strategies, S2 included, fees included) + this window's worst
    case AFTER this buy must stay within each. Once realized losses alone reach either, buys are locked until midnight
    Chicago. (Until 2026-12-02 open bets did not count: the owner 2026-11-20 19:11Z "remove the guard then".)"""
    now = now or time.time()
    t = today(limit, now, hard=hard)
    if t[book]["hard_locked"]:
        hh = datetime.fromtimestamp(t["resets_at"], TZ).strftime("%-I %p")
        raise Refused(f"day's loss floor hit: {'real' if book == 'real' else 'paper'} bets are down ${-t[book]['day_pnl']:.2f} today "
                      f"(floor ${t['hard_limit']:.2f}, Reset budget does not lift it). Buying is locked until midnight Chicago ({hh}). Sell still works.")
    if t[book]["locked"]:
        hh = datetime.fromtimestamp(t["resets_at"], TZ).strftime("%-I %p")
        raise Refused(f"daily loss limit hit: {'real' if book == 'real' else 'paper'} bets are down ${-t[book]['pnl']:.2f} today "
                      f"(limit ${limit:.2f}). Buying is locked until midnight Chicago ({hh}). Sell still works.")
    hl = t["hard_limit"]
    if (hl and hl > 0) or (limit and limit > 0):
        evs = events if events is not None else _events()
        # events (None normally), not evs: with None open_exposure uses bets()' cached fold instead of folding the whole
        # journal again before every order (~170 ms, order-path profile 2026-12-08)
        others = sum(open_exposure(book, now, events, skip=slug).values())
        if slug and side in ("Up", "Down") and qty:
            this = window_at_risk_after(slug, side, qty, order_usd, evs, exclude=(), book=book)
        else:
            this = order_usd
        open_ = others + this
        worst_day = -min(0.0, t[book]["day_pnl"]) + open_
        worst = -min(0.0, t[book]["pnl"]) + open_  # since the last Reset budget, like the limit itself
        t[book]["worst_case"] = round(worst_day, 2)
        # the owner 2026-12-02 12:35Z ("The $40 limit, not just the $80 floor. Both should account for outstanding exposure"):
        # this REPLACES his 2026-11-20 "remove the guard then" for the daily limit too.
        for name, lim, w, settled in (("day's loss floor", hl, worst_day, t[book]["day_pnl"]), ("daily loss limit", limit, worst, t[book]["pnl"])):
            if lim and lim > 0 and w > lim + 0.01:
                raise Refused(f"{name}: settled {settled:+.2f}, other open windows could lose ${others:.2f}, this window ${this:.2f} "
                              f"after this buy = ${w:.2f} worst case, over the ${lim:.2f} {'floor' if name.startswith('day') else 'limit'}. Sell still works.")
    return t


def summary(book="all", days=30, now=None, limit=0.0):
    now = now or time.time()
    rows = bets(now=now)
    cut = day_of(now - days * 86400)
    sel = [b for b in rows if (book == "all" or b["book"] == book) and b["day"] >= cut]
    return {"book": book, "days": days, "stats": stats(sel), "bets": sel[:300], "today": today(limit, now, rows), "tz": "America/Chicago"}


# ---------- background: the owner's positions and the official results ----------
def _get(url):
    req = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": "desk-polychart/1.0"})
    with urllib.request.urlopen(req, timeout=8) as r:
        return json.loads(r.read())


def fetch_result(slug):
    """('Up'|'Down', settle, target) from Polymarket US once the window has settled, else None."""
    m = (_get(f"{GATEWAY}/v1/market/slug/{urllib.parse.quote(slug)}") or {}).get("market") or {}
    a = m.get("assetPriceTerms") or {}
    num = lambda x: _f(x.get("value") if isinstance(x, dict) else x)
    s, t = num(a.get("settlementPrice")), num(a.get("priceToBeat"))
    if s is None or t is None:
        return None
    return ("Up" if s >= t else "Down"), s, t


def tick(now=None, _tried={}):
    now = now or time.time()
    if account.configured():
        try:
            code, body = account.read("positions")
            if code == 200:
                add_seen(json.loads(body).get("positions") or {}, now)
        except Exception:
            pass
    have = set()
    want = {}
    for e in _events():
        if e.get("ev") == "result" and e.get("src") == "us":
            have.add(e["slug"])
        elif e.get("ev") in ("fill", "seen") and US_SLUG.match(e.get("slug") or ""):
            want[e["slug"]] = True
    for slug in want:
        if slug in have:
            continue
        w = window_of(slug)
        if not w or now < w[1] + 20 or now > w[1] + 86400 * 3:
            continue
        if now - _tried.get(slug, 0) < 45:
            continue
        _tried[slug] = now
        try:
            r = fetch_result(slug)
        except Exception:
            r = None
        if r:
            add_result(slug, r[0], r[1], r[2], "us", at=now)


def backfill_orders(orders_file):
    """Once, when the journal is new: real fills already in orders.jsonl (PR #361's log) become manual bets."""
    if not FILE or os.path.exists(FILE) or not orders_file or not os.path.exists(orders_file):
        return 0
    n = 0
    with open(orders_file) as f:
        for line in f:
            try:
                o = json.loads(line)
                if o.get("event") != "order" or not (_f(o.get("filled")) or 0) > 0:
                    continue
                at = datetime.strptime(o["at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=ZoneInfo("UTC")).timestamp()
                add_fill("real", "manual", o["slug"], o["side"], o["action"], o["filled"], o["avg"], o["usd"], o.get("fee"), oid=o.get("order_id"), at=at)
                n += 1
            except (ValueError, KeyError, TypeError, Refused):
                continue
    if not n and not os.path.exists(FILE):
        _append({"ev": "start", "at": time.time()})
    return n


def start_thread(root, period=20):
    global FILE
    FILE = os.path.join(root, "journal.jsonl")
    backfill_orders(os.path.join(root, "orders.jsonl"))

    def run():
        while True:
            try:
                tick()
            except Exception:
                pass
            time.sleep(period)
    threading.Thread(target=run, name="journal", daemon=True).start()
