"""Double down on paper (ddown.py): the rule's gates, and that a bet lands only in the paper book and never sends an order."""
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import ddown, journal, trade  # noqa: E402

SLUG = "cpc-btc-updown-5m-2026-12-08-2200z"
START = 1796767200
NOW = START + 150.0
P = {"stake": 1.0, "lead": 15.0, "lo": 0.90, "hi": 0.95}


class Rule(unittest.TestCase):
    def test_second_bet_on_our_side_when_it_goes_our_way(self):
        self.assertEqual(ddown.signal(150, 20.0, 0.93, 0.08, ("Up", NOW - 60), NOW, P)[0], "Up")
        self.assertEqual(ddown.signal(150, -20.0, 0.08, 0.93, ("Down", NOW - 60), NOW, P)[0], "Down")

    def test_each_gate_holds_it(self):
        g = lambda *a: ddown.signal(*a)[1]
        self.assertIn("starts at 2:00", g(100, 20.0, 0.93, 0.08, ("Up", NOW - 60), NOW, P))
        self.assertIn("ended", g(290, 20.0, 0.93, 0.08, ("Up", NOW - 60), NOW, P))
        self.assertIn("holds nothing", g(150, 20.0, 0.93, 0.08, None, NOW, P))
        self.assertIn("under 5 s old", g(150, 20.0, 0.93, 0.08, ("Up", NOW - 2), NOW, P))
        self.assertIn("needs 15", g(150, 10.0, 0.93, 0.08, ("Up", NOW - 60), NOW, P))
        self.assertIn("needs 15", g(150, -20.0, 0.93, 0.08, ("Up", NOW - 60), NOW, P))  # going the other way
        self.assertIn("needs 90-95c", g(150, 20.0, 0.97, 0.04, ("Up", NOW - 60), NOW, P))
        self.assertIn("needs 90-95c", g(150, 20.0, 0.80, 0.21, ("Up", NOW - 60), NOW, P))
        self.assertIsNone(ddown.signal(150, 20.0, 0.08, 0.93, ("Up", NOW - 60), NOW, P)[0])  # never the other side

    def test_params_fall_back_when_out_of_range(self):
        self.assertEqual(ddown.params({}), P)
        self.assertEqual(ddown.params({"dd_lo": 96, "dd_hi": 60, "dd_lead": 500, "dd_stake": 0}), P)
        self.assertEqual(ddown.params({"dd_lo": 60, "dd_hi": 99, "dd_lead": 10, "dd_stake": 5}), {"stake": 5.0, "lead": 10.0, "lo": 0.60, "hi": 0.99})


