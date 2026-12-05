// the owner's Polymarket US key box (account.py + serve.py): the key goes in once, is stored mode 600 outside
// the repo, and can never be read back. Only positions and balance are ever requested with it.
import { test, before, after } from 'node:test';
import assert from 'node:assert/strict';
import { spawn, execFileSync } from 'node:child_process';
import { mkdtempSync, statSync, readFileSync, existsSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { createServer } from 'node:http';

const PORT = 19870 + Math.floor(Math.random() * 100);
const dir = mkdtempSync(join(tmpdir(), 'polyus-'));
const KEYFILE = join(dir, 'sub', 'polyus.json');
// a valid 64-byte secret (seed + its public key), made the way Polymarket's are
const SECRET = execFileSync('python3', ['-c', `
import base64
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives import serialization as s
seed=bytes(range(32)); pub=Ed25519PrivateKey.from_private_bytes(seed).public_key().public_bytes(s.Encoding.Raw,s.PublicFormat.Raw)
print(base64.b64encode(seed+pub).decode())`]).toString().trim();
const KEY_ID = '00000000-1111-2222-3333-444444444444';
let srv, api, seen = [];
const base = `http://127.0.0.1:${PORT}`;

before(async () => {
  // a stand-in for api.polymarket.us that records what it is asked
  api = createServer((req, res) => { seen.push({ method: req.method, url: req.url, h: req.headers }); res.setHeader('Content-Type', 'application/json'); res.end(req.url.includes('positions') ? '{"positions":{}}' : '{"balances":[]}'); });
  await new Promise((r) => api.listen(0, '127.0.0.1', r));
  srv = spawn('python3', [new URL('../serve.py', import.meta.url).pathname, '--port', String(PORT), '--quiet', '--cache-dir', join(dir, 'cache')],
    { stdio: 'ignore', env: { ...process.env, POLYUS_KEYFILE: KEYFILE, POLYUS_API: `http://127.0.0.1:${api.address().port}` } });
  for (let i = 0; i < 50; i++) { try { if ((await fetch(`${base}/healthz`)).ok) break; } catch {} await new Promise((r) => setTimeout(r, 100)); }
});
after(() => { srv?.kill(); api?.close(); });

const post = (body, h = { 'X-Desk': '1' }) => fetch(`${base}/api/me/key`, { method: 'POST', headers: { 'Content-Type': 'application/json', ...h }, body: JSON.stringify(body) });

test('no key: status says so, positions 404', async () => {
  assert.deepEqual(await (await fetch(`${base}/api/me/status`)).json(), { configured: false });
  assert.equal((await fetch(`${base}/api/me/positions`)).status, 404);
});

test('a cross-site POST (no X-Desk header) is refused', async () => {
  assert.equal((await post({ keyId: KEY_ID, secret: SECRET }, {})).status, 404);
  assert.equal(existsSync(KEYFILE), false);
});

test('a bad secret is refused without saving', async () => {
  const r = await post({ keyId: KEY_ID, secret: 'not base64!!' });
  assert.equal(r.status, 400);
  assert.equal(existsSync(KEYFILE), false);
});

test('a mistyped secret (one character changed) is refused with a clear message', async () => {
  const bad = SECRET.slice(0, 10) + (SECRET[10] === 'A' ? 'B' : 'A') + SECRET.slice(11);
  const r = await post({ keyId: KEY_ID, secret: bad });
  assert.equal(r.status, 400);
  assert.match((await r.json()).error, /mistyped|character|length/);
  assert.equal(existsSync(KEYFILE), false);
});

test('saving: file mode 600, never echoed, positions signed and read-only', async () => {
  // pasted from a phone: line breaks and spaces inside the secret, spaces around the key ID
  const r = await post({ keyId: ` ${KEY_ID} `, secret: `${SECRET.slice(0, 44)}\n ${SECRET.slice(44)} ` });
  assert.equal(r.status, 200);
  const txt = await r.text();
  assert.ok(!txt.includes(SECRET) && !txt.includes(KEY_ID), txt);
  assert.equal(statSync(KEYFILE).mode & 0o777, 0o600);
  assert.equal(JSON.parse(readFileSync(KEYFILE, 'utf8')).secret, SECRET);
  assert.deepEqual(await (await fetch(`${base}/api/me/status`)).json(), { configured: true });
  seen = [];
  const pos = await fetch(`${base}/api/me/positions`);
  assert.equal(pos.status, 200);
  assert.deepEqual(await pos.json(), { positions: {} });
  assert.equal(seen.length, 1);
  assert.equal(seen[0].method, 'GET');
  assert.equal(seen[0].url, '/v1/portfolio/positions');
  assert.equal(seen[0].h['x-pm-access-key'], KEY_ID);
  assert.match(seen[0].h['x-pm-timestamp'], /^\d{13}$/);
  // the signature verifies against the public key of the seed (Ed25519 over timestamp+GET+path)
  const ok = execFileSync('python3', ['-c', `
import base64,sys
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
k=Ed25519PrivateKey.from_private_bytes(base64.b64decode(sys.argv[1])[:32]).public_key()
k.verify(base64.b64decode(sys.argv[2]), (sys.argv[3]+'GET/v1/portfolio/positions').encode()); print('ok')`, SECRET, seen[0].h['x-pm-signature'], seen[0].h['x-pm-timestamp']]).toString().trim();
  assert.equal(ok, 'ok');
  // nothing else is reachable through it
  assert.equal((await fetch(`${base}/api/me/orders`)).status, 404);
});

test('forget: DELETE removes the file', async () => {
  assert.equal((await fetch(`${base}/api/me/key`, { method: 'DELETE', headers: { 'X-Desk': '1' } })).status, 200);
  assert.equal(existsSync(KEYFILE), false);
});
