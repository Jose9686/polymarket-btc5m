"""Live market classification for the window view: how choppy BTC is (1-5) and the other ways to classify it, written down
for every BTC 5-minute window. the owner, 2026-12-12: "i need somthing to tell me if its choppy or makes big moves in one direction
1-5 how choppy it is and other ways to classify and i need you to keep note of that pls for analyssis".

Runs inside serve.py as one background thread (market data only: never an order, never a setting, Auto does not read it).
Once a second it takes the newest Coinbase price (cbstream, the same feed Auto uses) and keeps the last ~65 minutes; the maths
is chopscore.py, the same functions research/rdata/winfilter.py uses for history. No hindsight: every readout uses only the
seconds up to that moment.

GET /api/chop -> {"now": the readout now, "t": seconds into the window, "slug", "recent": the last 12 windows' lines}.

The record: <cache>/chop_windows.jsonl, one line per finished window:
    slug, start, at (when written), strike (Polymarket US price to beat; BTC at 0:00 if the gateway had none, strike_src says),
    open      the readout at 0:00 (the 5 minutes BEFORE the window: known before any bet)
    t60..t240 the readout at 1:00, 2:00, 3:00, 4:00 (crossings, range and lead are the window so far)
    end       the readout at 5:00 (its chop/vol are the window's own 5 minutes: AFTER the fact)
    seen_from seconds into the window when watching began (0 = whole window; a restart mid-window leaves "open" out)
The daily cloud-ops export carries the file (the daily data export <day>/raw/chop_windows.jsonl.gz), and each window line of
windows.jsonl.gz gets its "chop" record.
"""
import json
import os
import threading
import time

import chopscore
import mgauto

SEC = 300
KEEP = 3900          # seconds of history kept (an hour for the 1-hour move, plus slack)
CHECKS = (60, 120, 180, 240)
FILE = "chop_windows.jsonl"
WEEK = 7 * 86400


