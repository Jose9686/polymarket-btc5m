"""Deterministic tests for the WOD replay (timing, crossings, missing data, fees, settlement, exposure caps).

    python3 -m unittest replay/wod_replay/test_wod_replay.py -v
Offline, synthetic data only.
"""
import copy
import math
import os
import random
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import data as D  # noqa: E402
import engine as E  # noqa: E402
import evaluate as V  # noqa: E402
import features as F  # noqa: E402
from features import M  # noqa: E402

START = 1795104000          # 2026-11-19 16:00Z, a window start


def window(quotes, winner="Up", venue="intl", strike=100000.0, res="event"):
    """quotes: [(t_seconds_into_window, bid, ask)]"""
    q = sorted(quotes)
    return D.Window(venue, "test", START, winner, strike, START * 1000, "chainlink",
                    [int(START * 1000 + t * 1000) for t, _, _ in q], [b for _, b, _ in q], [a for _, _, a in q], res)


def steps_prepared(w, rows, adv=None):
    """rows: [(t, bid, ask, z, chop60, wcross)] -> Prepared with those steps (other fields neutral)."""
    P = F.Prepared(w)
    for t, b, a, z, ch, wc in rows:
        inp = {"t": t, "askUp": a, "bidUp": b, "askDown": 1 - b, "bidDown": 1 - a}
        P.steps.append([t, b, a, 100000.0, z, ch, wc, 0.0, 0.0, inp])
    P._adv = {i: {"side": None} for i in range(len(rows))}
    for i, side in (adv or {}).items():
        P._adv[i] = {"side": side, "p": 0.6}
    return P


def cfg(**kw):
    c = dict(E.LIVE, latency_ms=0, overbuy=False, late=False)
    c.update(kw)
    return c


class Crossings(unittest.TestCase):
    def test_grid_counter_matches_live_chop_count(self):
        """crossings_on_grid == mgauto.chop_count sampled on the same 0.25 s grid, for random paths."""
        rnd = random.Random(7)
        for trial in range(25):
            strike = 100000.0
            ticks, px = [], strike
            for k in range(0, 300000, rnd.choice([150, 250, 400])):
                px += rnd.gauss(0, 3)
                ticks.append((START * 1000 + k, px))
            grid = [round(0.25 * i, 2) for i in range(1, 1181)]
            signs = []
            for t in grid:
                last = [p for ms, p in ticks if ms <= START * 1000 + t * 1000]
                d = (last[-1] - strike) if last else 0
                signs.append(1 if d > 0 else -1 if d < 0 else 0)
            chop, wc = F.crossings_on_grid(signs, 240)
            for i in range(0, len(grid), 37):
                live = M.chop_count(ticks, 0.0, strike, START, START + grid[i])
                self.assertEqual(chop[i], live, f"trial {trial} t {grid[i]}")
            self.assertEqual(wc[-1], sum(1 for a, b in zip([s for s in signs if s], [s for s in signs if s][1:]) if a != b))

    def test_touching_the_line_is_not_a_crossing(self):
        chop, wc = F.crossings_on_grid([1, 0, 0, 1, -1, 0, -1, 1], 240)
        self.assertEqual(wc[-1], 2)


