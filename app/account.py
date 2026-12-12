"""the owner's Polymarket US account, READ-ONLY: his positions and balance for the window view.

The API key lives in one file on the server (default ~/.polybot/polyus.json, mode 600, outside the
repo). The page writes it once through POST /api/me/key and can never read it back. Only two signed
GET calls exist here, positions and balances; there is no order, cancel or transfer code at all, so
nothing on this page can trade even though Polymarket US keys can.

Signing (docs.polymarket.us/api-reference/authentication): headers X-PM-Access-Key, X-PM-Timestamp
(ms) and X-PM-Signature = base64(Ed25519(secret, f"{timestamp}{method}{path}")).
"""
import base64
import hashlib
import json
import os
import re
import time
import urllib.error
import urllib.request

import httppool

API = os.environ.get("POLYUS_API", "https://api.polymarket.us")
READS = {"positions": "/v1/portfolio/positions", "balance": "/v1/account/balances"}  # the only calls made
KEYFILE = os.path.expanduser(os.environ.get("POLYUS_KEYFILE", "~/.polybot/polyus.json"))
KEY_ID_RE = re.compile(r"^[0-9a-fA-F-]{20,64}$")


# ---------- Ed25519 (RFC 8032). The cryptography package when present, else this small pure version. ----------
_p = 2 ** 255 - 19
_L = 2 ** 252 + 27742317777372353535851937790883648493
_d = -121665 * pow(121666, _p - 2, _p) % _p
_I = pow(2, (_p - 1) // 4, _p)


def _xrecover(y):
    xx = (y * y - 1) * pow(_d * y * y + 1, _p - 2, _p)
    x = pow(xx, (_p + 3) // 8, _p)
    if (x * x - xx) % _p != 0:
        x = x * _I % _p
    return _p - x if x % 2 else x


_By = 4 * pow(5, _p - 2, _p) % _p
_B = (_xrecover(_By), _By, 1, _xrecover(_By) * _By % _p)


def _add(P, Q):
    A = (P[1] - P[0]) * (Q[1] - Q[0]) % _p
    B = (P[1] + P[0]) * (Q[1] + Q[0]) % _p
    C = 2 * P[3] * Q[3] * _d % _p
    D = 2 * P[2] * Q[2] % _p
    E, F, G, H = B - A, D - C, D + C, B + A
    return (E * F % _p, G * H % _p, F * G % _p, E * H % _p)


def _mul(s, P):
    Q = (0, 1, 1, 0)
    while s:
        if s & 1:
            Q = _add(Q, P)
        P = _add(P, P)
        s >>= 1
    return Q


def _enc(P):
    zi = pow(P[2], _p - 2, _p)
    x, y = P[0] * zi % _p, P[1] * zi % _p
    return (y | ((x & 1) << 255)).to_bytes(32, "little")


def _sign_pure(seed, msg):
    h = hashlib.sha512(seed).digest()
    a = int.from_bytes(h[:32], "little")
    a &= (1 << 254) - 8
    a |= 1 << 254
    A = _enc(_mul(a, _B))
    r = int.from_bytes(hashlib.sha512(h[32:] + msg).digest(), "little") % _L
    R = _enc(_mul(r, _B))
    k = int.from_bytes(hashlib.sha512(R + A + msg).digest(), "little") % _L
    return R + ((r + k * a) % _L).to_bytes(32, "little")


def sign(seed, msg):
    try:
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        return Ed25519PrivateKey.from_private_bytes(seed).sign(msg)
    except ImportError:
        return _sign_pure(seed, msg)


def clean(text):
    """Drop every space and line break: a key copied on a phone often carries them (the owner's two
    saves on 2026-11-18 were refused with 400 for this)."""
    return re.sub(r"\s+", "", text or "")


def public_of(seed):
    try:
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        from cryptography.hazmat.primitives import serialization
        return Ed25519PrivateKey.from_private_bytes(seed).public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    except ImportError:
        h = hashlib.sha512(seed).digest()
        a = int.from_bytes(h[:32], "little")
        a &= (1 << 254) - 8
        a |= 1 << 254
        return _enc(_mul(a, _B))


def seed_of(secret_b64):
    try:
        raw = base64.b64decode(clean(secret_b64), validate=True)
    except Exception:
        raise ValueError("The secret key has a character that is not part of a key. Copy it again with the copy button.")
    if len(raw) not in (32, 64):
        raise ValueError(f"The secret key is the wrong length ({len(raw)} bytes, expected 64). Part of it may be missing.")
    # a 64-byte secret is seed + public key: the second half must come from the first, which catches a mistyped character
    if len(raw) == 64 and public_of(raw[:32]) != raw[32:]:
        raise ValueError("The secret key looks mistyped (it does not check out). Copy it with the copy button rather than typing it.")
    return raw[:32]


# ---------- the key file ----------
def _env_key():
    """POLYUS_KEY_ID + POLYUS_SECRET_KEY from the environment (or .env loaded by serve.py) win over the key file."""
    k, s = os.environ.get("POLYUS_KEY_ID", "").strip(), os.environ.get("POLYUS_SECRET_KEY", "").strip()
    return (k, s) if k and s else None


def configured():
    return _env_key() is not None or os.path.isfile(KEYFILE)


def save_key(key_id, secret):
    key_id, secret = clean(key_id), clean(secret)
    if not KEY_ID_RE.match(key_id):
        raise ValueError("The Key ID looks wrong. It should look like 8-4-4-4-12 letters and digits.")
    seed_of(secret)  # validates
    os.makedirs(os.path.dirname(KEYFILE), mode=0o700, exist_ok=True)
    tmp = KEYFILE + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump({"key_id": key_id, "secret": secret, "saved": int(time.time())}, f)
    os.chmod(tmp, 0o600)
    os.replace(tmp, KEYFILE)


def forget_key():
    try:
        os.remove(KEYFILE)
    except FileNotFoundError:
        pass


def _load():
    env = _env_key()
    if env:
        return env[0], seed_of(env[1])
    with open(KEYFILE) as f:
        k = json.load(f)
    return k["key_id"], seed_of(k["secret"])


# ---------- SHADOW: a second, paper-only copy of the server (the owner 2026-12-11: "can we do like a paper test on it") ----------
# POLYUS_SHADOW=1 in the environment of a serve.py started with its own --cache-dir and POLYUS_TRADEFILE. That copy runs
# Auto with other settings on PAPER next to the live server and can never send an order: trade._post refuses, trade.place
# takes only paper orders, trade.settings forces Paper on and every real switch off. Its "account" is a made-up bankroll:
# POLYUS_SHADOW_BANK dollars plus what its paper book has won or lost, so Size by balance works on the paper money. It
# needs no key at all (run it with POLYUS_KEYFILE pointing at a file that does not exist): account reads are answered
# here, orders are refused, and live prices come from the real server on the same box (shadowrelay.py), not a socket.
SHADOW = os.environ.get("POLYUS_SHADOW") == "1"
try:
    SHADOW_BANK = float(os.environ.get("POLYUS_SHADOW_BANK") or 500.0)
except ValueError:
    SHADOW_BANK = 500.0


def shadow_balance():
    """The shadow copy's cash: the starting bank + settled paper results - what open paper bets cost."""
    import journal
    bal = SHADOW_BANK
    for b in journal.bets():
        if b.get("book") != "paper":
            continue
        if b.get("pnl") is not None:
            bal += b["pnl"]
        else:
            bal -= (b.get("buy_usd") or 0.0) - (b.get("sell_usd") or 0.0) + (b.get("fee") or 0.0)
    return round(bal, 2)


# One shared answer per read (the owner, 2026-12-12: "it takes so long to buy", "the selling takes forever"). Measured that
# morning on the server: Polymarket answered 429 (too many requests) to 108 of the account reads in 15 minutes, because
# the open pages, Auto, the journal and every quote each read positions on their own. A Buy or Sell quote then failed with
# "could not read your positions (429)" and the tap had to be repeated. Now every caller shares one read: an answer under
# SHARE_TTL seconds old is reused, only one read is in flight at a time, and after a refusal (429 or a network error) the
# last good answer (under STALE_OK seconds, no order since) stands in for the page and the owner's taps (never for a bot)
# while the next read waits BACKOFF seconds. Every order clears it
# (forget_reads), so the next read after a fill is fresh. serve.py turns SHARED on; tests and tools read directly.
import threading
SHARED = False
SHARE_TTL, STALE_OK, BACKOFF = 1.0, 15.0, 2.0
_shared = {}  # what -> {"res": (200, body), "good_at": time of that answer, "reuse": False after an order, "fail_at": last refusal}
_shared_locks = {w: threading.Lock() for w in READS}


def forget_reads():
    """After an order: the next read of positions or balance goes to the exchange (a refusal still falls back)."""
    for v in _shared.values():
        v["reuse"] = False


def read(what, now_ms=None, stale=False):
    """GET one of READS, signed. Returns (status, body bytes). Never includes the key in the result.
    stale=True (the page's own displays and the owner's taps only, never a bot): after a refusal, the last good answer stands in,
    if no order has gone out since it was read."""
    if not SHARED or SHADOW or now_ms is not None or what not in READS:
        return _read(what, now_ms)
    with _shared_locks[what]:  # one read in flight; whoever waited gets the answer it brought back
        st = _shared.setdefault(what, {"res": None, "good_at": 0.0, "reuse": False, "fail_at": 0.0})
        now = time.time()
        if st["res"] and st["reuse"] and now - st["good_at"] < SHARE_TTL:
            return st["res"]
        stale_ok = stale and st["res"] is not None and st["reuse"] and now - st["good_at"] < STALE_OK
        if stale_ok and now - st["fail_at"] < BACKOFF:
            return st["res"]  # refused a moment ago: don't knock again yet, the last good answer stands in
        code, body = _read(what)
        if code == 200:
            st.update(res=(code, body), good_at=time.time(), reuse=True)
            return code, body
        st["fail_at"] = time.time()
        return st["res"] if stale_ok else (code, body)


def _read(what, now_ms=None):
    path = READS[what]
    if SHADOW:  # no call to the real account: nothing is held, and the balance is the paper bankroll
        if what == "balance":
            try:
                bal = shadow_balance()
            except Exception as e:
                return 502, json.dumps({"error": type(e).__name__}).encode()
            return 200, json.dumps({"balances": [{"currency": "USD", "currentBalance": bal, "buyingPower": bal, "shadow": True}]}).encode()
        return 200, json.dumps({"positions": {}}).encode()
    key_id, seed = _load()
    ts = str(now_ms if now_ms is not None else int(time.time() * 1000))
    sig = base64.b64encode(sign(seed, f"{ts}GET{path}".encode())).decode()
    hdr = {"X-PM-Access-Key": key_id, "X-PM-Timestamp": ts, "X-PM-Signature": sig, "Accept": "application/json", "User-Agent": "desk-polychart/1.0"}
    try:  # a kept-alive connection (httppool, 2026-12-08): the positions read sits right before every bot buy
        code, body = httppool.get(API + path, headers=hdr, timeout=15)
        return code, (body[:2000] if code >= 400 else body)
    except Exception as e:
        return 502, json.dumps({"error": type(e).__name__}).encode()
