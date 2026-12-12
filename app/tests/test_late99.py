"""late99 on paper (late99.py): the rule's gates, and that a bet lands only in the paper book and never sends an order."""
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import journal, late99, trade  # noqa: E402

SLUG = "cpc-btc-updown-5m-2026-12-08-2200z"
NOW = 1796767200 + 250.0


def hist(up=0.97, dn=0.04):
    return [(NOW - 31, up, dn), (NOW - 1, 0.98, 0.03)]


class Rule(unittest.TestCase):
    def test_buys_the_late_sure_favourite(self):
        side, why = late99.signal(250, 12.0, 0.98, 0.03, hist(), NOW)
        self.assertEqual(side, "Up")
        side, _ = late99.signal(250, -12.0, 0.03, 0.98, [(NOW - 31, 0.04, 0.97)], NOW)
        self.assertEqual(side, "Down")

    def test_each_gate_holds_it(self):
        self.assertIn("starts at 4:00", late99.signal(239, 12.0, 0.98, 0.03, hist(), NOW)[1])
        self.assertIn("needs 97-99c", late99.signal(250, 12.0, 0.96, 0.05, hist(), NOW)[1])
        self.assertIn("30 s ago, needs 96c", late99.signal(250, 12.0, 0.98, 0.03, hist(up=0.90), NOW)[1])
        self.assertIn("no ask from 30 s ago", late99.signal(250, 12.0, 0.98, 0.03, [(NOW - 5, 0.98, 0.03)], NOW)[1])
        self.assertIn("needs 10.8", late99.signal(250, 10.0, 0.98, 0.03, hist(), NOW)[1])  # 0.216 x 50 s left
        self.assertIn("ended", late99.signal(295, 12.0, 0.98, 0.03, hist(), NOW)[1])
        self.assertIsNone(late99.signal(250, -12.0, 0.98, 0.03, hist(), NOW)[0])  # BTC is on the other side of the target


    def test_from_95c_with_the_switch(self):  # the owner 2026-12-10 02:03Z "95-99 ... in mine too" (l99_from95, off until switched on)
        h = [(NOW - 31, 0.94, 0.07), (NOW - 1, 0.95, 0.06)]
        self.assertIn("needs 97-99c", late99.signal(250, 12.0, 0.95, 0.06, h, NOW)[1])
        self.assertIn("needs 97-99c", late99.signal(250, 12.0, 0.95, 0.06, h, NOW, {"l99_from95": False})[1])
        self.assertEqual(late99.signal(250, 12.0, 0.95, 0.06, h, NOW, {"l99_from95": True})[0], "Up")
        self.assertIn("needs 95-99c", late99.signal(250, 12.0, 0.94, 0.07, h, NOW, {"l99_from95": True})[1])
        self.assertIn("30 s ago, needs 94c", late99.signal(250, 12.0, 0.95, 0.06, [(NOW - 31, 0.90, 0.11)], NOW, {"l99_from95": True})[1])
        self.assertIn("needs 10.8", late99.signal(250, 10.0, 0.95, 0.06, h, NOW, {"l99_from95": True})[1])  # the lead gate is unchanged