class MissingData(unittest.TestCase):
    def test_stale_quote_is_no_step_and_no_trade(self):
        D_ = D.Btc([START * 1000 - 3_600_000 + 1000 * k for k in range(3_900)], [100000.0] * 3_900)
        w = window([(-1, 0.48, 0.50)])                      # one quote before the open, then silence
        P = F.prepare(w, D_)
        live = [s for s in P.steps if s is not None]
        self.assertTrue(all(s[0] <= D.STALE_QUOTE_MS / 1000 + 1 for s in live))   # carried at most 30 s
        self.assertGreater(P.missing_quote, 1000)
        r = E.WindowSim(steps_prepared(w, []), cfg(), E.Run(cfg())).run_window()
        self.assertEqual(r["buys"], 0)

    def test_order_against_a_dead_book_does_not_fill(self):
        w = window([(1, 0.48, 0.50)])
        sim = E.WindowSim(steps_prepared(w, []), cfg(latency_ms=40_000), E.Run(cfg()))
        q, px = sim.execute(1.0, "Up", "BUY", 10, 0.53, "edge")      # arrives at 41 s, quote is 40 s old
        self.assertEqual(q, 0.0)
        self.assertEqual(sim.unfilled, 1)

    def test_no_lookahead_in_features(self):
        """Steps up to t are identical whether or not the data after t exists."""
        ticks_ms = [START * 1000 - 3_600_000 + 500 * k for k in range(7_800)]
        rnd = random.Random(3)
        px = [100000 + rnd.gauss(0, 20) for _ in ticks_ms]
        full_q = [(0.25 * k, 0.45 + 0.001 * (k % 50), 0.47 + 0.001 * (k % 50)) for k in range(1, 1180)]
        cut = 120.0
        P_full = F.prepare(window(full_q), D.Btc(ticks_ms, px))
        keep = [i for i, m in enumerate(ticks_ms) if m <= START * 1000 + cut * 1000]
        P_cut = F.prepare(window([q for q in full_q if q[0] <= cut]), D.Btc([ticks_ms[i] for i in keep], [px[i] for i in keep]))
        for a, b in zip(P_full.steps, P_cut.steps):
            if a is None or a[0] > cut:
                break
            self.assertEqual(a[:9], b[:9])


class Timing(unittest.TestCase):
    def _two_sided(self, gap, fast=False):
        """Hold Up from t=1; Down becomes the 60c favourite with BTC 2 sd toward Down at t=3 onwards."""
        rows = [(1.0, 0.50, 0.52, 0.0, 0, 0)]
        t = 1.25
        while t <= 40:
            rows.append((t, 0.38, 0.40, -2.0, 0, 0))           # Down ask 62c, z -2 (BTC 2 sd toward Down)
            t = round(t + 0.25, 2)
        w = window([(r[0] - 0.01, r[1], r[2]) for r in rows], winner="Down")   # the book the orders meet = the steps
        return w, rows

    def test_wait_between_bets(self):
        w, rows = self._two_sided(10)
        P = steps_prepared(w, rows, adv={0: "Up"})
        r = E.WindowSim(P, with_book(cfg(gap=10.0), rows), E.Run(cfg())).run_window()
        ev = r["events"]
        self.assertEqual(ev[0]["rule"], "edge")
        self.assertEqual(ev[1]["rule"], "recovery")
        self.assertGreaterEqual(ev[1]["t"] - ev[0]["t"], 10.0)    # the 10 s Wait (mg_gap)
        self.assertLess(ev[1]["t"] - ev[0]["t"], 10.3)

    def test_hold_seconds(self):
        w, rows = self._two_sided(0)
        P = steps_prepared(w, rows, adv={0: "Up"})
        r = E.WindowSim(P, with_book(cfg(gap=0.0, dwell=7.0, recz=1.0), rows), E.Run(cfg())).run_window()
        rec = [e for e in r["events"] if e["rule"] == "recovery"][0]
        # Down is at 55c+ from 1.25 s, but live Auto (and the replay) only updates the 55c timers on steps past next_at,
        # and the entry set next_at = 1.0 + 5 s: the 7 s Hold runs from 6.0 s.
        self.assertEqual(rec["t"], 6.0 + 7.0)

    def test_latency_fills_at_the_book_on_arrival(self):
        w = window([(1, 0.48, 0.50), (1.4, 0.55, 0.57)])
        sim = E.WindowSim(steps_prepared(w, []), cfg(latency_ms=500), E.Run(cfg()))
        q, px = sim.execute(1.0, "Up", "BUY", 10, 0.53, "edge")  # the ask moved to 57c before the order landed
        self.assertEqual(q, 0.0)
        q, px = sim.execute(1.0, "Up", "BUY", 10, 0.60, "edge")
        self.assertEqual(px, 0.57)

    def test_chop_pause_blocks_the_switch(self):
        w, rows = self._two_sided(0)
        # 3 crossings in 60 s; z -1.2 clears the 1-sd bar but not the 1.5-sd "trending" lift
        rows = [rows[0]] + [(t, b, a, -1.2, 3, 1) for t, b, a, z, _, _ in rows[1:]]
        P = steps_prepared(w, rows, adv={0: "Up"})
        r = E.WindowSim(P, with_book(cfg(gap=0.0), rows), E.Run(cfg())).run_window()
        self.assertEqual([e["rule"] for e in r["events"]], ["edge"])
        self.assertGreater(r["paused_steps"], 0)
        r2 = E.WindowSim(steps_prepared(w, rows, adv={0: "Up"}), with_book(cfg(gap=0.0, chop_min=0), rows), E.Run(cfg())).run_window()
        self.assertIn("recovery", [e["rule"] for e in r2["events"]])

    def test_deterministic(self):
        w, rows = self._two_sided(0)
        a = E.replay([steps_prepared(w, rows, adv={0: "Up"})], with_book(cfg(gap=0.0), rows))
        b = E.replay([steps_prepared(w, rows, adv={0: "Up"})], with_book(cfg(gap=0.0), rows))
        self.assertEqual(a, b)


