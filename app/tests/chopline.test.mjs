// node --test app/tests/chopline.test.mjs
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { lineText, headline, levelClass } from '../js/chopline.js';

const now = { chop: 1, kind: 'trend up', vol: 4, vol_name: 'busy', vol_week: 2, move5_bps: 12.3, trend1h_bps: -40, cross: 3, range_bps: 25 };

test('trend, size of moves, 5 min and 1 h in percent, then the window', () => {
  const t = lineText({ now, recent: [{ chop: 2 }, { chop: 5 }, { chop: null }] });
  assert.equal(t, '📈 Trending up · chop 1/5 · moves busy 4/5 (2/5 for this week) · 5 min +0.12% · 1 h −0.40%\nThis window: crossed the target 3× · range 0.25% · last windows 2 5 ·');
  assert.equal(levelClass({ now }), 'px-chop chop-1');
});

test('choppy, warming up, stale, off', () => {
  assert.equal(headline({ chop: 5, kind: 'choppy' }), '〰️ Choppy · chop 5/5');
  assert.match(lineText({ now: { chop: null } }), /warming up/);
  assert.match(lineText({ stale: true, now: null }), /no live BTC price/);
  assert.equal(lineText({ off: true }), '');
  assert.equal(lineText(null), '');
});
