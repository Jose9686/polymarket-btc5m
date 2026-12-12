"""trade.py: the Buy / Sell walk and every order gate, offline. python3 -m unittest app/tests/test_trade.py"""
import json
import os
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import trade, orderstate  # noqa: E402

SLUG = "cpc-btc-updown-5m-2026-11-19-1400z"
# Up (Yes) book: bids high->low, offers low->high
BIDS = [(0.72, 5.0), (0.71, 10.0), (0.65, 50.0)]
ASKS = [(0.74, 5.0), (0.75, 10.0), (0.78, 100.0)]


class Base(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.p = mock.patch.object(trade, "SETTINGS_FILE", os.path.join(self.d, "t.json"))
        self.p.start()
        trade._seen.clear(); trade._last_order[0] = 0.0; orderstate.reset(); orderstate.FILE = None
        self.ho = mock.patch.object(trade, "hands_off", return_value=None)  # it reads the exchange: HandsOff tests the real one
        self.ho.start()
        # no test here may read the exchange: on the server a real key is saved, and a 401/429 from Polymarket once failed a deploy
        self.nk = mock.patch.object(trade.account, "configured", return_value=False)
        self.nk.start()

    def tearDown(self):
        self.nk.stop()
        self.ho.stop()
        self.p.stop()


class Walk(Base):
    def test_owner_example_76_fair_74_ask(self):
        # fair 76%, min edge 1 pt -> cap 75c: takes 5 @ 74 and the 75s, never the 78s
        q = trade.quote({"slug": SLUG, "side": "Up", "action": "BUY", "usd": 20, "fair": 0.76}, book=(BIDS, ASKS), meta=(0.01, 1.0), pos=None)
        p = q["plan"]
        self.assertEqual(p["cap"], 0.75)
        self.assertEqual([l["px"] for l in p["levels"]], [0.74, 0.75])
        self.assertEqual(p["qty"], 13.0)          # $10 max per order by default: 5 x .74 = 3.70, then 8 x .75 = 6.00
        self.assertEqual(p["usd"], 9.7)
        self.assertEqual(p["limit"], 0.75)
        self.assertTrue(p["capped_by_max"])

    def test_no_edge_buys_nothing_and_says_why(self):
        p = trade.quote({"slug": SLUG, "side": "Up", "action": "BUY", "usd": 5, "fair": 0.74}, book=(BIDS, ASKS), meta=(0.01, 1.0), pos=None)["plan"]
        self.assertEqual(p["qty"], 0)
        self.assertIn("above your cap 73c", p["why_none"])

    def test_down_uses_the_flipped_book(self):
        # Down ask = 1 - Up bid: 28c (5), 29c (10), 35c (50)
        p = trade.quote({"slug": SLUG, "side": "Down", "action": "BUY", "usd": 3, "fair": 0.31}, book=(BIDS, ASKS), meta=(0.01, 1.0), pos=None)["plan"]
        self.assertEqual(p["levels"][0], {"px": 0.28, "qty": 5.0})
        self.assertEqual(p["limit_walk"], 0.29)
        self.assertEqual(p["limit"], 0.30)       # 3c of room, capped at fair 31% minus 1 pt
        self.assertLessEqual(p["qty"] * p["limit"], 3 + 1e-9)

    def test_sell_half_walks_bids(self):
        pos = {"side": "Up", "qty": 20.0, "cost": 14.8}
        p = trade.quote({"slug": SLUG, "side": "Up", "action": "SELL", "pct": 50}, book=(BIDS, ASKS), meta=(0.01, 1.0), pos=pos)["plan"]
        self.assertEqual(p["qty"], 10.0)
        self.assertEqual(p["levels"], [{"px": 0.72, "qty": 5.0}, {"px": 0.71, "qty": 5.0}])
        self.assertEqual(p["usd"], 7.15)

    def test_sell_limit_has_room_but_not_under_floor(self):
        pos = {"side": "Up", "qty": 20.0, "cost": 14.8}
        p = trade.quote({"slug": SLUG, "side": "Up", "action": "SELL", "pct": 50}, book=(BIDS, ASKS), meta=(0.01, 1.0), pos=pos)["plan"]
        self.assertEqual((p["limit_walk"], p["limit"]), (0.71, 0.68))
        trade.save_settings({"sell_floor": 2})
        p = trade.quote({"slug": SLUG, "side": "Up", "action": "SELL", "pct": 50}, book=(BIDS, ASKS), meta=(0.01, 1.0), pos=pos)["plan"]
        self.assertEqual(p["limit"], 0.70)       # floor = best 72c - 2

    def test_sell_ten_dollars_worth(self):
        pos = {"side": "Up", "qty": 20.0, "cost": 14.8}
        p = trade.quote({"slug": SLUG, "side": "Up", "action": "SELL", "usd": 5}, book=(BIDS, ASKS), meta=(0.01, 1.0), pos=pos)["plan"]
        self.assertEqual(p["qty"], 6.0)                 # $5 / 72c = 6.9 -> 6 whole shares
        p = trade.quote({"slug": SLUG, "side": "Up", "action": "SELL", "usd": 50}, book=(BIDS, ASKS), meta=(0.01, 1.0), pos=pos)["plan"]
        self.assertEqual(p["qty"], 20.0)                # more than held = all of it

    def test_sell_floor_stops_a_dump_into_a_thin_book(self):
        pos = {"side": "Up", "qty": 100.0, "cost": 74}
        p = trade.quote({"slug": SLUG, "side": "Up", "action": "SELL", "pct": 100}, book=([(0.72, 5.0), (0.40, 500.0)], ASKS), meta=(0.01, 1.0), pos=pos)["plan"]
        self.assertEqual(p["qty"], 5.0)
        self.assertEqual(p["unsold"], 95.0)

    def test_sell_without_position_refused(self):
        with self.assertRaises(trade.Refused):
            trade.quote({"slug": SLUG, "side": "Down", "action": "SELL", "pct": 100}, book=(BIDS, ASKS), meta=(0.01, 1.0), pos={"side": "Up", "qty": 3, "cost": 2})

    def test_other_markets_refused(self):
        with self.assertRaises(trade.Refused):
            trade.quote({"slug": "aec-mlb-tor-bal-2026-09-21", "side": "Up", "action": "BUY", "usd": 5, "fair": 0.9}, book=(BIDS, ASKS), meta=(0.01, 1.0), pos=None)


class BookFallback(Base):
    def test_book_404_falls_back_to_market_best_quotes(self):
        import urllib.error
        def get(url):
            if "/book?" in url or "/bbo?" in url:
                raise urllib.error.HTTPError(url, 404, "nf", None, None)
            return {"market": {"bestBidQuote": {"px": {"value": "0.72"}}, "bestAskQuote": {"px": {"value": "0.74"}}}}
        with mock.patch.object(trade, "_get", side_effect=get):
            bids, asks = trade.fetch_book(SLUG)
        self.assertEqual(bids[0][0], 0.72); self.assertEqual(asks[0][0], 0.74)
        p = trade.quote({"slug": SLUG, "side": "Up", "action": "BUY", "usd": 10, "fair": 0.80}, book=(bids, asks), meta=(0.01, 1.0), pos=None)["plan"]
        # walked at the 74c ask; the limit gets 3c of room (77c, under the 79c cap), and shares fit $10 at 77c
        self.assertEqual((p["qty"], p["limit_walk"], p["limit"], p["depth_unknown"]), (12.0, 0.74, 0.77, True))


class StaleBook(Base):
    def test_frozen_book_under_market_buy_limit_follows_the_higher_feed(self):
        # 07:13Z case: the book says Up 52c, market/slug says 86c. Fair 95%, edge 4 -> cap 91c.
        p = trade.quote({"slug": SLUG, "side": "Up", "action": "BUY", "usd": 10, "fair": 0.95},
                        book=([(0.51, 131.0)], [(0.52, 1070.0)]), meta=(0.01, 0.01), pos=None, top=(0.85, 0.86))["plan"]
        self.assertEqual(p["limit"], 0.89)                    # 86c + 3c room, under the cap
        self.assertLessEqual(p["qty"] * p["limit"], 10 + 1e-9)
        self.assertIn("disagree", p["feeds_disagree"])

    def test_stale_book_above_cap_uses_other_feed(self):
        p = trade.quote({"slug": SLUG, "side": "Up", "action": "BUY", "usd": 10, "fair": 0.66},
                        book=([(0.83, 50.0)], [(0.85, 50.0)]), meta=(0.01, 0.01), pos=None, top=(0.57, 0.58))["plan"]
        self.assertEqual((p["limit_walk"], p["limit"]), (0.58, 0.61))

    def test_sell_limit_follows_the_lower_bid(self):
        pos = {"side": "Up", "qty": 10.0, "cost": 7}
        p = trade.quote({"slug": SLUG, "side": "Up", "action": "SELL", "pct": 100},
                        book=([(0.83, 50.0)], [(0.85, 50.0)]), meta=(0.01, 0.01), pos=pos, top=(0.57, 0.58))["plan"]
        self.assertEqual(p["limit"], 0.54)                    # 57c - 3c room; floor 57 - 10 = 47


class StaleBook(Base):
    def test_book_and_bbo_are_asked_with_a_unique_query(self):
        # Cloudflare caches /book and /bbo for up to 30 s; a plain URL got a book 30 s old (2026-11-20)
        seen = []
        def get(url):
            seen.append(url)
            return {"marketData": {"bids": [{"px": {"value": "0.77"}, "qty": "5"}], "offers": [{"px": {"value": "0.78"}, "qty": "9"}]}}
        with mock.patch.object(trade, "_get", side_effect=get):
            trade.fetch_book(SLUG); time.sleep(0.002); trade.fetch_book(SLUG)
        self.assertRegex(seen[0], r"/book\?_=\d{13}$")
        self.assertNotEqual(seen[0], seen[1])


class Market(Base):
    def test_market_buy_ignores_the_model_cap(self):
        # fair 50% would cap at 46c; market takes the 74c offers anyway (+3c room), within $10
        p = trade.quote({"slug": SLUG, "side": "Up", "action": "BUY", "usd": 10, "market": True}, book=(BIDS, ASKS), meta=(0.01, 1.0), pos=None)["plan"]
        self.assertTrue(p["market"]); self.assertIsNone(p["fair"])
        self.assertEqual((p["limit_walk"], p["limit"]), (0.75, 0.78))
        self.assertLessEqual(p["qty"] * p["limit"], 10 + 1e-9)

    def test_market_sell_has_no_floor(self):
        pos = {"side": "Up", "qty": 100.0, "cost": 74}
        p = trade.quote({"slug": SLUG, "side": "Up", "action": "SELL", "pct": 100, "market": True}, book=([(0.72, 5.0), (0.40, 500.0)], ASKS), meta=(0.01, 1.0), pos=pos)["plan"]
        self.assertEqual(p["qty"], 100.0)
        self.assertEqual(p["limit"], 0.37)

    def test_profit_sell_never_goes_under_min_price(self):
        # PROFIT: break-even 0.70 - only the 72c bids are taken, and the limit stays at 70c, not 72 - 3
        pos = {"side": "Up", "qty": 100.0, "cost": 65}
        p = trade.quote({"slug": SLUG, "side": "Up", "action": "SELL", "pct": 100, "market": True, "min_price": 0.70}, book=([(0.72, 5.0), (0.40, 500.0)], ASKS), meta=(0.01, 1.0), pos=pos)["plan"]
        self.assertEqual((p["qty"], p["limit"], p["floor"]), (5.0, 0.70, 0.70))


class FastPath(Base):
    """2026-11-28 latency fix: an Auto buy reads only the book before the order."""
    def test_socket_top_and_no_position_read(self):
        calls = []
        with mock.patch.object(trade, "fetch_top", lambda slug: calls.append("top")), \
             mock.patch.object(trade, "position", lambda slug: calls.append("pos")), \
             mock.patch.object(trade.account, "configured", lambda: True):
            p = trade.quote({"slug": SLUG, "side": "Up", "action": "BUY", "usd": 10, "market": True, "fast": True, "top": [0.73, 0.80]},
                            book=(BIDS, ASKS), meta=(0.01, 1.0))
        self.assertEqual(calls, [])
        self.assertEqual(p["plan"]["other_px"], 0.80)  # the socket's ask is the second feed
        self.assertFalse(p["position"])

    def test_meta_is_cached_per_window(self):
        n = []
        def get(url):
            n.append(url)
            return {"market": {"orderPriceMinTickSize": 0.01, "minimumTradeQty": 0.01}}
        trade._meta_cache.clear()
        with mock.patch.object(trade, "_get", get):
            self.assertEqual(trade.fetch_meta(SLUG), (0.01, 0.01))
            self.assertEqual(trade.fetch_meta(SLUG), (0.01, 0.01))
        self.assertEqual(len(n), 1)

    def test_meta_fallback_is_not_cached(self):
        n = []
        def get(url):
            n.append(url)
            raise OSError("down")
        trade._meta_cache.clear()
        with mock.patch.object(trade, "_get", get):
            trade.fetch_meta(SLUG); trade.fetch_meta(SLUG)
        self.assertEqual(len(n), 2)


class Gates(Base):
    def req(self, **k):
        r = {"slug": SLUG, "side": "Up", "action": "BUY", "qty": 10, "limit": 0.75, "nonce": "abcdefgh12"}
        r.update(k); return r

    def test_off_by_default(self):
        self.assertFalse(trade.settings()["live"])
        with self.assertRaisesRegex(trade.Refused, "OFF"):
            trade.check(self.req(), trade.settings(), None, 0.01)

    def test_max_per_order(self):
        s = trade.save_settings({"live": True, "max_usd": 5})
        with self.assertRaisesRegex(trade.Refused, "maximum"):
            trade.check(self.req(), s, None, 0.01)       # 10 x .75 = $7.50
        trade.check(self.req(qty=6), s, None, 0.01)    # $4.50 passes

    def test_sell_no_more_than_held(self):
        s = trade.save_settings({"live": True})
        with self.assertRaises(trade.Refused):
            trade.check(self.req(action="SELL", qty=11), s, {"side": "Up", "qty": 10, "cost": 7}, 0.01)
        trade.check(self.req(action="SELL", qty=10), s, {"side": "Up", "qty": 10, "cost": 7}, 0.01)

    def test_settings_file_private_and_bounded(self):
        trade.save_settings({"live": True})
        self.assertEqual(os.stat(trade.SETTINGS_FILE).st_mode & 0o777, 0o600)
        with self.assertRaises(trade.Refused):
            trade.save_settings({"max_usd": 99999})
        self.assertFalse(trade.save_settings({"live": "yes"})["live"])  # only a real true turns it on

    def test_double_tap_sends_once(self):
        trade.save_settings({"live": True})
        sent = []
        with mock.patch.object(trade.account, "configured", return_value=True), \
             mock.patch.object(trade, "fetch_meta", return_value=(0.01, 1.0)), \
             mock.patch.object(trade, "_post", side_effect=lambda p, b: (sent.append(b), (200, {"id": "X1", "executions": [{"type": "EXECUTION_TYPE_EXPIRED", "order": {"state": "ORDER_STATE_EXPIRED"}}]}))[1]):
            trade.place(self.req())
            with self.assertRaisesRegex(trade.Refused, "already sent"):
                trade.place(self.req())
        self.assertEqual(len(sent), 1)

    def test_order_body_down_goes_out_in_yes_terms(self):
        b = trade.order_body(SLUG, "Down", "BUY", 0.29, 10, 0.01)
        self.assertEqual(b["price"]["value"], "0.71")
        self.assertEqual(b["outcomeSide"], "OUTCOME_SIDE_NO")
        self.assertEqual(b["tif"], "TIME_IN_FORCE_IMMEDIATE_OR_CANCEL")
        self.assertEqual(b["manualOrderIndicator"], "MANUAL_ORDER_INDICATOR_MANUAL")

    def test_fills_flip_down_prices(self):
        r = {"executions": [{"type": "EXECUTION_TYPE_NEW"},
                            {"type": "EXECUTION_TYPE_PARTIAL_FILL", "lastShares": "5", "lastPx": {"value": "0.72"}, "commissionNotionalCollected": {"value": "0.01"}},
                            {"type": "EXECUTION_TYPE_FILL", "lastShares": "5", "lastPx": {"value": "0.71"}, "commissionNotionalCollected": {"value": "0.02"}, "order": {"state": "ORDER_STATE_FILLED"}}]}
        f = trade.fills(r, "Down")
        self.assertEqual(f["filled"], 10.0)
        self.assertEqual(f["avg"], 0.285)
        self.assertEqual(f["fee"], 0.03)
        self.assertEqual(f["state"], "ORDER_STATE_FILLED")



class HandNoLimits(Base):
    """the owner, 2026-12-08: "when i trade i have no restrictions". His own page taps skip every money limit; bots keep theirs."""
    def req(self, **k):
        r = {"slug": SLUG, "side": "Up", "action": "BUY", "qty": 1000, "limit": 0.75, "nonce": "abcdefgh12", "hand": True}
        r.update(k); return r

    def strict(self):
        s = trade.save_settings({"live": True, "max_usd": 5, "daily_loss": 10, "daily_hard_loss": 20})
        s["mg_max"] = 10.0; s["mg_ystop"] = True
        return s

    def test_hand_buy_skips_every_money_limit(self):
        s = self.strict()
        trade._last_order[0] = time.time()  # a bot just ordered: the one-a-second pace does not apply to him
        with mock.patch.object(trade.journal, "check_buy", side_effect=trade.journal.Refused("daily loss limit hit")), \
             mock.patch.object(trade, "ystop", return_value=(10.0, -50.0)), \
             mock.patch.object(trade.journal, "window_at_risk_after", return_value=9999.0), \
             mock.patch.object(orderstate, "blocking", return_value=[{"action": "BUY", "side": "Up", "slug": SLUG, "state": "UNKNOWN"}]):
            self.assertEqual(trade.check(self.req(), s, None, 0.01)[3], 1000)  # $750, over the $5 max, every lock on
            for strat in ("manual", "follow", "peak", "martingale"):
                trade.check(self.req(strategy=strat), s, None, 0.01)
            # the same order from a bot is refused
            for bot in ({"hand": None}, {"auto": True}, {"server": True}, {"strategy": "advisor"}, {"strategy": "s2"}):
                with self.assertRaises(trade.Refused):
                    trade.check(self.req(**bot), s, None, 0.01)

    def test_hand_keeps_integrity_checks(self):
        s = self.strict()
        with self.assertRaisesRegex(trade.Refused, "OFF"):
            trade.check(self.req(), trade.save_settings({"live": False}), None, 0.01)
        s = self.strict()
        for bad, why in (({"slug": "nope"}, "crypto"), ({"side": "Sideways"}, "side"), ({"nonce": "x"}, "confirm id"),
                         ({"limit": 1.2}, "1c and 99c"), ({"limit": 0.755}, "tick"), ({"qty": 0}, "nothing"),
                         ({"action": "SELL", "qty": 11}, "hold")):
            with self.assertRaisesRegex(trade.Refused, why):
                trade.check(self.req(**bad), s, {"side": "Up", "qty": 10, "cost": 7} if bad.get("action") else None, 0.01)
        trade._seen["abcdefgh12"] = time.time()
        with self.assertRaisesRegex(trade.Refused, "already sent"):
            trade.check(self.req(), s, None, 0.01)

    def test_hand_quote_has_no_per_order_max(self):
        trade.save_settings({"live": True, "max_usd": 5})
        asks = [(0.74, 500.0)]
        p = trade.quote({"slug": SLUG, "side": "Up", "action": "BUY", "usd": 100, "market": True, "hand": True}, book=(BIDS, asks), meta=(0.01, 1.0), pos=None)["plan"]
        self.assertFalse(p["capped_by_max"]); self.assertGreater(p["qty"] * p["limit"], 90)
        p = trade.quote({"slug": SLUG, "side": "Up", "action": "BUY", "usd": 100, "market": True}, book=(BIDS, asks), meta=(0.01, 1.0), pos=None)["plan"]
        self.assertTrue(p["capped_by_max"]); self.assertLessEqual(p["qty"] * p["limit"], 5 + 1e-9)


if __name__ == "__main__":
    unittest.main()


class AdvisorGates(Base):
    """The bet-sizing advisor's real orders: its own switch, 5m only, entry time, $10/$20 caps, lower-bound price, $100 day."""
    T0 = 1795096800.0  # 2026-11-19 14:00Z, SLUG's start

    def setUp(self):
        super().setUp()
        import journal
        self.j = journal
        self.jp = mock.patch.object(journal, "FILE", os.path.join(self.d, "journal.jsonl"))
        self.jp.start()

    def tearDown(self):
        self.jp.stop()
        super().tearDown()

    def req(self, **k):
        r = {"slug": SLUG, "side": "Up", "action": "BUY", "qty": 10, "limit": 0.60, "nonce": "abcdefgh12", "strategy": "advisor", "p_lo": 0.70}
        r.update(k); return r

    def test_slug_start_is_t0(self):
        self.assertEqual(self.j.window_of(SLUG)[0], self.T0)

    def test_switch_off_refuses(self):
        s = trade.save_settings({"live": True})
        with self.assertRaisesRegex(trade.Refused, "advisor auto is OFF"):
            trade.check(self.req(), s, None, 0.01, now=self.T0 + 60)

    def test_passes_with_switch(self):
        s = trade.save_settings({"live": True, "advisor_auto": True})
        trade.check(self.req(), s, None, 0.01, now=self.T0 + 60)

    def test_no_entry_after_4_minutes(self):
        s = trade.save_settings({"live": True, "advisor_auto": True})
        with self.assertRaisesRegex(trade.Refused, "4:00"):
            trade.check(self.req(), s, None, 0.01, now=self.T0 + 241)

    def test_15m_refused(self):
        s = trade.save_settings({"live": True, "advisor_auto": True})
        with self.assertRaisesRegex(trade.Refused, "5-minute"):
            trade.check(self.req(slug="cpc-btc-updown-15m-2026-11-19-1400z"), s, None, 0.01, now=self.T0 + 60)

    def test_price_must_be_under_lower_bound(self):
        s = trade.save_settings({"live": True, "advisor_auto": True})
        with self.assertRaisesRegex(trade.Refused, "lower bound"):
            trade.check(self.req(limit=0.69), s, None, 0.01, now=self.T0 + 60)

    def test_per_window_cap(self):
        s = trade.save_settings({"live": True, "advisor_auto": True, "max_usd": 50})
        self.j.add_fill("real", "advisor", SLUG, "Up", "BUY", 25, 0.6, 15, 0.1, at=self.T0 + 30)
        with self.assertRaisesRegex(trade.Refused, "already spent"):
            trade.check(self.req(), s, None, 0.01, now=self.T0 + 60)  # 15 + 6 > 20

    def test_daily_budget_counts_open_positions(self):
        s = trade.save_settings({"live": True, "advisor_auto": True, "max_usd": 200})
        self.j.add_fill("real", "manual", "cpc-btc-updown-5m-2026-11-19-1355z", "Up", "BUY", 200, 0.48, 96, 0.1, at=self.T0 - 200)
        with self.assertRaisesRegex(trade.Refused, "daily budget"):
            trade.check(self.req(), s, None, 0.01, now=self.T0 + 60)  # 96 open + 6 > 100

    def test_existing_daily_loss_lock_still_binds(self):
        s = trade.save_settings({"live": True, "advisor_auto": True, "daily_loss": 40})
        self.j.add_fill("real", "manual", "cpc-btc-updown-5m-2026-11-19-1350z", "Up", "BUY", 100, 0.45, 45, 0.1, at=self.T0 - 600)
        self.j.add_result("cpc-btc-updown-5m-2026-11-19-1350z", "Down", at=self.T0 - 290)
        with self.assertRaisesRegex(trade.Refused, "daily loss limit"):
            trade.check(self.req(), s, None, 0.01, now=self.T0 + 60)

    def test_advisor_orders_are_flagged_automated(self):
        self.assertEqual(trade.order_body(SLUG, "Up", "BUY", 0.6, 10, 0.01, automated=True)["manualOrderIndicator"], "MANUAL_ORDER_INDICATOR_AUTOMATED")
        self.assertEqual(trade.order_body(SLUG, "Up", "BUY", 0.6, 10, 0.01)["manualOrderIndicator"], "MANUAL_ORDER_INDICATOR_MANUAL")


class MgAutoGates(AdvisorGates):
    """The martingale Auto's real orders (the owner, 2026-11-20: "Yes, real Auto with limits")."""
    def req(self, **k):
        r = {"slug": SLUG, "side": "Up", "action": "BUY", "qty": 10, "limit": 0.60, "nonce": "abcdefgh12", "strategy": "martingale", "auto": True, "server": True}
        r.update(k); return r

    def test_a_page_cannot_send_auto_orders(self):
        # 11:23:55Z: an old page bet Up 5 s after the server's Auto bet Down; only mgauto.py may send Auto orders now
        s = trade.save_settings({"live": True, "mg_auto": True, "daily_loss": 40})
        with self.assertRaisesRegex(trade.Refused, "runs on the server"):
            trade.check(self.req(server=None), s, None, 0.01, now=self.T0 + 60)

    def test_switch_off_refuses(self):
        s = trade.save_settings({"live": True, "daily_loss": 40})
        with self.assertRaisesRegex(trade.Refused, "Auto \\(real\\) is OFF"):
            trade.check(self.req(), s, None, 0.01, now=self.T0 + 60)

    def test_lock_off_with_daily_loss_zero(self):
        # the owner, 2026-11-25: "take away the lock": daily_loss 0 = no lock, Auto still trades; a number above 0 turns it back on
        s = trade.save_settings({"live": True, "mg_auto": True, "daily_loss": 0})
        trade.check(self.req(), s, None, 0.01, now=self.T0 + 60)

    def test_passes_with_switch_and_limit(self):
        s = trade.save_settings({"live": True, "mg_auto": True, "daily_loss": 40})
        trade.check(self.req(), s, None, 0.01, now=self.T0 + 60)
        trade.check(self.req(auto=False), trade.save_settings({"mg_auto": False}), None, 0.01, now=self.T0 + 60)  # manual taps unaffected

    def test_no_entry_after_4_minutes(self):
        s = trade.save_settings({"live": True, "mg_auto": True, "daily_loss": 40, "mg_toend": False})
        with self.assertRaisesRegex(trade.Refused, "4:00"):
            trade.check(self.req(), s, None, 0.01, now=self.T0 + 241)

    def test_15m_refused(self):
        s = trade.save_settings({"live": True, "mg_auto": True, "daily_loss": 40})
        with self.assertRaisesRegex(trade.Refused, "5-minute"):
            trade.check(self.req(slug="cpc-btc-updown-15m-2026-11-19-1400z"), s, None, 0.01, now=self.T0 + 60)

    def test_no_ten_dollar_window_cap(self):
        # 2026-11-21: the server's $10-a-window Auto cap refused 8 Auto buys in the 10:35 window; the owner wants no caps
        s = trade.save_settings({"live": True, "mg_auto": True, "daily_loss": 200})  # (a $40 limit now counts this open $50: the owner 2026-12-02 12:35Z)
        self.j.add_fill("real", "martingale", SLUG, "Up", "BUY", 100, 0.5, 50, 0.1, at=self.T0 + 30)
        trade.check(self.req(), s, None, 0.01, now=self.T0 + 60)
        self.assertFalse(hasattr(trade, "MG_AUTO_PER_WINDOW"))

    def test_only_martingale_orders(self):
        s = trade.save_settings({"live": True, "mg_auto": True, "daily_loss": 40})
        with self.assertRaisesRegex(trade.Refused, "martingale or late-favourite orders"):
            trade.check(self.req(strategy="manual"), s, None, 0.01, now=self.T0 + 60)

    test_passes_with_switch = test_price_must_be_under_lower_bound = test_per_window_cap = test_daily_budget_counts_open_positions = None
    test_existing_daily_loss_lock_still_binds = test_advisor_orders_are_flagged_automated = None


class WindowMaxEveryBuy(unittest.TestCase):
    """2026-11-26: manual/follow taps skipped the Max stake check; 00:35Z on 11-25 went from $157 to $341 at risk."""
    def test_any_buy_over_the_max_is_refused_fee_counted(self):
        import tempfile
        d = tempfile.mkdtemp()
        slug = "cpc-btc-updown-5m-2026-11-25-0035z"
        with mock.patch.object(trade.journal, "window_at_risk_after", return_value=60.0) as ar:
            with self.assertRaises(trade.Refused) as e:
                trade.check_window_max({"mg_max": 50.0}, slug, "Down", 100, 0.5)
            self.assertIn("over your $50 max stake", str(e.exception))
            self.assertAlmostEqual(ar.call_args[0][3], 50 + 0.0695 * 100 * 0.25, places=6)  # fee counted
            trade.check_window_max({"mg_max": 0}, slug, "Down", 100, 0.5)        # box off = no check
            trade.check_window_max({"mg_max": 50.0}, slug.replace("-5m-", "-15m-"), "Down", 100, 0.5)  # 5m only


class PaperMode(Base):
    """the owner 2026-12-02 11:44Z "let's paper trade from now on": with mg_paper on, server Auto and S2 orders go through every gate,
    fill on paper at the live book, land in journal book "paper", and nothing is ever sent to Polymarket."""
    def req(self, **k):
        r = {"slug": SLUG, "side": "Up", "action": "BUY", "qty": 10, "limit": 0.76, "nonce": os.urandom(6).hex(), "strategy": "martingale", "auto": True, "server": True}
        r.update(k); return r

    T0 = AdvisorGates.T0

    def setUp(self):
        super().setUp()
        import journal
        self.j = journal
        self.jp = mock.patch.object(journal, "FILE", os.path.join(self.d, "journal.jsonl"))
        self.jp.start()
        self.ps = [mock.patch.object(trade, "fetch_book", return_value=(BIDS, ASKS)), mock.patch.object(trade, "fetch_top", return_value=(0.72, 0.74)),
                   mock.patch.object(trade, "fetch_meta", return_value=(0.01, 1.0)), mock.patch("time.time", return_value=self.T0 + 60),
                   mock.patch.object(trade, "_post", side_effect=AssertionError("paper must never send an order")),
                   mock.patch.object(trade, "PAPER_LATENCY", 0.0)]
        for p in self.ps:
            p.start()
        trade.save_settings({"paper_exec": "optimistic"})  # the book walk itself; the scenarios have their own tests below

    def tearDown(self):
        for p in self.ps:
            p.stop()
        trade.save_settings({"mg_paper": False})
        self.jp.stop()
        super().tearDown()

    def go(self, **k):
        trade._last_order[0] = 0.0
        return trade.place(self.req(**k))

    def test_buy_fills_on_paper_at_the_book(self):
        trade.save_settings({"live": False, "mg_auto": True, "mg_paper": True, "mg_max": 500})
        r = self.go()
        self.assertTrue(r["paper"])
        self.assertEqual(r["filled"], 10)  # 5 at 74c + 5 at 75c, inside the 76c limit
        self.assertAlmostEqual(r["avg"], 0.745)
        self.assertAlmostEqual(r["fee"], round(0.0695 * 10 * 0.745 * 0.255, 2))  # cents, like the exchange
        self.assertEqual(self.j.window_real(SLUG, book="paper")["legs"], {"Up": 10})
        self.assertEqual(self.j.window_real(SLUG, book="real")["n"], 0)

    def test_limit_is_respected(self):
        trade.save_settings({"live": False, "mg_auto": True, "mg_paper": True, "mg_max": 500, "max_usd": 500})
        r = self.go(limit=0.74, qty=8)
        self.assertEqual(r["filled"], 5)  # only the 74c level is inside the limit
        r = self.go(limit=0.70)
        self.assertEqual(r["filled"], 0)
        self.assertIn("error", r)

    def test_paper_needs_the_switch(self):
        trade.save_settings({"live": False, "mg_auto": True, "mg_paper": False})
        with self.assertRaisesRegex(trade.Refused, "live trading is OFF|no key"):
            self.go()

    def test_a_page_tap_is_never_paper(self):
        trade.save_settings({"live": False, "mg_auto": True, "mg_paper": True})
        with self.assertRaisesRegex(trade.Refused, "live trading is OFF|no key"):
            trade.place(self.req(server=None, auto=None, strategy="manual"))

    def test_max_bets_counts_paper_buys(self):
        trade.save_settings({"live": False, "mg_auto": True, "mg_paper": True, "mg_steps": 2, "mg_max": 500})
        self.go(qty=2); self.go(qty=2)
        with self.assertRaisesRegex(trade.Refused, "2 bets is your max"):
            self.go(qty=2)

    def test_auto_sell_leaves_s2_shares_alone(self):
        """2026-12-04 0820z (paper): Auto held 5.94 Down, S2 2.02 Down; Auto's 100% sell sold 7.96 and booked it all to
        martingale. With "own" the sell stops at Auto's own shares and S2's stay in S2's book."""
        import mgauto
        trade.save_settings({"live": False, "mg_auto": True, "mg_paper": True, "mg_max": 500, "s2_live": True})
        self.go(qty=5, limit=0.74)
        self.j.add_fill("paper", "s2", SLUG, "Up", "BUY", 2, 0.75, 1.5, 0.02)
        self.assertEqual(trade.position(SLUG)["qty"], 7.0)  # the netted book, as the exchange shows it
        own = mgauto.own_net(self.j.window_real(SLUG), "Up")
        self.assertEqual(own, 5.0)
        q = trade.quote({"slug": SLUG, "side": "Up", "action": "SELL", "pct": 100, "market": True, "own": own}, book=(BIDS, ASKS), meta=(0.01, 1.0), top=(0.72, 0.74))
        self.assertEqual(q["plan"]["want"], 5.0)
        r = self.go(action="SELL", qty=q["plan"]["qty"], limit=q["plan"]["limit"], own=own)
        self.assertEqual(r["filled"], 5)
        self.assertEqual(self.j.window_real(SLUG, only="s2", book="paper")["legs"], {"Up": 2})
        self.assertEqual(self.j.window_real(SLUG, book="paper")["legs"], {})
        with self.assertRaisesRegex(trade.Refused, "hold no Up|more than"):  # nothing of Auto's left: S2's 2 are not its to sell
            self.go(action="SELL", qty=2, limit=0.5, own=mgauto.own_net(self.j.window_real(SLUG), "Up"))

    def test_real_auto_sell_is_capped_at_its_own_shares(self):
        held = {"side": "Up", "qty": 7.0, "cost": 5.0}
        with mock.patch.object(self.j, "BOOK", "real"):
            self.assertEqual(trade.own_held({"action": "SELL", "own": 5.0}, held, "Up")["qty"], 5.0)
            self.assertEqual(trade.own_held({"action": "SELL", "own": 9.0}, held, "Up")["qty"], 7.0)  # never past the exchange's net
            self.assertIsNone(trade.own_held({"action": "SELL", "own": 0}, held, "Up"))
            self.assertEqual(trade.own_held({"action": "SELL"}, held, "Up"), held)  # a page tap: the whole position, as before

    def test_auto_and_s2_never_take_opposite_sides_when_the_switch_is_on(self):
        trade.save_settings({"live": False, "mg_auto": True, "mg_paper": True, "mg_max": 500, "s2_live": True, "mg_nocross": False})
        self.go(qty=5, limit=0.74)  # Auto holds 5 Up
        s = trade.settings()
        self.assertIsNone(trade.crossed(SLUG, "Down", "s2", s))  # switch off: as before
        s = trade.save_settings({"mg_nocross": True})
        self.assertIn("Auto holds 5.00 Up", trade.crossed(SLUG, "Down", "s2", s))
        self.assertIsNone(trade.crossed(SLUG, "Up", "s2", s))  # the same side is fine
        self.assertIsNone(trade.crossed(SLUG, "Down", "martingale", s))  # Auto's own switch is Auto's business
        self.j.add_fill("paper", "s2", SLUG, "Down", "BUY", 2, 0.25, 0.5, 0.01)
        self.assertIsNone(trade.crossed(SLUG, "Up", "s2", s))
        with self.assertRaisesRegex(trade.Refused, "S2 holds 2.00 Down"):
            self.go(qty=2, limit=0.76)  # Auto's next Up buy now meets S2's Down

    def test_sell_uses_the_paper_position(self):
        trade.save_settings({"live": False, "mg_auto": True, "mg_paper": True, "mg_max": 500})
        self.go(qty=5, limit=0.74)
        self.assertEqual(trade.position(SLUG), {"side": "Up", "qty": 5.0, "cost": None})
        q = trade.quote({"slug": SLUG, "side": "Up", "action": "SELL", "pct": 100, "market": True}, book=(BIDS, ASKS), meta=(0.01, 1.0), top=(0.72, 0.74))
        self.assertTrue(q["live"])
        r = self.go(action="SELL", qty=q["plan"]["qty"], limit=q["plan"]["limit"])
        self.assertEqual(r["filled"], 5)
        self.assertAlmostEqual(r["avg"], 0.72)
        self.assertIsNone(trade.position(SLUG))
        with self.assertRaisesRegex(trade.Refused, "hold no Up"):
            self.go(action="SELL", qty=1, limit=0.5)

    def test_book_follows_the_switch(self):
        trade.save_settings({"mg_paper": True})
        self.assertEqual(self.j.BOOK, "paper")
        trade.save_settings({"mg_paper": False})
        self.assertEqual(self.j.BOOK, "real")


class PaperScenarios(unittest.TestCase):
    """the owner 2026-12-02 12:46Z, Priority 2: displayed liquidity is not all ours; optimistic / realistic / stressed."""
    def fill(self, sc, qty=10, limit=0.76, top=(0.72, 0.74), book=(BIDS, ASKS), live=None):
        return trade.paper_fill("cpc-btc-updown-5m-2026-11-19-1400z", "Up", "BUY", qty, limit, book=book, top=top, scenario=sc, live=live)

    def test_socket_price_removes_stale_rest_levels(self):
        """2026-12-02: the REST /book sits behind a ~30 s cache; a level better than the socket's live price is gone."""
        sl = "cpc-btc-updown-5m-2026-11-19-1400z"
        stale = ([(0.58, 50)], [(0.60, 50), (0.61, 50)])
        # socket ask 0.75 above the 0.70 limit: a real IOC misses, paper must too
        self.assertEqual(trade.paper_fill(sl, "Up", "BUY", 10, 0.70, book=stale, top=(None, None), scenario="realistic", live=(0.74, 0.75)), (0.0, None))
        # socket ask 0.62 inside the limit, REST still at 0.81: the socket's price, half the size (depth unknown)
        self.assertEqual(trade.paper_fill(sl, "Up", "BUY", 40, 0.80, book=([(0.80, 9)], [(0.81, 9)]), top=(None, None), scenario="realistic",
                                          live=(0.61, 0.62)), (20.0, 0.62))
        # Down buy: its ask is 1 - Up bid
        self.assertEqual(trade.paper_fill(sl, "Down", "BUY", 10, 0.30, book=stale, top=(None, None), scenario="realistic", live=(0.74, 0.75)), (5.0, 0.26))
        # the book agrees with the socket: an ordinary walk
        self.assertEqual(self.fill("realistic", live=(0.72, 0.74)), self.fill("realistic"))
        # sells: REST bids above the socket's bid are gone
        self.assertEqual(trade.paper_fill(sl, "Up", "SELL", 10, 0.50, book=([(0.70, 50)], [(0.72, 50)]), top=(None, None), scenario="realistic",
                                          live=(0.55, 0.57)), (5.0, 0.55))

    def test_optimistic_takes_every_displayed_share(self):
        self.assertEqual(self.fill("optimistic"), (10, 0.745))

    def test_realistic_is_all_or_nothing_per_level(self):
        outcomes = set()
        with mock.patch.object(trade, "GONE_P", 0.1):
            for i in range(200):
                q, avg = trade.paper_fill("cpc-btc-updown-5m-2026-11-19-1400z", "Up", "BUY", 20, 0.76, book=(BIDS, ASKS), top=(0.72, 0.74),
                                          scenario="realistic", seed=f"n{i}")
                outcomes.add(q)
        self.assertTrue(outcomes <= {15.0, 10.0, 5.0, 0.0})       # whole levels only, never a fraction
        self.assertIn(15.0, outcomes); self.assertIn(10.0, outcomes)

    def test_realistic_is_a_plain_book_walk_as_validated(self):
        self.assertEqual(trade.GONE_P, 0.0)                         # H012: 95.7% of 646 real orders right with no extra drop
        self.assertEqual(trade.paper_fill("s", "Up", "BUY", 20, 0.76, book=(BIDS, ASKS), top=(0.72, 0.74), scenario="realistic", seed="z")[0], 15)

    def test_realistic_gone_rate_matches_the_calibration(self):
        n = 4000
        full = sum(trade.paper_fill("s", "Up", "BUY", 5, 0.74, book=(BIDS, ASKS), top=(None, None), scenario="realistic", seed=f"r{i}")[0] == 5
                   for i in range(n))
        self.assertAlmostEqual(1 - full / n, trade.GONE_P, delta=0.015)
        with mock.patch.object(trade, "GONE_P", 0.1):
            full = sum(trade.paper_fill("s", "Up", "BUY", 5, 0.74, book=(BIDS, ASKS), top=(None, None), scenario="realistic", seed=f"r{i}")[0] == 5
                       for i in range(n))
            self.assertAlmostEqual(1 - full / n, 0.1, delta=0.015)

    def test_the_same_nonce_draws_the_same_fill(self):
        a = self.fill_seeded("x1"); self.assertEqual(a, self.fill_seeded("x1"))

    def fill_seeded(self, seed):
        return trade.paper_fill("cpc-btc-updown-5m-2026-11-19-1400z", "Up", "BUY", 20, 0.76, book=(BIDS, ASKS), top=(0.72, 0.74),
                                scenario="stressed", seed=seed)

    def test_stressed_book_moves_a_tick_against_us_and_loses_more_levels(self):
        q, avg = trade.paper_fill("cpc-btc-updown-5m-2026-11-19-1400z", "Up", "BUY", 10, 0.76, book=(BIDS, ASKS), top=(0.72, 0.74),
                                  scenario="stressed", seed="keep-all")
        self.assertLessEqual(q, 10)
        if q:
            self.assertGreaterEqual(avg, 0.75)   # nothing at the displayed 74c: one tick worse
        n = 4000
        gone = sum(trade.paper_fill("s", "Up", "BUY", 5, 0.75, book=(BIDS, ASKS), top=(None, None), scenario="stressed", seed=f"s{i}")[0] < 5
                   for i in range(n))
        self.assertAlmostEqual(gone / n, 2 * trade.STRESS_GONE_P, delta=0.02)

    def test_socket_only_price(self):
        empty = ([], [])
        self.assertEqual(self.fill("optimistic", book=empty)[0], 10)
        self.assertEqual(self.fill("realistic", book=empty)[0], 5)
        self.assertEqual(self.fill("stressed", book=empty)[0], 0.0)

    def test_paper_default_is_realistic_and_all_three_are_logged(self):
        d = tempfile.mkdtemp()
        import journal
        with mock.patch.object(trade, "SETTINGS_FILE", os.path.join(d, "t.json")), mock.patch.object(journal, "FILE", os.path.join(d, "j.jsonl")), \
                mock.patch.object(trade, "fetch_book", return_value=(BIDS, ASKS)), mock.patch.object(trade, "fetch_top", return_value=(0.72, 0.74)), \
                mock.patch.object(trade, "fetch_meta", return_value=(0.01, 1.0)), mock.patch.object(trade, "PAPER_LATENCY", 0.0), \
                mock.patch.object(trade, "_post", side_effect=AssertionError("paper must never send an order")):
            trade._seen.clear(); trade._last_order[0] = 0.0
            trade.save_settings({"live": False, "mg_auto": True, "mg_paper": True, "mg_max": 500, "max_usd": 500})
            T0 = journal.window_of("cpc-btc-updown-5m-2026-11-19-1400z")[0]
            with mock.patch("time.time", return_value=T0 + 60):
                r = trade.place({"slug": "cpc-btc-updown-5m-2026-11-19-1400z", "side": "Up", "action": "BUY", "qty": 20, "limit": 0.76,
                                 "nonce": "paperscen1", "strategy": "martingale", "auto": True, "server": True})
            trade.save_settings({"mg_paper": False})
        self.assertEqual(r["paper_exec"], "realistic")
        self.assertEqual(r["filled"], r["scenarios"]["realistic"][0])
        self.assertEqual(set(r["scenarios"]), {"optimistic", "realistic", "stressed"})
        self.assertEqual(r["scenarios"]["optimistic"][0], 15)


class HandsOff(Base):
    """the owner 2026-12-07 04:19Z "dont trade when im trading tho": no real bot buy in a window he is in, or within 10 min after."""
    T = AdvisorGates.T0 + 60

    def setUp(self):
        super().setUp()
        import journal
        self.j = journal
        self.jp = mock.patch.object(journal, "FILE", os.path.join(self.d, "journal.jsonl")); self.jp.start()
        self.ho.stop()
        trade._his.update(at=0.0, slugs=set())

    def tearDown(self):
        trade._his.update(at=0.0, slugs=set())
        self.ho.start()
        self.jp.stop(); super().tearDown()

    def pos(self, net):
        return mock.patch.object(trade.account, "read", return_value=(200, json.dumps({"positions": {SLUG: {"netPositionDecimal": net}} if net else {}}).encode()))

    def test_his_app_bet_keeps_the_bots_out_then_cools_off(self):
        s = {"mg_handsoff": True}
        with self.pos(0):
            self.assertIsNone(trade.hands_off(SLUG, s, self.T))
        with self.pos(3.0):
            self.assertIn("of your own", trade.hands_off(SLUG, s, self.T))
        with self.pos(0):
            self.assertIn("trading this window", trade.hands_off(SLUG, s, self.T + 5))
            other = SLUG[:-5] + "2355z"
            self.assertIn("min ago", trade.hands_off(other, s, self.T + 300))
            self.assertIsNone(trade.hands_off(other, s, self.T + 5 + 601))

    def test_the_bots_own_shares_are_not_his(self):
        s = {"mg_handsoff": True}
        self.j.add_fill("real", "martingale", SLUG, "Up", "BUY", 2, 0.5, 1.0, 0.01, at=self.T - 30)
        self.j.add_fill("real", "s2", SLUG, "Up", "BUY", 2, 0.97, 1.94, 0.0, at=self.T - 20)
        with self.pos(4.0):
            self.assertIsNone(trade.hands_off(SLUG, s, self.T))
        with self.pos(-1.0):
            self.assertIsNotNone(trade.hands_off(SLUG, s, self.T))

    def test_a_lagging_book_right_after_our_fill_is_not_his(self):
        self.j.add_fill("real", "martingale", SLUG, "Up", "BUY", 2, 0.5, 1.0, 0.01, at=self.T - 3)
        with self.pos(0):
            self.assertIsNone(trade.hands_off(SLUG, {"mg_handsoff": True}, self.T))

    def test_a_page_tap_and_the_switch(self):
        self.j.add_fill("real", "manual", SLUG, "Up", "BUY", 2, 0.5, 1.0, 0.01, at=self.T - 30)
        with self.pos(2.0):
            self.assertIn("tapped", trade.hands_off(SLUG, {"mg_handsoff": True}, self.T))
            self.assertIsNone(trade.hands_off(SLUG, {"mg_handsoff": False}, self.T))

    def test_place_refuses_a_bot_buy_and_leaves_his_tap_alone(self):
        trade.save_settings({"live": True, "mg_auto": True, "mg_max": 500})
        req = {"slug": SLUG, "side": "Up", "action": "BUY", "qty": 2, "limit": 0.76, "nonce": "handsoff-1", "strategy": "martingale", "auto": True, "server": True}
        with mock.patch.object(trade.account, "configured", return_value=True), mock.patch.object(trade, "fetch_meta", return_value=(0.01, 1.0)), \
                mock.patch("time.time", return_value=self.T), mock.patch.object(trade, "_post", side_effect=AssertionError("must not send")), self.pos(3.0):
            with self.assertRaisesRegex(trade.Refused, "bots stay out"):
                trade.place(req)


class OwnOnly(HandsOff):
    """the owner 2026-12-12 (0835z: Auto sold 12.51 Down he had bought by hand; 09:04Z "Yes but let's say like the end of the
    window auto can add on to it"): switch mg_own. His shares are never Auto's; the bots add to his side only late."""
    W0 = 1795096800  # SLUG's window start, 2026-11-19 14:00Z

    def tearDown(self):
        self.j.OWN_ONLY = False
        super().tearDown()

    def test_his_taps_are_not_autos_shares(self):
        self.j.add_fill("real", "manual", SLUG, "Down", "BUY", 12.51, 0.8, 10.0, 0.1, at=self.T - 30, auto=False)
        self.j.add_fill("real", "martingale", SLUG, "Up", "BUY", 2, 0.5, 1.0, 0.01, at=self.T - 20)
        self.assertEqual(self.j.window_real(SLUG)["legs"], {"Down": 12.51, "Up": 2})  # switch off: as before
        self.j.OWN_ONLY = True
        w = self.j.window_real(SLUG)
        self.assertEqual((w["legs"], w["n"], w["usd"]), ({"Up": 2}, 1, 1.0))
        self.assertEqual(self.j.window_real(SLUG, only="manual")["legs"], {"Down": 12.51})
        self.j.add_fill("real", "manual", SLUG, "Down", "SELL", 12.51, 0.8, 10.0, 0.1, at=self.T - 5, auto=False)
        w = self.j.window_real(SLUG)
        self.assertEqual((w["legs"], w["sold"], w["tap_sold_at"]), ({"Up": 2}, 0.0, self.T - 5))  # his sale is not Auto's money; the tap is noted

    def test_settings_turn_it_on_and_off(self):
        trade.save_settings({"mg_own": True})
        self.assertTrue(self.j.OWN_ONLY)
        trade.save_settings({"mg_own": False})
        trade.settings()
        self.assertFalse(self.j.OWN_ONLY)

    def test_bots_add_to_his_side_only_late(self):
        s = {"mg_handsoff": True, "mg_own": True}
        early, late = self.W0 + 60, self.W0 + 200
        with self.pos(3.0):  # he holds 3 Up from the app
            self.assertIn("only from 3:00", trade.hands_off(SLUG, s, early, side="Up"))
            self.assertIn("would cancel against it", trade.hands_off(SLUG, s, early, side="Down"))
            self.assertIsNone(trade.hands_off(SLUG, s, late, side="Up"))
            self.assertIn("would cancel against it", trade.hands_off(SLUG, s, late, side="Down"))
            self.assertIn("bots stay out", trade.hands_off(SLUG, {"mg_handsoff": True}, late, side="Up"))  # switch off: as before
        with self.pos(0):  # he sold out again: nothing of his to add to
            self.assertIn("bots stay out", trade.hands_off(SLUG, s, late, side="Up"))

    def test_no_ten_minute_wait_in_the_next_window(self):  # the owner 09:19Z: "just do it on the next window"
        s = {"mg_handsoff": True, "mg_own": True}
        other = SLUG[:-5] + "1405z"
        with self.pos(3.0):
            self.assertIsNotNone(trade.hands_off(SLUG, s, self.W0 + 60, side="Up"))
        with self.pos(0):
            self.assertIsNone(trade.hands_off(other, s, self.W0 + 310, side="Up"))
            self.assertIn("min ago", trade.hands_off(other, {"mg_handsoff": True}, self.W0 + 310, side="Up"))  # switch off: the wait stands

    def test_a_bot_add_does_not_change_whose_side_it_is(self):
        s = {"mg_handsoff": True, "mg_own": True}
        late = self.W0 + 200
        self.j.add_fill("real", "manual", SLUG, "Down", "BUY", 5, 0.8, 4.0, 0.1, at=late - 100, auto=False)
        self.j.add_fill("real", "late99", SLUG, "Down", "BUY", 2, 0.97, 1.94, 0.0, at=late - 30)
        with self.pos(-7.0):
            self.assertIsNone(trade.hands_off(SLUG, s, late, side="Down"))
            self.assertAlmostEqual(trade.his_net(SLUG, late), -5.0)

    def test_unreadable_positions_refuse(self):
        s = {"mg_handsoff": True, "mg_own": True}
        self.j.add_fill("real", "manual", SLUG, "Up", "BUY", 2, 0.5, 1.0, 0.01, at=self.W0 + 100, auto=False)
        with mock.patch.object(trade.account, "read", return_value=(429, b"")):
            with self.assertRaisesRegex(trade.Refused, "could not read"):
                trade.hands_off(SLUG, s, self.W0 + 200, side="Up")


class FreshAtTheSend(Base):
    """Loss review 2026-12-07 (real 1900z): decided Up at 75c, filled at 32c half a second later, Down won."""
    def test_a_collapsing_side_gets_no_first_bet(self):
        req = {"rule": "edge", "price": 0.75}
        with mock.patch.object(trade, "LIVE_TOP", lambda slug: {"bid": 0.37, "ask": 0.44}):
            self.assertIn("fell from 75c to 44c", trade.fell(SLUG, "Up", req, {}))
            self.assertIsNone(trade.fell(SLUG, "Up", req, {"mg_fresh": False}))
            self.assertIsNone(trade.fell(SLUG, "Up", {"rule": "recover", "price": 0.75}, {}))  # switches are not checked
            self.assertIsNone(trade.fell(SLUG, "Up", {"rule": "edge", "price": 0.50}, {}))  # 6c lower: inside the room
            self.assertIn("fell from 75c to 63c", trade.fell(SLUG, "Down", req, {}))  # Down's ask is 1 - Up's bid
        with mock.patch.object(trade, "LIVE_TOP", lambda slug: {"bid": 0.80, "ask": 0.82}):
            self.assertIsNone(trade.fell(SLUG, "Up", req, {}))  # a higher ask is the limit's job
        with mock.patch.object(trade, "LIVE_TOP", lambda slug: None):
            self.assertIsNone(trade.fell(SLUG, "Up", req, {}))  # no fresh socket price: as before

    def test_the_decisions_own_ask_wins_over_the_books_price(self):
        """2026-12-08 0110z: the REST book said 41c while the socket, which the decision read, said 59c."""
        with mock.patch.object(trade, "LIVE_TOP", lambda slug: {"bid": 0.58, "ask": 0.60}):
            self.assertIsNone(trade.fell(SLUG, "Up", {"rule": "edge", "price": 0.75, "dec_ask": 0.61}, {}))  # a stale high book is not a fall
            self.assertIn("fell from 75c to 60c", trade.fell(SLUG, "Up", {"rule": "edge", "price": 0.41, "dec_ask": 0.75}, {}))
