"""Martingale Auto on the server, so it runs when every phone is locked (the owner, 2026-11-21: "Let's start moving it to the
server I want this live always").

The phone page used to decide and send Auto's real orders (btcview.js mgAutoTick), so a locked phone or a page in the
background stopped it (the 10:45Z window that day: the page went quiet at 10:46:16 and Auto never bet). This thread does
the same thing on the server, once a second, every 5-minute BTC window:

  1. the advisor's entry signal: js/advisor.js decide() for a window with no position (the same model coefficients,
     read from js/advisor_coefs.js, and the same inputs: Coinbase moved onto the app's target, 1-minute candles,
     5-minute volatility, Polymarket US's bid/ask);
  2. martingale sizing: js/martingale.js mgNext() on the window's group, and the group IS Polymarket US's own book for
     the window (recovery.js windowBook), so his regular bets count too (the owner, 2026-11-21: "i want it to be accounted
     for as well");
  3. the order goes through trade.quote() + trade.place() with strategy "martingale" and auto True, so every server gate
     still runs: the live switch, the red STOP AUTO switch (mg_auto), the $100/day realized-loss lock, 5m only, no entry
     after 4:00, max per order.

The boxes are the shared settings (mg_start, mg_sure, mg_goal, mg_steps, mg_max). It keeps no state of its own that a
restart can lose: the group is re-read from the exchange, and the bet count from the journal. tests/test_mgauto.py runs
the JavaScript functions beside these ports (when node is installed) so the two cannot drift apart.
"""
import json
import math
import os
import re
import threading
import time
import urllib.parse
import urllib.request

import account
import journal
import trade

HERE = os.path.dirname(os.path.abspath(__file__))
COINBASE = os.environ.get("COINBASE_API", "https://api.exchange.coinbase.com")
IV, SEC = "5m", 300

# ---------------- js/advisor.js (decide() for a window with no position) ----------------
CFG = {"dailyBudget": 100, "perOrder": 10, "perWindow": 20, "minOrder": 1, "kellyFrac": 0.25, "evFull": 0.05, "marginFloor": 0.02,
       "feeCoef": 0.06, "lastEntrySec": 240, "medSig5Bps": 8.55}
CPS = [0, 60, 120, 180, 240]


def load_model(path=os.path.join(HERE, "js", "advisor_coefs.js")):
    src = open(path).read()
    i = src.index("{", src.index("ADVISOR_MODEL"))
    j = src.rindex("}")
    return json.loads(src[i:j + 1])


MODEL = load_model()


def fin(x):
    return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)


def clamp(x, a, b):
    return min(b, max(a, x))


def fee(p):
    return CFG["feeCoef"] * p * (1 - p)


def cost(a):
    return a + fee(a)


def strike_features(t, price, strike, sig5, price60=None, minutes=(), closes30=()):
    if not (fin(price) and price > 0) or not (fin(strike) and strike > 0) or not (fin(sig5) and sig5 > 0) or not fin(t):
        return {"error": "no strike yet" if not (fin(strike) and strike > 0) else "volatility loading" if not (fin(sig5) and sig5 > 0) else "no live price"}
    sd_min = sig5 / 1e4 / math.sqrt(5)
    sig_sec = sd_min / math.sqrt(60)
    left = 300 - t
    z = clamp(math.log(price / strike) / (sig_sec * math.sqrt(max(left - 40, 1))), -8, 8)
    cross, last, above = 0, -1, 0
    for i, m in enumerate(minutes):
        if m["low"] <= strike <= m["high"]:
            cross += 1
            last = i
        if m["close"] > strike:
            above += 1
    mins = t / 60
    since = mins - last if last >= 0 else mins + 1
    abv = above / len(minutes) if minutes else 0.5
    mom1 = clamp(math.log(price / price60) / sd_min, -5, 5) if fin(price60) and price60 > 0 else 0
    er30 = 0.5
    if len(closes30) >= 2:
        path = sum(abs(closes30[i] - closes30[i - 1]) for i in range(1, len(closes30)))
        if path > 0:
            er30 = abs(closes30[-1] - closes30[0]) / path
    return {"t": t, "left": left, "z": z, "az": abs(z), "cross": cross, "since": since, "above": abv, "above_c": abv - 0.5, "mom1": mom1,
            "absmom": abs(mom1), "er30": er30, "cross_z": cross * z, "since_z": since * z, "er_z": er30 * z}


def _sig(s):
    return 1 / (1 + math.exp(-clamp(s, -30, 30)))


def _score(c, f):
    return sum(v if k == "intercept" else v * (f.get(k) or 0) for k, v in c.items())


def stacked_p(f, mid):
    m = clamp(mid, 1e-4, 1 - 1e-4)
    g = dict(f, lp=math.log(m / (1 - m)))
    t = clamp(f["t"], 0, 240)
    i = min(len(CPS) - 2, math.floor(t / 60))
    t0, t1 = CPS[i], CPS[i + 1]
    w = min(1.0, (t - t0) / (t1 - t0))  # after 4:00 ("Trade to end") use the 4:00 model, never extrapolate past it
    ms = MODEL["stacked"]
    return _sig((1 - w) * _score(ms[str(t0)], g) + w * _score(ms[str(t1)], g))


def margin(t):
    k = min(CPS, key=lambda c: (abs(c - t), CPS.index(c)))
    return max(CFG["marginFloor"], (MODEL.get("ece") or {}).get(str(k)) or 0)


def size_bet(p, ask, mg, bank=1000.0, sig5=None):
    if not fin(ask) or ask <= 0 or ask >= 0.995:
        return {"stake": 0, "edgeLo": None}
    c = cost(ask)
    edge_pt, edge_lo = p - c, p - mg - c
    if not edge_lo > 0:
        return {"stake": 0, "edgeLo": edge_lo, "edgePt": edge_pt}
    parts = [CFG["kellyFrac"] * edge_lo / (1 - c) * bank, CFG["perOrder"] * min(1, edge_lo / CFG["evFull"]),
             CFG["perOrder"] * clamp(CFG["medSig5Bps"] / sig5, 0.5, 1.5) if fin(sig5) and sig5 > 0 else CFG["perOrder"],
             CFG["perOrder"], CFG["perWindow"], bank, CFG["dailyBudget"]]
    stake = math.floor(max(0, min(parts)) * 100) / 100
    if stake < CFG["minOrder"]:
        stake = 0
    return {"stake": stake, "edgeLo": edge_lo, "edgePt": edge_pt}


def advisor_p(inp):
    """(P(Up), None) from the advisor model, or (None, why). With inp["adv_tick"] (button mg_adv_tick, the owner 2026-12-02 06:55Z:
    "update the advisor make it look tick by tick") the minute features include the minute in progress, built from the live
    ticks, so a crossing or a reversal counts the moment it happens instead of when its minute closes."""
    mins = inp.get("minutes_live") if inp.get("adv_tick") and inp.get("minutes_live") is not None else inp.get("minutes")
    f = strike_features(inp["t"], inp.get("price"), inp.get("strike"), inp.get("sig5"), inp.get("price60"), mins or [], inp.get("closes30") or [])
    if "error" in f:
        return None, f["error"]
    bu, au, bd, ad = inp.get("bidUp"), inp.get("askUp"), inp.get("bidDown"), inp.get("askDown")
    up_ask = au if fin(au) else 1 - bd if fin(bd) else None
    up_bid = bu if fin(bu) else 1 - ad if fin(ad) else None
    mid = (up_ask + up_bid) / 2 if fin(up_ask) and fin(up_bid) else up_ask if fin(up_ask) else up_bid
    if not fin(mid):
        return None, "waiting for a live Polymarket price"
    return stacked_p(f, mid), None


def entry(inp, last=None):
    """decide(inp) with position null and a $1,000 paper bank, as btcview.js mgAutoTick calls it: {side, stake, edgeLo, p}
    or {side: None, why}."""
    t = inp["t"]
    p, why = advisor_p(inp)
    if p is None:
        return {"side": None, "why": why}
    au, ad = inp.get("askUp"), inp.get("askDown")
    mg = margin(t)
    if t > (last or CFG["lastEntrySec"]):
        return {"side": None, "why": "past 4:00 into the window" if not last else "too close to the end", "p": p}
    best = None
    for side, ps, ask in (("Up", p, au), ("Down", 1 - p, ad)):
        z = size_bet(ps, ask, mg, sig5=inp.get("sig5"))
        if z["stake"] > 0 and (best is None or z["edgeLo"] > best[1]["edgeLo"]):
            best = (side, z)
    if not best:
        return {"side": None, "why": "no edge after the error margin", "p": p}
    return {"side": best[0], "stake": best[1]["stake"], "edgeLo": best[1]["edgeLo"], "p": p}


# ---------------- js/martingale.js mgNext() and js/recovery.js windowBook() ----------------
MG_FEE, MIN_STAKE, SURE_EDGE = 0.0695, 1.0, 0.05  # MG_FEE: the charged 0.0695 (was 0.06; the owner's improvement plan 2026-12-02: one fee everywhere)
SPIKE_CAP = 0.75  # the owner 2026-12-01 22:14Z ("1") and 22:15Z ("Up to 75"): the spike switch pays at most 75c (past 75c it skips) and never fires while BTC is chopping across the
# target (3+ crossings in the last 60 s, or 3+ this window). 2100z bought $58.12 Up at 93c and 2120z $59.99 Up at 99c, both with
# 5-8 crossings a minute: a missed switch's retry skipped the chop pause and the spike rule lifted the cap to 99c.
SPIKE_VEL, SPIKE_MIN_ASK, SPIKE_LOOK, SPIKE_MIN_MOVE = 0.025, 0.55, 0.5, 0.02  # the owner 22:15Z "make it faster": the rise is read over
# the last ~0.5 s (was 1 s; it must be 2c+ so a one-tick flicker is not a spike), and a spike skips the 5 s pause after our last order
# (one order a second still holds). The timing log (kind "75c") had switches 5.0-5.2 s after the 70c mark in 9 of 22 on 12-01: that pause.  # the owner 2026-12-01 18:45Z ("implement everything"): the spike switch. The
# favourite's ask rose 2.5c/s or more over the last ~1 s with BTC across the target toward it and the ask at 55c+: switch now at any price
# (no Hold, no wait, no 80c cap, limit 99c). Still respects the chop pause, one buy per switch and the max stake. Window-of-doom
# simulator, 500 windows: -$9.15 -> -$3.86 a window (the biggest single gain of his ideas); real spikes will slip more than the sim.
BE_TARGET = 0.01  # break-even first (mg_be_first): a switch is sized only to end the window at $0 if it wins
SAFE_ASK, SAFE_Z = 0.85, 1.0  # "once we see we are safe": our side at 85c+ with BTC 1 sd+ past the target toward it
REBAL_MIN, REBAL_TRIM, REBAL_EVERY, REBAL_MAX_N, REBAL_MAX_PX, REBAL_T1 = 1.0, 2.0, 5.0, 3, 0.95, 270.0  # the break-even bot (mg_rebal)
REBAL_BE_PX = 0.80  # a break-even top-up (not yet safe) pays at most 80c, like a switch; only the safe profit add may go to 95c (the owner 22:14Z: no break-even buys at 99c)
INST_PREV_K, INST_LAST5 = 3, 10
ONE_SWITCH_Z = 1.5  # paper only: a second switch in a window only with BTC 1.5 sd past the target toward the new side
LATE_WIDE_LO, LATE_WIDE_ASK, LATE_WIDE_HOLD, LATE_WIDE_SHARE = 0.70, 0.55, 30.0, 0.8  # mg_late_wide (OFF): replay Dec 1-2, 110 windows: 70-98c with this check -2.7c a bet vs 95-98c -4.8c, both negative
HI_SKIP = (0.70, 0.80)  # mg_skip_70s (OFF until switched on): the owner 2026-12-08 22:28Z "go ahead and turn that on" (Dec 7 review: 50 first bets at 70-79c won 66%, -$6.49; they need about 75%. One day of data, still watched)
MID_SKIP = (0.60, 0.70)  # mg_skip_mid: the advisor's first bet is skipped at 60-70c
LATE_CHOP_K = 28  # the late-favourite chop skip (mg_late_chop, OFF): replay 559 bets Nov 25-Dec 2, every level lost money (28+: -$2.15)
SPIKE_SELL_MOVE, SPIKE_SELL_LOOK, SPIKE_SELL_MIN_BID = 0.20, 3.0, 0.02  # the spike sell (mg_spike_sell): other side +20c in 3 s past the cap
ADV_LOG_MAX = 300_000_000  # advisor_ticks.jsonl rolls over at ~300 MB (one ~180-byte line a second)
OPEN_PCT, WOD_PCT, WOD_TRIP = 1.0, 0.25, 70  # the owner 2026-12-01 18:48Z: "when it's activated we can .25% and regular bets can be 1%" (mg_wod_size)
# The window-of-doom score (the weaknesses thread's simulator, its own weights): +25 BTC crossed the target 3+ times in the last 60 s,
# +25 both sides reached 75c this window, +20 a switch over 3x the first bet filled, +10 a side peaked at 95c+ then fell under 70c,
# +10 BTC within 0.3 sd of the target, +10 a crossing at 4:00 or later. 70+ = active for the rest of the window. It blocks nothing
# (the owner 18:47Z: "Didn't we say wod block sucked?"); it only sizes the window's first bet: 1% of the balance, 0.25% while active.
# INST_PREV_K / INST_LAST5, 62c opener (mg_inst62_prev): not after a window with 3+ crossings, nor 10+ crossings in the last 5.
PLOCK_TIERS = ((120.0, 100.0), (100.0, 80.0), (50.0, 20.0))  # and "And repeat" / "Basically 20 dollars" (20:46Z): above +$120 every
# +$20 step raises the floor $20 (peak +$140 -> +$120, +$160 -> +$140, ...); see plock_floor().  # (day peak reached, floor): the owner 2026-12-01 20:45Z "20 for 50 80 for 100
# 100 for 120 for the stops". The floor only rises with the day's best: peak +$50 -> stop at +$20, +$100 -> +$80, +$120 -> +$100.
PLOCK_EVERY = 10.0  # the owner 2026-12-01 20:22Z: "if we were on profit of 50 plus and reduce to 20
# dollars profit let's stop" (mg_plock): once today's realized real P&L has been +$50, falling back to +$20 stops new windows until
# midnight Chicago. A window that already has a bet is still managed to its end (switches, break-even bot), so nothing is left open.
REENTRY_T1 = 240.0  # the 75c re-entry after a chop sell only before 4:00 (the owner 2026-12-01 17:39Z: "Only before 4")
# the owner, 2026-11-24 23:23Z after the -$220 window ("go ahead"): one bet is at most 2x the starting bid, no 5x strong-edge boost,
# and no recovery bet on a side that costs more than 85c (there a win pays 15c a dollar or less, so recovery needs huge stakes).
# the owner, 2026-11-25 01:48Z "to much money": the 01:40Z window flipped Up/Down 6 times in 20 s around 50c ($143 in, +$5.01).
# A switch now needs the new favourite at 55c or more and 20 s since the window's last buy. The late favourite on a side
# that already wins the goal is held to the extra box (mg_extra, default $10: "like for rt now like 10").
SWITCH_STOP = 0.0  # 0 = off. the owner, 2026-11-25 05:13Z: "no there is switches in the last 30" (a 30 s stop was tried after 0505z)
RECOVER_MIN_ASK, RECOVER_GAP, COVERED_EXTRA = 0.55, 5.0, 10.0  # gap: setting mg_gap, default 5 s (was 8; research/btc5m_gap)
# "there has to be a variable to tell us how much it has been moving": MOVE = how far the Up odds ranged (high - low, in
# cents) over the last 20 s. It is still measured and shown, but it no longer stretches the wait (MOVE_MAX_X 1): on 549
# recorded windows (research/btc5m_gap, 2026-11-25) stretching the wait with the move never helped in a consistent way.
MOVE_WIN, MOVE_SCALE, MOVE_MAX_X = 20.0, 20.0, 1.0
# the owner, 2026-11-25: "we just need to find a formula or a statistic". The statistic is z, the advisor's own feature: how far
# BTC is from the target in standard deviations of the move still possible before the close. A recovery switch is allowed
# only when z >= RECOVER_MIN_Z on the side being bought (setting mg_recz; 0 = off). Near the target (|z| < 0.5) recovery
# bets lost 11c per dollar in the replay; with the gate the same windows went from -$248 to +$986 (0.5 s fills).
RECOVER_MIN_Z = 1.0


