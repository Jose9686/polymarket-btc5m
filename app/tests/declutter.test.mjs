import { test } from 'node:test';
import assert from 'node:assert/strict';
import { declutter, markerKind, shortPattern } from '../js/declutter.js';

const mk = (time, text, position = 'aboveBar') => ({ time, text, position, shape: 'circle', color: '#fff' });

test('kinds and short pattern names', () => {
  assert.equal(markerKind(mk(1, '04:10 start app $47,187.52 ✓ · ours +55')), 'start');
  assert.equal(markerKind(mk(1, '04:05 close app $47,187.52 UP ✓')), 'close');
  assert.equal(markerKind(mk(1, 'PEAK 81¢')), 'peak');
  assert.equal(markerKind(mk(1, 'BUY UP S2')), 'trade');
  assert.equal(markerKind(mk(1, 'Double top ↓')), 'pattern');
  assert.equal(markerKind(mk(1, 'turned')), 'speed');
  assert.equal(shortPattern('Head and shoulders ↓'), 'H&S ↓');
});

test('the screenshot case: at most 2 patterns, one labelled start and close, no labels piled together', () => {
  const ms = [
    mk(100, 'Breakdown ↓'), mk(110, 'Breakdown ↓'), mk(200, 'Ascending triangle ↑', 'belowBar'), mk(205, 'Ascending triangle ↑', 'belowBar'),
    mk(300, 'Breakout ↑', 'belowBar'), mk(400, 'Head and shoulders ↓'), mk(410, 'Double top ↓'), mk(415, 'Double top ↓'),
    mk(0, '03:55 close app $47,095.58 UP ✓', 'belowBar'), mk(5, '04:00 start app $47,095.58 ✓ · ours +66'),
    mk(300, '04:00 close app $47,160.02 UP ✓', 'belowBar'), mk(305, '04:05 start app $47,160.02 ✓'),
    mk(600, '04:05 close app $47,187.52 UP ✓', 'belowBar'), mk(605, '04:10 start app $47,187.52 ✓ · ours +55'),
    mk(700, 'PEAK 81¢'), mk(702, 'PEAK 82¢'), mk(705, 'Double bottom ↑', 'belowBar'),
  ];
  const out = declutter(ms, { gap: 20 });
  assert.equal(out.length, 2 + 6 + 2, 'only the newest 2 of 9 patterns are drawn; window and PEAK marks all stay as icons');
  const labelled = out.filter((m) => m.text);
  assert.ok(labelled.filter((m) => /start/.test(m.text)).length <= 1);
  assert.ok(labelled.filter((m) => /close/.test(m.text)).length <= 1);
  assert.ok(labelled.filter((m) => /PEAK/.test(m.text)).length <= 1);
  for (const side of ['aboveBar', 'belowBar']) {
    const t = labelled.filter((m) => m.position === side).map((m) => m.time).sort((a, b) => a - b);
    for (let i = 1; i < t.length; i++) assert.ok(t[i] - t[i - 1] >= 20, `${side} labels ${t[i - 1]} and ${t[i]} too close`);
  }
  assert.ok(out.every((m, i) => !i || m.time >= out[i - 1].time), 'sorted');
  assert.equal(ms[0].text, 'Breakdown ↓', 'input untouched');
});

test('trades always drawn; speed markers are icons except the latest turn', () => {
  const out = declutter([mk(1, 'BUY UP S1', 'belowBar'), mk(50, 'BUY UP S2', 'belowBar'), mk(100, 'SELL'), mk(150, 'BUY DOWN MKT'), mk(200, 'BUY UP MKT', 'belowBar'),
    mk(10, 'turned'), mk(60, 'slowing'), mk(120, 'turned')], { gap: 5 });
  assert.equal(out.filter((m) => m.shape).length, 8);
  assert.equal(out.filter((m) => /^(BUY|SELL)/.test(m.text)).length, 3);
  assert.deepEqual(out.filter((m) => m.text === 'turned').map((m) => m.time), [120]);
});

test('a trade label is never hidden by a pattern next to it', () => {
  const out = declutter([mk(100, 'BUY UP S2', 'belowBar'), mk(105, 'Ascending triangle ↑', 'belowBar')], { gap: 20 });
  assert.deepEqual(out.map((m) => m.text), ['BUY UP S2', '']);
});
