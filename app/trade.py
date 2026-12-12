"""trade.py — the window view's Buy and Sell buttons on the owner's Polymarket US account.

the owner, 2026-11-19: "a button where when i press it gets the best price ... based on the amount that i
tell you to put in ... then a sell button where i can push to sell a portion or all of it for best price".

Everything here happens only when the owner taps a button and then taps Confirm. Nothing runs on its own.

HOW "BEST PRICE" IS FOUND (the same rule both ways):
  The server reads the market's order book fresh from Polymarket US (never the page's copy, which can be
  a couple of seconds old). A BUY takes the cheapest offers first and climbs, until the dollar amount is
  spent or the next offer costs more than the CAP. The cap is the model's fair chance minus the minimum
  edge (fair 76%, edge 1 point -> never pay more than 75c). A SELL takes the highest bids first and steps
  down, until the shares are sold or the next bid is more than the sell floor below the best bid.
  The order goes out as a LIMIT at the worst price of that walk, IMMEDIATE-OR-CANCEL: whatever can fill
  at that price or better fills at once, the rest is cancelled, nothing is left resting. If the price
  moved between the quote and the tap, the limit means it can only fill at that price or better, or not at all.

Polymarket US books hold the Up (Yes) side only: Down's ask = 1 - Up's bid, Down's bid = 1 - Up's ask.
The wire price is always the Yes price (docs: orders/overview), so a Down order at X goes out as 1 - X,
and a Down fill comes back in Yes terms too.

GATES the server checks on every order, whatever the page sends: the live switch is ON; the market is a
crypto Up/Down window; a buy costs at most the per-order maximum; a sell is no bigger than what is held;
the price is 1-99c; the same tap is never sent twice. Settings live in ~/.polybot/polyus_trade.json (mode
600), the live switch starts OFF. Every order, sent or refused, is one line in <cache>/orders.jsonl.
"""
import base64
import io
import json
import math
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

import account
import httppool
import journal
import markets

GATEWAY = os.environ.get("POLYUS_GATEWAY", "https://gateway.polymarket.us")
SETTINGS_FILE = os.path.expanduser(os.environ.get("POLYUS_TRADEFILE", "~/.polybot/polyus_trade.json"))
SLUG_RE = markets.SLUG_RE  # every coin in markets.py
DEFAULTS = {"live": False, "one_tap": False, "advisor_auto": False, "mg_auto": False, "max_usd": 10.0, "min_edge": 1.0, "sell_floor": 10.0, "daily_loss": 0.0, "daily_hard_loss": 0.0, "slip": 3.0,
            # the martingale boxes, kept here so every phone and laptop shows the same ones (the owner, 2026-11-21: "the settings i put in get dismmised")
            "mg_start": None, "mg_sure": None, "mg_goal": None, "mg_steps": None, "mg_max": None,
            "mg_late": True, "mg_toend": True, "mg_recover": True, "mg_extra": 0.0, "mg_cover_extra": 10.0, "mg_gap": 5.0, "mg_dwell": 7.0, "mg_recz": 1.0, "mg_chop": 3, "mg_fast75": True, "mg_inst62": False, "mg_chopsell": False, "mg_tune": True, "mg_inst62_trend": True, "mg_overbuy": True, "mg_chopsell_win": True, "mg_cap80": True, "mg_late_half": True, "mg_spike": True, "mg_be_first": True, "mg_rebal": True, "mg_inst62_prev": True, "mg_wod_size": True, "mg_plock": True, "mg_fast_adapt": True, "mg_adv_tick": True, "mg_spike_sell": True, "mg_late_chop": False, "mg_skip_mid": True, "mg_skip_70s": False, "mg_deccap": True, "mg_ystop": True, "mg_late_wide": False, "mg_late_any": False, "s2_any": False, "mg_handsoff": True, "mg_own": False, "mg_nocross": False, "mg_fresh": True, "l99_paper": False, "l99_real": False, "l99_from95": False, "l99_real_stake": 2.0, "l99_real_cap": 10.0, "l99_stake": 60.0, "dd_paper": False, "dd_real": False, "dd_real_stake": 1.0, "dd_real_cap": 10.0, "dd_maxcross": 1, "dd_stake": 1.0, "dd_lead": 15.0, "dd_lo": 90.0, "dd_hi": 95.0,
            # PAPER (the owner, 2026-12-02 11:44Z "let's paper trade from now on"): server Auto and S2 run every rule, fills simulated at the live book, journal book "paper", no order sent
            "mg_paper": False, "paper_exec": "realistic",  # paper fill scenario (the owner 2026-12-02 12:46Z Priority 2): optimistic / realistic / stressed
            # the owner, 2026-11-25 09:47Z ("how can we make this based on how much total money we have"): size by balance
            "mg_pct": False, "mg_start_pct": None, "mg_goal_pct": None, "mg_max_pct": None, "mg_xbet_pct": None,
            # S2 real (s2live.py; the owner, 2026-11-26: "Cmon let's make money"): its own switch, stake and day cap
            "s2_live": False, "s2_stake": 2.0, "s2_cap": 10.0, "s2_pct": False, "s2_stake_pct": 5.0, "s2_cap_pct": 10.0,
            # the Kalshi rule on the other coins (coinauto.py; the owner, 2026-12-01): master switch, one switch per market (all OFF), stake, day cap
            "ca_live": False, "ca_markets": {}, "ca_stake": 2.0, "ca_cap": 10.0,
            # other-coins PAPER (the owner 2026-12-08 decision card "Paper on ETH, XRP, gold"): its own switch, independent of mg_paper
            "ca_paper": False}  # mg_fast75/mg_inst62: the owner, 2026-11-25 02:33Z ("sure and lets do intant bet on 62 odds button as well")  # mg_recover/mg_extra: the owner, 2026-11-25 01:05Z (recover without an advisor edge, +$10 on each recovery bet)  # mg_toend: Auto trades to the end of the window (the owner, 2026-11-24 22:30Z: "i need the auto to keep trading until the end")  # the favourite-from-1:00 rule's own switch (the owner, 2026-11-24: "I still need the bet the first minute button")  # None = not saved yet: the page keeps its own and sends it
LIMITS = {"max_usd": (1.0, 1000.0), "min_edge": (0.0, 20.0), "sell_floor": (1.0, 50.0), "daily_loss": (0.0, 10000.0), "daily_hard_loss": (0.0, 10000.0), "slip": (0.0, 20.0),
          "mg_start": (1.0, 1000.0), "mg_sure": (1.0, 10.0), "mg_goal": (0.01, 100.0), "mg_steps": (1.0, 30.0), "mg_max": (1.0, 1000.0),
          "s2_stake": (1.0, 5.0), "s2_cap": (1.0, 50.0), "s2_stake_pct": (0.1, 20.0), "l99_stake": (1.0, 1000.0), "l99_real_stake": (1.0, 10.0), "l99_real_cap": (1.0, 50.0), "s2_cap_pct": (0.5, 50.0), "ca_stake": (1.0, 20.0), "ca_cap": (1.0, 100.0),
          "dd_stake": (1.0, 100.0), "dd_real_stake": (1.0, 10.0), "dd_real_cap": (1.0, 50.0), "dd_lead": (5.0, 50.0), "dd_lo": (50.0, 99.0), "dd_hi": (50.0, 99.0)}  # daily_loss 0 = no limit
PCT_KEYS = ("mg_start_pct", "mg_goal_pct", "mg_max_pct", "mg_xbet_pct")
FEE_COEF = 0.0695  # Polymarket US taker fee: 0.0695 x shares x p x (1 - p), the median charged on 286 real fills Nov 30-Dec 2 (was 0.06); the fill reports the real fee
ORDER_LOG = None  # set by serve.py to <cache>/orders.jsonl
_lock = threading.Lock()
_seen = {}       # nonce -> time, so a double tap never sends two orders
_last_order = [0.0]


class Refused(Exception):
    pass


# ---------- settings ----------
# Settings plan 1 (the owner, 2026-11-20: "adjust the setting itself however you like based on the 100 a day maximum loss a day"):
# a settings file saved before this plan gets daily_loss = $100 once; after that the 🔑 panel can change it as before.
# Plan 2 (19:25Z) lowered max per order from $1,000 to $100; plan 3 puts it back (the owner, 19:29Z: "i dont want restrictions").
SETTINGS_PLAN = 3
PLAN_1 = {"daily_loss": 100.0}


def settings():
    s = dict(DEFAULTS)
    raw = None
    try:
        with open(SETTINGS_FILE) as f:
            raw = json.load(f)
        s.update({k: v for k, v in raw.items() if k in DEFAULTS})
    except (OSError, ValueError):
        raw = None
    if isinstance(raw, dict) and raw.get("plan") != SETTINGS_PLAN:
        if (raw.get("plan") or 0) < 1:
            s.update(PLAN_1)
        if (raw.get("plan") or 0) == 2 and float(s.get("max_usd") or 0) == 100.0:
            s["max_usd"] = 1000.0
        try:
            _write({**s, "plan": SETTINGS_PLAN})
        except OSError:
            pass
    s["live"] = s.get("live") is True
    s["one_tap"] = s.get("one_tap") is True
    s["advisor_auto"] = s.get("advisor_auto") is True
    s["mg_auto"] = s.get("mg_auto") is True
    s["s2_live"] = s.get("s2_live") is True
    s["mg_paper"] = s.get("mg_paper") is True
    if account.SHADOW:  # the paper-only copy: Paper always on, every real or other loop off, whatever its file says
        s.update(SHADOW_FORCE)
    journal.BOOK = "paper" if s["mg_paper"] else "real"
    journal.OWN_ONLY = s.get("mg_own") is True
    s["ca_live"] = s.get("ca_live") is True
    s["ca_paper"] = s.get("ca_paper") is True
    cm = s.get("ca_markets") if isinstance(s.get("ca_markets"), dict) else {}
    s["ca_markets"] = {c: cm.get(c) is True for c in markets.OTHERS}  # every market listed, OFF unless saved True
    return s