class PaperOnly(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.ps = [mock.patch.object(trade, "SETTINGS_FILE", os.path.join(self.d, "t.json")), mock.patch.object(journal, "FILE", os.path.join(self.d, "j.jsonl")),
                   mock.patch.object(trade, "fetch_meta", return_value=(0.01, 0.01)), mock.patch.object(trade, "fetch_book", return_value=([(0.92, 500)], [(0.93, 500)])),
                   mock.patch.object(trade, "fetch_top", return_value=(0.92, 0.93)), mock.patch.object(trade, "PAPER_LATENCY", 0.0), mock.patch.object(trade, "LIVE_TOP", None),
                   mock.patch.object(trade, "_post", side_effect=AssertionError("double down must never send an order")),
                   mock.patch.object(trade, "place", side_effect=AssertionError("double down must never call place")), mock.patch("time.time", return_value=NOW)]
        for p in self.ps:
            p.start()
        trade.save_settings({"paper_exec": "optimistic", "live": True, "mg_paper": False})

    def tearDown(self):
        for p in reversed(self.ps):
            p.stop()

    def runner(self, clk, ask_up=0.93, price=47100.0):
        r = ddown.Runner(clock=lambda: clk[0])
        r.px = mock.Mock(basis={START: 1})
        r.px.inputs = lambda st, now: (SLUG, {"t": now - st, "price": price, "strike": 47000.0, "askUp": ask_up, "askDown": round(1.01 - ask_up, 2)})
        return r

    def test_off_by_default(self):
        self.assertFalse(trade.settings()["dd_paper"])
        clk = [NOW]
        r = self.runner(clk)
        journal.add_fill("real", "martingale", SLUG, "Up", "BUY", 2.0, 0.5, 1.0, 0.02, oid="a1", auto=True)
        r.step()
        self.assertEqual(r.status["why"], "double down is OFF")
        self.assertFalse(ddown.has_bet(SLUG))

    def test_no_bet_without_autos_bet_and_none_on_s2s(self):
        trade.save_settings({"dd_paper": True})
        clk = [NOW]
        r = self.runner(clk)
        r.step()
        self.assertIn("holds nothing", r.status["why"])
        journal.add_fill("real", "s2", SLUG, "Up", "BUY", 2.0, 0.96, 1.92, 0.01, oid="s1", auto=True)
        clk[0] = NOW + 5
        r.step()
        self.assertIn("holds nothing", r.status["why"])
        self.assertFalse(ddown.has_bet(SLUG))

    def test_one_paper_bet_a_window_in_its_own_row(self):
        trade.save_settings({"dd_paper": True})
        with mock.patch("time.time", return_value=NOW - 60):
            journal.add_fill("real", "martingale", SLUG, "Up", "BUY", 2.0, 0.5, 1.0, 0.02, oid="a1", auto=True)
        clk = [NOW]
        r = self.runner(clk)
        for t in (NOW, NOW + 3, NOW + 6, NOW + 20):
            clk[0] = t
            r.step()
        fills = [e for e in journal._events() if e.get("ev") == "fill" and e.get("strategy") == "ddown"]
        self.assertEqual([(e["book"], e["side"]) for e in fills], [("paper", "Up")])
        self.assertLessEqual(fills[0]["usd"], 1.0)
        self.assertEqual(journal.BOOK, "real")
        self.assertEqual(journal.window_real(SLUG, book="real")["legs"], {"Up": 2.0})  # Auto's real maths: its own bet only
        self.assertEqual(journal.window_real(SLUG, book="paper")["n"], 0)                # and never the paper double
        self.assertEqual(journal.window_real(SLUG, book="paper", only="ddown")["n"], 1)
        self.assertIsNone(trade.paper_position(SLUG))
        rows = [b for b in journal.bets() if b["slug"] == SLUG]
        self.assertEqual(sorted((b["book"], b["strategy"]) for b in rows), [("paper", "ddown"), ("real", "martingale")])

    def test_not_when_the_window_goes_against_us(self):
        trade.save_settings({"dd_paper": True})
        with mock.patch("time.time", return_value=NOW - 60):
            journal.add_fill("real", "martingale", SLUG, "Down", "BUY", 2.0, 0.5, 1.0, 0.02, oid="a1", auto=True)
        clk = [NOW]
        r = self.runner(clk)
        r.step()
        self.assertIn("needs 15", r.status["why"])
        self.assertFalse(ddown.has_bet(SLUG))


class Calm(unittest.TestCase):
    def test_crossings_so_far(self):
        path = lambda *px: [(START + 2 + i, x) for i, x in enumerate(px)]
        self.assertEqual(ddown.crossings(path(101, 102, 103), 0.0, 100.0, START), 0)
        self.assertEqual(ddown.crossings(path(101, 99, 100, 101, 98), 0.0, 100.0, START), 3)  # exactly on the target is no side
        self.assertEqual(ddown.crossings(path(101, 99), 5.0, 100.0, START), 0)                 # the basis is added first
        self.assertIsNone(ddown.crossings([(START + 60, 101.0)], 0.0, 100.0, START))           # not watched from the start
        self.assertIsNone(ddown.crossings([], 0.0, 100.0, START))

    def test_settings(self):
        self.assertEqual((ddown.real_stake({}), ddown.real_cap({}), ddown.max_cross({})), (1.0, 10.0, 1))
        self.assertEqual((ddown.real_stake({"dd_real_stake": 1.5}), ddown.max_cross({"dd_maxcross": 0})), (1.5, 0))
        self.assertEqual((ddown.real_stake({"dd_real_stake": 50}), ddown.max_cross({"dd_maxcross": 99})), (1.0, 1))


class Real(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.placed = []
        def place(req):
            self.placed.append(req)
            return {"http": 200, "filled": req["qty"], "avg": req["limit"], "usd": round(req["qty"] * req["limit"], 2)}
        quote = lambda req, **kw: {"live": True, "tick": 0.01, "min_qty": 0.01, "plan": {"qty": 5.0, "limit": 0.94, "best": 0.93}}
        self.ps = [mock.patch.object(trade, "SETTINGS_FILE", os.path.join(self.d, "t.json")), mock.patch.object(journal, "FILE", os.path.join(self.d, "j.jsonl")),
                   mock.patch.object(trade, "_post", side_effect=AssertionError("the test must not reach the exchange")),
                   mock.patch.object(trade, "place", side_effect=place), mock.patch.object(trade, "quote", side_effect=quote),
                   mock.patch.object(trade.account, "configured", return_value=True), mock.patch("time.time", return_value=NOW)]
        for p in self.ps:
            p.start()
        trade.save_settings({"live": True, "mg_paper": False, "dd_real": True, "dd_real_stake": 1.5})
        with mock.patch("time.time", return_value=NOW - 60):
            journal.add_fill("real", "martingale", SLUG, "Up", "BUY", 2.0, 0.5, 1.0, 0.02, oid="a1", auto=True)

    def tearDown(self):
        for p in reversed(self.ps):
            p.stop()

    def runner(self, clk, path):
        r = ddown.Runner(clock=lambda: clk[0])
        r.px = mock.Mock(basis={START: 0.0}, ticks=None)
        r.px.inputs = lambda st, now: (SLUG, {"t": now - st, "price": 47100.0, "strike": 47000.0, "askUp": 0.93, "askDown": 0.08})
        r.path, r.path_start = path, START
        return r

    def test_off_by_default_and_forced_off_in_the_paper_copy(self):
        self.assertFalse(trade.DEFAULTS["dd_real"])
        self.assertFalse(trade.SHADOW_FORCE["dd_real"])

    def test_calm_window_one_real_order_of_the_stake(self):
        clk = [NOW]
        r = self.runner(clk, [(START + 1, 47050.0), (START + 100, 47100.0)])
        r.step()
        self.assertEqual(len(self.placed), 1)
        q = self.placed[0]
        self.assertEqual((q["strategy"], q["side"], q["action"], q["server"], q["limit"]), ("ddown", "Up", "BUY", True, 0.94))
        self.assertLessEqual(q["qty"] * q["limit"], 1.5 + 1e-9)
        self.assertGreater(q["qty"] * q["limit"], 1.4)
        self.assertEqual(q["ctx"]["cross"], 0)
        self.assertIn("real: bought", r.status["why"])
        clk[0] = NOW + 10
        r.step()
        self.assertEqual(len(self.placed), 1)  # one a window

    def test_choppy_window_no_real_order(self):
        clk = [NOW]
        r = self.runner(clk, [(START + 1, 47050.0), (START + 30, 46990.0), (START + 60, 47020.0), (START + 100, 47100.0)])
        r.step()
        self.assertEqual(self.placed, [])
        self.assertIn("crossed the target 2 times", r.status["why"])

    def test_window_not_watched_from_the_start_no_real_order(self):
        clk = [NOW]
        r = self.runner(clk, [(START + 90, 47100.0)])
        r.step()
        self.assertEqual(self.placed, [])
        self.assertIn("not watched from its start", r.status["why"])

    def test_server_gate(self):
        s = trade.settings()
        req = {"side": "Up", "server": True}
        ddown.check_order(req, s, 1.59, 0.94, SLUG, NOW)  # $1.49: fine
        bad = lambda rx, *a, **kw: self.assertRaisesRegex(trade.Refused, rx, ddown.check_order, *a, **kw)
        bad("over its", req, s, 2.0, 0.94, SLUG, NOW)
        bad("never pays over 96c", req, s, 1.0, 0.97, SLUG, NOW)
        bad("only the side Auto already holds", {"side": "Down", "server": True}, s, 1.0, 0.94, SLUG, NOW)
        bad("server only", {"side": "Up"}, s, 1.0, 0.94, SLUG, NOW)
        bad("between 2:00 and 4:45", req, s, 1.0, 0.94, SLUG, START + 60)
        bad("is OFF", req, {**s, "dd_real": False}, 1.0, 0.94, SLUG, NOW)
        journal.add_fill("real", "ddown", SLUG, "Up", "BUY", 1.0, 0.94, 0.94, 0.0, oid="d1", auto=True)
        bad("already bought", req, s, 1.0, 0.94, SLUG, NOW)
        self.assertEqual(journal.window_real(SLUG, book="real")["legs"], {"Up": 2.0})  # Auto's maths never counts the double down

    def test_day_cap(self):
        trade.save_settings({"dd_real_cap": 1.0})
        self.assertRaisesRegex(trade.Refused, "day cap", ddown.check_order, {"side": "Up", "server": True}, trade.settings(), 1.59, 0.94, SLUG, NOW)


if __name__ == "__main__":
    unittest.main()
