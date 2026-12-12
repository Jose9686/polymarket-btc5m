"""Chop score (chopscore.py) and the live recorder (chop.py): the maths, no hindsight, and one record per window."""
import json
import math
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import chop, chopscore as cs  # noqa: E402

START = 1796767200  # a window start (multiple of 300)


def run(n, f):
    return [f(i) for i in range(n)]


class Score(unittest.TestCase):
    def test_straight_run_is_1_and_saw_is_5(self):
        straight = run(301, lambda i: 90000 + i * 0.5)
        saw = run(301, lambda i: 90000 + (5 if (i // 10) % 2 else -5))
        self.assertAlmostEqual(cs.efficiency(straight), 1.0)
        self.assertEqual(cs.chop_of(cs.efficiency(straight)), 1)
        self.assertLess(cs.efficiency(saw), 0.05)
        self.assertEqual(cs.chop_of(cs.efficiency(saw)), 5)
        self.assertEqual(cs.kind_of(1, 30.0), "trend up")
        self.assertEqual(cs.kind_of(2, -30.0), "trend down")
        self.assertEqual(cs.kind_of(1, 1.0), "mixed")  # straight but going nowhere much
        self.assertEqual(cs.kind_of(5, 30.0), "choppy")

    def test_quintiles_cover_1_to_5(self):
        cuts = cs.CUTS["er"]
        self.assertEqual(cuts, sorted(cuts))
        self.assertEqual([cs.chop_of(x) for x in (0.0, cuts[0] + 1e-6, cuts[1] + 1e-6, cuts[2] + 1e-6, cuts[3] + 1e-6)], [5, 4, 3, 2, 1])
        self.assertEqual([cs.vol_of(x) for x in (0.0, 99.0)], [1, 5])

    def test_crossings_use_2_bps_hysteresis(self):
        k = 100000.0
        wiggle = [k, k * 1.0001, k * 0.9999, k * 1.0001]  # 1 bp each side: not a crossing
        self.assertEqual(cs.crossings(wiggle, k), 0)
        self.assertEqual(cs.crossings([k, k * 1.0003, k, k * 0.9997, k * 1.0003], k), 2)

    def test_warming_up_says_none(self):
        s = cs.snapshot(run(100, lambda i: 90000.0))
        self.assertIsNone(s["chop"])
        self.assertIsNone(s["vol"])

    def test_vol_week_ranks_against_the_week(self):
        week = [0.1 * i for i in range(1, 201)]  # 0.1 .. 20
        self.assertEqual(cs.rank5(0.05, week), 1)
        self.assertEqual(cs.rank5(19.9, week), 5)
        self.assertEqual(cs.rank5(10.05, week), 3)
        self.assertIsNone(cs.rank5(1.0, week[:50]))  # under a day of windows: no week score

    def test_snapshot_fields(self):
        trail = run(301, lambda i: 90000 + i * 0.5)
        s = cs.snapshot(trail, window=[90100.0, 90150.0, 90120.0], strike=90100.0, hour_ago=90000.0)
        self.assertEqual(s["chop"], 1)
        self.assertEqual(s["kind"], "trend up")
        self.assertAlmostEqual(s["move5_bps"], 150 / 90000 * 1e4, places=1)
        self.assertEqual(s["cross"], 0)
        self.assertAlmostEqual(s["range_bps"], 50 / 90100 * 1e4, places=1)
        self.assertAlmostEqual(s["trend1h_bps"], 150 / 90000 * 1e4, places=1)


class FakePx:
    def __init__(self):
        self.ticks, self.candles = [], []
        self.target_calls = 0

    def feed(self):
        pass

    def target(self, slug):
        self.target_calls += 1
        return 90000.0


class Recorder(unittest.TestCase):
    def test_one_record_per_window_no_hindsight(self):
        clock = [START - 400.0]
        px = FakePx()
        d = tempfile.mkdtemp()
        r = chop.Recorder(d, clock=lambda: clock[0], px=px)
        price = lambda t: 90000 + 20 * math.sin(t / 7.0)  # a saw around the target
        while clock[0] < START + 305:
            px.ticks = [(int(clock[0] * 1000), price(clock[0]))]
            r.step()
            clock[0] += 0.5
        lines = [json.loads(x) for x in open(os.path.join(d, chop.FILE))]
        self.assertEqual([x["start"] for x in lines], [START - 600, START - 300, START])  # partial, then two full windows
        w = lines[-1]
        self.assertEqual(w["seen_from"], 0)
        for k in ("open", "t60", "t120", "t180", "t240", "end"):
            self.assertIn(k, w)
        self.assertNotIn("open", lines[0])  # watching began mid-window: no open readout
        self.assertIsNone(lines[1]["open"]["chop"])  # only 100 s of history at its 0:00: warming up, no score
        self.assertIsNotNone(w["open"]["chop"])
        self.assertEqual(w["strike_src"], "polymarket us")
        self.assertGreaterEqual(w["end"]["cross"], 3)
        self.assertGreaterEqual(w["end"]["chop"], 4)
        self.assertLessEqual(w["t60"]["cross"], w["t240"]["cross"])  # crossings only grow: each readout sees the past only
        self.assertEqual(w["open"]["cross"], 0)
        st = chop.status() if chop.REC else None
        self.assertIsNone(st)  # no global recorder in the test
        self.assertEqual(r.now["slug"], chop.mgauto.slug_for(START + 300))
        self.assertEqual(r.now["recent"][-1]["start"], START)
        r2 = chop.Recorder(d, clock=lambda: clock[0], px=FakePx())  # a restart reads the week back from the file
        self.assertEqual([s for s, _ in r2.week], [START - 300, START] if lines[1]["open"]["vol_bps"] is not None else [START])

    def test_no_target_falls_back_to_btc_at_start(self):
        clock = [START - 1.0]
        px = FakePx()
        px.target = lambda slug: None
        r = chop.Recorder(None, clock=lambda: clock[0], px=px)
        while clock[0] < START + 30:
            px.ticks = [(int(clock[0] * 1000), 90000.0 + clock[0] - START)]
            r.step()
            clock[0] += 1.0
        self.assertEqual(r.cur["strike_src"], "btc at start (no target)")
        self.assertEqual(r.cur["strike"], 90000.0)


if __name__ == "__main__":
    unittest.main()
