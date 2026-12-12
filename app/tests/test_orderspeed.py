"""Order-path speed changes (thread "Cut order delay to the exchange", 2026-12-08): same answers, less time."""
import json
import os
import random
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta
from unittest import mock
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import account  # noqa: E402
import httppool  # noqa: E402
import journal  # noqa: E402
import trade  # noqa: E402

TZ = ZoneInfo("America/Chicago")


def slug_at(st):
    return "cpc-btc-updown-5m-" + time.strftime("%Y-%m-%d-%H%M", time.gmtime(st)) + "z"


class DayOf(unittest.TestCase):
    def test_same_as_zoneinfo_including_dst(self):
        journal._day_spans.clear()
        rnd = random.Random(3)
        pts = [datetime(2026, 11, 1, 0, 30, tzinfo=TZ).timestamp() + k * 900 for k in range(300)]  # DST end, Nov 1 2026
        pts += [datetime(2026, 3, 8, 0, 0, tzinfo=TZ).timestamp() + k * 600 for k in range(400)]  # DST start
        pts += [rnd.uniform(1.75e9, 1.8e9) for _ in range(3000)]
        for ts in pts + pts[::-1]:
            self.assertEqual(journal.day_of(ts), datetime.fromtimestamp(ts, TZ).strftime("%Y-%m-%d"), ts)
        self.assertLessEqual(len(journal._day_spans), 64)

    def test_midnight_edges(self):
        journal._day_spans.clear()
        m = datetime(2026, 12, 8, 0, 0, tzinfo=TZ).timestamp()
        journal.day_of(m + 3600)
        self.assertEqual(journal.day_of(m), "2026-12-08")
        self.assertEqual(journal.day_of(m - 0.001), "2026-12-07")