def save_settings(new):
    s = settings()
    if "live" in new:
        s["live"] = new["live"] is True
    if "one_tap" in new:  # the owner, 2026-11-20: "no double verification on buying or selling"
        s["one_tap"] = new["one_tap"] is True
    if "advisor_auto" in new:  # the advisor's own switch and kill switch (the owner, 2026-11-20): off = no advisor order is sent
        s["advisor_auto"] = new["advisor_auto"] is True
    if "mg_late" in new:
        s["mg_late"] = new["mg_late"] is True
    if "mg_toend" in new:
        s["mg_toend"] = new["mg_toend"] is True
    for k in PCT_KEYS:  # percent of the balance, 0-100 (None clears it)
        if k in new and (new[k] is None or isinstance(new[k], (int, float)) and not isinstance(new[k], bool) and 0 <= new[k] <= 100):
            s[k] = None if new[k] is None else float(new[k])
    for k in ("mg_fast75", "mg_inst62", "mg_chopsell", "mg_pct", "mg_tune", "mg_inst62_trend", "mg_overbuy", "mg_chopsell_win", "mg_cap80", "mg_late_half", "mg_spike", "mg_be_first", "mg_rebal", "mg_inst62_prev", "mg_wod_size", "mg_plock", "mg_fast_adapt", "mg_adv_tick", "mg_spike_sell", "mg_late_chop", "mg_skip_mid", "mg_skip_70s", "mg_deccap", "mg_ystop", "mg_late_wide", "mg_late_any", "s2_any", "mg_paper", "mg_handsoff", "mg_own", "s2_pct", "mg_nocross", "mg_fresh", "l99_paper", "l99_real", "l99_from95", "dd_paper", "dd_real"):  # mg_tune: autotune.py (the owner, 2026-11-28)
        if k in new:
            s[k] = new[k] is True
    if "paper_exec" in new and new["paper_exec"] in ("optimistic", "realistic", "stressed"):
        s["paper_exec"] = new["paper_exec"]
    if "mg_recover" in new:
        s["mg_recover"] = new["mg_recover"] is True
    if "mg_cover_extra" in new and isinstance(new["mg_cover_extra"], (int, float)) and not isinstance(new["mg_cover_extra"], bool) and 0 <= new["mg_cover_extra"] <= 1000:
        s["mg_cover_extra"] = float(new["mg_cover_extra"])  # the Extra bet box: the favourite bet on a side that already wins the goal
    if "mg_dwell" in new and isinstance(new["mg_dwell"], (int, float)) and not isinstance(new["mg_dwell"], bool) and 0 <= new["mg_dwell"] <= 60:
        s["mg_dwell"] = float(new["mg_dwell"])  # seconds the new side must stay >= 55c before a switch (the owner, 2026-11-25 03:23Z)
    if "mg_gap" in new and isinstance(new["mg_gap"], (int, float)) and not isinstance(new["mg_gap"], bool) and 0 <= new["mg_gap"] <= 60:
        s["mg_gap"] = float(new["mg_gap"])  # seconds between Auto bets in one window (the owner, 2026-11-25: "20 seconds is to much")
    if "dd_maxcross" in new and isinstance(new["dd_maxcross"], (int, float)) and not isinstance(new["dd_maxcross"], bool) and 0 <= new["dd_maxcross"] <= 20:
        s["dd_maxcross"] = int(new["dd_maxcross"])  # double down real: the most target crossings so far in the window (ddown.py)
    if "mg_chop" in new and isinstance(new["mg_chop"], (int, float)) and not isinstance(new["mg_chop"], bool) and 0 <= new["mg_chop"] <= 20:
        s["mg_chop"] = int(new["mg_chop"])  # pause Auto after this many target crossings in 60 s (0 = off; research/btc5m_gap)
    if "mg_recz" in new and isinstance(new["mg_recz"], (int, float)) and not isinstance(new["mg_recz"], bool) and 0 <= new["mg_recz"] <= 5:
        s["mg_recz"] = float(new["mg_recz"])  # recovery switch only when BTC is this many sd toward the new side (0 = off; research/btc5m_gap)
    if "mg_extra" in new and isinstance(new["mg_extra"], (int, float)) and not isinstance(new["mg_extra"], bool) and 0 <= new["mg_extra"] <= 100:
        s["mg_extra"] = float(new["mg_extra"])
    if "s2_live" in new:  # S2 real's switch and kill switch (s2live.py): off = no S2 order
        s["s2_live"] = new["s2_live"] is True
    if "ca_paper" in new:  # other-coins paper: its orders fill on paper at the live book, never sent
        s["ca_paper"] = new["ca_paper"] is True
    if "ca_live" in new:  # coinauto's master switch and kill switch: off = no coinauto order on any market
        s["ca_live"] = new["ca_live"] is True
    if isinstance(new.get("ca_markets"), dict):  # one switch per market; unknown markets are ignored
        s["ca_markets"] = {**s["ca_markets"], **{c: v is True for c, v in new["ca_markets"].items() if c in markets.OTHERS}}
    for c in markets.OTHERS:  # flat form ca_m_<coin>: true/false, for the git settings files (they take plain values only)
        if f"ca_m_{c}" in new:
            s["ca_markets"] = {**s["ca_markets"], c: new[f"ca_m_{c}"] is True}
    if "mg_auto" in new:  # the martingale Auto's real-money switch and kill switch (the owner, 2026-11-20): off = no auto order
        s["mg_auto"] = new["mg_auto"] is True
    for k, (lo, hi) in LIMITS.items():
        if k in new:
            try:
                v = float(new[k])
            except (TypeError, ValueError):
                raise Refused(f"{k} is not a number")
            if not (lo <= v <= hi):
                raise Refused(f"{k} must be between {lo:g} and {hi:g}")
            s[k] = v
    _write({**s, "plan": SETTINGS_PLAN})
    # every save is logged with its values, so the max in force at any moment can be rebuilt (2026-11-26: 117 saves on
    # 11-24..26 left no record of what mg_max was when stakes went over it)
    _log({"event": "settings", "changed": sorted(new),
          "values": {k: s.get(k) for k in sorted(new) if k in s}})
    journal.BOOK = "paper" if (s.get("mg_paper") is True or account.SHADOW) else "real"
    journal.OWN_ONLY = s.get("mg_own") is True
    return s


def _write(s):
    os.makedirs(os.path.dirname(SETTINGS_FILE), mode=0o700, exist_ok=True)
    tmp = SETTINGS_FILE + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(s, f)
    os.replace(tmp, SETTINGS_FILE)


# ---------- the book, per side ----------
def _num(x):
    try:
        return float(x.get("value") if isinstance(x, dict) else x)
    except (TypeError, ValueError, AttributeError):
        return None


def _get(url):
    """GET JSON on a kept-alive connection (httppool, 2026-12-08: ~15 ms less per read than a new connection each time).
    An answer of 400 or more raises urllib.error.HTTPError as urlopen did (fetch_book's 404 fallback reads e.code)."""
    code, body = httppool.get(url, headers={"Accept": "application/json", "User-Agent": "desk-polychart/1.0"}, timeout=8)
    if code >= 400:
        raise urllib.error.HTTPError(url, code, f"HTTP {code}", None, io.BytesIO(body))
    return json.loads(body)


UNKNOWN_DEPTH = 1e9  # a top-of-book level whose size the exchange did not say


def _bust():
    """A unique query value. Cloudflare caches /book and /bbo for up to 30 s (max-age=30; measured 2026-11-20 07:46Z: the
    cached book showed a top bid 0.83 while the market was 0.77/0.78); a new URL each time gets the live book."""
    return time.time_ns() // 1000000


def fetch_book(slug):
    """(yes_bids high->low, yes_asks low->high) as [(price, size)], fresh from the exchange.
    The full book is /book. Around 13:50Z on 2026-11-19 /book began answering 404 for live crypto windows
    while /market/slug still worked (PR #360), so: /book, then /bbo, then the market's own best bid/ask.
    The fallbacks give one level per side; its size is the stated depth, or unknown, and the IOC limit at
    that price still caps what can be paid."""
    q = urllib.parse.quote(slug)
    lv = lambda rows: [(p, s) for p, s in ((_num(r.get("px")), _num(r.get("qty"))) for r in rows or []) if p and s and s > 0]
    try:
        d = (_get(f"{GATEWAY}/v1/markets/{q}/book?_={_bust()}") or {}).get("marketData") or {}
        bids, asks = sorted(lv(d.get("bids")), key=lambda x: -x[0]), sorted(lv(d.get("offers")), key=lambda x: x[0])
        if bids or asks:
            return bids, asks
    except urllib.error.HTTPError as e:
        if e.code != 404:
            raise
    for url, pick in ((f"{GATEWAY}/v1/markets/{q}/bbo?_={_bust()}", lambda j: j.get("marketData", j)), (f"{GATEWAY}/v1/market/slug/{q}", lambda j: j.get("market") or {})):
        try:
            m = pick(_get(url) or {}) or {}
        except urllib.error.HTTPError:
            continue
        bid = _num((m.get("bestBidQuote") or {}).get("px") if isinstance(m.get("bestBidQuote"), dict) and "px" in m.get("bestBidQuote") else m.get("bestBidQuote") or m.get("bestBid"))
        ask = _num((m.get("bestAskQuote") or {}).get("px") if isinstance(m.get("bestAskQuote"), dict) and "px" in m.get("bestAskQuote") else m.get("bestAskQuote") or m.get("bestAsk"))
        bd, ad = _num(m.get("bidDepth")), _num(m.get("askDepth"))
        if bid or ask:
            return ([(bid, bd or UNKNOWN_DEPTH)] if bid else []), ([(ask, ad or UNKNOWN_DEPTH)] if ask else [])
    return [], []


