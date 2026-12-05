"""patterns.py: python3 -m unittest app/tests/test_patterns.py"""
import os
import random
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import patterns  # noqa: E402
import predlog  # noqa: E402

SIG = 10.0  # bp per 5 minutes; at $60,000 one 15 s bar's expected move s = 60000 * 10e-4 * sqrt(15/300) = $13.4
P0 = 60000.0
S = patterns.bar_move(P0, SIG)


def bars(closes):
    out, t = [], 1795090000
    prev = closes[0]
    for c in closes:
        out.append({"t": t, "o": prev, "h": max(prev, c), "l": min(prev, c), "c": c})
        prev, t = c, t + 15
    return out


def path(*moves):
    """moves in units of s, one per bar, from P0"""
    xs, p = [], P0
    for m in moves:
        p += m * S
        xs.append(p)
    return xs


class Detect(unittest.TestCase):
    def test_breakout_and_breakdown(self):
        flat = [0.2, -0.2] * 7
        self.assertIn("breakout_up", patterns.detect(bars(path(*flat, 2.0)), SIG))
        self.assertIn("breakdown", patterns.detect(bars(path(*flat, -2.0)), SIG))
        self.assertEqual(patterns.detect(bars(path(*flat, 0.1)), SIG), [])

    def test_double_top_and_bottom(self):
        top = [0.5] * 4 + [1.0, -1, -1, -0.5, 0.5, 1, 1.0, -1, -1, -0.4]  # peak, dip 2.5 s, same peak, back to just above the dip
        got = patterns.detect(bars(path(*top, -1.6)), SIG)
        self.assertIn("double_top", got, got)
        bot = [-m for m in top]
        self.assertIn("double_bottom", patterns.detect(bars(path(*bot, 1.6)), SIG))

    def test_flags(self):
        bull = [0.1, -0.1] * 4 + [1.2] * 5 + [-0.2, 0.1, -0.2, 0.1]  # pole of 6 s, tight flag
        got = patterns.detect(bars(path(*bull, 1.0)), SIG)
        self.assertIn("bull_flag", got, got)
        bear = [-m for m in bull]
        self.assertIn("bear_flag", patterns.detect(bars(path(*bear, -1.0)), SIG))

    def test_head_and_shoulders(self):
        legs = [0.1, -0.1] * 2 + [-1, -1, 1, 1, -2, -2, 2, 2, -1, -1, 1, 1]  # shoulder -2 s, head -4 s, shoulder -2 s
        got = patterns.detect(bars(path(*legs, 0.6)), SIG)
        self.assertIn("inv_head_shoulders", got, got)
        got = patterns.detect(bars(path(*[-m for m in legs], -0.6)), SIG)
        self.assertIn("head_shoulders", got, got)
        self.assertNotIn("inv_head_shoulders", patterns.detect(bars(path(*legs, -0.2)), SIG), "no break, no pattern")

    def test_triangles(self):
        base = [-3, -3, -3, -1, 0, -2, -1, 0, -1.2, -0.5, 0, -0.8, -0.4, 0]  # flat top at 0, lows -3 then -1.2
        got = patterns.detect(bars([P0 + x * S for x in base + [0.5]]), SIG)
        self.assertIn("asc_triangle", got, got)
        got = patterns.detect(bars([P0 - x * S for x in base + [0.5]]), SIG)
        self.assertIn("desc_triangle", got, got)

    def test_engulfing(self):
        fall = [0] * 8 + [-0.5, -1, -1.5, -2, -2.6]
        got = patterns.detect(bars([P0 + x * S for x in fall + [-1.3]]), SIG)
        self.assertIn("bull_engulf", got, got)
        got = patterns.detect(bars([P0 - x * S for x in fall + [-1.3]]), SIG)
        self.assertIn("bear_engulf", got, got)

    def test_three_soldiers_and_crows(self):
        up = [0.1, -0.1] * 6 + [0.5, 1.1, 1.1]
        got = patterns.detect(bars(path(*up, 1.1)), SIG)
        self.assertIn("three_soldiers", got, got)
        self.assertIn("three_crows", patterns.detect(bars(path(*[-m for m in up], -1.1)), SIG))
        self.assertNotIn("three_soldiers", patterns.detect(bars(path(*up, 1.1, 1.1)), SIG), "a fourth bar is not a new pattern")

    def test_v_bottom_and_top(self):
        v = [0.1, -0.1] * 4 + [-1] * 5 + [2]
        got = patterns.detect(bars(path(*v, 2)), SIG)
        self.assertIn("v_bottom", got, got)
        self.assertIn("v_top", patterns.detect(bars(path(*[-m for m in v], -2)), SIG))

    def test_every_pattern_has_a_label_and_side(self):
        self.assertEqual(set(patterns.NAMES), set(patterns.LABEL))
        self.assertEqual(len(patterns.NAMES), 16)

    def test_random_walk_is_mostly_quiet(self):
        rnd = random.Random(3)
        n = hits = 0
        p = [P0]
        for _ in range(4000):
            p.append(p[-1] + rnd.gauss(0, S))
        b = bars(p)
        for i in range(30, len(b)):
            n += 1
            hits += bool(patterns.detect(b[i - 30:i + 1], SIG))
        self.assertLess(hits / n, 0.2, f"{hits} of {n} bars flagged")  # 16 patterns; measured 16.6% on this walk

    def test_bars_from_samples(self):
        b = patterns.bars_from([(100.0, 1), (101, 3), (114, 2), (115, 5), (131, 9)], now=131)
        self.assertEqual(b, [{"t": 90, "o": 1, "h": 3, "l": 1, "c": 3}, {"t": 105, "o": 2, "h": 5, "l": 2, "c": 5}])


class Gate(unittest.TestCase):
    def test_only_a_proven_pattern_moves_the_odds(self):
        rnd = random.Random(1)
        useful = [(0.5, "Up", "Up" if rnd.random() < 0.7 else "Down") for _ in range(150)]  # 70% right where the model says 50/50
        useless = [(0.5, "Up", "Up" if rnd.random() < 0.5 else "Down") for _ in range(150)]
        w, gain = patterns.weight(useful)
        self.assertGreater(w, 0.5)
        self.assertGreater(gain, patterns.MIN_GAIN)
        w2, gain2 = patterns.weight(useless)
        self.assertLess(gain2, patterns.MIN_GAIN)
        rows = [{"start": i, "winner": win, "pats": [{"name": "bull_flag", "dir": d, "at": 60, "pUp": p, "poly": 0.5}]} for i, (p, d, win) in enumerate(useful)]
        st = predlog.pattern_stats(rows)
        self.assertTrue(st["bull_flag"]["active"])
        self.assertFalse(st["double_top"]["active"])
        self.assertFalse(predlog.pattern_stats(rows[:50])["bull_flag"]["active"], "50 detections is too few")
        self.assertAlmostEqual(patterns.shifted(0.5, w, "Up"), 1 / (1 + 2.718281828 ** -w), places=6)


if __name__ == "__main__":
    unittest.main()
