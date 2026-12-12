"""journal.py: bets, P&L, app bets, stats and the daily loss limit, offline. python3 -m unittest app/tests/test_journal.py"""
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime
from unittest import mock
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import journal  # noqa: E402
import trade  # noqa: E402
import orderstate  # noqa: E402

UTC = ZoneInfo("UTC")
S1 = "cpc-btc-updown-5m-2026-11-19-1400z"   # 14:00Z = 8:00 AM Chicago
S2 = "cpc-btc-updown-5m-2026-11-19-1405z"
T1 = datetime(2026, 11, 19, 14, 0, tzinfo=UTC).timestamp()


class Base(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.p = [mock.patch.object(journal, "FILE", os.path.join(self.d, "journal.jsonl")),
                  mock.patch.object(trade, "SETTINGS_FILE", os.path.join(self.d, "t.json"))]
        for p in self.p:
            p.start()
        journal._fold_cache.update(key=None, val=None)
        journal._recent_cache.update(key=None, val=None)
        trade._seen.clear(); trade._last_order[0] = 0.0; orderstate.reset(); orderstate.FILE = None

    def tearDown(self):
        for p in self.p:
            p.stop()

    def by(self, now, **kw):
        return {(b["book"], b["slug"], b["side"], b["strategy"]): b for b in journal.bets(now=now)}


class Windows(Base):
    def test_slug_window_and_chicago_day(self):
        st, end, iv, coin = journal.window_of(S1)
        self.assertEqual((st, end - st, iv, coin), (T1, 300, "5m", "btc"))
        self.assertEqual(journal.window_of("cpceth-eth-updown-15m-2026-11-19-1415z")[1] - journal.window_of("cpceth-eth-updown-15m-2026-11-19-1415z")[0], 900)
        # 03:00Z on the 20th is still the 19th in Chicago (UTC-6)
        self.assertEqual(journal.day_of(datetime(2026, 11, 20, 3, 0, tzinfo=UTC).timestamp()), "2026-11-19")
        self.assertEqual(journal.next_midnight(T1), datetime(2026, 11, 20, 6, 0, tzinfo=UTC).timestamp())


class Bets(Base):
    def test_real_win_loss_and_sold(self):
        journal.add_fill("real", "manual", S1, "Up", "BUY", 10, 0.60, 6.00, 0.14, model_p=0.66, price=0.59, at=T1 + 30)
        journal.add_fill("real", "martingale", S2, "Down", "BUY", 5, 0.40, 2.00, 0.07, at=T1 + 330)
        journal.add_fill("real", "martingale", S2, "Down", "SELL", 5, 0.55, 2.75, 0.07, at=T1 + 400)
        journal.add_result(S1, "Up", 91000, 90900, at=T1 + 360)
        b = self.by(T1 + 900)
        w = b[("real", S1, "Up", "manual")]
        self.assertEqual((w["status"], w["pnl"], w["entry"], w["exit"], w["edge"]), ("won", 3.86, 0.6, 1.0, 6.0))
        s = b[("real", S2, "Down", "martingale")]
        self.assertEqual((s["status"], s["pnl"], s["exit"]), ("sold +", 0.61, 0.55))  # 2.75 - 2.00 - 0.14, before any result
        self.assertEqual(s["closed_at"], T1 + 400)

    def test_open_then_waiting_then_lost(self):
        journal.add_fill("real", "manual", S1, "Down", "BUY", 4, 0.50, 2.00, 0.06, at=T1 + 10)
        self.assertEqual(self.by(T1 + 100)[("real", S1, "Down", "manual")]["status"], "open")
        journal._fold_cache.update(key=None)
        self.assertEqual(self.by(T1 + 330)[("real", S1, "Down", "manual")]["status"], "waiting")
        journal.add_result(S1, "Up", 2, 1)
        b = self.by(T1 + 400)[("real", S1, "Down", "manual")]
        self.assertEqual((b["status"], b["pnl"]), ("lost", -2.06))

    def test_exchange_result_beats_page_result(self):
        journal.add_fill("paper", "martingale", S1, "Up", "BUY", 2, 0.5, 1.0, 0.0, at=T1 + 5)
        journal.add_result(S1, "Down", src="page")
        journal.add_result(S1, "Up", 2, 1, src="us")
        self.assertEqual(self.by(T1 + 600)[("paper", S1, "Up", "martingale")]["status"], "won")

    def test_paper_bet_on_non_us_window_uses_start_and_iv(self):
        journal.add_fill("paper", "martingale", str(int(T1)), "Up", "BUY", 2, 0.5, 1.0, 0.0, start=T1, iv="5m", at=T1 + 5)
        journal.add_result(str(int(T1)), "Down", src="page", start=T1, iv="5m")
        b = journal.bets(now=T1 + 600)[0]
        self.assertEqual((b["status"], b["pnl"]), ("lost", -1.0))

    def test_bad_entries_refused(self):
        for args in [("real", "yolo", S1, "Up", "BUY", 1, 0.5, 0.5, 0), ("real", "manual", "nope", "Up", "BUY", 1, 0.5, 0.5, 0),
                     ("real", "manual", S1, "Up", "BUY", 1, 1.5, 0.5, 0), ("real", "manual", S1, "Up", "BUY", 0, 0.5, 0.5, 0)]:
            with self.assertRaises(journal.Refused):
                journal.add_fill(*args)


class SellAcrossStrategies(Base):
    def test_sell_tagged_martingale_closes_the_manual_buy(self):
        journal.add_fill("real", "manual", S1, "Down", "BUY", 10, 0.80, 8.00, 0.1, at=T1 + 30)
        journal.add_fill("real", "martingale", S1, "Down", "SELL", 10, 0.90, 9.00, 0.1, at=T1 + 100)
        b = self.by(T1 + 600)
        self.assertNotIn(("real", S1, "Down", "martingale"), b)
        m = b[("real", S1, "Down", "manual")]
        self.assertEqual((m["status"], m["pnl"]), ("sold +", 0.8))


    def test_follow_bets_are_their_own_strategy(self):
        # the owner, 2026-11-20: a list of the trades made with the hold-to-follow button
        journal.add_fill("real", "follow", S1, "Up", "BUY", 5, 0.60, 3.00, 0.05, at=T1 + 30)
        journal.add_fill("real", "follow", S1, "Up", "BUY", 5, 0.62, 3.10, 0.05, at=T1 + 32)
        journal.add_fill("real", "manual", S1, "Up", "SELL", 10, 0.70, 7.00, 0.1, at=T1 + 100)
        b = self.by(T1 + 600)
        f = b[("real", S1, "Up", "follow")]
        self.assertEqual((f["status"], round(f["pnl"], 2)), ("sold +", 0.7))
        self.assertIn("follow", journal.stats(list(b.values()))["by_strategy"])

    def test_sell_bigger_than_its_own_strategy_holds_is_not_counted_twice(self):
        # 2026-11-20 12:30 window: follow bought 489 Down, manual bought 15, manual sold 281 of them. The journal paid the
        # follow row $1 a share for all 489 AND gave the manual row the sale money (+$173.59 on a $14.60 bet).
        journal.add_fill("real", "follow", S1, "Down", "BUY", 100, 0.97, 97.0, 0.0, at=T1 + 30)
        journal.add_fill("real", "manual", S1, "Down", "BUY", 10, 0.87, 8.7, 0.0, at=T1 + 31)
        journal.add_fill("real", "manual", S1, "Down", "SELL", 50, 0.98, 49.0, 0.0, at=T1 + 60)
        journal.add_result(S1, "Down", 2, 1)
        rows = journal.bets(now=T1 + 600)
        self.assertEqual(len(rows), 1)
        b = rows[0]
        self.assertEqual((b["strategy"], b["strategies"], b["held"], b["pnl"]), ("follow", ["follow", "manual"], 60.0, 3.3))
        self.assertEqual(journal.today(40, T1 + 600, rows)["real"]["pnl"], 3.3)

    def test_today_splits_realized_pnl_by_strategy(self):
        # the page's martingale totals read this (its own local count had drifted from the real fills)
        journal.add_fill("real", "martingale", S1, "Up", "BUY", 10, 0.5, 5.0, 0.0, at=T1 + 30)
        journal.add_fill("real", "manual", S1, "Down", "BUY", 4, 0.5, 2.0, 0.0, at=T1 + 40)
        journal.add_result(S1, "Up", 2, 1)
        by = journal.today(0, T1 + 600)["real"]["by_strategy"]
        self.assertEqual(by["martingale"], {"pnl": 5.0, "n": 1, "won": 1})
        self.assertEqual(by["manual"], {"pnl": -2.0, "n": 1, "won": 0})

class AppBets(Base):
    def test_shares_the_buttons_do_not_explain_are_an_app_bet(self):
        journal.add_fill("real", "manual", S1, "Up", "BUY", 10, 0.60, 6.00, 0.0, at=T1 + 30)
        # the exchange shows 15 Up costing $9.00: 5 more were bought in the phone app at 60c
        journal.add_seen({S1: {"netPosition": "15", "cost": {"value": "9.00"}}}, at=T1 + 60)
        journal.add_result(S1, "Down", 1, 2)
        b = self.by(T1 + 600)
        app = b[("real", S1, "Up", "app")]
        self.assertEqual((app["buy_qty"], app["buy_usd"], app["pnl"], app["approx"]), (5.0, 3.0, -3.0, False))
        self.assertEqual(b[("real", S1, "Up", "manual")]["pnl"], -6.0)

    def test_app_bet_counts_every_button_bet_on_that_side(self):
        # a martingale buy and an S2 buy on the same side are two bets; the exchange's 20 Up holds both plus 5 from the app
        journal.add_fill("real", "martingale", S1, "Up", "BUY", 10, 0.60, 6.00, 0.0, at=T1 + 30)
        journal.add_fill("real", "s2", S1, "Up", "BUY", 5, 0.60, 3.00, 0.0, at=T1 + 35)
        journal.add_fill("real", "manual", S1, "Down", "BUY", 7, 0.40, 2.80, 0.0, at=T1 + 36)
        journal.add_seen({S1: {"netPosition": "20", "cost": "12"}}, at=T1 + 60)
        app = self.by(T1 + 100)[("real", S1, "Up", "app")]
        self.assertEqual(app["buy_qty"], 5.0)

    def test_two_weeks_of_journal_folds_fast(self):
        # 2026-12-02: the app-bet pass scanned every bet for every seen window, about 2 s on two weeks of journal, paid
        # before every order's send. 3,000 windows with fills and snapshots must fold well under half a second.
        import time
        rows = []
        for i in range(3000):
            st = T1 - i * 300
            slug = "cpc-btc-updown-5m-" + datetime.fromtimestamp(st, UTC).strftime("%Y-%m-%d-%H%Mz")
            rows.append({"ev": "fill", "at": st + 30, "book": "real", "strategy": "martingale", "slug": slug, "start": st, "iv": "5m",
                         "side": "Up", "action": "BUY", "qty": 5, "avg": 0.6, "usd": 3.0, "fee": 0.0})
            rows.append({"ev": "seen", "at": st + 60, "slug": slug, "side": "Up", "qty": 5, "cost": 3.0})
        with open(journal.FILE, "w") as f:
            f.write("\n".join(json.dumps(r) for r in rows) + "\n")
        t = time.time()
        b = journal.bets(now=T1 + 600)
        self.assertLess(time.time() - t, 0.5)
        self.assertEqual(len(b), 3000)

    def test_button_only_position_makes_no_app_bet(self):
        journal.add_fill("real", "manual", S1, "Up", "BUY", 10, 0.60, 6.00, 0.0, at=T1 + 30)
        journal.add_seen({S1: {"netPosition": "10", "cost": "6"}}, at=T1 + 60)
        self.assertNotIn(("real", S1, "Up", "app"), self.by(T1 + 100))

    def test_down_position_and_app_sell_is_approximate(self):
        journal.add_seen({S1: {"netPosition": "-8", "cost": "4"}}, at=T1 + 20)
        journal.add_seen({}, at=T1 + 200)  # gone before the close: sold in the app, proceeds unknown
        b = self.by(T1 + 600)[("real", S1, "Down", "app")]
        self.assertEqual((b["buy_qty"], b["entry"], b["approx"], b["pnl"]), (8.0, 0.5, True, None))

    def test_app_sell_filled_in_from_the_exchange_realized_pnl(self):
        journal.add_seen({S1: {"netPosition": "10", "cost": "6", "realized": {"value": "0"}}}, at=T1 + 20)
        # sold all 10 in the app at 80c: the position stays listed flat with realized +$2.00
        journal.add_seen({S1: {"netPosition": "0", "cost": "0", "realized": {"value": "2.0000"}}}, at=T1 + 200)
        journal.add_result(S1, "Down", 1, 2)
        b = self.by(T1 + 600)
        app = b[("real", S1, "Up", "app")]
        self.assertNotIn(("real", S1, "Down", "app"), b)  # flat keeps its side
        self.assertEqual((app["sell_qty"], app["sell_usd"], app["pnl"], app["approx"], app["exit"]), (10.0, 8.0, 2.0, False, 0.8))

    def test_partial_app_sell_with_realized_then_settles(self):
        journal.add_seen({S1: {"netPosition": "-10", "cost": "5"}}, at=T1 + 20)
        journal.add_seen({S1: {"netPosition": "-4", "cost": "2", "realized": "0.90"}}, at=T1 + 100)  # sold 6 at 65c
        journal.add_result(S1, "Down", 1, 2)
        app = self.by(T1 + 600)[("real", S1, "Down", "app")]
        self.assertEqual((app["sell_usd"], app["pnl"], app["approx"]), (3.9, 2.9, False))  # 4 held win $4 + 3.90 - 5.00

    def test_realized_that_arrives_a_poll_late_is_recorded(self):
        journal.add_seen({S1: {"netPosition": "10", "cost": "6", "realized": "0"}}, at=T1 + 20)
        journal.add_seen({S1: {"netPosition": "0", "cost": "0", "realized": "0"}}, at=T1 + 200)
        journal.add_seen({S1: {"netPosition": "0", "cost": "0", "realized": "1.5"}}, at=T1 + 220)
        journal.add_result(S1, "Up", 2, 1)
        self.assertEqual(self.by(T1 + 600)[("real", S1, "Up", "app")]["pnl"], 1.5)

    def test_realized_not_used_when_the_buttons_traded_the_same_market(self):
        journal.add_fill("real", "manual", S1, "Up", "BUY", 10, 0.60, 6.00, 0.0, at=T1 + 30)
        journal.add_seen({S1: {"netPosition": "15", "cost": "9", "realized": "0"}}, at=T1 + 60)
        journal.add_seen({S1: {"netPosition": "10", "cost": "6", "realized": "1"}}, at=T1 + 120)
        app = self.by(T1 + 600)[("real", S1, "Up", "app")]
        self.assertEqual((app["approx"], app["pnl"]), (True, None))

    def test_snapshot_written_only_on_change(self):
        for t in (10, 30, 50):
            journal.add_seen({S1: {"netPosition": "3", "cost": "1.5"}}, at=T1 + t)
        self.assertEqual(sum(1 for e in journal._events() if e["ev"] == "seen"), 1)


class Stats(Base):
    def test_by_day_hour_strategy(self):
        journal.add_fill("real", "manual", S1, "Up", "BUY", 10, 0.60, 6.00, 0.0, model_p=0.7, at=T1 + 30)
        journal.add_fill("paper", "martingale", S2, "Up", "BUY", 4, 0.50, 2.00, 0.0, at=T1 + 330)
        journal.add_result(S1, "Up", 2, 1); journal.add_result(S2, "Down", 1, 2)
        s = journal.summary("all", now=T1 + 900)["stats"]
        self.assertEqual(s["all"]["bets"], 2); self.assertEqual(s["all"]["pnl"], 2.0)
        self.assertEqual(s["by_hour"][8]["bets"], 2)  # 8 AM Chicago
        self.assertEqual(s["by_strategy"]["manual"]["win_pct"], 100.0)
        self.assertEqual(s["by_strategy"]["martingale"]["pnl"], -2.0)
        self.assertEqual(list(s["by_day"]), ["2026-11-19"])
        self.assertEqual(journal.summary("paper", now=T1 + 900)["stats"]["all"]["bets"], 1)


class LossLimit(Base):
    def lose(self, book, slug, usd, at):
        journal.add_fill(book, "manual" if book == "real" else "martingale", slug, "Up", "BUY", usd * 2, 0.5, usd, 0.0, at=at)
        journal.add_result(slug, "Down", 1, 2)

    def test_real_losses_lock_real_buys_not_sells(self):
        self.lose("real", S1, 10.0, T1 + 10)
        now = T1 + 600
        t = journal.today(10.0, now)
        self.assertEqual((t["real"]["pnl"], t["real"]["locked"], t["paper"]["locked"]), (-10.0, True, False))
        trade.save_settings({"live": True, "daily_loss": 10})
        req = {"slug": S2, "side": "Up", "action": "BUY", "qty": 2, "limit": 0.5, "nonce": "abcdefgh1"}
        with self.assertRaises(trade.Refused) as e:
            trade.check(req, trade.settings(), None, 0.01, now=now)
        self.assertIn("daily loss limit", str(e.exception))
        sell = {**req, "action": "SELL", "nonce": "abcdefgh2"}
        self.assertEqual(trade.check(sell, trade.settings(), {"side": "Up", "qty": 5}, 0.01, now=now)[2], "SELL")

    def test_under_the_limit_or_off_does_not_lock(self):
        self.lose("real", S1, 4.0, T1 + 10)
        self.assertFalse(journal.today(10.0, T1 + 600)["real"]["locked"])
        self.assertFalse(journal.today(0.0, T1 + 600)["real"]["locked"])

    def test_paper_book_counts_separately(self):
        self.lose("paper", S1, 6.0, T1 + 10)
        t = journal.today(5.0, T1 + 600)
        self.assertTrue(t["paper"]["locked"]); self.assertFalse(t["real"]["locked"])
        with self.assertRaises(journal.Refused):
            journal.check_buy("paper", 5.0, T1 + 600)

    def test_lock_lifts_at_midnight_chicago(self):
        late = datetime(2026, 11, 20, 5, 50, tzinfo=UTC).timestamp()  # 11:50 PM Chicago on the 19th
        slug = "cpc-btc-updown-5m-2026-11-20-0540z"
        self.lose("real", slug, 10.0, late - 600)
        journal._fold_cache.update(key=None)
        self.assertTrue(journal.today(10.0, late)["real"]["locked"])
        journal._fold_cache.update(key=None)
        self.assertFalse(journal.today(10.0, late + 15 * 60)["real"]["locked"])  # 12:05 AM

    def test_budget_reset_unlocks_and_counts_from_zero(self):
        # the owner, 2026-11-24: "i need a budget reset button"
        self.lose("real", S1, 10.0, T1 + 10)
        now = T1 + 600
        self.assertTrue(journal.today(10.0, now)["real"]["locked"])
        journal.add_budget_reset(at=now)
        journal._fold_cache.update(key=None)
        t = journal.today(10.0, now + 1)
        self.assertEqual((t["real"]["pnl"], t["real"]["day_pnl"], t["real"]["locked"]), (0.0, -10.0, False))
        self.assertEqual(t["budget_reset_at"], round(now, 3))
        journal.check_buy("real", 10.0, now + 1)  # buying works again
        self.assertEqual(t["real"]["by_strategy"]["manual"]["pnl"], -10.0)  # the day's history is kept

    def test_resets_cannot_get_past_the_days_floor(self):
        # 2026-11-25: the $200 lock was reset 10 times and the real book lost $523 that day
        now = T1 + 600
        self.lose("real", S1, 10.0, T1 + 10)
        journal.add_budget_reset(at=now)
        journal._fold_cache.update(key=None)
        self.assertFalse(journal.today(10.0, now + 1)["real"]["locked"])  # one reset still works
        self.lose("real", S2, 10.0, now + 20)  # -$20 on the day = 2 x the $10 limit
        journal.add_budget_reset(at=now + 400)
        journal._fold_cache.update(key=None)
        t = journal.today(10.0, now + 401)
        self.assertEqual((t["real"]["pnl"], t["real"]["day_pnl"], t["hard_limit"]), (0.0, -20.0, 20.0))
        self.assertTrue(t["real"]["hard_locked"]); self.assertTrue(t["real"]["locked"])
        with self.assertRaises(journal.Refused) as e:
            journal.check_buy("real", 10.0, now + 401)
        self.assertIn("Reset budget does not lift it", str(e.exception))
        self.assertFalse(journal.today(10.0, now + 401, hard=50)["real"]["locked"])  # a saved floor overrides 2x

    def test_floor_is_off_when_the_limit_is_off(self):
        self.lose("real", S1, 500.0, T1 + 10)
        self.assertFalse(journal.today(0.0, T1 + 600)["real"]["locked"])
        self.assertEqual(journal.hard_limit(0.0), 0.0)
        self.assertEqual(journal.hard_limit(200.0), 400.0)

    def test_budget_reset_is_only_for_today(self):
        late = datetime(2026, 11, 20, 5, 50, tzinfo=UTC).timestamp()  # 11:50 PM Chicago on the 19th
        journal.add_budget_reset(at=late)
        self.assertIsNone(journal.budget_reset_at(late + 15 * 60))  # 12:05 AM: a new day, no reset

    def test_setting_range(self):
        self.assertEqual(trade.save_settings({"daily_loss": 25})["daily_loss"], 25.0)
        with self.assertRaises(trade.Refused):
            trade.save_settings({"daily_loss": -1})


class FeeRebate(Base):
    """A credit (the 70% fee rebate, journaled by the server's money check) is reported but never moves a limit."""
    def test_credit_is_reported_not_counted_in_limits(self):
        LossLimit.lose(self, "real", S1, 10.0, T1 + 10)
        with open(journal.FILE, "a") as f:
            f.write(json.dumps({"ev": "credit", "at": T1 + 20, "book": "real", "usd": 18.06, "kind": "fee_rebate", "for_day": "x"}) + "\n")
        t = journal.today(10.0, T1 + 600)
        self.assertEqual((t["real"]["pnl"], t["real"]["day_pnl"], t["real"]["locked"]), (-10.0, -10.0, True))
        self.assertEqual((t["real"]["credits"], t["real"]["day_net"]), (18.06, 8.06))
        self.assertEqual((t["paper"]["credits"], t["paper"]["day_net"]), (0, t["paper"]["day_pnl"]))
        self.assertEqual(len(journal.credits("real")), 1)
        self.assertEqual(journal.bets(now=T1 + 600)[0]["pnl"], -10.0)  # a credit is not a bet


class Backfill(Base):
    def test_orders_log_becomes_manual_bets_once(self):
        orders = os.path.join(self.d, "orders.jsonl")
        with open(orders, "w") as f:
            f.write(json.dumps({"at": "2026-11-19T14:01:00Z", "event": "order", "slug": S1, "side": "Up", "action": "BUY", "filled": 5, "avg": 0.6, "usd": 3.0, "fee": 0.07, "order_id": "o1"}) + "\n")
            f.write(json.dumps({"at": "2026-11-19T14:01:05Z", "event": "refused", "slug": S1}) + "\n")
        self.assertEqual(journal.backfill_orders(orders), 1)
        self.assertEqual(journal.backfill_orders(orders), 0)  # the journal exists now
        self.assertEqual(journal.bets(now=T1 + 100)[0]["buy_usd"], 3.0)


class Place(Base):
    def test_a_real_fill_is_journaled_with_the_model_and_strategy(self):
        trade.save_settings({"live": True})
        resp = {"id": "ord9", "executions": [{"type": "EXECUTION_TYPE_FILL", "lastShares": "5", "lastPx": {"value": "0.6"}, "commissionNotionalCollected": {"value": "0.07"}, "order": {"state": "FILLED"}}]}
        with mock.patch.object(trade.account, "configured", return_value=True), mock.patch.object(trade, "fetch_meta", return_value=(0.01, 1.0)), \
                mock.patch.object(trade, "_post", return_value=(200, resp)):
            trade.place({"slug": S1, "side": "Up", "action": "BUY", "qty": 5, "limit": 0.6, "nonce": "zzzzzzzz1", "strategy": "martingale", "model_p": 0.68, "price": 0.6})
        b = journal.bets(now=T1 + 100)[0]
        self.assertEqual((b["strategy"], b["model_p"], b["buy_qty"], b["fee"], b["edge"]), ("martingale", 0.68, 5.0, 0.07, 8.0))

class NoOpenBetGuard(Base):
    def test_open_bets_do_not_block_a_buy_only_realized_losses_do(self):
        """the owner, 2026-11-20 19:11Z: "remove the guard then" - a $206 open Down must not block buying Up."""
        journal.add_fill("real", "manual", S1, "Up", "BUY", 160, 0.5, 80.0, 0.0, at=T1 + 10)
        journal.add_result(S1, "Down", 1, 2)                       # -$80 realized
        journal.add_fill("real", "manual", S2, "Down", "BUY", 237, 0.87, 206.0, 0.0, at=T1 + 310)  # open
        journal._fold_cache.update(key=None)
        with self.assertRaises(journal.Refused):  # since 2026-12-02 (the owner 12:35Z) the limit counts the open $206 too
            journal.check_buy("real", 100.0, T1 + 400, order_usd=50.0, hard=1000)
        journal.check_buy("real", 400.0, T1 + 400, order_usd=50.0, hard=1000)  # 80 + 206 + 50 = 336, under $400


S3 = "cpc-btc-updown-5m-2026-11-19-1410z"


class ExposureFloor(Base):
    """the owner's improvement plan (2026-12-02 12:29Z): the $80 floor counts realized + every open window, S2 included."""

    def test_the_daily_limit_counts_open_windows_too(self):
        journal.add_fill("real", "s2", S2, "Up", "BUY", 20, 0.5, 10.0, 0.0, at=T1 + 310)  # S2 open: -$10 worst
        journal._fold_cache.update(key=None)
        journal.check_buy("real", 40.0, T1 + 320, order_usd=29.0, slug=S3, side="Up", qty=58)  # 10 + 29 = 39
        with self.assertRaises(journal.Refused) as e:
            journal.check_buy("real", 40.0, T1 + 320, order_usd=31.0, slug=S3, side="Up", qty=62)  # 10 + 31 = 41
        self.assertIn("daily loss limit", str(e.exception))

    def test_open_windows_of_every_strategy_count_toward_the_floor(self):
        journal.add_fill("real", "martingale", S1, "Up", "BUY", 100, 0.5, 50.0, 1.0, at=T1 + 10)
        journal.add_result(S1, "Down", 1, 2, at=T1 + 301)                            # -$51 realized
        journal.add_fill("real", "s2", S2, "Up", "BUY", 20, 0.5, 10.0, 0.0, at=T1 + 310)  # S2 open: -$10 worst
        journal._fold_cache.update(key=None)
        self.assertEqual(journal.open_exposure("real", T1 + 320), {S2: 10.0})
        journal.check_buy("real", 0.0, T1 + 320, order_usd=5.0, hard=80, slug=S3, side="Up", qty=10)  # 51+10+5 = 66
        with self.assertRaises(journal.Refused) as e:
            journal.check_buy("real", 0.0, T1 + 320, order_usd=20.0, hard=80, slug=S3, side="Up", qty=40)  # 51+10+20 = 81
        self.assertIn("worst case", str(e.exception))

    def test_a_buy_that_covers_its_own_window_counts_only_what_is_left(self):
        journal.add_fill("real", "martingale", S2, "Up", "BUY", 100, 0.5, 50.0, 0.0, at=T1 + 310)  # -$50 if Down
        journal._fold_cache.update(key=None)
        # $30 of Down at 50c in the same window: if Up wins 100-80 = +20, if Down wins 60-80 = -20 -> worst $20, under $60
        journal.check_buy("real", 0.0, T1 + 320, order_usd=30.0, hard=60, slug=S2, side="Down", qty=60)
        with self.assertRaises(journal.Refused):  # the same $30 on Up: -$80 if Down
            journal.check_buy("real", 0.0, T1 + 320, order_usd=30.0, hard=60, slug=S2, side="Up", qty=60)

    def test_day_room_is_what_one_window_may_still_risk(self):
        journal.add_fill("real", "martingale", S1, "Up", "BUY", 30, 0.5, 15.0, 0.0, at=T1 + 10)
        journal.add_result(S1, "Down", 1, 2, at=T1 + 301)                            # -$15 realized
        journal.add_fill("real", "s2", S2, "Up", "BUY", 4, 0.5, 2.0, 0.0, at=T1 + 310)   # S2 open -$2
        journal._fold_cache.update(key=None)
        self.assertEqual(journal.day_room("real", 40.0, 80, T1 + 320, skip=S3), 23.0)   # 40 - 15 - 2
        self.assertEqual(journal.day_room("real", 0.0, 0, T1 + 320, skip=S3), None)

    def test_a_window_without_a_result_stops_counting_after_an_hour(self):
        journal.add_fill("real", "manual", S1, "Up", "BUY", 100, 0.5, 50.0, 0.0, at=T1 + 10)
        journal._fold_cache.update(key=None)
        self.assertEqual(journal.open_exposure("real", T1 + 600), {S1: 50.0})
        self.assertEqual(journal.open_exposure("real", T1 + 300 + 3601), {})
        self.assertEqual(journal.open_exposure("paper", T1 + 600), {})  # books never mix


class SettingsPlan(Base):
    def test_old_settings_file_gets_100_once_then_keeps_owner_changes(self):
        with open(trade.SETTINGS_FILE, "w") as f:
            json.dump({"live": True, "daily_loss": 40, "max_usd": 50}, f)
        s = trade.settings()
        self.assertEqual((s["daily_loss"], s["max_usd"], s["live"]), (100.0, 50, True))  # under $100 stays as he set it
        trade.save_settings({"daily_loss": 60})
        self.assertEqual(trade.settings()["daily_loss"], 60.0)     # his own change after the plan sticks


if __name__ == "__main__":
    unittest.main()


class TapNotes(Base):
    def test_ctx_is_kept_cleaned_and_listed_with_the_result(self):
        journal.add_fill("real", "manual", S1, "Up", "BUY", 10, 0.6, 6.0, 0.1, at=T1 + 100,
                         ctx={"secs_left": 200.4, "dist": 12.5, "mom10": 3, "evil": "x", "btc": "not a number"})
        journal.add_fill("real", "manual", S1, "Up", "SELL", 10, 0.7, 7.0, 0.1, at=T1 + 150, ctx={"secs_left": 150, "mom10": -2})
        journal.add_result(S1, "Up", 2, 1)
        f = journal.fills(days=1, now=T1 + 400)
        self.assertEqual(len(f), 2)
        self.assertEqual((f[0]["secs_left"], f[0]["dist"], f[0]["mom10"], f[0]["btc"], f[0]["won"]), (200.4, 12.5, 3.0, None, True))
        self.assertNotIn("evil", f[0])
        b = journal.bets(now=T1 + 400)[0]
        self.assertEqual((b["entry_ctx"]["secs_left"], b["exit_ctx"]["secs_left"]), (200.4, 150.0))



class Plan3NoRestrictions(Base):
    """the owner, 19:29Z: "i dont want restrictions" - plan 2's $100 max per order goes back to $1,000; no martingale window cap."""
    def test_plan_2_file_gets_its_1000_back(self):
        with open(trade.SETTINGS_FILE, "w") as f:
            json.dump({"live": True, "daily_loss": 100, "max_usd": 100, "plan": 2}, f)
        s = trade.settings()
        self.assertEqual((s["daily_loss"], s["max_usd"]), (100.0, 1000.0))
        trade.save_settings({"max_usd": 300})
        self.assertEqual(trade.settings()["max_usd"], 300.0)

    def test_no_martingale_window_cap(self):
        self.assertFalse(hasattr(trade, "check_mg_window"))

    def test_sells_never_blocked_by_a_strategy_switch(self):
        """the owner, 19:31Z: "someone restricted me to sell". Advisor and martingale Auto OFF must not stop a sell."""
        s = trade.save_settings({"live": True, "advisor_auto": False, "mg_auto": False})
        now = T1 + 60
        held = {"side": "Up", "qty": 10}
        for extra in ({"strategy": "advisor"}, {"strategy": "martingale", "auto": True}):
            trade._last_order[0] = 0.0
            req = {"slug": S1, "side": "Up", "action": "SELL", "qty": 5, "limit": 0.5, "nonce": "sellnonce%d" % len(extra), **extra}
            self.assertEqual(trade.check(req, s, held, 0.01, now=now)[2], "SELL")


    def test_martingale_boxes_are_shared_settings(self):
        """the owner, 2026-11-21: "the settings i put in get dismmised" - the boxes live on the server, not per phone."""
        self.assertIsNone(trade.settings()["mg_goal"])  # not saved yet: the page sends its own
        s = trade.save_settings({"mg_start": 1, "mg_goal": 5, "mg_steps": 8, "mg_max": 100, "mg_sure": 2})
        self.assertEqual((s["mg_start"], s["mg_goal"], s["mg_steps"], s["mg_max"]), (1.0, 5.0, 8.0, 100.0))
        self.assertEqual(trade.settings()["mg_max"], 100.0)
        with self.assertRaises(trade.Refused):
            trade.save_settings({"mg_sure": 50})


class EventsCache(unittest.TestCase):
    """2026-11-28: the journal is parsed once per change, not on every call (Auto asks 5-10 times a decision)."""
    def test_cached_until_the_file_changes(self):
        d = tempfile.mkdtemp()
        with mock.patch.object(journal, "FILE", os.path.join(d, "journal.jsonl")):
            journal._append({"ev": "fill", "n": 1})
            a = journal._events()
            with mock.patch.object(journal.json, "loads", side_effect=AssertionError("re-parsed")):
                self.assertEqual(journal._events(), a)
            a.append({"junk": True})  # a caller's list is its own
            self.assertEqual(len(journal._events()), 1)
            journal._append({"ev": "fill", "n": 2})
            self.assertEqual([e["n"] for e in journal._events()], [1, 2])


class YesterdayStop(Base):  # the owner 2026-12-02 08:28-08:29Z: half of yesterday's profit, $10 minimum, S2 separate
    def yday(self, usd):
        y = T1 - 86400
        sy = "cpc-btc-updown-5m-" + datetime.fromtimestamp(y, UTC).strftime("%Y-%m-%d-%H%Mz")
        journal.add_fill("real", "martingale", sy, "Up", "BUY", 2 * usd, 0.5, usd, 0.0, at=y + 30)
        journal.add_result(sy, "Up", 2, 1, at=y + 400)  # +usd yesterday

    def test_half_of_yesterdays_profit_with_a_10_dollar_floor(self):
        self.yday(40.0)
        on = {"daily_loss": 100.0, "mg_ystop": True}
        self.assertEqual(trade.ystop(on, T1 + 60)[0], 20.0)
        self.assertEqual(trade.ystop({**on, "daily_loss": 15.0}, T1 + 60)[0], 15.0)  # never looser than the Daily loss box
        self.assertEqual(trade.ystop({**on, "mg_ystop": False}, T1 + 60), (None, None))
        journal.add_fill("real", "s2", S1, "Up", "BUY", 60, 0.5, 30.0, 0.0, at=T1 + 20)  # S2's loss does not count
        journal.add_fill("real", "martingale", S1, "Up", "BUY", 42, 0.5, 21.0, 0.0, at=T1 + 30)
        journal.add_result(S1, "Down", 1, 2, at=T1 + 400)  # martingale -$21 today
        s = trade.save_settings({"live": True, "mg_ystop": True, "daily_loss": 100.0})
        req = {"slug": S2, "side": "Up", "action": "BUY", "qty": 2, "limit": 0.5, "nonce": "abcdefgh21", "strategy": "martingale"}
        with self.assertRaisesRegex(trade.Refused, "day stop"):
            trade.check(req, s, None, 0.01, now=T1 + 500)

    def test_reset_budget_resets_this_stop_too(self):  # the owner 2026-12-02 08:58Z: "Deploy and reset the stop"
        self.yday(40.0)
        journal.add_fill("real", "martingale", S1, "Up", "BUY", 42, 0.5, 21.0, 0.0, at=T1 + 30)
        journal.add_result(S1, "Down", 1, 2, at=T1 + 400)  # -$21 today, past the $20 stop
        on = {"daily_loss": 100.0, "mg_ystop": True}
        self.assertEqual(trade.ystop(on, T1 + 500), (20.0, -21.0))
        journal.add_budget_reset(at=T1 + 450)
        self.assertEqual(trade.ystop(on, T1 + 500), (20.0, 0.0))

    def test_small_day_uses_the_floor_and_red_day_the_box(self):
        self.assertEqual(trade.ystop({"daily_loss": 40.0, "mg_ystop": True}, T1 + 60)[0], None)
        self.yday(2.0)
        self.assertEqual(trade.ystop({"daily_loss": 40.0, "mg_ystop": True}, T1 + 60)[0], 10.0)