def fetch_top(slug):
    """(Up bid, Up ask) from /market/slug, the second feed. Measured 2026-11-20 07:13Z: /book sat frozen for
    16-25 s (transactTime unchanged over five reads) while this moved 0.80 -> 0.86; at 07:11 it was the other
    way round. Neither is trusted alone, so a limit is set from the worse of the two (see quote())."""
    try:
        m = (_get(f"{GATEWAY}/v1/market/slug/{urllib.parse.quote(slug)}") or {}).get("market") or {}
    except Exception:
        return None, None
    px = lambda q: _num(q.get("px")) if isinstance(q, dict) and "px" in q else _num(q)
    return px(m.get("bestBidQuote")), px(m.get("bestAskQuote"))


_meta_cache = {}  # slug -> (tick, min_qty, fetched_at): a window's tick and minimum size never change while it trades
META_TTL = 900.0


def fetch_meta(slug):
    """(tick, min_qty). Falls back to 1c and whole shares, which are always valid sizes. A real answer is kept for the
    window (META_TTL): quote() and place() each asked for it, two round trips to Polymarket before every order
    (the owner, 2026-11-28: "we are way to slow"). A fallback answer is not kept, so the next call asks again."""
    hit = _meta_cache.get(slug)
    if hit and time.time() - hit[2] < META_TTL:
        return hit[0], hit[1]
    try:
        m = (_get(f"{GATEWAY}/v1/market/slug/{urllib.parse.quote(slug)}") or {}).get("market") or {}
    except Exception:
        m = {}
    tick, mq = _num(m.get("orderPriceMinTickSize")), _num(m.get("minimumTradeQty"))
    ok = bool(tick and 0 < tick < 1)
    tick, mq = (tick if tick and 0 < tick < 1 else 0.01), (mq if mq and mq > 0 else 1.0)
    if ok:
        now = time.time()
        for k in [k for k, v in _meta_cache.items() if now - v[2] > META_TTL]:
            _meta_cache.pop(k, None)
        _meta_cache[slug] = (tick, mq, now)
    return tick, mq


def side_levels(bids, asks, side, action):
    """The levels a BUY or SELL of Up/Down walks, best first, in that side's own price."""
    if side == "Up":
        return list(asks) if action == "BUY" else list(bids)
    flip = lambda rows: [(round(1 - p, 6), s) for p, s in rows]
    return flip(bids) if action == "BUY" else flip(asks)  # Down ask = 1 - Up bid; Down bid = 1 - Up ask


def _dec(step):
    s = f"{step:.6f}".rstrip("0")
    return len(s.split(".")[1]) if "." in s else 0


def floor_to(x, step):
    return round(math.floor(x / step + 1e-9) * step, _dec(step))


def fee_est(qty, px):
    return round(FEE_COEF * qty * px * (1 - px), 2)


def walk_buy(levels, usd, cap, min_qty=1.0):
    """Spend up to `usd` on the cheapest offers at or under `cap`. Returns the plan."""
    left, qty, cost, used = usd, 0.0, 0.0, []
    for p, s in levels:
        if p > cap + 1e-9 or left < p * min_qty - 1e-9:
            break
        take = floor_to(min(s, left / p), min_qty)
        if take <= 0:
            break
        qty += take; cost += take * p; left -= take * p; used.append((p, take))
    return _plan(levels, used, qty, cost, "BUY")


def walk_sell(levels, qty_want, floor, min_qty=1.0):
    """Sell up to `qty_want` into the highest bids at or above `floor`."""
    left, qty, cost, used = floor_to(qty_want, min_qty), 0.0, 0.0, []
    for p, s in levels:
        if p < floor - 1e-9 or left <= 1e-9:
            break
        take = min(s, left)
        qty += take; cost += take * p; left -= take; used.append((p, take))
    return _plan(levels, used, qty, cost, "SELL")


def _plan(levels, used, qty, cost, action):
    best = levels[0][0] if levels else None
    avg = cost / qty if qty else None
    worst = used[-1][0] if used else None
    return {"action": action, "depth_unknown": any(s >= UNKNOWN_DEPTH for _, s in levels[:1]), "qty": round(qty, 4), "avg": round(avg, 4) if avg else None, "limit": worst, "best": best,
            "usd": round(cost, 2), "slippage": round(abs(avg - best), 4) if avg and best else 0.0,
            "fee_est": fee_est(qty, avg) if avg else 0.0, "levels": [{"px": p, "qty": round(q, 4)} for p, q in used]}


# ---------- the owner's position in one window ----------
HAND_SKIP = ("advisor", "s2", "coinauto")


def is_hand(req):
    """the owner's own tap on the window view (the owner, 2026-12-08: "when i trade i have no restrictions"). serve.py marks every order
    and quote that comes in over HTTP from the page with hand=True; the server's bots (mgauto, s2live, coinauto) call place()
    in-process with server=True and never carry it. A page order tagged auto, or by the advisor, is a bot too.
    A hand order skips every money limit: per-order max, Max stake per window, daily loss limit and floor, the day stop at half
    of yesterday's profit, the martingale-goal tap guard, the one-order-a-second pace and the unknown-order buy suspension.
    What still holds is integrity only: live switch, a crypto Up/Down window, Up/Down and BUY/SELL, a confirm id never sent
    twice, a price of 1-99c on the market's tick, more than zero shares, and a sell no bigger than what is held."""
    return (req.get("hand") is True and req.get("auto") is not True and req.get("server") is not True
            and req.get("strategy") not in HAND_SKIP)


SHADOW_FORCE = {"live": False, "mg_paper": True, "one_tap": False, "advisor_auto": False, "s2_live": False, "l99_real": False, "l99_paper": False, "dd_paper": False, "dd_real": False,
                "ca_live": False, "ca_paper": False}  # what trade.settings() forces in the shadow copy (account.SHADOW)


def is_paper(req, s):
    """A server Auto or S2 order while the Paper switch is on: simulated, never sent (paper_place). The other coins
    (strategy coinauto) follow their own switch ca_paper only, so Bitcoin can trade real while they trade on paper."""
    if req.get("server") is not True:
        return False
    if req.get("strategy") == "coinauto":
        return s.get("ca_paper") is True
    return s.get("mg_paper") is True


def paper_position(slug):
    """The paper book's net position in a window, the way the exchange nets it: Up shares minus Down shares."""
    w = journal.window_real(slug, exclude=("late99", "ddown"), book="paper")  # late99 paper is its own bet: never Auto's or S2's to sell
    net = (w["legs"].get("Up") or 0) - (w["legs"].get("Down") or 0)
    if abs(net) < 1e-6:
        return None
    return {"side": "Up" if net > 0 else "Down", "qty": round(abs(net), 4), "cost": None}


def position(slug, stale=False):
    """{'side': 'Up'|'Down', 'qty', 'cost'} or None. Reads the exchange, never trusts the page. Paper mode: the paper book.
    stale=True only for the owner's own taps: after a refused read the last good one (no order since, < 15 s) stands in."""
    if journal.BOOK == "paper":
        return paper_position(slug)
    code, body = account.read("positions", stale=stale)
    if code != 200:
        raise Refused(f"could not read your positions (Polymarket answered {code})")
    p = (json.loads(body).get("positions") or {}).get(slug)
    if not p:
        return None
    net, cost = _num(p.get("netPositionDecimal")) or _num(p.get("netPosition")), _num(p.get("cost"))
    if not net:
        return None
    return {"side": "Up" if net > 0 else "Down", "qty": abs(net), "cost": abs(cost) if cost is not None else None}


def own_held(req, held, side):
    """Server Auto's sells name the shares that are Auto's own in the window ("own": its Up minus Down legs from its own
    logged fills). The exchange nets every strategy into one position, so without this a 100% sell also sold S2's shares
    and booked the whole sale to martingale (2026-12-04 0820z paper: Auto held 5.94 Down, S2 2.02, Auto sold 7.96).
    Paper: Auto's own shares are the position. Real: never more than the exchange's net position on that side."""
    own = _num(req.get("own")) if req.get("own") is not None else None
    if own is None or req.get("action") != "SELL":
        return held
    if own <= 1e-6:
        return None
    if journal.BOOK == "paper":
        return {"side": side, "qty": round(own, 4), "cost": None}
    if held and held["side"] == side:
        return {**held, "qty": min(held["qty"], own)}
    return held


FRESH_DROP, FRESH_RULES = 0.08, ("edge", "instant", "late")


def fell(slug, side, req, s):
    """Price check at the send (switch mg_fresh, default ON; loss review 2026-12-07 19:31Z). Real 1900z: Auto decided Up at a
    75c ask with the model at 80%, BTC fell $75 through the target inside the same second, and the order filled ~500 ms
    later at 32c: the decision was for a market that no longer existed (Down won). Just before a first bet goes out, the
    markets socket's live ask for the side is compared with the ask the decision saw (req price); FRESH_DROP or more lower
    = the side is collapsing, no order. A higher ask is the limit's job. Switches and recovery buys are not checked."""
    if s.get("mg_fresh") is False or req.get("rule") not in FRESH_RULES or LIVE_TOP is None:
        return None
    # dec_ask = the socket ask the decision itself read. "price" is the REST book's best offer from the quote, which can be
    # seconds behind in a fast move (2026-12-08 0110z: book 41c, socket 59c, limit 62c, filled 58c), so it is only the fallback.
    was = _num(req.get("dec_ask")) or _num(req.get("price"))
    try:
        lv = LIVE_TOP(slug)
    except Exception:
        lv = None
    if not was or not isinstance(lv, dict):
        return None
    ub, ua = _num(lv.get("bid")), _num(lv.get("ask"))
    ask = ua if side == "Up" else (1 - ub if ub else None)
    if not ask or not 0 < ask < 1 or was - ask < FRESH_DROP - 1e-9:
        return None
    return f"{side} fell from {was * 100:.0f}c to {ask * 100:.0f}c since the decision: no bet into a falling price"


