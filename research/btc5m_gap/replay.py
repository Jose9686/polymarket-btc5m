#!/usr/bin/env python3
"""Replay server Auto (app/mgauto.py Auto.step: late favourite -> recovery -> advisor entry) tick by tick on the
poly5m-ticks recorder, and compare the wait between bets in a window (mg_gap base + seconds per cent the Up odds moved
over the last 20 s, capped).

Data:  git fetch origin poly5m-ticks && git archive FETCH_HEAD | tar x -C <dir>
Run:   python3 research/btc5m_gap/replay.py <dir> [latency_ms]

Same functions as live: mgauto.entry (advisor), mgauto.late_check, mgauto.mg_auto_next (sizing), mgauto.app_basis.
Fills: the order is sized at ask + 3c (trade.quote: qty = stake / limit) and fills at the ask of the first quote at least
LAT ms after the decision, if that ask is at or under the limit; else not filled (5 s retry lock, as live). Fee 0.085 x q x
p x (1-p) per fill (Polymarket US). Settled on the recorder's winner. Top of book only.
"""
import bisect, glob, gzip, json, math, os, sys
from collections import defaultdict

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "..", "app"))
import mgauto as M  # noqa: E402

FEE, SLIP, STEP = 0.085, 0.03, 0.25
SET = {"startBid": 15.0, "sureX": 2.0, "target": 7.0, "maxSteps": 8, "maxStake": 200.0}
EXTRA = 10.0


def load(d):
    q = defaultdict(list); cb, cl, winner = [], [], {}
    for f in sorted(glob.glob(f"{d}/data/*/*.jsonl.gz")):
        for line in gzip.open(f, "rt"):
            r = json.loads(line); k = r[1]
            if k == "q" and r[3] == "U":
                q[r[2]].append((r[0], r[4], r[5]))
            elif k == "cb":
                cb.append((r[0], r[2]))
            elif k == "cl":
                cl.append((r[3], r[2]))
            elif k == "w" and r[5] is not None:
                winner[r[3]] = r[5]
    cb.sort(); cl.sort()
    return q, cb, cl, winner


def candles(cb):
    """Coinbase 1-minute candles [time, low, high, open, close] from the trade ticks (the live loop reads them from REST)."""
    out, cur = [], None
    for ms, px in cb:
        m = ms // 60000 * 60
        if cur is None or cur[0] != m:
            if cur: out.append(cur)
            cur = [m, px, px, px, px]
        else:
            cur[1] = min(cur[1], px); cur[2] = max(cur[2], px); cur[4] = px
    if cur: out.append(cur)
    return out


