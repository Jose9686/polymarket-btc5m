"""pbstream.py (PolyBolt reference price relay) and serve.py's /api/refprice + /api/me/chainlink. Local only, no network.
python3 -m unittest tests.test_pbstream   (from app)"""
import json
import os
import stat
import sys
import tempfile
import threading
import time
import unittest
import urllib.request

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import pbstream  # noqa: E402
import serve  # noqa: E402

# frames as printed in docs.polymarket.com/api-reference/live-data/overview (2026-12-04)
SNAP = {"v": 1, "channel": "price.crypto", "seq": 1, "ts": 1788973000000, "snapshot": True, "payload": {"symbol": "btcusd", "source": "chainlink",
        "data": [{"timestamp": 1788972881000, "value": 64125.1, "full_accuracy_value": "64125.10000000"}, {"timestamp": 1788972880000, "value": 64123.5, "full_accuracy_value": "64123.50000000"}]}}
UPD = {"v": 1, "channel": "price.crypto", "seq": 2, "ts": 1788973001000, "payload": {"symbol": "btcusd", "value": 64126.0, "full_accuracy_value": "64126.00000000", "timestamp": 1788973001000, "source": "chainlink"}}
LOGIN = {"clob": {"apiKey": "k", "secret": "s", "passphrase": "p"}}


class Parse(unittest.TestCase):
    def test_snapshot_and_update(self):
        self.assertEqual(pbstream.parse(json.dumps(SNAP)), ("ticks", "chainlink", [(1788972880000, 64123.5), (1788972881000, 64125.1)]))
        self.assertEqual(pbstream.parse(json.dumps(UPD)), ("ticks", "chainlink", [(1788973001000, 64126.0)]))
        self.assertEqual(pbstream.parse('{"op":"authed","rid":"a1"}')[0], "ack")
        self.assertIsNone(pbstream.parse('{"channel":"price.equity","payload":{}}'))
        self.assertIsNone(pbstream.parse("nope"))

    def test_auth_frame_carries_the_chainlink_key_only_when_saved(self):
        self.assertIsNone(pbstream.auth_frame({}))
        self.assertNotIn("chainlink_api_key", pbstream.auth_frame(LOGIN))
        self.assertEqual(pbstream.auth_frame({**LOGIN, "chainlink_api_key": "user1234"})["chainlink_api_key"], "user1234")

    def test_save_key_is_private_and_keeps_the_login(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "polybolt.json")
            json.dump(LOGIN, open(p, "w"))
            pbstream.save_chainlink_key("  user1234abcd ", p)
            self.assertEqual(stat.S_IMODE(os.stat(p).st_mode), 0o600)
            self.assertEqual(json.load(open(p)), {**LOGIN, "chainlink_api_key": "user1234abcd"})
            with self.assertRaises(ValueError):
                pbstream.save_chainlink_key("has space x", p)


class FeedTest(unittest.TestCase):
    def test_since_and_source_switch(self):
        f = pbstream.Feed()
        now = 1788973002000
        f.push("pyth", [(now - 2000, 1.0), (now - 1000, 2.0)], now)
        self.assertEqual(f.since(now - 1500, now_ms=now)["ticks"], [[now - 1000, 2.0]])
        f.push("chainlink", [(now - 500, 3.0)], now)
        v = f.since(0, now_ms=now)
        self.assertEqual((v["source"], v["ticks"]), ("chainlink", [[now - 500, 3.0]]), "two sources are never mixed")
        self.assertIsNone(f.since(0, now_ms=now + 20000), "quiet relay = 204")

    def test_acks(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "polybolt.json")
            json.dump(LOGIN, open(p, "w"))
            f, sent = pbstream.Feed(cfg_path=p), []
            f.on_ack({"op": "authed"}, sent.append)
            self.assertEqual(sent[-1]["subscriptions"][0]["filter"], {"symbol": "btcusd", "provider": "pyth"}, "no Chainlink key: Pyth")
            pbstream.save_chainlink_key("user1234abcd", p)
            f.on_ack({"op": "authed"}, sent.append)
            self.assertEqual(sent[-1]["subscriptions"][0]["filter"]["provider"], "chainlink")
            f.on_ack({"op": "error", "code": "chainlink_key_required", "status": 4010}, sent.append)
            self.assertEqual(sent[-1]["subscriptions"][0]["filter"]["provider"], "pyth", "a refused key falls back to Pyth")
            with self.assertRaises(ConnectionError):
                f.on_ack({"op": "error", "code": "auth_invalid"}, sent.append)


class Endpoints(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.d = tempfile.mkdtemp()
        pbstream.CFG = os.path.join(cls.d, "polybolt.json")
        serve.Handler.quiet = True
        cls.srv = serve.Server(("127.0.0.1", 0), serve.Handler)
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.base = f"http://127.0.0.1:{cls.srv.server_address[1]}"

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown(); cls.srv.server_close()
        serve.Handler.pbrelay = None

    def req(self, path, body=None):
        r = urllib.request.Request(self.base + path, data=json.dumps(body).encode() if body is not None else None,
                                   headers={"Content-Type": "application/json", "X-Desk": "1", "Origin": self.base})
        try:
            with urllib.request.urlopen(r, timeout=5) as x:
                return x.status, x.read()
        except urllib.error.HTTPError as e:
            return e.code, e.read()

    def test_refprice(self):
        serve.Handler.pbrelay = None
        self.assertEqual(self.req("/api/refprice?since=0")[0], 204)
        f = pbstream.Feed(); now = int(time.time() * 1000)
        f.push("chainlink", [(now - 1000, 64000.5)], now)
        serve.Handler.pbrelay = f
        st, body = self.req("/api/refprice?since=0")
        self.assertEqual((st, json.loads(body)["ticks"]), (200, [[now - 1000, 64000.5]]))
        self.assertEqual(self.req(f"/api/refprice?since={now}")[0], 200)

    def test_save_chainlink_key_never_echoes_it(self):
        st, body = self.req("/api/me/chainlink", {"key": "secretuser42"})
        self.assertEqual(st, 200)
        self.assertNotIn(b"secretuser42", body)
        self.assertEqual(json.load(open(pbstream.CFG))["chainlink_api_key"], "secretuser42")
        st, body = self.req("/api/me/chainlink", {"key": "bad key"})
        self.assertEqual(st, 400)


if __name__ == "__main__":
    unittest.main()
