"""Deterministic tests for the live-code harness and the six-month tape replay.

    python3 -m unittest replay/wod_replay/test_live_harness.py -v
Offline, synthetic data only: no network, no key, no order.
"""
import os
import sys
import types
import unittest
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import kalshi as K  # noqa: E402
import live_harness as H  # noqa: E402

S0 = 1780300800  # 2026-06-01 08:00Z, a window start


def tape(trades, ptb=100000.0, winner="Up"):
    return H.TapeWindow(S0, ptb, winner, trades)


class TapeQuotes(unittest.TestCase):
    def test_a_print_is_seen_only_after_its_second_ends(self):
        w = tape([[S0 + 10, 0, "B", 0.55, 10.0], [S0 + 10, 0, "S", 0.53, 10.0]])
        self.assertEqual(w.top(S0 + 10.9), (None, None))
        self.assertEqual(w.top(S0 + 11.0), (0.53, 0.55))

    def test_down_prints_map_onto_the_up_book(self):
        # buying Down at 0.40 lifts the Down ask = hits the Up bid at 0.60; selling Down at 0.38 = Up ask 0.62
        w = tape([[S0 + 5, 1, "B", 0.40, 5.0], [S0 + 5, 1, "S", 0.38, 5.0]])
        b, a = w.top(S0 + 6)
        self.assertAlmostEqual(b, 0.60)
        self.assertAlmostEqual(a, 0.62)

    def test_stale_quote_is_dropped(self):
        w = tape([[S0 + 5, 0, "B", 0.55, 1.0]])
        self.assertEqual(w.top(S0 + 15.9)[1], 0.55)
        self.assertEqual(w.top(S0 + 16.5)[1], None)

    def test_crossed_prints_give_no_quote(self):
        w = tape([[S0 + 5, 0, "B", 0.50, 1.0], [S0 + 6, 0, "S", 0.58, 1.0]])
        self.assertEqual(w.top(S0 + 7), (None, None))


class TapeFills(unittest.TestCase):
    def test_fill_only_from_prints_after_arrival_at_or_inside_the_limit(self):
        w = tape([[S0 + 20, 0, "B", 0.55, 10.0],      # before arrival: never
                  [S0 + 21, 0, "B", 0.57, 10.0],      # above our 0.56 limit: never
                  [S0 + 21, 0, "B", 0.56, 4.0],       # at the limit: up to half its size
                  [S0 + 22, 0, "B", 0.54, 100.0],     # inside, next second: up to half
                  [S0 + 23, 0, "B", 0.50, 100.0]])    # two seconds later: too late
        q, px = w.fill(S0 + 20.5, "Up", "BUY", 0.56, 30.0, 0.5)
        self.assertAlmostEqual(q, 30.0)
        self.assertAlmostEqual(px, (2 * 0.56 + 28 * 0.54) / 30)

    def test_fill_ignores_the_other_side_of_the_book(self):
        w = tape([[S0 + 21, 0, "S", 0.40, 100.0]])   # a taker SELL of Up is bid-side liquidity, useless to an Up buyer
        self.assertEqual(w.fill(S0 + 20.5, "Up", "BUY", 0.56, 10.0, 0.5), (0.0, None))

    def test_down_buy_fills_against_down_prints(self):
        w = tape([[S0 + 21, 1, "B", 0.30, 10.0]])
        q, px = w.fill(S0 + 20.5, "Down", "BUY", 0.31, 3.0, 0.5)
        self.assertAlmostEqual(q, 3.0)
        self.assertAlmostEqual(px, 0.30)