def with_book(c, rows):
    """Steps and book agree: the window's quotes are the step quotes (decision and fill see the same tape)."""
    return c


class Fees(unittest.TestCase):
    def test_buy_fee_and_settlement(self):
        for venue, k in (("us", 0.085), ("intl", 0.07)):
            w = window([(0, 0.59, 0.60)], winner="Up", venue=venue)
            sim = E.WindowSim(steps_prepared(w, []), cfg(), E.Run(cfg()))
            q, px = sim.execute(0.5, "Up", "BUY", 10, 0.63, "edge")
            sim.n = 1
            r = sim.settle()
            fee = k * 10 * 0.60 * 0.40
            self.assertAlmostEqual(r["pnl"], 10 - 6.0 - fee, places=9)
            self.assertAlmostEqual(r["fees"], fee, places=9)
            w.winner = "Down"
            self.assertAlmostEqual(E.WindowSim(steps_prepared(w, []), cfg(), E.Run(cfg())).settle()["pnl"], 0.0)

    def test_sell_fee(self):
        w = window([(0, 0.59, 0.60), (5, 0.70, 0.71)], winner="Down", venue="us")
        sim = E.WindowSim(steps_prepared(w, []), cfg(), E.Run(cfg()))
        sim.execute(0.5, "Up", "BUY", 10, 0.63, "edge")
        sim.execute(6.0, "Up", "SELL", 10, 0.65, "chop_sell")
        r = sim.settle()
        f_buy, f_sell = 0.085 * 10 * 0.6 * 0.4, 0.085 * 10 * 0.7 * 0.3
        self.assertAlmostEqual(r["pnl"], 10 * 0.70 - f_sell - 6.0 - f_buy, places=9)
        self.assertAlmostEqual(r["fees"], f_buy + f_sell, places=9)


class Settlement(unittest.TestCase):
    def test_no_official_outcome_is_not_scored(self):
        w = window([(0, 0.59, 0.60)], winner=None)
        sim = E.WindowSim(steps_prepared(w, []), cfg(), E.Run(cfg()))
        sim.execute(0.5, "Up", "BUY", 10, 0.63, "edge"); sim.n = 1
        r = sim.settle()
        self.assertIsNone(r["pnl"])
        m = V.metrics([r])
        self.assertEqual(m["windows_scored"], 0)
        self.assertEqual(m["net_pnl"], 0)

    def test_venue_outcomes_stay_separate(self):
        w = window([(0, 0.5, 0.51)], winner="Up", venue="intl")
        out = V.venue_disagreement([w], {START: "Down"})
        self.assertEqual(out["outcomes_differ"], 1)
        self.assertEqual(w.winner, "Up")              # the international outcome is not overwritten


