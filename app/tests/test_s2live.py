"""s2live.py: S2 real, the paper S2_flat15 rule at $2 a trade (the owner, 2026-11-26: "Cmon let's make money").

1. The rule: 2:00-4:30, BTC 15+ bps from the target, the favourite at 95-98c.
2. The loop: OFF calls nobody; ON buys $2 of the favourite once a window, never over 98c, never in a window with another bet.
3. The limits: the $10 day cap (realized + open + this order), 3 losses stop it, the server re-checks every S2 order.
4. Apart from martingale: Auto leaves a window S2 bought.
"""
import json
import os
import shutil
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
import account  # noqa: E402
import journal  # noqa: E402
import mgauto  # noqa: E402
import s2live  # noqa: E402
import trade  # noqa: E402


class Rule(unittest.TestCase):
    def test_signal(self):
        self.assertEqual(s2live.signal(150, 20, 0.96, 0.05)[0], "Up")
        self.assertEqual(s2live.signal(150, -16, 0.03, 0.97)[0], "Down")
        self.assertEqual(s2live.signal(150, 15, 0.98, 0.03)[0], "Up")  # 15 bps and 98c are inside
        self.assertIsNone(s2live.signal(150, 14.9, 0.96, 0.05)[0])
        self.assertIsNone(s2live.signal(119, 30, 0.96, 0.05)[0])
        self.assertIsNone(s2live.signal(271, 30, 0.96, 0.05)[0])
        self.assertIsNone(s2live.signal(150, 30, 0.99, 0.02)[0])  # over 98c
        self.assertIsNone(s2live.signal(150, 30, 0.94, 0.07)[0])  # under 95c
        self.assertIn("needs 15", s2live.signal(150, 10, 0.96, 0.05)[1])