def window_z(inp):
    """z of BTC vs the target for this window (+ = Up ahead), or None without price, target or volatility."""
    f = strike_features(inp.get("t"), inp.get("price"), inp.get("strike"), inp.get("sig5"), inp.get("price60"), inp.get("minutes") or [], inp.get("closes30") or [])
    return f.get("z")


# the owner, 2026-11-25 02:07Z: "we go off ... if it moves to much accross the line ... until it actually has a direction". CHOP = how
# many times BTC crossed the target line in the last 60 s of this window (sampled every 0.25 s, as the loop runs). Once the
# window has a bet, Auto places nothing while CHOP >= mg_chop (default 3; 0 = off). research/btc5m_gap/chop_ins.py: same net,
# and windows losing $50+ went 2 -> 0 (0.5 s fills) and 5 -> 0 (1 s fills). Taking the profit instead of pausing did worse.
CHOP_WIN, CHOP_STEP, CHOP_MIN = 60.0, 0.25, 3
LATE_CHOP_SEC = 300.0  # the owner 2026-11-30 23:44Z "Deploy whole window": the chop pause binds the 75c switch all window (replay #504, 1195 windows: +$402 vs the old last-30-s rule, +$65 vs from-4:00). Before: from 4:00 the chop pause binds the 75c switch again (0505z -$186.07: $201 at 77-79c with 15 s left; the owner 2026-11-30 03:14Z "Sure": chop buys after 4:00 were 34 bets -$30, incl. 0205z $43.84 Up at 4:09)
OVER_WIN, OVER_AHEAD, OVER_MIN, OVER_CAP, OVER_EVERY = 2.0, 1.2, 0.01, 0.08, 2.0  # the owner, 2026-12-01 04:04-04:09Z ("fill up at 78
# with a little bit more and as it's going up reduce the position"; "like 75 to 80 real quick ... we hit it like it was going to fill
# at 80 and it might fill at 76"; "calculate by the rate ... by ticks"). The rate is the least-squares slope of the switch side's
# ask over the last 2 s of loop ticks (0.25 s); projected over the ~1.2 s an order takes, 1c+ means it is running: the switch is
# sized as if it fills at ask + 1c + that move (cap 8c) and buys those dollars at today's ask, so a cheaper fill leaves extra
# shares. They are sold back in thirds, every 2 s at most, while the window still nets the goal if that side wins.
# Replay #511 (1195 windows): -$48.69 vs +$7.40 for one buy alone (#508) and -$5.60 for a flat +20%; his call.
LOW_BAL, LOW_BAL_REARM = 300.0, 320.0  # the owner 2026-11-30 23:47Z ("Yeah bet"): one phone push when the balance drops under $300 (he keeps
# ~$500 there and tops up); it re-arms only once the balance is back at $320, so a balance hovering at $300 pings once
WIN_CHOP_K = 3  # the owner, 2026-12-01 04:37Z ("we sell when it's choppy we try to get rid of the position is not worth it"): once BTC
# has crossed the target 3 times in the WHOLE window (the slow saw, ~1 min apart, that the 60 s pause misses), sell the held side
# and place nothing more that window (button mg_chopsell_win). Replay #512 (1195 windows): -$128.82 vs not selling, $50+ losers
# 4 -> 1; his call.
CHOP_SELL_AFTER = 15.0  # s: no chop sell this soon after our last buy (2040z 2026-11-28: sold a 75c switch 3 s after it filled)
CHOP_LIFT_Z, CHOP_LIFT_ASK = 1.5, 0.60  # the owner, 2026-11-25 08:29Z ("yes"): the pause lifts when BTC has a direction


def chop_count(ticks, basis, strike, start, now, win=CHOP_WIN, step=CHOP_STEP):
    """Crossings of the target line in the last `win` s since the window opened. ticks = [(ms, Coinbase price)]."""
    import bisect
    if not ticks or not fin(strike) or strike <= 0:
        return 0
    ts = [x[0] for x in ticks]
    t, n, prev = max(start + step, now - win), 0, None
    while t <= now + 1e-9:
        i = bisect.bisect_right(ts, int(t * 1000)) - 1
        if i >= 0:
            d = ticks[i][1] + (basis or 0.0) - strike
            sg = 1 if d > 0 else -1 if d < 0 else 0
            if sg and prev and sg != prev:
                n += 1
            if sg:
                prev = sg
        t += step
    return n


def chop_of(s):
    v = s.get("mg_chop")
    return int(v) if fin(v) and 0 <= v <= 20 else CHOP_MIN


FAST_ASK, INST_ASK, INST_MAX = 0.70, 0.62, 0.65  # FAST_ASK 0.70: the owner 2026-12-01 20:22Z "instead of 75 let's do 70" (the instant switch and the re-entry after a chop sell). Was 0.75. # INST_MAX: the owner 03:26Z "it hit way to late at 78": only 62-65c, limit 66c  # the owner, 2026-11-25 02:33Z: instant switch at 75c (button, ON), instant first bet at 62c (button, OFF: lost in the replay)
FAST_Z_TOL = 0.1  # sd: BTC this close to the target counts as across it for the 75c switch (1600z, 2026-11-28)


# the owner, 2026-11-25 03:23Z: "if it goes beyond 55 other side and stays for 7 sec or wtv i put then bet the other side if it hasnt
# passes 75" (03:25Z: "dont test out what i said just deploy"). DWELL: a recovery switch waits until the new side's ask has stayed
# at 55c or more for mg_dwell seconds in a row (box "Hold s", default 7, 0 = off). At 75c the instant switch goes at once. The 1-sd
# rule still applies below 75c. (research/btc5m_gap/dwellpx.py: on top of the 1-sd rule it changed nothing in the replay.)
DWELL_SEC = 7.0


def dwell_of(s):
    v = s.get("mg_dwell")
    return float(v) if fin(v) and 0 <= v <= 60 else DWELL_SEC


def fav_of(inp):
    """(side, ask) of the side the market favours, or (None, None)."""
    au, ad = inp.get("askUp"), inp.get("askDown")
    if not (fin(au) and fin(ad)):
        return None, None
    return ("Up", au) if au >= ad else ("Down", ad)


def min_z_of(s):
    v = s.get("mg_recz")
    return float(v) if fin(v) and 0 <= v <= 5 else RECOVER_MIN_Z


def gap_of(s):
    v = s.get("mg_gap")
    return float(v) if fin(v) and 0 <= v <= 60 else RECOVER_GAP
CAP_PX = 0.80  # the owner, 2026-12-01 05:08Z ("3 and 4 wouldn't happen we trade at 75") and 07:38Z ("just do my ideas"): with
# mg_cap80 on, a recovery switch or re-entry only buys at 80c or less: no switch when the side is past 80c, and the order's
# limit (retries included) never goes over 80c, so a missed order never chases toward 99c.
MAX_RECOVERY_PX, SURE_ON, REAL_FEE, RECOVER_EXTRA = 0.99, False, 0.0695, 0.0  # extra: 0 (the owner, 2026-11-25 01:10Z: "no the 10 is the im sure bet")  # REAL_FEE: 0.0695, the median charged on 286 real fills Nov 30-Dec 2 (was 0.085, measured 2026-11-22)
# MAX_RECOVERY_PX 0.99: the 85c limit was removed (the owner, 2026-11-25 01:55Z: "elimante that"); Max stake and break-even still bind.


def r2(x):
    return math.floor(x * 100 + 0.5) / 100  # Math.round(x * 100) / 100


def net_per_dollar(px):
    if not (fin(px) and 0 < px < 1):
        return None
    return 1 / px - 1 - MG_FEE * (1 - px)


def fee_for(qty, px):
    return MG_FEE * qty * px * (1 - px)


def window_book(api_pos):
    if not api_pos:
        return {"realized": 0.0, "side": None, "qty": 0.0, "cost": 0.0, "buyFee": 0.0, "known": False}
    net = trade._num(api_pos.get("netPositionDecimal"))
    if net is None:
        net = trade._num(api_pos.get("netPosition")) or 0.0
    c = abs(trade._num(api_pos.get("cost")) or 0.0)
    realized = trade._num(api_pos.get("realized")) or 0.0
    qty = abs(net)
    side = ("Up" if net > 0 else "Down") if qty > 1e-9 else None
    avg = c / qty if side and qty > 0 else 0
    return {"realized": realized, "side": side, "qty": qty if side else 0.0, "cost": c if side else 0.0, "buyFee": fee_for(qty, avg) if side else 0.0, "known": True}


def group_of(book, n):
    """The window's martingale group from the exchange's book (mgAdopt): None when nothing was bought or sold yet."""
    held = book["side"] and book["qty"] > 1e-9
    if not held and abs(book["realized"] or 0) < 0.005:
        return None
    return {"legs": {book["side"]: book["qty"]} if held else {}, "usd": r2(book["cost"]) if held else 0.0,
            "fee": book["buyFee"] if held else 0.0, "sold": r2(book["realized"] or 0), "n": max(1, n)}


def if_wins(g, side):
    return (g["legs"].get(side) or 0) + (g.get("sold") or 0) - (g.get("usd") or 0) - (g.get("fee") or 0)


def at_risk(g):
    """What the window can still lose: its worst result if it settled now (the owner, 2026-11-25 01:57Z: "this window already has
    $185.84 of buys" while he held $32.25 of Up; buys that were sold or netted against the other side are not at risk)."""
    return max(0.0, -min(if_wins(g, "Up"), if_wins(g, "Down"))) if g else 0.0


def mg_next(s, px, side, g, sure=False):
    """s: {startBid, sureX, target, maxSteps, maxStake}. Same answers as mgNext for the open window."""
    n = net_per_dollar(px)
    if n is None or n <= 0:
        return {"stake": None, "why": "no price"}
    if g:
        now = if_wins(g, side)
        need = s["target"] - now
        held = (g["legs"].get(side) or 0) > 1e-9
        if need <= 0.005 or (held and now > 0.005):
            return {"stake": None, "covered": True, "why": f"this window already nets {'+' if now >= 0 else '-'}${abs(now):.2f} if {side} wins"}
        if (g.get("n") or 1) >= s["maxSteps"]:
            return {"stake": None, "why": f"{s['maxSteps']:.0f} bets is your max for one window"}
        room = math.floor((s["maxStake"] + if_wins(g, "Down" if side == "Up" else "Up")) * 100 + 1e-6) / 100  # worst result AFTER this bet (0450z); floored to the cent so rounding never passes the max
        if room < MIN_STAKE - 1e-9:
            return {"stake": None, "why": f"this window is at your ${s['maxStake']:.0f} max"}
        want = need / n
        stake = min(room, max(MIN_STAKE, math.ceil(want * 100) / 100))
        return {"stake": r2(stake), "want": r2(want), "step": (g.get("n") or 1) + 1, "topup": True, "ifWinNow": r2(now)}
    base = s["startBid"] if fin(s.get("startBid")) and s["startBid"] >= MIN_STAKE else 1.0
    x = s["sureX"] if sure and fin(s.get("sureX")) and s["sureX"] > 1 else 1
    return {"stake": r2(max(MIN_STAKE, min(base * x, s["maxStake"]))), "want": r2(base * x), "step": 1, "sure": x > 1}


def mg_auto_next(s, px, side, g, extra=0.0, maxpx=None):
    """Server Auto's sizing (the owner, 2026-11-25 01:00Z: "strating bid stays but ... if we swith out math needs to be right";
    "we still need to profit all the time and ... we cannot go all in"). px = the price the order may pay (ask + slippage).
    - First bet of a window: the starting bid, as he sets it (no boost).
    - A recovery bet is sized with the REAL fee (0.085 x q x p x (1-p)) so that if it wins the WHOLE window ends at least
      +goal: every buy, sell and fee before it counted. Never a partial bet that cannot get there.
    - It is skipped (not shrunk) when it would take the window past Max stake, when the side costs over 85c, or at max steps.
    (Replaces 2026-11-24's 2x-starting-bid cap, which shrank recovery bets below what the math needed.)"""
    if not g:
        return mg_next(s, px, side, None, False)
    net = 1 / px - 1 - REAL_FEE * (1 - px) if fin(px) and 0 < px < 1 else None
    if net is None or net <= 0:
        return {"stake": None, "why": "no price"}
    now = if_wins(g, side)
    need = s["target"] - now
    if need <= 0.005 or ((g["legs"].get(side) or 0) > 1e-9 and now > 0.005):
        return {"stake": None, "covered": True, "why": f"this window already nets {'+' if now >= 0 else '-'}${abs(now):.2f} if {side} wins"}
    mp = MAX_RECOVERY_PX if maxpx is None else maxpx
    if px > mp + 1e-9:
        return {"stake": None, "why": f"no recovery bet above {mp * 100:.0f}c (this side costs {px * 100:.0f}c)"}
    if (g.get("n") or 1) >= s["maxSteps"]:
        return {"stake": None, "why": f"{s['maxSteps']:.0f} bets is your max for one window"}
    want = max(MIN_STAKE, math.ceil(need / net * 100) / 100)
    # Max stake = what the window can lose AFTER this bet: the bet pays back on its own side, so only the other side's result
    # drops by the stake (the owner 04:56Z: 0450z skipped a $123.71 Up switch that would have left the worst case at -$108 < $150).
    other = "Down" if side == "Up" else "Up"
    room = math.floor((s["maxStake"] + if_wins(g, other)) / (1 + REAL_FEE * (1 - px)) * 100) / 100
    if fin(extra) and extra > 0 and want + extra <= room + 0.005:  # the owner, 2026-11-25: "the extra bet should be like 10 more bucks"
        want = r2(want + extra)
    if want > room + 0.005:
        # the owner, 2026-11-25 01:31Z: "for the profit goal thats my desire but i rather not lose money" ("yes"). When the goal-sized
        # bet does not fit under Max stake, fall back to the smallest bet that ends the window at break-even ($0) after fees.
        if now < -0.005:
            even = max(MIN_STAKE, math.ceil(-now / net * 100) / 100)
            if even <= room + 0.005:
                return {"stake": r2(even), "want": r2(want), "step": (g.get("n") or 1) + 1, "topup": True, "breakeven": True, "ifWinNow": r2(now)}
            # the owner, 2026-11-25 04:57Z (0450z: -$68.37 when Up won): when even break-even does not fit, buy what still fits
            # under Max stake: a partial switch that shrinks the loss if this side wins. Max stake stays the hard cap.
            if room >= MIN_STAKE - 1e-9:
                return {"stake": r2(room), "want": r2(want), "even": r2(even), "step": (g.get("n") or 1) + 1, "topup": True, "partial": True, "ifWinNow": r2(now)}
            return {"stake": None, "want": r2(want), "why": f"even break-even needs ${even:.2f}, only ${max(0, room):.2f} left under your ${s['maxStake']:.0f} max"}
        return {"stake": None, "want": r2(want), "why": f"recovery needs ${want:.2f}, only ${max(0, room):.2f} left under your ${s['maxStake']:.0f} max"}
    return {"stake": r2(want), "want": r2(want), "step": (g.get("n") or 1) + 1, "topup": True, "ifWinNow": r2(now)}


def plock_floor(peak):
    """The profit lock's floor for a day peak (PLOCK_TIERS, then +$20 steps above +$120), or None below +$50."""
    if not fin(peak):
        return None
    top = PLOCK_TIERS[0][0]
    if peak >= top - 1e-9:
        return math.floor((peak + 1e-9) / 20.0) * 20.0 - 20.0
    return next((f for pk, f in PLOCK_TIERS if peak >= pk - 1e-9), None)


FAST_LO, FAST_HI, FAST_CALM, FAST_CHOP = 0.65, 0.75, 1.0, 4.0  # the owner 2026-12-01 20:49Z: "we can calculate when to do the instant bet
# 65-75 depending by the last windows" ("All that's for the switching btw not initial bet"). mg_fast_adapt: the instant switch's price
# from the last 5 watched windows' target crossings: 1 or fewer a window -> 65c, 4 or more -> 75c, straight line between (to the cent).
# No history yet -> FAST_ASK (70c).


def fast_ask_for(hist):
    """The adaptive instant-switch price from [(start, crossings), ...] of the last windows, or None without history."""
    ns = [n for _, n in hist if fin(n)]
    if not ns:
        return None
    a = sum(ns) / len(ns)
    x = clamp((a - FAST_CALM) / (FAST_CHOP - FAST_CALM), 0.0, 1.0)
    return round(FAST_LO + x * (FAST_HI - FAST_LO), 2)