def crossed(slug, side, strategy, s):
    """One side per window (switch mg_nocross, default OFF; loss review 2026-12-07 09:31Z: real Auto and S2 took opposite
    sides at 0835z, 0840z and 0900z, so the two bets partly cancelled and paid two fees). Before a bot BUY: a reason string
    when the OTHER bot already holds the other side in this window, else None. Whoever bet first keeps the window."""
    if s.get("mg_nocross") is not True:
        return None
    other = "Down" if side == "Up" else "Up"
    if strategy == "s2":
        legs, who = journal.window_real(slug)["legs"], "Auto"
    else:
        legs, who = journal.window_real(slug, only="s2")["legs"], "S2"
    net = (legs.get(other) or 0) - (legs.get(side) or 0)
    return f"{who} holds {net:.2f} {other} in this window: no {side} bet against it" if net >= 0.5 else None


# ---------- reads started early, so the order does not wait for them (order-path speed, 2026-12-08) ----------
# Profile on the server (job 20261209-0010-place-profile): hands_off()'s positions read sat between every bot buy's
# checks and its send, ~65-100 ms each time. A bot's quote now starts that read in the background; place() uses it when it
# started at most PREFETCH_FRESH s before the checks, and waits for it if it is still in flight. Older or failed = read again.
PREFETCH_FRESH = 2.0
_pre = {"at": 0.0, "res": None, "thread": None}
_pre_lock = threading.Lock()


def prefetch_positions():
    """Start one positions read in the background (no-op if one is already running)."""
    with _pre_lock:
        t = _pre["thread"]
        if t is not None and t.is_alive():
            return
        at = time.time()

        def run():
            try:
                res = account.read("positions")
            except Exception:
                res = None
            with _pre_lock:
                if _pre["at"] == at:
                    _pre["res"] = res
        _pre.update(at=at, res=None, thread=threading.Thread(target=run, daemon=True, name="pos-prefetch"))
        _pre["thread"].start()


def positions_read(now=None):
    """account.read("positions"), or the prefetched answer when it is fresh enough (waiting for it if still in flight)."""
    now = time.time() if now is None else now
    with _pre_lock:
        at, t = _pre["at"], _pre["thread"]
    if t is not None and 0 <= now - at <= PREFETCH_FRESH:
        t.join(max(0.0, PREFETCH_FRESH - (time.time() - at)))
        with _pre_lock:
            res = _pre["res"] if _pre["at"] == at else None
        if res and res[0] == 200:
            return res
    return account.read("positions")


_meta_busy = set()
WARM = False  # serve.py turns this on for the live server; tests and tools never start background reads


def warm_meta(slugs):
    """Look up the tick and minimum size of these windows in the background, so the first order of a window does not wait
    for it (fetch_meta keeps a real answer for the window). Cheap to call every loop: known or in-flight slugs are skipped."""
    if not WARM:
        return
    for slug in slugs:
        if not slug or slug in _meta_cache or slug in _meta_busy:
            continue
        _meta_busy.add(slug)

        def run(sl=slug):
            try:
                fetch_meta(sl)
            except Exception:
                pass
            finally:
                _meta_busy.discard(sl)
        threading.Thread(target=run, daemon=True, name="meta-warm").start()


HANDS_TOL, HANDS_LAG, HANDS_COOL = 0.5, 10.0, 600.0
ADDON_FROM = 180.0  # s into the window: with mg_own, the bots may add to the owner's own side from here (the last 2 minutes of a 5 m window)


def his_net(slug, now=None):
    """the owner's own net shares in a window (+ = Up, - = Down): the exchange's net position minus every bot's logged net.
    None when the positions cannot be read."""
    bots = journal.window_real(slug, exclude=("manual",), book="real")
    code, body = positions_read(now)
    if code != 200:
        return None
    p = (json.loads(body).get("positions") or {}).get(slug) or {}
    net = _num(p.get("netPositionDecimal")) or _num(p.get("netPosition")) or 0.0
    return net - ((bots["legs"].get("Up") or 0) - (bots["legs"].get("Down") or 0))


def add_on(slug, side, why, now):
    """mg_own (the owner, 2026-12-12 09:04Z: "Yes but let's say like the end of the window auto can add on to it"): in a window
    the owner is trading himself, a bot may buy only the side he holds, and only from ADDON_FROM s into the window. A buy of the
    other side is always refused: the exchange nets Up against Down, so it would cancel his own shares. -> reason or None."""
    hn = his_net(slug, now)
    if hn is None:
        raise Refused("could not read your positions")
    if abs(hn) < HANDS_TOL:
        return why + ": the bots stay out"
    hs = "Up" if hn > 0 else "Down"
    if side != hs:
        return f"you hold {abs(hn):.2f} {hs} of your own: a {side} buy would cancel against it, the bots stay out"
    w = journal.window_of(slug)
    t = now - w[0] if w else 0.0
    if t < ADDON_FROM:
        return f"you hold {abs(hn):.2f} {hs} of your own: the bots add to it only from {ADDON_FROM / 60:.0f}:00 into the window"
    return None
_his = {"at": 0.0, "slugs": set()}


def hands_off(slug, s, now=None, side=None):
    """the owner, 2026-12-07 04:19Z: "dont trade when im trading tho" (switch mg_handsoff, default ON). Before every real bot BUY:
    a reason string when the owner himself is in this window, else None. His trade = a page tap logged here (strategy manual), or
    the exchange's net position differing from the bots' own logged net by HANDS_TOL shares or more (a bet from the app).
    The exchange can lag our own fill by seconds, so a difference within HANDS_LAG s of a bot fill is not counted. Once seen,
    the bots stay out of that window, and out of every window for HANDS_COOL s after the last time his trade was seen."""
    if s.get("mg_handsoff") is False or journal.BOOK == "paper":
        return None
    now = time.time() if now is None else now
    why = None
    if slug in _his["slugs"]:
        why = "you are trading this window"
    elif journal.window_real(slug, only="manual", book="real")["n"] or journal.window_real(slug, only="manual", book="real")["sold"]:
        why = "you tapped a bet in this window"
    else:
        bots = journal.window_real(slug, exclude=("manual",), book="real")
        if now - (bots.get("last_at") or 0) >= HANDS_LAG:
            code, body = positions_read(now)
            if code != 200:
                raise Refused(f"could not read your positions (Polymarket answered {code})")
            p = (json.loads(body).get("positions") or {}).get(slug) or {}
            net = _num(p.get("netPositionDecimal")) or _num(p.get("netPosition")) or 0.0
            ours = (bots["legs"].get("Up") or 0) - (bots["legs"].get("Down") or 0)
            if abs(net - ours) >= HANDS_TOL:
                why = f"you hold {abs(net - ours):.2f} shares of your own in this window"
    if why:
        _his["slugs"].add(slug)
        _his["at"] = now
        if s.get("mg_own") is True and side:
            return add_on(slug, side, why, now)
        return why + ": the bots stay out"
    if s.get("mg_own") is True:  # the owner, 2026-12-12 09:19Z: "you don't have to wait 10 min just do it on the next window"
        return None
    if now - _his["at"] < HANDS_COOL:
        return f"you traded {(now - _his['at']) / 60:.0f} min ago: the bots wait {HANDS_COOL / 60:.0f} min after your last trade"
    return None