class Base(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        trade.SETTINGS_FILE = os.path.join(self.d, "trade.json")
        journal.FILE = os.path.join(self.d, "journal.jsonl")
        journal._fold_cache.update(key=None, val=None)
        self.calls = []
        self.T0 = 1795000000 - 1795000000 % 300
        self.clock = [self.T0 + 150.0]
        self._saved = (account.configured, account.read, trade.quote, trade.place, trade.fetch_top, mgauto._get)
        account.configured = lambda: True
        account.read = lambda what: (200, json.dumps({"positions": {}}))
        trade.quote = lambda req: (self.calls.append(("quote", req)),
                                   {"live": True, "tick": 0.01, "min_qty": 0.01,
                                    "plan": {"qty": round(req["usd"] / 0.99, 2), "limit": 0.99, "best": 0.96}})[1]
        trade.place = lambda req: (self.calls.append(("place", req)),
                                   {"filled": req["qty"], "avg": 0.96, "usd": round(req["qty"] * 0.96, 2), "fee": 0.0})[1]
        trade.fetch_top = lambda slug: (0.95, 0.96)  # Up 96c
        mgauto._get = lambda url, timeout=5: (_ for _ in ()).throw(OSError("offline"))
        self.r = s2live.Runner(clock=lambda: self.clock[0])
        self.r.px.feed = lambda: None
        self.set_btc(90200.0)  # 22 bps over the 90,000 target

    def set_btc(self, px):
        now_ms = int(self.clock[0] * 1000)
        self.r.px.ticks = [(now_ms - 40000, px), (now_ms - 100, px)]
        self.r.px.basis[self.T0] = 0.0
        self.r.px.meta[mgauto.slug_for(self.T0)] = (90000.0, self.clock[0])

    def tearDown(self):
        account.configured, account.read, trade.quote, trade.place, trade.fetch_top, mgauto._get = self._saved
        shutil.rmtree(self.d, ignore_errors=True)

    def places(self):
        return [c[1] for c in self.calls if c[0] == "place"]


class Loop(Base):
    def test_off_by_default_calls_nobody(self):
        trade.save_settings({"live": True})
        self.r.step()
        self.assertEqual(self.calls, [])
        self.assertFalse(trade.settings()["s2_live"])

    def test_buys_two_dollars_once_a_window_at_98c_or_less(self):
        trade.save_settings({"live": True, "s2_live": True})
        last = self.r.step()
        o = self.places()[0]
        self.assertEqual((o["side"], o["strategy"], o["auto"], o["server"]), ("Up", "s2", True, True))
        self.assertLessEqual(o["limit"], 0.98)
        self.assertLessEqual(o["qty"] * o["limit"], 2.0 + 1e-9)
        self.assertEqual(self.calls[0][1]["usd"], 2.0)
        self.clock[0] += 5
        self.r.step()
        self.assertEqual(len(self.places()), 1)

    def test_any_mode_on_autos_side_any_time(self):  # the owner 09:11Z "No s2 is all the time", 09:18Z "the whole system"
        trade.save_settings({"live": True, "s2_live": True, "s2_any": True})
        self.clock[0] = self.T0 + 20  # 0:20, long before 2:00
        self.set_btc(90010.0)  # 1 bps: the old rule never fires
        trade.fetch_top = lambda slug: (0.34, 0.36)  # Down 66c
        self.r.step()
        self.assertEqual(self.places(), [])  # Auto holds nothing yet: no S2 bet
        journal.add_fill("real", "martingale", mgauto.slug_for(self.T0), "Down", "BUY", 6, 0.66, 4.0, 0.1, at=self.T0 + 21)
        self.clock[0] += 3; self.r.next_at = 0
        self.r.step()
        o = self.places()
        self.assertEqual(len(o), 1); self.assertEqual(o[0]["side"], "Down")

    def test_no_bet_when_lead_is_small(self):
        trade.save_settings({"live": True, "s2_live": True})
        self.set_btc(90100.0)  # 11 bps
        self.r.step()
        self.assertEqual(self.places(), [])

    def test_reasons_log_one_line_per_kind_per_window(self):
        saved = trade.ORDER_LOG
        trade.ORDER_LOG = os.path.join(self.d, "orders.jsonl")
        try:
            trade.save_settings({"live": True, "s2_live": True})
            self.set_btc(90100.0)  # 11 bps
            self.r.step()
            self.clock[0] += 1
            self.set_btc(90110.0)  # 12 bps: same kind of reason, no new line
            self.r.step()
            self.set_btc(90200.0)
            self.r.step()
            rows = [json.loads(x) for x in open(os.path.join(self.d, "s2_reasons.jsonl"))]
            self.assertEqual(len(rows), 2)
            self.assertIn("needs 15", rows[0]["why"])
            self.assertIn("bought", rows[1]["why"])
        finally:
            trade.ORDER_LOG = saved

    def test_bets_beside_martingale_in_the_same_window(self):  # the owner 2026-11-30: "Just make another bet with it"
        trade.save_settings({"live": True, "s2_live": True})
        journal.add_fill("real", "martingale", mgauto.slug_for(self.T0), "Up", "BUY", 10, 0.6, 6.0, 0.1, at=self.T0 + 30)
        self.r.step()
        self.assertEqual(len(self.places()), 1)
        self.assertEqual(self.places()[0]["strategy"], "s2")

    def test_best_offer_over_98_no_order(self):
        trade.save_settings({"live": True, "s2_live": True})
        trade.quote = lambda req: {"live": True, "tick": 0.01, "min_qty": 0.01, "plan": {"qty": 2, "limit": 0.99, "best": 0.99}}
        self.r.step()
        self.assertEqual(self.places(), [])

    def test_day_cap_shrinks_and_stops(self):
        trade.save_settings({"live": True, "s2_live": True, "s2_cap": 10})
        # four lost S2 bets earlier today would be over the 3-loss halt; use two lost $4.50 bets = -$9.00 realized
        for k in (1, 2):
            st = self.T0 - 300 * k
            slug = mgauto.slug_for(st)
            journal.add_fill("real", "s2", slug, "Up", "BUY", 4.6, 0.97, 4.5, 0.0, at=st + 150)
            journal.add_result(slug, "Down", at=st + 301)
        left, st = s2live.room(trade.settings(), now=self.clock[0])
        self.assertAlmostEqual(left, 1.0, places=2)
        self.assertEqual(st["lost"], 2)
        self.r.step()
        o = self.places()[0]
        self.assertLessEqual(o["qty"] * o["limit"], 1.0 + 1e-9)

    def test_three_losses_stop_it(self):
        trade.save_settings({"live": True, "s2_live": True, "s2_cap": 50})
        for k in (1, 2, 3):
            st = self.T0 - 300 * k
            slug = mgauto.slug_for(st)
            journal.add_fill("real", "s2", slug, "Up", "BUY", 2, 0.97, 1.94, 0.0, at=st + 150)
            journal.add_result(slug, "Down", at=st + 301)
        self.r.step()
        self.assertEqual(self.places(), [])
        self.assertIn("stopped until midnight", self.r.status["why"])


class ServerGate(Base):
    def req(self, **kw):
        return {"slug": mgauto.slug_for(self.T0), "side": "Up", "action": "BUY", "qty": 2.04, "limit": 0.98,
                "nonce": "s2-abcdef12", "strategy": "s2", "auto": True, "server": True, **kw}

    def check(self, now, **kw):
        trade._last_order[0] = 0.0
        return trade.check(self.req(**kw), trade.settings(), None, 0.01, now=now)

    def test_gate_any_mode_any_time(self):  # s2_any: 0:20 passes, the last 5 s do not
        trade.save_settings({"live": True, "s2_live": True, "s2_any": True})
        self.check(self.T0 + 20, nonce="s2-abcdef31")
        with self.assertRaisesRegex(trade.Refused, "last 5 s"):
            self.check(self.T0 + 297, nonce="s2-abcdef32")

    def test_gate(self):
        trade.save_settings({"live": True, "s2_live": False, "mg_auto": False})
        with self.assertRaisesRegex(trade.Refused, "S2 real is OFF"):
            self.check(self.T0 + 150)
        trade.save_settings({"s2_live": True})
        self.check(self.T0 + 150, nonce="s2-abcdef13")  # passes with martingale Auto OFF
        with self.assertRaisesRegex(trade.Refused, "98c"):
            self.check(self.T0 + 150, nonce="s2-abcdef14", limit=0.99, qty=2)
        with self.assertRaisesRegex(trade.Refused, "2:00 and 4:30"):
            self.check(self.T0 + 280, nonce="s2-abcdef15")
        with self.assertRaisesRegex(trade.Refused, "stake"):
            self.check(self.T0 + 150, nonce="s2-abcdef16", qty=5)
        with self.assertRaisesRegex(trade.Refused, "server"):
            self.check(self.T0 + 150, nonce="s2-abcdef17", server=False)

    def test_settings_limits(self):
        with self.assertRaises(trade.Refused):
            trade.save_settings({"s2_stake": 6})
        with self.assertRaises(trade.Refused):
            trade.save_settings({"s2_cap": 100})
        s = trade.save_settings({"s2_stake": 3, "s2_cap": 12, "s2_live": True})
        self.assertEqual((s["s2_stake"], s["s2_cap"], s["s2_live"]), (3.0, 12.0, True))


class ApartFromMartingale(Base):
    def test_martingale_maths_ignore_s2(self):
        slug = mgauto.slug_for(self.T0)
        journal.add_fill("real", "s2", slug, "Up", "BUY", 2.06, 0.97, 2.0, 0.0, at=self.T0 + 130)
        self.assertEqual(journal.window_real(slug)["n"], 0)
        self.assertEqual(journal.window_at_risk(slug), 0.0)
        self.assertEqual(journal.window_real(slug, only="s2")["n"], 1)
        journal.add_fill("real", "martingale", slug, "Up", "BUY", 10, 0.6, 6.0, 0.1, at=self.T0 + 140)
        w = journal.window_real(slug)
        self.assertEqual((w["n"], w["usd"], w["legs"]), (1, 6.0, {"Up": 10}))

    def test_s2_is_its_own_bet_row(self):
        slug = mgauto.slug_for(self.T0)
        journal.add_fill("real", "martingale", slug, "Up", "BUY", 10, 0.6, 6.0, 0.1, at=self.T0 + 30)
        journal.add_fill("real", "s2", slug, "Up", "BUY", 2.06, 0.97, 2.0, 0.0, at=self.T0 + 130)
        journal.add_result(slug, "Up", at=self.T0 + 301)
        rows = [b for b in journal.bets(now=self.T0 + 400) if b["slug"] == slug]
        by = {b["strategy"]: b for b in rows}
        self.assertEqual(set(by), {"martingale", "s2"})
        self.assertAlmostEqual(by["s2"]["pnl"], 0.06, places=2)
        self.assertAlmostEqual(by["martingale"]["pnl"], 3.9, places=2)

    def test_auto_and_s2_both_allowed_in_one_window(self):
        trade.save_settings({"live": True, "mg_auto": True, "s2_live": True})
        slug = mgauto.slug_for(self.T0)
        late = {"slug": slug, "side": "Up", "action": "BUY", "qty": 10, "limit": 0.97, "nonce": "srv-abcdef12",
                "strategy": "late", "auto": True, "server": True}
        s2 = {**late, "qty": 2.04, "limit": 0.98, "strategy": "s2", "nonce": "s2-abcdef12"}
        journal.add_fill("real", "late", slug, "Up", "BUY", 10, 0.96, 9.6, 0.0, at=self.T0 + 130)
        trade._last_order[0] = 0.0
        trade.check(s2, trade.settings(), None, 0.01, now=self.T0 + 150)
        slug2 = mgauto.slug_for(self.T0 + 300)
        journal.add_fill("real", "s2", slug2, "Up", "BUY", 2.04, 0.97, 1.98, 0.0, at=self.T0 + 430)
        trade._last_order[0] = 0.0
        trade.check({**late, "slug": slug2, "nonce": "srv-abcdef13"}, trade.settings(), None, 0.01, now=self.T0 + 450)

    def test_martingale_max_stake_does_not_block_s2(self):
        trade.save_settings({"live": True, "s2_live": True, "mg_max": 10})
        slug = mgauto.slug_for(self.T0)
        journal.add_fill("real", "martingale", slug, "Down", "BUY", 16, 0.6, 9.6, 0.1, at=self.T0 + 30)
        req = {"slug": slug, "side": "Up", "action": "BUY", "qty": 2.04, "limit": 0.98, "nonce": "s2-abcdef99",
               "strategy": "s2", "auto": True, "server": True}
        trade._last_order[0] = 0.0
        trade.check(req, trade.settings(), None, 0.01, now=self.T0 + 150)

    def test_exchange_book_of_only_s2_shares_is_not_a_martingale_group(self):
        trade.save_settings({"live": True, "daily_loss": 100, "mg_auto": True, "mg_start": 2, "mg_max": 100, "mg_goal": 5, "mg_steps": 8})
        slug = mgauto.slug_for(self.T0)
        journal.add_fill("real", "s2", slug, "Up", "BUY", 2.06, 0.97, 2.0, 0.0, at=self.T0 + 130)
        account.read = lambda what: (200, json.dumps({"positions": {slug: {"netPosition": "2.06", "cost": "2.0", "realized": "0"}}}))
        mgauto.entry_orig = mgauto.entry
        mgauto.entry = lambda inp, last=None: {"side": "Up", "stake": 5, "edgeLo": 0.02, "p": 0.7}
        trade.quote = lambda req: (self.calls.append(("quote", req)), {"live": True, "plan": {"qty": round(req["usd"] / 0.6, 2), "limit": 0.63, "best": 0.6}})[1]
        try:
            self.clock[0] = self.T0 + 30
            a = mgauto.Auto(clock=lambda: self.clock[0])
            a.feed = lambda: None
            trade.fetch_top = lambda slug: (0.40, 0.42)
            last = a.step()
            self.assertEqual((last["stake"], last["step"]), (2.0, 1))  # the starting bid: a fresh window, not a recovery step
        finally:
            mgauto.entry = mgauto.entry_orig

    def test_journal_takes_s2_fills(self):
        journal.add_fill("real", "s2", mgauto.slug_for(self.T0), "Up", "BUY", 2.04, 0.97, 1.98, 0.0, at=self.T0 + 130)
        self.assertTrue(s2live.has_s2(mgauto.slug_for(self.T0)))


if __name__ == "__main__":
    unittest.main()


class AutoAdjust(unittest.TestCase):
    """the owner 2026-12-07 06:35Z "can we do an auto adjust": S2's stake and day cap follow the balance (switch s2_pct)."""
    def test_sizes_from_the_balance_inside_the_limits(self):
        import s2live
        on = {"s2_pct": True, "s2_stake_pct": 5.0, "s2_cap_pct": 10.0}
        self.assertEqual(s2live.scaled(on, 60), {"s2_stake": 3.0, "s2_cap": 6.0})
        self.assertEqual(s2live.scaled(on, 400), {"s2_stake": 5.0, "s2_cap": 40.0})  # never over $5 a bet
        self.assertEqual(s2live.scaled(on, 8), {"s2_stake": 1.0, "s2_cap": 1.0})  # never under $1
        self.assertEqual(s2live.scaled(dict(on, s2_pct=False), 60), {})
        self.assertEqual(s2live.scaled(on, None), {})
