"""Auto-tune Wait s (mg_gap) and Hold s (mg_dwell) every 5 windows (the owner, 2026-11-28 18:55Z: "for the wait and hold seconds
they need to be calculated each 5 windows"; he picked "Build it anyway" on the card after the replay test,
research/btc5m_gap/adaptive.py: re-picking from the last 20 windows made about +$8 over 645 windows vs fixed 5/7, i.e. noise).

How it works, all inside the server's Auto loop (mgauto.py):
- record(): every Auto step, the window's Polymarket US Up book (bid/ask) and the same per-step features the replay uses
  (advisor side, late-favourite side, odds move, p, z, BTC lead) are kept in memory for the last KEEP windows. A window's
  winner is its projected 60 s settlement average vs the target, read just after the close (right 98-99% of the time,
  research/btc5m_gap/settle_avg.py).
- At the start of every 5th window (window number % 5 == 0) with the switch mg_tune on, the last LOOK finished windows are
  replayed with research/btc5m_gap/replay.run_window for every Wait x Hold pair in the grid, at today's sizes; the pair that
  made the most money is saved as the Wait s and Hold s boxes (ties keep the current pair). It runs in its own thread, so
  the 0.25 s decision loop never waits for it, and a failure only leaves the boxes as they were.
Memory only: a restart starts recording again (needs MIN_WINDOWS finished windows before the first pick)."""
import math, os, sys, threading, time

HERE = os.path.dirname(os.path.abspath(__file__))
WAITS, HOLDS = (2.0, 3.0, 5.0, 7.0, 10.0), (0.0, 4.0, 7.0, 10.0, 15.0)
EVERY, LOOK, KEEP, MIN_WINDOWS, LAT_MS, MIN_STEPS = 5, 20, 25, 5, 1000, 200
GATE_MIN, GATE_CROSS, GATE_STREAK = 8, 153, 7  # 62c trend gate: windows of the hour needed, max crossings, majority wins
STEP = 0.25


def _replay():
    p = os.path.join(HERE, "..", "research", "btc5m_gap")
    if p not in sys.path:
        sys.path.insert(0, p)
    import replay
    return replay


