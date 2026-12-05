// The live position-management panel for the bet-sizing advisor (js/advisor.js). It paints the dashboard the owner asked for,
// posts each recommended BUY to the server's paper shadow book (advisor.py), and, only when trading is LIVE and the
// "Advisor auto" switch is ON, sends that BUY as a real order through the same quote + order path as the buttons, where
// trade.py checks every gate again (its own switch, 5m only, entry by 4:00, $10/$20, price under the lower bound, $100 day,
// the daily loss limit). One paper bet and at most one real attempt per window from this page.
import { decide, fee, ADVISOR_CFG } from './advisor.js';

const $ = (id) => document.getElementById(id);
const fin = (x) => typeof x === 'number' && Number.isFinite(x);
const usd = (x) => (fin(x) ? `${x < 0 ? '−' : ''}$${Math.abs(x).toFixed(2)}` : '—');
const sgnUsd = (x) => (fin(x) ? `${x >= 0 ? '+' : '−'}$${Math.abs(x).toFixed(2)}` : '—');
const pct = (x) => (fin(x) ? `${(x * 100).toFixed(0)}%` : '—');

const st = { srv: null, srvAt: 0, slug: null, paperSent: new Set(), realTried: new Set(), last: null, busy: false, msg: '' };

export async function advisorPoll(slug) {
  try {
    const r = await fetch(`/api/advisor${slug ? `?slug=${encodeURIComponent(slug)}` : ''}`, { cache: 'no-store' });
    if (r.ok) { st.srv = await r.json(); st.srvAt = Date.now(); st.slug = slug; }
  } catch {}
}

// inp: everything decide() needs except the account, which comes from the server; ctx: {slug, start, live, deskJson, settings}
export function advisorTick(inp, ctx) {
  const a = st.srv?.account && st.slug === ctx.slug ? st.srv.account : null;
  const account = { bank: inp.bank, realizedToday: a?.realized_today ?? 0, openWorstLoss: a?.open_worst ?? 0, pendingCost: 0, serverLock: a?.daily_loss || 0 };
  const d = decide({ ...inp, realizedWindow: a?.window_realized ?? 0, spentWindow: a?.advisor_spent_window ?? 0, account });
  st.last = d;
  paint(d, a, inp, ctx);
  if (d.stake > 0 && d.side && ctx.slug) { shadow(d, inp, ctx); real(d, inp, ctx); }
  return d;
}

function shadow(d, inp, ctx) {
  if (st.paperSent.has(ctx.slug)) return;
  st.paperSent.add(ctx.slug);
  const ask = d.side === 'Up' ? inp.askUp : inp.askDown, ps = d.side === 'Up' ? d.p : 1 - d.p;
  fetch('/api/advisor/paper', { method: 'POST', headers: { 'Content-Type': 'application/json', 'X-Desk': '1' },
    body: JSON.stringify({ slug: ctx.slug, side: d.side, usd: Math.min(d.stake, ADVISOR_CFG.perOrder), ask, p: ps, p_lo: Math.max(0, ps - d.margin), reason: d.reasons.join(' ') }) })
    .then(() => advisorPoll(ctx.slug)).catch(() => {});
}

async function real(d, inp, ctx) {
  const s = ctx.settings;
  if (!s?.live || !s?.advisor_auto || !ctx.keyed || st.busy || st.realTried.has(ctx.slug)) return;
  st.realTried.add(ctx.slug); st.busy = true;
  const ask = d.side === 'Up' ? inp.askUp : inp.askDown, ps = d.side === 'Up' ? d.p : 1 - d.p, pLo = Math.max(0, ps - d.margin);
  // the quote's cap is fair - min_edge; this fair makes the cap the lower bound minus the fee, so no fill can cost more than the model's floor
  const fair = Math.min(0.99, pLo - fee(ask) + (s.min_edge ?? 1) / 100 - 0.002);
  try {
    const q = await ctx.deskJson('/api/me/quote', { slug: ctx.slug, side: d.side, action: 'BUY', usd: d.stake, fair });
    if (!q?.plan?.qty) { st.msg = `Advisor: no order (${q?.plan?.why_none || 'nothing to buy under the cap'})`; return; }
    const nonce = crypto.getRandomValues(new Uint32Array(3)).join('-');
    const r = await ctx.deskJson('/api/me/order', { slug: ctx.slug, side: d.side, action: 'BUY', qty: q.plan.qty, limit: q.plan.limit, nonce,
      strategy: 'advisor', p_lo: pLo, model_p: ps, price: ask });
    st.msg = r?.filled ? `Advisor bought ${r.filled} ${d.side} at ${(r.avg * 100).toFixed(0)}¢ (real)` : `Advisor order not filled${r?.error ? `: ${r.error}` : ''}`;
  } catch (e) { st.msg = `Advisor order refused: ${e.message || e}`; } finally { st.busy = false; advisorPoll(ctx.slug); }
}

