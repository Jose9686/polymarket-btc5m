"""xfollow.py: the follow-the-crossing PAPER test (the owner, 2026-11-28).

1. Crossings need the 5 bps hysteresis; wiggles on the line do not count.
2. Paper P&L: band 30-70c, fee, held to the result.
3. The runner logs each crossing with the US ask at 0 / 0.3 / 1 / 2 / 3 s and the book lag, settles from the US result,
   and the score counts only the first crossing of a window.
4. It never places an order.
"""
import json
import os
import shutil
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
import mgauto  # noqa: E402
import xfollow  # noqa: E402


class Rule(unittest.TestCase):
    def test_cross_hysteresis(self):
        c = xfollow.Cross(100000.0, H=5)
        self.assertIsNone(c.tick(100060))  # +6 bps: sets the side, no crossing yet
        self.assertIsNone(c.tick(99990))   # -1 bps: inside the band, no crossing
        self.assertIsNone(c.tick(100010))
        self.assertEqual(c.tick(99940), "Down")  # -6 bps
        self.assertIsNone(c.tick(99930))
        self.assertEqual(c.tick(100051), "Up")
        self.assertEqual(c.n, 2)

    def test_pnl(self):
        self.assertIsNone(xfollow.pnl(0.29, True))
        self.assertIsNone(xfollow.pnl(0.71, True))
        self.assertIsNone(xfollow.pnl(None, True))
        q = 10 / 0.5
        self.assertAlmostEqual(xfollow.pnl(0.5, True), q - 10 - 0.085 * q * 0.25, places=3)
        self.assertAlmostEqual(xfollow.pnl(0.5, False), -10 - 0.085 * q * 0.25, places=3)


class Clock:
    def __init__(self, t):
        self.t = t

    def __call__(self):
        return self.t


class CB:
    def __init__(self):
        self.ticks = []

    def snapshot(self, now_ms=None):
        return [x for x in self.ticks if x[0] <= now_ms]


class Relay:
    def __init__(self):
        self.book = {}

    def get(self, slug):
        return self.book.get(slug)


class Loop(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        xfollow.FILE = os.path.join(self.d, "xfollow_paper.jsonl")
        self.start = 1795600200  # a window start (multiple of 300)
        self.clock, self.cb, self.relay = Clock(self.start + 5), CB(), Relay()
        self.r = xfollow.Runner(self.relay, clock=self.clock, cb=self.cb, fetch_result=lambda slug: ("Down", 99000.0, 100000.0))
        self.r.px.target = lambda slug: 100000.0
        self.r.px._candles = lambda now: None
        self.r.px.basis[self.start] = 0.0
        self.slug = mgauto.slug_for(self.start)
        self.relay.book[self.slug] = {"bid": 0.62, "ask": 0.64}

    def tearDown(self):
        shutil.rmtree(self.d)

    def at(self, sec):
        self.clock.t = self.start + sec
        self.r.step()

    def test_crossing_logged_scored_and_settled(self):
        s0 = self.start * 1000
        self.cb.ticks = [(s0 + 4000, 100080.0), (s0 + 30000, 99930.0)]  # Up side, then crosses Down at 0:30
        self.at(29.9)
        self.assertEqual(self.r.pending, [])
        self.at(30.05)  # detected: Down ask = 1 - Up bid = 0.38
        self.assertEqual(len(self.r.pending), 1)
        self.assertEqual(self.r.pending[0]["ask"]["0.0"], 0.38)
        self.relay.book[self.slug] = {"bid": 0.50, "ask": 0.52}  # the book catches up a little
        self.at(30.4)
        self.relay.book[self.slug] = {"bid": 0.40, "ask": 0.42}  # Up mid 41c: Down now ahead -> lag
        self.at(31.1)
        self.at(32.1)
        self.at(33.1)
        evs = xfollow.events()
        self.assertEqual(len(evs), 1)
        e = evs[0]
        self.assertEqual((e["n"], e["side"], e["t"]), (1, "Down", 30.0))
        self.assertEqual(e["ask"]["0.3"], 0.5)
        self.assertEqual(e["ask"]["1.0"], 0.6)
        self.assertEqual(e["lag_ms"], 1100)
        self.assertTrue(e["bet"])
        self.at(321)  # window over + 20 s: settle from the US result (Down)
        evs = xfollow.events()
        self.assertEqual([e["ev"] for e in evs][1:], ["result", "window"])
        sc = xfollow.score(evs)
        self.assertEqual(sc["by_delay"]["1.0"]["bets"], 1)
        self.assertGreater(sc["by_delay"]["1.0"]["net"], 0)
        self.assertEqual(sc["by_delay"]["0.0"]["won"], 1)
        self.assertEqual(sc["book_lag_ms_median"], 1100)

    def test_window_record_and_status(self):
        s0 = self.start * 1000
        self.cb.ticks = [(s0 + 4000, 100020.0), (s0 + 30000, 99990.0)]  # inside 5 bps: no crossing
        self.at(31)
        st = self.r.status
        self.assertEqual((st["windows_watched"], st["ticks"], st["max_abs_lead_bps"]), (1, 2, 2.0))
        self.r.px.basis[self.start + 300] = 0.0
        self.at(301)  # next window opens: the old one is logged with 0 crossings
        evs = [e for e in xfollow.events() if e["ev"] == "window"]
        self.assertEqual(len(evs), 1)
        self.assertEqual((evs[0]["crossings"], evs[0]["ticks"]), (0, 2))
        sc = xfollow.score(xfollow.events())
        self.assertEqual((sc["windows_logged"], sc["windows_with_crossing"]), (1, 0))

    def test_only_first_crossing_scores(self):
        evs = [{"ev": "cross", "slug": "s", "n": 1, "side": "Up", "t": 40, "ask": {"1.0": 0.5}},
               {"ev": "cross", "slug": "s", "n": 2, "side": "Down", "t": 80, "ask": {"1.0": 0.5}},
               {"ev": "cross", "slug": "u", "n": 1, "side": "Up", "t": 290, "ask": {"1.0": 0.5}},  # after 4:45
               {"ev": "result", "slug": "s", "winner": "Up"}, {"ev": "result", "slug": "u", "winner": "Up"}]
        sc = xfollow.score(evs)
        self.assertEqual(sc["by_delay"]["1.0"]["bets"], 1)
        self.assertEqual(sc["by_delay"]["1.0"]["won"], 1)

    def test_never_orders(self):
        with open(os.path.join(HERE, "xfollow.py")) as f:
            src = f.read()
        self.assertNotIn("import trade", src)
        self.assertNotIn("place(", src)


if __name__ == "__main__":
    unittest.main()