class Recorder:
    def __init__(self, cache_dir=None, cb=None, clock=time.time, px=None):
        self.cache_dir, self.clock = cache_dir, clock
        self.px = px or mgauto.Auto(None, clock=clock, cb=cb)  # the Coinbase feed + the window target, nothing else
        self.hist = []           # (whole second, Coinbase price), oldest first
        self.lock = threading.Lock()
        self.cur = None          # the window being watched: dict
        self.now = {}
        self.recent = []         # the last 12 finished window records
        self.week = []           # (start, vol_bps at the open) of the last 7 days of windows, for vol_week
        self.load_week()

    def load_week(self):
        """The last 7 days of open volatility from the record file, so vol_week survives a restart."""
        if not self.cache_dir:
            return
        cut = self.clock() - WEEK
        try:
            with open(os.path.join(self.cache_dir, FILE)) as f:
                for ln in f:
                    try:
                        r = json.loads(ln)
                    except ValueError:
                        continue
                    v = (r.get("open") or {}).get("vol_bps")
                    if isinstance(r.get("start"), (int, float)) and r["start"] >= cut and isinstance(v, (int, float)):
                        self.week.append((r["start"], v))
        except OSError:
            pass

    # ---------------- prices
    def sample(self, now):
        """The newest Coinbase price for this whole second (forward-filled over gaps of up to 10 s)."""
        sec = int(now)
        last = self.px.ticks[-1] if self.px.ticks else None
        if not last or now * 1000 - last[0] > 10000:
            return None
        p = float(last[1])
        if self.hist and self.hist[-1][0] >= sec:
            return p
        if self.hist and sec - self.hist[-1][0] <= 10:
            for s in range(self.hist[-1][0] + 1, sec):
                self.hist.append((s, self.hist[-1][1]))
        elif self.hist:  # a gap longer than 10 s: the old seconds no longer join up
            self.hist = []
        self.hist.append((sec, p))
        cut = sec - KEEP
        while self.hist and self.hist[0][0] < cut:
            self.hist.pop(0)
        return p

    def trail(self, upto):
        """One price per second ending at second `upto`, at most SPAN+1, only if the seconds are unbroken."""
        xs = [p for s, p in self.hist if upto - chopscore.SPAN <= s <= upto]
        return xs

    def at(self, sec):
        for s, p in reversed(self.hist):
            if s <= sec:
                return p if sec - s <= 10 else None
        return None

    def hour_ago(self, sec):
        if self.hist and self.hist[0][0] <= sec - 3600:
            return self.at(sec - 3600)
        rows = getattr(self.px, "candles", None) or []  # after a restart: Coinbase 1-minute candles [time, low, high, open, close]
        best = None
        for r in rows:
            try:
                if r[0] <= sec - 3600 and (best is None or r[0] > best[0]):
                    best = r
            except (TypeError, IndexError):
                continue
        return float(best[4]) if best and sec - 3600 - best[0] < 120 else None

    # ---------------- the window
    def begin(self, start, now):
        if self.cur and self.cur["start"] != start:
            self.finish(start)
        if not self.cur:
            first = next((s for s, _ in self.hist if s >= start), int(now))
            self.cur = {"slug": mgauto.slug_for(start), "start": start, "strike": None, "strike_src": None, "basis": None,
                        "seen_from": max(0, first - start), "snaps": {}}

    def path(self, upto):
        """This window's one-second Coinbase prices from 0:00 (or from when watching began) to second `upto`."""
        c = self.cur
        return [p for s, p in self.hist if c["start"] <= s <= upto] if c else []

    def strike(self, now):
        c = self.cur
        if c["strike"] is not None:
            return c["strike"]
        tgt = None
        try:
            tgt = self.px.target(c["slug"])
        except Exception:
            tgt = None
        if mgauto.fin(tgt) and tgt > 0:
            b = mgauto.app_basis(self.px.ticks, c["start"] * 1000, tgt)
            c["strike"], c["strike_src"], c["basis"] = float(tgt), "polymarket us", b or 0.0
        elif now - c["start"] >= 20 and c["seen_from"] == 0 and self.at(c["start"]) is not None:  # no target: BTC at 0:00
            c["strike"], c["strike_src"], c["basis"] = self.at(c["start"]), "btc at start (no target)", 0.0
        return c["strike"]

    def snap(self, sec):
        c = self.cur
        st = self.strike(sec) if c else None
        win = [p + (c["basis"] or 0.0) for p in self.path(sec)] if c and st else None
        tr = self.trail(sec)
        return chopscore.snapshot(tr, win, st, self.hour_ago(sec), week=[v for s, v in self.week if s < sec])

    def finish(self, next_start):
        """Write the window that just ended. Its 'end' readout is taken at the next window's first second."""
        c = self.cur
        self.cur = None
        if not c:
            return
        if "end" not in c["snaps"]:
            saved = self.cur
            self.cur = c
            try:
                c["snaps"]["end"] = self.snap(c["start"] + SEC)
            finally:
                self.cur = saved
        rec = {"slug": c["slug"], "start": c["start"], "at": round(self.clock(), 1), "strike": c["strike"],
               "strike_src": c["strike_src"], "seen_from": c["seen_from"], "cuts": chopscore.CUTS["source"], **c["snaps"]}
        self.recent = (self.recent + [rec])[-12:]
        if self.cache_dir:
            try:
                with open(os.path.join(self.cache_dir, FILE), "a") as f:
                    f.write(json.dumps(rec, separators=(",", ":")) + "\n")
            except OSError:
                pass

    def step(self):
        now = self.clock()
        self.px.feed()
        p = self.sample(now)
        start = int(now // SEC * SEC)
        sec = int(now)
        self.begin(start, now)
        c = self.cur
        t = sec - start
        if c["seen_from"] == 0 and t >= 0 and "open" not in c["snaps"] and self.hist:
            c["snaps"]["open"] = self.snap(start)  # the 5 minutes before 0:00 (the strike may not be known yet)
            v = c["snaps"]["open"].get("vol_bps")
            if v is not None:
                self.week = [x for x in self.week if x[0] >= start - WEEK] + [(start, v)]
        if not self.hist or self.hist[-1][0] < sec:
            return self.say_stale(c, t)
        for k in CHECKS:
            if t >= k and f"t{k}" not in c["snaps"] and t - k <= 5:
                c["snaps"][f"t{k}"] = self.snap(sec)
        cur = self.snap(sec)
        with self.lock:
            self.now = {"now": cur, "t": t, "slug": c["slug"], "start": start, "strike_src": c["strike_src"],
                        "warming": cur.get("chop") is None, "recent": [short(r) for r in self.recent]}

    def say_stale(self, c, t):
        with self.lock:
            self.now = {"now": None, "t": t, "slug": c["slug"], "start": c["start"], "stale": True,
                        "recent": [short(r) for r in self.recent]}

    def run(self, period=0.5):
        while True:
            t0 = self.clock()
            try:
                self.step()
            except Exception as e:
                with self.lock:
                    self.now = {**self.now, "error": type(e).__name__}
            time.sleep(max(0.2, period - (self.clock() - t0)))


def short(r):
    """A finished window in one line for the page: chop at the open, chop of the window itself, crossings."""
    o, e = r.get("open") or {}, r.get("end") or {}
    return {"slug": r.get("slug"), "start": r.get("start"), "open_chop": o.get("chop"), "open_kind": o.get("kind"),
            "chop": e.get("chop"), "kind": e.get("kind"), "vol": e.get("vol"), "cross": e.get("cross"), "range_bps": e.get("range_bps")}


REC = None


def start(cache_dir=None, cb=None):
    global REC
    REC = Recorder(cache_dir, cb=cb)
    threading.Thread(target=REC.run, name="chop", daemon=True).start()
    return REC


def status():
    if not REC:
        return {"off": True}
    with REC.lock:
        return dict(REC.now)