class Tuner:
    def __init__(self, M):
        self.M = M
        self.win = {}  # start -> {"start", "strike", "rows": [(ms, bid, ask)], "qt": [ms], "steps": [...], "odds": [], "winner"}
        self.tuned_for = None
        self.busy = False
        self.status = None  # one line for /api/mgauto and the page
        self.lock = threading.Lock()

    # ---- recording -------------------------------------------------------------------------------------------------
    def record(self, auto, start, now, inp):
        M = self.M
        self.finish(auto, now)
        t = now - start
        bid, ask, price, strike = inp.get("bidUp"), inp.get("askUp"), inp.get("price"), inp.get("strike")
        if not (M.fin(bid) and M.fin(ask) and M.fin(price) and M.fin(strike) and strike > 0) or t <= 0 or t > M.END_SEC:
            return
        w = self.win.get(start)
        if w is None:
            w = self.win[start] = {"start": start, "strike": strike, "rows": [], "qt": [], "steps": [None] * int(295 / STEP),
                                   "odds": [], "winner": None, "basis": auto.basis.get(start, 0.0)}
            for k in sorted(self.win)[:-KEEP]:
                self.win.pop(k, None)
        ms = int(now * 1000)
        if not w["qt"] or ms > w["qt"][-1]:
            w["rows"].append((ms, bid, ask)); w["qt"].append(ms)
        k = int(round(t / STEP)) - 1
        if not (0 <= k < len(w["steps"])) or w["steps"][k] is not None:
            return
        d = M.entry(inp, M.END_SEC)
        lead = (price / strike - 1) * 1e4
        p30 = M.price_at(auto.ticks, ms - 30000)
        back30 = (price / (p30[1] + w["basis"]) - 1) * 1e4 if p30 and ms - p30[0] < 40000 else None
        ls, _ = M.late_check(t, lead, back30, ask, 1 - bid, M.END_SEC)
        mid = (ask + bid) / 2
        w["odds"] = [o for o in w["odds"] if t - o[0] <= M.MOVE_WIN] + [(t, mid)]
        xs = [o[1] for o in w["odds"]]
        move = (max(xs) - min(xs)) * 100 if len(xs) > 1 else 0.0
        f = M.strike_features(t, price, strike, inp.get("sig5"), inp.get("price60"), inp.get("minutes") or (), inp.get("closes30") or ())
        w["steps"][k] = (t, bid, ask, d.get("side"), ls, move, d.get("p"), f.get("z"), lead)

    def finish(self, auto, now):
        """Settle every recorded window that has closed: its projected 60 s average (the US settlement rule) vs the target."""
        M = self.M
        for start, w in self.win.items():
            if w["winner"] is not None or now < start + M.SEC + 1:
                continue
            last = auto.ticks[-1] if auto.ticks else None
            if not last or now - start > M.SEC + 120:
                w["winner"] = "?"  # too late to read the last minute: not used
                continue
            avg = M.settle_projection(auto.ticks, start, start + M.SEC, last[1] + w["basis"], w["basis"])
            w["winner"] = "?" if not M.fin(avg) else "Up" if avg >= w["strike"] else "Down"

    def done(self):
        """Finished windows ready to replay. The live loop does not hit every 0.25 s slot (a step can take longer), so a
        missing slot repeats the last seen one (what the live loop itself would have acted on). Needs MIN_STEPS slots seen."""
        out = []
        for _, w in sorted(self.win.items()):
            if w["winner"] not in ("Up", "Down") or sum(s is not None for s in w["steps"]) < MIN_STEPS:
                continue
            steps, last = [], None
            for k, s in enumerate(w["steps"]):
                if s is not None:
                    last = s
                steps.append(None if last is None else s if s is not None else ((k + 1) * STEP,) + tuple(last[1:]))
            out.append(dict(w, steps=steps))
        return out

    def seen(self):
        """For the status line: windows recorded, settled, and slots seen in the latest one."""
        ws = [w for _, w in sorted(self.win.items())]
        last = sum(s is not None for s in ws[-1]["steps"]) if ws else 0
        return f"{len(ws)} recorded, {sum(w['winner'] in ('Up', 'Down') for w in ws)} settled, {last} of {int(295 / STEP)} steps in the latest"

    # ---- the 62c trend gate (the owner, 2026-11-28 19:36Z) ---------------------------------------------------------------------
    def regime(self, start):
        """The last hour, from the windows this recorder saw (research/btc5m_gap/inst62_regime.py): BTC crossings of the target
        summed over the windows that started in [start-3600, start), how many of them the hour's majority side won, and that
        side. None when fewer than GATE_MIN windows of the hour were recorded and settled."""
        ws = [w for w in self.done() if start - 3600 <= w["start"] < start]
        if len(ws) < GATE_MIN:
            return None
        cross = 0
        for w in ws:
            prev = None
            for st in w["steps"]:
                if st is None or st[8] is None:
                    continue
                sg = 1 if st[8] > 0 else -1 if st[8] < 0 else 0
                if prev and sg and sg != prev:
                    cross += 1
                if sg:
                    prev = sg
        ups = sum(w["winner"] == "Up" for w in ws)
        maj = "Up" if ups * 2 > len(ws) else "Down" if ups * 2 < len(ws) else None
        return {"n": len(ws), "cross": cross, "streak": max(ups, len(ws) - ups), "maj": maj}

    def gate62(self, start, side):
        """(ok, why) for the 62c instant bet on `side`: a quiet, one-way last hour (picked on the first 60% of 645 windows:
        crossings <= GATE_CROSS, majority side won >= GATE_STREAK windows, and only on that side)."""
        r = self.regime(start)
        if r is None:
            return False, f"trend gate: only {len([w for w in self.done() if start - 3600 <= w['start'] < start])} of {GATE_MIN} windows of the last hour recorded"
        if r["cross"] > GATE_CROSS:
            return False, f"trend gate: BTC crossed {r['cross']} times in the last hour (max {GATE_CROSS})"
        if r["streak"] < GATE_STREAK or not r["maj"]:
            return False, f"trend gate: no direction ({r['streak']} of {r['n']} windows one way, needs {GATE_STREAK})"
        if side != r["maj"]:
            return False, f"trend gate: the hour went {r['maj']} ({r['streak']} of {r['n']}), not {side}"
        return True, f"trend gate open: {r['maj']} {r['streak']} of {r['n']} windows, {r['cross']} crossings"

    # ---- choosing --------------------------------------------------------------------------------------------------
    def maybe_tune(self, s, start, save):
        """At the start of every 5th window: replay the last LOOK finished windows for each Wait x Hold, save the best."""
        if s.get("mg_tune") is False or start // self.M.SEC % EVERY or self.tuned_for == start or self.busy:
            return
        self.tuned_for = start
        ws = self.done()[-LOOK:]
        if len(ws) < MIN_WINDOWS:
            with self.lock:
                self.status = f"auto-tune: {len(ws)} of {MIN_WINDOWS} windows ready ({self.seen()}), keeping Wait {s.get('mg_gap')} s / Hold {s.get('mg_dwell')} s"
            return
        self.busy = True
        threading.Thread(target=self._tune, args=(dict(s), ws, save), name="autotune", daemon=True).start()

    def pick(self, s, ws):
        replay = _replay()
        zg = lambda **k: k["z"] is not None and abs(k["z"]) >= (s.get("mg_recz") or 1.0) and (k["z"] > 0) == (k["side"] == "Up")
        live = dict(gate=zg, chop=(60, int(s.get("mg_chop") or 3), "pause"), fastpx=(0.75, True) if s.get("mg_fast75") is not False else None)
        cfg = {"startBid": float(s.get("mg_start") or 1.0), "target": float(s.get("mg_goal") or 1.0),
               "maxSteps": int(s.get("mg_steps") or 10), "maxStake": float(s.get("mg_max") or 40.0)}
        cur = (float(s.get("mg_gap") if s.get("mg_gap") is not None else 5.0), float(s.get("mg_dwell") if s.get("mg_dwell") is not None else 7.0))
        res = {}
        for wt in WAITS:
            for hd in HOLDS:
                kw = dict(live, dwellpx=(hd, 0.55)) if hd else dict(live)
                res[(wt, hd)] = sum(replay.run_window(x, (lambda v: (lambda mv: v))(wt), LAT_MS, cfg=cfg, **kw)["pnl"] for x in ws)
        if cur not in res:
            res[cur] = None
        best = max((k for k in res if res[k] is not None), key=lambda k: (round(res[k], 2), k == cur, k == (5.0, 7.0)))
        return best, res, cur

    def _tune(self, s, ws, save):
        try:
            t0 = time.time()
            best, res, cur = self.pick(s, ws)
            if best != cur:
                save({"mg_gap": best[0], "mg_dwell": best[1]})
            was = f" (was {cur[0]:g}/{cur[1]:g}, replay {res[cur]:+.2f})" if best != cur and res.get(cur) is not None else ""
            line = (f"auto-tune {time.strftime('%H:%M', time.gmtime())} UTC: Wait {best[0]:g} s / Hold {best[1]:g} s, "
                    f"replay of the last {len(ws)} windows {res[best]:+.2f}{was}; next pick in {EVERY} windows ({time.time() - t0:.1f} s)")
        except Exception as e:  # never stops Auto: the boxes stay as they are
            line = f"auto-tune failed ({type(e).__name__}: {e}); Wait/Hold unchanged"
        with self.lock:
            self.status = line
        self.busy = False