def mg_settings(st):
    """The shared boxes, with martingale.js's defaults and ranges where a box was never saved."""
    def num(k, lo, hi, d):
        v = st.get(k)
        return float(v) if fin(v) and lo <= v <= hi else d
    return {"startBid": num("mg_start", 1, 1000, 1.0), "sureX": num("mg_sure", 1, 10, 2.0), "target": num("mg_goal", 0.01, 100, 0.25),
            "maxSteps": round(num("mg_steps", 1, 30, 4.0)), "maxStake": num("mg_max", 1, 1000, 10.0)}


# ---------------- the late favourite (the owner, 2026-11-24, decision card: "Add the late-favourite rule") ----------------
# paper/poly5m_papertrade.py S2_tight, the paper trader's rule since 2026-11-19 (it starts at 2:00; ours at 1:00, the owner's ask): to 4:30 into the window, buy the
# side BTC is ahead on when its ask is 95-98c and the lead over the target is at least 15 bps (10 bps from 3:30; was 25/15), and the last
# 30 s have not moved back toward the target by more than 3 bps. One bet a window, the starting bid; 3 losing late windows in
# a day stop it until midnight Chicago. Our lead is Coinbase moved onto the app's target (the paper trader used Chainlink).
END_SEC = 295  # "Trade to end": the last entry, 5 s before the close, so the order can still fill
LATE = {"t0": 60,  # the owner, 2026-11-24 21:13Z: "after 1 min go to the favorable button" (the paper rule started at 2:00)
         "t1": 270, "lo": 0.95, "hi": 0.98, "early_bps": 15.0, "late_bps": 10.0,  # was 25/15; research/btc5m_late_bps (the owner, 2026-11-24)
         "late_from": 210, "against_bps": 3.0, "halt": 3}
# mg_late_any (the owner 2026-12-02 09:09Z: "by late favorite I mean after 4:00 and the odds don't matter as long as the system favors it"):
# from 4:00 the favourite bet buys the side Auto holds (09:18Z "the whole system not the advisor"), at any ask up to 98c; no lead,
# 30 s or price-band gates. Replay Nov 30-Dec 2 (fee 0.0695): -$28.46 on 76 bets vs the current rule's +$1.82, so it ships OFF.
ANY_T0, ANY_HI = 240, 0.98


def any_fav(inp, slug, t0=ANY_T0):
    """(side, ask, why) for the whole system's side from t0 (mg_late_any: 4:00; s2_any: any time), or (None, None, why).
    the owner 2026-12-02 09:18Z: "the whole system not the advisor": the side martingale Auto holds the most shares of in this
    window. No Auto position = no bet."""
    if not fin(inp.get("t")) or inp["t"] < t0:
        return None, None, f"starts at {t0 // 60:.0f}:{t0 % 60:02.0f}"
    legs = journal.window_real(slug, only="martingale")["legs"]
    up, dn = legs.get("Up") or 0.0, legs.get("Down") or 0.0
    if max(up, dn) <= 0.01 or abs(up - dn) <= 0.01:
        return None, None, "Auto holds no side in this window"
    side = "Up" if up > dn else "Down"
    a = inp.get("askUp") if side == "Up" else inp.get("askDown")
    if not fin(a):
        return None, None, f"{side}: no live ask"
    if a > ANY_HI + 1e-9:
        return None, None, f"{side} ask {a * 100:.0f}c, over {ANY_HI * 100:.0f}c"
    return side, a, f"Auto holds {side}, at {a * 100:.0f}c"


def late_check(t, lead, back30, ask_up, ask_down, t1=None, lo=None):
    """-> (side or None, why). lead and back30 in bps of the target / of the price 30 s ago. why says which gate held it."""
    if not fin(t) or not LATE["t0"] <= t <= (t1 or LATE["t1"]):
        return None, "outside its time"
    if not fin(lead) or lead == 0:
        return None, "no price vs target yet"
    side = "Up" if lead > 0 else "Down"
    need = LATE["early_bps"] if t < LATE["late_from"] else LATE["late_bps"]
    if abs(lead) < need:
        return None, f"{side} ahead {abs(lead):.0f} bps, needs {need:.0f}"
    if not fin(back30):
        return None, "no price 30 s ago"
    if (back30 if side == "Up" else -back30) < -LATE["against_bps"]:
        return None, f"{side} lost {abs(back30):.0f} bps in the last 30 s"
    a = ask_up if side == "Up" else ask_down
    if not fin(a):
        return None, f"{side}: no live ask"
    lo = LATE["lo"] if lo is None else lo
    if not lo - 1e-9 <= a <= LATE["hi"] + 1e-9:
        return None, f"{side} ask {a * 100:.0f}c, needs {lo * 100:.0f}-98c"
    return side, f"{side} ahead {abs(lead):.0f} bps at {a * 100:.0f}c"


def late_signal(t, lead, back30, ask_up, ask_down):
    """-> 'Up' / 'Down' / None."""
    return late_check(t, lead, back30, ask_up, ask_down)[0]


# ---------------- js/window_model.js helpers ----------------
def sigma5m_bps(closes):
    r = [math.log(closes[i] / closes[i - 1]) for i in range(1, len(closes)) if closes[i - 1] > 0 and closes[i] > 0]
    if len(r) < 30:
        return None
    m = sum(r) / len(r)
    return math.sqrt(sum((x - m) ** 2 for x in r) / len(r)) * math.sqrt(5) * 1e4


def closes_before(rows, before_sec, n):
    return [float(r[4]) for r in sorted((r for r in rows if r[0] < before_sec), key=lambda r: r[0])[-n:]]


def twap(ticks, start_ms, now_ms):
    area = span = 0.0
    prev = None
    for ts, px in ticks:
        if ts < start_ms:
            prev = (ts, px)
            continue
        if ts > now_ms:
            break
        if prev:
            a = max(prev[0], start_ms)
            area += prev[1] * (ts - a)
            span += ts - a
        prev = (ts, px)
    if prev and prev[0] <= now_ms:
        a = max(prev[0], start_ms)
        area += prev[1] * (now_ms - a)
        span += now_ms - a
    return area / span if span > 0 else prev[1] if prev else None


def app_basis(ticks, start_ms, target):
    if not (fin(target) and target > 0) or not ticks:
        return None
    a = start_ms - 60000
    if ticks[0][0] > a + 3000 or ticks[-1][0] < start_ms - 3000:
        return None
    avg = twap(ticks, a, start_ms)
    if not (avg and avg > 0):
        return None
    g = target - avg
    return g if abs(g) <= 100 else None


# the owner, 2026-11-25 09:36Z ("Polymarket US settles using a 60-second average ... rethink what the system is actually predicting").
# research/btc5m_gap/settle_avg.py on 267 real US results: settle = mean of Coinbase over the last 60 s (median error $1.7-2.1;
# the last tick is off by $12-14). In the last 20 s, calling the winner from the projected average was right 98-99% of the time
# against 92-94% for the live price, and right in 39 of 45 windows where the two disagreed. So from 4:00 every decision (z,
# the switch, the late rule) uses the PROJECTED SETTLEMENT: the seconds already in the averaging window at their recorded
# prices, the rest at the price now.
AVG_FROM, AVG_LEN = 240, 60


def settle_projection(ticks, start, now, price, basis=0.0):
    import bisect
    ts = [x[0] for x in ticks]
    k0, done, s = start + SEC - AVG_LEN, 0, 0.0
    k = k0 + 1
    while k <= now and k <= start + SEC:
        i = bisect.bisect_right(ts, int(k * 1000)) - 1
        if i < 0:
            return price
        s += ticks[i][1] + basis; done += 1; k += 1
    return (s + price * (AVG_LEN - done)) / AVG_LEN


def price_at(ticks, ts):
    ans = None
    for t, p in ticks:
        if t <= ts:
            ans = (t, p)
        else:
            break
    return ans


def slug_for(start):
    return "cpc-btc-updown-5m-" + time.strftime("%Y-%m-%d-%H%Mz", time.gmtime(start)).lower()


# ---------------- the loop ----------------
def _get(url, timeout=5):
    req = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": "desk-polychart/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


def dec_cap(s, ask, limit, tick=0.01):
    """The first bet's limit never sits above the ask the decision saw plus the slip (switch mg_deccap, default ON; loss
    review 2026-12-09: the limit came from the fresh quote, so when the price ROSE after the decision Auto still bought, at a
    price nobody computed an edge for. Real 2345z Dec 8: decided Down at 48c, limit 80c, filled at 80c; 12 of 59 Auto orders
    that day had a limit 6c+ above the decision). The mirror of trade.fell, which refuses when the price fell 8c+."""
    if s.get("mg_deccap") is False or not fin(ask) or not fin(limit):
        return limit
    return min(limit, trade.floor_to(min(0.99, ask + (s.get("slip") if fin(s.get("slip")) else 3.0) / 100) + 1e-9, tick))


def own_net(mine, side):
    """Auto's own shares of side in a window, netted the way the exchange nets them: its side legs minus its other-side
    legs, from its own logged fills (journal.window_real, which leaves S2 out). Auto's sells never go past this."""
    legs = mine.get("legs") or {}
    return round(max(0.0, (legs.get(side) or 0) - (legs.get("Down" if side == "Up" else "Up") or 0)), 4)


