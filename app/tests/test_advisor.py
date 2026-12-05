"""advisor.py: the paper shadow book and its server-side rules, offline. python3 -m unittest app/tests/test_advisor.py"""
import os
import sys
import tempfile
import unittest
from datetime import datetime
from unittest import mock
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import advisor  # noqa: E402
import journal  # noqa: E402
from journal import Refused  # noqa: E402

UTC = ZoneInfo("UTC")


def slug(h, m, d=19, iv="5m"):
    return f"cpc-btc-updown-{iv}-2026-11-{d:02d}-{h:02d}{m:02d}z"


def ts(h, m, s=0, d=19):
    return datetime(2026, 11, d, h, m, s, tzinfo=UTC).timestamp()


def bet(h, m, side="Up", usd=10, ask=0.6, p=0.7, p_lo=0.68, d=19):
    return {"slug": slug(h, m, d), "side": side, "usd": usd, "ask": ask, "p": p, "p_lo": p_lo}


class T(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.p = [mock.patch.object(advisor, "FILE", os.path.join(self.d, "advisor.jsonl")),
                  mock.patch.object(journal, "FILE", os.path.join(self.d, "journal.jsonl"))]
        for x in self.p:
            x.start()

    def tearDown(self):
        for x in self.p:
            x.stop()

    def test_records_a_bet(self):
        r = advisor.add_bet(bet(14, 0), ts(14, 1))
        self.assertEqual(r["side"], "Up")
        self.assertAlmostEqual(r["qty"], 10 / (0.6 + 0.06 * 0.6 * 0.4), 3)
        self.assertEqual(advisor.bets(ts(14, 2))[0]["status"], "open")

    def test_refuses_15m(self):
        with self.assertRaises(Refused):
            advisor.add_bet({**bet(14, 0), "slug": slug(14, 0, iv="15m")}, ts(14, 1))

    def test_refuses_over_10(self):
        with self.assertRaises(Refused):
            advisor.add_bet(bet(14, 0, usd=11), ts(14, 1))

    def test_one_bet_per_window(self):
        advisor.add_bet(bet(14, 0), ts(14, 1))
        with self.assertRaises(Refused):
            advisor.add_bet(bet(14, 0, side="Down", ask=0.4, p=0.5, p_lo=0.48), ts(14, 2))

    def test_no_entry_after_4_minutes(self):
        with self.assertRaises(Refused):
            advisor.add_bet(bet(14, 0), ts(14, 4, 1))

    def test_refuses_without_edge(self):
        with self.assertRaises(Refused):
            advisor.add_bet(bet(14, 0, p=0.62, p_lo=0.60), ts(14, 1))

    def test_budget_counts_open_bets(self):
        # ten open $10 bets fill the $100 worst case; the eleventh is refused even with nothing settled
        for i in range(10):
            advisor.add_bet(bet(14, 5 * i if i < 12 else 0), ts(14, 5 * i, 30))
        with self.assertRaises(Refused):
            advisor.add_bet(bet(14, 50), ts(14, 50, 30))

    def test_budget_counts_realized_losses_and_resets_at_chicago_midnight(self):
        for i in range(10):
            advisor.add_bet(bet(14, 5 * i), ts(14, 5 * i, 30))
            advisor.add_result(slug(14, 5 * i), "Down", ts(14, 5 * i + 4, 50))
        self.assertAlmostEqual(advisor.today(ts(15, 0))["pnl"], -100)
        with self.assertRaises(Refused):  # a new window does not reset the budget
            advisor.add_bet(bet(15, 0), ts(15, 0, 30))
        # 06:00Z on the 20th = midnight Chicago passed: budget back
        r = advisor.add_bet(bet(6, 0, d=20), ts(6, 0, 30, d=20))
        self.assertEqual(r["usd"], 10)

    def test_result_pnl(self):
        advisor.add_bet(bet(14, 0), ts(14, 1))
        advisor.add_bet(bet(14, 5), ts(14, 6))
        advisor.add_result(slug(14, 0), "Up", ts(14, 6))
        advisor.add_result(slug(14, 5), "Down", ts(14, 11))
        b = {x["slug"]: x for x in advisor.bets(ts(14, 12))}
        self.assertEqual(b[slug(14, 0)]["status"], "won")
        self.assertAlmostEqual(b[slug(14, 0)]["pnl"], round(b[slug(14, 0)]["qty"] - 10, 2))
        self.assertEqual(b[slug(14, 5)]["pnl"], -10)
        s = advisor.stats(30, ts(14, 12))
        self.assertEqual((s["n"], s["won"]), (2, 1))

    def test_tick_fetches_once_per_45s(self):
        advisor.add_bet(bet(14, 0), ts(14, 1))
        calls = []

        def fake(s):
            calls.append(s)
            return None
        tried = {}
        advisor.tick(ts(14, 5, 10), fake, tried)  # too early (end + 20 s)
        advisor.tick(ts(14, 5, 30), fake, tried)
        advisor.tick(ts(14, 5, 40), fake, tried)
        self.assertEqual(len(calls), 1)
        advisor.tick(ts(14, 6, 30), lambda s: ("Up", 1, 0), tried)
        self.assertEqual(advisor.bets(ts(14, 7))[0]["status"], "won")

    def test_skips_bad_lines(self):
        advisor.add_bet(bet(14, 0), ts(14, 1))
        with open(advisor.FILE, "a") as f:
            f.write("{not json\n")
        self.assertEqual(len(advisor.bets(ts(14, 2))), 1)

    def test_compare_reads_journal(self):
        journal.add_fill("real", "manual", slug(14, 0), "Up", "BUY", 10, 0.5, 5, 0.1, at=ts(14, 1))
        journal.add_result(slug(14, 0), "Up", at=ts(14, 6))
        advisor.add_bet(bet(14, 0), ts(14, 1))
        c = advisor.compare(30, ts(14, 7))
        self.assertEqual(c["real"]["n"], 1)
        self.assertAlmostEqual(c["real"]["pnl"], 4.9)
        self.assertEqual(c["advisor"]["n"], 0)


if __name__ == "__main__":
    unittest.main()