class PaperOnly(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.ps = [mock.patch.object(trade, "SETTINGS_FILE", os.path.join(self.d, "t.json")), mock.patch.object(journal, "FILE", os.path.join(self.d, "j.jsonl")),
                   mock.patch.object(trade, "fetch_meta", return_value=(0.01, 1.0)), mock.patch.object(trade, "fetch_book", return_value=([(0.97, 500)], [(0.98, 500)])),
                   mock.patch.object(trade, "fetch_top", return_value=(0.97, 0.98)), mock.patch.object(trade, "PAPER_LATENCY", 0.0), mock.patch.object(trade, "LIVE_TOP", None),
                   mock.patch.object(trade, "_post", side_effect=AssertionError("late99 must never send an order")),
                   mock.patch.object(trade, "place", side_effect=AssertionError("late99 must never call place")), mock.patch("time.time", return_value=NOW)]
        for p in self.ps:
            p.start()
        trade.save_settings({"paper_exec": "optimistic", "live": True, "mg_paper": False})

    def tearDown(self):
        for p in reversed(self.ps):
            p.stop()

    def test_a_bet_lands_in_the_paper_book_as_its_own_row(self):
        r = late99.Runner(clock=lambda: NOW)
        out = r.fill(SLUG, "Up", 60.0, NOW, {"t": 250})
        self.assertEqual(out["filled"], 60.0)  # $60 at a 99c limit = 60 shares, filled at the 98c offer
        self.assertAlmostEqual(out["avg"], 0.98)
        self.assertTrue(late99.has_bet(SLUG))
        self.assertEqual(journal.BOOK, "real")  # the real book stays the live one
        self.assertEqual(journal.window_real(SLUG, book="real", exclude=())["n"], 0)
        self.assertEqual(journal.window_real(SLUG, book="paper")["n"], 0)  # Auto's paper maths never count it
        self.assertEqual(journal.window_real(SLUG, book="paper", only="late99")["legs"], {"Up": 60.0})
        self.assertIsNone(trade.paper_position(SLUG))

    def test_the_loop_bets_once_a_window(self):
        trade.save_settings({"l99_paper": True})
        clk = [NOW - 40]
        r = late99.Runner(clock=lambda: clk[0])
        start = int(NOW // 300 * 300)
        r.px = mock.Mock(basis={start: 1})
        r.px.inputs = lambda st, now: (SLUG, {"t": now - st, "price": 47100.0, "strike": 47000.0, "askUp": 0.98, "askDown": 0.03})
        for t in (NOW - 40, NOW - 20, NOW, NOW + 3, NOW + 6):
            clk[0] = t
            r.step()
        fills = [e for e in journal._events() if e.get("ev") == "fill"]
        self.assertEqual([(e["book"], e["strategy"], e["side"]) for e in fills], [("paper", "late99", "Up")])
        self.assertIn("paper: bought", r.status["last"] and r.status["why"] or "")

    def test_off_by_default(self):
        self.assertFalse(trade.settings()["l99_paper"])
        r = late99.Runner(clock=lambda: NOW)
        with mock.patch.object(r, "fill", side_effect=AssertionError("off means no bet")):
            r.step()
        self.assertEqual(r.status["why"], "late99 is OFF")


if __name__ == "__main__":
    unittest.main()


class RealGate(unittest.TestCase):
    """late99 real (the owner 2026-12-08 22:41Z): its own switch, stake, one a window and day cap, checked by the server."""

    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.ps = [mock.patch.object(trade, "SETTINGS_FILE", os.path.join(self.d, "t.json")), mock.patch.object(journal, "FILE", os.path.join(self.d, "j.jsonl")),
                   mock.patch.object(journal, "BOOK", "real")]
        for p in self.ps:
            p.start()
        trade.save_settings({"live": True, "mg_paper": False, "l99_real": True})
        self.s = trade.settings()
        self.req = {"server": True, "strategy": "late99"}

    def tearDown(self):
        for p in reversed(self.ps):
            p.stop()

    def ok(self, qty=2.0, limit=0.99, now=NOW, req=None, s=None):
        return late99.check_order(req or self.req, s or self.s, qty, limit, SLUG, now)

    def test_a_two_dollar_order_at_99c_passes(self):
        self.assertEqual(late99.real_stake(self.s), 2.0)
        self.ok()

    def test_refusals(self):
        for kw, word in (({"s": {**self.s, "l99_real": False}}, "OFF"), ({"req": {"strategy": "late99"}}, "server only"), ({"now": NOW - 30}, "4:00"),
                         ({"qty": 3.0}, "over its"), ({"limit": 1.0}, "never pays over")):
            with self.assertRaises(trade.Refused) as c:
                self.ok(**kw)
            self.assertIn(word, str(c.exception))

    def test_one_bet_a_window_and_the_day_cap(self):
        journal.add_fill("real", "late99", SLUG, "Up", "BUY", 2.0, 0.98, 1.96, 0.0, oid="x1", auto=True)
        with self.assertRaises(trade.Refused) as c:
            self.ok()
        self.assertIn("already bought", str(c.exception))
        self.assertAlmostEqual(late99.real_room(self.s, NOW), 10.0 - 1.96, places=2)  # the open bet counts at full cost
        with self.assertRaises(trade.Refused) as c:
            late99.check_order(self.req, {**self.s, "l99_real_cap": 2.0}, 2.0, 0.99, SLUG.replace("2200z", "2205z"), NOW + 300)
        self.assertIn("day cap", str(c.exception))

    def test_paper_switch_on_means_no_real_order(self):
        with mock.patch.object(journal, "BOOK", "paper"), self.assertRaises(trade.Refused):
            self.ok()

    def test_real_bets_stay_out_of_autos_window(self):
        journal.add_fill("real", "late99", SLUG, "Up", "BUY", 2.0, 0.98, 1.96, 0.0, oid="x2", auto=True)
        self.assertEqual(journal.window_real(SLUG, book="real")["n"], 0)  # Auto's maths never count it
        self.assertEqual(journal.window_real(SLUG, book="real", exclude=("manual",))["n"], 1)  # hands-off counts it as a bot's


class RealStep(unittest.TestCase):
    """The runner sends ONE real order a window, sized by l99_real_stake at no more than 99c, and no paper bet unless paper is on."""

    def setUp(self):
        import account
        self.d = tempfile.mkdtemp()
        self.placed = []

        def place(req):
            self.placed.append(req)
            return {"http": 200, "filled": req["qty"], "avg": 0.98, "usd": round(req["qty"] * 0.98, 2)}
        self.ps = [mock.patch.object(trade, "SETTINGS_FILE", os.path.join(self.d, "t.json")), mock.patch.object(journal, "FILE", os.path.join(self.d, "j.jsonl")),
                   mock.patch.object(journal, "BOOK", "real"), mock.patch.object(account, "configured", return_value=True),
                   mock.patch.object(trade, "quote", return_value={"live": True, "tick": 0.01, "min_qty": 1.0, "plan": {"qty": 2.0, "limit": 1.0, "best": 0.98}}),
                   mock.patch.object(trade, "place", side_effect=place), mock.patch("time.time", return_value=NOW)]
        for p in self.ps:
            p.start()
        trade.save_settings({"live": True, "mg_paper": False, "l99_real": True})
        self.r = late99.Runner(clock=lambda: NOW)
        self.r.px.feed = lambda: None
        self.r.px.basis = {int(NOW // 300 * 300): 1}
        self.r.px.inputs = lambda start, now: (SLUG, {"t": 250.0, "price": 100120.0, "strike": 100000.0, "askUp": 0.98, "askDown": 0.03})
        self.r.hist = [(NOW - 31, 0.97, 0.04)]

    def tearDown(self):
        for p in reversed(self.ps):
            p.stop()

    def test_one_real_order_of_two_dollars_at_99c_or_less(self):
        with mock.patch.object(self.r, "fill", side_effect=AssertionError("paper is off")):
            self.r.step()
            self.r.step()
        self.assertEqual(len(self.placed), 1)
        o = self.placed[0]
        self.assertEqual((o["strategy"], o["side"], o["action"], o["server"]), ("late99", "Up", "BUY", True))
        self.assertLessEqual(o["limit"], 0.99)
        self.assertLessEqual(o["qty"] * o["limit"], 2.0 + 1e-9)
        self.assertIn("real: bought", self.r.status["why"])

    def test_no_real_order_when_live_is_off_or_paper_is_on(self):
        trade.save_settings({"live": False})
        self.r.step()
        with mock.patch.object(journal, "BOOK", "paper"):
            self.r.next_real = 0
            self.r.step()
        self.assertEqual(self.placed, [])