function cell(id, v, cls = '') { const e = $(id); if (e) { e.textContent = v; e.className = `av ${cls}`; } }
const tone = (x) => (fin(x) ? (x > 0 ? 'up' : x < 0 ? 'down' : '') : '');

function paint(d, a, inp, ctx) {
  if (!$('adv')) return;
  const wp = d.windowPnl;
  cell('adv-bal', usd(inp.bank));
  cell('adv-day', a ? sgnUsd(a.realized_today) : '—', tone(a?.realized_today));
  const lock = a?.daily_loss > 0 ? ` (your $${a.daily_loss.toFixed(0)} lock binds first)` : '';
  cell('adv-budget', `${usd(d.budgetLeft)} / $${ADVISOR_CFG.dailyBudget}${lock}`, d.budgetLeft < 1 ? 'down' : '');
  cell('adv-win', wp ? sgnUsd(wp.total) : '—', tone(wp?.total));
  cell('adv-be', wp ? usd(wp.toBreakeven) : '—');
  cell('adv-bet', usd(d.stake), d.stake > 0 ? 'warn' : '');
  cell('adv-strike', fin(inp.strike) ? `$${inp.strike.toLocaleString('en-US', { maximumFractionDigits: 2 })}` : '—');
  cell('adv-dist', fin(d.distance) ? sgnUsd(d.distance).replace('.00', '') : '—', tone(d.distance));
  cell('adv-rec', pct(d.pRecross));
  const pWin = wp?.pBreakevenHold != null && inp.position ? wp.pBreakevenHold : d.side ? (d.side === 'Up' ? d.p : 1 - d.p) : null;
  cell('adv-pwin', pct(pWin));
  cell('adv-p', fin(d.p) ? (d.pSrc === 'market' ? `Up ${pct(d.p)} (market)` : `Up ${pct(d.p)} (${pct(d.pLo)}–${pct(d.pHi)})${d.modelValid === false ? ' · last min' : ''}`) : '—');
  cell('adv-left', `${d.secondsLeft} s${d.secondsLeft <= 60 ? ' · no new entries' : ''}`);
  cell('adv-act', d.action, d.action.startsWith('BUY UP') ? 'up' : d.action.startsWith('BUY DOWN') ? 'down' : d.action === 'WAIT — NO TRADE' ? '' : 'warn');
  const ev = fin(d.evNet) ? ` Expected net ${sgnUsd(d.evNet)}, worst case −$${(d.maxLoss ?? 0).toFixed(2)}.` : '';
  $('adv-why').textContent = d.reasons.join(' ') + ev;
  const s = ctx.settings, auto = s?.live && s?.advisor_auto;
  $('adv-mode').textContent = auto ? 'AUTO · real orders ON' : s?.advisor_auto ? 'auto ON, but trading is OFF (🔑)' : 'advice + paper book only';
  $('adv-mode').className = `adv-mode ${auto ? 'on' : ''}`;
  if ($('adv-auto') && document.activeElement !== $('adv-auto')) $('adv-auto').checked = !!s?.advisor_auto;
  const c = st.srv;
  if (c) {
    const f = (x) => (x?.n ? `${sgnUsd(x.pnl)} on ${x.n} (${x.win_pct}% won, ${x.per_dollar_pct}% per $)` : 'no settled bets');
    $('adv-cmp').textContent = `Last ${c.days} days · advisor paper ${f(c.advisor)} · your real bets ${f(c.real)} · paper martingale ${f(c.paper_martingale)}`;
  }
  $('adv-msg').textContent = st.msg || (d.modelValid === false ? 'Last minute: outside the tested range, no new entries.' : '');
}