# ---------- quote: what a tap would do, nothing sent ----------
def quote(req, book=None, meta=None, pos=None, top=None):
    slug, side, action = req.get("slug"), req.get("side"), req.get("action")
    if not isinstance(slug, str) or not SLUG_RE.match(slug):
        raise Refused("only crypto Up/Down windows can be traded here")
    if side not in ("Up", "Down") or action not in ("BUY", "SELL"):
        raise Refused("side must be Up or Down, action BUY or SELL")
    s = settings()
    if (action == "BUY" and book is None and not is_hand(req) and s["live"] and not s["mg_paper"]
            and not (req.get("strategy") == "coinauto" and s.get("ca_paper") is True) and account.configured()):
        prefetch_positions()  # place()'s hands-off check needs it; read now, beside the book, not after the checks
    if (top is None and req.get("fast") is True and LIVE_TOP is not None and not isinstance(req.get("top"), (list, tuple))):
        try:  # a fast (bot) quote takes the markets socket's live bid/ask as the second feed instead of one more REST read
            lv = LIVE_TOP(slug)
        except Exception:
            lv = None
        if isinstance(lv, dict) and (_num(lv.get("bid")) or _num(lv.get("ask"))):
            req = {**req, "top": [lv.get("bid"), lv.get("ask")]}
    bids, asks = book or fetch_book(slug)
    tick, mq = meta or fetch_meta(slug)
    levels = side_levels(bids, asks, side, action)
    if top is None and isinstance(req.get("top"), (list, tuple)) and len(req["top"]) == 2 and any(_num(x) for x in req["top"]):
        # the server's Auto hands over the markets socket's live Up bid/ask (usstream.py, < 3 s old) as the second feed,
        # instead of one more REST read of /market/slug before the order (2026-11-28 latency fix)
        top = (_num(req["top"][0]), _num(req["top"][1]))
    tb, ta = top if top is not None else ((None, None) if book is not None else fetch_top(slug))
    other = side_levels([(tb, 1)] if tb else [], [(ta, 1)] if ta else [], side, action)
    other_px = other[0][0] if other else None  # the second feed's price for this side and action
    if pos is None and req.get("fast") is True and action == "BUY":
        pos = False  # a buy only uses the position for a "you hold the other side" note: Auto skips that round trip
    if pos is None and action == "BUY" and is_hand(req):
        # the owner's buy tap uses the position only for the "you hold the other side" note: a failed read (429) must not
        # stop the buy (2026-12-12: half his taps failed on "could not read your positions (429)")
        try:
            pos = position(slug, stale=True) if account.configured() or s["mg_paper"] else None
        except Refused:
            pos = False
    held = pos if pos is not None else (position(slug, stale=is_hand(req)) if account.configured() or s["mg_paper"] else None)
    held = own_held(req, held, side) if held is not False else held
    out = {"slug": slug, "side": side, "action": action, "live": s["live"] or s["mg_paper"], "settings": s, "position": held, "tick": tick, "min_qty": mq}
    if action == "BUY":
        # MARKET (the owner, 2026-11-20: "can we do best price or market price buy"): take the best offers now, no model
        # cap. The limit is still the worse feed's ask + price room, and for a bot the per-order max and daily loss limit hold (the owner's own taps have none: is_hand).
        market = req.get("market") is True
        try:
            usd = float(req.get("usd"))
            fair = None if market and req.get("fair") is None else float(req.get("fair"))
        except (TypeError, ValueError):
            raise Refused("a buy needs a dollar amount and the model's fair chance")
        if fair is not None and not (0 < fair < 1):
            if not market:
                raise Refused("the model has no fair chance yet (strike not verified)")
            fair = None
        if usd <= 0:
            raise Refused("type a dollar amount above $0")
        cap = 0.99 if market else floor_to(min(0.99, fair - s["min_edge"] / 100), tick)
        if other_px and (not levels or levels[0][0] > cap) and other_px <= cap:
            levels = [(other_px, UNKNOWN_DEPTH)]  # the book is stale above the cap; the other feed is under it
        budget = usd if is_hand(req) else min(usd, s["max_usd"])  # the owner's own taps: no per-order maximum
        plan = walk_buy(levels, budget, cap, mq)
        plan.update({"cap": cap, "fair": fair, "asked_usd": usd, "capped_by_max": usd > budget + 1e-9, "market": market, "hand": is_hand(req),
                     "edge": round(fair - plan["avg"], 4) if plan["avg"] and fair is not None else None})
        if plan["qty"]:
            # Room for the price to move between the quote and the fill (2026-11-20: three IOC buys at the walked
            # price expired unfilled while the window moved). The exchange still fills at the best offers, at or under
            # this limit, and the limit never goes above the cap. Shares are trimmed so shares x limit fits the budget.
            plan["limit_walk"] = plan["limit"]
            worst = max(plan["limit"], other_px or 0)  # the worse of the two feeds, so a stale one can't strand the order
            plan["limit"] = min(cap, floor_to(worst + s["slip"] / 100 + 1e-9, tick))
            plan["qty"] = min(plan["qty"], floor_to(budget / plan["limit"], mq))
        if not plan["qty"]:
            fair_txt = "" if fair is None else " (fair %.0f%% minus %g pt)" % (fair * 100, s["min_edge"])
            plan["why_none"] = (f"the cheapest {side} offer is {levels[0][0] * 100:.0f}c, above your cap {cap * 100:.0f}c{fair_txt}"
                                if levels else f"nobody is selling {side} right now")
        if held and held["side"] != side:
            plan["warn"] = f"you hold {held['side']}; buying {side} too hedges it"
    else:
        if not held or held["side"] != side:
            raise Refused(f"you hold no {side} in this window")
        best = levels[0][0] if levels else None
        try:
            pct = float(req.get("pct", 100)) if req.get("usd") is None else None
            usd = float(req["usd"]) if req.get("usd") is not None else None
        except (TypeError, ValueError):
            raise Refused("sell amount must be a number")
        if usd is not None:  # "sell $10 worth": shares = dollars / best bid, never more than held
            if usd <= 0:
                raise Refused("type a dollar amount above $0")
            if not best:
                raise Refused(f"nobody is bidding for {side} right now")
            want = min(held["qty"], usd / best)
            pct = round(100 * want / held["qty"], 1)
        else:
            if not (0 < pct <= 100):
                raise Refused("sell between 1% and 100%")
            want = held["qty"] if pct >= 100 else held["qty"] * pct / 100
        if other_px and (not best or other_px < best):
            best = other_px  # the floor counts from the lower of the two feeds' bids
        if other_px and not levels:
            levels = [(other_px, UNKNOWN_DEPTH)]
        market = req.get("market") is True  # market sell: the price room alone, no sell floor
        floor = 0.01 if market else (max(0.01, round(best - s["sell_floor"] / 100, 4)) if best else 1.0)
        try:  # PROFIT sell (the owner, 2026-11-20: "sells at the most profitable"): never under his break-even price
            min_px = float(req["min_price"]) if req.get("min_price") is not None else None
        except (TypeError, ValueError):
            raise Refused("min_price must be a number")
        if min_px is not None:
            if not (0.01 <= min_px <= 0.99):
                raise Refused("min_price must be between 1c and 99c")
            floor = max(floor, min_px)
        plan = walk_sell(levels, want, floor, mq)
        if plan["qty"]:  # same room on the way out, never under the sell floor
            plan["limit_walk"] = plan["limit"]
            worst = min(plan["limit"], other_px or 1.0)
            plan["limit"] = max(round(math.ceil(floor / tick - 1e-9) * tick, _dec(tick)), round(math.ceil((worst - s["slip"] / 100) / tick - 1e-9) * tick, _dec(tick)))
        plan.update({"pct": pct, "want": round(want, 4), "floor": floor,
                     "unsold": round(max(0.0, floor_to(want, mq) - plan["qty"]), 4)})
        if not plan["qty"]:
            plan["why_none"] = f"nobody is bidding for {side} right now" if not levels else "no bid within your sell floor"
    if other_px and levels and abs(other_px - levels[0][0]) >= 0.03:
        plan["feeds_disagree"] = f"Polymarket's two price feeds disagree ({levels[0][0] * 100:.0f}c vs {other_px * 100:.0f}c); one is a few seconds behind, so the fill can differ from this estimate"
    plan["other_px"] = other_px
    out["plan"] = plan
    return out


