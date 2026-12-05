"""Order states and reconciliation for REAL orders (the owner, 2026-12-02 12:46Z, Priority 1: "An exchange timeout after order
submission must never be classified automatically as a rejected or unfilled order").

Every real order is written here BEFORE it is sent (state SENDING) and updated when the exchange answers:
  FILLED / PARTIAL / UNFILLED   the exchange answered with its executions (synchronous IOC order)
  REJECTED                      the exchange answered 4xx: it refused the order, nothing can have filled
  UNKNOWN                       no answer, a 5xx, or a 200 without a final state: the order MAY have filled
A SENDING record found on disk at start-up (the server died mid-send) becomes UNKNOWN.

While any order is UNKNOWN (or UNRESOLVED, below):
  - trade.check refuses every BUY, every strategy (sells still go: they only lower risk). Nothing is resubmitted.
  - its worst case (the whole order filled at its limit, fee included) is reserved in journal.open_exposure.
  - a phone alert goes out once.
Reconciliation (a thread, every RECON_EVERY s): the exchange's net position in that window (/v1/portfolio/positions, Up
positive) against the journal's net of every real fill in that window (all strategies: the exchange nets S2 and Auto into
one position). The difference, in the order's direction, is what filled (0..qty). A difference no open order can explain
(below 0, above the open orders' total, or two open orders pointing opposite ways) is never guessed at: if it
lasts MISMATCH_WAIT s the order becomes UNRESOLVED for a manual check (a trade made in the app, say).
A fill is accepted only when two reads at least RECON_GAP s apart agree (positions can lag a fill by seconds) and the first read is RECON_MIN_AGE s after the send.
A fill found this way is journaled at the order's LIMIT price (the worst price it could have had), fee 0.0695 rounded to the
cent, id "recon-<nonce>", so the money check and the day limits see it. A window that settles before the two reads
agree leaves the order UNRESOLVED: buying stays suspended and the alert repeats every hour until it is cleared by hand
(clear()), because after settlement the position is gone and the fill cannot be measured from it.

The five-minute money check (balance vs journal) stays as the SECOND check.

Client order ids: the request body carries none. The exchange's documented field could not be verified from this
container (an unknown field might reject every real order), so the nonce is kept here as the local id and adding it to
the wire is an open item that needs one live check.
"""
import json, os, threading, time

FILE = None  # <cache>/order_state.json, set by serve.py; None = state kept in memory only (tests)
RECON_EVERY, RECON_MIN_AGE, RECON_GAP, TOL = 2.0, 8.0, 5.0, 0.02
FEE = 0.0695
ALERT_EVERY = 3600.0
MISMATCH_WAIT = 15.0  # a difference no open order explains must last this long (positions can lag our own fills) before it is UNRESOLVED
FINAL = ("FILLED", "PARTIAL", "UNFILLED", "REJECTED", "RECONCILED", "CLEARED")
OPEN = ("SENDING", "UNKNOWN", "UNRESOLVED")

_lock = threading.RLock()
_mem = {"recs": None}
notify = None  # callable(title, body) for phone alerts, set by serve.py
read_positions = None  # callable() -> {slug: position dict}; default: account.read("positions")
now_fn = time.time


def _load():
    if _mem["recs"] is not None:
        return _mem["recs"]
    recs = {}
    if FILE and os.path.exists(FILE):
        try:
            with open(FILE) as f:
                recs = json.load(f) or {}
        except (OSError, ValueError):
            recs = {}
        for r in recs.values():  # the server stopped between writing SENDING and the answer: the order may have filled
            if r.get("state") == "SENDING":
                r["state"] = "UNKNOWN"; r["why"] = "the server restarted while this order was being sent"; r["alerted"] = 0
    _mem["recs"] = recs
    return recs


def _save():
    if not FILE:
        return
    recs = _mem["recs"] or {}
    keep = {k: v for k, v in recs.items() if v.get("state") in OPEN or now_fn() - (v.get("at") or 0) < 86400}
    _mem["recs"] = keep
    tmp = FILE + ".tmp"
    os.makedirs(os.path.dirname(FILE), exist_ok=True)
    with open(tmp, "w") as f:
        json.dump(keep, f)
    os.replace(tmp, FILE)


