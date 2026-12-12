import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { guideFeatures, guideProb, GUIDE_MODELS, secondsFromTrades, guideCall, modelFor } from '../js/guidemodel.js';

// Recorded Binance seconds + the features/probabilities research/guide_lab/study.py computed for them (export_model.py).
const FX = JSON.parse(readFileSync(new URL('./fixtures/guidemodel_cases.json', import.meta.url)));

test('features and probability match the Python study on recorded seconds', () => {
  assert.ok(FX.cases.length >= 6);
  for (const cs of FX.cases) {
    const spec = GUIDE_MODELS[cs.model];
    const x = guideFeatures(cs.close, cs.vol, cs.tb, cs.t, spec);
    for (const col of spec.cols) {
      const want = cs.x[col], got = x[col], tol = 1e-3 + 1e-3 * Math.abs(want);
      assert.ok(Math.abs(got - want) <= tol, `${cs.model} t=${cs.t} ${col}: js ${got} python ${want}`);
    }
    assert.ok(Math.abs(guideProb(x, spec) - cs.p) < 2e-3, `${cs.model} p`);
  }
});

test('model per chart candle size and trades -> seconds', () => {
  assert.equal(modelFor(0).horizon, 20); assert.equal(modelFor(1).horizon, 20); assert.equal(modelFor(5).horizon, 30); assert.equal(modelFor(60).horizon, 60);
  const t = 1_800_000_000, trades = [];
  for (let s = t - 3000; s < t; s++) trades.push({ ts: s * 1000 + 300, price: 60000 + Math.sin(s / 50) * 20, size: 0.01, side: s % 3 ? 'buy' : 'sell' });
  const sec = secondsFromTrades(trades, t);
  assert.equal(sec.c.length, 3700); assert.ok(Number.isFinite(sec.c[0]));
  const call = guideCall(trades, t + 3, 5);
  assert.ok(call && call.p > 0 && call.p < 1 && call.horizon === 30 && call.at === t);
  assert.equal(guideCall(trades.slice(-100), t, 5), null, 'needs 10 minutes of trades');
});
