import os, sys, threading, unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import autotune  # noqa: E402
import mgauto as M  # noqa: E402


class FakeAuto:
    def __init__(self):
        self.ticks, self.basis = [], {}


def window(start, winner="Up", up_ask=0.80):
    """A finished window: Up leads all the way at a steady price."""
    steps = []
    rows, qt = [], []
    for k in range(1, int(295 / autotune.STEP) + 1):
        t = k * autotune.STEP
        ms = start * 1000 + int(t * 1000)
        rows.append((ms, up_ask - 0.01, up_ask)); qt.append(ms)
        steps.append((t, up_ask - 0.01, up_ask, None, None, 0.0, 0.6, 1.2, 8.0))
    return {"start": start, "strike": 100000.0, "rows": rows, "qt": qt, "steps": steps, "odds": [], "winner": winner, "basis": 0.0}


class TuneTest(unittest.TestCase):
    def tuner_with(self, n, first=1795800000):
        tu = autotune.Tuner(M)
        for i in range(n):
            st = first + i * M.SEC
            tu.win[st] = window(st)
        return tu

    def test_waits_for_enough_windows(self):
        tu = self.tuner_with(3)
        saved = []
        tu.maybe_tune({"mg_gap": 5.0, "mg_dwell": 7.0}, 1795800000 + 10 * M.SEC, saved.append)
        self.assertFalse(saved)
        self.assertIn("3 of 5 windows", tu.status)

    def test_only_every_fifth_window_and_once(self):
        tu = self.tuner_with(6)
        calls = []
        tu.pick = lambda s, ws: (calls.append(len(ws)) or ((3.0, 4.0), {(3.0, 4.0): 1.0, (5.0, 7.0): 0.5}, (5.0, 7.0)))
        saved = []
        s = {"mg_gap": 5.0, "mg_dwell": 7.0}
        not5 = 1795800000 + M.SEC  # window number not a multiple of 5
        while not5 // M.SEC % 5 == 0:
            not5 += M.SEC
        tu.maybe_tune(s, not5, saved.append)
        self.assertEqual(calls, [])
        at5 = not5
        while at5 // M.SEC % 5:
            at5 += M.SEC
        tu.maybe_tune(s, at5, saved.append)
        for th in threading.enumerate():
            if th.name == "autotune":
                th.join(5)
        tu.maybe_tune(s, at5, saved.append)  # same window again: no second pick
        self.assertEqual(calls, [6])
        self.assertEqual(saved, [{"mg_gap": 3.0, "mg_dwell": 4.0}])
        self.assertIn("Wait 3 s / Hold 4 s", tu.status)

    def test_switch_off(self):
        tu = self.tuner_with(6)
        tu.pick = lambda s, ws: self.fail("should not pick")
        tu.maybe_tune({"mg_tune": False}, 1795800000 // (5 * M.SEC) * 5 * M.SEC + 5 * M.SEC, lambda x: None)

    def test_pick_runs_the_replay_and_keeps_current_on_ties(self):
        tu = self.tuner_with(6)
        best, res, cur = tu.pick({"mg_gap": 5.0, "mg_dwell": 7.0, "mg_start": 2.0, "mg_goal": 2.0, "mg_max": 40.0}, tu.done())
        self.assertEqual(len(res), len(autotune.WAITS) * len(autotune.HOLDS))
        self.assertEqual(cur, (5.0, 7.0))
        top = max(round(v, 2) for v in res.values())
        if round(res[cur], 2) == top:
            self.assertEqual(best, cur)

    def test_sparse_window_is_filled_forward(self):
        tu = autotune.Tuner(M)
        w = window(1795800000)
        w["steps"] = [s if i % 3 == 0 else None for i, s in enumerate(w["steps"])]  # a slow loop: 1 slot in 3
        tu.win[w["start"]] = w
        ws = tu.done()
        self.assertEqual(len(ws), 1)
        self.assertTrue(all(s is not None for s in ws[0]["steps"]))
        self.assertAlmostEqual(ws[0]["steps"][1][0], 2 * autotune.STEP)
        self.assertIn("1 recorded, 1 settled", tu.seen())

    def test_failure_leaves_boxes(self):
        tu = self.tuner_with(6)
        def boom(s, ws):
            raise ValueError("x")
        tu.pick = boom
        saved = []
        tu._tune({}, [], saved.append)
        self.assertFalse(saved)
        self.assertIn("failed", tu.status)
        self.assertFalse(tu.busy)

    def test_record_and_settle(self):
        tu = autotune.Tuner(M)
        a = FakeAuto()
        st = 1795800000
        inp = {"bidUp": 0.6, "askUp": 0.62, "price": 100010.0, "strike": 100000.0, "sig5": 8.0, "price60": None, "minutes": [], "closes30": []}
        for k in range(1, 9):
            tu.record(a, st, st + k * 0.25, dict(inp, t=k * 0.25))
        w = tu.win[st]
        self.assertEqual(sum(x is not None for x in w["steps"]), 8)
        self.assertEqual(len(w["rows"]), 8)
        a.ticks = [((st + 240 + i) * 1000, 100020.0) for i in range(61)]
        tu.finish(a, st + M.SEC + 2)
        self.assertEqual(w["winner"], "Up")


if __name__ == "__main__":
    unittest.main()