def reset():
    """Tests: forget the in-memory copy (the next call reads FILE again)."""
    _mem["recs"] = None


def begin(nonce, slug, side, action, qty, limit, strategy=None):
    with _lock:
        recs = _load()
        recs[nonce] = {"nonce": nonce, "slug": slug, "side": side, "action": action, "qty": float(qty), "limit": float(limit),
                       "strategy": strategy, "at": round(now_fn(), 3), "state": "SENDING", "reads": []}
        _save()


def finish(nonce, code, out):
    """Classify the exchange's answer. Returns the state."""
    with _lock:
        recs = _load()
        r = recs.get(nonce)
        if r is None:
            return None
        filled = float(out.get("filled") or 0)
        st = str(out.get("state") or "")
        if code == 200 and (st or out.get("reject") or filled > 0):
            r["state"] = "FILLED" if filled >= r["qty"] - 1e-6 else "PARTIAL" if filled > 0 else "UNFILLED"
            r["filled"] = filled
        elif isinstance(code, int) and 400 <= code < 500:
            r["state"] = "REJECTED"; r["filled"] = 0.0
        else:
            r["state"] = "UNKNOWN"; r["alerted"] = 0
            r["why"] = f"no final answer from Polymarket (HTTP {code})"
        r["order_id"] = out.get("order_id")
        r["answered_at"] = round(now_fn(), 3)
        _save()
        return r["state"]


def unresolved():
    with _lock:
        return [dict(r) for r in _load().values() if r.get("state") in OPEN]


def blocking():
    """The records that suspend buying: UNKNOWN or UNRESOLVED (SENDING only while the send is in flight)."""
    with _lock:
        return [dict(r) for r in _load().values() if r.get("state") in ("UNKNOWN", "UNRESOLVED")]


def reservations(book="real"):
    """{slug: $} reserved for orders that may have filled: a BUY's whole qty at its limit plus the fee."""
    if book != "real":
        return {}
    out = {}
    for r in blocking():
        if r["action"] == "BUY":
            c = r["qty"] * r["limit"] + round(FEE * r["qty"] * r["limit"] * (1 - r["limit"]), 2)
            out[r["slug"]] = round(out.get(r["slug"], 0.0) + c, 2)
    return out


def _net_exchange(pos):
    if not pos:
        return 0.0
    for k in ("netPositionDecimal", "netPosition"):
        v = pos.get(k)
        try:
            return float(v)
        except (TypeError, ValueError):
            continue
    return 0.0


def _sign(r):
    """+1 when the order adds Up shares to the exchange's net position (BUY Up, SELL Down), -1 otherwise."""
    return 1 if (r["side"] == "Up") == (r["action"] == "BUY") else -1


def _net_journal(slug):
    import journal
    w = journal.window_real(slug, exclude=(), book="real")
    return round((w["legs"].get("Up") or 0.0) - (w["legs"].get("Down") or 0.0), 4)


def _positions():
    if read_positions:
        return read_positions()
    import account
    code, body = account.read("positions")
    if code != 200:
        raise RuntimeError(f"positions HTTP {code}")
    return json.loads(body).get("positions") or {}


def _alert(r, title):
    if notify and now_fn() - (r.get("alerted") or 0) >= ALERT_EVERY:
        try:
            notify(title, f"{r['action']} {r['qty']:g} {r['side']} at {r['limit'] * 100:.0f}c in {r['slug'][-15:]}: {r.get('why') or r['state']}. "
                          f"Buying is suspended until it is resolved.")
        except Exception:
            pass
        r["alerted"] = now_fn()


