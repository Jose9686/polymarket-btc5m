"""How choppy BTC is right now, on a 1-5 scale, plus the other ways to classify the market. Pure maths, no network, no
dependencies: the live readout (chop.py, served at /api/chop) and the historical window labels (research/rdata/winfilter.py)
call the SAME functions, so a backtest split by "chop at the open" means exactly what the window view showed.

the owner, 2026-12-12: "i need somthing to tell me if its choppy or makes big moves in one direction 1-5 how choppy it is and other
ways to classify and i need you to keep note of that pls for analyssis".

Everything here uses only prices up to the moment it is computed (no hindsight). Input = BTC one price per second, oldest
first, the last one is "now".

  chop        1-5   from the EFFICIENCY RATIO of the last 5 minutes: |net move| / total distance travelled, on 10-second
                    steps. 1.0 = every step went the same way (a straight run), 0 = BTC went nowhere however much it moved.
                    The score is the quintile of that ratio against Binance BTC 5-minute stretches, 2026-05-01..12-11 (CUTS):
                    1 = the straightest fifth of all 5-minute stretches, 5 = the choppiest fifth.
  kind        trend up / trend down / mixed / choppy   chop 1-2 is a trend (its direction is the 5-minute move), 3 mixed, 4-5 choppy
  move5_bps   BTC's net move over the last 5 minutes, in bps (1 bp = 0.01%)
  vol         1-5   how BIG the moves are: 1-second volatility over the last 5 minutes, quintile against the same history
                    (1 = quiet, 5 = wild). Choppiness and size are different things: a wild window can still be a clean run.
  vol_week    1-5   the same size of moves against the last 7 days only (the open of every window in those days), so a
                    wild week still shows which moments are calm FOR THAT WEEK. None until a day of windows is logged.
  trend1h_bps BTC's move over the last hour, in bps
  cross       times BTC crossed the window's target so far (from >2 bps on one side to >2 bps on the other, the winfilter rule)
  range_bps   the window's high minus low so far, in bps of the target
  lead_bps    BTC now against the target, in bps
"""
import math

STEP = 10          # seconds between the points of the efficiency ratio
SPAN = 300         # the trailing stretch the score reads (5 minutes)
CROSS_BPS = 2.0    # crossing hysteresis, the same as research/rdata/winfilter.py
FLAT_BPS = 3.0     # |5-minute move| under this = no direction

# Quintile cut points, measured by research/chop_calibrate.py on Binance BTCUSDT 1-second closes, 2026-05-01..2026-12-11
# (225 days, every 5-minute window's own 300 seconds). Rewritten only by re-running that script.
CUTS = {
    "er": [0.0809, 0.1731, 0.2842, 0.4547],
    "vol": [0.2007, 0.3063, 0.435, 0.6735],
    "source": "Binance BTCUSDT 1s, 2026-05-01..2026-12-11, 64575 windows",
}

KIND_NAMES = {1: "trend", 2: "trend", 3: "mixed", 4: "choppy", 5: "choppy"}
VOL_NAMES = {1: "quiet", 2: "calm", 3: "normal", 4: "busy", 5: "wild"}


def _ok(x):
    return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x) and x > 0


def efficiency(px, step=STEP):
    """|net move| / sum of |10-second moves| over px (oldest first). None with fewer than 3 points; 0.0 if BTC never moved."""
    if not px or len(px) < 2 * step + 1:
        return None
    pts = px[len(px) - 1::-step][::-1]  # every step-th price, ending exactly at now
    path = sum(abs(b - a) for a, b in zip(pts, pts[1:]))
    if path <= 0:
        return 0.0
    return abs(pts[-1] - pts[0]) / path


def vol_bps(px):
    """Root-mean-square 1-second log return, in bps (winfilter's vol_bps). None with fewer than 2 prices."""
    if not px or len(px) < 2:
        return None
    r = [math.log(b / a) for a, b in zip(px, px[1:]) if _ok(a) and _ok(b)]
    if not r:
        return None
    return math.sqrt(sum(x * x for x in r) / len(r)) * 1e4


def crossings(px, strike, bps=CROSS_BPS):
    """Times px went from more than `bps` on one side of strike to more than `bps` on the other."""
    if not _ok(strike):
        return None
    n, prev = 0, 0
    for p in px or []:
        d = (p / strike - 1) * 1e4
        s = 1 if d > bps else -1 if d < -bps else 0
        if s and prev and s != prev:
            n += 1
        if s:
            prev = s
    return n


def quintile(x, cuts, invert=False):
    """1-5 by the four cut points (1 = lowest fifth). invert=True flips it (5 = lowest fifth)."""
    if x is None:
        return None
    q = 1 + sum(1 for c in cuts if x > c)
    return 6 - q if invert else q


def rank5(x, sample, min_n=100):
    """1-5: which fifth of `sample` x falls in (1 = lowest). None with fewer than min_n values."""
    if x is None or not sample or len(sample) < min_n:
        return None
    below = sum(1 for v in sample if v < x)
    return min(5, 1 + int(5 * below / len(sample)))


def chop_of(er, cuts=None):
    """Efficiency ratio -> chop 1-5 (5 = choppiest = the lowest ratio)."""
    return quintile(er, (cuts or CUTS)["er"], invert=True)


def vol_of(v, cuts=None):
    return quintile(v, (cuts or CUTS)["vol"])


def kind_of(chop, move5):
    if chop is None:
        return None
    if chop <= 2:
        if move5 is None or abs(move5) < FLAT_BPS:
            return "mixed"
        return "trend up" if move5 > 0 else "trend down"
    return KIND_NAMES[chop]


def snapshot(trail, window=None, strike=None, hour_ago=None, cuts=None, week=None):
    """The whole readout at one moment.
    trail    the last SPAN+1 one-second prices (oldest first; fewer = warming up, the score is None)
    window   this window's one-second prices so far (index 0 = its start), for crossings and range
    strike   the window's target (None = no target yet: crossings, range and lead are None)
    hour_ago BTC's price an hour ago (None = unknown)
    week     the 1-second volatility (vol_bps) at the open of each window of the last 7 days, for vol_week"""
    cuts = cuts or CUTS
    full = trail is not None and len(trail) >= SPAN + 1
    t = trail[-(SPAN + 1):] if trail else []
    er = efficiency(t) if full else None
    v = vol_bps(t) if full else None
    move5 = (t[-1] / t[0] - 1) * 1e4 if full and _ok(t[0]) and _ok(t[-1]) else None
    chop = chop_of(er, cuts)
    out = {
        "chop": chop,
        "kind": kind_of(chop, move5),
        "er": None if er is None else round(er, 4),
        "move5_bps": None if move5 is None else round(move5, 2),
        "vol": vol_of(v, cuts),
        "vol_name": VOL_NAMES.get(vol_of(v, cuts)),
        "vol_bps": None if v is None else round(v, 4),
        "vol_week": rank5(v, week),
        "trend1h_bps": round((t[-1] / hour_ago - 1) * 1e4, 2) if t and _ok(hour_ago) and _ok(t[-1]) else None,
        "cross": None, "range_bps": None, "lead_bps": None,
    }
    if window and _ok(strike):
        out["cross"] = crossings(window, strike)
        out["range_bps"] = round((max(window) - min(window)) / strike * 1e4, 2)
        out["lead_bps"] = round((window[-1] / strike - 1) * 1e4, 2)
    return out
