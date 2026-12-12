"""mgauto.py: the server's martingale Auto (the owner, 2026-11-21: "I want this live always").

1. Parity: the Python ports give the same answers as js/advisor.js decide() and js/martingale.js mgNext() on random
   inputs (needs node; skipped without it).
2. The loop: with the switch on it quotes and places a martingale Auto order sized by the boxes; with it off it calls
   nobody; the group is the exchange's book, so a regular bet counts.
"""
import json
import os
import random
import shutil
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
import account  # noqa: E402
import journal  # noqa: E402
import mgauto  # noqa: E402
import trade  # noqa: E402

JS = r"""
import { decide } from './js/advisor.js';
import { mgNext } from './js/martingale.js';
import { readFileSync } from 'node:fs';
const cases = JSON.parse(readFileSync(0, 'utf8'));
const out = cases.map((c) => {
  if (c.kind === 'entry') {
    const d = decide({ ...c.inp, iv: '5m', position: null, bank: 1000, account: { bank: 1000 } });
    return { side: d.side || null, stake: d.side ? d.stake : 0, edgeLo: d.side ? d.edgeLo : null, p: d.p ?? null };
  }
  const n = mgNext({ ...c.s, open: c.g ? { start: 1, ...c.g } : null }, c.px, { side: c.side, start: 1, sure: c.sure });
  return { stake: n.stake ?? null, step: n.step ?? null, covered: !!n.covered };
});
console.log(JSON.stringify(out));
"""


