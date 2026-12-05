"""orderstate.py: UNKNOWN orders, reconciliation, suspension (the owner 2026-12-02 12:46Z, Priority 1).
python3 -m unittest app/tests/test_orderstate.py"""
import json, os, shutil, sys, tempfile, unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import journal, orderstate, trade  # noqa: E402

SLUG = "cpc-btc-updown-5m-2026-11-19-1400z"
T0 = journal.window_of(SLUG)[0]


class Base(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.p = [mock.patch.object(journal, "FILE", os.path.join(self.d, "journal.jsonl")),
                  mock.patch.object(trade, "SETTINGS_FILE", os.path.join(self.d, "t.json")),
                  mock.patch.object(orderstate, "FILE", os.path.join(self.d, "order_state.json"))]
        for p in self.p:
            p.start()
        orderstate.reset()
        journal._fold_cache.update(key=None, val=None)
        trade._seen.clear(); trade._last_order[0] = 0.0
        self.now = [T0 + 30.0]
        self.pos = {}
        self.alerts = []
        orderstate.now_fn = lambda: self.now[0]
        orderstate.read_positions = lambda: self.pos
        orderstate.notify = lambda t, b: self.alerts.append(t)

    def tearDown(self):
        for p in self.p:
            p.stop()
        orderstate.now_fn, orderstate.read_positions, orderstate.notify = __import__("time").time, None, None
        orderstate.reset()
        shutil.rmtree(self.d, ignore_errors=True)

    def place(self, code, resp, side="Up", qty=10, limit=0.60, nonce="nonce0001", action="BUY"):
        trade.save_settings({"live": True, "max_usd": 1000, "mg_max": 1000})
        with mock.patch.object(trade.account, "configured", return_value=True), \
                mock.patch.object(trade, "fetch_meta", return_value=(0.01, 1.0)), \
                mock.patch.object(trade, "_post", return_value=(code, resp)), \
                mock.patch.object(trade.time, "time", return_value=self.now[0]):
            return trade.place({"slug": SLUG, "side": side, "action": action, "qty": qty, "limit": limit, "nonce": nonce, "strategy": "manual"})

    def tick(self, dt):
        self.now[0] += dt
        return orderstate.reconcile()


class Timeouts(Base):
    def test_a_timeout_is_unknown_never_unfilled_and_suspends_buying(self):
        out = self.place(-1, {"error": "timeout", "unknown": True})
        self.assertTrue(out["unknown"]); self.assertEqual(out["order_state"], "UNKNOWN")
        self.assertIn("MAY have gone through", out["error"])
        self.assertEqual(orderstate.reservations(), {SLUG: round(6.0 + round(0.0695 * 10 * 0.6 * 0.4, 2), 2)})
        self.assertEqual(journal.open_exposure("real", T0 + 31)[SLUG], 6.17)  # reserved as if fully filled
        trade._last_order[0] = 0.0
        with self.assertRaisesRegex(trade.Refused, "suspended"):
            self.place(200, {}, nonce="nonce0002")  # no new buy, of any strategy, while one is unknown

    def test_timeout_before_execution_reconciles_to_nothing(self):
        self.place(-1, {"error": "timeout"})
        self.assertEqual(self.tick(5), [])          # too soon: positions can lag
        self.assertEqual(self.tick(5), [])          # first read (0 filled)
        done = self.tick(6)                          # second read 6 s later agrees
        self.assertEqual((done[0]["state"], done[0]["filled"]), ("RECONCILED", 0.0))
        self.assertEqual(journal.window_real(SLUG, exclude=(), book="real")["n"], 0)
        self.assertEqual(orderstate.blocking(), [])
        self.assertIn("Order status unknown", self.alerts); self.assertIn("Order reconciled", self.alerts)

    def test_timeout_after_full_execution_journals_the_fill_at_the_limit(self):
        self.place(-1, {"error": "timeout"})
        self.pos = {SLUG: {"netPosition": "10"}}
        self.tick(9); done = self.tick(6)
        self.assertEqual(done[0]["filled"], 10)
        w = journal.window_real(SLUG, exclude=(), book="real")
        self.assertEqual((w["legs"], w["usd"]), ({"Up": 10}, 6.0))
        self.assertEqual(journal.open_exposure("real", self.now[0])[SLUG], 6.17)  # now a fill, no longer a reservation too

    def test_timeout_after_partial_execution_down_side(self):
        self.place(-1, {"error": "timeout"}, side="Down", qty=10, limit=0.30)
        self.pos = {SLUG: {"netPositionDecimal": "-4"}}  # the exchange nets Up/Down: Down is negative
        self.tick(9); done = self.tick(6)
        self.assertEqual(done[0]["filled"], 4)
        self.assertEqual(journal.window_real(SLUG, exclude=(), book="real")["legs"], {"Down": 4})

    def test_lagging_positions_need_two_agreeing_reads(self):
        self.place(-1, {"error": "timeout"})
        self.tick(9)                                  # reads 0
        self.pos = {SLUG: {"netPosition": "10"}}
        self.assertEqual(self.tick(6), [])            # reads 10: disagrees with the earlier 0, wait
        done = self.tick(6)                           # 10 again
        self.assertEqual(done[0]["filled"], 10)

    def test_window_settles_before_reconciling_stays_suspended(self):
        self.place(-1, {"error": "timeout"})
        self.now[0] = T0 + 301
        orderstate.reconcile()
        self.assertEqual(orderstate.blocking()[0]["state"], "UNRESOLVED")
        self.assertIn("Order unresolved: check it", self.alerts)
        r = orderstate.clear("nonce0001", filled=0, by="test")
        self.assertEqual(r["state"], "CLEARED"); self.assertEqual(orderstate.blocking(), [])

    def test_server_restart_mid_send_is_unknown(self):
        orderstate.begin("nonce0009", SLUG, "Up", "BUY", 5, 0.5, "martingale")   # written, then the process died
        orderstate.reset()                                                         # a new process reads the file
        self.assertEqual(orderstate.blocking()[0]["state"], "UNKNOWN")
        self.assertIn("restarted", orderstate.blocking()[0]["why"])

    def test_unknown_survives_a_restart(self):
        self.place(-1, {"error": "timeout"})
        orderstate.reset()
        self.assertEqual(orderstate.blocking()[0]["nonce"], "nonce0001")

    def test_a_5xx_is_unknown_a_4xx_is_rejected(self):
        self.assertEqual(self.place(503, {"error": "busy"})["order_state"], "UNKNOWN")
        orderstate.clear("nonce0001"); trade._last_order[0] = 0.0
        self.assertEqual(self.place(400, {"error": "bad price"}, nonce="nonce0003")["order_state"], "REJECTED")
        self.assertEqual(orderstate.blocking(), [])

    def test_a_200_without_a_final_state_is_unknown(self):
        self.assertEqual(self.place(200, {"id": "X"})["order_state"], "UNKNOWN")

    def test_a_normal_fill_is_final(self):
        resp = {"id": "OK1", "executions": [{"type": "EXECUTION_TYPE_FILL", "lastShares": "10", "lastPx": {"value": "0.6"},
                                             "commissionNotionalCollected": {"value": "0.17"}, "order": {"state": "ORDER_STATE_FILLED"}}]}
        out = self.place(200, resp)
        self.assertEqual(out["order_state"], "FILLED"); self.assertEqual(orderstate.blocking(), [])

    def test_sells_still_go_while_suspended(self):
        self.place(-1, {"error": "timeout"})
        s = trade.save_settings({"live": True})
        held = {"side": "Up", "qty": 10}
        trade._last_order[0] = 0.0
        trade.check({"slug": SLUG, "side": "Up", "action": "SELL", "qty": 5, "limit": 0.5, "nonce": "nonce0007"}, s, held, 0.01, now=T0 + 40)

    def test_duplicate_fill_protection(self):
        a = journal.add_fill("real", "manual", SLUG, "Up", "BUY", 10, 0.6, 6.0, 0.17, oid="OID1", at=T0 + 10)
        b = journal.add_fill("real", "manual", SLUG, "Up", "BUY", 10, 0.6, 6.0, 0.17, oid="OID1", at=T0 + 11)
        self.assertEqual(a, b)
        self.assertEqual(journal.window_real(SLUG, exclude=(), book="real")["n"], 1)

    def test_cancellation_is_not_a_path(self):
        # Every order is immediate-or-cancel with synchronous execution: nothing rests, so nothing is ever cancelled.
        b = trade.order_body(SLUG, "Up", "BUY", 0.6, 10, 0.01)
        self.assertEqual((b["tif"], b["synchronousExecution"]), ("TIME_IN_FORCE_IMMEDIATE_OR_CANCEL", True))
        self.assertFalse([n for n in dir(trade) if "cancel" in n.lower()])


class Reconciliation(Base):
    """the owner 2026-12-02 13:05Z item 3: verify reconciliation after timeouts, partial fills and restarts."""

    def test_restart_in_the_middle_of_reconciling_keeps_the_first_read(self):
        self.place(-1, {"error": "timeout"})
        self.pos = {SLUG: {"netPosition": "10"}}
        self.tick(9)                                   # first read: 10, saved to disk
        orderstate.reset()                             # the server restarts
        done = self.tick(6)                            # the new process agrees with the saved read
        self.assertEqual(done[0]["filled"], 10)

    def test_a_fill_journaled_by_another_strategy_meanwhile_is_not_counted_twice(self):
        self.place(-1, {"error": "timeout"}, qty=10)
        journal.add_fill("real", "s2", SLUG, "Up", "BUY", 3, 0.6, 1.8, 0.05, oid="S2X", at=T0 + 33)  # an S2 fill that WAS journaled
        self.pos = {SLUG: {"netPosition": "7"}}       # exchange: 3 from S2 + 4 from the unknown order
        self.tick(9); done = self.tick(6)
        self.assertEqual(done[0]["filled"], 4)

    def test_an_unknown_sell_reconciles_downwards(self):
        journal.add_fill("real", "manual", SLUG, "Up", "BUY", 10, 0.6, 6.0, 0.17, oid="B1", at=T0 + 5)
        orderstate.begin("nonce0005", SLUG, "Up", "SELL", 10, 0.5, "manual"); orderstate.finish("nonce0005", -1, {})
        self.assertEqual(orderstate.reservations(), {})   # a sell cannot add risk: nothing reserved
        self.pos = {SLUG: {"netPosition": "4"}}           # 6 of the 10 sold
        self.tick(9); done = self.tick(6)
        self.assertEqual(done[0]["filled"], 6)
        self.assertEqual(journal.window_real(SLUG, exclude=(), book="real")["legs"], {"Up": 4})

    def test_two_unknown_orders_same_way_share_the_position(self):
        orderstate.begin("nA", SLUG, "Up", "BUY", 10, 0.6, "martingale"); orderstate.finish("nA", -1, {})
        orderstate.begin("nB", SLUG, "Up", "BUY", 5, 0.6, "martingale"); orderstate.finish("nB", -1, {})
        self.pos = {SLUG: {"netPosition": "15"}}
        for _ in range(4):
            self.tick(6)
        self.assertEqual(orderstate.blocking(), [])
        self.assertEqual(journal.window_real(SLUG, exclude=(), book="real")["legs"], {"Up": 15})

    def test_two_unknown_orders_opposite_ways_are_never_guessed(self):
        orderstate.begin("nA", SLUG, "Up", "BUY", 10, 0.6, "martingale"); orderstate.finish("nA", -1, {})
        orderstate.begin("nB", SLUG, "Down", "BUY", 10, 0.4, "martingale"); orderstate.finish("nB", -1, {})
        self.pos = {SLUG: {"netPosition": "0"}}            # both filled, or neither: the net cannot say
        for _ in range(5):
            self.tick(6)
        self.assertEqual({r["state"] for r in orderstate.blocking()}, {"UNRESOLVED"})
        self.assertEqual(journal.window_real(SLUG, exclude=(), book="real")["n"], 0)

    def test_a_position_the_server_did_not_make_is_never_journaled(self):
        self.place(-1, {"error": "timeout"}, qty=10)
        self.pos = {SLUG: {"netPosition": "25"}}           # 15 more than this order could have bought: a trade in the app
        for _ in range(5):
            self.tick(6)
        r = orderstate.blocking()[0]
        self.assertEqual(r["state"], "UNRESOLVED"); self.assertIn("outside what these orders could explain", r["why"])
        self.assertEqual(journal.window_real(SLUG, exclude=(), book="real")["n"], 0)

    def test_a_short_lag_on_our_own_journaled_fill_is_waited_out(self):
        self.place(-1, {"error": "timeout"}, qty=10)
        journal.add_fill("real", "s2", SLUG, "Up", "BUY", 3, 0.6, 1.8, 0.05, oid="S2Y", at=T0 + 35)
        self.pos = {SLUG: {"netPosition": "0"}}            # the exchange has not shown the S2 fill yet: -3, unexplained
        self.tick(9)
        self.assertEqual(orderstate.blocking()[0]["state"], "UNKNOWN")   # not given up after one odd read
        self.pos = {SLUG: {"netPosition": "3"}}            # it catches up: the unknown order filled nothing
        self.tick(6); done = self.tick(6)
        self.assertEqual((done[0]["state"], done[0]["filled"]), ("RECONCILED", 0.0))

    def test_positions_unreadable_keeps_buying_suspended(self):
        self.place(-1, {"error": "timeout"})
        def boom():
            raise RuntimeError("down")
        orderstate.read_positions = boom
        for _ in range(4):
            self.tick(6)
        self.assertEqual(orderstate.blocking()[0]["state"], "UNKNOWN")
        self.assertIn("could not read positions", orderstate.blocking()[0]["why"])

    def test_partial_fill_reported_by_the_exchange_is_final_not_unknown(self):
        resp = {"id": "P1", "executions": [{"type": "EXECUTION_TYPE_PARTIAL_FILL", "lastShares": "4", "lastPx": {"value": "0.6"},
                                            "commissionNotionalCollected": {"value": "0.07"}, "order": {"state": "ORDER_STATE_EXPIRED"}}]}
        out = self.place(200, resp)
        self.assertEqual(out["order_state"], "PARTIAL"); self.assertEqual(orderstate.blocking(), [])


if __name__ == "__main__":
    unittest.main()