def reconcile():
    """One pass. Returns the records it resolved."""
    import journal
    done = []
    with _lock:
        recs = _load()
        todo = [r for r in recs.values() if r.get("state") in ("UNKNOWN", "UNRESOLVED")]
        for r in todo:
            _alert(r, "Order status unknown" if r["state"] == "UNKNOWN" else "Order still unresolved")
        todo = [r for r in todo if r["state"] == "UNKNOWN" and now_fn() - r["at"] >= RECON_MIN_AGE]
        if not todo:
            _save()
            return done
        try:
            pos = _positions()
        except Exception as e:
            for r in todo:
                r["why"] = f"could not read positions ({type(e).__name__})"
            _save()
            return done
        for r in todo:
            w = journal.window_of(r["slug"])
            ended = w and now_fn() >= w[1]
            delta = _net_exchange(pos.get(r["slug"])) - _net_journal(r["slug"])
            sign = _sign(r)
            # every order still open in this window: the exchange shows their fills together, so they bound the delta together
            peers = [x for x in recs.values() if x.get("slug") == r["slug"] and x.get("state") in OPEN]
            room = sum(x["qty"] for x in peers)
            raw = sign * delta
            bad = None
            if any(_sign(x) != sign for x in peers):
                bad = "another open order in this window points the other way, so the position cannot tell them apart"
            elif raw < -TOL or raw > room + TOL:
                bad = (f"the exchange position differs from the journal by {raw:+g} shares, outside what these orders could explain "
                       f"(0 to {room:g}): a fill the server did not make (the app?) or a missing journal line")
            if bad:
                r["reads"] = (r.get("reads") or [])[-5:] + [[round(now_fn(), 3), None]]
                if r.get("mismatch") and now_fn() - r["mismatch"] >= MISMATCH_WAIT or ended:
                    r["state"] = "UNRESOLVED"; r["alerted"] = 0; r["why"] = bad + "; clear it by hand once checked"
                    _alert(r, "Order unresolved: check it")
                else:
                    r.setdefault("mismatch", now_fn()); r["why"] = bad
                continue
            r.pop("mismatch", None)
            got = max(0.0, min(r["qty"], raw))
            r["reads"] = (r.get("reads") or [])[-5:] + [[round(now_fn(), 3), round(got, 4)]]
            prev = [x for x in r["reads"][:-1] if now_fn() - x[0] >= RECON_GAP and x[1] is not None]
            if ended and not (prev and abs(prev[-1][1] - got) <= TOL):
                r["state"] = "UNRESOLVED"; r["alerted"] = 0
                r["why"] = "the window settled before the position could be read twice; clear it by hand once checked"
                _alert(r, "Order unresolved: check it")
                continue
            if not (prev and abs(prev[-1][1] - got) <= TOL):
                continue
            got = round(got, 4) if got > TOL else 0.0
            if got > 0:
                px = r["limit"]
                journal.add_fill("real", r.get("strategy") if r.get("strategy") in ("manual", "martingale", "late", "s2", "advisor", "follow", "peak", "coinauto") else "manual",
                                 r["slug"], r["side"], r["action"], got, px, round(got * px, 2), round(FEE * got * px * (1 - px), 2),
                                 oid=f"recon-{r['nonce']}"[:80], ctx={"reconciled": True}, auto=True)
            r["state"], r["filled"], r["resolved_at"] = "RECONCILED", got, round(now_fn(), 3)
            r["why"] = f"reconciled from positions: {got:g} of {r['qty']:g} filled" + (" (journaled at the limit price)" if got else "")
            done.append(dict(r))
            if notify:
                try:
                    notify("Order reconciled", f"{r['action']} {r['side']} in {r['slug'][-15:]}: {r['why']}. Buying resumes.")
                except Exception:
                    pass
        _save()
    return done


def clear(nonce, filled=0.0, by="hand"):
    """Mark an UNKNOWN/UNRESOLVED order resolved by hand (after checking the app); filled > 0 journals that fill at the limit."""
    import journal
    with _lock:
        r = _load().get(nonce)
        if not r or r.get("state") not in OPEN:
            return None
        if filled and filled > 0:
            px = r["limit"]
            journal.add_fill("real", r.get("strategy") or "manual", r["slug"], r["side"], r["action"], filled, px, round(filled * px, 2),
                             round(FEE * filled * px * (1 - px), 2), oid=f"recon-{nonce}"[:80], ctx={"reconciled": True}, auto=True)
        r["state"], r["filled"], r["why"] = "CLEARED", float(filled or 0), f"cleared by {by}"
        _save()
        return dict(r)


def _loop():
    while True:
        try:
            if blocking():
                reconcile()
        except Exception:
            pass
        time.sleep(RECON_EVERY)


def start_thread(cache_dir):
    global FILE
    FILE = os.path.join(cache_dir, "order_state.json")
    reset()
    _load(); _save()
    threading.Thread(target=_loop, name="orderstate", daemon=True).start()