def rnd_entry(r):
    strike = 90000 + r.uniform(-50, 50)
    price = strike + r.uniform(-120, 120)
    t = r.uniform(0, 260)
    mins = [{"low": strike + r.uniform(-90, 10), "high": strike + r.uniform(-10, 90), "close": strike + r.uniform(-60, 60)} for _ in range(int(t // 60))]
    up = r.uniform(0.03, 0.97)
    return {"t": t, "price": price, "strike": strike, "sig5": r.uniform(3, 20), "price60": price + r.uniform(-40, 40) if r.random() > 0.2 else None,
            "minutes": mins, "closes30": [strike + r.uniform(-80, 80) for _ in range(31)],
            "askUp": min(0.99, up + 0.01), "bidUp": max(0.01, up - 0.01), "askDown": min(0.99, 1 - up + 0.01), "bidDown": max(0.01, 1 - up - 0.01)}


@unittest.skipUnless(shutil.which("node"), "node not installed")
class Parity(unittest.TestCase):
    def test_same_answers_as_the_page(self):
        r = random.Random(7)
        cases = []
        for _ in range(300):
            inp = rnd_entry(r)
            js_inp = {**inp, "sig5Bps": inp["sig5"]}
            cases.append({"kind": "entry", "inp": js_inp, "py": inp})
        for _ in range(300):
            s = {"startBid": r.choice([1, 2, 5]), "sureX": r.choice([1, 2, 3]), "target": r.choice([0.25, 1, 5]), "maxSteps": r.choice([2, 4, 8]), "maxStake": r.choice([10, 50, 100])}
            g = None
            if r.random() > 0.3:
                side = r.choice(["Up", "Down"])
                g = {"legs": {side: round(r.uniform(1, 40), 2)}, "usd": round(r.uniform(1, 30), 2), "fee": round(r.uniform(0, 0.5), 3), "sold": round(r.uniform(0, 5), 2), "n": r.randint(1, 6)}
            cases.append({"kind": "mg", "s": s, "g": g, "px": round(r.uniform(0.05, 0.97), 2), "side": r.choice(["Up", "Down"]), "sure": r.random() > 0.5})
        js_cases = [{k: v for k, v in c.items() if k != "py"} for c in cases]
        with tempfile.NamedTemporaryFile("w", suffix=".mjs", dir=HERE, delete=False) as f:
            f.write(JS)
        try:
            out = subprocess.run(["node", f.name], input=json.dumps(js_cases), cwd=HERE, capture_output=True, text=True, timeout=60)
        finally:
            os.unlink(f.name)
        self.assertEqual(out.returncode, 0, out.stderr[-2000:])
        got = json.loads(out.stdout)
        sides = 0
        for c, j in zip(cases, got):
            if c["kind"] == "entry":
                p = mgauto.entry(c["py"])
                self.assertEqual(p["side"], j["side"], (c["py"], p, j))
                if j["side"]:
                    sides += 1
                    self.assertAlmostEqual(p["stake"], j["stake"], places=6)
                    self.assertAlmostEqual(p["edgeLo"], j["edgeLo"], places=9)
                if j["p"] is not None and p.get("p") is not None:
                    self.assertAlmostEqual(p["p"], j["p"], places=9)
            else:
                p = mgauto.mg_next(c["s"], c["px"], c["side"], c["g"], c["sure"])
                self.assertEqual(p.get("stake"), j["stake"], (c, p, j))
                self.assertEqual(bool(p.get("covered")), j["covered"])
                if j["stake"] is not None:
                    self.assertEqual(p.get("step"), j["step"])
        self.assertGreater(sides, 10)  # the random cases do reach real bets


# 2026-12-01 18:45Z's rules are off here so the older tests keep testing the older rules; NewSystem turns them on.
OLD_RULES = {"mg_fast_adapt": False, "mg_be_first": False, "mg_inst62_prev": False, "mg_rebal": False, "mg_spike": False, "mg_wod_size": False}


class Loop(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        trade.SETTINGS_FILE = os.path.join(self.d, "trade.json")
        journal.FILE = os.path.join(self.d, "journal.jsonl")
        trade.save_settings(dict(OLD_RULES))
        self.calls = []
        self.T0 = 1795000000 - 1795000000 % 300  # a window start
        self.clock = [self.T0 + 30.0]
        self.pos = {}
        self._saved = (account.configured, account.read, trade.quote, trade.place, trade.fetch_top, mgauto._get)
        account.configured = lambda: True
        account.read = lambda what: (200, json.dumps({"positions": self.pos}))
        trade.quote = lambda req: (self.calls.append(("quote", req)), {"live": True, "plan": {"qty": round(req["usd"] / 0.6, 2), "limit": 0.63, "best": 0.6}})[1]
        trade.place = lambda req: (self.calls.append(("place", req)), {"filled": req["qty"], "avg": 0.6, "usd": round(req["qty"] * 0.6, 2), "fee": 0.01})[1]
        trade.fetch_top = lambda slug: (0.40, 0.42)
        self.a = mgauto.Auto(clock=lambda: self.clock[0])

        def fake_get(url, timeout=5):
            self.calls.append(("get", url))
            raise OSError("offline")
        mgauto._get = fake_get
        # a window where the model sees Up far above the 42c ask
        mgauto.entry_orig = mgauto.entry

    def tearDown(self):
        account.configured, account.read, trade.quote, trade.place, trade.fetch_top, mgauto._get = self._saved
        mgauto.entry = mgauto.entry_orig
        shutil.rmtree(self.d, ignore_errors=True)

    def test_off_calls_nobody(self):
        trade.save_settings({"live": True, "daily_loss": 100, "mg_auto": False})
        self.a.step()
        self.assertEqual(self.calls, [])
        self.assertIn("off", self.a.status["why"])

    def test_on_places_the_starting_bid(self):
        trade.save_settings({"live": True, "daily_loss": 100, "mg_auto": True, "mg_start": 2, "mg_max": 100, "mg_goal": 5, "mg_steps": 8})
        mgauto.entry = lambda inp, last=None: {"side": "Up", "stake": 5, "edgeLo": 0.02, "p": 0.7}
        last = self.a.step()
        places = [c[1] for c in self.calls if c[0] == "place"]
        self.assertEqual(len(places), 1)
        o = places[0]
        self.assertEqual((o["side"], o["strategy"], o["auto"], o["server"]), ("Up", "martingale", True, True))
        self.assertEqual(last["stake"], 2.0)
        self.assertEqual(last["step"], 1)
        self.a.step()  # 5 s between orders
        self.assertEqual(len([c for c in self.calls if c[0] == "place"]), 1)

    def test_no_first_bet_at_60_to_70c(self):  # the owner 2026-12-02 08:13Z "Go ahead" (mg_skip_mid)
        trade.save_settings({"live": True, "daily_loss": 100, "mg_auto": True, "mg_start": 2, "mg_max": 100, "mg_goal": 5, "mg_steps": 8})
        mgauto.entry = lambda inp, last=None: {"side": "Up", "stake": 5, "edgeLo": 0.02, "p": 0.8}
        trade.fetch_top = lambda slug: (0.64, 0.65)  # Up 65c
        self.a.step()
        self.assertFalse([c for c in self.calls if c[0] == "place"])
        trade.save_settings({"mg_skip_mid": False})
        self.a.step()
        self.assertEqual(len([c for c in self.calls if c[0] == "place"]), 1)

    def test_no_first_bet_at_70_to_79c(self):  # the owner 2026-12-08 22:28Z "go ahead and turn that on" (mg_skip_70s, off until switched on)
        trade.save_settings({"live": True, "daily_loss": 100, "mg_auto": True, "mg_start": 2, "mg_max": 100, "mg_goal": 5, "mg_steps": 8, "mg_skip_70s": True})
        mgauto.entry = lambda inp, last=None: {"side": "Up", "stake": 5, "edgeLo": 0.02, "p": 0.9}
        trade.fetch_top = lambda slug: (0.74, 0.75)  # Up 75c
        self.a.step()
        self.assertFalse([c for c in self.calls if c[0] == "place"])
        trade.save_settings({"mg_skip_70s": False})
        self.a.step()
        self.assertEqual(len([c for c in self.calls if c[0] == "place"]), 1)

    def test_first_bet_limit_stays_at_the_decision_ask_plus_slip(self):  # loss review 2026-12-09 (mg_deccap, default ON)
        trade.save_settings({"live": True, "daily_loss": 100, "mg_auto": True, "mg_start": 2, "mg_max": 100, "mg_goal": 5, "mg_steps": 8})
        mgauto.entry = lambda inp, last=None: {"side": "Up", "stake": 5, "edgeLo": 0.02, "p": 0.9}
        trade.fetch_top = lambda slug: (0.46, 0.48)  # decided at a 48c ask
        trade.quote = lambda req: {"live": True, "tick": 0.01, "plan": {"qty": 4.0, "limit": 0.80, "best": 0.77}}  # the fresh quote ran to 77c
        self.a.step()
        o = [c[1] for c in self.calls if c[0] == "place"][-1]
        self.assertEqual((o["dec_ask"], o["limit"]), (0.48, 0.51))
        self.assertEqual(mgauto.dec_cap({"mg_deccap": False}, 0.48, 0.80), 0.80)
        self.assertEqual(mgauto.dec_cap({}, 0.48, 0.50), 0.50)  # a lower quote limit stays
        self.assertEqual(mgauto.dec_cap({"slip": 5}, 0.48, 0.80), 0.53)

    def test_no_strong_edge_boost(self):
        # the owner, 2026-11-24 23:23Z: the 5x strong-edge first bet is gone from server Auto
        trade.save_settings({"live": True, "daily_loss": 100, "mg_auto": True, "mg_start": 2, "mg_sure": 3, "mg_max": 100})
        mgauto.entry = lambda inp, last=None: {"side": "Up", "stake": 5, "edgeLo": 0.06, "p": 0.8}
        self.assertEqual(self.a.step()["stake"], 2.0)

    def test_a_regular_bet_counts(self):
        # he bought 10 Down for $6 by hand: an Up bet now must recover it plus the goal
        trade.save_settings({"live": True, "daily_loss": 100, "mg_auto": True, "mg_start": 10, "mg_goal": 1, "mg_max": 100, "mg_steps": 8, "max_usd": 1000, "mg_extra": 0})
        self.pos = {mgauto.slug_for(self.T0): {"netPositionDecimal": "-10", "cost": "6", "realized": "0"}}
        mgauto.entry = lambda inp, last=None: {"side": "Up", "stake": 5, "edgeLo": 0.02, "p": 0.7}
        last = self.a.step()
        px = 0.42 + 0.03
        need = 1 - (0 - 6 - mgauto.fee_for(10, 0.6))
        self.assertGreater(last["stake"], 6)
        self.assertAlmostEqual(last["stake"], mgauto.math.ceil(need / (1 / px - 1 - mgauto.REAL_FEE * (1 - px)) * 100) / 100, places=2)  # sized with the real fee
        self.assertEqual(last["step"], 2)

    def test_with_mg_own_his_bet_is_not_autos_window(self):  # the owner 2026-12-12: Auto leaves his hand shares alone
        trade.save_settings({"live": True, "daily_loss": 100, "mg_auto": True, "mg_start": 10, "mg_goal": 1, "mg_max": 100, "mg_steps": 8, "max_usd": 1000, "mg_extra": 0, "mg_own": True})
        self.addCleanup(setattr, journal, "OWN_ONLY", False)
        self.pos = {mgauto.slug_for(self.T0): {"netPositionDecimal": "-10", "cost": "6", "realized": "0"}}
        mgauto.entry = lambda inp, last=None: {"side": "Up", "stake": 5, "edgeLo": 0.02, "p": 0.7}
        last = self.a.step()
        self.assertEqual((last["stake"], last["step"]), (10.0, 1))  # a plain first bet: nothing of his to win back

    def test_no_entry_after_4_minutes(self):
        trade.save_settings({"live": True, "daily_loss": 100, "mg_auto": True, "mg_toend": False})
        self.clock[0] = self.T0 + 250
        mgauto.entry = lambda inp, last=None: {"side": "Up", "stake": 5, "edgeLo": 0.02, "p": 0.7}
        self.a.step()
        self.assertFalse([c for c in self.calls if c[0] in ("quote", "place")])

    def test_paper_runs_with_trading_off_and_no_key(self):  # the owner 2026-12-02 11:44Z "let's paper trade from now on"
        account.configured = lambda: False
        account.read = lambda what: (_ for _ in ()).throw(AssertionError("paper must not read the exchange"))
        trade.save_settings({"live": False, "daily_loss": 100, "mg_auto": True, "mg_paper": True, "mg_start": 2, "mg_max": 100, "mg_goal": 5, "mg_steps": 8})
        self.assertEqual(journal.BOOK, "paper")
        mgauto.entry = lambda inp, last=None: {"side": "Up", "stake": 5, "edgeLo": 0.02, "p": 0.7}
        self.a.step()
        places = [c[1] for c in self.calls if c[0] == "place"]
        self.assertEqual(len(places), 1)
        self.assertTrue(places[0]["server"])
        self.assertTrue(self.a.status["paper"])

    def test_paper_off_and_trading_off_calls_nobody(self):
        trade.save_settings({"live": False, "daily_loss": 100, "mg_auto": True, "mg_paper": False})
        self.a.step()
        self.assertFalse([c for c in self.calls if c[0] in ("quote", "place")])

    def test_slug(self):
        self.assertEqual(mgauto.slug_for(1795000200), "cpc-btc-updown-5m-" + __import__("time").strftime("%Y-%m-%d-%H%Mz", __import__("time").gmtime(1795000200)).lower())
        self.assertTrue(trade.SLUG_RE.match(mgauto.slug_for(self.T0)))


if __name__ == "__main__":
    unittest.main()


class LateFavourite(unittest.TestCase):
    """the owner, 2026-11-24 (decision card): Auto may buy the late favourite until 4:30, the paper trader's S2_tight rule."""
    def test_signal(self):
        L = mgauto.late_signal
        self.assertEqual(L(150, 30, 0, 0.96, 0.05), "Up")
        self.assertEqual(L(150, -30, 0, 0.05, 0.97), "Down")
        self.assertIsNone(L(150, 12, 0, 0.96, 0.05))      # 15 bps needed before 3:30
        self.assertEqual(L(230, 11, 0, 0.96, 0.05), "Up")  # 10 bps from 3:30
        self.assertIsNone(L(150, 30, -4, 0.96, 0.05))     # moving back toward the target
        self.assertIsNone(L(150, 30, 0, 0.99, 0.02))      # too expensive
        self.assertIsNone(L(150, 30, 0, 0.90, 0.11))      # not a favourite yet
        self.assertEqual(L(70, 30, 0, 0.96, 0.05), "Up")  # from 1:00 (the owner, 2026-11-24)
        self.assertIsNone(L(50, 30, 0, 0.96, 0.05))       # before 1:00
        self.assertIsNone(L(275, 30, 0, 0.96, 0.05))      # after 4:30


class LateLoop(Loop):
    def test_late_bet_after_4_minutes(self):
        trade.save_settings({"live": True, "daily_loss": 100, "mg_auto": True, "mg_start": 15, "max_usd": 1000})
        self.clock[0] = self.T0 + 255
        mgauto.entry = lambda inp, last=None: {"side": None, "why": "past 4:00"}
        now_ms = int(self.clock[0] * 1000)
        self.a.ticks = [(now_ms - 40000, 90300.0), (now_ms - 30000, 90300.0), (now_ms - 100, 90300.0)]
        self.a.basis[self.T0] = 0.0
        self.a.meta[mgauto.slug_for(self.T0)] = (90000.0, self.clock[0])  # BTC 33 bps over the target
        trade.fetch_top = lambda slug: (0.95, 0.96)
        self.a.feed = lambda: None
        last = self.a.step()
        o = [c[1] for c in self.calls if c[0] == "place"][0]
        self.assertEqual((o["side"], o["strategy"], o["auto"], o["server"]), ("Up", "late", True, True))
        self.assertTrue(last["late"]); self.assertEqual(last["stake"], 7.5)  # half the starting bet (the owner 2026-12-01 04:55Z, mg_late_half)
        self.clock[0] += 6
        self.a.step()  # one late bet a window
        self.assertEqual(len([c for c in self.calls if c[0] == "place"]), 1)

    def test_late_obeys_max_bets(self):  # 0825z 12-02: Max bets binds every buy path
        trade.save_settings({"live": True, "daily_loss": 100, "mg_auto": True, "mg_start": 15, "max_usd": 1000, "mg_steps": 2, "mg_max": 300})
        self.clock[0] = self.T0 + 255
        slug = mgauto.slug_for(self.T0)
        journal.add_fill("real", "martingale", slug, "Down", "BUY", 10, 0.6, 6.0, 0.1, at=self.T0 + 5)
        journal.add_fill("real", "martingale", slug, "Up", "BUY", 30, 0.6, 18.0, 0.1, at=self.T0 + 50)
        mgauto.entry = lambda inp, last=None: {"side": None, "why": "past 4:00"}
        now_ms = int(self.clock[0] * 1000)
        self.a.ticks = [(now_ms - 40000, 90300.0), (now_ms - 30000, 90300.0), (now_ms - 100, 90300.0)]
        self.a.basis[self.T0] = 0.0
        self.a.meta[slug] = (90000.0, self.clock[0])
        trade.fetch_top = lambda slug: (0.95, 0.96)
        self.a.feed = lambda: None
        self.a.step()
        self.assertFalse([c for c in self.calls if c[0] == "place" and c[1].get("strategy") == "late"])

    def test_late_any_after_4_on_autos_side(self):  # the owner 09:09Z "after 4:00 ... odds don't matter", 09:18Z "the whole system"
        slug = mgauto.slug_for(self.T0)
        for on, placed in ((False, 0), (True, 1)):
            self.calls.clear(); self.a.late_done = set()
            journal.FILE and open(journal.FILE, "w").close()
            journal.add_fill("real", "martingale", slug, "Down", "BUY", 10, 0.5, 5.0, 0.1, at=self.T0 + 20)  # Auto holds Down
            trade.save_settings({"live": True, "daily_loss": 100, "mg_auto": True, "mg_start": 15, "max_usd": 1000, "mg_late_any": on, "mg_recover": False, "mg_rebal": False})
            self.clock[0] = self.T0 + 245
            mgauto.entry = lambda inp, last=None: {"side": None, "why": "past 4:00"}
            now_ms = int(self.clock[0] * 1000)
            self.a.ticks = [(now_ms - 40000, 90010.0), (now_ms - 30000, 90010.0), (now_ms - 100, 90010.0)]
            self.a.basis[self.T0] = 0.0
            self.a.meta[slug] = (90000.0, self.clock[0])  # 1 bps lead: the old rule never fires
            trade.fetch_top = lambda slug: (0.64, 0.66)  # Down at 36c: the underdog, still Auto's side
            self.a.feed = lambda: None
            self.a.step()
            o = [c[1] for c in self.calls if c[0] == "place" and c[1].get("strategy") == "late"]
            self.assertEqual(len(o), placed)
            if o:
                self.assertEqual(o[0]["side"], "Down")

    def test_any_fav_gates(self):
        slug = mgauto.slug_for(self.T0)
        self.assertEqual(mgauto.any_fav({"t": 250, "askUp": 0.3, "askDown": 0.71}, slug)[0], None)  # Auto holds nothing
        journal.add_fill("real", "martingale", slug, "Up", "BUY", 10, 0.5, 5.0, 0.1, at=self.T0 + 20)
        journal.add_fill("real", "s2", slug, "Down", "BUY", 30, 0.5, 15.0, 0.1, at=self.T0 + 21)  # S2 is not Auto
        self.assertEqual(mgauto.any_fav({"t": 239, "askUp": 0.3, "askDown": 0.71}, slug)[0], None)  # before 4:00
        self.assertEqual(mgauto.any_fav({"t": 250, "askUp": 0.3, "askDown": 0.71}, slug)[:2], ("Up", 0.3))
        self.assertEqual(mgauto.any_fav({"t": 250, "askUp": 0.99, "askDown": 0.02}, slug)[0], None)  # over 98c

    def test_chop_skip_only_when_on(self):  # the owner 2026-12-02 06:52Z (mg_late_chop, OFF by default)
        for on, placed in ((True, 0), (False, 1)):
            self.calls.clear(); self.a.late_done = set()
            trade.save_settings({"live": True, "daily_loss": 100, "mg_auto": True, "mg_start": 15, "max_usd": 1000, "mg_late_chop": on})
            self.clock[0] = self.T0 + 255
            mgauto.entry = lambda inp, last=None: {"side": None, "why": "past 4:00"}
            now_ms = int(self.clock[0] * 1000)
            self.a.ticks = [(now_ms - 40000, 90300.0), (now_ms - 30000, 90300.0), (now_ms - 100, 90300.0)]
            self.a.basis[self.T0] = 0.0
            self.a.meta[mgauto.slug_for(self.T0)] = (90000.0, self.clock[0])
            self.a.wc_hist = [(self.T0 - 300 * i, 6) for i in range(5, 0, -1)]  # 30 crossings in the last 5 windows
            trade.fetch_top = lambda slug: (0.95, 0.96)
            self.a.feed = lambda: None
            self.a.step()
            self.assertEqual(len([c for c in self.calls if c[0] == "place"]), placed)

    def test_server_allows_late_until_4_30_only(self):
        s = trade.save_settings({"live": True, "mg_auto": True, "daily_loss": 40, "mg_toend": False})
        slug = mgauto.slug_for(self.T0)
        req = {"slug": slug, "side": "Up", "action": "BUY", "qty": 10, "limit": 0.97, "nonce": "abcdefgh12", "strategy": "late", "auto": True, "server": True}
        trade.check(req, s, None, 0.01, now=self.T0 + 260)
        trade._last_order[0] = 0.0
        with self.assertRaisesRegex(trade.Refused, "4:30"):
            trade.check({**req, "nonce": "abcdefgh13"}, s, None, 0.01, now=self.T0 + 275)
        trade._last_order[0] = 0.0
        with self.assertRaisesRegex(trade.Refused, "4:00"):
            trade.check({**req, "strategy": "martingale", "nonce": "abcdefgh14"}, s, None, 0.01, now=self.T0 + 260)


class LateSwitch(LateLoop):
    def test_switch_off_stops_the_late_bet(self):
        trade.save_settings({"live": True, "daily_loss": 100, "mg_auto": True, "mg_start": 15, "max_usd": 1000, "mg_late": False})
        self.assertFalse(trade.settings()["mg_late"])
        self.clock[0] = self.T0 + 255
        mgauto.entry = lambda inp, last=None: {"side": None, "why": "past 4:00"}
        now_ms = int(self.clock[0] * 1000)
        self.a.ticks = [(now_ms - 40000, 90300.0), (now_ms - 30000, 90300.0), (now_ms - 100, 90300.0)]
        self.a.basis[self.T0] = 0.0
        self.a.meta[mgauto.slug_for(self.T0)] = (90000.0, self.clock[0])
        trade.fetch_top = lambda slug: (0.95, 0.96)
        self.a.feed = lambda: None
        self.a.step()
        self.assertFalse([c for c in self.calls if c[0] == "place"])

    def test_on_by_default(self):
        self.assertTrue(trade.settings()["mg_late"])


class LateWhy(unittest.TestCase):
    """the owner, 2026-11-24 21:52Z: "diagnostic why didnt we bet after 1 min": the favourite rule says which gate held it."""
    def test_reasons(self):
        C = mgauto.late_check
        self.assertEqual(C(50, 30, 0, 0.96, 0.05), (None, "outside its time"))
        self.assertEqual(C(150, 12, 0, 0.7, 0.3)[1], "Up ahead 12 bps, needs 15")
        self.assertEqual(C(150, -30, 5, 0.05, 0.97)[1], "Down lost 5 bps in the last 30 s")
        self.assertEqual(C(150, 30, 0, 0.90, 0.11)[1], "Up ask 90c, needs 95-98c")
        self.assertEqual(C(150, 30, 0, 0.96, 0.05), ("Up", "Up ahead 30 bps at 96c"))


class LateStatus(Loop):
    def test_status_carries_late_reason(self):
        trade.save_settings({"live": True, "daily_loss": 100, "mg_auto": True, "mg_start": 15, "max_usd": 1000})
        self.clock[0] = self.T0 + 90
        mgauto.entry = lambda inp, last=None: {"side": None, "why": "no edge"}
        now_ms = int(self.clock[0] * 1000)
        self.a.ticks = [(now_ms - 40000, 90090.0), (now_ms - 30000, 90090.0), (now_ms - 100, 90090.0)]
        self.a.basis[self.T0] = 0.0
        self.a.meta[mgauto.slug_for(self.T0)] = (90000.0, self.clock[0])  # 10 bps over the target
        trade.fetch_top = lambda slug: (0.80, 0.81)
        self.a.feed = lambda: None
        self.a.step()
        self.assertEqual(self.a.status["late"], "Up ahead 10 bps, needs 15")
        self.assertFalse([c for c in self.calls if c[0] == "place"])


class NoPingPong(Loop):
    """the owner, 2026-11-25 01:48Z "to much money": 01:40Z flipped 6 times in 20 s around 50c. 01:49Z: the late extra on a
    covered side was good, "but like not to much money ... like for rt now like 10"."""
    def setup_window(self, **kw):
        trade.save_settings({"live": True, "daily_loss": 1000, "mg_auto": True, "mg_start": 15, "mg_goal": 7, "mg_max": 200, "mg_steps": 8, "max_usd": 1000, "mg_recz": 0, "mg_chop": 0, "mg_dwell": 0, **kw})
        mgauto.entry = lambda inp, last=None: {"side": None, "why": "no edge"}
        self.slug = mgauto.slug_for(self.T0)

    def test_switch_that_barely_fills_retries_without_the_wait(self):  # 0445z: 1.27 of 151 filled, then 7 s wait
        self.setup_window(mg_gap=7)
        journal.add_fill("real", "martingale", self.slug, "Up", "BUY", 28, 0.53, 14.84, 0.3, at=self.clock[0] - 30)
        trade.fetch_top = lambda slug: (0.22, 0.24)  # Down 78c
        def thin(req):
            self.calls.append(("place", req))
            journal.add_fill("real", "martingale", self.slug, req["side"], "BUY", 1.27, 0.78, 0.99, 0.02, at=self.clock[0])
            return {"filled": 1.27, "avg": 0.78, "usd": 0.99, "fee": 0.02}
        trade.place = thin
        self.a.step()
        self.assertEqual(len([c for c in self.calls if c[0] == "place"]), 1)
        self.clock[0] += 1.5
        self.a.step()
        self.assertEqual(len([c for c in self.calls if c[0] == "place"]), 2)  # retried at once
        self.clock[0] += 1.5
        self.a.next_at = 0
        self.a.step()
        self.assertEqual(len([c for c in self.calls if c[0] == "place"]), 3)  # still thin: again

    def test_missed_switch_retries_through_the_hold(self):  # the owner 07:21Z "retry harder": 0710z expired at 3:18, then 98c at 4:01
        oz = mgauto.window_z
        self.addCleanup(setattr, mgauto, "window_z", oz)
        self.setup_window(mg_gap=7, mg_dwell=7)
        journal.add_fill("real", "martingale", self.slug, "Up", "BUY", 28, 0.53, 14.84, 0.3, at=self.clock[0] - 30)
        trade.fetch_top = lambda slug: (0.36, 0.38)  # Down 64c
        mgauto.window_z = lambda inp: -0.3  # BTC across toward Down
        miss = lambda req: (self.calls.append(("place", req)), {"filled": 0, "avg": None, "usd": 0, "error": "expired"})[1]
        trade.place = miss
        self.a.above[(self.slug, "Down")] = self.clock[0] - 8  # held 55c+ for 8 s: the Hold switch fires
        self.a.step()
        first = [c[1] for c in self.calls if c[0] == "place"]
        self.assertEqual(len(first), 1)
        self.clock[0] += 1.2
        self.a.above[(self.slug, "Down")] = self.clock[0]  # Hold timer restarted by a flicker
        mgauto.window_z = lambda inp: -0.05
        self.a.step()
        o = [c[1] for c in self.calls if c[0] == "place"]
        self.assertEqual(len(o), 2)  # retried at once, no new 7 s Hold
        self.assertEqual(o[1]["side"], "Down")
        self.assertGreaterEqual(o[1]["limit"], round(o[0]["limit"] + 0.03, 2) - 1e-9)

    def test_missed_switch_retry_dropped_when_the_lead_changes(self):
        oz = mgauto.window_z
        self.addCleanup(setattr, mgauto, "window_z", oz)
        self.setup_window(mg_gap=7, mg_dwell=7)
        journal.add_fill("real", "martingale", self.slug, "Up", "BUY", 28, 0.53, 14.84, 0.3, at=self.clock[0] - 30)
        journal.add_fill("real", "martingale", self.slug, "Down", "BUY", 60, 0.6, 36.0, 0.9, at=self.clock[0] - 20)
        self.a.retry = {self.slug: "Down"}
        trade.fetch_top = lambda slug: (0.62, 0.64)  # Up leads 64c now
        mgauto.window_z = lambda inp: 0.3
        self.a.above[(self.slug, "Up")] = self.clock[0]  # Up only just crossed 55c
        self.a.step()
        self.assertFalse([c for c in self.calls if c[0] == "place"])  # waits the Hold, no carried-over retry
        self.assertNotIn(self.slug, self.a.retry)

    def test_page_sell_stops_recovery_for_the_window(self):  # the owner 07:33Z: 0725z Auto bought back two page sells at 97-99c
        self.setup_window(mg_gap=7, mg_dwell=0, mg_recz=0)
        journal.add_fill("real", "martingale", self.slug, "Up", "BUY", 28, 0.53, 14.84, 0.3, at=self.clock[0] - 30, auto=True)
        journal.add_fill("real", "martingale", self.slug, "Down", "BUY", 60, 0.6, 36.0, 0.9, at=self.clock[0] - 20, auto=True)
        journal.add_fill("real", "martingale", self.slug, "Down", "SELL", 60, 0.95, 57.0, 0.1, at=self.clock[0] - 10, auto=False)
        trade.fetch_top = lambda slug: (0.02, 0.04)  # Down 98c
        self.a.step()
        self.assertFalse([c for c in self.calls if c[0] == "place"])
        self.assertIn("sold from the page", self.a.status.get("recovery", ""))

    def test_auto_sell_does_not_stop_recovery(self):
        w = journal.window_real("x")
        self.assertEqual(w["tap_sold_at"], 0.0)

    def test_refusal_is_written_to_the_reason_log(self):  # 0735z went silent after 1:29
        self.a.log_error("refused: one order a second; wait a moment")
        rows = [json.loads(x) for x in open(os.path.join(os.path.dirname(journal.FILE), "mgauto_reasons.jsonl"))]
        self.assertEqual(rows[-1]["kind"], "error")
        self.assertIn("one order a second", rows[-1]["why"])

    def test_orders_carry_their_rule(self):
        self.setup_window(mg_inst62=True, mg_inst62_trend=False)
        trade.fetch_top = lambda slug: (0.35, 0.37)  # Down 64c
        self.a.step()
        self.assertEqual([c[1] for c in self.calls if c[0] == "place"][0]["rule"], "instant")

    def test_edge_entry_waits_for_the_hold_once_the_window_has_a_bet(self):  # the owner 08:53Z: 0840z edge bought after 0 s
        self.setup_window(mg_gap=0, mg_dwell=7)
        journal.add_fill("real", "martingale", self.slug, "Up", "BUY", 28, 0.53, 14.84, 0.3, at=self.clock[0] - 30)
        trade.fetch_top = lambda slug: (0.36, 0.38)  # Down 64c, just crossed 55c
        mgauto.entry = lambda inp, last=None: {"side": "Down", "why": "edge", "p": 0.8}
        self.a.step()
        self.assertFalse([c for c in self.calls if c[0] == "place"])

    def test_size_by_balance(self):  # the owner 09:47Z: "how can we make this based on how much total money we have"
        self.setup_window(mg_pct=True, mg_start_pct=2.0, mg_goal_pct=1.0, mg_max_pct=50.0, mg_xbet_pct=None)
        account.read = lambda what: (200, json.dumps({"balances": [{"currentBalance": "226.00"}]}) if what == "balance"
                                     else json.dumps({"positions": self.pos}))
        self.a.step()
        s = trade.settings()
        self.assertEqual((s["mg_start"], s["mg_goal"], s["mg_max"]), (4.52, 2.26, 113.0))
        self.assertEqual(s["mg_cover_extra"], 10.0)  # no percent: keeps its dollars
        self.assertIn("balance $226.00", self.a.status["scaled"])

    def test_size_by_balance_off_keeps_dollars(self):
        self.setup_window(mg_pct=False, mg_start_pct=50.0)
        self.a.step()
        self.assertEqual(trade.settings()["mg_start"], 15)

    def test_full_fill_keeps_the_wait(self):
        self.setup_window(mg_gap=7, mg_max=1000)
        journal.add_fill("real", "martingale", self.slug, "Up", "BUY", 28, 0.53, 14.84, 0.3, at=self.clock[0] - 30)
        trade.fetch_top = lambda slug: (0.22, 0.24)
        def full(req):
            self.calls.append(("place", req))
            journal.add_fill("real", "martingale", self.slug, req["side"], "BUY", req["qty"], 0.78, round(req["qty"] * 0.78, 2), 0.02, at=self.clock[0])
            return {"filled": req["qty"], "avg": 0.78, "usd": round(req["qty"] * 0.78, 2), "fee": 0.02}
        trade.place = full
        self.a.step()
        trade.fetch_top = lambda slug: (0.76, 0.78)  # back to Up 78c
        self.clock[0] += 5.5
        self.a.next_at = 0
        self.a.step()
        self.assertEqual(len([c for c in self.calls if c[0] == "place"]), 1)

    def test_switches_allowed_in_the_last_30_s(self):  # the owner 05:13Z: "no there is switches in the last 30"
        self.setup_window()
        journal.add_fill("real", "martingale", self.slug, "Up", "BUY", 35, 0.6, 21.0, 0.3, at=self.T0 + 5)
        trade.fetch_top = lambda slug: (0.20, 0.22)  # Down 80c
        self.clock[0] = self.T0 + 280
        self.a.step()
        self.assertTrue([c for c in self.calls if c[0] == "place"])

    def test_chop_pause_binds_80c_when_the_75c_switch_is_off(self):  # since 09:02Z the 75c switch skips the pause; off = paused
        self.setup_window(mg_chop=3, mg_fast75=False)
        journal.add_fill("real", "martingale", self.slug, "Up", "BUY", 35, 0.6, 21.0, 0.3, at=self.T0 + 5)
        trade.fetch_top = lambda slug: (0.20, 0.22)
        old, wz = mgauto.chop_count, mgauto.window_z
        mgauto.chop_count = lambda *a, **k: 9
        mgauto.window_z = lambda inp: -0.5
        try:
            self.a.step()
        finally:
            mgauto.chop_count, mgauto.window_z = old, wz
        self.assertFalse([c for c in self.calls if c[0] == "place"])

    def test_chop_sells_the_extra_side_once(self):  # the owner 05:11Z: "we should have sold and waited"
        self.setup_window(mg_chop=3, mg_start=21, mg_chopsell=True)
        journal.add_fill("real", "martingale", self.slug, "Up", "BUY", 35.38, 0.61, 21.58, 0.58, at=self.T0 + 9)
        journal.add_fill("real", "martingale", self.slug, "Down", "BUY", 151.7, 0.744, 112.86, 2.01, at=self.T0 + 225)
        self.clock[0] = self.T0 + 240
        trade.quote = lambda req: (self.calls.append(("quote", req)), {"live": True, "plan": {"qty": 116.32, "limit": 0.66, "best": 0.69}})[1]
        old = mgauto.chop_count
        mgauto.chop_count = lambda *a, **k: 9
        try:
            last = self.a.step()
            self.clock[0] += 3; self.a.next_at = 0
            self.a.step()
        finally:
            mgauto.chop_count = old
        sells = [c[1] for c in self.calls if c[0] == "place" and c[1]["action"] == "SELL"]
        self.assertEqual(len(sells), 1); self.assertEqual(sells[0]["side"], "Down"); self.assertTrue(last["chop_sell"])

    def test_no_chop_sell_right_after_a_buy(self):  # 2040z 2026-11-28: sold a 75c switch 3 s after it filled
        self.setup_window(mg_chop=3, mg_start=2, mg_chopsell=True)
        journal.add_fill("real", "martingale", self.slug, "Down", "BUY", 4.07, 0.74, 3.01, 0.05, at=self.T0 + 70)
        journal.add_fill("real", "martingale", self.slug, "Up", "BUY", 34.2, 0.789, 26.98, 0.39, at=self.T0 + 157)
        self.clock[0] = self.T0 + 160
        trade.quote = lambda req: (self.calls.append(("quote", req)), {"live": True, "plan": {"qty": 30.13, "limit": 0.60, "best": 0.68}})[1]
        old = mgauto.chop_count
        mgauto.chop_count = lambda *a, **k: 5
        try:
            self.a.step()
        finally:
            mgauto.chop_count = old
        self.assertFalse([c for c in self.calls if c[0] == "place" and c[1]["action"] == "SELL"])

    def test_no_switch_after_a_chop_sell(self):  # 2040z / 2125z 2026-11-28: re-bought the sold side 3-6 s later at 79-85c
        self.setup_window(mg_chop=3, mg_start=2, mg_chopsell=True, mg_dwell=0, mg_recz=0)
        journal.add_fill("real", "martingale", self.slug, "Down", "BUY", 4.07, 0.74, 3.01, 0.05, at=self.T0 + 70)
        journal.add_fill("real", "martingale", self.slug, "Up", "BUY", 34.2, 0.789, 26.98, 0.39, at=self.T0 + 120)
        journal.add_fill("real", "martingale", self.slug, "Up", "SELL", 30.13, 0.68, 20.49, 0.46, at=self.T0 + 160)
        self.a.chop_sold = {self.slug}
        self.clock[0] = self.T0 + 166
        trade.fetch_top = lambda slug: (0.84, 0.85)  # Up 85c
        self.a.step()
        self.assertFalse([c for c in self.calls if c[0] == "place"])
        self.assertIn("sold on chop", self.a.status.get("recovery", ""))

    def test_chop_sell_off(self):
        self.setup_window(mg_chop=3, mg_start=21, mg_chopsell=False)
        journal.add_fill("real", "martingale", self.slug, "Up", "BUY", 35.38, 0.61, 21.58, 0.58, at=self.T0 + 9)
        journal.add_fill("real", "martingale", self.slug, "Down", "BUY", 151.7, 0.744, 112.86, 2.01, at=self.T0 + 225)
        self.clock[0] = self.T0 + 240
        old = mgauto.chop_count
        mgauto.chop_count = lambda *a, **k: 9
        try:
            self.a.step()
        finally:
            mgauto.chop_count = old
        self.assertFalse([c for c in self.calls if c[0] == "place"])

    def test_no_switch_near_50(self):
        self.setup_window()
        journal.add_fill("real", "martingale", self.slug, "Up", "BUY", 28, 0.53, 14.84, 0.3, at=self.T0)
        trade.fetch_top = lambda slug: (0.46, 0.47)  # Up 46/47c: Down favoured at 54c
        self.a.step()
        self.assertFalse([c for c in self.calls if c[0] == "place"])
        self.assertIn("50/50", self.a.status.get("recovery", ""))

    def test_gap_between_bets(self):  # 8 s by default (mg_gap), odds calm
        self.setup_window()
        journal.add_fill("real", "martingale", self.slug, "Up", "BUY", 28, 0.53, 14.84, 0.3, at=self.clock[0] - 3)
        trade.fetch_top = lambda slug: (0.36, 0.38)  # Down 64c
        self.a.step()
        self.assertFalse([c for c in self.calls if c[0] == "place"])
        self.clock[0] += 5
        self.a.next_at = 0
        self.a.step()
        o = [c[1] for c in self.calls if c[0] == "place"]
        self.assertEqual(o[0]["side"], "Down")

    def test_wait_is_the_base_whatever_the_move(self):  # research/btc5m_gap: the move stretch never helped, so it is off
        trade.save_settings({"mg_gap": 8})
        s = trade.settings()
        self.assertEqual(self.a.wait(s, 100.0), 8.0)
        self.a.odds = [(90.0, 0.40), (95.0, 0.60), (100.0, 0.50)]           # 20c swing in 20 s: still measured
        self.assertAlmostEqual(self.a.move(100.0), 20.0)
        self.assertAlmostEqual(self.a.wait(s, 100.0), 8.0)

    def test_default_gap_is_5(self):
        self.assertEqual(mgauto.gap_of({}), 5.0)
        self.assertEqual(trade.DEFAULTS["mg_gap"], 5.0)

    def test_no_switch_until_btc_is_1_sd_toward_the_new_side(self):
        self.setup_window(mg_recz=1.0)
        journal.add_fill("real", "martingale", self.slug, "Up", "BUY", 28, 0.53, 14.84, 0.3, at=self.clock[0] - 30)
        trade.fetch_top = lambda slug: (0.36, 0.38)  # Down 64c
        old = mgauto.window_z
        try:
            mgauto.window_z = lambda inp: -0.6       # Down ahead, but only 0.6 sd: a coin flip that whipsaws
            self.a.step()
            self.assertFalse([c for c in self.calls if c[0] == "place"])
            self.assertIn("needs 1.0", self.a.status.get("recovery", ""))
            mgauto.window_z = lambda inp: None       # no price or target: never switch blind
            self.a.next_at = 0
            self.a.step()
            self.assertFalse([c for c in self.calls if c[0] == "place"])
            mgauto.window_z = lambda inp: 1.4        # Up ahead by 1.4 sd while Down is priced the favourite: no
            self.a.next_at = 0
            self.a.step()
            self.assertFalse([c for c in self.calls if c[0] == "place"])
            mgauto.window_z = lambda inp: -1.2       # Down ahead by 1.2 sd: switch
            self.a.next_at = 0
            self.a.step()
            o = [c[1] for c in self.calls if c[0] == "place"]
            self.assertEqual(o[0]["side"], "Down")
        finally:
            mgauto.window_z = old

    def test_chop_count(self):
        T = 1000
        ticks = [((T + i) * 1000, 90010.0 if i % 10 < 5 else 89990.0) for i in range(0, 60)]  # flips every 5 s
        self.assertEqual(mgauto.chop_count(ticks, 0.0, 90000.0, T, T + 59), 11)
        self.assertEqual(mgauto.chop_count(ticks, 0.0, 90000.0, T, T + 59, win=12), 2)
        self.assertEqual(mgauto.chop_count(ticks, 50.0, 90000.0, T, T + 59), 0)   # basis moves it all above the line
        self.assertEqual(mgauto.chop_count(ticks, 0.0, None, T, T + 59), 0)

    def test_pause_while_choppy(self):
        self.setup_window(mg_chop=3)
        journal.add_fill("real", "martingale", self.slug, "Up", "BUY", 28, 0.53, 14.84, 0.3, at=self.clock[0] - 30)
        trade.fetch_top = lambda slug: (0.36, 0.38)  # Down 64c: recovery would buy Down
        old = mgauto.chop_count
        try:
            mgauto.chop_count = lambda *a, **k: 4
            self.a.step()
            self.assertFalse([c for c in self.calls if c[0] == "place"])
            self.assertIn("paused", self.a.status["why"])
            mgauto.chop_count = lambda *a, **k: 1
            self.a.next_at = 0
            self.a.step()
            self.assertEqual([c[1] for c in self.calls if c[0] == "place"][0]["side"], "Down")
        finally:
            mgauto.chop_count = old

    def test_chop_pause_lifts_on_a_clear_direction(self):  # 0740z: the pause held while Down ran to 99c
        self.setup_window(mg_chop=3)
        oz, oc = mgauto.window_z, mgauto.chop_count
        self.addCleanup(setattr, mgauto, "window_z", oz)
        self.addCleanup(setattr, mgauto, "chop_count", oc)
        journal.add_fill("real", "martingale", self.slug, "Up", "BUY", 28, 0.53, 14.84, 0.3, at=self.clock[0] - 30)
        trade.fetch_top = lambda slug: (0.26, 0.28)  # Down 74c
        mgauto.chop_count = lambda *a, **k: 6
        mgauto.window_z = lambda inp: -0.5  # not yet a direction
        self.a.step()
        self.assertFalse([c for c in self.calls if c[0] == "place"])
        self.assertIn("paused", self.a.status["why"])
        mgauto.window_z = lambda inp: -1.8  # BTC 1.8 sd toward Down, Down leads
        self.a.next_at = 0
        self.clock[0] += 1
        self.a.step()
        self.assertEqual([c[1] for c in self.calls if c[0] == "place"][0]["side"], "Down")

    def test_75c_switch_waits_for_the_chop_pause_all_window(self):  # the owner 2026-11-30 23:44Z "Deploy whole window" (was the 09:02Z exemption)
        self.setup_window(mg_chop=3)
        oz, oc = mgauto.window_z, mgauto.chop_count
        self.addCleanup(setattr, mgauto, "window_z", oz)
        self.addCleanup(setattr, mgauto, "chop_count", oc)
        journal.add_fill("real", "martingale", self.slug, "Up", "BUY", 28, 0.53, 14.84, 0.3, at=self.clock[0] - 30)
        mgauto.chop_count = lambda *a, **k: 6
        mgauto.window_z = lambda inp: -0.3  # across toward Down, well under 1.5 sd
        trade.fetch_top = lambda slug: (0.30, 0.32)  # Down 70c: still paused
        self.a.step()
        self.assertFalse([c for c in self.calls if c[0] == "place"])
        trade.fetch_top = lambda slug: (0.20, 0.22)  # Down 80c: the 75c switch still waits while it is choppy
        self.a.next_at = 0
        self.clock[0] += 1
        self.a.step()
        self.assertFalse([c for c in self.calls if c[0] == "place"])
        self.assertIn("paused", self.a.status["why"])

    def test_no_75c_switch_in_a_choppy_last_30_s(self):  # the owner 09:05Z: "we should just avoid the betting"
        self.setup_window(mg_chop=3)
        oz, oc = mgauto.window_z, mgauto.chop_count
        self.addCleanup(setattr, mgauto, "window_z", oz)
        self.addCleanup(setattr, mgauto, "chop_count", oc)
        journal.add_fill("real", "martingale", self.slug, "Up", "BUY", 28, 0.53, 14.84, 0.3, at=self.T0 + 5)
        mgauto.chop_count = lambda *a, **k: 9
        mgauto.window_z = lambda inp: -0.3
        trade.fetch_top = lambda slug: (0.20, 0.22)  # Down 80c
        self.clock[0] = self.T0 + 285
        self.a.step()
        self.assertFalse([c for c in self.calls if c[0] == "place"])
        self.assertIn("paused", self.a.status["why"])

    def test_no_75c_switch_in_a_choppy_window_after_4_00(self):  # 0205z 2026-11-30: $43.84 Up at 76c at 4:09, 9 crossings; the owner "Sure"
        self.setup_window(mg_chop=3)
        oz, oc = mgauto.window_z, mgauto.chop_count
        self.addCleanup(setattr, mgauto, "window_z", oz)
        self.addCleanup(setattr, mgauto, "chop_count", oc)
        journal.add_fill("real", "martingale", self.slug, "Down", "BUY", 6, 0.73, 4.34, 0.1, at=self.T0 + 120)
        mgauto.chop_count = lambda *a, **k: 9
        mgauto.window_z = lambda inp: 0.12
        trade.fetch_top = lambda slug: (0.76, 0.78)  # Up 78c
        self.clock[0] = self.T0 + 249
        self.a.step()
        self.assertFalse([c for c in self.calls if c[0] == "place"])
        self.assertIn("paused", self.a.status["why"])

    def test_settle_projection(self):  # the owner 09:36Z: Polymarket US settles on the last-60-s average
        T = 1000
        ticks = [((T + 240 + i) * 1000, 100.0 if i <= 30 else 80.0) for i in range(0, 61)]  # 4:00-4:30 at 100, then 80
        # at 4:50: 4:01-4:30 = 30 s at 100, 4:31-4:50 = 20 s at 80, 10 s left at the price now (80)
        self.assertAlmostEqual(mgauto.settle_projection(ticks, T, T + 290, 80.0), (30 * 100 + 30 * 80) / 60)
        self.assertAlmostEqual(mgauto.settle_projection(ticks, T, T + 241, 80.0), (100 + 59 * 80) / 60)

    def test_chop_default(self):
        self.assertEqual(mgauto.chop_of({}), 3)
        trade.save_settings({"mg_chop": 0})
        self.assertEqual(mgauto.chop_of(trade.settings()), 0)

    def test_switch_waits_until_the_side_holds_55c(self):  # the owner 03:23Z: "stays for 7 sec ... then bet the other side"
        self.setup_window(mg_dwell=7)
        journal.add_fill("real", "martingale", self.slug, "Up", "BUY", 28, 0.53, 14.84, 0.3, at=self.clock[0] - 30)
        trade.fetch_top = lambda slug: (0.36, 0.38)  # Down 64c
        self.a.step()
        self.assertFalse([c for c in self.calls if c[0] == "place"])
        self.assertIn("switch at 7 s", self.a.status.get("recovery", ""))
        self.clock[0] += 4
        self.a.next_at = 0
        self.a.step()
        self.assertFalse([c for c in self.calls if c[0] == "place"])
        self.clock[0] += 3
        self.a.next_at = 0
        self.a.step()
        self.assertEqual([c[1] for c in self.calls if c[0] == "place"][0]["side"], "Down")

    def test_held_switch_needs_btc_across_not_1_sd(self):  # the owner 04:05Z: "for now fix the seconds"
        self.setup_window(mg_dwell=7, mg_recz=1.0)
        journal.add_fill("real", "martingale", self.slug, "Up", "BUY", 28, 0.53, 14.84, 0.3, at=self.clock[0] - 30)
        trade.fetch_top = lambda slug: (0.36, 0.38)  # Down 64c
        wz = mgauto.window_z
        try:
            mgauto.window_z = lambda inp: -0.4  # across toward Down, under 1 sd
            self.a.step()
            self.assertFalse([c for c in self.calls if c[0] == "place"])
            self.clock[0] += 7; self.a.next_at = 0
            mgauto.window_z = lambda inp: 0.1  # not across yet
            self.a.step()
            self.assertFalse([c for c in self.calls if c[0] == "place"])
            self.assertIn("not across the target", self.a.status.get("recovery", ""))
            self.clock[0] += 1; self.a.next_at = 0
            mgauto.window_z = lambda inp: -0.4
            self.a.step()
            self.assertEqual([c[1] for c in self.calls if c[0] == "place"][0]["side"], "Down")
        finally:
            mgauto.window_z = wz

    def test_dwell_restarts_when_the_side_drops_below_55(self):
        self.setup_window(mg_dwell=7)
        journal.add_fill("real", "martingale", self.slug, "Up", "BUY", 28, 0.53, 14.84, 0.3, at=self.clock[0] - 30)
        trade.fetch_top = lambda slug: (0.36, 0.38)  # Down 64c
        self.a.step()
        self.clock[0] += 5
        trade.fetch_top = lambda slug: (0.48, 0.50)  # Down back to 52c
        self.a.next_at = 0
        self.a.step()
        self.clock[0] += 3
        trade.fetch_top = lambda slug: (0.36, 0.38)
        self.a.next_at = 0
        self.a.step()
        self.assertFalse([c for c in self.calls if c[0] == "place"])

    def test_dwell_default(self):
        self.assertEqual(mgauto.dwell_of({}), 7.0)
        self.assertEqual(trade.DEFAULTS["mg_dwell"], 7.0)
        trade.save_settings({"mg_dwell": 0})
        self.assertEqual(mgauto.dwell_of(trade.settings()), 0.0)

    def test_z_gate_off_with_0(self):
        trade.save_settings({"mg_recz": 0})
        self.assertEqual(mgauto.min_z_of(trade.settings()), 0.0)
        self.assertEqual(mgauto.min_z_of({}), 1.0)

    def test_window_z_sign(self):
        inp = {"t": 100, "price": 90300.0, "strike": 90000.0, "sig5": 8.0}
        self.assertGreater(mgauto.window_z(inp), 1)
        self.assertLess(mgauto.window_z(dict(inp, price=89700.0)), -1)
        self.assertIsNone(mgauto.window_z(dict(inp, strike=None)))

    def late_fire(self):
        self.clock[0] = self.T0 + 200
        now_ms = int(self.clock[0] * 1000)
        self.a.ticks = [(now_ms - 40000, 90300.0), (now_ms - 30000, 90300.0), (now_ms - 100, 90300.0)]
        self.a.basis[self.T0] = 0.0
        self.a.meta[self.slug] = (90000.0, self.clock[0])  # 33 bps over the target
        trade.fetch_top = lambda slug: (0.95, 0.96)
        self.a.feed = lambda: None
        self.a.step()
        return [c[1] for c in self.calls if c[0] == "quote"]

    def test_late_extra_on_covered_side_is_10(self):
        self.setup_window(mg_start=21, mg_recover=False)
        journal.add_fill("real", "martingale", self.slug, "Up", "BUY", 86.89, 0.67, 58.24, 1.0, at=self.T0 + 5)  # Up wins +$27.65
        self.assertEqual(self.late_fire()[0]["usd"], 10.0)

    def test_extra_bet_box(self):
        self.setup_window(mg_start=21, mg_recover=False, mg_cover_extra=25)  # the box, not capped by the starting bid
        journal.add_fill("real", "martingale", self.slug, "Up", "BUY", 86.89, 0.67, 58.24, 1.0, at=self.T0 + 5)
        self.assertEqual(self.late_fire()[0]["usd"], 25.0)

    def test_extra_bet_box_zero_is_off(self):
        self.setup_window(mg_start=21, mg_recover=False, mg_cover_extra=0)
        journal.add_fill("real", "martingale", self.slug, "Up", "BUY", 86.89, 0.67, 58.24, 1.0, at=self.T0 + 5)
        self.assertEqual(self.late_fire(), [])
        self.assertIn("extra bets are off", self.a.status["late"])

    def test_late_on_empty_window_is_the_starting_bid(self):
        self.setup_window(mg_start=21, mg_recover=False, mg_late_half=False)
        self.assertEqual(self.late_fire()[0]["usd"], 21.0)

    def test_late_bet_is_half_the_starting_bid(self):  # the owner 2026-12-01 04:55Z: "Like half of the already starting bet"
        self.setup_window(mg_start=21, mg_recover=False)
        self.assertEqual(self.late_fire()[0]["usd"], 10.5)


class LowBalance(Loop):  # the owner 2026-11-30 23:47Z ("Yeah bet"): one push under $300, re-armed at $320
    def test_one_push_per_crossing(self):
        pushes, bal = [], ["450.00"]
        self.a.notify = lambda t, b: (pushes.append((t, b)), "sent")[1]
        account.read = lambda what: (200, json.dumps({"balances": [{"currentBalance": bal[0]}]} if what == "balance" else {"positions": self.pos}))
        def win(v):
            bal[0] = v
            self.clock[0] += 300
            self.a.watch_balance(self.clock[0])
        win("450.00"); win("299.50"); win("250.00"); win("310.00"); win("295.00")
        self.assertEqual(len(pushes), 1)
        self.assertIn("$299.50", pushes[0][1])
        self.a = mgauto.Auto(clock=lambda: self.clock[0]); self.a.notify = lambda t, b: (pushes.append((t, b)), "sent")[1]
        win("280.00")  # a restart remembers the push was sent
        self.assertEqual(len(pushes), 1)
        win("325.00"); win("290.00")  # back over $320, then under $300 again: a second push
        self.assertEqual(len(pushes), 2)
        self.assertTrue(self.a.status["low_balance"])

    def test_once_a_window(self):
        reads = []
        account.read = lambda what: (reads.append(what), (200, json.dumps({"balances": [{"currentBalance": "400"}]})))[1]
        self.a.watch_balance(self.clock[0]); self.a.watch_balance(self.clock[0] + 1)
        self.assertEqual(reads, ["balance"])


class Log75(Loop):  # the owner 2026-12-01 03:54Z: "75 cents switch isn't fast enough": log when the other side reaches 75c
    def rows(self):
        f = os.path.join(os.path.dirname(journal.FILE), "mgauto_reasons.jsonl")
        if not os.path.exists(f):
            return []
        with open(f) as fh:
            return [json.loads(x)["why"] for x in fh if '"75c"' in x]

    def test_reach_and_switch_delay(self):
        st, slug = self.T0, mgauto.slug_for(self.T0)
        inp = {"askUp": 0.24, "askDown": 0.78, "bidUp": 0.22, "price": 100.0, "strike": 100.0}
        up = {"n": 1, "legs": {"Up": 6.0}}
        self.a.log_75({}, slug, st, st + 240, inp, up, 2, 3)
        self.a.log_75({}, slug, st, st + 241, inp, up, 2, 3)  # still 78c: no second line
        self.a.log_75({}, slug, st, st + 244.5, inp, {"n": 2, "legs": {"Up": 6.0, "Down": 50.0}}, 2, 3)
        r = self.rows()
        self.assertEqual(len(r), 2)
        self.assertIn("Down reached 78c at +240.0 s holding Up", r[0])
        self.assertIn("switched to Down 4.5 s after", r[1])

    def test_a_sell_that_flips_the_larger_leg_is_not_called_a_switch(self):
        # 2026-12-02 1340z (paper): Down 4.22 and Up 11.86 held, Down reached 75c, the spike sell took Up down to 4.22: the
        # log said "switched to Down" although no Down was bought
        st, slug = self.T0, mgauto.slug_for(self.T0)
        before = {"n": 2, "legs": {"Down": 4.22, "Up": 11.86}}
        self.a.log_75({}, slug, st, st + 275, {"askUp": 0.22, "askDown": 0.79}, before, 1, 3)
        self.a.log_75({}, slug, st, st + 277.4, {"askUp": 0.44, "askDown": 0.66}, {"n": 3, "legs": {"Down": 4.22, "Up": 4.20}}, 1, 3)
        r = self.rows()
        self.assertIn("sold the other side 2.4 s after Down reached 70c (no buy of Down)", r[-1])
        self.assertFalse(any("switched" in x for x in r))

    def test_fell_back(self):
        st, slug = self.T0, mgauto.slug_for(self.T0)
        up = {"n": 1, "legs": {"Up": 6.0}}
        self.a.log_75({}, slug, st, st + 200, {"askUp": 0.24, "askDown": 0.76}, up, 4, 3)
        self.a.log_75({}, slug, st, st + 210, {"askUp": 0.40, "askDown": 0.62}, up, 4, 3)
        self.assertIn("fell back under 72c 10.0 s later", self.rows()[-1])


class WindowChopSell(Loop):  # the owner 2026-12-01 04:37Z: "we sell when it's choppy ... the position is not worth it"
    def test_counts_crossings_across_the_whole_window(self):
        slug = mgauto.slug_for(self.T0)
        for i, px in enumerate([101, 99, 99, 101, 102, 98]):  # crossings at the 2nd, 4th and 6th tick, minutes apart
            self.a.ticks = [((self.T0 + 60 * i) * 1000, float(px))]
            n = self.a.win_cross(slug, self.T0, {"strike": 100.0})
        self.assertEqual(n, 3)
        self.assertEqual(self.a.win_cross(mgauto.slug_for(self.T0 + 300), self.T0 + 300, {"strike": 100.0}), 0)  # new window

    def test_sells_the_held_side_once(self):
        trade.save_settings({"live": True, "mg_start": 4})
        slug = mgauto.slug_for(self.T0)
        journal.add_fill("real", "martingale", slug, "Up", "BUY", 40, 0.6, 24.0, 0.3, at=self.clock[0] - 30)
        trade.quote = lambda req: (self.calls.append(("quote", req)), {"live": True, "plan": {"qty": 40.0, "limit": 0.5, "best": 0.52}})[1]
        r = self.a.chop_sell(trade.settings(), slug, {"askUp": 0.55, "bidUp": 0.52}, self.clock[0], why="BTC crossed the target 3 times this window")
        self.assertTrue(r and r["chop_sell"])
        p = [c[1] for c in self.calls if c[0] == "place"]
        self.assertEqual((p[0]["action"], p[0]["side"], p[0]["rule"]), ("SELL", "Up", "chop_sell"))
        self.assertIsNone(self.a.chop_sell(trade.settings(), slug, {"askUp": 0.55, "bidUp": 0.52}, self.clock[0] + 5, why="again"))


class InstantButtons(Loop):
    """the owner, 2026-11-25 02:33Z: "sure and lets do intant bet on 62 odds button as well"."""
    def setup_window(self, **kw):
        trade.save_settings({"live": True, "daily_loss": 1000, "mg_auto": True, "mg_start": 15, "mg_goal": 7, "mg_max": 200, "mg_steps": 8, "max_usd": 1000, "mg_dwell": 0, **kw})
        mgauto.entry = lambda inp, last=None: {"side": None, "why": "no edge"}
        self.slug = mgauto.slug_for(self.T0)

    def test_defaults(self):
        s = trade.settings()
        self.assertTrue(s["mg_fast75"]); self.assertFalse(s["mg_inst62"])

    def test_instant_62_off_by_default(self):
        self.setup_window()
        trade.fetch_top = lambda slug: (0.35, 0.37)  # Down 65c
        self.a.step()
        self.assertFalse([c for c in self.calls if c[0] == "place"])

    def test_instant_62_trend_gate(self):
        # the owner, 2026-11-28 19:36Z: only after a one-way, quiet hour, and only on that side
        import autotune
        self.setup_window(mg_inst62=True)
        trade.fetch_top = lambda slug: (0.35, 0.37)  # Down 65c
        self.a.step()
        self.assertFalse([c for c in self.calls if c[0] == "place"])
        self.assertIn("trend gate", self.a.status.get("instant", ""))
        start = int(self.clock[0] // 300 * 300)
        tu = self.a.tuner
        def win(st, winner, lead):
            steps = [(k * 0.25, 0.5, 0.52, None, None, 0.0, 0.5, 0.0, lead) for k in range(1, 1181)]
            return {"start": st, "strike": 1.0, "rows": [], "qt": [], "steps": steps, "odds": [], "winner": winner, "basis": 0.0}
        for i in range(1, 11):
            tu.win[start - i * 300] = win(start - i * 300, "Down" if i != 3 else "Up", -5.0)
        ok, why = tu.gate62(start, "Up")
        self.assertFalse(ok); self.assertIn("went Down", why)
        ok, why = tu.gate62(start, "Down")
        self.assertTrue(ok, why)
        self.calls.clear(); self.a.next_at = 0
        self.a.step()
        self.assertEqual([c[1]["side"] for c in self.calls if c[0] == "place"][:1], ["Down"])

    def test_instant_62_on(self):
        self.setup_window(mg_inst62=True, mg_inst62_trend=False)
        trade.fetch_top = lambda slug: (0.35, 0.37)  # Down 65c
        last = self.a.step()
        o = [c[1] for c in self.calls if c[0] == "place"]
        self.assertEqual(o[0]["side"], "Down"); self.assertTrue(last["instant"])
        q = [c[1] for c in self.calls if c[0] == "quote"][0]
        self.assertEqual(q["usd"], 15.0)

    def test_instant_62_retries_in_1s_after_a_clean_miss(self):
        # 2026-11-28 ("we are way to slow"): an IOC that expired untouched bought nothing, so the next try is ~1 s away, not 5
        self.setup_window(mg_inst62=True, mg_inst62_trend=False)
        trade.fetch_top = lambda slug: (0.35, 0.37)  # Down 65c
        trade.place = lambda req: (self.calls.append(("place", req)), {"http": 200, "filled": 0.0, "avg": None, "usd": 0.0, "fee": 0.0})[1]
        now = self.clock[0]
        self.a.step()
        self.assertLessEqual(self.a.next_at - now, 1.2)
        self.assertIn("lat", [c[1] for c in self.calls if c[0] == "place"][0])

    def test_auto_quote_uses_the_socket_and_skips_reads(self):
        class Relay:
            def get(self, slug):
                return {"bid": 0.35, "ask": 0.37, "recv_ms": 0}
        self.setup_window(mg_inst62=True, mg_inst62_trend=False)
        self.a.relay = Relay()
        self.a.step()
        q = [c[1] for c in self.calls if c[0] == "quote"][0]
        self.assertEqual(q["top"], [0.35, 0.37]); self.assertTrue(q["fast"])

    def test_instant_62_not_past_65(self):
        # the owner, 2026-11-25 03:26Z: "it hit way to late at 78"
        self.setup_window(mg_inst62=True, mg_inst62_trend=False)
        trade.fetch_top = lambda slug: (0.20, 0.22)  # Down 80c
        self.a.step()
        self.assertFalse([c for c in self.calls if c[0] == "place"])
        self.assertIn("past 62-65c", self.a.status.get("instant", ""))

    def test_instant_62_limit_capped(self):
        self.setup_window(mg_inst62=True, mg_inst62_trend=False)
        trade.fetch_top = lambda slug: (0.36, 0.37)  # Down 64c
        trade.quote = lambda req: (self.calls.append(("quote", req)), {"live": True, "plan": {"qty": 22, "limit": 0.67, "best": 0.64}})[1]
        self.a.step()
        o = [c[1] for c in self.calls if c[0] == "place"]
        self.assertEqual(o[0]["side"], "Down"); self.assertLessEqual(o[0]["limit"], 0.66)

    def test_instant_says_why_it_waits(self):
        self.setup_window(mg_inst62=True, mg_inst62_trend=False)
        trade.fetch_top = lambda slug: (0.42, 0.44)  # Down 58c
        self.a.step()
        self.assertIn("waiting for 62c (Down 58c)", self.a.status.get("instant", ""))
        journal.add_fill("real", "martingale", self.slug, "Up", "BUY", 28, 0.53, 14.84, 0.3, at=self.clock[0])
        self.a.next_at = 0
        self.a.step()
        self.assertEqual(self.a.status.get("instant"), "window already has a bet")

    def test_instant_62_ignores_chop(self):  # the owner 06:00Z: 0600z was paused for chop 7 s in, with no bet in the window
        self.setup_window(mg_inst62=True, mg_inst62_trend=False, mg_chop=3)
        trade.fetch_top = lambda slug: (0.35, 0.37)  # Down 64c
        old = mgauto.chop_count
        try:
            mgauto.chop_count = lambda *a, **k: 5
            self.a.step()
            o = [c[1] for c in self.calls if c[0] == "place"]
            self.assertEqual(o[0]["side"], "Down")
        finally:
            mgauto.chop_count = old

    def test_instant_62_not_below(self):
        self.setup_window(mg_inst62=True, mg_inst62_trend=False)
        trade.fetch_top = lambda slug: (0.40, 0.42)  # Down 60c
        self.a.step()
        self.assertFalse([c for c in self.calls if c[0] == "place"])

    def test_fast_switch_skips_the_wait(self):
        self.setup_window(mg_gap=30)
        journal.add_fill("real", "martingale", self.slug, "Up", "BUY", 28, 0.53, 14.84, 0.3, at=self.clock[0] - 2)
        trade.fetch_top = lambda slug: (0.20, 0.22)  # Down 80c
        mgauto.window_z = lambda inp: -2.0  # BTC 2 sd toward Down
        try:
            self.a.step()
        finally:
            mgauto.window_z = self.wz
        o = [c[1] for c in self.calls if c[0] == "place"]
        self.assertEqual(o[0]["side"], "Down")

    def test_fast_switch_at_75_needs_only_the_crossing(self):
        # the owner 04:55Z: "just crossing"
        self.setup_window(mg_gap=30)
        journal.add_fill("real", "martingale", self.slug, "Up", "BUY", 28, 0.53, 14.84, 0.3, at=self.clock[0] - 2)
        trade.fetch_top = lambda slug: (0.22, 0.24)  # Down 78c
        mgauto.window_z = lambda inp: -0.3
        try:
            self.a.step()
        finally:
            mgauto.window_z = self.wz
        self.assertEqual([c[1] for c in self.calls if c[0] == "place"][0]["side"], "Down")

    def test_fast_switch_at_75_not_before_crossing(self):
        self.setup_window(mg_gap=30)
        journal.add_fill("real", "martingale", self.slug, "Up", "BUY", 28, 0.53, 14.84, 0.3, at=self.clock[0] - 2)
        trade.fetch_top = lambda slug: (0.22, 0.24)
        mgauto.window_z = lambda inp: 0.1
        try:
            self.a.step()
        finally:
            mgauto.window_z = self.wz
        self.assertFalse([c for c in self.calls if c[0] == "place"])

    def test_fast_switch_needs_btc_across_even_with_sd_bar_off(self):
        # the owner, 03:34Z: 75c and BTC crossed to that side
        self.setup_window(mg_gap=30, mg_recz=0)
        journal.add_fill("real", "martingale", self.slug, "Up", "BUY", 28, 0.53, 14.84, 0.3, at=self.clock[0] - 2)
        trade.fetch_top = lambda slug: (0.22, 0.24)  # Down 78c
        mgauto.window_z = lambda inp: 0.2  # BTC still above the target (Up side)
        try:
            self.assertFalse(self.a.fast_ok(trade.settings(), {"askUp": 0.24, "askDown": 0.78}))
            mgauto.window_z = lambda inp: -0.2  # crossed to Down: fires with the sd bar off
            self.assertTrue(self.a.fast_ok(trade.settings(), {"askUp": 0.24, "askDown": 0.78}))
        finally:
            mgauto.window_z = self.wz

    def test_fast_switch_trusts_75c_when_btc_is_a_hair_from_the_target(self):
        # the owner, 2026-11-28 19:32Z: 1600z Up 75-77c for ~14 s with z -0.02..-0.07; it bought at 97c instead
        self.setup_window(mg_gap=30, mg_recz=0)
        journal.add_fill("real", "martingale", self.slug, "Down", "BUY", 28, 0.53, 14.84, 0.3, at=self.clock[0] - 2)
        try:
            mgauto.window_z = lambda inp: -0.05  # a hair under the target
            self.assertTrue(self.a.fast_ok(trade.settings(), {"askUp": 0.76, "askDown": 0.26}))
            mgauto.window_z = lambda inp: -0.15  # clearly on the other side: still blocked
            self.assertFalse(self.a.fast_ok(trade.settings(), {"askUp": 0.76, "askDown": 0.26}))
        finally:
            mgauto.window_z = self.wz

    def test_below_70_keeps_the_sd_bar_and_wait(self):
        self.setup_window(mg_gap=30)
        journal.add_fill("real", "martingale", self.slug, "Up", "BUY", 28, 0.53, 14.84, 0.3, at=self.clock[0] - 2)
        trade.fetch_top = lambda slug: (0.33, 0.35)  # Down 67c (under the 70c instant switch, 2026-12-01)
        mgauto.window_z = lambda inp: -0.7
        try:
            self.a.step()
        finally:
            mgauto.window_z = self.wz
        self.assertFalse([c for c in self.calls if c[0] == "place"])
        self.assertIn("sd toward Down", self.a.status.get("recovery", ""))

    def test_fast_switch_off_waits(self):
        self.setup_window(mg_gap=30, mg_fast75=False)
        journal.add_fill("real", "martingale", self.slug, "Up", "BUY", 28, 0.53, 14.84, 0.3, at=self.clock[0] - 2)
        trade.fetch_top = lambda slug: (0.20, 0.22)
        mgauto.window_z = lambda inp: -2.0
        try:
            self.a.step()
        finally:
            mgauto.window_z = self.wz
        self.assertFalse([c for c in self.calls if c[0] == "place"])

    def setUp(self):
        super().setUp()
        self.wz = mgauto.window_z


class ReasonLog(Loop):
    def test_reason_change_is_logged_once(self):
        import tempfile, json as _j
        d = tempfile.mkdtemp(); old = journal.FILE
        journal.FILE = os.path.join(d, "journal.jsonl")
        try:
            self.a.status["recovery"] = "Down above 55c for 3 s, switch at 7 s"
            self.a.log_reason("s1", {"askUp": 0.3, "askDown": 0.7}, 10.0)
            self.a.log_reason("s1", {"askUp": 0.3, "askDown": 0.7}, 11.0)
            self.a.status["recovery"] = "no switch yet: BTC is 0.6 sd toward Down, needs 1.0"
            self.a.log_reason("s1", {"askUp": 0.3, "askDown": 0.7}, 12.0)
            rows = [_j.loads(x) for x in open(os.path.join(d, "mgauto_reasons.jsonl"))]
        finally:
            journal.FILE = old
        self.assertEqual(len(rows), 2); self.assertIn("sd toward Down", rows[1]["why"])


class TradeToEnd(Loop):
    """the owner, 2026-11-24 22:30Z: "i need the auto to keep trading until the end" (switch mg_toend, on by default)."""
    def test_default_on_and_bets_at_4_50(self):
        self.assertTrue(trade.settings().get("mg_toend"))
        trade.save_settings({"live": True, "daily_loss": 100, "mg_auto": True})
        self.clock[0] = self.T0 + 290
        mgauto.entry = lambda inp, last=None: {"side": "Up", "stake": 5, "edgeLo": 0.02, "p": 0.7} if last == mgauto.END_SEC else {"side": None, "why": "x"}
        self.a.step()
        self.assertTrue([c for c in self.calls if c[0] == "place"])

    def test_none_in_last_5_seconds(self):
        trade.save_settings({"live": True, "daily_loss": 100, "mg_auto": True})
        self.clock[0] = self.T0 + 297
        mgauto.entry = lambda inp, last=None: {"side": "Up", "stake": 5, "edgeLo": 0.02, "p": 0.7}
        self.a.step()
        self.assertFalse([c for c in self.calls if c[0] in ("quote", "place")])

    def test_server_gate(self):
        s = trade.save_settings({"live": True, "mg_auto": True, "daily_loss": 40})
        req = {"slug": mgauto.slug_for(self.T0), "side": "Up", "action": "BUY", "qty": 10, "limit": 0.6, "nonce": "abcdefgh21", "strategy": "martingale", "auto": True, "server": True}
        trade.check(req, s, None, 0.01, now=self.T0 + 290)
        trade._last_order[0] = 0.0
        with self.assertRaisesRegex(trade.Refused, "last 5 s"):
            trade.check({**req, "nonce": "abcdefgh22"}, s, None, 0.01, now=self.T0 + 297)

    def test_late_check_to_end(self):
        self.assertEqual(mgauto.late_check(290, 30, 0, 0.96, 0.05, mgauto.END_SEC)[0], "Up")
        self.assertIsNone(mgauto.late_check(290, 30, 0, 0.96, 0.05)[0])



class AfterThe220Window(Loop):
    """2026-11-24 23:18Z: one recovery step bought three times ($222.69 against a $180 max) because the exchange's positions lagged."""
    def test_caps(self):
        st = {"startBid": 21, "sureX": 5, "target": 7, "maxSteps": 8, "maxStake": 180}
        g = {"legs": {"Down": 76.87}, "usd": 70.95, "fee": 1.0, "sold": 0, "n": 2}
        nx = mgauto.mg_auto_next(st, 0.86, "Up", g)  # at 86c break-even does not fit: buy what fits, Down's worst stays >= -$180
        self.assertTrue(nx.get("partial")); self.assertLessEqual(nx["stake"] * (1 + mgauto.REAL_FEE * 0.14) - 4.92, 180.01)
        self.assertEqual(mgauto.mg_auto_next(st, 0.9, "Up", None)["stake"], 21.0)    # a first bet is the starting bid
        self.assertEqual(mgauto.mg_auto_next(dict(st, sureX=5), 0.5, "Up", None)["stake"], 21.0)  # no 5x boost

    def test_own_fills_count_before_the_exchange_shows_them(self):
        trade.save_settings({"live": True, "daily_loss": 1000, "mg_auto": True, "mg_start": 21, "mg_goal": 7, "mg_max": 180, "mg_steps": 8, "max_usd": 1000, "mg_recover": False})
        slug = mgauto.slug_for(self.T0)
        journal.add_fill("real", "martingale", slug, "Up", "BUY", 25, 0.6, 15.0, 0.3, at=self.T0 + 30)
        self.pos = {}  # the exchange has not caught up yet
        mgauto.entry = lambda inp, last=None: {"side": "Up", "stake": 5, "edgeLo": 0.02, "p": 0.7}
        self.a.step()  # Up already wins +$9.70 on our own logged fill: nothing more to buy (the stale book said nothing was held)
        self.assertFalse([c for c in self.calls if c[0] == "place"])

    def test_tap_right_after_a_covering_buy_is_refused(self):  # 0500z 05:02:51: page buys after Auto's switch
        s = trade.save_settings({"live": True, "mg_auto": True, "daily_loss": 1000, "mg_max": 200, "mg_goal": 9, "max_usd": 1000})
        slug = mgauto.slug_for(self.T0)
        journal.add_fill("real", "martingale", slug, "Up", "BUY", 33.33, 0.62, 20.66, 0.55, at=self.T0 + 3)
        journal.add_fill("real", "martingale", slug, "Down", "BUY", 123.6, 0.64, 79.10, 1.98, at=self.T0 + 170)
        tap = {"slug": slug, "side": "Down", "action": "BUY", "qty": 98.54, "limit": 0.66, "nonce": "abcdefgh41", "strategy": "martingale"}
        with self.assertRaisesRegex(trade.Refused, "already nets"):
            trade.check(tap, s, None, 0.01, now=self.T0 + 171)
        trade.check(dict(tap, nonce="abcdefgh42"), s, None, 0.01, now=self.T0 + 177)  # a deliberate tap 7 s later goes
        trade.check(dict(tap, side="Up", qty=30, nonce="abcdefgh43"), s, None, 0.01, now=self.T0 + 171)  # the other side goes

    def test_server_refuses_past_max(self):
        s = trade.save_settings({"live": True, "mg_auto": True, "daily_loss": 1000, "mg_max": 180, "max_usd": 1000})
        slug = mgauto.slug_for(self.T0)
        journal.add_fill("real", "martingale", slug, "Up", "BUY", 158, 0.8634, 136.41, 1.5, at=self.T0 + 223)
        req = {"slug": slug, "side": "Up", "action": "BUY", "qty": 93.34, "limit": 0.93, "nonce": "abcdefgh31", "strategy": "martingale", "auto": True, "server": True}
        with self.assertRaisesRegex(trade.Refused, "max stake"):
            trade.check(req, s, None, 0.01, now=self.T0 + 228)
        # a TAPPED martingale step is held to the same Max stake (01:20Z window: $296 of taps against a $280 max)
        tap = {"slug": slug, "side": "Down", "action": "BUY", "qty": 300, "limit": 0.80, "nonce": "abcdefgh32", "strategy": "martingale"}
        with self.assertRaisesRegex(trade.Refused, "max stake"):
            trade.check(tap, s, None, 0.01, now=self.T0 + 228)
        trade.check(dict(tap, qty=40, nonce="abcdefgh33"), s, None, 0.01, now=self.T0 + 228)  # worst after: -$105.9 (Down), fits $180
        # 2026-11-26: manual, follow and late taps are held to it too (11-25 00:35Z: manual + follow taps $157 -> $341 at risk)
        for i, tag in enumerate(("manual", "follow", "late", None)):
            with self.assertRaisesRegex(trade.Refused, "max stake"):
                trade.check(dict(tap, strategy=tag, nonce=f"abcdefgh5{i}"), s, None, 0.01, now=self.T0 + 228)



class MaxStakeIsAtRisk(unittest.TestCase):
    """the owner, 2026-11-25 01:57Z: "this window already has $185.84 of buys; $97.29 more passes your $200 max stake" while he
    held 58.94 Up for $32.25 ("fix it hurry"). Max stake counts what the window can lose, not gross buys."""
    def test_netted_window(self):
        ev = [{"ev": "fill", "book": "real", "slug": "s", "side": "Up", "action": "BUY", "qty": 59.59, "usd": 35.16, "fee": 1.0},
              {"ev": "fill", "book": "real", "slug": "s", "side": "Down", "action": "BUY", "qty": 146.48, "usd": 95.07, "fee": 1.96}]
        w = journal.window_real("s", ev)
        self.assertGreater(w["usd"], 130)
        self.assertAlmostEqual(journal.window_at_risk("s", ev), round(-(59.59 - 35.16 - 95.07 - 1.0 - 1.96), 2), places=2)  # if Up: -73.60
        self.assertLess(journal.window_at_risk("s", ev), 75)

    def test_a_covered_window_risks_nothing(self):
        g = {"legs": {"Up": 100, "Down": 100}, "usd": 90, "fee": 1, "sold": 0}
        self.assertEqual(mgauto.at_risk(g), 0.0)


class SwitchMath(unittest.TestCase):
    """the owner, 2026-11-25 01:00Z: "if we swith out math needs to be right"; "we still need to profit all the time and ... we
    cannot go all in". A recovery bet, if it wins, must end the WHOLE window at >= +goal after the real 0.085 fee, on either
    side, and is skipped (not shrunk) when that would pass Max stake."""
    ST = {"startBid": 21, "sureX": 1, "target": 7, "maxSteps": 8, "maxStake": 300}

    def settle(self, g, side, buy_side, stake, px):
        q = stake / px
        fee = mgauto.REAL_FEE * q * px * (1 - px)
        legs = dict(g["legs"]); legs[buy_side] = legs.get(buy_side, 0) + q
        return (legs.get(side) or 0) + g["sold"] - g["usd"] - g["fee"] - stake - fee

    def test_screenshot_both_sides(self):
        # his 00:45Z screen: 142.70 Down for $96.41 (fee ~1.88), $7.46 realized loss: if Up -105.75, if Down +36.95
        g = {"legs": {"Down": 142.70}, "usd": 96.41, "fee": 1.88, "sold": -7.46, "n": 3}
        self.assertAlmostEqual(mgauto.if_wins(g, "Up"), -105.75, places=2)
        up = mgauto.mg_auto_next(self.ST, 0.46, "Up", g)   # Up ask 43c + 3c slippage
        self.assertIsNotNone(up["stake"])
        self.assertGreaterEqual(self.settle(g, "Up", "Up", up["stake"], 0.46), 7 - 0.01)     # Up wins: window >= +$7
        self.assertTrue(mgauto.mg_auto_next(self.ST, 0.60, "Down", g).get("covered"))       # Down already wins +$36.95

    def test_every_switch_reaches_the_goal(self):
        r = random.Random(11)
        for _ in range(2000):
            held = r.choice(["Up", "Down"]); other = "Down" if held == "Up" else "Up"
            q = r.uniform(5, 150); usd = round(q * r.uniform(0.3, 0.9), 2)
            g = {"legs": {held: q}, "usd": usd, "fee": round(r.uniform(0, 2), 2), "sold": round(r.uniform(-20, 5), 2), "n": r.randint(1, 4)}
            px = round(r.uniform(0.05, 0.85), 2)
            for side in (held, other):
                nx = mgauto.mg_auto_next(self.ST, px, side, g)
                if nx.get("stake"):
                    floor = -1e9 if nx.get("partial") else 0 if nx.get("breakeven") else self.ST["target"]  # break-even only when the goal does not fit
                    self.assertGreaterEqual(self.settle(g, side, side, nx["stake"], px), floor - 0.01, (g, side, px, nx))
                    worst = min(self.settle(g, "Up", side, nx["stake"], px), self.settle(g, "Down", side, nx["stake"], px))
                    self.assertGreaterEqual(worst, -max(self.ST["maxStake"], mgauto.at_risk(g)) - 0.02, (g, side, px, nx))  # never past Max stake

    def test_skipped_not_shrunk_past_max(self):
        g = {"legs": {"Down": 142.70}, "usd": 96.41, "fee": 1.88, "sold": -7.46, "n": 3}
        nx = mgauto.mg_auto_next(dict(self.ST, maxStake=50), 0.46, "Up", g)  # room ~$84 < break-even ~$94: buy what fits (04:57Z)
        self.assertTrue(nx.get("partial")); self.assertLess(nx["stake"], 93)
        self.assertGreaterEqual(self.settle(g, "Down", "Up", nx["stake"], 0.46), -50.02)  # Down still within Max stake
        self.assertGreater(self.settle(g, "Up", "Up", nx["stake"], 0.46), -105.75)  # Up's loss shrinks

    def test_break_even_when_the_goal_does_not_fit(self):
        # the owner, 2026-11-25 01:31Z: "for the profit goal thats my desire but i rather not lose money" -> "yes"
        g = {"legs": {"Down": 142.70}, "usd": 96.41, "fee": 1.88, "sold": -7.46, "n": 3}
        st = dict(self.ST, maxStake=62)  # if Down +$36.95: ~$94.6 room, the +$7 bet (~$99.96) does not fit, break-even (~$93.8) does
        nx = mgauto.mg_auto_next(st, 0.46, "Up", g)
        self.assertTrue(nx.get("breakeven")); self.assertGreaterEqual(self.settle(g, "Down", "Up", nx["stake"], 0.46), -62.02)
        end = self.settle(g, "Up", "Up", nx["stake"], 0.46)
        self.assertGreaterEqual(end, -0.01); self.assertLess(end, 7)
        self.assertFalse(mgauto.mg_auto_next(dict(self.ST, maxStake=300), 0.46, "Up", g).get("breakeven"))  # goal fits: goal

    def test_cheap_side_recovery_is_allowed(self):
        # his 00:25Z screen: 51.89 Up for $45.06, $14.67 realized: if Down -60.08; Down at 4c is cheap, so a small bet fixes Down
        g = {"legs": {"Up": 51.89}, "usd": 45.06, "fee": 0.0, "sold": -14.67, "n": 2}
        nx = mgauto.mg_auto_next(self.ST, 0.07, "Down", g)
        self.assertIsNotNone(nx["stake"]); self.assertLess(nx["stake"], 6)
        self.assertGreaterEqual(self.settle(g, "Down", "Down", nx["stake"], 0.07), 6.99)

    @unittest.skipUnless(shutil.which("node"), "needs node (the server has none; its deploy runs these tests)")
    def test_page_shows_the_same_number(self):
        cases = []
        r = random.Random(5)
        for _ in range(300):
            held = r.choice(["Up", "Down"])
            g = {"legs": {held: round(r.uniform(5, 150), 2)}, "usd": round(r.uniform(5, 120), 2), "fee": round(r.uniform(0, 2), 2), "sold": round(r.uniform(-20, 5), 2), "n": r.randint(1, 8)}
            cases.append({"s": dict(self.ST, maxStake=r.choice([25, 100, 300])), "g": g if r.random() > 0.2 else None, "px": round(r.uniform(0.03, 0.97), 2), "side": r.choice(["Up", "Down"])})
        js = """import { mgAutoNext } from './js/martingale.js'; import { readFileSync } from 'node:fs';
const cs = JSON.parse(readFileSync(0, 'utf8'));
console.log(JSON.stringify(cs.map((c) => { const n = mgAutoNext({ ...c.s, open: c.g ? { start: 1, ...c.g } : null }, c.px, { side: c.side, start: 1 }); return { stake: n.stake ?? null, covered: !!n.covered }; })));"""
        with tempfile.NamedTemporaryFile("w", suffix=".mjs", dir=HERE, delete=False) as f:
            f.write(js)
        try:
            out = subprocess.run(["node", f.name], input=json.dumps(cases), cwd=HERE, capture_output=True, text=True, timeout=60)
        finally:
            os.unlink(f.name)
        self.assertEqual(out.returncode, 0, out.stderr[-1500:])
        bets = 0
        for c, j in zip(cases, json.loads(out.stdout)):
            p = mgauto.mg_auto_next(c["s"], c["px"], c["side"], c["g"])
            self.assertEqual(p.get("stake"), j["stake"], (c, p, j)); self.assertEqual(bool(p.get("covered")), j["covered"])
            bets += j["stake"] is not None and c["g"] is not None
        self.assertGreater(bets, 20)


class RecoverLoop(Loop):
    """the owner, 2026-11-25 01:05Z: recover whenever the math works, without waiting for an advisor edge, switching as the market
    switches, +$10 on each recovery bet, until Max stake / Max steps."""
    def setup_window(self, **kw):
        trade.save_settings({"live": True, "daily_loss": 1000, "mg_auto": True, "mg_start": 21, "mg_goal": 7, "mg_max": 300, "mg_steps": 8, "max_usd": 1000, "mg_recz": 0, "mg_chop": 0, "mg_dwell": 0, **kw})
        mgauto.entry = lambda inp, last=None: {"side": None, "why": "no edge"}
        self.slug = mgauto.slug_for(self.T0)

    def test_recovers_the_favourite_without_an_edge(self):
        self.setup_window()
        journal.add_fill("real", "martingale", self.slug, "Up", "BUY", 35, 0.6, 21.0, 0.3, at=self.T0 + 5)  # Up bet, then Down took over (60c)
        last = self.a.step()
        o = [c[1] for c in self.calls if c[0] == "place"][0]
        self.assertEqual((o["side"], o["strategy"], o["auto"], o["server"]), ("Down", "martingale", True, True))
        px = 0.61  # sized at the ask + 1c (05:09Z), the limit keeps the slippage room
        exact = mgauto.math.ceil((7 - (0 - 21 - 0.3)) / (1 / px - 1 - mgauto.REAL_FEE * (1 - px)) * 100) / 100
        self.assertAlmostEqual(last["stake"], exact, places=2)  # exact recovery to +goal, no extra (the owner: "the 10 is the im sure bet")
        self.assertTrue(last["recovery"])

    def test_a_late_favourite_bet_alone_is_never_switched(self):  # improvement plan 2026-12-02: late bets held to the result
        self.setup_window()
        journal.add_fill("real", "late", self.slug, "Up", "BUY", 3, 0.96, 2.88, 0.01, at=self.T0 + 5)  # Down then took over (60c)
        self.a.step()
        self.assertFalse([c for c in self.calls if c[0] == "place"])
        self.assertIn("late-favourite bet only", self.a.status.get("recovery", ""))

    def test_nothing_before_the_first_bet(self):
        self.setup_window()
        self.a.step()
        self.assertFalse([c for c in self.calls if c[0] == "place"])

    def test_favourite_already_wins_the_goal(self):
        self.setup_window()
        journal.add_fill("real", "martingale", self.slug, "Down", "BUY", 50, 0.5, 25.0, 0.3, at=self.T0 + 5)  # Down wins +$24.70
        self.a.step()
        self.assertFalse([c for c in self.calls if c[0] == "place"])

    def test_switch_off(self):
        self.setup_window(mg_recover=False)
        journal.add_fill("real", "martingale", self.slug, "Up", "BUY", 35, 0.6, 21.0, 0.3, at=self.T0 + 5)
        self.a.step()
        self.assertFalse([c for c in self.calls if c[0] == "place"])

    def test_never_past_max_stake(self):
        self.setup_window(mg_max=1)  # if Up +$13.70: room ~$14.6 < break-even: a partial bet of what fits, never more (04:57Z)
        journal.add_fill("real", "martingale", self.slug, "Up", "BUY", 35, 0.6, 21.0, 0.3, at=self.T0 + 5)
        self.a.step()
        o = [c[1] for c in self.calls if c[0] == "quote"]
        self.assertTrue(o); self.assertLessEqual(o[0]["usd"], 14.71)

    def test_partial_switch_is_one_buy(self):  # the owner 2026-12-01 03:59Z: "why do seperate payments just do one" (0350z $58.46 + $6)
        self.setup_window(mg_max=10)  # break-even (~$33) does not fit: a partial switch of what fits (~$23)
        journal.add_fill("real", "martingale", self.slug, "Up", "BUY", 35, 0.6, 21.0, 0.3, at=self.T0 + 5)
        self.a.step()
        o = [c[1] for c in self.calls if c[0] == "place"]
        self.assertEqual(len(o), 1); self.assertEqual(o[0]["side"], "Down")
        q = round(o[0]["qty"] * 0.6, 2)  # it filled cheaper than sized (0350z: 87.7c on a 90c limit), leaving room under Max stake
        journal.add_fill("real", "martingale", self.slug, "Down", "BUY", o[0]["qty"], 0.45, round(o[0]["qty"] * 0.45, 2), 0.1, at=self.clock[0])
        self.clock[0] += 6; self.a.next_at = 0
        self.a.step()
        self.assertEqual(len([c for c in self.calls if c[0] == "place"]), 1)
        self.assertIn("no top-up", self.a.status.get("recovery") or "")

    def test_overbuy_when_running_then_sell_back_to_goal(self):  # the owner 2026-12-01 04:04Z: "fill up at 78 with a little bit more"
        self.setup_window()
        journal.add_fill("real", "martingale", self.slug, "Up", "BUY", 35, 0.6, 21.0, 0.3, at=self.T0 + 5)
        now = self.clock[0]
        self.a.asks = [(now - 1.5, 0.52, 0.50), (now - 1.0, 0.48, 0.53), (now - 0.5, 0.45, 0.56)]  # Down ask rising ~6c/s, tick by tick
        self.a.step()
        o = [c for c in self.calls if c[0] == "quote"][0][1]
        g = {"legs": {"Up": 35}, "usd": 21.0, "fee": 0.3, "sold": 0, "n": 1}
        pred = min(0.99, 0.60 + 0.01 + min(mgauto.OVER_CAP, self.a.rate("Down", self.clock[0]) * mgauto.OVER_AHEAD))
        self.assertGreater(pred, 0.62)
        want = mgauto.mg_auto_next(mgauto.mg_settings(trade.settings()), pred, "Down", g)
        self.assertAlmostEqual(o["usd"], want["stake"], places=1)  # sized as if it fills at the predicted price
        p0 = [c[1] for c in self.calls if c[0] == "place"][0]
        self.assertAlmostEqual(p0["qty"], mgauto.math.floor(want["stake"] / 0.6 * 100) / 100, places=1)  # bought at today's ask
        self.assertGreater(self.a.over_q[(self.slug, "Down")], 1)
        p = [c[1] for c in self.calls if c[0] == "place"][0]
        journal.add_fill("real", "martingale", self.slug, "Down", "BUY", p["qty"], 0.6, round(p["qty"] * 0.6, 2), 0.2, at=now)
        trade.quote = lambda req: (self.calls.append(("quote", req)), {"live": True, "plan": {"qty": 3.0, "limit": 0.80, "best": 0.82}})[1]
        n0 = len([c for c in self.calls if c[0] == "place"])
        self.a.over_sell(trade.settings(), self.slug, {"askUp": 0.17, "bidUp": 0.15}, now + 10)  # Down bid 83c: ahead, sell a third
        sells = [c[1] for c in self.calls if c[0] == "place"][n0:]
        self.assertEqual(len(sells), 1); self.assertEqual((sells[0]["action"], sells[0]["side"], sells[0]["rule"]), ("SELL", "Down", "over_sell"))

    def test_no_overbuy_when_switched_off_or_calm(self):
        self.setup_window(mg_overbuy=False)
        journal.add_fill("real", "martingale", self.slug, "Up", "BUY", 35, 0.6, 21.0, 0.3, at=self.T0 + 5)
        self.a.asks = [(self.clock[0] - 1.5, 0.52, 0.50), (self.clock[0] - 1.0, 0.48, 0.53), (self.clock[0] - 0.5, 0.45, 0.56)]
        self.a.step()
        self.assertFalse(getattr(self.a, "over_q", {}))

    def test_extra_dropped_when_only_the_exact_bet_fits(self):
        st = {"startBid": 21, "sureX": 1, "target": 7, "maxSteps": 8, "maxStake": 42}  # room ~$54.6: exact ~$51 fits, +$10 does not
        g = {"legs": {"Up": 35}, "usd": 21.0, "fee": 0.3, "sold": 0, "n": 1}
        nx = mgauto.mg_auto_next(st, 0.63, "Down", g, 10)
        self.assertLessEqual(nx["stake"], 55)
        self.assertEqual(nx["stake"], mgauto.mg_auto_next(st, 0.63, "Down", g, 0)["stake"])


class NoExtra(RecoverLoop):
    def test_saved_extra_is_ignored(self):
        self.setup_window(mg_extra=10)
        journal.add_fill("real", "martingale", self.slug, "Up", "BUY", 35, 0.6, 21.0, 0.3, at=self.T0 + 5)
        last = self.a.step()
        px = 0.61  # sized at the ask + 1c (05:09Z), the limit keeps the slippage room
        exact = mgauto.math.ceil((7 - (0 - 21 - 0.3)) / (1 / px - 1 - mgauto.REAL_FEE * (1 - px)) * 100) / 100
        self.assertAlmostEqual(last["stake"], exact, places=2)


class ReentryAfterChopSell(RecoverLoop):  # the owner 2026-12-01 04:40Z: "we should have at least entered the winning side at 75"
    def test_one_75c_entry_after_a_chop_sell(self):
        self.setup_window()
        journal.add_fill("real", "martingale", self.slug, "Up", "BUY", 35, 0.6, 21.0, 0.3, at=self.T0 + 5)
        journal.add_fill("real", "martingale", self.slug, "Up", "SELL", 35, 0.5, 17.5, 0.2, at=self.T0 + 30)
        self.a.chop_sold = {self.slug}
        ok = {"v": False}
        self.a.fast_ok = lambda s, inp: ok["v"]
        self.a.step()
        self.assertFalse([c for c in self.calls if c[0] == "place"])
        self.assertIn("one entry", self.a.status.get("recovery") or "")
        ok["v"] = True  # Down is now the 75c favourite with BTC across
        self.a.next_at = 0; self.clock[0] += 1
        self.a.step()
        p = [c[1] for c in self.calls if c[0] == "place"]
        self.assertEqual(len(p), 1); self.assertEqual(p[0]["action"], "BUY")
        self.assertIn(self.slug, self.a.reentered)
        self.a.next_at = 0; self.clock[0] += 6  # the entry is used: the status says so instead of still "waiting"
        self.a.step()
        self.assertEqual(len([c for c in self.calls if c[0] == "place"]), 1)
        self.assertIn("re-entry is used", self.a.status.get("recovery") or "")

    def test_no_reentry_from_4_00(self):  # the owner 2026-12-01 17:39Z: "Only before 4"
        self.setup_window()
        self.a.chop_sold = {self.slug}
        self.a.fast_ok = lambda s, inp: True
        self.assertTrue(self.a.reentry_ok(trade.settings(), self.slug, {"t": 239.0}))
        self.assertFalse(self.a.reentry_ok(trade.settings(), self.slug, {"t": 240.0}))
        self.assertFalse(self.a.reentry_ok(trade.settings(), self.slug, {"t": 270.0}))

    def test_off_with_the_button(self):
        self.setup_window(mg_chopsell_win=False)
        journal.add_fill("real", "martingale", self.slug, "Up", "BUY", 35, 0.6, 21.0, 0.3, at=self.T0 + 5)
        journal.add_fill("real", "martingale", self.slug, "Up", "SELL", 35, 0.5, 17.5, 0.2, at=self.T0 + 30)
        self.a.chop_sold = {self.slug}
        self.a.fast_ok = lambda s, inp: True
        self.a.step()
        self.assertFalse([c for c in self.calls if c[0] == "place"])


class NewSystem(RecoverLoop):  # the owner 2026-12-01 18:45-18:48Z: "let's implement everything ..." (WOD sizes, never blocks)
    def setUp(self):
        super().setUp()
        self._wz, self._cc = mgauto.window_z, mgauto.chop_count

    def tearDown(self):
        mgauto.window_z, mgauto.chop_count = self._wz, self._cc
        super().tearDown()

    def sell_quote(self):
        def q(req):
            self.calls.append(("quote", req))
            if req.get("action") == "SELL":
                return {"live": True, "plan": {"qty": req["pct"], "limit": 0.5, "best": 0.58}}
            return {"live": True, "plan": {"qty": round(req["usd"] / 0.6, 2), "limit": 0.63, "best": 0.6}}
        trade.quote = q

    def test_switch_is_sized_to_break_even(self):
        self.setup_window(mg_be_first=True)
        journal.add_fill("real", "martingale", self.slug, "Up", "BUY", 35, 0.6, 21.0, 0.3, at=self.T0 + 5)
        last = self.a.step()
        px = 0.61
        exact = mgauto.math.ceil((0.01 - (0 - 21 - 0.3)) / (1 / px - 1 - mgauto.REAL_FEE * (1 - px)) * 100) / 100
        self.assertAlmostEqual(last["stake"], exact, places=2)

    def spike_window(self, old_down, ask_down=0.87, **kw):
        self.setup_window(mg_spike=True, mg_dwell=7, mg_cap80=True, **kw)
        journal.add_fill("real", "martingale", self.slug, "Up", "BUY", 35, 0.6, 21.0, 0.3, at=self.T0 + 5)
        b = round(1 - ask_down, 2)
        trade.fetch_top = lambda slug: (round(b - 0.01, 2), b)  # Down ask = ask_down
        mgauto.window_z = lambda inp: -1.0  # BTC under the target: Down ahead
        self.a.asks = [(self.clock[0] - 1.0, 0.15, old_down)]
        return self.a.step()

    def test_spike_switch_skips_the_hold_up_to_75c(self):  # the owner 22:15Z "Up to 75"
        last = self.spike_window(0.70, ask_down=0.74)  # 4c in 1 s
        p = [c[1] for c in self.calls if c[0] == "place"]
        self.assertEqual(len(p), 1); self.assertEqual(p[0]["side"], "Down")
        self.assertLessEqual(p[0]["limit"], 0.75)
        self.assertTrue(last["spike"])

    def test_spike_skips_the_5s_pause_after_an_order(self):  # the owner 22:15Z "make it faster"
        self.setup_window(mg_spike=True, mg_dwell=7, mg_cap80=True, mg_fast75=False)
        journal.add_fill("real", "martingale", self.slug, "Up", "BUY", 35, 0.6, 21.0, 0.3, at=self.clock[0] - 2)
        trade.fetch_top = lambda slug: (0.25, 0.26)  # Down 74c
        mgauto.window_z = lambda inp: -1.0
        self.a.next_at = self.clock[0] + 3  # the pause after our order
        self.a.asks = [(self.clock[0] - 0.5, 0.29, 0.71)]  # +3c in 0.5 s
        last = self.a.step()
        self.assertTrue(last and last.get("spike"))
        self.a.next_at = self.clock[0] + 3
        self.a.asks = [(self.clock[0] - 0.5, 0.25, 0.735)]  # not a spike: still waits
        self.calls.clear()
        self.assertIsNone(self.a.step())

    def test_spike_past_the_cap_sells_what_we_hold(self):  # the owner 2026-12-02 06:58Z: "if it didn't reach the buy just sell"
        self.sell_quote()
        last = self.spike_window(0.60, ask_down=0.87)  # Down 60c -> 87c in 1 s: past the 80c cap, no switch possible
        p = [c[1] for c in self.calls if c[0] == "place"]
        self.assertEqual(len(p), 1); self.assertEqual((p[0]["side"], p[0]["action"], p[0]["rule"]), ("Up", "SELL", "spike_sell"))
        self.assertTrue(last["spike_sell"])
        self.calls.clear(); self.clock[0] += 3
        self.a.asks = [(self.clock[0] - 1.0, 0.15, 0.60)]
        self.a.step()  # once a window
        self.assertFalse([c for c in self.calls if c[0] == "place"])

    def test_spike_sell_off_with_the_button(self):
        self.sell_quote()
        self.spike_window(0.60, ask_down=0.87, mg_spike_sell=False)
        self.assertFalse([c for c in self.calls if c[0] == "place"])

    def test_no_spike_past_75c(self):  # 2100z: $58.12 at 93c; 2120z: $59.99 at 99c
        self.spike_window(0.84)  # running, but already 87c
        self.assertFalse([c for c in self.calls if c[0] == "place"])
        self.assertIn("no switch above 80c", self.a.status["recovery"])

    def test_no_spike_in_chop(self):
        mgauto.chop_count = lambda *a, **k: 5
        self.spike_window(0.70, ask_down=0.74, mg_fast75=False)
        self.assertFalse([c for c in self.calls if c[0] == "place"])  # the Hold (7 s) still binds

    def test_break_even_bot_profit_add_obeys_80c(self):  # the owner 2026-12-02 08:13Z: every recovery path obeys the 80c cap
        self.setup_window(mg_be_first=True, mg_rebal=True, mg_cap80=True)
        journal.add_fill("real", "martingale", self.slug, "Up", "BUY", 35, 0.6, 21.0, 0.3, at=self.T0 + 5)
        journal.add_fill("real", "martingale", self.slug, "Down", "BUY", 36, 0.6, 21.6, 0.3, at=self.T0 + 10)
        trade.fetch_top = lambda slug: (0.11, 0.12)  # Down 89c: safe, but past 80c
        mgauto.window_z = lambda inp: -2.0
        self.a.step()
        self.assertFalse([c for c in self.calls if c[0] == "place" and c[1]["action"] == "BUY"])

    def test_break_even_bot_trims_too_much(self):
        self.setup_window(mg_be_first=True, mg_rebal=True)
        self.sell_quote()
        journal.add_fill("real", "martingale", self.slug, "Up", "BUY", 35, 0.6, 21.0, 0.3, at=self.T0 + 5)
        journal.add_fill("real", "martingale", self.slug, "Down", "BUY", 60, 0.6, 36.0, 0.3, at=self.T0 + 10)  # +$2.40 if Down
        last = self.a.step()
        self.assertEqual(last.get("rebal"), "sell")
        o = [c[1] for c in self.calls if c[0] == "place"][0]
        self.assertEqual((o["side"], o["action"], o["rule"]), ("Down", "SELL", "rebalance"))

    def test_break_even_bot_tops_up_when_short(self):
        self.setup_window(mg_be_first=True, mg_rebal=True)
        journal.add_fill("real", "martingale", self.slug, "Up", "BUY", 35, 0.6, 21.0, 0.3, at=self.T0 + 5)
        journal.add_fill("real", "martingale", self.slug, "Down", "BUY", 30, 0.6, 18.0, 0.3, at=self.T0 + 10)  # -$9.60 if Down
        self.a.partial_done = {self.slug: "Down"}  # the switch itself is done: only the bot may add
        last = self.a.step()
        self.assertEqual(last.get("rebal"), "buy")
        px = 0.61
        need = 0.01 - (30 - 39.0 - 0.6)
        self.assertAlmostEqual(last["stake"], mgauto.math.ceil(need / (1 / px - 1 - mgauto.REAL_FEE * (1 - px)) * 100) / 100, places=2)

    def test_break_even_bot_order_limit_never_passes_its_cap(self):  # improvement plan 2026-12-02: decided at 80c, limit up to 98c
        self.setup_window(mg_be_first=True, mg_rebal=True, mg_recover=False)
        journal.add_fill("real", "martingale", self.slug, "Up", "BUY", 35, 0.6, 21.0, 0.3, at=self.T0 + 5)
        journal.add_fill("real", "martingale", self.slug, "Down", "BUY", 30, 0.6, 18.0, 0.3, at=self.T0 + 10)
        self.a.partial_done = {self.slug: "Down"}
        trade.fetch_top = lambda slug: (0.21, 0.22)  # Down ask 79c: the bot may decide (79 + 1 = 80c)
        trade.quote = lambda req: (self.calls.append(("quote", req)), {"live": True, "plan": {"qty": round(req["usd"] / 0.79, 2), "limit": 0.98, "best": 0.79}})[1]
        self.a.step()
        o = [c[1] for c in self.calls if c[0] == "place" and c[1]["rule"] == "rebalance"]
        self.assertTrue(o)
        self.assertLessEqual(o[0]["limit"], 0.80)

    def test_break_even_bot_never_buys_back_the_old_side(self):  # 1000z/1125z 12-02: Down at 51c right after the switch to Up
        self.setup_window(mg_be_first=True, mg_rebal=True, mg_recover=False)
        journal.add_fill("real", "martingale", self.slug, "Down", "BUY", 30, 0.6, 18.0, 0.3, at=self.T0 + 5)
        journal.add_fill("real", "martingale", self.slug, "Up", "BUY", 40, 0.6, 24.0, 0.3, at=self.T0 + 10)  # the switch to Up: Down now -$12.60
        self.a.partial_done = {self.slug: "Up"}
        trade.fetch_top = lambda slug: (0.40, 0.41)  # Down now 60c: the bot used to top it up
        self.a.step()
        self.assertFalse([c for c in self.calls if c[0] == "place" and c[1]["rule"] == "rebalance"])  # a switch back is recovery's call, with its Hold

    def test_break_even_bot_needs_55c(self):
        self.setup_window(mg_be_first=True, mg_rebal=True, mg_recover=False)
        journal.add_fill("real", "martingale", self.slug, "Up", "BUY", 35, 0.6, 21.0, 0.3, at=self.T0 + 5)
        journal.add_fill("real", "martingale", self.slug, "Down", "BUY", 30, 0.6, 18.0, 0.3, at=self.T0 + 10)
        self.a.partial_done = {self.slug: "Down"}
        trade.fetch_top = lambda slug: (0.47, 0.48)  # Down 53c
        self.a.step()
        self.assertFalse([c for c in self.calls if c[0] == "place" and c[1]["action"] == "BUY"])

    def test_break_even_bot_obeys_max_bets(self):  # 0825z 12-02 (-$38.80): "4 bets is your max" and the bot bought 3 more
        self.setup_window(mg_be_first=True, mg_rebal=True, mg_steps=4)
        for i, (sd, q, usd) in enumerate((("Up", 35, 21.0), ("Down", 10, 6.0), ("Up", 5, 3.0), ("Down", 20, 12.0))):
            journal.add_fill("real", "martingale", self.slug, sd, "BUY", q, 0.6, usd, 0.1, at=self.T0 + 5 + i)  # -$12.40 if Down
        self.a.partial_done = {self.slug: "Down"}
        self.a.step()
        self.assertFalse([c for c in self.calls if c[0] == "place" and c[1]["action"] == "BUY"])
        self.assertIn("max", self.a.status.get("rebal", ""))

    def test_server_refuses_a_buy_past_max_bets(self):  # the backstop in trade.check, for every Auto buy path
        s = trade.save_settings({"live": True, "mg_auto": True, "daily_loss": 1000, "mg_steps": 2, "mg_max": 300})
        self.slug = mgauto.slug_for(self.T0)
        journal.add_fill("real", "martingale", self.slug, "Up", "BUY", 10, 0.6, 6.0, 0.1, at=self.T0 + 5)
        journal.add_fill("real", "s2", self.slug, "Up", "BUY", 3, 0.6, 2.0, 0.1, at=self.T0 + 6)  # S2 is not counted
        req = {"slug": self.slug, "side": "Down", "action": "BUY", "qty": 10, "limit": 0.6, "nonce": "abcdefgh21", "strategy": "martingale", "auto": True, "server": True}
        trade._last_order[0] = 0.0
        trade.check(req, s, None, 0.01, now=self.T0 + 20)
        journal.add_fill("real", "martingale", self.slug, "Down", "BUY", 10, 0.6, 6.0, 0.1, at=self.T0 + 21)
        trade._last_order[0] = 0.0
        with self.assertRaisesRegex(trade.Refused, "2 bets is your max"):
            trade.check({**req, "nonce": "abcdefgh22"}, s, None, 0.01, now=self.T0 + 30)
        with self.assertRaisesRegex(trade.Refused, "2 bets is your max"):
            trade.check({**req, "strategy": "late", "nonce": "abcdefgh23"}, s, None, 0.01, now=self.T0 + 30)
        trade._last_order[0] = 0.0
        trade.check({**req, "action": "SELL", "nonce": "abcdefgh24"}, s, {"side": "Down", "qty": 10}, 0.01, now=self.T0 + 30)  # sells still go

    def test_break_even_bot_leaves_a_single_bet_alone(self):
        self.setup_window(mg_be_first=True, mg_rebal=True)
        journal.add_fill("real", "martingale", self.slug, "Down", "BUY", 60, 0.6, 36.0, 0.3, at=self.T0 + 5)
        self.a.step()
        self.assertFalse([c for c in self.calls if c[0] == "place"])

    def test_62c_looks_at_the_windows_before(self):
        T = self.T0
        self.assertFalse(self.a.prev_chop(T)[0])  # nothing watched yet
        self.a.wc_hist = [(T - 600, 2), (T - 300, 3)]
        self.assertFalse(self.a.prev_chop(T)[0])
        self.a.wc_hist = [(T - 1500, 4), (T - 1200, 4), (T - 900, 1), (T - 600, 0), (T - 300, 1)]
        self.assertFalse(self.a.prev_chop(T)[0])  # 10 in the last 5
        self.a.wc_hist = [(T - 600, 2), (T - 300, 1)]
        self.assertTrue(self.a.prev_chop(T)[0])

    def test_first_bet_is_1pct_and_quarter_pct_in_a_wod_window(self):
        self.a.status = {**self.a.status, "balance": 400.0}
        s = {"mg_start": 15}
        self.assertEqual(self.a.open_size(s, False)["mg_start"], 4.0)
        self.assertEqual(self.a.open_size(s, True)["mg_start"], 1.0)
        self.assertEqual(self.a.open_size({**s, "mg_wod_size": False}, True)["mg_start"], 15)

    def test_wod_score_latches_at_70(self):
        slug = mgauto.slug_for(self.T0)
        mgauto.chop_count = lambda *a, **k: 3  # +25
        mgauto.window_z = lambda inp: 0.1  # +10 near the target
        self.assertFalse(self.a.wod({}, slug, self.T0, {"askUp": 0.80, "askDown": 0.21}, self.T0 + 60))
        self.a.wcross = {"slug": slug, "late": True}  # +10
        self.assertTrue(self.a.wod({}, slug, self.T0, {"askUp": 0.21, "askDown": 0.80}, self.T0 + 250))  # both 75c: +25 = 70
        mgauto.chop_count = lambda *a, **k: 0
        self.assertTrue(self.a.wod({}, slug, self.T0, {"askUp": 0.5, "askDown": 0.51}, self.T0 + 260))  # stays active
        self.assertEqual(self.a.status["wod"]["active"], True)


class ProfitLock(RecoverLoop):  # the owner 2026-12-01 20:22Z: "if we were on profit of 50 plus and reduce to 20 dollars profit let's stop"
    def tearDown(self):
        if hasattr(self, "_today"):
            journal.today = self._today
        super().tearDown()

    def test_stops_after_50_falls_to_20(self):
        s = {"mg_plock": True}
        orig = journal.today
        try:
            for v, want in ((30.0, False), (52.0, False), (35.0, False), (19.5, True), (40.0, True)):
                journal.today = lambda *a, v=v, **k: {"real": {"day_pnl": v}}
                if getattr(self.a, "plock", None):
                    self.a.plock["at"] = -99
                self.assertEqual(self.a.profit_lock(s, self.clock[0])[0], want, v)
        finally:
            journal.today = orig

    def test_floor_rises_with_the_peak(self):  # the owner 20:45Z: "20 for 50 80 for 100 100 for 120"
        orig = journal.today
        try:
            for v, want in ((105.0, False), (85.0, False), (79.0, True)):
                journal.today = lambda *a, v=v, **k: {"real": {"day_pnl": v}}
                if getattr(self.a, "plock", None):
                    self.a.plock["at"] = -99
                self.assertEqual(self.a.profit_lock({}, self.clock[0])[0], want, v)
            self.a.plock = None
            for v, want in ((125.0, False), (101.0, False), (99.0, True)):
                journal.today = lambda *a, v=v, **k: {"real": {"day_pnl": v}}
                if self.a.plock:
                    self.a.plock["at"] = -99
                self.assertEqual(self.a.profit_lock({}, self.clock[0] + 86400 * 2)[0], want, v)
        finally:
            journal.today = orig

    def test_never_without_50_first(self):
        orig = journal.today
        try:
            journal.today = lambda *a, **k: {"real": {"day_pnl": 10.0}}
            self.assertFalse(self.a.profit_lock({}, self.clock[0])[0])
            self.assertFalse(self.a.profit_lock({"mg_plock": False}, self.clock[0])[0])
        finally:
            journal.today = orig

    def test_stopped_day_places_no_new_window(self):
        self.setup_window(mg_inst62=True, mg_inst62_trend=False)
        self.a.plock = {"day": journal.day_of(self.clock[0]), "peak": 60.0, "stopped": True, "at": self.clock[0], "pnl": 18.0}
        trade.fetch_top = lambda slug: (0.36, 0.38)  # Down 63c: the 62c opener would fire
        self.a.wc_hist = [(self.T0 - 300, 0)]
        self.a.step()
        self.assertFalse([c for c in self.calls if c[0] == "place"])
        self.assertIn("profit lock", self.a.status["why"])


class Adaptive(Loop):  # the owner 2026-12-01 20:45-20:49Z
    def test_profit_floor_tiers_and_repeat(self):
        f = mgauto.plock_floor
        self.assertEqual([f(x) for x in (None, 49, 50, 99, 100, 119, 120, 139, 140, 165, 200)],
                         [None, None, 20, 20, 80, 80, 100, 100, 120, 140, 180])

    def test_switch_price_from_the_last_windows(self):
        g = mgauto.fast_ask_for
        self.assertIsNone(g([]))
        self.assertEqual(g([(0, 0), (1, 1)]), 0.65)
        self.assertEqual(g([(0, 5), (1, 4)]), 0.75)
        self.assertEqual(g([(0, 2), (1, 3)]), 0.70)
        self.a.wc_hist = [(0, 0)] * 5
        self.assertEqual(self.a.fast_ask({}), 0.65)
        self.assertEqual(self.a.fast_ask({"mg_fast_adapt": False}), mgauto.FAST_ASK)


class AdvisorTick(unittest.TestCase):  # the owner 2026-12-02 06:55Z: "update the advisor make it look tick by tick"
    def inp(self, live):
        mins = [{"low": 100.0, "high": 100.4, "close": 100.3}] * 4
        return {"t": 250.0, "price": 100.3, "strike": 100.0, "sig5": 8.0, "price60": 100.2, "minutes": mins, "closes30": [],
                "minutes_live": mins + [{"low": 99.8, "high": 100.3, "close": 100.3}], "askUp": 0.9, "bidUp": 0.88, "adv_tick": live}

    def test_minute_in_progress_counts_only_when_on(self):
        p_tick, _ = mgauto.advisor_p(self.inp(True))
        p_min, _ = mgauto.advisor_p(self.inp(False))
        self.assertIsNotNone(p_tick)
        self.assertNotEqual(round(p_tick, 6), round(p_min, 6))  # a crossing inside the current minute changes the read at once
        self.assertEqual(mgauto.entry(self.inp(False))["p"], p_min)


class LateWide(unittest.TestCase):  # the owner 2026-12-02 08:32Z: "if above 70 honestly and it's been the favorite"
    def test_led_needs_the_last_30_s_and_most_of_the_window(self):
        a = mgauto.Auto.__new__(mgauto.Auto)
        st, now = 1000.0, 1100.0
        a.lead_log = {"slug": "x", "pts": [(st + 5 + i * 0.5, "Up", 0.72) for i in range(int((now - st - 5) * 2))]}
        self.assertTrue(a.led("x", "Up", now, now - st))
        self.assertFalse(a.led("x", "Down", now, now - st))
        a.lead_log["pts"][-10] = (a.lead_log["pts"][-10][0], "Down", 0.6)  # Down led for a moment in the last 30 s
        self.assertFalse(a.led("x", "Up", now, now - st))

    def test_late_check_takes_the_wider_floor(self):
        self.assertIsNone(mgauto.late_check(200, 30, 0, 0.75, 0.26)[0])
        self.assertEqual(mgauto.late_check(200, 30, 0, 0.75, 0.26, lo=0.70)[0], "Up")


class RestartSafety(unittest.TestCase):  # the owner 2026-12-02 10:24Z: 1,071 restarts wiped Auto's per-window memory
    def setUp(self):
        import tempfile
        self.d = tempfile.mkdtemp()
        self.saved = (trade.SETTINGS_FILE, mgauto.STATE_FILE)
        trade.SETTINGS_FILE = os.path.join(self.d, "trade.json")
        mgauto.STATE_FILE = os.path.join(self.d, "mgauto_state.json")

    def tearDown(self):
        import shutil
        trade.SETTINGS_FILE, mgauto.STATE_FILE = self.saved
        shutil.rmtree(self.d, ignore_errors=True)

    def test_per_window_memory_survives_a_restart(self):
        now = 1795000000 - 1795000000 % 300 + 100
        slug, old = mgauto.slug_for(int(now)), mgauto.slug_for(int(now) - 3600)
        a = mgauto.Auto()
        a.chop_sold, a.late_done, a.rebal, a.partial_done = {slug, old}, {slug}, {slug: (2, now - 3)}, {slug: "Up"}
        a.reentered = {slug}  # the one re-entry after a chop sell must not be granted again after a restart
        mgauto.state_save(a, now)
        b = mgauto.Auto()
        mgauto.state_load(b, now + 1)
        self.assertEqual(b.chop_sold, {slug}); self.assertEqual(b.late_done, {slug})  # an hour-old window is dropped
        self.assertEqual(b.reentered, {slug})
        self.assertEqual(b.rebal[slug], (2, now - 3)); self.assertEqual(b.partial_done, {slug: "Up"})

    def test_restart_guard_pauses_auto_and_s2(self):
        import serve
        trade.save_settings({"mg_auto": True, "s2_live": True})
        pushed = []
        class Al:
            def push(self, *a, **k):
                pushed.append(a)
        t = 1795000000
        self.assertFalse(serve.restart_guard(self.d, Al(), now=t))
        self.assertFalse(serve.restart_guard(self.d, Al(), now=t + 60))  # a deploy and a rollback: still fine
        self.assertTrue(trade.settings()["mg_auto"])
        self.assertTrue(serve.restart_guard(self.d, Al(), now=t + 120))
        s = trade.settings()
        self.assertFalse(s["mg_auto"]); self.assertFalse(s["s2_live"]); self.assertEqual(len(pushed), 1)
        self.assertFalse(serve.restart_guard(self.d, Al(), now=t + 2000))  # 10 quiet minutes later: back to normal