# ---------- the order ----------
def _post(path, body):
    if account.SHADOW:  # the paper-only copy never sends anything to the exchange, whatever asked for it
        return 403, {"error": "shadow copy: orders are never sent"}
    key_id, seed = account._load()
    ts = str(int(time.time() * 1000))
    sig = base64.b64encode(account.sign(seed, f"{ts}POST{path}".encode())).decode()
    req = urllib.request.Request(account.API + path, data=json.dumps(body).encode(), method="POST",
                                 headers={"X-PM-Access-Key": key_id, "X-PM-Timestamp": ts, "X-PM-Signature": sig,
                                          "Content-Type": "application/json", "Accept": "application/json", "User-Agent": "desk-polychart/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        txt = e.read()[:600].decode("utf-8", "replace")
        return e.code, {"error": re.sub(r"[A-Za-z0-9+/]{40,}={0,2}", "<redacted>", txt)}
    except Exception as e:
        return -1, {"error": type(e).__name__, "unknown": True}


def order_body(slug, side, action, limit, qty, tick, automated=False):
    wire = limit if side == "Up" else 1 - limit
    d = _dec(tick)
    return {"marketSlug": slug, "type": "ORDER_TYPE_LIMIT", "price": {"value": f"{round(wire, d):.{d}f}", "currency": "USD"},
            "quantity": qty, "tif": "TIME_IN_FORCE_IMMEDIATE_OR_CANCEL",
            "outcomeSide": "OUTCOME_SIDE_YES" if side == "Up" else "OUTCOME_SIDE_NO",
            "action": "ORDER_ACTION_BUY" if action == "BUY" else "ORDER_ACTION_SELL",
            "manualOrderIndicator": "MANUAL_ORDER_INDICATOR_AUTOMATED" if automated else "MANUAL_ORDER_INDICATOR_MANUAL", "synchronousExecution": True, "maxBlockTime": "5"}


def fills(resp, side):
    """Shares, average price (in the side's own terms), fee, from the exchange's executions."""
    qty = notional = fee = 0.0
    state = reject = None
    execs = []  # every execution's shares, price and fee (the owner 2026-12-02 Priority 3: 21 of 622 fills were charged 0.5-2.5c
    # under round(0.0695 x q x p x (1-p), 2); per-execution rounding of a fragmented fill is the suspect, so it is logged)
    for ex in (resp or {}).get("executions") or []:
        t = str(ex.get("type", ""))
        o = ex.get("order") or {}
        state = o.get("state") or state
        if "REJECT" in t:
            reject = ex.get("orderRejectReason") or ex.get("text") or "rejected"
        if t.endswith("FILL"):  # EXECUTION_TYPE_FILL / EXECUTION_TYPE_PARTIAL_FILL
            q, px = _num(ex.get("lastShares")) or 0.0, _num(ex.get("lastPx"))
            if q and px is not None:
                px = px if side == "Up" else 1 - px  # fills come back in Yes terms
                qty += q; notional += q * px
                execs.append([q, round(px, 4), _num(ex.get("commissionNotionalCollected"))])
            fee += _num(ex.get("commissionNotionalCollected")) or 0.0
    return {"filled": round(qty, 4), "avg": round(notional / qty, 4) if qty else None, "usd": round(notional, 2), "fee": round(fee, 2),
            "state": state, "reject": reject, "execs": execs[:20]}


def _log(rec):
    if not ORDER_LOG:
        return
    os.makedirs(os.path.dirname(ORDER_LOG), exist_ok=True)
    with open(ORDER_LOG, "a") as f:
        f.write(json.dumps({"at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), **rec}) + "\n")


YSTOP_FRAC, YSTOP_MIN = 0.5, 10.0
YSTOP_SKIP = ("s2", "coinauto", "late99", "ddown")  # S2 and the other coins keep their own stops (the owner 2026-12-02 08:29Z: "make s2 separate")


def _day_pnl(rows, day, after=None):
    return sum(b["pnl"] for b in rows if b["book"] == journal.BOOK and b["pnl"] is not None and b["closed_at"] and journal.day_of(b["closed_at"]) == day
               and b.get("strategy") not in YSTOP_SKIP and (after is None or b["closed_at"] > after))


def ystop(s, now=None):
    """(limit, today) for the stop at half of yesterday's profit (mg_ystop; the owner 2026-12-02 08:28Z: "yesterday we made 20 and we
    go down -10 the next day we stop like we do 50 percent", 08:29Z: "make s2 separate and I like the minimum option").
    Martingale, late and taps only (S2 and coinauto are left out on both days). limit = half of yesterday's profit, never under
    $10, never looser than the Daily loss box; None when it is off or yesterday was flat or red (the Daily loss box applies)."""
    if s.get("mg_ystop") is not True:
        return None, None
    now = now or time.time()
    try:
        rows = journal.recent_bets(now)  # yesterday's and today's bets are all this reads (order-path speed, 2026-12-08)
        # Reset budget counts this stop again from zero too (the owner 2026-12-02 08:58Z "Deploy and reset the stop"); the hard floor still holds
        yp, tp = _day_pnl(rows, journal.day_of(now - 86400)), _day_pnl(rows, journal.day_of(now), journal.budget_reset_at(now))
    except Exception:
        return None, None
    if yp <= 0:
        return None, tp
    lim = max(YSTOP_MIN, YSTOP_FRAC * yp)
    base = s.get("daily_loss") or 0.0
    return round(min(lim, base) if base > 0 else lim, 2), round(tp, 2)


def check(req, s, held, tick, now=None):
    """Every gate, whatever the page sent. Returns (slug, side, action, qty, limit) or raises Refused."""
    now = now or time.time()
    slug, side, action, nonce = req.get("slug"), req.get("side"), req.get("action"), req.get("nonce")
    if not s["live"] and not is_paper(req, s):
        raise Refused("live trading is OFF. Turn it on in the 🔑 panel.")
    if not isinstance(slug, str) or not SLUG_RE.match(slug):
        raise Refused("only crypto Up/Down windows can be traded here")
    if side not in ("Up", "Down") or action not in ("BUY", "SELL"):
        raise Refused("side must be Up or Down, action BUY or SELL")
    if not isinstance(nonce, str) or not (8 <= len(nonce) <= 64):
        raise Refused("missing confirm id")
    if nonce in _seen:
        raise Refused("that tap was already sent")
    hand = is_hand(req)
    side_paper = req.get("strategy") == "coinauto" and is_paper(req, s)  # other-coins paper: off the real orders' pace
    if not hand and not side_paper and now - _last_order[0] < 1.0:
        raise Refused("one order a second; wait a moment")
    try:
        qty, limit = float(req.get("qty")), float(req.get("limit"))
    except (TypeError, ValueError):
        raise Refused("shares and price must be numbers")
    if not (0.01 <= limit <= 0.99):
        raise Refused("price must be between 1c and 99c")
    if qty <= 0:
        raise Refused("nothing to trade")
    if abs(limit / tick - round(limit / tick)) > 1e-6:
        raise Refused("price is not on the market's tick")
    if hand:  # the owner's own tap: integrity checks only, no money limits (is_hand)
        if action == "SELL" and (not held or held["side"] != side or qty > held["qty"] + 1e-6):
            raise Refused(f"you hold {held['qty']:.2f} {held['side']}" if held else f"you hold no {side} in this window")
        return slug, side, action, qty, limit
    if action == "BUY" and not is_paper(req, s):
        import orderstate
        blk = orderstate.blocking()
        if blk:  # the owner 2026-12-02 12:46Z: no new order while an earlier one's status is unknown (it is reconciling)
            b = blk[0]
            raise Refused(f"buying is suspended: an earlier order ({b['action']} {b['side']} in {b['slug'][-15:]}) has an unknown status "
                          f"({b.get('why') or b['state']}). It is being checked against the exchange. Sell still works.")
    if action == "BUY":  # the daily loss limit (journal.py): real losses today lock real buys; sells never lock
        try:
            journal.check_buy(("paper" if req.get("strategy") == "coinauto" else journal.BOOK) if is_paper(req, s) else "real", s.get("daily_loss") or 0.0, now, hard=s.get("daily_hard_loss"), order_usd=qty * limit + FEE_COEF * qty * limit * (1 - limit),
                             slug=slug, side=side, qty=qty)
        except journal.Refused as e:
            raise Refused(str(e))
    if action == "BUY" and req.get("strategy") not in YSTOP_SKIP:
        lim, tp = ystop(s, now)
        if lim is not None and tp <= -lim + 1e-9:
            raise Refused(f"day stop: down ${-tp:.2f} today, half of yesterday's profit is ${lim:.2f}. Buying is locked until midnight Chicago. Sell still works.")
    if action == "BUY" and qty * limit > s["max_usd"] + 0.005:
        raise Refused(f"${qty * limit:.2f} is over your per-order maximum ${s['max_usd']:.2f}")
    if action == "SELL" and (not held or held["side"] != side or qty > held["qty"] + 1e-6):
        raise Refused(f"you hold {held['qty']:.2f} {held['side']}" if held else f"you hold no {side} in this window")
    # A sell is never blocked by a strategy's switch or cap (the owner, 19:31Z: "someone restricted me to sell"): with advisor
    # or martingale Auto turned OFF, a sell tagged with that strategy used to be refused.
    if action == "BUY" and req.get("strategy") == "advisor":
        check_advisor(req, s, side, action, qty, limit, slug, now)
    if action == "BUY" and req.get("strategy") == "s2":
        import s2live
        s2live.check_order(req, s, qty, limit, slug, now)
    elif action == "BUY" and req.get("strategy") == "late99":  # late99 real: its own switch, stake and day cap (late99.py)
        import late99
        late99.check_order(req, s, qty, limit, slug, now)
    elif action == "BUY" and req.get("strategy") == "ddown":  # double down real: its own switch, stake, calm rule and day cap (ddown.py)
        import ddown
        ddown.check_order(req, s, qty, limit, slug, now)
    elif action == "BUY" and req.get("strategy") == "coinauto":  # the Kalshi rule on the other coins (coinauto.py): its own switches and cap
        import coinauto
        coinauto.check_order(req, s, qty, limit, slug, now)
    elif action == "BUY" and req.get("auto") is True:
        check_mg_auto(req, s, side, action, qty, limit, slug, now)
    elif action == "BUY" and req.get("strategy") == "martingale":
        # the owner, 2026-11-25 05:07Z ("the profit was way to high so i had to sell"): 0500z Auto switched to Down at 05:02:50 and
        # page buys of Down followed at :51 and :52 ($126), sized from a page that had not seen the switch yet. A tapped
        # martingale buy on a side that already nets the goal, within 5 s of the window's last buy, is refused.
        w = journal.window_real(slug)
        have = (w["legs"].get(side) or 0) + w["sold"] - w["usd"] - w["fee"]
        goal = s.get("mg_goal") if isinstance(s.get("mg_goal"), (int, float)) else 0.25
        ago = now - (w.get("last_at") or 0)
        if w["n"] and ago < 5 and have >= goal - 0.005:
            raise Refused(f"this window already nets +${have:.2f} if {side} wins (last buy {ago:.0f} s ago): tap again in a few seconds if you mean it")
    if action == "BUY" and req.get("strategy") not in ("s2", "coinauto", "late99", "ddown"):  # S2 real and coinauto have their own stake and day cap; S2 real has its own stake and day cap; martingale's Max stake is for martingale's window
        check_window_max(s, slug, side, qty, limit)
    return slug, side, action, qty, limit


def check_window_max(s, slug, side, qty, limit):
    """The Max stake box (mg_max) is the most one window may lose, checked on EVERY buy: Auto, martingale, late, follow,
    peak and manual taps alike. Until 2026-11-26 only Auto and martingale-tagged taps were checked, and on 11-25 manual and
    follow taps took the 00:35Z window from $157 to $341 at risk. The cost is taken at the limit price plus the real
    0.0695 fee (charged on 286 fills Nov 30-Dec 2), the same fee Auto's own sizing (mgauto REAL_FEE) leaves room for."""
    mx = s.get("mg_max")
    if not (isinstance(mx, (int, float)) and mx > 0) or not SLUG_RE.match(slug or "") or "-5m-" not in slug:
        return
    smax = s.get("max_usd")
    if isinstance(smax, (int, float)) and 0 < smax < mx:
        mx = smax  # ONE max stake (the owner's improvement plan 2026-12-02: "Two different maximum stake limits"): Auto has always sized
        # a window to the lower of the Max stake box and the per-order max; the server's own window check now uses that same number
    cost = qty * limit + 0.0695 * qty * limit * (1 - limit)
    after = journal.window_at_risk_after(slug, side, qty, cost)
    if after > mx + 0.01:
        raise Refused(f"after this ${qty * limit:.2f} buy the window could lose ${after:.2f}, over your ${mx:.0f} max stake")


MG_LATE_LAST_ENTRY = 270  # the late-favourite rule (the owner, 2026-11-24 decision card): 2:00-4:30
MG_END_LAST_ENTRY = 295  # "Trade to end" ON: entries up to 5 s before the close, so an order can still fill
MG_AUTO_LAST_ENTRY = 240  # the $10-a-window Auto cap is gone (the owner, 2026-11-21: Auto skipped windows; "i dont want restrictions")


def check_mg_auto(req, s, side, action, qty, limit, slug, now):
    """The martingale Auto's real orders (the owner, 2026-11-20, decision card: "Yes, real Auto with limits"). The page decides
    (advisor signal + in-window martingale sizing); the server re-checks: its own switch, a daily loss limit must be set,
    5-minute windows only, no entry after 4:00. The per-window size is the Max stake box (mg_max), checked by the page."""
    if req.get("strategy") not in ("martingale", "late"):
        raise Refused("auto orders are martingale or late-favourite orders")
    if not s.get("mg_auto"):
        raise Refused("martingale Auto (real) is OFF")
    if req.get("server") is not True:
        # the owner, 2026-11-21: Auto runs on the server now (mgauto.py). A page left open on an old build kept its own Auto and
        # bet Up 5 s after the server bet Down in the 11:20Z window: only the server's own loop may send Auto orders.
        raise Refused("Auto now runs on the server: reload this page")
    # the owner, 2026-11-25 01:13Z: "take away the lock". A daily loss limit is no longer required for Auto: daily_loss 0 = the
    # lock is OFF (its switch); any number above 0 turns it back on. The per-window Max stake check below still applies.
    if action == "SELL":
        return
    w = journal.window_of(slug)
    if not w or w[2] != "5m":
        raise Refused("martingale Auto trades 5-minute windows only")
    if w[3] not in (None, "btc"):  # the other coins trade under coinauto.py's own switches (markets.py), never martingale's
        raise Refused("martingale Auto trades Bitcoin only")
    last = MG_END_LAST_ENTRY if s.get("mg_toend") is not False else MG_LATE_LAST_ENTRY if req.get("strategy") == "late" else MG_AUTO_LAST_ENTRY
    if now > w[0] + last or now < w[0]:
        raise Refused("martingale Auto does not enter after 4:00 into the window" if last == MG_AUTO_LAST_ENTRY
                      else "the late-favourite rule does not enter after 4:30 into the window" if last == MG_LATE_LAST_ENTRY
                      else "Auto does not enter in the last 5 s of the window")
    # Max bets a window (mg_steps), on EVERY Auto buy (the owner 2026-12-02, 0825z -$38.80: the log said "4 bets is your max" and the
    # break-even bot still bought 3 more, $119.38). Counts every non-S2 buy this window, the late favourite included.
    v = s.get("mg_steps")
    steps = round(v) if isinstance(v, (int, float)) and 1 <= v <= 30 else 4
    if journal.window_real(slug)["n"] >= steps:
        raise Refused(f"{steps} bets is your max for one window")


ADVISOR_PER_ORDER, ADVISOR_PER_WINDOW, ADVISOR_DAILY, ADVISOR_LAST_ENTRY = 10.0, 20.0, 100.0, 240


def check_advisor(req, s, side, action, qty, limit, slug, now):
    """The bet-sizing advisor's extra gates (js/advisor.js sends strategy "advisor"). The page decides; the server re-checks:
    its own switch, 5-minute windows only, no entry after 4:00, $10 an order and $20 a window, a price under the model's
    LOWER-bound probability after the fee, and a $100 worst-case day (realized + every open real position at full cost +
    this order). The $40-style daily_loss lock above still applies first; the tighter of the two binds."""
    if not s.get("advisor_auto"):
        raise Refused("advisor auto is OFF")
    if action == "SELL":
        return  # an exit only lowers risk
    w = journal.window_of(slug)
    if not w or w[2] != "5m":
        raise Refused("the advisor trades 5-minute windows only")
    if now > w[0] + ADVISOR_LAST_ENTRY or now < w[0]:
        raise Refused("the advisor does not enter after 4:00 into the window")
    cost = qty * limit
    if cost > ADVISOR_PER_ORDER + 0.005:
        raise Refused(f"advisor order ${cost:.2f} is over ${ADVISOR_PER_ORDER:.0f}")
    try:
        p_lo = float(req.get("p_lo"))
    except (TypeError, ValueError):
        raise Refused("advisor order without its lower-bound probability")
    if not limit + FEE_COEF * limit * (1 - limit) < p_lo:
        raise Refused(f"price {limit * 100:.0f}c plus fee is not under the model's lower bound {p_lo * 100:.1f}%")
    rows = journal.bets(now=now)
    spent = sum(b["buy_usd"] or 0 for b in rows if b["book"] == "real" and b["strategy"] == "advisor" and b["slug"] == slug)
    if spent + cost > ADVISOR_PER_WINDOW + 0.005:
        raise Refused(f"advisor already spent ${spent:.2f} in this window (cap ${ADVISOR_PER_WINDOW:.0f})")
    t = journal.today(s.get("daily_loss") or 0.0, now, rows, hard=s.get("daily_hard_loss"))
    open_cost = sum((b["held"] or 0) * (b["entry"] or 1.0) for b in rows if b["book"] == "real" and b["pnl"] is None and b["status"] in ("open", "waiting"))
    left = ADVISOR_DAILY + min(0.0, t["real"]["pnl"]) - open_cost
    if cost > left + 0.005:
        raise Refused(f"advisor daily budget: ${max(0.0, left):.2f} of ${ADVISOR_DAILY:.0f} left, worst case (realized {t['real']['pnl']:+.2f}, open ${open_cost:.2f})")


PAPER_FEE = 0.0695  # the taker fee Polymarket US actually charged on 286 fills Nov 30-Dec 2


# Paper execution (the owner 2026-12-02 12:46Z: latency, liquidity consumption, competing orders, partial fills, queue
# uncertainty). Every paper order waits PAPER_LATENCY (the median real send-to-answer time, 113 ms on 501 real orders
# Dec 1-2, p90 164 ms), then reads the book once; the three scenarios are computed from that one book.
# CALIBRATED 2026-12-02 13:13Z on Polymarket US L2 books (pmdata, Nov 9, 288 windows, 154,234 samples, branch
# claude/project-thread-9f2kmc research/polyus_pmdata/fill_depth_2026-11-09.txt): a price level is all-or-nothing
# 113 ms later. The best ask level is entirely gone 9.5% of the time (10.7% in 0:00-1:00, 10.0% in 1:00-4:00, lower
# after 4:00) and otherwise median 100% still there. Real IOC orders Dec 1-2: 109 of 851 filled nothing (12.8%), 5
# partial (0.6%). So the earlier "70% of each level" guess was the wrong SHAPE (it made partial fills real orders do not
# show) and is replaced by:
#   optimistic  every displayed share is ours; a socket-only price fills the whole order
#   realistic   the book as read after the latency, each level inside the limit dropped with probability GONE_P (0,
#               see VALIDATED below); a socket-only price (no book depth) fills half
#   stressed    each level dropped with probability 2 x STRESS_GONE_P, the book one tick against us, no socket-only fills
# The draw is seeded by the order's nonce, so a paper order's three outcomes are reproducible from its log line.
# VALIDATED 2026-12-02 14:15Z (research/lab H012, branch claude/project-thread-9f2kmc 0f8a608): 646 real orders Nov 30-
# Dec 1 replayed on the true US book at send + 113 ms. A plain book walk classified 95.7% of them right (real 12.2% no
# fill vs 13.5% predicted): the no-fills are the book moving before arrival, with no sign of other takers racing us.
# Paper already reads the book AFTER waiting PAPER_LATENCY, so that movement is in its book; dropping levels on top
# double-counted it. GONE_P is therefore 0 for realistic (a plain book walk after the latency) and stays as the
# stressed scenario's extra loss (2 x STRESS_GONE_P).
PAPER_LATENCY, GONE_P, STRESS_GONE_P, STRESS_TICKS = 0.113, 0.0, 0.10, 1
# The markets socket's live best bid/ask (usstream.Relay.get: {"bid", "ask", ...} or None when stale), set by serve.py.
# Why (2026-12-02 18:50Z check): paper filled 88 of 90 orders (2.2% no fill) while real orders missed 12.8% (BUYs 17% after
# the Dec 1 stall was gone). H012 showed a walk of the TRUE book at +113 ms reproduces real (13.5% vs 12.2%), but paper
# walks the REST /book, which sits behind a ~30 s cache: the same stale levels that set the limit are still "there" to fill
# against (1630z: /book still showed 81c while the socket showed 62c). So levels better than the socket's price are gone.
LIVE_TOP = None
SCENARIOS = ("optimistic", "realistic", "stressed")


def paper_fill(slug, side, action, qty, limit, book=None, top=None, scenario="optimistic", tick=0.01, seed=None, live=None):
    """What an IOC order would have filled: walk the book (and the markets feed's top as a second source) up to the limit,
    under one of SCENARIOS. Returns (filled, avg). Called with the order lock held."""
    import random
    bids, asks = book or fetch_book(slug)
    levels = side_levels(bids, asks, side, action)
    tb, ta = top if top is not None else fetch_top(slug)
    other = side_levels([(tb, 1)] if tb else [], [(ta, 1)] if ta else [], side, action)
    gone = {"optimistic": 0.0, "realistic": GONE_P, "stressed": min(1.0, 2 * STRESS_GONE_P)}.get(scenario, 0.0)
    shift = (STRESS_TICKS * tick if scenario == "stressed" else 0.0) * (1 if action == "BUY" else -1)
    rnd = random.Random(f"{seed}|{scenario}")  # the same nonce draws the same levels away every time
    levels = [(round(px + shift, 4), sz) for px, sz in levels if not (gone and rnd.random() < gone)]
    other = [(round(px + shift, 4), sz) for px, sz in other]
    if live:  # (Up bid, Up ask) from the socket at arrival: the REST book's levels better than it are gone
        lb, la = live
        best = side_levels([(lb, 1)] if lb else [], [(la, 1)] if la else [], side, action)
        if best:
            b = round(best[0][0] + shift, 4)
            better = (lambda px: px < b - 1e-9) if action == "BUY" else (lambda px: px > b + 1e-9)
            levels = [(px, sz) for px, sz in levels if not better(px)]
            if not levels or abs(levels[0][0] - b) > 1e-9:  # the socket's price itself, size unknown
                levels = [(b, UNKNOWN_DEPTH if scenario == "optimistic" else qty / 2)] + levels
            other = []  # the socket replaces the slower second feed
    ok = (lambda px: px <= limit + 1e-9) if action == "BUY" else (lambda px: px >= limit - 1e-9)
    levels = [(px, sz) for px, sz in levels if ok(px) and 0 < px < 1]
    if not levels and other and ok(other[0][0]) and scenario != "stressed":
        # the book is stale; the other feed has a price inside the limit, size unknown
        levels = [(other[0][0], UNKNOWN_DEPTH if scenario == "optimistic" else qty / 2)]
    left, got, cost = qty, 0.0, 0.0
    for px, sz in levels:
        n = min(left, sz)
        got += n; cost += n * px; left -= n
        if left <= 1e-9:
            break
    return (round(got, 4), round(cost / got, 4)) if got > 0 else (0.0, None)


def paper_place(req, s):
    """A paper order: every gate in check() exactly as a real one (the paper book's day stop, max bets, Max stake), then a
    simulated fill at the live book, journaled in book "paper". Nothing is sent to Polymarket."""
    slug = req.get("slug")
    held = own_held(req, paper_position(slug), req.get("side")) if req.get("action") == "SELL" else None
    try:
        tick, _ = fetch_meta(slug)
        slug, side, action, qty, limit = check(req, s, held, tick)
        why = (crossed(slug, side, req.get("strategy"), s) or fell(slug, side, req, s)) if action == "BUY" else None
        if why:
            raise Refused(why)
    except Refused as e:
        _log({"event": "refused", "paper": True, "slug": slug, "side": req.get("side"), "action": req.get("action"), "qty": req.get("qty"), "limit": req.get("limit"), "why": str(e)})
        raise
    _seen[req["nonce"]] = time.time()
    if req.get("strategy") != "coinauto":  # other-coins paper never delays a real order's one-a-second pace
        _last_order[0] = time.time()
    scen = s.get("paper_exec") if s.get("paper_exec") in SCENARIOS else "realistic"
    alt, live = {}, None
    try:
        if PAPER_LATENCY > 0:
            time.sleep(PAPER_LATENCY)  # the book the order meets is the one ~113 ms after the decision, like a real send
        book, top = fetch_book(slug), fetch_top(slug)
        lv = LIVE_TOP(slug) if LIVE_TOP else None
        live = (lv.get("bid"), lv.get("ask")) if isinstance(lv, dict) and (lv.get("bid") or lv.get("ask")) else None
        for sc in SCENARIOS:
            alt[sc] = paper_fill(slug, side, action, qty, limit, book=book, top=top, scenario=sc, tick=tick, seed=req.get("nonce"), live=live)
        filled, avg = alt[scen]
    except Exception as e:
        filled, avg = 0.0, None
        err = f"no price ({type(e).__name__})"
    else:
        err = None if filled else "no price inside the limit"
    out = {"http": 200, "order_id": f"paper-{req['nonce']}", "paper": True, "filled": filled, "avg": avg,
           "usd": round(filled * avg, 2) if filled else 0.0, "fee": round(PAPER_FEE * filled * avg * (1 - avg), 2) if filled else 0.0}
    # fee rounded to the cent like the exchange: 594 of 622 real fills Nov 30-Dec 2 equal round(0.0695 x q x p x (1-p), 2)
    if err:
        out["error"] = err
    out["paper_exec"] = scen
    out["paper_live"] = bool(live)  # the socket's price was there to check the REST book against
    if isinstance(req.get("lat"), dict):  # Auto's own timing (tick age, decide, quote), as real orders log it
        out["lat"] = {k: v for k, v in req["lat"].items() if isinstance(k, str) and isinstance(v, (int, float))}
    out["scenarios"] = {k: [v[0], v[1]] for k, v in alt.items()}
    _log({"event": "order", "paper": True, "slug": slug, "side": side, "action": action, "qty": qty, "limit": limit, "strategy": req.get("strategy") or "manual",
          "auto": True, "rule": str(req.get("rule"))[:20] if req.get("rule") else None, "dec_ask": _num(req.get("dec_ask")), **out})
    if filled:
        strat = req.get("strategy") if req.get("strategy") in ("martingale", "late", "s2", "coinauto") else "martingale"
        journal.add_fill("paper", strat, slug, side, action, filled, avg, out["usd"], out["fee"], model_p=req.get("model_p"),
                         price=req.get("price"), oid=out["order_id"], ctx=req.get("ctx"), auto=True)
    return out


def place(req):
    t_in = time.time()
    if req.get("strategy") == "coinauto" and is_paper(req, settings()):
        # other-coins paper never waits on, or holds up, the order lock: real Bitcoin orders are never slowed by a paper fill
        if not isinstance(req.get("slug"), str) or not SLUG_RE.match(req["slug"]):
            raise Refused("only crypto Up/Down windows can be traded here")
        return paper_place(req, settings())
    with _lock:
        t_lock = time.time()
        s = settings()
        slug = req.get("slug")
        if not isinstance(slug, str) or not SLUG_RE.match(slug):
            raise Refused("only crypto Up/Down windows can be traded here")
        if is_paper(req, s):
            return paper_place(req, s)
        if account.SHADOW:
            raise Refused("shadow copy: paper orders from its own Auto only")
        if not account.configured():
            raise Refused("no key saved")
        tick, _ = fetch_meta(slug)
        held = own_held(req, position(slug, stale=is_hand(req)), req.get("side")) if req.get("action") == "SELL" else None
        try:
            slug, side, action, qty, limit = check(req, s, held, tick)
        except Refused as e:
            _log({"event": "refused", "slug": slug, "side": req.get("side"), "action": req.get("action"), "qty": req.get("qty"), "limit": req.get("limit"), "why": str(e)})
            raise
        if req.get("server") is True and action == "BUY":  # after every other gate: only an order that would really go asks the exchange
            why = crossed(slug, side, req.get("strategy"), s) or hands_off(slug, s, side=side) or fell(slug, side, req, s)
            if why:
                _log({"event": "refused", "slug": slug, "side": side, "action": "BUY", "qty": qty, "limit": limit, "why": why})
                raise Refused(why)
        _seen[req["nonce"]] = time.time()
        for k in [k for k, t in _seen.items() if time.time() - t > 3600]:
            _seen.pop(k, None)
        _last_order[0] = time.time()
        body = order_body(slug, side, action, limit, qty, tick, automated=req.get("strategy") == "advisor" or req.get("auto") is True)
        _log({"event": "intent", "slug": slug, "side": side, "action": action, "qty": qty, "limit": limit, "strategy": req.get("strategy") or "manual", "auto": req.get("auto") is True})
        import orderstate
        orderstate.begin(req["nonce"], slug, side, action, qty, limit, req.get("strategy"))  # on disk BEFORE the send
        t_send = time.time()
        try:
            code, resp = _post("/v1/orders", body)
        except Exception as e:  # _post catches its own errors; anything else is still "no answer", never "not filled"
            code, resp = -1, {"error": type(e).__name__, "unknown": True}
        account.forget_reads()  # whatever came of it, the next positions/balance read is a fresh one
        t_back = time.time()
        out = {"http": code, "order_id": (resp or {}).get("id"), **fills(resp, side)}
        ost = orderstate.finish(req["nonce"], code, out)
        out["order_state"] = ost
        if ost == "UNKNOWN":
            out["unknown"] = True
        # where the time went (ms), for the before/after latency numbers (2026-11-28): waiting for another order's lock,
        # the checks before the send, and Polymarket's answer (it executes synchronously, so this includes the fill)
        lat = {"lock": round((t_lock - t_in) * 1000), "pre": round((t_send - t_lock) * 1000), "post": round((t_back - t_send) * 1000)}
        if isinstance(req.get("lat"), dict):
            lat.update({k: v for k, v in req["lat"].items() if isinstance(k, str) and isinstance(v, (int, float)) and len(lat) < 12})
        out["lat"] = lat
        if code != 200:
            out["error"] = (resp or {}).get("error") or f"HTTP {code}"
        if ost == "UNKNOWN":
            out["error"] = ("no final answer from Polymarket: the order MAY have gone through. Buying is suspended while it is "
                            "checked against your positions (usually under 15 s).")
        _log({"event": "order", "slug": slug, "side": side, "action": action, "qty": qty, "limit": limit, "strategy": req.get("strategy") or "manual", "auto": req.get("auto") is True,
              "rule": str(req.get("rule"))[:20] if req.get("rule") else None, "dec_ask": _num(req.get("dec_ask")), **out})
        if out.get("filled") and out.get("avg"):  # the journal: what was paid beside what the model said at the tap
            strat = req.get("strategy") if req.get("strategy") in ("manual", "martingale", "follow", "advisor", "peak", "late", "s2", "late99", "coinauto", "ddown") else "manual"
            try:
                journal.add_fill("real", strat, slug, side, action, out["filled"], out["avg"], out["usd"], out.get("fee"),
                                 model_p=req.get("model_p"), price=req.get("price"), oid=out.get("order_id"), ctx=req.get("ctx"),
                                 auto=req.get("auto") is True)
            except Exception:
                pass
        return out
