"""Chart patterns on the BTC price, for the window view (the owner, 2026-11-19: chart pattern analysis, "add it to your best
guess like the percentage").

Bars are 15 seconds, built from the server's Coinbase samples. Every threshold is in units of the bar's own expected
move (s = price x sigma per 15 s), so a pattern means the same in a quiet and a busy hour. Only the newest finished bar
is checked, so a pattern is reported at the moment it completes, never after the fact.

  breakout_up / breakdown   close beyond the last 12 bars' high/low by 0.5 s, after a range under 4 s
  double_top / double_bottom two peaks (troughs) at least 4 bars apart within 0.6 s of each other, a dip (rise) of
                            1.5 s between them, and the close now through that neckline
  bull_flag / bear_flag     a pole of 4 s or more in 6 bars or fewer, 3+ bars of flag inside half the pole, and the
                            close now through the flag's far side
  head_shoulders / inv_head_shoulders (the owner, 2026-11-20: "can we get more chart patterns")
                            three peaks (troughs) in the last 24 bars, the middle one beyond both shoulders by 1 s,
                            shoulders within 1 s of each other, and the close now through the lower (higher) of the
                            two troughs (peaks) between them
  asc_triangle / desc_triangle  a flat top (bottom) touched twice within 0.5 s in the last 12 bars while the lows
                            (highs) step up (down) by 1 s, and the close now beyond the flat side by 0.3 s
  bull_engulf / bear_engulf  a bar whose body (1.2 s or more) swallows the previous bar's opposite body (0.5 s or more),
                            after 4 bars moving the other way
  three_soldiers / three_crows  three bars in a row, each closing beyond the last with a body of 1 s or more
  v_bottom / v_top          a fall (rise) of 4 s or more in up to 6 bars, then back 75% of it within 4 bars

These are DESCRIPTIONS until predlog.py's record says otherwise: weight() fits how much each one moves the odds,
and a pattern only changes the Likely % when it has at least MIN_N scored detections and improves log loss on them.
"""
import itertools
import math

BAR = 15
UP, DOWN = "Up", "Down"
NAMES = {"breakout_up": UP, "breakdown": DOWN, "double_top": DOWN, "double_bottom": UP, "bull_flag": UP, "bear_flag": DOWN,
         "head_shoulders": DOWN, "inv_head_shoulders": UP, "asc_triangle": UP, "desc_triangle": DOWN,
         "bull_engulf": UP, "bear_engulf": DOWN, "three_soldiers": UP, "three_crows": DOWN, "v_bottom": UP, "v_top": DOWN}
LABEL = {"breakout_up": "Breakout", "breakdown": "Breakdown", "double_top": "Double top", "double_bottom": "Double bottom",
         "bull_flag": "Bull flag", "bear_flag": "Bear flag", "head_shoulders": "Head and shoulders",
         "inv_head_shoulders": "Inverse head and shoulders", "asc_triangle": "Ascending triangle",
         "desc_triangle": "Descending triangle", "bull_engulf": "Bullish engulfing", "bear_engulf": "Bearish engulfing",
         "three_soldiers": "Three white soldiers", "three_crows": "Three black crows", "v_bottom": "V bottom", "v_top": "V top"}
MIN_N = 100
MIN_GAIN = 0.005  # log-loss improvement per detection needed before a pattern may move the %