class Auto:
    def __init__(self, relay=None, clock=time.time, cb=None):
        self.relay, self.clock = relay, clock
        self.cb = cb  # cbstream.Feed: every Coinbase trade (~0.1 s); None = the REST ticker once a loop (the fallback)
        self.top_cache = (None, 0.0, (None, None))  # the REST book is read at most once a second (the loop runs 4x a second)
        self.ticks = []  # (ms, Coinbase price), the last ~3 minutes
        self.candles, self.candles_at = [], 0
        self.meta = {}  # slug -> (target, fetched_at)
        self.basis = {}  # window start -> basis
        self.bets = {}  # slug -> martingale buys this window (seeded from the journal after a restart)
        self.next_at = 0
        self.status = {"on": False, "why": "starting", "at": None, "last": None}
        self.lock = threading.Lock()
        self.notify = None  # (title, body) -> pushes to the owner's phone (serve.py: the alerts ntfy topic); None = no push
        self.late_done = set()  # slugs where the late-favourite bet was made
        self.above = {}  # (slug, side) -> when that side's ask rose to 55c or more and has stayed there (mg_dwell)
        self.odds = []  # (seconds, Up mid) over the last MOVE_WIN seconds: how much the market is moving
        import autotune
        self.tuner = autotune.Tuner(__import__(__name__))  # Wait s / Hold s re-picked every 5 windows (the owner, 2026-11-28)

    def move(self, now):
        """Cents the Up odds ranged over the last MOVE_WIN seconds (0 = calm or no data)."""
        xs = [m for t, m in self.odds if now - t <= MOVE_WIN]
        return (max(xs) - min(xs)) * 100 if len(xs) > 1 else 0.0

    def rate(self, side, now, win=OVER_WIN):
        """the owner 04:09Z ("calculate by the rate ... by ticks"): $/s the side's ask is moving, the least-squares slope over the last
        `win` seconds of loop ticks (self.asks, one per 0.25 s step). 0 with fewer than 3 ticks."""
        pts = [(t, au if side == "Up" else ad) for t, au, ad in getattr(self, "asks", []) if now - t <= win + 1e-9 and fin(au if side == "Up" else ad)]
        if len(pts) < 3:
            return 0.0
        mt = sum(a for a, _ in pts) / len(pts); ma = sum(b for _, b in pts) / len(pts)
        den = sum((a - mt) ** 2 for a, _ in pts)
        return sum((a - mt) * (b - ma) for a, b in pts) / den if den else 0.0

    def wait(self, s, now):
        """Seconds between Auto bets in one window: the mg_gap base (x the move stretch, off since MOVE_MAX_X = 1)."""
        return gap_of(s) * min(MOVE_MAX_X, 1 + self.move(now) / MOVE_SCALE)

    def say(self, why, **kw):
        with self.lock:
            self.status = {**self.status, "why": why, "at": round(self.clock(), 1), **kw}

    def note_late(self, why):
        """The favourite rule's own reason, kept beside the advisor's (status 'late'): None = carry on with the advisor entry."""
        with self.lock:
            self.status = {**self.status, "late": why}
        return None

    def feed(self):
        now = self.clock()
        snap = self.cb.snapshot(now_ms=int(now * 1000)) if self.cb else None
        if snap:  # the owner, 2026-11-21: "faster and more precise": every trade, not one price a second
            self.ticks = snap
            self.src = "stream"
        else:
            self.src = "rest"
            self._feed_rest(now)
        self._candles(now)

    def _feed_rest(self, now):
        if now - getattr(self, "rest_at", 0) < 1.0:  # the fallback keeps its old pace: one ticker call a second
            return
        self.rest_at = now
        try:
            j = _get(f"{COINBASE}/products/BTC-USD/ticker", timeout=3)
            px = float(j.get("price"))
            if px > 0:
                self.ticks.append((int(now * 1000), px))
        except Exception:
            pass
        cut = int(now * 1000) - 200000
        while self.ticks and self.ticks[0][0] < cut:
            self.ticks.pop(0)

    def _candles(self, now):
        if now - self.candles_at > 20:
            try:
                rows = _get(f"{COINBASE}/products/BTC-USD/candles?granularity=60")
                if isinstance(rows, list) and rows:
                    self.candles, self.candles_at = rows, now
            except Exception:
                pass

    def target(self, slug):
        hit = self.meta.get(slug)
        if hit and hit[0]:
            return hit[0]
        if hit and self.clock() - hit[1] < 3:
            return None
        v = None
        try:
            m = (_get(f"{trade.GATEWAY}/v1/market/slug/{urllib.parse.quote(slug)}") or {}).get("market") or {}
            a = m.get("assetPriceTerms") or {}
            v = trade._num((a.get("priceToBeat") or {}).get("value") if isinstance(a.get("priceToBeat"), dict) else a.get("priceToBeat"))
        except Exception:
            pass
        self.meta = {k: x for k, x in self.meta.items() if k == slug or self.clock() - x[1] < 900}
        self.meta[slug] = (v, self.clock())
        return v

    def top(self, slug):
        v = self.relay.get(slug) if self.relay else None
        if v and (fin(v.get("bid")) or fin(v.get("ask"))):
            return v.get("bid"), v.get("ask")
        s0, t0, val = self.top_cache
        if s0 == slug and self.clock() - t0 < 1.0:
            return val
        val = trade.fetch_top(slug)
        self.top_cache = (slug, self.clock(), val)
        return val

    def quote(self, slug, side, usd):
        """trade.quote for an Auto buy, on the fast path (the owner, 2026-11-28: "we are way to slow"): the markets socket's live
        bid/ask is the second feed (no /market/slug read) and the position read is skipped (a buy does not need it), so the
        only Polymarket read between the decision and the order is the book."""
        req = {"slug": slug, "side": side, "action": "BUY", "usd": usd, "market": True, "fast": True}
        v = self.relay.get(slug) if self.relay else None
        if v and fin(v.get("bid")) and fin(v.get("ask")):
            req["top"] = [v["bid"], v["ask"]]
        self.t_quote = self.clock()
        return trade.quote(req)

    def lat(self, slug):
        """Where the time went before the order (ms), logged with it by trade.place: the age of the newest Coinbase trade
        and of the socket's bid/ask when the decision started, the decision itself, and the quote (the book read)."""
        now = self.clock()
        t0 = getattr(self, "t_step", now)
        tq = getattr(self, "t_quote", now)
        out = {"decide": round((tq - t0) * 1000), "quote": round((now - tq) * 1000)}
        last = self.ticks[-1] if self.ticks else None
        if last:
            out["tick_age"] = round(t0 * 1000 - last[0])
        v = self.relay.get(slug) if self.relay else None
        if v and fin(v.get("recv_ms")):
            out["book_age"] = round(t0 * 1000 - v["recv_ms"])
        return out

    def n_bets(self, slug):
        if slug not in self.bets:
            self.bets = {k: v for k, v in self.bets.items() if k > slug_for(int(self.clock()) - 3600)}
            self.bets[slug] = sum(1 for e in journal._events() if e.get("ev") == "fill" and e.get("book") == journal.BOOK and e.get("slug") == slug
                                  and e.get("strategy") == "martingale" and e.get("action") == "BUY")
        return self.bets[slug]

    def inputs(self, start, now):
        slug = slug_for(start)
        tgt = self.target(slug)
        if start not in self.basis and now >= start + 1 and tgt:
            b = app_basis(self.ticks, start * 1000, tgt)
            self.basis = {k: v for k, v in self.basis.items() if k >= start - 900}
            self.basis[start] = b if b is not None else 0.0
        b = self.basis.get(start, 0.0)
        last = self.ticks[-1] if self.ticks else None
        price = last[1] + b if last and now * 1000 - last[0] < 5000 else None
        spot = price
        if price is not None and now - start > AVG_FROM:
            price = settle_projection(self.ticks, start, now, price, b)
        p60 = price_at(self.ticks, now * 1000 - 60000)
        cur_min = math.floor(now / 60) * 60
        rows = self.candles
        minutes = [{"low": float(r[1]) + b, "high": float(r[2]) + b, "close": float(r[4]) + b}
                   for r in sorted(rows, key=lambda r: r[0]) if r[0] >= start and r[0] + 60 <= now]
        live = minutes
        if cur_min >= start:  # the minute in progress, from the ticks (the advisor's tick-by-tick read, mg_adv_tick)
            cur = [x[1] + b for x in self.ticks if cur_min * 1000 <= x[0] <= now * 1000]
            if cur:
                live = minutes + [{"low": min(cur), "high": max(cur), "close": cur[-1]}]
        bid, ask = self.top(slug)
        return slug, {"t": now - start, "price": price, "spot": spot, "strike": tgt, "sig5": sigma5m_bps(closes_before(rows, cur_min, 61)),
                      "price60": p60[1] + b if p60 and now * 1000 - p60[0] < 70000 else None, "minutes": minutes, "minutes_live": live,
                      "closes30": [x + b for x in closes_before(rows, cur_min, 31)],
                      "askUp": ask, "bidUp": bid, "askDown": 1 - bid if fin(bid) else None, "bidDown": 1 - ask if fin(ask) else None}

    def rescale(self, s, now):
        """Size by balance (button mg_pct; the owner, 2026-11-25 09:47Z: "how can we make this based on how much total money we
        have"). Once per window, before its first decision: Starting bid, Profit goal, Max stake and Extra bet become their
        percent of the account's current balance and are saved as the dollar boxes, so the page, the taps and the server's
        Max-stake check all use the same numbers. A box with no percent keeps its dollars. Returns the settings to use."""
        if s.get("mg_pct") is not True:
            return s
        start = int(now // SEC * SEC)
        if getattr(self, "scaled_for", None) == start:
            return s
        self.scaled_for = start
        try:
            code, body = account.read("balance")
            b = (json.loads(body).get("balances") or [{}])[0] if code == 200 else {}
            bal = float(b.get("currentBalance"))
        except Exception:
            with self.lock:
                self.status = {**self.status, "scaled": "size by balance: could not read the balance, kept the dollar boxes"}
            return s
        new, lim = {}, {"mg_start": (1.0, 1000.0), "mg_goal": (0.01, 100.0), "mg_max": (1.0, 1000.0), "mg_cover_extra": (0.0, 1000.0)}
        for pk, k in (("mg_start_pct", "mg_start"), ("mg_goal_pct", "mg_goal"), ("mg_max_pct", "mg_max"), ("mg_xbet_pct", "mg_cover_extra")):
            p = s.get(pk)
            if fin(p) and bal > 0:
                lo, hi = lim[k]
                new[k] = r2(min(hi, max(lo, bal * p / 100)))
        if new and any(s.get(k) != v for k, v in new.items()):
            s = trade.save_settings(new)
        with self.lock:
            self.status = {**self.status, "scaled": f"balance ${bal:.2f}: " + ", ".join(
                f"{n} ${v:.2f}" for n, v in (("start", new.get("mg_start")), ("goal", new.get("mg_goal")), ("max", new.get("mg_max")), ("extra", new.get("mg_cover_extra"))) if v is not None)}
        return s

    def watch_balance(self, now):
        """Once a window: read the balance and push ONE alert when it crosses under LOW_BAL (again only after it has been
        back at LOW_BAL_REARM). The armed/sent state is kept in <cache>/low_balance.json so a restart does not ping again."""
        start = int(now // SEC * SEC)
        if getattr(self, "bal_for", None) == start:
            return
        self.bal_for = start
        try:
            code, body = account.read("balance")
            bal = float(((json.loads(body).get("balances") or [{}])[0] if code == 200 else {}).get("currentBalance"))
        except Exception:
            return
        path = os.path.join(os.path.dirname(journal.FILE), "low_balance.json") if journal.FILE else None
        try:
            if path:
                with open(path) as f:
                    sent = bool(json.load(f).get("sent"))
            else:
                sent = bool(getattr(self, "low_sent", False))
        except (OSError, ValueError):
            sent = False
        new = sent
        if bal < LOW_BAL and not sent:
            new = True
            msg = f"Polymarket balance is ${bal:.2f}, under ${LOW_BAL:.0f}. Top it up so Auto keeps its sizes."
            r = "no push set up"
            if self.notify:
                try:
                    r = self.notify("Low balance", msg)
                except Exception as e:
                    r = f"failed: {type(e).__name__}"
            self.say(f"low balance ${bal:.2f}: phone alert {r}")
        elif bal >= LOW_BAL_REARM and sent:
            new = False
        self.low_sent = new
        if path and new != sent:
            try:
                with open(path, "w") as f:
                    json.dump({"sent": new, "bal": round(bal, 2), "at": round(now)}, f)
            except OSError:
                pass
        with self.lock:
            self.status = {**self.status, "balance": round(bal, 2), "low_balance": bal < LOW_BAL}

    def step(self):
        """One decision. Returns what it did, for the log and the page."""
        now = self.clock()
        self.t_step = now
        s = trade.settings()
        paper = s.get("mg_paper") is True  # PAPER (the owner 2026-12-02 11:44Z): every rule runs, fills are simulated (trade.paper_place)
        on = bool(s.get("mg_auto") and (paper or s.get("live") and account.configured()))  # daily_loss 0 = no lock (the owner, 2026-11-25 "take away the lock")
        with self.lock:
            self.status["on"] = on
            self.status["paper"] = paper
        if account.SHADOW or (s.get("live") and account.configured()):  # the shadow copy watches its paper bankroll
            self.watch_balance(now)
        if not on:
            why = "the Auto switch is off" if not s.get("mg_auto") else "trading is OFF" if not s.get("live") else "no key saved"
            return self.say(why)
        if not paper:
            import orderstate
            blk = orderstate.blocking()
            if blk:  # an earlier real order's status is unknown: no buys until it is reconciled (orderstate.py)
                with self.lock:
                    self.status = {**self.status, "order_unknown": [{k: b.get(k) for k in ("slug", "side", "action", "qty", "limit", "state", "why")} for b in blk]}
                return self.say(f"suspended: an earlier order's status is unknown ({blk[0].get('why') or blk[0]['state']}); reconciling")
            if self.status.get("order_unknown"):
                with self.lock:
                    self.status = {k: v for k, v in self.status.items() if k != "order_unknown"}
        s = self.rescale(s, now)
        self.feed()  # prices are fetched only while Auto is on: an idle server (and the test suite) calls nobody
        start = int(now // SEC * SEC)
        if not paper:  # the live server only (trade.WARM, set by serve.py)
            trade.warm_meta((slug_for(start), slug_for(start + SEC)))  # first order of a window: tick/min size already known
        toend = s.get("mg_toend") is not False  # the owner, 2026-11-24 22:30Z: "i need the auto to keep trading until the end"
        end_adv, end_late = (END_SEC, END_SEC) if toend else (CFG["lastEntrySec"], LATE["t1"])
        if now - start > max(end_adv, end_late):
            return self.say("no entries in the last 5 s; waiting for the next window" if toend else "no entries after 4:30; waiting for the next window")
        slug0, inp0 = self.inputs(start, now)
        self.adv_tick(s, slug0, inp0, now)
        try:  # autotune.py: record this window for the every-5-windows Wait/Hold pick; never stops a decision
            self.tuner.record(self, start, now, inp0)
            self.tuner.maybe_tune(s, start, trade.save_settings)
        except Exception as e:
            self.tuner.status = f"auto-tune recorder error ({type(e).__name__}: {e})"
        if self.tuner.status:
            with self.lock:
                self.status = {**self.status, "tune": self.tuner.status}
        if now < self.next_at:
            # the spike lane (the owner 22:15Z "make it faster"): a spike on the favourite does not wait out the 5 s after an order
            if s.get("mg_spike") is False or self.next_at - now < 0.01:
                return None
            slug, inp = self.inputs(start, now)
            inp["adv_tick"] = s.get("mg_adv_tick") is not False
            wr0 = journal.window_real(slug)
            fs, fa = fav_of(inp)
            if not (wr0["n"] and fs and now - (wr0.get("last_at") or 0) >= 1.1 and self.spike(s, fs, fa, inp, now)):
                return None
            self.next_at = now
        slug, inp = self.inputs(start, now)
        inp["adv_tick"] = s.get("mg_adv_tick") is not False
        if fin(inp.get("askUp")) and fin(inp.get("bidUp")):
            self.odds = [x for x in self.odds if now - x[0] <= MOVE_WIN] + [(now, (inp["askUp"] + inp["bidUp"]) / 2)]
            self.asks = [x for x in getattr(self, "asks", []) if now - x[0] <= max(OVER_WIN, SPIKE_SELL_LOOK) + 0.5] + [(now, inp["askUp"], inp.get("askDown"))]
            ll = getattr(self, "lead_log", None)
            if ll is None or ll.get("slug") != slug:
                ll = self.lead_log = {"slug": slug, "pts": []}
            if not ll["pts"] or now - ll["pts"][-1][0] >= 0.5:  # (time, leading side, its ask) twice a second, for led()
                au, ad = inp["askUp"], inp.get("askDown")
                ll["pts"].append((now, "Up" if not fin(ad) or au >= ad else "Down", max(au, ad) if fin(ad) else au))
            self.above = {k: v for k, v in self.above.items() if k[0] == slug}
            for sd, ak in (("Up", inp["askUp"]), ("Down", inp.get("askDown"))):
                if fin(ak) and ak >= RECOVER_MIN_ASK - 1e-9:
                    self.above.setdefault((slug, sd), now)
                else:
                    self.above.pop((slug, sd), None)
        cmin = chop_of(s)
        chop = chop_count(self.ticks, self.basis.get(start, 0.0), inp.get("strike"), start, now) if cmin else 0
        wr = journal.window_real(slug)  # the owner, 2026-11-25 02:33Z: the page read the netted exchange book ("No position") and said +$5.78 if Up; the truth was -$70.80
        with self.lock:
            self.status = {**self.status, "move": round(self.move(now), 1), "wait": round(self.wait(s, now), 1), "chop": chop,
                           "window": {"slug": slug, "legs": wr["legs"], "usd": wr["usd"], "fee": wr["fee"], "sold": wr["sold"], "n": wr["n"]}}
        wc = self.win_cross(slug, start, inp)
        stopped, ppnl, ppeak = self.profit_lock(s, now)
        if stopped and not wr["n"]:
            return self.say(f"profit lock: today peaked at +${ppeak:.2f} and fell to +${ppnl:.2f}: no new windows until midnight Chicago")
        s = self.open_size(s, self.wod(s, slug, start, inp, now))
        if s.get("mg_chopsell_win") is not False and wc >= WIN_CHOP_K and wr["n"] and slug not in getattr(self, "chop_sold", set()):
            sold = self.chop_sell(s, slug, inp, now, why=f"BTC crossed the target {wc} times this window")
            if sold is not None:
                return sold
        self.log_75(s, slug, start, now, inp, wr, chop, cmin)
        osold = self.over_sell(s, slug, inp, now)
        if osold is not None:
            return osold
        if cmin and chop >= cmin and self.trending(inp):
            chop = 0  # the owner 08:29Z "yes": BTC 1.5 sd past the target with the market agreeing is a direction, not chop
        late_chop = now - start > SEC - LATE_CHOP_SEC  # the owner 09:05Z: "we should just avoid the betting" in a choppy finish
        if cmin and chop >= cmin and not late_chop and s.get("mg_fast75") is not False and self.fast_ok(s, inp):
            # the owner, 2026-11-25 09:02Z ("Couldn't we do an exemption with the 75 cents"): 0900z the pause held from 0:11 to 0:38
            # while Down ran 67c -> 92c. The 75c instant switch (BTC across the target) skips the chop pause again.
            # (0505z -$186.07 was this same path at the buzzer; his call.)
            chop = 0
        if cmin and chop >= cmin and self.reentry_ok(s, slug, inp):
            chop = 0  # the owner 2026-12-01 04:40Z: after a chop sell, the one 75c entry on the winning side skips the pause
        if cmin and chop >= cmin and journal.window_real(slug)["n"] and not getattr(self, "retry", {}).get(slug):
            # 0505z 05:09:45 (-$186.07): the 75c switch skipped this pause and bought $201 of Up at 77-79c with 15 s left and
            # BTC crossing the target 9 times in 60 s. The pause now binds the 75c switch too.
            # (a switch that barely filled is finished first: 0500z 05:04:07-05:04:22 its retry waited out a chop pause)
            sold = self.chop_sell(s, slug, inp, now)
            if sold is not None:
                return sold
            self.say(f"paused: BTC crossed the target {chop} times in {CHOP_WIN:.0f} s, waiting for a direction")
            self.log_reason(slug, inp, now, "why")
            return None
        late = self.late(s, slug, inp, now, end_late)
        if late is not None:
            return late
        rec = self.recover(s, slug, inp, now)
        self.log_reason(slug, inp, now)
        if rec is not None:
            return rec
        rb = self.rebalance(s, slug, inp, now)
        if rb is not None:
            return rb
        ins = self.instant(s, slug, inp, now, cmin and chop >= cmin)
        if ins is not None:
            return ins
        if now - start > end_adv:
            return self.say(f"advisor entries end at {int(end_adv) // 60}:{int(end_adv) % 60:02d}; the late-favourite rule watches until {int(end_late) // 60}:{int(end_late) % 60:02d}")
        if journal.window_real(slug)["n"]:
            # the owner, 2026-11-25 08:53Z ("Seconds aren't working"): 0840z the edge entry bought Down at 72c after 0 s of the Hold
            # ($34.34), then the recovery bought Up back. Once a window has a bet, every switch goes through recovery and its Hold.
            return self.say("waiting: the window has a bet; switches go through the Hold")
        d = entry(inp, end_adv if toend else None)
        if not d["side"]:
            return self.say(f"waiting: {d['why']}", p=d.get("p"))
        side = d["side"]
        ask = inp["askUp"] if side == "Up" else inp["askDown"]
        if not fin(ask):
            return self.say("waiting: no live ask")
        if s.get("mg_skip_mid") is not False and MID_SKIP[0] - 1e-9 <= ask < MID_SKIP[1] - 1e-9:
            # the owner 2026-12-02 08:13Z "Go ahead" (review: first bets at 60-70c lost $10.60 Nov 30-Dec 2, the fee is highest there)
            return self.say(f"waiting: no first bet at {ask * 100:.0f}c (skip {MID_SKIP[0] * 100:.0f}-{MID_SKIP[1] * 100:.0f}c)", p=d.get("p"))
        if s.get("mg_skip_70s") is True and HI_SKIP[0] - 1e-9 <= ask < HI_SKIP[1] - 1e-9:
            return self.say(f"waiting: no first bet at {ask * 100:.0f}c (skip {HI_SKIP[0] * 100:.0f}-{HI_SKIP[1] * 100 - 1:.0f}c)", p=d.get("p"))
        if journal.BOOK == "paper":  # paper: the paper book's own fills are the window (below); the exchange holds none of it
            api_pos = None
        else:
            code, body = account.read("positions")
            if code != 200:
                return self.say(f"could not read positions ({code})")
            api_pos = (json.loads(body).get("positions") or {}).get(slug)
        book = window_book(api_pos)
        g = group_of(book, self.n_bets(slug))
        if g and not journal.window_real(slug)["n"] and journal.window_real(slug, only="s2")["n"]:
            g = None  # the exchange nets S2 real's separate $2 bet into this book: with no martingale fill yet, the window is fresh
        if s.get("mg_own") is True and journal.BOOK != "paper":
            g = None  # mg_own: the exchange's book also holds the owner's own shares; only Auto's logged fills are Auto's window
        mine = journal.window_real(slug)  # our own fills, logged the moment they filled: the exchange's book can lag seconds
        if mine["n"] and now - (mine.get("last_at") or 0) < self.wait(s, now):
            return self.say(f"waiting: {self.wait(s, now):.0f} s between bets (odds moved {self.move(now):.0f}c in {MOVE_WIN:.0f} s)", p=d.get("p"))
        if mine["usd"] > ((g or {}).get("usd") or 0) + 0.5:
            g = {"legs": mine["legs"], "usd": mine["usd"], "fee": mine["fee"], "sold": mine["sold"], "n": max(1, self.n_bets(slug), mine["n"])}
        st = mg_settings(s)
        smax = s.get("max_usd")
        st["maxStake"] = min(st["maxStake"], smax) if fin(smax) and smax > 0 else st["maxStake"]
        st["maxStake"] = self.day_cap(s, slug, st["maxStake"], now)
        px = min(0.99, ask + (s.get("slip") if fin(s.get("slip")) else 3.0) / 100)
        nx = mg_auto_next(st, px, side, g, RECOVER_EXTRA)  # no extra: a saved mg_extra is ignored (the owner: "the 10 is the im sure bet")
        if not fin(nx.get("stake")):
            return self.say(f"{side}: {nx['why']}", p=d.get("p"))
        self.next_at = now + 5
        q = self.quote(slug, side, nx["stake"])
        plan = q.get("plan") or {}
        if not q.get("live") or not (plan.get("qty") or 0) > 0:
            return self.say(f"no order: {plan.get('why_none') or 'nothing to buy at the price'}")
        ps = d["p"] if side == "Up" else 1 - d["p"]
        lim = dec_cap(s, ask, plan["limit"], q.get("tick") or 0.01)
        if fin(plan.get("best")) and plan["best"] > lim + 1e-9:
            self.say(f"{side} rose from {ask * 100:.0f}c to {plan['best'] * 100:.0f}c since the decision: limit kept at {lim * 100:.0f}c")
        r = trade.place({"rule": "edge", "dec_ask": ask, "slug": slug, "side": side, "action": "BUY", "qty": plan["qty"], "limit": lim,
                         "nonce": f"srv-{os.urandom(6).hex()}", "strategy": "martingale", "auto": True, "server": True, "model_p": ps, "price": plan.get("best"), "lat": self.lat(slug)})
        last = {"slug": slug, "side": side, "stake": nx["stake"], "step": nx.get("step"), "sure": bool(nx.get("sure")),
                "filled": r.get("filled"), "avg": r.get("avg"), "usd": r.get("usd"), "error": r.get("error"), "at": round(now, 1)}
        if r.get("filled"):
            self.bets[slug] = self.bets.get(slug, 0) + 1
            self.next_at = now + 5
        self.say(f"bought {r['filled']:.2f} {side} at {r['avg'] * 100:.0f}c = ${r['usd']:.2f} (bet {nx.get('step')})" if r.get("filled")
                 else f"order not filled: {r.get('error') or 'the price moved'}", last=last)
        return last

    def day_cap(self, s, slug, mx, now):
        """The window's Max stake, no looser than what the daily limit and floor still allow once every other open window
        counts (journal.day_room; the owner 2026-12-02 12:35Z: both "should account for outstanding exposure")."""
        try:
            room = journal.day_room(journal.BOOK, s.get("daily_loss") or 0.0, s.get("daily_hard_loss"), now, skip=slug)
        except Exception:
            return mx
        return mx if room is None else min(mx, room)

    def recover(self, s, slug, inp, now):
        """Recovery without waiting for an advisor edge (the owner, 2026-11-25 01:05Z: "yes the mx stake should be used all the time
        until we switch so many times"). Once this window has a bet, whenever the side the market now favours (price 50-85c,
        with slippage) would not end the window at +goal, buy it: sized by mg_auto_next so a win nets >= goal (+ the extra
        box), switching as often as the market switches, until Max stake or Max steps. None = nothing to do here."""
        if s.get("mg_recover") is False:
            return None
        mine = journal.window_real(slug)  # our own logged fills: never the lagging exchange book
        if SWITCH_STOP > 0 and now - int(now // SEC * SEC) > SEC - SWITCH_STOP:  # no switches in the last 30 s (0505z: a buzzer flip lost $186)
            with self.lock:
                self.status = {**self.status, "recovery": f"no switches in the last {SWITCH_STOP:.0f} s"}
            return None
        if not mine["n"]:
            return None  # the first bet of a window is the advisor's (or yours)
        if journal.window_real(slug, only="late")["n"] >= mine["n"]:
            # the owner's improvement plan (2026-12-02): "Late favourite can activate recovery betting". A window whose only bets are
            # the late favourite's is a single 95-98c bet held to the result, never a position to win back by switching.
            with self.lock:
                self.status = {**self.status, "recovery": "late-favourite bet only: held to the result, no switches"}
            return None
        reentry = False
        if slug in getattr(self, "chop_sold", set()) and (mine.get("sold") or 0) > 0:
            # 2040z / 2125z (2026-11-28): after a chop sell the recovery bought the same side straight back at a higher price.
            # Sell on chop means "sell and wait": no more switches in that window...
            if not self.reentry_ok(s, slug, inp):
                if slug in getattr(self, "reentered", set()):
                    why = "sold on chop: the one re-entry is used, no more buys this window"
                elif not (fin(inp.get("t")) and inp["t"] < REENTRY_T1):
                    why = "sold on chop: no re-entry after 4:00"
                else:
                    why = f"sold on chop: waiting for one side at {self.fast_ask(s) * 100:.0f}c with BTC across (one entry)"
                with self.lock:
                    self.status = {**self.status, "recovery": why}
                return None
            reentry = True  # ...except ONE entry once a side is the 75c favourite with BTC across (the owner 2026-12-01 04:40Z:
            # "even if we do sell when choppy we should have at least entered the winning side at 75")
        if mine.get("tap_sold_at"):
            # the owner, 2026-11-25 07:33Z ("yo wtf happenned"): 0725z he sold Down from the page twice at 94-97c and each time the
            # recovery bought it straight back at 97-99c ($537.94 of buys in one window). A sell from the page means he is out:
            # Auto places no more recovery bets in that window.
            with self.lock:
                self.status = {**self.status, "recovery": "you sold from the page: no more switches this window"}
            return None
        au, ad = inp.get("askUp"), inp.get("askDown")
        if not (fin(au) and fin(ad)):
            return None
        side, ask = ("Up", au) if au >= ad else ("Down", ad)
        # Size at the price it should fill (ask + 1c), not ask + the 3c slippage room: the owner 05:09Z ("rt now the profit is to
        # high"): 0505z sized Down at 78c, filled at 74.4c, and the window would end +$14.67 for a $9 goal. The order's limit
        # still carries the slippage room, so it fills the same; only the dollars now aim at the goal.
        px = min(0.99, ask + 0.01)
        spike = self.spike(s, side, ask, inp, now)  # a very fast move, not in chop: switch now, up to 85c (SPIKE_*)
        cap = SPIKE_CAP if spike else CAP_PX if s.get("mg_cap80") is not False else 0.99
        if ask > cap + 1e-9:
            with self.lock:
                self.status = {**self.status, "recovery": f"no switch above {cap * 100:.0f}c ({side} {ask * 100:.0f}c)"}
            return self.spike_sell(s, slug, inp, now, side, ask, cap, mine)
        if ask < RECOVER_MIN_ASK - 1e-9:
            with self.lock:
                self.status = {**self.status, "recovery": f"no switch near 50/50 ({side} {ask * 100:.0f}c, needs {RECOVER_MIN_ASK * 100:.0f}c)"}
            return None
        have = if_wins({"legs": mine["legs"], "usd": mine["usd"], "fee": mine["fee"], "sold": mine["sold"]}, side)
        if (mine["legs"].get(side) or 0) > 1e-9 and have > 0.005 or have >= self.rec_target(s) - 0.005:
            with self.lock:  # the favourite is already our side and wins: say so (not "no switch yet toward" the side we hold)
                self.status = {**self.status, "recovery": f"{side}: this window already nets +${have:.2f} if {side} wins"}
            return None
        fast = self.fast_ok(s, inp)  # instant switch: 75c or more skips the sd bar and the wait (not the chop pause: LATE_CHOP_SEC)
        # the owner, 2026-11-25 07:21Z ("no skipping bets but yes retry harder"): 0710z the Down switch expired unfilled at 3:18, the
        # Hold timer restarted on every flicker under 55c, and the next order went in at 98c 43 s later. A switch that missed
        # now goes again on the next tick, skipping the Hold, the sd bar and the wait, while the same side is still the
        # favourite at 55c+ (the setup is gone when the other side leads or it drops under 55c).
        rs = getattr(self, "retry", {}).get(slug)
        if rs and rs is not True and rs != side:
            self.retry.pop(slug, None)
            getattr(self, "tries", {}).pop(slug, None)
            rs = None
        pending = bool(rs)
        if pending or spike:
            fast = True
        dw = dwell_of(s)
        held = now - self.above.get((slug, side), now)
        if dw > 0 and not fast and held < dw - 1e-9:
            with self.lock:
                self.status = {**self.status, "recovery": f"{side} above {RECOVER_MIN_ASK * 100:.0f}c for {held:.0f} s, switch at {dw:.0f} s"}
            return None
        mz = min_z_of(s)  # the sd bar (fast_ok already required it)
        # the owner, 2026-11-25 04:05Z ("for now fix the seconds"): once the new side has held 55c+ for the Hold seconds, BTC only has
        # to be across the target toward it, not 1 sd past it. Without a Hold (mg_dwell 0) the sd bar applies as before.
        held_ok = dw > 0 and held >= dw - 1e-9 and not fast
        if mz > 0:  # sd bar off (mg_recz 0) = no BTC check at all, as before
            z = window_z(inp)
            zs = None if not fin(z) else z if side == "Up" else -z
            if held_ok and (not fin(zs) or zs <= 0):
                with self.lock:
                    self.status = {**self.status, "recovery": f"{side} held {held:.0f} s, but BTC is {'?' if not fin(zs) else f'{zs:.1f}'} sd: not across the target yet"}
                return None
            if not held_ok and not fast and (not fin(zs) or zs < mz - 1e-9):
                with self.lock:
                    self.status = {**self.status, "recovery": f"no switch yet: BTC is {'?' if not fin(zs) else f'{zs:.1f}'} sd toward {side}, needs {mz:.1f}"}
                return None
        retry = getattr(self, "retry", {}).pop(slug, False)  # last switch barely filled: go again now, no wait
        if now - (mine.get("last_at") or 0) < self.wait(s, now) and not fast and not retry:
            with self.lock:
                self.status = {**self.status, "recovery": f"waiting {self.wait(s, now):.0f} s between bets"}
            return None
        g = {"legs": mine["legs"], "usd": mine["usd"], "fee": mine["fee"], "sold": mine["sold"], "n": max(1, self.n_bets(slug), mine["n"])}
        st = mg_settings(s)
        st["target"] = self.rec_target(s)  # break-even first; the break-even bot adds for profit once safe
        smax = s.get("max_usd")
        st["maxStake"] = min(st["maxStake"], smax) if fin(smax) and smax > 0 else st["maxStake"]
        st["maxStake"] = self.day_cap(s, slug, st["maxStake"], now)
        nx = mg_auto_next(st, px, side, g, RECOVER_EXTRA, maxpx=SPIKE_CAP + 0.01 if spike else None)  # no extra: a saved mg_extra is ignored (the owner: "the 10 is the im sure bet")
        if not fin(nx.get("stake")):
            with self.lock:
                self.status = {**self.status, "recovery": f"{side}: {nx.get('why')}"}
            return None
        # the owner, 2026-12-01 03:59Z ("why do seperate payments just do one"): 43 recovery switches since 11-25 came in two pieces,
        # e.g. 0350z Up $58.46 then $6.00 more 6 s later at 99c, re-sized to the goal after the real fill price. One buy per
        # switch: once a recovery buy on this side filled half or more, no same-side top-up until the market switches away
        # (a fill under half still retries at once, as before).
        pd = getattr(self, "partial_done", {})
        if pd.get(slug) == side and not pending:
            with self.lock:
                self.status = {**self.status, "recovery": f"{side}: one buy per switch, no top-up"}
            return None
        over = 0.0
        if s.get("mg_overbuy") is not False:
            mv = self.rate(side, now) * OVER_AHEAD
            if mv >= OVER_MIN - 1e-9:
                pred = min(0.99, ask + 0.01 + min(OVER_CAP, mv))
                nx2 = mg_auto_next(st, pred, side, g, RECOVER_EXTRA)
                if fin(nx2.get("stake")) and nx2["stake"] > nx["stake"] + 0.5:
                    over, nx = nx2["stake"] - nx["stake"], {**nx2, "over": True, "pred": round(pred, 3)}
        self.next_at = now + 5
        q = self.quote(slug, side, nx["stake"])
        plan = q.get("plan") or {}
        if not q.get("live") or not (plan.get("qty") or 0) > 0:
            return self.say(f"recovery {side}: no order, {plan.get('why_none') or 'nothing to buy at the price'}")
        # the owner 05:08Z ("why couldnt we switch"): 0500z the Up switch filled 76 of 205 shares and the retries missed. Each retry
        # in a row pays 3c more (up to +9c, never over 99c), same dollars, so a running market still fills (07:21Z "retry harder").
        tries = getattr(self, "tries", {})
        self.tries = tries
        k = tries.get(slug, 0) if retry else 0
        lim, qty = plan["limit"], plan["qty"]
        if over:  # the dollars were sized at the predicted price; buy them at today's ask (a cheaper fill = extra shares)
            other = "Down" if side == "Up" else "Up"
            room = (st["maxStake"] + if_wins(g, other)) / (1 + REAL_FEE * (1 - lim))
            best = plan.get("best") if fin(plan.get("best")) else ask
            qty = max(qty, math.floor(min(nx["stake"] / max(best, 0.01), room / lim) * 100) / 100)
            plan = {**plan, "qty": qty}
        if k:
            lim = min(0.99, round(plan["limit"] + 0.03 * min(k, 3), 2))
            qty = math.floor(plan["qty"] * plan["limit"] / lim * 100) / 100
        lim = min(lim, cap)  # never pay over 80c on a switch (mg_cap80)
        self.paper_one_switch(slug, side, inp, now, qty * lim)
        try:
            r = trade.place({"rule": "recovery", "slug": slug, "side": side, "action": "BUY", "qty": qty, "limit": lim, "nonce": f"srv-{os.urandom(6).hex()}",
                             "strategy": "martingale", "auto": True, "server": True, "price": plan.get("best"), "lat": self.lat(slug)})
        except trade.Refused as e:  # e.g. "one order a second": try again in ~1 s, not the run loop's 30 s pause
            self.retry = {**getattr(self, "retry", {}), slug: side}
            self.next_at = now + 1.1
            return self.say(f"recovery {side}: refused, {e}; retrying")
        plan = {**plan, "qty": qty, "limit": lim}
        last = {"slug": slug, "side": side, "stake": nx["stake"], "step": nx.get("step"), "recovery": True, "spike": spike, "filled": r.get("filled"), "avg": r.get("avg"),
                "usd": r.get("usd"), "error": r.get("error"), "at": round(now, 1)}
        if r.get("filled"):
            self.bets[slug] = self.bets.get(slug, 0) + 1
            if (r.get("usd") or 0) > 3 * st["startBid"]:  # a switch over 3x the first bet: +20 on the WOD score
                self.wod_big = {k for k in getattr(self, "wod_big", set()) if k >= slug_for(int(now) - 600)} | {slug}
        # the owner 04:49Z "seconds didnt work": 0445z the Hold switch sent 151 Down at 78c, 1.27 filled, the ask ran to 83c and the
        # 7 s wait blocked a retry. A switch that fills under half: try again on the next tick at the new ask (once per miss).
        if (r.get("filled") or 0) < 0.5 * plan["qty"]:
            if not hasattr(self, "retry"):
                self.retry = {}
            self.retry[slug] = side
            self.tries[slug] = k + 1
            self.next_at = now + 1.1  # the exchange takes one order a second
        else:
            self.tries.pop(slug, None)
            if r.get("filled"):
                self.partial_done = {k: v for k, v in getattr(self, "partial_done", {}).items() if k >= slug_for(int(now) - 600)}
                self.partial_done[slug] = side
        if reentry and r.get("filled"):
            self.reentered = {k for k in getattr(self, "reentered", set()) if k >= slug_for(int(now) - 600)} | {slug}
        if over and r.get("filled"):  # the extra shares this buy took, to sell back down to the goal as it rises
            ob = {k: v for k, v in getattr(self, "over_q", {}).items() if k[0] >= slug_for(int(now) - 600)}
            ob[(slug, side)] = ob.get((slug, side), 0.0) + r["filled"]  # sold back only down to the goal (over_sell)
            self.over_q = ob
        self.say(f"{'spike switch' if spike else 'recovery'}: bought {r['filled']:.2f} {side} at {r['avg'] * 100:.0f}c = ${r['usd']:.2f} (bet {nx.get('step')})" if r.get("filled")
                 else f"recovery {side}: not filled, {r.get('error') or 'the price moved'}", last=last)
        return last

    def log_error(self, why):
        """the owner 08:21Z ("review the other losses"): 0735z went silent after 1:29 with no reason line. A refusal or error that
        pauses the loop is now written to the reason log too (kind "error"), once per change."""
        try:
            now = self.clock()
            self.status = {**self.status, "error": why}
            self.log_reason(slug_for(int(now // SEC * SEC)), {}, now, "error")
        except Exception:
            pass

    def log_reason(self, slug, inp, now, key="recovery"):
        """the owner, 2026-11-25 03:48Z ("the seconds are not working"): Auto never wrote down why it held. Each time the switch
        reason changes, append one line to <cache>/mgauto_reasons.jsonl (time, window, reason, both asks, BTC sd)."""
        why = self.status.get(key)
        last = getattr(self, "_last_reasons", None)
        if last is None:
            last = self._last_reasons = {}
        if not why or why == last.get(key) or not journal.FILE:
            return
        last[key] = why
        try:
            z = window_z(inp)
        except Exception:
            z = None
        row = {"at": round(now, 1), "slug": slug, "kind": key, "why": why, "askUp": inp.get("askUp"), "askDown": inp.get("askDown"),
               "z": round(z, 2) if fin(z) else None}
        try:
            with open(os.path.join(os.path.dirname(journal.FILE), "mgauto_reasons.jsonl"), "a") as f:
                f.write(json.dumps(row) + "\n")
        except OSError:
            pass

    def paper_one_switch(self, slug, side, inp, now, usd):
        """PAPER ONLY (the owner 2026-12-02 08:13Z "Go ahead": put "one switch a window, a second only when BTC is 1.5 sd past the
        target" on paper first). Changes nothing: writes one reason line (kind "paper_1switch") for every live switch saying whether
        the rule would have skipped it, so the daily export can score the rule against what Auto really did."""
        try:
            sides = [e["side"] for e in journal._events() if e.get("ev") == "fill" and e.get("book") == journal.BOOK and e.get("slug") == slug
                     and e.get("action") == "BUY" and e.get("strategy") not in ("s2", "coinauto", "late99", "ddown")]
            n = sum(1 for a, b in zip(sides, sides[1:]) if a != b) + (1 if sides and sides[-1] != side else 0)  # this switch's number
            z = window_z(inp)
            zs = z if side == "Up" else -z if fin(z) else None
            skip = n >= 2 and not (fin(zs) and zs >= ONE_SWITCH_Z - 1e-9)
            row = {"at": round(now, 1), "slug": slug, "kind": "paper_1switch", "switch_n": n, "side": side, "usd": round(usd, 2),
                   "z_side": round(zs, 2) if fin(zs) else None, "would_skip": skip, "askUp": inp.get("askUp"), "askDown": inp.get("askDown"),
                   "why": f"switch {n} to {side}: one-switch rule would {'SKIP' if skip else 'allow'} it"}
            with open(os.path.join(os.path.dirname(journal.FILE), "mgauto_reasons.jsonl"), "a") as f:
                f.write(json.dumps(row) + "\n")
        except Exception:
            pass

    def log_75(self, s, slug, start, now, inp, wr, chop, cmin):
        """the owner, 2026-12-01 03:54Z ("75 cents switch isn't fast enough"): the reason log only writes when a message changes, so
        the moment the other side reached 75c was never recorded. One line (kind "75c") when the side we do NOT hold first
        reaches FAST_ASK, with what could hold the switch (chop, z, fast_ok); one when we switch to it (the delay); one when it
        falls back under 72c without a switch. Logging only: nothing here changes a decision."""
        if not journal.FILE or not wr.get("n") or not wr.get("legs"):
            return
        legs = wr["legs"]
        held = max(legs, key=legs.get)
        st = getattr(self, "_x75", None)
        if st is None:
            st = self._x75 = {}
        for k in [k for k in st if k[0] != slug]:
            st.pop(k, None)
        rows = []
        if (slug, held) in st:  # we now hold more of the side that reached 75c
            t0, q0 = st.pop((slug, held))
            if legs.get(held, 0) > q0 + 1e-6:  # a BUY of it: the switch happened
                rows.append(f"switched to {held} {now - t0:.1f} s after it reached {FAST_ASK * 100:.0f}c")
            else:  # no buy: the other side was sold down (a chop or spike sell), 2026-12-02 1340z
                rows.append(f"sold the other side {now - t0:.1f} s after {held} reached {FAST_ASK * 100:.0f}c (no buy of {held})")
        other = "Down" if held == "Up" else "Up"
        ak = inp.get("askUp") if other == "Up" else inp.get("askDown")
        k = (slug, other)
        try:
            z = window_z(inp)
        except Exception:
            z = None
        if fin(ak) and ak >= FAST_ASK - 1e-9 and k not in st:
            st[k] = (now, legs.get(other, 0))
            rows.append(f"{other} reached {ak * 100:.0f}c at +{now - start:.1f} s holding {held}: chop {chop}/{cmin}, z "
                        f"{z:+.2f}, fast_ok {self.fast_ok(s, inp)}" if fin(z) else f"{other} reached {ak * 100:.0f}c at +{now - start:.1f} s holding {held}: no z")
        elif k in st and (not fin(ak) or ak < 0.72):
            rows.append(f"{other} fell back under 72c {now - st.pop(k)[0]:.1f} s later, no switch")
        for why in rows:
            row = {"at": round(now, 1), "slug": slug, "kind": "75c", "why": why, "askUp": inp.get("askUp"), "askDown": inp.get("askDown"),
                   "z": round(z, 2) if fin(z) else None}
            try:
                with open(os.path.join(os.path.dirname(journal.FILE), "mgauto_reasons.jsonl"), "a") as f:
                    f.write(json.dumps(row) + "\n")
            except OSError:
                pass

    def over_sell(self, s, slug, inp, now):
        """Sell back the overbuy (OVER_*) in thirds while the window still nets the goal if that side wins. None = nothing sold."""
        ob = getattr(self, "over_q", {})
        keys = [k for k in ob if k[0] == slug and ob[k] > 0.01]
        if not keys or s.get("mg_overbuy") is False:
            return None
        k = keys[0]
        side = k[1]
        if now - getattr(self, "over_at", {}).get(k, -9) < OVER_EVERY:
            return None
        mine = journal.window_real(slug)
        held = mine["legs"].get(side) or 0
        bid = inp.get("bidUp") if side == "Up" else (1 - inp["askUp"] if fin(inp.get("askUp")) else None)
        if held <= 0.01 or not fin(bid) or not 0 < bid < 1:
            return None
        g = {"legs": mine["legs"], "usd": mine["usd"], "fee": mine["fee"], "sold": mine["sold"]}
        excess = if_wins(g, side) - self.rec_target(s)
        per = 1 - bid + REAL_FEE * bid * (1 - bid)  # a sold share gives up $1 if it wins, takes the bid less the fee now
        can = min(ob[k], held, excess / per if per > 0 else 0)
        if can < 1.0:
            return None
        own = own_net(mine, side)
        want = math.floor(min(can, own, max(1.0, can / 3)) * 100) / 100
        if want < 1.0:
            return None
        self.over_at = {**getattr(self, "over_at", {}), k: now}
        try:
            q = trade.quote({"slug": slug, "side": side, "action": "SELL", "pct": min(100.0, round(100 * want / own, 1)), "market": True, "own": own})
            plan = q.get("plan") or {}
            if not q.get("live") or not (plan.get("qty") or 0) > 0:
                return None
            r = trade.place({"rule": "over_sell", "own": own, "slug": slug, "side": side, "action": "SELL", "qty": plan["qty"], "limit": plan["limit"],
                             "nonce": f"srv-{os.urandom(6).hex()}", "strategy": "martingale", "auto": True, "server": True,
                             "price": plan.get("best"), "lat": self.lat(slug)})
        except trade.Refused as e:
            return self.say(f"overbuy sell {side}: refused, {e}")
        if r.get("filled"):
            ob[k] = max(0.0, ob[k] - r["filled"])
        last = {"slug": slug, "side": side, "over_sell": True, "filled": r.get("filled"), "avg": r.get("avg"), "usd": r.get("usd"), "at": round(now, 1)}
        self.say(f"overbuy: sold {r['filled']:.2f} {side} at {r['avg'] * 100:.0f}c = ${r['usd']:.2f}, still at the goal" if r.get("filled")
                 else f"overbuy sell {side}: not filled, {r.get('error') or 'no bid'}", last=last)
        return last

    def wod(self, s, slug, start, inp, now):
        """The window-of-doom score for this window (see WOD_TRIP). Returns True once it has reached 70 (latched)."""
        st = getattr(self, "wodst", None)
        if st is None or st["slug"] != slug:
            st = self.wodst = {"slug": slug, "hit75": set(), "peak": {}, "collapse": False, "trip": False, "score": 0}
        for side, a in (("Up", inp.get("askUp")), ("Down", inp.get("askDown"))):
            if not fin(a):
                continue
            if a >= 0.75 - 1e-9:
                st["hit75"].add(side)
            st["peak"][side] = max(st["peak"].get(side, 0), a)
            if st["peak"][side] >= 0.95 - 1e-9 and a < 0.70:
                st["collapse"] = True
        try:
            c60 = chop_count(self.ticks, self.basis.get(start, 0.0), inp.get("strike"), start, now)
        except Exception:
            c60 = 0
        try:
            z = window_z(inp)
        except Exception:
            z = None
        wc = getattr(self, "wcross", None) or {}
        parts = {"crossings": 25 * (c60 >= 3), "both75": 25 * (len(st["hit75"]) == 2), "big": 20 * (slug in getattr(self, "wod_big", set())),
                 "collapse": 10 * st["collapse"], "near": 10 * bool(fin(z) and abs(z) < 0.3), "late": 10 * bool(wc.get("slug") == slug and wc.get("late"))}
        st["score"] = sum(parts.values())
        if st["score"] >= WOD_TRIP:
            st["trip"] = True
        with self.lock:
            self.status = {**self.status, "wod": {"score": st["score"], "active": st["trip"], "parts": {k: v for k, v in parts.items() if v}}}
        return st["trip"]

    def open_size(self, s, tripped):
        """Settings with the first bet set from the balance (mg_wod_size): 1%, or 0.25% while the WOD score is active."""
        bal = (self.status or {}).get("balance")
        if s.get("mg_wod_size") is False or not fin(bal) or bal <= 0:
            return s
        return dict(s, mg_start=r2(min(1000.0, max(MIN_STAKE, bal * (WOD_PCT if tripped else OPEN_PCT) / 100))))

    def profit_lock(self, s, now):
        """(stopped, day_pnl, peak) for the day's profit lock (mg_plock). The day's peak is kept in <cache>/profit_lock.json."""
        if s.get("mg_plock") is False:
            return False, None, None
        pl = getattr(self, "plock", None)
        day = journal.day_of(now)
        path = os.path.join(os.path.dirname(journal.FILE), "profit_lock.json") if journal.FILE else None
        if pl is None or pl.get("day") != day:
            pl = {"day": day, "peak": None, "stopped": False, "at": -99, "pnl": None}
            try:
                with open(path) as f:
                    d = json.load(f)
                if d.get("day") == day:
                    pl.update(peak=d.get("peak"), stopped=bool(d.get("stopped")))
            except (OSError, ValueError, TypeError):
                pass
            self.plock = pl
        if now - pl["at"] >= PLOCK_EVERY:
            pl["at"] = now
            try:
                pnl = journal.today(s.get("daily_loss") or 0.0, now, hard=s.get("daily_hard_loss"))[journal.BOOK]["day_pnl"]
            except Exception:
                pnl = None
            if fin(pnl):
                pl["pnl"] = pnl
                pl["peak"] = pnl if not fin(pl["peak"]) else max(pl["peak"], pnl)
                fl = plock_floor(pl["peak"])
                pl["floor"] = fl
                if fl is not None and pnl <= fl + 1e-9 and not pl["stopped"]:
                    pl["stopped"] = True
                    self.say(f"profit lock: today reached +${pl['peak']:.2f} and fell to +${pnl:.2f}, stopped until midnight Chicago")
                    if self.notify:
                        try:
                            self.notify("Profit lock", f"Auto stopped for today: P&L peaked at +${pl['peak']:.2f}, now +${pnl:.2f}.")
                        except Exception:
                            pass
                if path:
                    try:
                        with open(path, "w") as f:
                            json.dump({"day": day, "peak": pl["peak"], "stopped": pl["stopped"]}, f)
                    except OSError:
                        pass
        with self.lock:
            self.status = {**self.status, "plock": {"pnl": pl["pnl"], "peak": pl["peak"], "floor": pl.get("floor"), "stopped": pl["stopped"]}}
        return pl["stopped"], pl["pnl"], pl["peak"]

    def rec_target(self, s):
        """What a switch aims for: break-even (mg_be_first, the owner 2026-12-01 18:45Z: "the priority is to break even and once we see
        we are safe we can put in more to make more profit"), else the Profit goal box."""
        return BE_TARGET if s.get("mg_be_first") is not False else mg_settings(s)["target"]

    def spike(self, s, side, ask, inp, now):
        """The spike switch (mg_spike): side's ask rose SPIKE_VEL+/s over the last ~SPIKE_LOOK s, BTC across toward it, ask 55c+."""
        if s.get("mg_spike") is False or not fin(ask) or ask < SPIKE_MIN_ASK - 1e-9 or ask > SPIKE_CAP + 1e-9:
            return False
        start = int(now // SEC * SEC)
        wc = getattr(self, "wcross", None) or {}
        if wc.get("start") == start and wc.get("n", 0) >= WIN_CHOP_K:
            return False  # BTC has chopped across the target this window
        try:
            if chop_count(self.ticks, self.basis.get(start, 0.0), inp.get("strike"), start, now) >= CHOP_MIN:
                return False  # chopping right now
        except Exception:
            return False
        i = 1 if side == "Up" else 2
        hist = [(a[0], a[i]) for a in getattr(self, "asks", []) if fin(a[i])]
        old = [x for x in hist if now - x[0] >= SPIKE_LOOK * 0.75]
        if not old:
            return False
        t0, a0 = old[-1]
        if now - t0 > SPIKE_LOOK * 2 or now <= t0:
            return False
        if ask - a0 < SPIKE_MIN_MOVE - 1e-9 or (ask - a0) / (now - t0) < SPIKE_VEL - 1e-9:
            return False
        z = window_z(inp)
        return fin(z) and (z if side == "Up" else -z) > 0

    def prev_chop(self, start):
        """(ok, why) for the 62c opener: the window before and the last 5 (the owner 2026-12-01 18:45Z: "for 62 doesn't matter if the
        current window, we don't know if it's choppy, we look at the window before and the last 5")."""
        h = [x for x in getattr(self, "wc_hist", []) if fin(x[0]) and start - 5 * SEC <= x[0] < start]
        prev = [n for t, n in h if t == start - SEC]
        if not prev:
            return False, "62c: the window before was not watched, no crossing count"
        if prev[0] >= INST_PREV_K:
            return False, f"62c: the window before crossed the target {prev[0]} times (max {INST_PREV_K - 1})"
        tot = sum(n for _, n in h)
        if tot >= INST_LAST5:
            return False, f"62c: {tot} crossings in the last {len(h)} windows (max {INST_LAST5 - 1})"
        return True, f"62c: window before {prev[0]} crossings, last {len(h)} windows {tot}"

    def rebalance(self, s, slug, inp, now):
        """The break-even bot (mg_rebal; the owner 2026-12-01 18:45Z: "a bot that makes sure that we are breaking even like if we have
        too much we can reduce position or too little we buy a little bit more"). After a switch (2+ buys), on the side we hold
        that the market favours: aim at break-even, or the Profit goal once safe (SAFE_ASK and SAFE_Z). Short by $1+: buy the
        difference (max stake still applies, no buy over 97c). Over by $2+ while not safe: sell the extra. At most 3 a window,
        5 s apart. None = nothing done."""
        if s.get("mg_rebal") is False or not fin(inp.get("t")) or inp["t"] > REBAL_T1:
            return None
        mine = journal.window_real(slug)
        if mine["n"] < 2 or mine.get("tap_sold_at") or slug in getattr(self, "chop_sold", set()):
            return None
        rb = {k: v for k, v in getattr(self, "rebal", {}).items() if k >= slug_for(int(now) - 600)}
        self.rebal = rb
        n, at = rb.get(slug, (0, -99))
        if n >= REBAL_MAX_N or now - at < REBAL_EVERY or now - (mine.get("last_at") or 0) < 3:
            return None
        side, ask = fav_of(inp)
        held = mine["legs"].get(side) or 0 if side else 0
        if not side or held <= 0.01 or not fin(ask):
            return None
        bid = inp.get("bidUp") if side == "Up" else (1 - inp["askUp"] if fin(inp.get("askUp")) else None)
        z = window_z(inp)
        zs = None if not fin(z) else z if side == "Up" else -z
        safe = ask >= SAFE_ASK - 1e-9 and fin(zs) and zs >= SAFE_Z - 1e-9
        st = mg_settings(s)
        T = st["target"] if safe or s.get("mg_be_first") is False else BE_TARGET
        g = {"legs": mine["legs"], "usd": mine["usd"], "fee": mine["fee"], "sold": mine["sold"]}
        have = if_wins(g, side)
        with self.lock:
            self.status = {**self.status, "rebal": f"{side}: nets {'+' if have >= 0 else '-'}${abs(have):.2f} if it wins, aiming at ${T:.2f}" + (" (safe)" if safe else "")}
        if have < T - REBAL_MIN:
            last = [e for e in journal._events() if e.get("ev") == "fill" and e.get("book") == journal.BOOK and e.get("slug") == slug
                    and e.get("action") == "BUY" and e.get("strategy") == "martingale"]
            last_side = max(last, key=lambda e: e.get("at") or 0).get("side") if last else None
            if side != last_side or ask < RECOVER_MIN_ASK - 1e-9:
                # 1000z/1125z 12-02 (-$8.55, -$12.67): after a switch to Up the bot "topped up" the OLD side Down at 51c, a switch
                # back with no 55c floor and no Hold. The bot only tops up the side of the latest buy, at 55c or more.
                with self.lock:
                    self.status = {**self.status, "rebal": f"{side} {ask * 100:.0f}c: no top-up (only the latest switch's side, {RECOVER_MIN_ASK * 100:.0f}c+)"}
                return None
            if mine["n"] >= st["maxSteps"]:  # 0825z 12-02: the bot bought 3 more after "4 bets is your max" (-$38.80)
                with self.lock:
                    self.status = {**self.status, "rebal": f"{side}: {st['maxSteps']:.0f} bets is your max for one window, no top-up"}
                return None
            px = min(0.99, ask + 0.01)
            top = REBAL_MAX_PX if T > BE_TARGET + 1e-9 and s.get("mg_cap80") is False else REBAL_BE_PX  # 80c for every buy with mg_cap80 (the owner 08:13Z)
            if px > top + 1e-9:
                return None
            net = 1 / px - 1 - REAL_FEE * (1 - px)
            smax = s.get("max_usd")
            mx = self.day_cap(s, slug, min(st["maxStake"], smax) if fin(smax) and smax > 0 else st["maxStake"], now)
            other = "Down" if side == "Up" else "Up"
            room = math.floor((mx + if_wins(g, other)) / (1 + REAL_FEE * (1 - px)) * 100) / 100
            stake = r2(min(room, max(MIN_STAKE, math.ceil((T - have) / net * 100) / 100)))
            if net <= 0 or stake < MIN_STAKE - 1e-9:
                return None
            rb[slug] = (n + 1, now)
            q = self.quote(slug, side, stake)
            plan = q.get("plan") or {}
            if not q.get("live") or not (plan.get("qty") or 0) > 0:
                return None
            try:
                # the ORDER is capped at the bot's own price limit, not only the decision (the owner's improvement plan 2026-12-02: "Break-even
                # bot can exceed its intended execution price cap": decided at <=80c, the limit carried the 3c slip and up to 98c)
                lim = math.floor(min(plan["limit"], top) * 100 + 1e-9) / 100
                if lim < px - 0.01 - 1e-9 or plan["qty"] * lim < MIN_STAKE - 1e-9:
                    return None
                r = trade.place({"rule": "rebalance", "slug": slug, "side": side, "action": "BUY", "qty": plan["qty"], "limit": lim,
                                 "nonce": f"srv-{os.urandom(6).hex()}", "strategy": "martingale", "auto": True, "server": True, "price": plan.get("best"), "lat": self.lat(slug)})
            except trade.Refused as e:
                return self.say(f"break-even bot {side}: refused, {e}")
            last = {"slug": slug, "side": side, "rebal": "buy", "stake": stake, "filled": r.get("filled"), "avg": r.get("avg"), "usd": r.get("usd"), "at": round(now, 1)}
            self.say(f"break-even bot: bought {r['filled']:.2f} {side} at {r['avg'] * 100:.0f}c = ${r['usd']:.2f}, aiming at ${T:.2f}" if r.get("filled")
                     else f"break-even bot {side}: not filled, {r.get('error') or 'the price moved'}", last=last)
            return last
        if have > T + REBAL_TRIM and not safe and fin(bid) and 0 < bid < 1:
            per = 1 - bid + REAL_FEE * bid * (1 - bid)
            own = own_net(mine, side)
            want = math.floor(min(held, own, (have - T) / per) * 100) / 100
            if want < 1.0:
                return None
            rb[slug] = (n + 1, now)
            try:
                q = trade.quote({"slug": slug, "side": side, "action": "SELL", "pct": min(100.0, round(100 * want / own, 1)), "market": True, "own": own})
                plan = q.get("plan") or {}
                if not q.get("live") or not (plan.get("qty") or 0) > 0:
                    return None
                r = trade.place({"rule": "rebalance", "own": own, "slug": slug, "side": side, "action": "SELL", "qty": plan["qty"], "limit": plan["limit"],
                                 "nonce": f"srv-{os.urandom(6).hex()}", "strategy": "martingale", "auto": True, "server": True, "price": plan.get("best"), "lat": self.lat(slug)})
            except trade.Refused as e:
                return self.say(f"break-even bot {side}: refused, {e}")
            last = {"slug": slug, "side": side, "rebal": "sell", "filled": r.get("filled"), "avg": r.get("avg"), "usd": r.get("usd"), "at": round(now, 1)}
            self.say(f"break-even bot: sold {r['filled']:.2f} {side} at {r['avg'] * 100:.0f}c = ${r['usd']:.2f}, back toward ${T:.2f}" if r.get("filled")
                     else f"break-even bot {side}: not filled, {r.get('error') or 'no bid'}", last=last)
            return last
        return None

    def reentry_ok(self, s, slug, inp):
        """After a chop sell this window: one entry on the side the market has at 75c+ with BTC across the target (fast_ok),
        once per window, while mg_chopsell_win is on, and only before 4:00 (the owner, 2026-12-01 17:39Z: "Only before 4")."""
        return (fin(inp.get("t")) and inp["t"] < REENTRY_T1 and slug in getattr(self, "chop_sold", set()) and slug not in getattr(self, "reentered", set())
                and s.get("mg_chopsell_win") is not False and self.fast_ok(dict(s, mg_fast75=True), inp))

    def adv_tick(self, s, slug, inp, now):
        """The advisor's P(Up) on every decision (~7 a second), in the status for the page and the late rules, and one line a
        second in <cache>/advisor_ticks.jsonl for replays (the owner 2026-12-02 06:55Z: "make it look tick by tick"; the 6:40 PM
        window's 7-second reversal after 4:00 was invisible to the once-a-minute record)."""
        inp = dict(inp, adv_tick=s.get("mg_adv_tick") is not False)
        try:
            p, why = advisor_p(inp)
        except Exception as e:
            p, why = None, type(e).__name__
        self.adv = {"slug": slug, "at": now, "t": round(inp.get("t") or 0, 2), "p": round(p, 4) if fin(p) else None, "why": why}
        with self.lock:
            self.status = {**self.status, "adv": self.adv}
        if p is None or not journal.FILE or int(now) == getattr(self, "adv_logged", None):
            return self.adv
        self.adv_logged = int(now)
        rec = {"at": round(now, 2), "slug": slug, "t": round(inp["t"], 2), "p": round(p, 4), "price": round(inp["price"], 2) if fin(inp.get("price")) else None,
               "spot": round(inp["spot"], 2) if fin(inp.get("spot")) else None, "strike": inp.get("strike"), "askUp": inp.get("askUp"),
               "bidUp": inp.get("bidUp"), "cross": getattr(self, "wcross", {}).get("n") if getattr(self, "wcross", {}).get("slug") == slug else None}
        try:
            path = os.path.join(os.path.dirname(journal.FILE), "advisor_ticks.jsonl")
            if os.path.exists(path) and os.path.getsize(path) > ADV_LOG_MAX:
                os.replace(path, path + ".1")  # ~3 weeks a file; the daily export keeps each day's lines on the daily data export
            with open(path, "a") as f:
                f.write(json.dumps(rec) + "\n")
        except OSError:
            pass
        return self.adv

    def win_cross(self, slug, start, inp):
        """Crossings of the target since the window opened, counted on every loop tick (the Coinbase feed keeps ~200 s, so the
        count is kept here, not re-read from the ticks)."""
        wc = getattr(self, "wcross", None)
        if wc is None or wc.get("slug") != slug:
            if wc is not None:  # the window that just ended: its crossings, for the 62c opener's look back (mg_inst62_prev)
                self.wc_hist = (getattr(self, "wc_hist", []) + [(wc.get("start"), wc["n"])])[-5:]
            wc = self.wcross = {"slug": slug, "prev": None, "n": 0, "start": start}
        last = self.ticks[-1] if self.ticks else None
        k = inp.get("strike")
        if last and fin(k) and k > 0:
            d = last[1] + self.basis.get(start, 0.0) - k
            sg = 1 if d > 0 else -1 if d < 0 else 0
            if sg and wc["prev"] and sg != wc["prev"]:
                wc["n"] += 1
                if fin(inp.get("t")) and inp["t"] >= 240:
                    wc["late"] = True
            if sg:
                wc["prev"] = sg
        with self.lock:
            self.status = {**self.status, "win_cross": wc["n"]}
        return wc["n"]

    def chop_sell(self, s, slug, inp, now, why=None):
        """Sell on chop (button mg_chopsell, OFF by default): the owner, 2026-11-25 05:11Z ("lets fix it we should have sold and waited"), after
        0505z lost $186.07 in a 9-crossing finish. Once per window, when the chop pause starts and the window can lose more than
        the starting bid, sell the net extra side (Polymarket US nets Up against Down, so a 100% sell of the held side leaves
        both sides about equal), then wait for a direction. Replay: sell-on-chop variants lost overall; his call."""
        if why is None and s.get("mg_chopsell") is not True:  # OFF unless he turns it on (decision pending, 05:12Z)
            return None
        done = getattr(self, "chop_sold", set())
        self.chop_sold = done
        if slug in done:
            return None
        mine = journal.window_real(slug)
        g = {"legs": mine["legs"], "usd": mine["usd"], "fee": mine["fee"], "sold": mine["sold"]}
        if not mine["n"] or at_risk(g) <= mg_settings(s)["startBid"] + 1:
            return None
        if now - (mine.get("last_at") or 0) < CHOP_SELL_AFTER:
            # the owner, 2026-11-28 21:04Z ("what were those big ass bets for"): 2040z the 75c switch bought $26.98 Up, chop sell
            # dumped 30 of the 34 shares 3 s later at 68c, and the 75c switch bought $49.33 Up back at 85c 6 s after that.
            return None
        up, dn = mine["legs"].get("Up", 0), mine["legs"].get("Down", 0)
        side = "Up" if up > dn else "Down"
        if abs(up - dn) < 1:
            return None
        done.add(slug)
        getattr(self, "partial_done", {}).pop(slug, None)  # the one 75c re-entry after this sell may be on the same side
        self.next_at = now + 2
        try:
            own = own_net(mine, side)
            q = trade.quote({"slug": slug, "side": side, "action": "SELL", "pct": 100, "market": True, "own": own})
            plan = q.get("plan") or {}
            if not q.get("live") or not (plan.get("qty") or 0) > 0:
                return self.say(f"chop sell {side}: no order, {plan.get('why_none') or 'nothing to sell'}")
            r = trade.place({"rule": "chop_sell", "own": own, "slug": slug, "side": side, "action": "SELL", "qty": plan["qty"], "limit": plan["limit"], "nonce": f"srv-{os.urandom(6).hex()}",
                             "strategy": "martingale", "auto": True, "server": True, "price": plan.get("best"), "lat": self.lat(slug)})
        except trade.Refused as e:
            return self.say(f"chop sell {side}: refused, {e}")
        last = {"slug": slug, "side": side, "chop_sell": True, "filled": r.get("filled"), "avg": r.get("avg"), "usd": r.get("usd"),
                "error": r.get("error"), "at": round(now, 1)}
        self.say(f"chop: sold {r['filled']:.2f} {side} at {r['avg'] * 100:.0f}c = ${r['usd']:.2f}, " + (f"{why}: done for this window" if why else "waiting for a direction") if r.get("filled")
                 else f"chop sell {side}: not filled, {r.get('error') or 'no bid'}", last=last)
        return last

    def led(self, slug, side, now, t):
        """True when `side` has been the favourite (mg_late_wide): it led at LATE_WIDE_ASK or more for the whole last
        LATE_WIDE_HOLD seconds, and led in LATE_WIDE_SHARE of the window's samples since 0:05."""
        ll = getattr(self, "lead_log", None)
        if not ll or ll.get("slug") != slug:
            return False
        start = now - t
        pts = [p for p in ll["pts"] if p[0] >= start + 5]
        recent = [p for p in pts if p[0] >= now - LATE_WIDE_HOLD]
        if len(recent) < 3 or not pts or recent[0][0] > now - LATE_WIDE_HOLD + 2:
            return False
        if not all(p[1] == side and p[2] >= LATE_WIDE_ASK - 1e-9 for p in recent):
            return False
        return sum(1 for p in pts if p[1] == side) / len(pts) >= LATE_WIDE_SHARE - 1e-9

    def spike_sell(self, s, slug, inp, now, fav, ask, cap, mine):
        """The spike sell (button mg_spike_sell; the owner 2026-12-02 06:58Z: "the spike switch if it didn't reach the buy just sell").
        The other side jumped past the switch cap so fast that no switch could buy it (6:40 PM CT 12-01: Up 13c -> 82c in 2.3 s,
        then 99c; our Down lost): sell the side we hold at the bid instead of riding it to zero. Fires when the favourite is not
        our side, its ask rose SPIKE_SELL_MOVE or more within the last SPIKE_SELL_LOOK seconds, and our side still bids 2c+.
        Once per window. None = nothing done."""
        if s.get("mg_spike_sell") is False or mine.get("tap_sold_at"):
            return None
        up, dn = mine["legs"].get("Up", 0), mine["legs"].get("Down", 0)
        held = "Up" if up > dn else "Down"
        if abs(up - dn) < 1 or held == fav:
            return None
        done = getattr(self, "spike_sold", set())
        self.spike_sold = done
        if slug in done:
            return None
        k = 1 if fav == "Up" else 2
        past = [a[k] for a in getattr(self, "asks", []) if now - SPIKE_SELL_LOOK <= a[0] < now and fin(a[k])]
        if not past or ask - min(past) < SPIKE_SELL_MOVE - 1e-9:
            return None
        bid = inp.get("bidUp") if held == "Up" else inp.get("bidDown")
        if not fin(bid) or bid < SPIKE_SELL_MIN_BID - 1e-9:
            return None
        done.add(slug)
        self.chop_sold = getattr(self, "chop_sold", set()) | {slug}  # no more switches this window after a spike sell
        self.next_at = now + 2
        why = f"{fav} jumped {min(past) * 100:.0f}c -> {ask * 100:.0f}c in {SPIKE_SELL_LOOK:.0f} s, past the {cap * 100:.0f}c cap"
        try:
            own = own_net(mine, held)
            q = trade.quote({"slug": slug, "side": held, "action": "SELL", "pct": 100, "market": True, "own": own})
            plan = q.get("plan") or {}
            if not q.get("live") or not (plan.get("qty") or 0) > 0:
                return self.say(f"spike sell {held}: no order, {plan.get('why_none') or 'nothing to sell'}")
            r = trade.place({"rule": "spike_sell", "own": own, "slug": slug, "side": held, "action": "SELL", "qty": plan["qty"], "limit": plan["limit"], "nonce": f"srv-{os.urandom(6).hex()}",
                             "strategy": "martingale", "auto": True, "server": True, "price": plan.get("best"), "lat": self.lat(slug)})
        except trade.Refused as e:
            return self.say(f"spike sell {held}: refused, {e}")
        last = {"slug": slug, "side": held, "spike_sell": True, "filled": r.get("filled"), "avg": r.get("avg"), "usd": r.get("usd"),
                "error": r.get("error"), "at": round(now, 1)}
        self.say(f"spike sell: sold {r['filled']:.2f} {held} at {r['avg'] * 100:.0f}c = ${r['usd']:.2f} ({why})" if r.get("filled")
                 else f"spike sell {held}: not filled, {r.get('error') or 'no bid'} ({why})", last=last)
        return last

    def trending(self, inp):
        """The chop pause lifts once BTC is CHOP_LIFT_Z sd or more past the target and the side it is on leads at 60c+
        (0740z, -$15.36: 4-11 crossings a minute held the pause all window while Down ran to 99c)."""
        try:
            z = window_z(inp)
        except Exception:
            return False
        side, ask = fav_of(inp)
        if not fin(z) or not side or not fin(ask) or abs(z) < CHOP_LIFT_Z - 1e-9 or ask < CHOP_LIFT_ASK - 1e-9:
            return False
        return (z > 0) == (side == "Up")

    def fast_ask(self, s):
        """The instant switch's price: adaptive 65-75c from the last 5 windows (mg_fast_adapt), else FAST_ASK."""
        fa = fast_ask_for(getattr(self, "wc_hist", [])) if s.get("mg_fast_adapt") is not False else None
        fa = FAST_ASK if fa is None else fa
        with self.lock:
            self.status = {**self.status, "fast_ask": fa}
        return fa

    def fast_ok(self, s, inp):
        """Instant switch (button mg_fast75): the favourite costs 75c or more, so the sd bar, the wait between bets and the chop
        pause are skipped. (the owner, 2026-11-25 03:07Z: "the instant switch ... not working": a 75c side is only ~0.7 sd ahead,
        so requiring 1 sd as well meant it never fired before ~84c.)"""
        if s.get("mg_fast75") is False:
            return False
        side, ask = fav_of(inp)
        if not side or ask < self.fast_ask(s) - 1e-9:
            return False
        # the owner, 2026-11-25 03:30Z ("hey wtf"): without the sd bar it bought $70.68 Down 7 s into 0330z; research #461: worse.
        # The 1-sd bar is back: 75c skips the wait, the hold and the chop pause, never the sd bar.
        # the owner, 03:34Z: "it needs to be 75 and crossing the other side": BTC must be past the target toward that side, always.
        z = window_z(inp)
        if not fin(z):
            return False
        zt = z if side == "Up" else -z
        # the owner, 04:55Z ("wtf why didnt we switch" ... "just crossing"): 75c needs BTC across the target, no 1-sd bar.
        # the owner, 2026-11-28 19:32Z ("Instant 75 wasn't working"): 1600z had Up at 75-77c for ~14 s while the desk's BTC sat a hair
        # under the target (z -0.02 to -0.07), so it bought at 97c instead. Within FAST_Z_TOL sd of the target the 75c price wins.
        return zt > -FAST_Z_TOL

    def instant(self, s, slug, inp, now, choppy):
        """Instant first bet (button mg_inst62, OFF by default: it lost in the replay, +$389 vs +$963): when the window has no
        bet, buy the starting bid on the side that reaches 62c. Switch and recovery follow as usual."""
        if s.get("mg_inst62") is not True:
            return None
        def hold(why):  # the owner 04:16Z "instant bet didnt work": say (and log) why it did not fire
            with self.lock:
                self.status = {**self.status, "instant": why}
            self.log_reason(slug, inp, now, "instant")
            return None
        if journal.window_real(slug)["n"]:
            return hold("window already has a bet")
        # the owner, 2026-11-25 06:00Z ("betting at 62 rt now it didnt work"): 0600z paused it for chop 7 s in, while BTC sat on the
        # target as it does at every open. The chop pause is for windows that already hold a bet; the first bet ignores it.
        side, ask = fav_of(inp)
        if not side or ask < INST_ASK - 1e-9:
            return hold(f"waiting for 62c ({side or '?'} {ask * 100 if fin(ask) else 0:.0f}c)")
        if ask > INST_MAX + 1e-9:  # already past the band (e.g. 78c at the open): no chasing
            return hold(f"{side} at {ask * 100:.0f}c is past 62-{INST_MAX * 100:.0f}c: no instant bet")
        if s.get("mg_inst62_prev") is not False:
            ok, why = self.prev_chop(int(now // SEC * SEC))
            if not ok:
                return hold(why)
        if s.get("mg_inst62_trend") is not False:
            # the owner, 2026-11-28 19:36Z: "bet instant on 62 should be activated when btc has been going on a direction and no crossing
            # in the last like hour". Replay of 645 windows (research/btc5m_gap/inst62_regime.py): 62c always on -$1,470 (test
            # -$619), off -$194 (test -$57), this gate +$128 (test -$17). Closed until the recorder has 8 windows of the hour.
            ok, why = self.tuner.gate62(int(now // SEC * SEC), side)
            if not ok:
                return hold(why)
        st = mg_settings(s)
        smax = s.get("max_usd")
        stake = r2(min(st["startBid"], smax) if fin(smax) and smax > 0 else st["startBid"])
        self.next_at = now + 5
        q = self.quote(slug, side, stake)
        plan = q.get("plan") or {}
        if not q.get("live") or not (plan.get("qty") or 0) > 0:
            return self.say(f"instant {side}: no order, {plan.get('why_none') or 'nothing to buy at the price'}")
        lim = dec_cap(s, ask, min(plan["limit"], INST_MAX + 0.01), q.get("tick") or 0.01)  # never pay more than 66c for the instant bet, nor more than the decision's ask + slip
        r = trade.place({"rule": "instant", "dec_ask": ask, "slug": slug, "side": side, "action": "BUY", "qty": plan["qty"], "limit": lim, "nonce": f"srv-{os.urandom(6).hex()}",
                         "strategy": "martingale", "auto": True, "server": True, "price": plan.get("best"), "lat": self.lat(slug)})
        last = {"slug": slug, "side": side, "stake": stake, "step": 1, "instant": True, "filled": r.get("filled"), "avg": r.get("avg"),
                "usd": r.get("usd"), "error": r.get("error"), "at": round(now, 1)}
        if r.get("filled"):
            self.bets[slug] = self.bets.get(slug, 0) + 1
        elif r.get("http") == 200 and not r.get("error"):
            # the IOC expired untouched (the ask ran past the limit): nothing was bought, so try again as soon as the
            # exchange takes the next order (1 s), not after the usual 5 s, while the side is still in the 62c band
            self.next_at = now + 1.1
        self.say(f"instant: bought {r['filled']:.2f} {side} at {r['avg'] * 100:.0f}c = ${r['usd']:.2f}" if r.get("filled")
                 else f"instant {side}: not filled, {r.get('error') or 'the price moved'}", last=last)
        return last

    def late(self, s, slug, inp, now, t1=None):
        """The late-favourite bet, if its rule fires now. None = nothing to do here, carry on with the advisor entry."""
        if s.get("mg_late") is False:
            return self.note_late("switched off")
        if slug in self.late_done:
            return self.note_late("already bet this window")
        if journal.window_real(slug).get("tap_sold_at"):
            return self.note_late("you sold from the page this window")
        if s.get("mg_late_chop") is True:  # the owner 2026-12-02 06:52Z: "skip when it has been choppy and with a substantial difference"
            st0 = int(now // SEC * SEC)
            h = [n for t, n in getattr(self, "wc_hist", []) if fin(t) and st0 - 5 * SEC <= t < st0]
            if sum(h) >= LATE_CHOP_K:
                return self.note_late(f"{sum(h)} crossings in the last {len(h)} windows (skip at {LATE_CHOP_K})")
        t1 = t1 or LATE["t1"]
        if not LATE["t0"] <= inp["t"] <= t1:
            return self.note_late("starts at 1:00" if inp["t"] < LATE["t0"] else "ended for this window")
        if not fin(inp.get("price")) or not fin(inp.get("strike")):
            return self.note_late("no price or target yet")
        p30 = price_at(self.ticks, now * 1000 - 30000)
        b = self.basis.get(int(now // SEC * SEC), 0.0)
        back30 = (inp["price"] / (p30[1] + b) - 1) * 1e4 if p30 and now * 1000 - p30[0] < 40000 else None
        lo = None
        if s.get("mg_late_wide") is True:  # the owner 2026-12-02 08:32Z: "late favorite let's do that if above 70 honestly and it's been the favorite"
            lead_side = "Up" if inp["price"] > inp["strike"] else "Down"
            if self.led(slug, lead_side, now, inp["t"]):
                lo = LATE_WIDE_LO
        if s.get("mg_late_any") is True:
            side, _, why = any_fav(inp, slug)
        else:
            side, why = late_check(inp["t"], (inp["price"] / inp["strike"] - 1) * 1e4, back30, inp.get("askUp"), inp.get("askDown"), t1, lo)
        if not side:
            return self.note_late(why)
        self.note_late(why)
        t = journal.today(s.get("daily_loss") or 0.0, now, hard=s.get("daily_hard_loss"))
        lt = (t[journal.BOOK].get("by_strategy") or {}).get("late") or {}
        if (lt.get("n") or 0) - (lt.get("won") or 0) >= LATE["halt"]:
            self.late_done.add(slug)
            return self.say(f"late favourite: {LATE['halt']} lost today, stopped until midnight Chicago")
        st = mg_settings(s)
        smax = s.get("max_usd")
        stake = r2(min(st["startBid"], smax) if fin(smax) and smax > 0 else st["startBid"])
        if s.get("mg_late_half") is not False:  # the owner, 2026-12-01 04:55Z: "Like half of the already starting bet"
            stake = r2(max(MIN_STAKE, stake / 2))
        mine = journal.window_real(slug)
        if mine["n"] >= st["maxSteps"]:  # Max bets a window binds every buy path (0825z 12-02)
            self.late_done.add(slug)
            return self.note_late(f"{st['maxSteps']:.0f} bets is your max for one window")
        if mine["n"]:
            g = {"legs": mine["legs"], "usd": mine["usd"], "fee": mine["fee"], "sold": mine["sold"]}
            if if_wins(g, side) >= st["target"] - 0.005:  # already wins the goal: the Extra bet box (the owner, 2026-11-25 02:28Z: "add a box to put in the amount of money for the extra bets")
                ex = s.get("mg_cover_extra")
                stake = r2(ex if fin(ex) and ex >= 0 else COVERED_EXTRA)
                if stake < MIN_STAKE:
                    self.late_done.add(slug)
                    return self.note_late("extra bets are off (Extra bet box is 0)")
            stake = r2(min(stake, st["maxStake"] - at_risk(g)))
            if stake < MIN_STAKE:
                self.late_done.add(slug)
                return self.note_late(f"no room under your ${st['maxStake']:.0f} max")
        self.next_at = now + 5
        q = self.quote(slug, side, stake)
        plan = q.get("plan") or {}
        if not q.get("live") or not (plan.get("qty") or 0) > 0:
            return self.say(f"late favourite {side}: no order, {plan.get('why_none') or 'nothing to buy at the price'}")
        r = trade.place({"rule": "late", "slug": slug, "side": side, "action": "BUY", "qty": plan["qty"], "limit": plan["limit"], "nonce": f"srv-{os.urandom(6).hex()}",
                         "strategy": "late", "auto": True, "server": True, "price": plan.get("best"), "lat": self.lat(slug)})
        last = {"slug": slug, "side": side, "stake": stake, "late": True, "filled": r.get("filled"), "avg": r.get("avg"), "usd": r.get("usd"),
                "error": r.get("error"), "at": round(now, 1)}
        if r.get("filled"):
            self.late_done = {x for x in self.late_done if x >= slug_for(int(now) - 3600)} | {slug}
        self.say(f"late favourite: bought {r['filled']:.2f} {side} at {r['avg'] * 100:.0f}c = ${r['usd']:.2f}" if r.get("filled")
                 else f"late favourite {side}: not filled, {r.get('error') or 'the price moved'}", last=last)
        return last

    def run(self, period=0.15):  # ~7 decisions a second (was 4, and 1 before that): a jump is seen within ~0.15 s (2026-12-02, the late-switch losses)
        while True:
            t0 = self.clock()
            try:
                self.step()
                state_save(self, self.clock())
            except trade.Refused as e:
                self.say(f"refused: {e}")
                self.log_error(f"refused: {e}")
                # e.g. the $100 day is used up: ask again in 30 s, not every second. "one order a second" is only a 1 s wait
                # (0500z 05:04:23: it froze Auto for 30 s, the rest of the window).
                self.next_at = self.clock() + (1.1 if "one order a second" in str(e) else 30)
            except Exception as e:  # never echo anything that could hold the key
                self.say(f"error: {type(e).__name__}")
                self.log_error(f"error: {type(e).__name__}")
                self.next_at = self.clock() + 5
            time.sleep(max(0.05, period - (self.clock() - t0)))


AUTO = None


STATE_FILE = None  # <cache>/mgauto_state.json: per-window limits that must survive a restart (set by start_thread)
STATE_SETS, STATE_DICTS = ("chop_sold", "spike_sold", "late_done", "wod_big", "reentered"), ("rebal", "partial_done")  # reentered: the
# one re-entry after a chop sell survives a restart (found 2026-12-03 by the martingale thread)


def state_snap(a, now):
    """Auto's per-window memory (the owner 2026-12-02 10:24Z, after 1,071 restarts wiped it): sold-on-chop, spike sold, late bet done,
    break-even bot count, one-buy-per-switch, for windows of the last 10 minutes."""
    lo = slug_for(int(now) - 600)
    out = {k: sorted(x for x in (getattr(a, k, None) or ()) if x >= lo) for k in STATE_SETS}
    out.update({k: {s: v for s, v in (getattr(a, k, None) or {}).items() if s >= lo} for k in STATE_DICTS})
    return out


def state_save(a, now):
    if not STATE_FILE:
        return
    snap = state_snap(a, now)
    if snap == getattr(a, "_saved_state", None):
        return
    try:
        tmp = STATE_FILE + ".tmp"
        with open(tmp, "w") as f:
            json.dump(snap, f)
        os.replace(tmp, STATE_FILE)
        a._saved_state = snap
    except OSError:
        pass


def state_load(a, now):
    try:
        with open(STATE_FILE) as f:
            snap = json.load(f)
    except (OSError, ValueError, TypeError):
        return
    lo = slug_for(int(now) - 600)
    for k in STATE_SETS:
        setattr(a, k, {x for x in snap.get(k) or [] if isinstance(x, str) and x >= lo})
    for k in STATE_DICTS:
        d = {s: (tuple(v) if isinstance(v, list) else v) for s, v in (snap.get(k) or {}).items() if isinstance(s, str) and s >= lo}
        setattr(a, k, d)
    a._saved_state = state_snap(a, now)


def start_thread(relay=None, notify=None):
    global AUTO, STATE_FILE
    try:
        import cbstream
        cb = cbstream.start()
    except Exception as e:  # the REST ticker still works without it
        print(f"mgauto: no Coinbase stream ({type(e).__name__})")
        cb = None
    AUTO = Auto(relay, cb=cb)
    AUTO.notify = notify
    if journal.FILE:
        STATE_FILE = os.path.join(os.path.dirname(journal.FILE), "mgauto_state.json")
        state_load(AUTO, time.time())
    threading.Thread(target=AUTO.run, name="mgauto", daemon=True).start()
    return AUTO


def status():
    if not AUTO:
        return {"running": False}
    with AUTO.lock:
        return {"running": True, "price_src": getattr(AUTO, "src", None), **AUTO.status}