class Exposure(unittest.TestCase):
    def test_hard_cap_cuts_and_logs(self):
        w = window([(0, 0.49, 0.50)], winner="Down")
        sim = E.WindowSim(steps_prepared(w, []), cfg(hard_cap=20.0), E.Run(cfg()))
        q, px = sim.execute(0.5, "Up", "BUY", 100, 0.53, "recovery")     # $50 wanted
        self.assertEqual(len(sim.cap_breaches), 1)
        self.assertLessEqual(M.at_risk(sim.g()), 20.0 + 0.01)
        self.assertGreater(q, 0)
        self.assertLess(q, 100)

    def test_unlimited_logs_exposure_without_cutting(self):
        w = window([(0, 0.49, 0.50)], winner="Down")
        sim = E.WindowSim(steps_prepared(w, []), cfg(hard_cap=None), E.Run(cfg()))
        q, _ = sim.execute(0.5, "Up", "BUY", 400, 0.53, "recovery")
        self.assertEqual(q, 400)
        self.assertEqual(sim.cap_breaches, [])
        self.assertAlmostEqual(sim.max_at_risk, 400 * 0.5 + 0.07 * 400 * 0.25, places=6)
        m = V.metrics([dict(sim.settle(), buys=1)], cap=100)
        self.assertEqual(m["exposure"]["windows_over_cap"], 1)

    def test_strategy_max_stake_keeps_the_hard_cap_idle(self):
        """Recovery sized by mg_auto_next under Max stake $60 never needs the $100 independent cap."""
        w, rows = Timing()._two_sided(0)
        P = steps_prepared(w, rows, adv={0: "Up"})
        r = E.WindowSim(P, cfg(gap=0.0, startBid=30.0, target=30.0), E.Run(cfg())).run_window()
        self.assertEqual(r["cap_breaches"], 0)
        self.assertLessEqual(r["max_at_risk"], 60.0 + 0.01)


class Variants(unittest.TestCase):
    def test_no_trade_and_hold_initial(self):
        w, rows = Timing()._two_sided(0)
        v = V.variants(dict(E.LIVE, latency_ms=0))
        r0 = E.replay([steps_prepared(w, rows, adv={0: "Up"})], v["no_trade"])[0]
        self.assertEqual((r0["buys"], r0["pnl"]), (0, 0.0))
        r1 = E.replay([steps_prepared(w, rows, adv={0: "Up"})], v["hold_initial"])[0]
        self.assertEqual([e["rule"] for e in r1["events"]], ["edge"])
        self.assertTrue(set(v) >= {"unguarded", "combined_live", "unlimited_live", "guard_chop_pause"})

    def test_config_hash_changes_with_any_setting(self):
        self.assertNotEqual(E.config_hash(E.LIVE), E.config_hash(dict(E.LIVE, gap=9.0)))

    def test_no_order_path_is_importable(self):
        import sys as _s
        with self.assertRaises(RuntimeError):
            _s.modules["trade"].place
        with self.assertRaises(RuntimeError):
            _s.modules["account"].read

    def test_eighty_cent_finding_points_at_the_filter(self):
        f = D.eighty_cent_filter_finding()
        self.assertTrue(any("0.80" in s for _, s in f["lines"]))