def prepare(q, cb, cl, winner):
    cbt = [t for t, _ in cb]; clt = [t for t, _ in cl]
    cdl = candles(cb); cdt = [c[0] for c in cdl]
    wins = []
    for start in sorted(q):
        if start not in winner:
            continue
        s_ms = start * 1000
        i = bisect.bisect_left(clt, s_ms)
        if i < len(cl) and cl[i][0] - s_ms <= 5000:
            strike = cl[i][1]
        else:
            j = bisect.bisect_right(cbt, s_ms) - 1
            if j < 0: continue
            strike = cb[j][1]
        rows = sorted((r for r in q[start] if r[1] is not None and r[2] is not None), key=lambda r: r[0])
        rows = [r for r in rows if s_ms - 5000 <= r[0] < s_ms + 300000]
        if len(rows) < 50:
            continue
        qt = [r[0] for r in rows]
        # Coinbase ticks around the window (3 min before to the end)
        a, b = bisect.bisect_left(cbt, s_ms - 200000), bisect.bisect_right(cbt, s_ms + 300000)
        ticks = cb[a:b]
        if len(ticks) < 100:
            continue
        basis = M.app_basis([x for x in ticks if x[0] <= s_ms + 1000], s_ms, strike) or 0.0
        ci = bisect.bisect_left(cdt, start - 3700)
        rowsc = cdl[ci:bisect.bisect_right(cdt, start + 300)]
        steps = []
        odds = []
        tt = [x[0] for x in ticks]
        for k in range(1, int(295 / STEP) + 1):
            t = k * STEP; now_ms = s_ms + int(t * 1000)
            qi = bisect.bisect_right(qt, now_ms) - 1
            if qi < 0:
                steps.append(None); continue
            _, bid, ask = rows[qi]
            ti = bisect.bisect_right(tt, now_ms) - 1
            if ti < 0 or now_ms - ticks[ti][0] > 5000:
                steps.append(None); continue
            price = ticks[ti][1] + basis
            j60 = bisect.bisect_right(tt, now_ms - 60000) - 1
            p60 = ticks[j60][1] + basis if j60 >= 0 else None
            j30 = bisect.bisect_right(tt, now_ms - 30000) - 1
            p30 = ticks[j30][1] + basis if j30 >= 0 else None
            cur_min = (start + int(t)) // 60 * 60
            nowsec = start + t
            mins = [{"low": r[1] + basis, "high": r[2] + basis, "close": r[4] + basis} for r in rowsc if r[0] >= start and r[0] + 60 <= nowsec]
            inp = {"t": t, "price": price, "strike": strike, "sig5": M.sigma5m_bps(M.closes_before(rowsc, cur_min, 61)),
                   "price60": p60, "minutes": mins, "closes30": [x + basis for x in M.closes_before(rowsc, cur_min, 31)],
                   "askUp": ask, "bidUp": bid, "askDown": 1 - bid, "bidDown": 1 - ask}
            d = M.entry(inp, M.END_SEC)
            lead = (price / strike - 1) * 1e4
            back30 = (price / p30 - 1) * 1e4 if p30 else None
            ls, _ = M.late_check(t, lead, back30, ask, 1 - bid, M.END_SEC)
            mid = (ask + bid) / 2
            odds = [o for o in odds if t - o[0] <= M.MOVE_WIN] + [(t, mid)]
            xs = [o[1] for o in odds]
            move = (max(xs) - min(xs)) * 100 if len(xs) > 1 else 0.0
            f = M.strike_features(t, price, strike, inp["sig5"], p60, mins, inp["closes30"])
            steps.append((t, bid, ask, d.get("side"), ls, move, d.get("p"), f.get("z"), lead))
        wins.append({"start": start, "winner": "Up" if winner[start] == 1 else "Down", "qt": qt, "rows": rows, "steps": steps})
    return wins


def fill(w, side, now_ms, limit, lat):
    i = bisect.bisect_left(w["qt"], now_ms + lat)
    if i >= len(w["rows"]):
        return None
    _, bid, ask = w["rows"][i]
    px = ask if side == "Up" else 1 - bid
    return px if px <= limit + 1e-9 and 0 < px < 1 else None


def crossings(w, win):
    """Per step: how many times BTC crossed the target line in the last `win` seconds."""
    out, sg, hist = [], [], []
    prev = None
    for st in w["steps"]:
        if st is None or st[8] is None:
            out.append(0); continue
        s_ = 1 if st[8] > 0 else -1 if st[8] < 0 else 0
        if prev is not None and s_ and prev and s_ != prev:
            hist.append(st[0])
        if s_:
            prev = s_
        while hist and st[0] - hist[0] > win:
            hist.pop(0)
        out.append(len(hist))
    return out