def bars_from(samples, now, span=600):
    """[(ts, price)] -> finished 15 s OHLC bars [{t, o, h, l, c}] (t = bar start), oldest first."""
    out = {}
    cut = int(now // BAR * BAR)
    for ts, p in samples:
        if ts < now - span or ts >= cut:
            continue
        k = int(ts // BAR * BAR)
        b = out.get(k)
        if b is None:
            out[k] = {"t": k, "o": p, "h": p, "l": p, "c": p}
        else:
            b["h"], b["l"], b["c"] = max(b["h"], p), min(b["l"], p), p
    return [out[k] for k in sorted(out)]


def bar_move(price, sig5_bps):
    return price * sig5_bps / 1e4 * math.sqrt(BAR / 300) if price and sig5_bps else None


def _peaks(b, key, cmp):
    idx = []
    for i in range(2, len(b) - 2):
        v = b[i][key]
        if all(cmp(v, b[j][key]) for j in (i - 2, i - 1, i + 1, i + 2)):
            idx.append(i)
    return idx


def detect(bars, sig5_bps):
    """Patterns that complete on the newest bar: [(name, direction)]."""
    if len(bars) < 14:
        return []
    last, prev = bars[-1], bars[-2]
    s = bar_move(last["c"], sig5_bps)
    if not s:
        return []
    found = []
    # breakout / breakdown from a range
    base = bars[-13:-1]
    hi, lo = max(x["h"] for x in base), min(x["l"] for x in base)
    if hi - lo < 4 * s:
        if last["c"] > hi + 0.5 * s and prev["c"] <= hi + 0.5 * s:
            found.append("breakout_up")
        if last["c"] < lo - 0.5 * s and prev["c"] >= lo - 0.5 * s:
            found.append("breakdown")
    # double top / bottom in the last 20 bars
    w = bars[-21:-1]
    for name, key, other, cmp, through in (("double_top", "h", "l", lambda a, c: a >= c, lambda c, n: c < n),
                                           ("double_bottom", "l", "h", lambda a, c: a <= c, lambda c, n: c > n)):
        pk = _peaks(w, key, cmp)
        hit = False
        for a in range(len(pk)):
            for z in range(a + 1, len(pk)):
                i, j = pk[a], pk[z]
                if j - i < 4 or abs(w[i][key] - w[j][key]) > 0.6 * s:
                    continue
                mid = w[i + 1:j]
                neck = min(x["l"] for x in mid) if key == "h" else max(x["h"] for x in mid)
                depth = (min(w[i]["h"], w[j]["h"]) - neck) if key == "h" else (neck - max(w[i]["l"], w[j]["l"]))
                if depth >= 1.5 * s and through(last["c"], neck) and not through(prev["c"], neck):
                    hit = True
        if hit:
            found.append(name)
    # flags: a pole that ended 3-8 bars ago, then a tight flag
    for name, sign in (("bull_flag", 1), ("bear_flag", -1)):
        for p in range(len(bars) - 9, len(bars) - 4):  # pole end index
            if p < 6:
                continue
            seg = bars[p - 6:p + 1]
            top = max(x["h"] for x in seg) if sign > 0 else min(x["l"] for x in seg)
            bot = min(x["l"] for x in seg) if sign > 0 else max(x["h"] for x in seg)
            pole = (top - bot) * sign
            if pole < 4 * s or (seg[-1]["h"] if sign > 0 else seg[-1]["l"]) != top:
                continue
            flag = bars[p + 1:-1]
            if len(flag) < 3:
                continue
            fh, fl = max(x["h"] for x in flag), min(x["l"] for x in flag)
            if fh - fl > 0.5 * pole:
                continue
            if (sign > 0 and fh <= top and last["c"] > fh and prev["c"] <= fh) or (sign < 0 and fl >= top and last["c"] < fl and prev["c"] >= fl):
                found.append(name)
                break
    found += _more(bars, s)
    return found


def _flip(bars):
    """The same bars upside down, so every Down pattern is its Up twin run on -price."""
    return [{"t": b["t"], "o": -b["o"], "h": -b["l"], "l": -b["h"], "c": -b["c"]} for b in bars]


def _up_patterns(b, s):
    """The Up half of the newer patterns on bars b; detect() runs it on the bars and on _flip(bars) for the Down half."""
    last, prev = b[-1], b[-2]
    out = []
    # inverse head and shoulders: troughs L, H, R with H the lowest; close up through the higher peak between them
    w = b[-25:-1]
    tr = _peaks(w, "l", lambda a, c: a <= c)
    hit = False
    for a, h, z in itertools.combinations(tr, 3):
        if h - a < 2 or z - h < 2:
            continue
        la, lh, lz = w[a]["l"], w[h]["l"], w[z]["l"]
        if lh < min(la, lz) - s and abs(la - lz) <= s and lh <= min(x["l"] for x in w[a:z + 1]):
            neck = min(max(x["h"] for x in w[a + 1:h]), max(x["h"] for x in w[h + 1:z]))
            if neck - lh >= 2 * s and last["c"] > neck >= prev["c"]:
                hit = True
    if hit:
        out.append("inv")
    # ascending triangle: flat top touched twice, rising lows, close above the top
    base = b[-13:-1]
    top = max(x["h"] for x in base)
    touches = [i for i, x in enumerate(base) if x["h"] >= top - 0.5 * s]
    lo1, lo2 = min(x["l"] for x in base[:6]), min(x["l"] for x in base[6:])
    if len(touches) >= 2 and touches[-1] - touches[0] >= 3 and lo2 >= lo1 + 1.5 * s and top - lo1 >= 2 * s \
            and last["c"] > top + 0.3 * s >= prev["c"]:
        out.append("tri")
    # bullish engulfing after a fall
    body_p, body_l = prev["o"] - prev["c"], last["c"] - last["o"]
    if len(b) >= 6 and body_p >= 0.5 * s and body_l >= 1.2 * s and last["o"] <= prev["c"] and last["c"] >= prev["o"] \
            and b[-6]["c"] - prev["c"] >= 1.5 * s:
        out.append("engulf")
    # three white soldiers: complete on this bar, not already complete on the one before
    def soldier(i):
        x, y = b[i], b[i - 1]
        return x["c"] - x["o"] >= s and x["c"] > y["c"]
    if len(b) >= 5 and all(soldier(i) for i in (-1, -2, -3)) and not soldier(-4):
        out.append("three")
    # V bottom: fall of 3 s+ to a trough 1-4 bars ago, then back 75% of the fall
    for k in range(1, 5):
        t = len(b) - 1 - k
        if t < 6:
            break
        lo = b[t]["l"]
        if any(x["l"] < lo for x in b[t + 1:]):
            continue
        hi = max(x["h"] for x in b[t - 6:t])
        fall = hi - lo
        need = lo + 0.75 * fall
        if fall >= 4 * s and last["c"] >= need > prev["c"]:
            out.append("v")
            break
    return out


_PAIRS = {"inv": ("inv_head_shoulders", "head_shoulders"), "tri": ("asc_triangle", "desc_triangle"),
          "engulf": ("bull_engulf", "bear_engulf"), "three": ("three_soldiers", "three_crows"), "v": ("v_bottom", "v_top")}


def _more(bars, s):
    up = [_PAIRS[k][0] for k in _up_patterns(bars, s)]
    down = [_PAIRS[k][1] for k in _up_patterns(_flip(bars), s)]
    return up + down


def logit(p):
    p = min(max(p, 1e-4), 1 - 1e-4)
    return math.log(p / (1 - p))


def shifted(p, w, direction):
    """The model's P(Up) moved by a pattern of weight w (log-odds) pointing Up or Down."""
    x = logit(p) + (w if direction == UP else -w)
    return 1 / (1 + math.exp(-x))


def weight(dets):
    """Fit one log-odds shift for a pattern from its scored detections [(pUp, direction, winner)]. Returns (w, gain):
    gain = log loss per detection saved against the model alone. Grid search, small and dependable."""
    dets = [d for d in dets if d[0] is not None and d[2] in (UP, DOWN)]
    if not dets:
        return 0.0, 0.0
    def loss(w):
        t = 0.0
        for p, d, win in dets:
            q = min(max(shifted(p, w, d), 1e-6), 1 - 1e-6)
            t -= math.log(q if win == UP else 1 - q)
        return t / len(dets)
    base = loss(0.0)
    best = min((loss(w / 20), w / 20) for w in range(-40, 41))
    return best[1], round(base - best[0], 5)