class KalshiPort(unittest.TestCase):
    """The 15-minute port: phase constants, fee rounding, book-size fills, outcome loading, spot timing, z, DST."""

    def setUp(self):
        import kalshi as K
        self.K = K

    def kwin(self, quotes, winner="Up", sizes=None):
        q = sorted(quotes)
        sz = sizes or [(50.0, 50.0)] * len(q)
        return D.Window("kalshi", "test", START, winner, 100000.0, START * 1000, "kalshi floor_strike",
                        [int(START * 1000 + t * 1000) for t, _, _ in q], [b for _, b, _ in q], [a for _, _, a in q], "event",
                        meta={"bid_size": [x[0] for x in sz], "ask_size": [x[1] for x in sz]})

    def test_clock_patches_phases_and_restores(self):
        before = (M.SEC, M.END_SEC, M.AVG_FROM, M.REENTRY_T1, dict(M.LATE), E.END, F.END)
        with self.K.clock():
            self.assertEqual((M.SEC, M.END_SEC, M.AVG_FROM, E.END, F.END), (900, 895, 840, 895, 895))
            self.assertEqual(M.REENTRY_T1, 720)
            self.assertEqual((M.LATE["t0"], M.LATE["t1"], M.LATE["late_from"]), (180, 810, 630))
            self.assertEqual(M.CHOP_WIN, 60.0)                       # reaction times stay real seconds
        self.assertEqual(before, (M.SEC, M.END_SEC, M.AVG_FROM, M.REENTRY_T1, dict(M.LATE), E.END, F.END))

    def test_kalshi_fee_rounds_up_to_the_cent_per_order(self):
        w = self.kwin([(0, 0.48, 0.50)])
        sim = E.WindowSim(steps_prepared(w, [(1.0, 0.48, 0.50, 0.0, 0, 0)]), cfg(fill_model="book", hard_cap=None), E.Run(E.LIVE))
        q, px = sim.execute(1.0, "Up", "BUY", 10, 0.55, "test")
        self.assertEqual((q, px), (10, 0.50))
        self.assertAlmostEqual(sim.fee, 0.18)                       # 0.07 x 10 x 0.25 = 0.175 -> 0.18

    def test_book_fill_is_capped_by_displayed_size_and_none_without_size(self):
        w = self.kwin([(0, 0.48, 0.50)], sizes=[(7.0, 3.0)])
        sim = E.WindowSim(steps_prepared(w, [(1.0, 0.48, 0.50, 0.0, 0, 0)]), cfg(fill_model="book", hard_cap=None), E.Run(E.LIVE))
        self.assertEqual(sim.execute(1.0, "Up", "BUY", 10, 0.55, "t")[0], 3.0)      # yes ask size
        self.assertEqual(sim.execute(1.0, "Down", "BUY", 10, 0.55, "t")[0], 7.0)    # NO at 1 - bid matches yes bids
        self.assertEqual(sim.partials, 2)
        w2 = self.kwin([(0, 0.48, 0.50)], sizes=[(None, None)])
        sim2 = E.WindowSim(steps_prepared(w2, [(1.0, 0.48, 0.50, 0.0, 0, 0)]), cfg(fill_model="book", hard_cap=None), E.Run(E.LIVE))
        self.assertEqual(sim2.execute(1.0, "Up", "BUY", 10, 0.55, "t")[0], 0.0)

    def test_settled_loader_both_formats_and_outcomes(self):
        import gzip
        import json
        import tempfile
        d = tempfile.mkdtemp()
        a = os.path.join(d, "a.jsonl.gz")
        with gzip.open(a, "wt") as fh:
            fh.write(json.dumps({"ticker": "KXBTC15M-X1", "open_ts": START, "close_ts": START + 900, "strike": 1.0, "result": "yes", "value": "2"}) + "\n")
            fh.write(json.dumps({"ticker": "KXBTC15M-X2", "open_ts": START, "close_ts": START + 900, "strike": 1.0, "result": "", "value": None}) + "\n")
            fh.write(json.dumps({"ticker": "KXBTC15M-X3", "open_ts": START, "close_ts": START + 300, "strike": 1.0, "result": "no"}) + "\n")
            fh.write(json.dumps({"ticker": "KXETH15M-X4", "open_ts": START, "close_ts": START + 900, "strike": 1.0, "result": "no"}) + "\n")
        b = os.path.join(d, "b.json")
        with open(b, "w") as fh:
            json.dump([{"ticker": "KXBTC15M-X5", "open_time": "2026-11-19T16:00:00Z", "close_time": "2026-11-19T16:15:00Z",
                        "floor_strike": 9.5, "result": "no", "expiration_value": "9.4"}], fh)
        s = self.K.load_settled([a, b])
        self.assertEqual(sorted(s), ["KXBTC15M-X1", "KXBTC15M-X2", "KXBTC15M-X5"])   # 5-min and other series dropped
        self.assertEqual((s["KXBTC15M-X1"]["winner"], s["KXBTC15M-X2"]["winner"], s["KXBTC15M-X5"]["winner"]), ("Up", None, "Down"))
        self.assertEqual(s["KXBTC15M-X5"]["open"], START)

    def test_binance_second_is_seen_only_at_its_close(self):
        import tempfile
        import zipfile
        d = tempfile.mkdtemp()
        p = os.path.join(d, "BTCUSDT-1s-x.zip")
        with zipfile.ZipFile(p, "w") as z:
            z.writestr("x.csv", f"{START * 1000000},1,1,1,100.5,0,{START * 1000000 + 999999},0,0,0,0,0\n")
        b = self.K.load_binance_1s([p])
        self.assertIsNone(b.at(START * 1000 + 500))                  # mid-second: not yet known
        self.assertEqual(b.at(START * 1000 + 999), (START * 1000 + 999, 100.5))

    def test_z_uses_real_time_left_in_15_minutes(self):
        z = self.K._real_z(100100.0, 100000.0, 10.0, 450.0)
        sig_sec = 10.0 / 1e4 / math.sqrt(5) / math.sqrt(60)
        self.assertAlmostEqual(z, math.log(1.001) / (sig_sec * math.sqrt(900 - 450 - 40)))

    def test_advisor_scaled_clock_matches_real_z(self):
        """The 5-minute advisor called on t/3 with sigma x sqrt(3) sees (almost) the real 15-minute z."""
        t = 450.0
        f = M.strike_features(t / 3, 100100.0, 100000.0, 10.0 * math.sqrt(3))
        real = self.K._real_z(100100.0, 100000.0, 10.0, t)
        self.assertLess(abs(f["z"] - real) / real, 0.12)            # 120 s buffer on the scaled clock vs 40 s

    def test_chicago_day_follows_daylight_time(self):
        # 2026-10-15 04:30Z is Oct 14 in Chicago (CDT, UTC-5); 2026-11-15 05:30Z is Nov 14 (CST, UTC-6)
        import datetime as dt
        oct_ = int(dt.datetime(2026, 10, 15, 4, 30, tzinfo=dt.timezone.utc).timestamp())
        nov = int(dt.datetime(2026, 11, 15, 5, 30, tzinfo=dt.timezone.utc).timestamp())
        self.assertEqual(dt.date(1970, 1, 1) + dt.timedelta(E.chicago_day(oct_)), dt.date(2026, 10, 14))
        self.assertEqual(dt.date(1970, 1, 1) + dt.timedelta(E.chicago_day(nov)), dt.date(2026, 11, 14))

    def test_kalshi_study_end_to_end_on_synthetic_files(self):
        """wod.py kalshi on a tiny synthetic set: runs, tags every window kalshi, writes a run, scores only settled ones."""
        import gzip
        import json
        import tempfile
        import zipfile
        import importlib.util
        root = tempfile.mkdtemp()
        for d in ("ticks", "settled", "binance_1s"):
            os.makedirs(os.path.join(root, d))
        rnd = random.Random(5)
        t0 = START - 4 * 3600
        rows, p = [], 100000.0
        for k in range(4 * 3600 + 3 * 900 + 60):
            p += rnd.gauss(0, 3)
            o = (t0 + k) * 1000000
            rows.append(f"{o},{p},{p},{p},{p},0,{o + 999999},0,0,0,0,0")
        with zipfile.ZipFile(os.path.join(root, "binance_1s", "BTCUSDT-1s-x.zip"), "w") as z:
            z.writestr("x.csv", "\n".join(rows) + "\n")
        settled = []
        with gzip.open(os.path.join(root, "ticks", "2026-11-19.jsonl.gz"), "wt") as fh:
            for n, res in enumerate(("yes", "no", "")):
                st = START + 900 * n
                tk = f"KXBTC15M-T{n}"
                settled.append({"ticker": tk, "open_ts": st, "close_ts": st + 900, "strike": 100000.0, "result": res})
                for s_ in range(0, 900, 3):
                    mid = min(0.97, max(0.03, 0.5 + rnd.gauss(0, 0.15)))
                    fh.write(json.dumps([(st + s_) * 1000, tk, round(mid - 0.01, 2), round(mid + 0.01, 2), 40.0, 40.0]) + "\n")
        with gzip.open(os.path.join(root, "settled", "KXBTC15M.jsonl.gz"), "wt") as fh:
            for r in settled:
                fh.write(json.dumps(r) + "\n")
        spec = importlib.util.spec_from_file_location("wod_cli2", os.path.join(HERE, "wod.py"))
        wod = importlib.util.module_from_spec(spec); spec.loader.exec_module(wod)
        out = tempfile.mkdtemp()
        a = wod.parser().parse_args(["kalshi", "--kalshi", root, "--out", out, "--overlap", str(START), str(START + 3600)])
        before = (M.SEC, M.END_SEC, dict(M.LATE))
        wod.cmd_kalshi(a)
        self.assertEqual(before, (M.SEC, M.END_SEC, dict(M.LATE)))         # the clock patch never leaks
        run = [d for d in os.listdir(out) if "wod_kalshi" in d]
        self.assertEqual(len(run), 1)
        rep = json.load(open(os.path.join(out, run[0], "report.json")))
        self.assertEqual(rep["venue"], "kalshi")
        self.assertEqual(rep["tiers"]["excluded"].get("no_official_outcome"), 1)
        self.assertEqual(rep["tiers"]["exact_tick"]["windows"], 2)
        self.assertEqual(rep["exact_tick"]["no_trade"]["all"]["net_pnl"], 0)

    def test_empty_kalshi_book_ends_the_previous_quote(self):
        import gzip
        import json
        import tempfile
        d = tempfile.mkdtemp()
        f = os.path.join(d, "t.jsonl.gz")
        with gzip.open(f, "wt") as fh:
            fh.write(json.dumps([START * 1000, "KXBTC15M-E", 0.40, 0.42, 5, 5]) + "\n")
            fh.write(json.dumps([START * 1000 + 2000, "KXBTC15M-E", 0.0, 1.0, 0, 0]) + "\n")
        st = {"KXBTC15M-E": {"open": START, "close": START + 900, "strike": 1.0, "winner": "Up", "value": None}}
        w = self.K.load_windows([f], st)[0]
        self.assertEqual(w.book_at(START * 1000 + 1000)[:2], (0.40, 0.42))
        self.assertEqual(w.book_at(START * 1000 + 3000)[:2], (None, None))     # not 0.40 / 0.42 carried

    def test_open_basis_keeps_the_usdt_discount(self):
        """Binance sits ~$100 under the USD target: the basis is kept (mgauto.app_basis would drop it past $100)."""
        ticks = [(START * 1000 - 60000 + 1000 * k, 99890.0) for k in range(62)]
        self.assertAlmostEqual(self.K.basis_at_open(ticks, START * 1000, 100000.0), 110.0)
        self.assertIsNone(M.app_basis(ticks, START * 1000, 100000.0))
        self.assertIsNone(self.K.basis_at_open(ticks, START * 1000, 120000.0))        # > 1%: not a basis, a bad strike

    def test_kalshi_prepare_grid_has_no_lookahead(self):
        """Steps up to t are identical whether or not the future spot / quotes exist."""
        K = self.K
        ms = [START * 1000 - 4 * 3_600_000 + 1000 * k for k in range(4 * 3600 + 900)]
        rnd = random.Random(3)
        px, p = [], 100000.0
        for _ in ms:
            p += rnd.gauss(0, 4); px.append(p)
        full = D.Btc(ms, px)
        cut_ms = START * 1000 + 400_000
        cut = D.Btc([m for m in ms if m <= cut_ms], [x for m, x in zip(ms, px) if m <= cut_ms])
        qs = [(t, 0.45, 0.47) for t in range(0, 900, 2)]
        with K.clock():
            A = K.prepare(self.kwin(qs), full)
            B = K.prepare(self.kwin([q for q in qs if q[0] <= 400]), cut)
        for sa, sb in zip(A.steps, B.steps):
            if sa is None or sa[0] > 399:
                continue
            self.assertEqual(sa[:9], sb[:9])
        self.assertEqual(A.adv_last, 895 / 3)


if __name__ == "__main__":
    unittest.main()