def run_window(w, wait_fn, lat, late_on=True, min_ask=M.RECOVER_MIN_ASK, gate=None, chop=None, ins=None, cfg=None, calm=None, cut=None, fast=None, fastpx=None, stop=None, dwell=None, dwellpx=None, chopx=None, sizing=None, onebuy=False, over=None):
    s_ms = w["start"] * 1000
    legs, usd, fee, n, last_at, next_at, late_done, bets = {}, 0.0, 0.0, 0, -1e9, 0.0, False, []
    sold, done, stopped = 0.0, False, set()
    rec_side, over_q, over_t = None, {}, {}
    since, cur_sg = [], None  # per step: seconds BTC has stayed on its current side of the target
    t_start = 0.0
    pdur = []  # per step: seconds each side's ask has stayed >= dwellpx[1]
    tu = td = None
    for st_ in w["steps"]:
        if st_ is None:
            pdur.append((0.0, 0.0)); continue
        au_, ad_ = st_[2], 1 - st_[1]
        thr = dwellpx[1] if dwellpx else 0.55
        tu = (tu if tu is not None else st_[0]) if au_ >= thr - 1e-9 else None
        td = (td if td is not None else st_[0]) if ad_ >= thr - 1e-9 else None
        pdur.append((st_[0] - tu if tu is not None else -1.0, st_[0] - td if td is not None else -1.0))
    for st_ in w["steps"]:
        if st_ is None or st_[8] is None:
            since.append((cur_sg, 0.0 if cur_sg is None else st_[0] - t_start if st_ else 0.0)); continue
        sg = 1 if st_[8] > 0 else -1 if st_[8] < 0 else cur_sg
        if sg != cur_sg:
            cur_sg, t_start = sg, st_[0]
        since.append((cur_sg, st_[0] - t_start))
    cr = crossings(w, chop[0]) if chop else None
    crc = crossings(w, calm[0]) if calm else None
    crk = crossings(w, cut[0]) if cut else None
    S0 = dict(SET, **(cfg or {}))
    for si, st in enumerate(w["steps"]):
        if st is None or done:
            continue
        t, bid, ask_u, adv, ls, move, p, z = st[:8]
        ask_d = 1 - bid
        if over and len(over) > 3 and over[3] == "goal":  # the owner 04:04Z: sell bits back down to the goal as it rises
            for sd in list(over_q):
                bp = bid if sd == "Up" else 1 - ask_u
                if over_q[sd] <= 0.01 or legs.get(sd, 0) <= 0.01 or not (0 < bp < 1) or t - over_t.get(sd, -9) < 2:
                    continue
                gg = {"legs": legs, "usd": usd, "fee": fee, "sold": sold}
                excess = M.if_wins(gg, sd) - S0["target"]
                per = 1 - bp + FEE * bp * (1 - bp)  # a sold share gives up $1 if it wins, takes the bid less the fee now
                can = min(over_q[sd], legs[sd], excess / per if per > 0 else 0)
                if can >= 1.0:
                    i = bisect.bisect_left(w["qt"], s_ms + int(t * 1000) + lat)
                    if i < len(w["rows"]):
                        _, b2, a2 = w["rows"][i]
                        px2 = b2 if sd == "Up" else 1 - a2
                        q = math.floor(min(can, max(1.0, can / 3)) * 100) / 100
                        sold += q * px2 - FEE * q * px2 * (1 - px2)
                        legs[sd] -= q; over_q[sd] -= q; over_t[sd] = t
        elif over:  # sell the extra shares in bits of a third once that side's bid is at over[2] or more
            for sd in list(over_q):
                bp = bid if sd == "Up" else 1 - ask_u
                if over_q[sd] > 0.01 and bp >= over[2] - 1e-9 and legs.get(sd, 0) > 0.01:
                    i = bisect.bisect_left(w["qt"], s_ms + int(t * 1000) + lat)
                    if i < len(w["rows"]):
                        _, b2, a2 = w["rows"][i]
                        px2 = b2 if sd == "Up" else 1 - a2
                        q = min(over_q[sd], legs[sd], max(1.0, over_q[sd] / 3 + 0.5))
                        sold += q * px2 - FEE * q * px2 * (1 - px2)
                        legs[sd] -= q; over_q[sd] -= q
        strong = False
        if fast and n and z is not None:  # the owner 02:27Z: a big move toward the other side switches at once (no wait, no lock)
            fs = "Up" if ask_u >= ask_d else "Down"
            strong = fs != [b for b in bets if b[1] != "SELL"][-1][1] and (z if fs == "Up" else -z) >= fast[0]
        if fastpx and n:  # the owner 02:29Z: "lets say it hits 75 lets do a switch immediately"
            fs = "Up" if ask_u >= ask_d else "Down"
            if fs != [b for b in bets if b[1] != "SELL"][-1][1] and (ask_u if fs == "Up" else ask_d) >= fastpx[0] - 1e-9:
                strong = True
        if t < next_at and not strong:
            continue
        wait = 0 if strong else wait_fn(move)
        S = S0
        fav = None
        if calm and not n:  # the owner 02:17Z: first bet = the favourite once it reaches ~62c, only when the window is not choppy
            sd_, ak_ = ("Up", ask_u) if ask_u >= ask_d else ("Down", ask_d)
            if calm[2] - 1e-9 <= ak_ <= calm[3] + 1e-9 and crc[si] < calm[1] and t >= calm[5]:
                fav = sd_
            if calm[4] == "replace":
                adv = None
        g = {"legs": legs, "usd": usd, "fee": fee, "sold": sold, "n": max(1, n)}
        order = None
        if stop and n:  # the owner 02:38Z: "if we have a bet more than 75 and it drops to 60 sell at 60"
            hit = None
            for sd in ("Up", "Down"):
                q = legs.get(sd, 0)
                if q > 1e-9 and sd not in stopped:
                    buys = [b for b in bets if b[1] == sd and b[4] != "SELL"]
                    avg = sum(b[2] for b in buys) / max(1e-9, sum(b[5]["qty"] for b in buys))
                    bidp = bid if sd == "Up" else 1 - ask_u
                    if avg > stop[0] and bidp <= stop[1] + 1e-9:
                        hit = sd
            if hit:
                i = bisect.bisect_left(w["qt"], s_ms + int(t * 1000) + lat)
                if i < len(w["rows"]):
                    _, b2, a2 = w["rows"][i]
                    px2 = b2 if hit == "Up" else 1 - a2
                    q = legs[hit]
                    sold += q * px2 - FEE * q * px2 * (1 - px2)
                    legs = dict(legs); legs[hit] = 0.0; stopped.add(hit)
                    bets.append((t, "SELL", 0, 0, "stop", {"pnl": 0, "qty": 0, "fee": 0}))
                    next_at = t + 5
                    if stop[2] == "end":
                        done = True
                    continue
        if cut and n and crk[si] >= cut[1] and usd >= cut[2] and t >= cut[3]:
            # the owner 02:19Z: lots of money in, turns choppy near the end -> sell everything at the bid, end the window on that
            qu, qd = legs.get("Up", 0), legs.get("Down", 0)
            i = bisect.bisect_left(w["qt"], s_ms + int(t * 1000) + lat)
            if i < len(w["rows"]):
                _, b2, a2 = w["rows"][i]
                fr = cut[4] if len(cut) > 4 else 1.0  # the owner 09:06Z: "sell part of it and reduce 50 percent?"
                qu, qd = qu * fr, qd * fr
                sold += qu * b2 + qd * (1 - a2) - FEE * (qu * b2 * (1 - b2) + qd * (1 - a2) * a2)
                legs = {k: v * (1 - fr) for k, v in legs.items()} if fr < 1 else {}; done = True
                bets.append((t, "SELL", 0, 0, "cut", {"pnl": 0, "qty": 0, "fee": 0}))
                continue
        choppy = bool(chop) and cr[si] >= chop[1]
        if choppy and n and chop[2] == "tp":
            # take the profit: sell everything at the bid if that ends the window up
            qu, qd = legs.get("Up", 0), legs.get("Down", 0)
            mark = qu * bid + qd * (1 - ask_u) - FEE * (qu * bid * (1 - bid) + qd * (1 - ask_u) * ask_u)
            if mark + sold - usd - fee > 0.005:
                i = bisect.bisect_left(w["qt"], s_ms + int(t * 1000) + lat)
                if i < len(w["rows"]):
                    _, b2, a2 = w["rows"][i]
                    sold += qu * b2 + qd * (1 - a2) - FEE * (qu * b2 * (1 - b2) + qd * (1 - a2) * a2)
                    legs = {}; done = True
                    bets.append((t, "SELL", 0, 0, "tp", {"pnl": 0, "qty": 0, "fee": 0}))
                    continue
        # chopx = second until which the 75c switch skips the chop pause (live mgauto: SEC - LATE_CHOP_SEC); None = never skips
        if choppy and chop[2] in ("pause", "tp") and n and not (strong and fast and fast[1]) and not (strong and fastpx and chopx is not None and t < chopx):
            continue
        # cheap-side insurance: buy the cheap side up to break-even (ins = (max ask, target $, from second))
        if ins and n and t >= ins[2]:
            for sd, ak in (("Up", ask_u), ("Down", ask_d)):
                if ak <= ins[0] and M.if_wins(g, sd) < ins[1] - 0.005 and M.if_wins(g, "Down" if sd == "Up" else "Up") > 0:
                    pxl = min(0.99, ak + SLIP); net = 1 / pxl - 1 - FEE * (1 - pxl)
                    want = max(M.MIN_STAKE, math.ceil((ins[1] - M.if_wins(g, sd)) / net * 100) / 100)
                    if want <= S["maxStake"] - M.at_risk(g) + 0.005 and t - last_at >= wait:
                        order = (sd, want, "ins")
                    break
        # 1. late favourite (no gap; one per window)
        if order is None and late_on and not late_done and ls:
            stake = S["startBid"]
            if n:
                if M.if_wins(g, ls) >= S["target"] - 0.005:
                    stake = min(stake, EXTRA)
                stake = min(stake, S["maxStake"] - M.at_risk(g))
            if stake >= M.MIN_STAKE:
                order = (ls, stake, "late")
            else:
                late_done = True
        # 2. recovery
        if order is None and n:
            side, ask = ("Up", ask_u) if ask_u >= ask_d else ("Down", ask_d)
            flips = sum(1 for a, b in zip(bets, bets[1:]) if a[1] != b[1])
            ps = None if p is None else (p if side == "Up" else 1 - p)
            if dwell:  # the owner 03:22Z: BTC must have stayed on the new side of the target for dwell[0] s in a row
                sg_, dur_ = since[si]
                dw_ok = (strong and dwell[1]) or (sg_ == (1 if side == "Up" else -1) and dur_ >= dwell[0] - 1e-9)
            else:
                dw_ok = True
            if dwellpx:  # the owner 03:23Z: the other side above 55c for N s in a row (75c instant switch handles the rest)
                dur_ = pdur[si][0 if side == "Up" else 1]
                dw_ok = dw_ok and ((strong and fastpx) or dur_ >= dwellpx[0] - 1e-9)
            ok = dw_ok and ((strong and fastpx and fastpx[1]) or gate is None or gate(t=t, side=side, ask=ask, move=move, p=ps, z=z, flips=flips, n=n, cur=bets[-1][1] if bets else None))
            if onebuy and rec_side == side:
                ok = False
            if ok and ask >= min_ask - 1e-9 and t - last_at >= wait:
                pxs = ask + SLIP
                if sizing:
                    mom = 0.0
                    if si >= 12 and w["steps"][si - 12] is not None:
                        o = w["steps"][si - 12]
                        a0 = o[2] if side == "Up" else 1 - o[1]
                        mom = max(0.0, ask - a0)
                    if len(sizing) > 4 and sizing[4] == "slope":  # the owner 04:09Z: the rate by ticks: least-squares slope of the
                        # side's ask over the last 2 s of 0.25 s ticks, projected over the order's ~1.2 s to fill
                        pts = []
                        for j in range(max(0, si - 8), si + 1):
                            o = w["steps"][j]
                            if o is not None:
                                pts.append((o[0], o[2] if side == "Up" else 1 - o[1]))
                        if len(pts) >= 3:
                            mt = sum(a for a, _ in pts) / len(pts); ma = sum(b for _, b in pts) / len(pts)
                            den = sum((a - mt) ** 2 for a, _ in pts)
                            slope = sum((a - mt) * (b - ma) for a, b in pts) / den if den else 0.0
                            mom = max(0.0, slope * sizing[1])
                        else:
                            mom = 0.0
                        pxs = ask + sizing[0] + min(sizing[3], mom)
                    else:
                        pxs = ask + sizing[0] + min(sizing[3] if len(sizing) > 3 else 0.05, sizing[1] * mom)
                nx = M.mg_auto_next(S, min(0.99, pxs), side, g, 0.0)
                if M.fin(nx.get("stake")):
                    order = (side, nx["stake"], "rec")
                    if sizing:
                        order = (side, nx["stake"], "rec", min(0.99, pxs), mom, nx)
        if order is None and fav:
            order = (fav, S["startBid"], "fav")
        # 3. advisor
        if order is None and adv:
            if not (n and t - last_at < wait):
                ask = ask_u if adv == "Up" else ask_d
                nx = M.mg_auto_next(S, min(0.99, ask + SLIP), adv, g if n else None, 0.0)
                if M.fin(nx.get("stake")):
                    order = (adv, nx["stake"], "adv")
        if order is None:
            continue
        side, stake, kind = order[:3]
        ask = ask_u if side == "Up" else ask_d
        limit = min(0.99, ask + SLIP)
        qty = math.floor(stake / limit * 100) / 100
        if len(order) > 3:  # sizing: shares = stake / the expected fill price, capped so shares x limit fits under Max stake
            pxs, mom, nx = order[3:]
            if sizing[2] == "fill":  # the owner 04:08Z: dollars sized as if it fills at the predicted price, shares at today's ask
                other = "Down" if side == "Up" else "Up"
                room = (S["maxStake"] + M.if_wins(g, other)) / (1 + FEE * (1 - limit))
                qty = math.floor(min(stake / ask, room / limit) * 100) / 100
                if over and mom >= over[0]:
                    over_q[side] = over_q.get(side, 0) + qty
            elif sizing[2]:
                other = "Down" if side == "Up" else "Up"
                room = (S["maxStake"] + M.if_wins(g, other)) / (1 + FEE * (1 - limit))
                qty = math.floor(min(stake / pxs, room / limit) * 100) / 100
            if over and mom >= over[0] and sizing[2] != "fill":
                other = "Down" if side == "Up" else "Up"
                room = (S["maxStake"] + M.if_wins(g, other)) / (1 + FEE * (1 - limit))
                extra_q = math.floor(min(qty * over[1], room / limit) * 100) / 100
                over_q[side] = over_q.get(side, 0) + max(0.0, extra_q - qty)
                qty = extra_q
        next_at = t + 5
        px = fill(w, side, s_ms + int(t * 1000), limit, lat)
        if px is None or qty <= 0:
            continue
        legs[side] = legs.get(side, 0) + qty
        usd += qty * px; fee += FEE * qty * px * (1 - px); n += 1; last_at = t
        if kind == "rec":
            rec_side = side
        ps = None if p is None else (p if side == "Up" else 1 - p)
        bets.append((t, side, round(qty * px, 2), round(px, 3), kind, {"move": move, "p": ps, "z": z, "qty": qty, "fee": FEE * qty * px * (1 - px),
                     "flips": sum(1 for a, b in zip(bets, bets[1:]) if a[1] != b[1]), "switch": bool(bets) and bets[-1][1] != side}))
        if kind == "late":
            late_done = True
    pnl = legs.get(w["winner"], 0) + sold - usd - fee
    for b in bets:
        if b[4] in ("tp", "cut", "stop"):
            continue
        b[5]["pnl"] = (b[5]["qty"] if b[1] == w["winner"] else 0) - b[2] - b[5]["fee"]
    return {"pnl": pnl, "usd": usd, "n": n, "bets": bets, "flips": sum(1 for a, b in zip(bets, bets[1:]) if a[1] != b[1])}