class Journal(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.f = os.path.join(self.d, "journal.jsonl")
        self.p = mock.patch.object(journal, "FILE", self.f)
        self.p.start()
        journal._fold_cache.update(key=None, val=None)
        journal._recent_cache.update(key=None, val=None)

    def tearDown(self):
        self.p.stop()

    def write(self, evs, mode="a", nl=True):
        with open(self.f, mode) as fh:
            fh.write("".join(json.dumps(e) + "\n" for e in evs) if nl else json.dumps(evs[0]))

    def test_events_incremental_matches_full_read(self):
        self.write([{"ev": "fill", "n": i} for i in range(5)], "w")
        self.assertEqual([e["n"] for e in journal._events()], list(range(5)))
        self.write([{"ev": "fill", "n": 5}])
        self.assertEqual([e["n"] for e in journal._events()], list(range(6)))
        self.write([{"ev": "fill", "n": 6}], nl=False)  # half-written last line: read, not kept
        self.assertEqual([e["n"] for e in journal._events()], list(range(7)))
        with open(self.f, "a") as fh:
            fh.write("\n")
        self.write([{"ev": "fill", "n": 7}])
        self.assertEqual([e["n"] for e in journal._events()], list(range(8)))
        self.write([{"ev": "fill", "n": 0}], "w")  # rewritten shorter: full read again
        self.assertEqual([e["n"] for e in journal._events()], [0])

    def test_events_returns_new_list(self):
        self.write([{"ev": "fill"}], "w")
        a = journal._events()
        a.append({"x": 1})
        self.assertEqual(len(journal._events()), 1)

    def history(self, now, days=6):
        rnd, out = random.Random(7), []
        st = int(now - days * 86400) // 300 * 300
        while st < now - 30:
            sl = slug_at(st)
            for k in range(rnd.randint(1, 2)):
                out.append({"ev": "fill", "book": "real", "strategy": rnd.choice(["martingale", "s2", "late"]), "slug": sl,
                            "side": rnd.choice(["Up", "Down"]), "action": "BUY", "qty": 2.0, "avg": 0.6, "usd": 1.2, "fee": 0.03,
                            "at": st + 20 + k, "start": st, "iv": "5m"})
            if st + 305 < now:
                out.append({"ev": "result", "slug": sl, "winner": rnd.choice(["Up", "Down"]), "src": "us", "at": st + 305})
            st += 900
        return out

    def test_recent_bets_give_the_same_checks(self):
        now = time.time()
        self.write(self.history(now), "w")
        for t in (now, now - 7200, now - 20000):
            full = journal.bets(now=t)
            self.assertEqual(journal.today(40, t, full, hard=80), journal.today(40, t, None, hard=80))
            self.assertEqual(journal.open_exposure("real", t, journal._events()), journal.open_exposure("real", t))
        s = {"mg_ystop": True, "daily_loss": 40}
        with mock.patch.object(journal, "recent_bets", lambda now=None: journal.bets(now=now)):
            want = trade.ystop(s, now)
        self.assertEqual(trade.ystop(s, now), want)

    def test_fold_clock_step_only_updates_open_status(self):
        now = time.time()
        st = int(now) // 300 * 300
        self.write([{"ev": "fill", "book": "real", "strategy": "martingale", "slug": slug_at(st), "side": "Up", "action": "BUY",
                     "qty": 1, "avg": .5, "usd": .5, "fee": 0, "at": st + 1, "start": st, "iv": "5m"}], "w")
        self.assertEqual(journal.bets(now=st + 10)[0]["status"], "open")
        self.assertEqual(journal.bets(now=st + 400)[0]["status"], "waiting")  # same journal, later clock
        self.assertEqual(journal.bets(now=st + 400), journal.bets(events=journal._events(), now=st + 400))


class Prefetch(unittest.TestCase):
    def setUp(self):
        self.saved = account.read
        trade._pre.update(at=0.0, res=None, thread=None)

    def tearDown(self):
        account.read = self.saved

    def test_fresh_prefetch_is_used_and_waited_for(self):
        calls = []

        def slow(what, now_ms=None):
            calls.append(what)
            time.sleep(0.15)
            return 200, b'{"positions":{}}'
        account.read = slow
        trade.prefetch_positions()
        trade.prefetch_positions()  # one in flight: no second read
        t = time.time()
        self.assertEqual(trade.positions_read(), (200, b'{"positions":{}}'))
        self.assertLess(time.time() - t, 0.5)
        self.assertEqual(calls, ["positions"])

    def test_stale_or_failed_prefetch_reads_again(self):
        account.read = lambda what, now_ms=None: (500, b"")
        trade.prefetch_positions()
        trade._pre["thread"].join()
        account.read = lambda what, now_ms=None: (200, b"fresh")
        self.assertEqual(trade.positions_read(), (200, b"fresh"))  # failed prefetch
        trade.prefetch_positions()
        trade._pre["thread"].join()
        self.assertEqual(trade.positions_read(now=time.time() + 5), (200, b"fresh"))  # too old: read again (same fake)

    def test_hands_off_uses_prefetch(self):
        seen = []
        account.read = lambda what, now_ms=None: (seen.append(1), (200, json.dumps({"positions": {}}).encode()))[1]
        trade.prefetch_positions()
        trade._pre["thread"].join()
        with mock.patch.object(journal, "BOOK", "real"), mock.patch.object(journal, "window_real", lambda *a, **k: {"n": 0, "sold": 0, "legs": {}, "last_at": 0}):
            trade._his.update(at=0.0, slugs=set())
            self.assertIsNone(trade.hands_off("cpc-btc-updown-5m-2026-12-08-2325z", {"mg_handsoff": True}, now=time.time()))
        self.assertEqual(len(seen), 1)


class FakeConn:
    made = []

    def __init__(self, host, timeout=None, context=None):
        self.host, self.timeout, self.sock, self.n, self.closed = host, timeout, None, 0, False
        self.fail_next = False
        FakeConn.made.append(self)

    def request(self, method, path, headers=None):
        self.n += 1
        if self.fail_next:
            self.fail_next = False
            raise httppool.http.client.RemoteDisconnected("closed")

    def getresponse(self):
        return type("R", (), {"status": 200, "will_close": False, "read": lambda s: b"{}"})()

    def close(self):
        self.closed = True


class Pool(unittest.TestCase):
    def setUp(self):
        httppool.clear()
        FakeConn.made = []
        self.p = mock.patch.object(httppool.http.client, "HTTPSConnection", FakeConn)
        self.p.start()

    def tearDown(self):
        self.p.stop()
        httppool.clear()

    def test_reuses_connection(self):
        for _ in range(3):
            self.assertEqual(httppool.get("https://h.example/x?a=1"), (200, b"{}"))
        self.assertEqual(len(FakeConn.made), 1)
        self.assertEqual(FakeConn.made[0].n, 3)

    def test_closed_kept_connection_is_retried_once_on_a_new_one(self):
        httppool.get("https://h.example/x")
        FakeConn.made[0].fail_next = True
        self.assertEqual(httppool.get("https://h.example/x"), (200, b"{}"))
        self.assertEqual(len(FakeConn.made), 2)
        self.assertTrue(FakeConn.made[0].closed)

    def test_new_connection_failure_is_raised(self):
        orig = FakeConn.request

        def boom(self, *a, **k):
            raise httppool.http.client.RemoteDisconnected("x")
        with mock.patch.object(FakeConn, "request", boom):
            with self.assertRaises(httppool.http.client.RemoteDisconnected):
                httppool.get("https://h.example/x")
        FakeConn.request = orig

    def test_https_only(self):
        with self.assertRaises(ValueError):
            httppool.get("http://h.example/x")


if __name__ == "__main__":
    unittest.main()