class TapeLag(unittest.TestCase):
    def test_lag_moves_prints_back_to_their_match_second(self):
        w = H.TapeWindow(S0, 1.0, "Up", [[S0 + 14, 0, "B", 0.55, 10.0]], lag=4)
        self.assertEqual(w.top(S0 + 10.9)[1], None)
        self.assertEqual(w.top(S0 + 11.0)[1], 0.55)
        self.assertAlmostEqual(w.fill(S0 + 9.5, "Up", "BUY", 0.60, 2.0, 0.5)[0], 2.0)

    def test_measure_lag_finds_a_planted_delay(self):
        import gzip
        import json
        import random
        import tempfile
        rnd = random.Random(7)
        t0, t1 = S0 - 600, S0 + 3 * 300
        ms, px, p = [], [], 100000.0
        for s in range(t0, t1):
            p += rnd.gauss(0, 5)
            ms.append(s * 1000 + 999)
            px.append(p)
        btc = K.Btc(ms, px, source="synthetic")
        by_s = {(m - 999) // 1000: v for m, v in zip(ms, px)}
        d = tempfile.mkdtemp()
        fn = os.path.join(d, "day.jsonl.gz")
        with gzip.open(fn, "wt") as fh:
            for k in range(3):
                st = S0 + 300 * k
                tr = []
                for s in range(st, st + 300):
                    up = 0.5 + (by_s[s - 3] - by_s[st]) / 400.0   # the tape repeats BTC 3 s late
                    tr.append([s, 0, "B", round(min(0.99, max(0.01, up)), 4), 5.0])
                fh.write(json.dumps({"s": st, "t": tr}) + "\n")
        lag, table = H.measure_lag(fn, btc)
        self.assertEqual(lag, 3)


class Isolation(unittest.TestCase):
    def test_no_network_and_no_key(self):
        H.install()
        with self.assertRaises(Exception):
            urllib.request.urlopen("https://example.com")
        with self.assertRaises(Exception):
            H.ACCOUNT._load()
        with self.assertRaises(Exception):
            H.ACCOUNT.sign("GET", "/x")


def _fake_sim(fills, start=S0, now=S0 + 250, btc=100005.0):
    sim = types.SimpleNamespace()
    sim.events = [{"ev": "fill", "book": "real", "slug": "s", "action": "BUY", "side": sd, "strategy": "martingale"}
                  for sd in fills]
    sim.win = types.SimpleNamespace(start=start, ptb=100000.0)
    sim.spot = types.SimpleNamespace(ticks=lambda now_ms, back: [(now_ms, btc)])
    H.CLOCK.now = now
    return sim


class Variants(unittest.TestCase):
    def test_first_switch_allowed_second_refused(self):
        req = {"slug": "s", "strategy": "martingale"}
        self.assertIsNone(H.veto_one_switch(_fake_sim(["Up"]), req, "Down", "BUY"))
        self.assertIsNotNone(H.veto_one_switch(_fake_sim(["Up", "Down"]), req, "Up", "BUY"))
        self.assertIsNone(H.veto_one_switch(_fake_sim(["Up", "Down"]), req, "Down", "BUY"))   # adding to our side
        self.assertIsNone(H.veto_one_switch(_fake_sim(["Up", "Down"]), req, "Up", "SELL"))
        self.assertIsNone(H.veto_one_switch(_fake_sim(["Up", "Down"]), {"slug": "s", "strategy": "s2"}, "Up", "BUY"))

    def test_late_switch_refused_only_near_the_target(self):
        req = {"slug": "s", "strategy": "martingale"}
        near = _fake_sim(["Up"], now=S0 + 250, btc=100005.0)       # 0.5 bps from the target at 4:10
        self.assertIsNotNone(H.veto_no_late_near(near, req, "Down", "BUY"))
        far = _fake_sim(["Up"], now=S0 + 250, btc=100200.0)        # 20 bps away
        self.assertIsNone(H.veto_no_late_near(far, req, "Down", "BUY"))
        early = _fake_sim(["Up"], now=S0 + 200, btc=100005.0)      # 3:20, before the late rule
        self.assertIsNone(H.veto_no_late_near(early, req, "Down", "BUY"))


def _btc(t0, t1, p0=100000.0, drift=0.05):
    ms, px = [], []
    for i, s in enumerate(range(t0, t1)):
        ms.append(s * 1000 + 999)
        px.append(p0 + drift * i + (7.0 if i % 40 < 20 else -7.0))
    return K.Btc(ms, px, source="synthetic")


def _synthetic_window(start, up_win=True):
    tr = []
    for k in range(0, 300, 2):
        p = min(0.97, 0.52 + k / 700) if up_win else max(0.03, 0.48 - k / 700)
        tr.append([start + k, 0, "B", round(p + 0.01, 2), 50.0])
        tr.append([start + k + 1, 0, "S", round(p - 0.01, 2), 50.0])
    return H.TapeWindow(start, None, "Up" if up_win else "Down", tr)


class EndToEnd(unittest.TestCase):
    SETTINGS = {"live": True, "mg_auto": True, "mg_pct": True, "mg_start_pct": 1, "mg_max_pct": 20, "mg_goal_pct": 1,
                "mg_steps": 4, "s2_live": True, "s2_stake": 2, "s2_cap": 10, "daily_loss": 40, "max_usd": 60}

    def _run(self, veto=None):
        btc = _btc(S0 - 2 * 3600, S0 + 3 * 300 + 10)
        sim = H.Sim(self.SETTINGS, start_cash=384.0, veto=veto, step=1.0)
        spot = H.Spot(btc)
        sim.start(spot)
        for k in range(3):
            w = _synthetic_window(S0 + 300 * k, up_win=True)
            t = btc.window_ticks((w.start - 60) * 1000, w.start * 1000)
            w.ptb = sum(p for _, p in t) / len(t) + 3.0
            sim.run_window(w)
        return sim

    def test_runs_the_live_code_deterministically_and_cash_reconciles(self):
        a, b = self._run(), self._run()
        crash = {k: v for k, v in a.errors.items() if "Refused" not in k and not k.startswith("veto")}
        self.assertEqual(crash, {})
        self.assertEqual([r["cash"] for r in a.results], [r["cash"] for r in b.results])
        self.assertEqual(len(a.orders), len(b.orders))
        pnl = sum((r["martingale_all"]["pnl"] or 0) + (r["s2"]["pnl"] or 0) for r in a.results)
        self.assertAlmostEqual(a.results[-1]["cash"], round(384.0 + pnl, 2), delta=0.05)


if __name__ == "__main__":
    unittest.main()