def summarize(res):
    act = [r for r in res if r["n"]]
    if not act:
        return {}
    pn = [r["pnl"] for r in act]
    return {"windows": len(act), "net": sum(pn), "per_window": sum(pn) / len(act), "worst": min(pn),
            "money_in": sum(r["usd"] for r in act) / len(act), "win_rate": sum(1 for p in pn if p > 0) / len(act),
            "bets": sum(r["n"] for r in act) / len(act), "flips": sum(r["flips"] for r in act) / len(act),
            "per_dollar": sum(pn) / sum(r["usd"] for r in act), "big_loss": sum(1 for p in pn if p <= -100)}


def main():
    d = sys.argv[1]; lat = int(sys.argv[2]) if len(sys.argv) > 2 else 500
    cache = os.path.join(d, "prepared.json")
    if os.path.exists(cache):
        wins = json.load(open(cache))
    else:
        wins = prepare(*load(d)); json.dump(wins, open(cache, "w"))
    print(f"{len(wins)} windows, {wins[0]['start']}..{wins[-1]['start']}, latency {lat} ms")
    cut = int(len(wins) * 0.6)
    out = []
    for base in (0, 3, 5, 8, 12, 20, 30):
        for k in (0, 0.2, 0.4, 0.8, 1.6):
            for cap in (24, 60):
                if base == 0 and k == 0 and cap == 60:
                    continue
                fn = lambda mv, b=base, k=k, c=cap: min(max(c, b), b + k * mv)
                res = [run_window(w, fn, lat) for w in wins]
                out.append({"base": base, "k": k, "cap": cap, "all": summarize(res), "train": summarize(res[:cut]), "test": summarize(res[cut:])})
                a = out[-1]["all"]
                print(f"base {base:>2} k {k:>3} cap {cap:>2}: net {a['net']:8.2f} win/w {a['per_window']:6.2f} worst {a['worst']:8.2f} in {a['money_in']:6.2f} "
                      f"wr {a['win_rate']:.3f} bets {a['bets']:.2f} flips {a['flips']:.2f} test {out[-1]['test']['net']:8.2f}", flush=True)
    json.dump({"windows": len(wins), "lat": lat, "cut": cut, "grid": out}, open(os.path.join(HERE, f"grid_lat{lat}.json"), "w"), indent=1)


if __name__ == "__main__":
    main()
