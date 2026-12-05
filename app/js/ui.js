// DOM pieces: the floating Indicators menu, the settings window, the on-chart legends,
// the targets panel and toasts. They read indicator definitions and instances and call
// back into app.js; they hold no market data of their own.

import { INDICATORS, CATEGORIES, defaultParams, defaultStyles, paramLabel } from './indicators/registry.js';
import { formatValue, fmtCents } from './chart.js';

export const ICON = {
  eye: '<svg viewBox="0 0 18 18"><path fill="currentColor" d="M9 4C5.1 4 2.4 7.3 1.6 8.6a.8.8 0 0 0 0 .8C2.4 10.7 5.1 14 9 14s6.6-3.3 7.4-4.6a.8.8 0 0 0 0-.8C15.6 7.3 12.9 4 9 4zm0 8.5A3.5 3.5 0 1 1 9 5.5a3.5 3.5 0 0 1 0 7zM9 7a2 2 0 1 0 0 4 2 2 0 0 0 0-4z"/></svg>',
  eyeOff: '<svg viewBox="0 0 18 18"><path fill="currentColor" d="M2.7 2 2 2.7l2.4 2.4C2.9 6.2 1.9 7.6 1.6 8.6a.8.8 0 0 0 0 .8C2.4 10.7 5.1 14 9 14c1.3 0 2.5-.4 3.5-.9l2.8 2.8.7-.7L2.7 2zM9 12.5A3.5 3.5 0 0 1 5.6 8.3l1.2 1.2A2 2 0 0 0 9 11l1.2 1.2c-.4.2-.8.3-1.2.3zm7.4-3.1a.8.8 0 0 0 0-.8C15.6 7.3 12.9 4 9 4c-.8 0-1.6.1-2.3.4l1.4 1.4A3.5 3.5 0 0 1 12.2 9.9l2 2c1.1-.9 1.9-1.9 2.2-2.5z"/></svg>',
  gear: '<svg viewBox="0 0 18 18"><path fill="currentColor" d="M10.3 1.5H7.7l-.4 2a5.6 5.6 0 0 0-1.4.8l-1.9-.7-1.3 2.3 1.5 1.3a5.6 5.6 0 0 0 0 1.6L2.7 10l1.3 2.3 1.9-.7c.4.3.9.6 1.4.8l.4 2h2.6l.4-2c.5-.2 1-.5 1.4-.8l1.9.7 1.3-2.3-1.5-1.3a5.6 5.6 0 0 0 0-1.6l1.5-1.3-1.3-2.3-1.9.7a5.6 5.6 0 0 0-1.4-.8l-.4-2zM9 11.5a2.5 2.5 0 1 1 0-5 2.5 2.5 0 0 1 0 5z"/></svg>',
  trash: '<svg viewBox="0 0 18 18"><path fill="currentColor" d="M7 2h4l.5 1H15v1.5H3V3h3.5L7 2zm-3 3.5h10l-.8 10H4.8L4 5.5zm3 2v6h1v-6H7zm3 0v6h1v-6h-1z"/></svg>',
  close: '<svg viewBox="0 0 18 18"><path fill="currentColor" d="m4.4 3.6 4.6 4.6 4.6-4.6.8.8L9.8 9l4.6 4.6-.8.8L9 9.8l-4.6 4.6-.8-.8L8.2 9 3.6 4.4z"/></svg>',
  plus: '<svg viewBox="0 0 18 18"><path fill="currentColor" d="M8.25 2h1.5v6.25H16v1.5H9.75V16h-1.5V9.75H2v-1.5h6.25z"/></svg>',
  back: '<svg viewBox="0 0 18 18"><path fill="currentColor" d="M11.5 3.5 6 9l5.5 5.5-.9.9L4.2 9l6.4-6.4z"/></svg>',
  search: '<svg viewBox="0 0 18 18" width="16" height="16"><path fill="currentColor" d="M7.5 2a5.5 5.5 0 0 1 4.4 8.8l3.9 3.9-1 1-3.9-3.9A5.5 5.5 0 1 1 7.5 2zm0 1.4a4.1 4.1 0 1 0 0 8.2 4.1 4.1 0 0 0 0-8.2z"/></svg>',
  up: '<svg viewBox="0 0 18 18"><path fill="currentColor" d="M3.6 11.4 9 6l5.4 5.4-.9.9L9 7.8l-4.5 4.5z"/></svg>',
  down: '<svg viewBox="0 0 18 18"><path fill="currentColor" d="M3.6 6.6 9 12l5.4-5.4-.9-.9L9 10.2 4.5 5.7z"/></svg>',
};

export const h = (tag, attrs = {}, ...kids) => {
  const e = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (k === 'class') e.className = v;
    else if (k === 'html') e.innerHTML = v;
    else if (k.startsWith('on')) e.addEventListener(k.slice(2), v);
    else if (v !== false && v !== null && v !== undefined) e.setAttribute(k, v === true ? '' : v);
  }
  for (const k of kids.flat()) if (k !== null && k !== undefined && k !== false) e.append(k instanceof Node ? k : document.createTextNode(String(k)));
  return e;
};
const ibtn = (icon, title, fn, extra = '') => h('button', { class: `ibtn ${extra}`, title, 'aria-label': title, html: ICON[icon], onclick: (e) => { e.stopPropagation(); fn(e); } });

export function makeDraggable(panel, handle) {
  handle.addEventListener('pointerdown', (e) => {
    if (e.target.closest('button,input')) return;
    const r = panel.getBoundingClientRect(), dx = e.clientX - r.left, dy = e.clientY - r.top;
    const move = (ev) => {
      panel.style.left = `${Math.max(0, Math.min(window.innerWidth - 60, ev.clientX - dx))}px`;
      panel.style.top = `${Math.max(0, Math.min(window.innerHeight - 40, ev.clientY - dy))}px`;
      panel.style.transform = 'none';
    };
    const up = () => { window.removeEventListener('pointermove', move); window.removeEventListener('pointerup', up); };
    window.addEventListener('pointermove', move); window.addEventListener('pointerup', up);
  });
}

// ---------------- the Indicators menu ----------------
export class IndicatorMenu {
  constructor(el, cb) { this.el = el; this.cb = cb; this.view = 'active'; this.query = ''; this.cat = 'all'; }

  toggle(anchor) { this.el.hidden ? this.open(anchor) : this.close(); }
  open(anchor, view) {
    if (view) this.view = view;
    this.el.hidden = false;
    if (!this.placed && anchor) {
      const r = anchor.getBoundingClientRect();
      this.el.style.left = `${Math.min(window.innerWidth - 372, r.left)}px`; this.el.style.top = `${r.bottom + 6}px`; this.placed = true;
    }
    this.render();
  }
  close() { this.el.hidden = true; this.view = 'active'; }

  render() {
    if (this.el.hidden) return;
    this.el.replaceChildren();
    const head = h('div', { class: 'fp-head' });
    if (this.view === 'library') head.append(ibtn('back', 'Back to active indicators', () => { this.view = 'active'; this.render(); }));
    head.append(h('span', {}, this.view === 'library' ? 'Add indicator' : 'Indicators'), h('span', { class: 'grow' }), ibtn('close', 'Close', () => this.close(), 'always'));
    makeDraggable(this.el, head);
    this.el.append(head);
    this.view === 'library' ? this.renderLibrary() : this.renderActive();
  }

  renderActive() {
    const body = h('div', { class: 'fp-body' });
    const list = this.cb.getActive();
    if (!list.length) body.append(h('div', { class: 'fp-empty' }, 'No indicators on the chart yet.'));
    for (const inst of list) {
      const row = h('div', { class: `irow ${inst.visible ? '' : 'off'}`, title: inst.def.name, onclick: () => this.cb.onSettings(inst.uid) },
        h('span', { class: 'nm' }, `${inst.def.name} (${inst.def.short}) `, h('span', { class: 'pm' }, paramLabel(inst.def, inst.params))),
        h('span', { class: 'icons' },
          ibtn(inst.visible ? 'eye' : 'eyeOff', inst.visible ? 'Hide' : 'Show', () => this.cb.onToggle(inst.uid)),
          ibtn('gear', 'Settings', () => this.cb.onSettings(inst.uid)),
          ibtn('trash', 'Remove', () => this.cb.onRemove(inst.uid))));
      row.dataset.uid = inst.uid;
      body.append(row);
    }
    body.append(h('div', { class: 'irow add', onclick: () => { this.view = 'library'; this.render(); } }, h('span', { html: ICON.plus }), 'Add indicator'));
    this.el.append(body);
  }

  renderLibrary() {
    const input = h('input', { type: 'search', placeholder: 'Search', value: this.query, 'aria-label': 'Search indicators' });
    input.addEventListener('input', () => { this.query = input.value; this.renderList(listEl); });
    const chips = h('div', { class: 'chips' }, [{ id: 'all', label: 'All' }, ...CATEGORIES].map((c) =>
      h('button', { class: `chip ${this.cat === c.id ? 'on' : ''}`, onclick: () => { this.cat = c.id; this.render(); } }, c.label)));
    const listEl = h('div', { class: 'fp-body' });
    this.el.append(h('div', { class: 'lib-search', html: ICON.search }, input), chips, listEl);
    this.renderList(listEl);
    setTimeout(() => input.focus(), 0);
  }

  renderList(listEl) {
    listEl.replaceChildren();
    const q = this.query.trim().toLowerCase();
    const counts = {};
    for (const i of this.cb.getActive()) counts[i.id] = (counts[i.id] || 0) + 1;
    for (const cat of CATEGORIES) {
      if (this.cat !== 'all' && this.cat !== cat.id) continue;
      const defs = INDICATORS.filter((d) => d.category === cat.id && (!q || `${d.name} ${d.short} ${d.id}`.toLowerCase().includes(q)));
      if (cat.id === 'custom' && !defs.length && this.cat === 'custom') listEl.append(h('div', { class: 'fp-empty' }, 'Custom indicators register with registerIndicator() in js/indicators/registry.js.'));
      if (!defs.length) continue;
      listEl.append(h('div', { class: 'cat-h' }, cat.label));
      for (const d of defs) {
        listEl.append(h('div', { class: 'irow', onclick: () => { this.cb.onAdd(d.id); this.renderList(listEl); } },
          h('span', { class: 'nm' }, d.name, ' ', h('span', { class: 'pm' }, `(${d.short})`)),
          d.live ? h('span', { class: 'tag', title: 'Polymarket has no order-book history: values start when the chart opens' }, 'live') : null,
          (d.requires || []).some((r) => r === 'volume' || r === 'trades') ? h('span', { class: 'tag', title: 'Needs real trades' }, 'trades') : null,
          counts[d.id] ? h('span', { class: 'count' }, `✓ ${counts[d.id]}`) : null));
      }
    }
    if (!listEl.childElementCount) listEl.append(h('div', { class: 'fp-empty' }, 'Nothing matches.'));
  }
}

// ---------------- the settings window ----------------
export class SettingsDialog {
  constructor(back, box, cb) { this.back = back; this.box = box; this.cb = cb; this.tab = 'inputs'; back.addEventListener('pointerdown', (e) => { if (e.target === back) this.cancel(); }); }

  open(inst) {
    this.inst = inst; this.snap = JSON.parse(JSON.stringify({ params: inst.params, styles: inst.styles }));
    this.tab = inst.def.inputs.length ? 'inputs' : 'style';
    this.back.hidden = false; this.render();
    document.addEventListener('keydown', this.onKey = (e) => { if (e.key === 'Escape') this.cancel(); if (e.key === 'Enter' && e.target.tagName !== 'SELECT') this.ok(); });
  }
  closeDlg() { this.back.hidden = true; document.removeEventListener('keydown', this.onKey); this.inst = null; }
  cancel() { if (!this.inst) return; Object.assign(this.inst, JSON.parse(JSON.stringify(this.snap))); this.cb.onChange(this.inst, true); this.closeDlg(); }
  ok() { if (!this.inst) return; this.cb.onCommit(this.inst); this.closeDlg(); }

  render() {
    const inst = this.inst, d = inst.def;
    const head = h('div', { class: 'fp-head' }, h('span', {}, `${d.name} (${d.short})`), h('span', { class: 'grow' }), ibtn('close', 'Close', () => this.cancel(), 'always'));
    const tabs = h('div', { class: 'tabs' }, ...(d.inputs.length ? ['inputs', 'style'] : ['style']).map((t) =>
      h('button', { class: this.tab === t ? 'on' : '', onclick: () => { this.tab = t; this.render(); } }, t === 'inputs' ? 'Inputs' : 'Style')));
    const body = h('div', { class: 'm-body' });
    if (this.tab === 'inputs') this.inputs(body); else this.styleTab(body);
    const foot = h('div', { class: 'm-foot' },
      h('button', { class: 'btn', onclick: () => { inst.params = defaultParams(d); inst.styles = defaultStyles(d); this.cb.onChange(inst, true); this.render(); } }, 'Defaults'),
      h('span', { class: 'grow' }), h('button', { class: 'btn', onclick: () => this.cancel() }, 'Cancel'), h('button', { class: 'btn primary', onclick: () => this.ok() }, 'Ok'));
    this.box.replaceChildren(head, tabs, body, foot);
    makeDraggable(this.box, head);
  }

  inputs(body) {
    const inst = this.inst;
    for (const i of inst.def.inputs) {
      let ctl;
      if (i.type === 'source' || i.type === 'select') {
        ctl = h('select', {}, ...i.options.map((o) => h('option', { value: o, selected: inst.params[i.key] === o }, o[0].toUpperCase() + o.slice(1))));
        ctl.addEventListener('change', () => { inst.params[i.key] = ctl.value; this.cb.onChange(inst, true); });
      } else {
        ctl = h('input', { type: 'number', value: inst.params[i.key], min: i.min, max: i.max, step: i.step || (i.type === 'int' ? 1 : 'any') });
        ctl.addEventListener('change', () => {
          let v = i.type === 'int' ? Math.round(+ctl.value) : +ctl.value;
          if (!Number.isFinite(v)) v = i.default;
          if (i.min !== undefined) v = Math.max(i.min, v);
          if (i.max !== undefined) v = Math.min(i.max, v);
          ctl.value = v; inst.params[i.key] = v; this.cb.onChange(inst, true);
        });
      }
      body.append(h('label', { class: 'frow' }, h('span', {}, i.label), ctl));
    }
    const need = inst.def.warmup(inst.params);
    body.append(h('div', { class: 'm-note' }, `First value after ${need} bar${need === 1 ? '' : 's'} of this timeframe.`));
  }

  styleTab(body) {
    const inst = this.inst;
    const styleRow = (key, title, isHist) => {
      const st = inst.styles[key];
      const vis = h('input', { type: 'checkbox', checked: st.visible });
      vis.addEventListener('change', () => { st.visible = vis.checked; this.cb.onChange(inst, false); });
      const color = h('input', { type: 'color', value: toHex(st.color), title: 'Color' });
      color.addEventListener('input', () => { st.color = withAlpha(color.value, st.color); this.cb.onChange(inst, false); });
      const row = h('div', { class: 'srow' }, vis, h('span', { class: 'lbl' }, title), color);
      if (isHist && st.colorDown) {
        const cd = h('input', { type: 'color', value: toHex(st.colorDown), title: 'Color when falling / negative' });
        cd.addEventListener('input', () => { st.colorDown = withAlpha(cd.value, st.colorDown); this.cb.onChange(inst, false); });
        row.append(cd);
      }
      if (!isHist) {
        const w = h('select', { title: 'Line width' }, ...[1, 2, 3, 4].map((n) => h('option', { value: n, selected: st.width === n }, `${n}px`)));
        w.addEventListener('change', () => { st.width = +w.value; this.cb.onChange(inst, false); });
        const s = h('select', { title: 'Line style' }, ...['solid', 'dashed', 'dotted'].map((n) => h('option', { value: n, selected: st.style === n }, n)));
        s.addEventListener('change', () => { st.style = s.value; this.cb.onChange(inst, false); });
        row.append(w, s);
      }
      body.append(row);
    };
    for (const p of inst.def.plots) if (!p.when || p.when(inst.params)) styleRow(p.key, p.title, p.type === 'histogram');
    for (const lv of inst.def.levels || []) styleRow('level:' + lv.key, `${lv.title} level`, false);
  }
}
function toHex(c) {
  if (/^#[0-9a-f]{6}$/i.test(c)) return c;
  const m = String(c).match(/rgba?\((\d+),\s*(\d+),\s*(\d+)/);
  return m ? '#' + [m[1], m[2], m[3]].map((x) => (+x).toString(16).padStart(2, '0')).join('') : '#888888';
}
function withAlpha(hex, prev) {
  const m = String(prev).match(/rgba\([^)]*,\s*([\d.]+)\)/);
  if (!m) return hex;
  const n = parseInt(hex.slice(1), 16);
  return `rgba(${n >> 16},${(n >> 8) & 255},${n & 255},${m[1]})`;
}

// ---------------- on-chart legends ----------------
export class Legends {
  constructor(el, view, cb) { this.el = el; this.view = view; this.cb = cb; this.rows = new Map(); this.geom = ''; }

  // Rebuild the legend blocks (after indicators or panes change).
  build(insts, mainInfo) {
    this.el.replaceChildren(); this.rows.clear(); this.blocks = new Map(); this.insts = insts; this.mainInfo = mainInfo;
    const block = (pane) => { if (!this.blocks.has(pane)) { const b = h('div', { class: 'legend' }); this.blocks.set(pane, b); this.el.append(b); } return this.blocks.get(pane); };
    const main = block(0);
    this.mainRow = h('div', { class: 'lrow' }, h('span', { class: 'name main' }, mainInfo.title), h('span', { class: 'vals' }));
    main.append(this.mainRow);
    for (const inst of insts) {
      const pane = inst.def.placement === 'pane' ? this.view.paneOf(inst.uid) : 0;
      const vals = h('span', { class: 'vals' }), msg = h('span', {});
      const icons = h('span', { class: 'icons' },
        ibtn(inst.visible ? 'eye' : 'eyeOff', inst.visible ? 'Hide' : 'Show', () => this.cb.onToggle(inst.uid)),
        ibtn('gear', 'Settings', () => this.cb.onSettings(inst.uid)),
        inst.def.placement === 'pane' ? ibtn(inst.collapsed ? 'down' : 'up', inst.collapsed ? 'Expand panel' : 'Collapse panel', () => this.cb.onCollapse(inst.uid)) : null,
        ibtn('close', 'Remove', () => this.cb.onRemove(inst.uid)));
      const row = h('div', { class: `lrow ${inst.visible ? '' : 'hidden-ind'}` }, h('span', { class: 'name', ondblclick: () => this.cb.onSettings(inst.uid) }, inst.label), vals, icons, msg);
      row.dataset.uid = inst.uid;
      block(pane).append(row);
      this.rows.set(inst.uid, { inst, vals, msg });
    }
    this.geom = ''; this.layout(); this.update(null);
  }

  // Keep each block at the top of its pane (panes move when one is resized or collapsed).
  layout() {
    if (!this.blocks) return;
    const rects = this.view.paneRects(), key = rects.map((r) => `${r.top}:${r.height}`).join('|');
    if (key === this.geom) return;
    this.geom = key;
    for (const [pane, b] of this.blocks) { const r = rects.find((x) => x.index === pane); b.style.top = `${(r ? r.top : 0) + 4}px`; b.hidden = !r; }
  }

  update(idx) {
    const bars = this.view.bars;
    if (!this.mainRow) return;
    const i = idx === null || idx === undefined || idx < 0 || idx >= bars.length ? bars.length - 1 : Math.round(idx);
    const b = bars[i];
    const mv = this.mainRow.querySelector('.vals');
    mv.replaceChildren();
    if (b) {
      const prev = bars[i - 1], ch = prev ? b.close - prev.close : 0;
      const col = ch >= 0 ? 'var(--up)' : 'var(--down)';
      const kv = (k, v) => h('span', {}, h('span', { class: 'muted' }, k + ' '), h('span', { style: `color:${col}` }, v));
      if (this.view.isTick) mv.append(kv('', fmtCents(b.close)), kv('size', formatValue(b.volume, 'volume')), b.side ? kv('', b.side) : null);
      else mv.append(kv('O', fmtCents(b.open)), kv('H', fmtCents(b.high)), kv('L', fmtCents(b.low)), kv('C', fmtCents(b.close)),
        h('span', { style: `color:${col}` }, `${ch >= 0 ? '+' : ''}${(ch * 100).toFixed(2)}¢`), b.n ? h('span', { class: 'muted', title: 'Price samples (or trades) in this bar' }, `n ${b.n}`) : null);
    }
    for (const { inst, vals, msg } of this.rows.values()) {
      vals.replaceChildren(); msg.replaceChildren();
      if (!inst.status.ok) { msg.append(h('span', { class: 'warn', title: inst.status.message }, '⚠ ' + inst.status.message)); continue; }
      if (inst.visible && !inst.collapsed) for (const p of inst.def.plots) {
        if (!inst.styles[p.key].visible || !inst.out[p.key] || (p.when && !p.when(inst.params))) continue;
        const v = inst.valueAt(p.key, i);
        let color = inst.styles[p.key].color;
        if (p.type === 'histogram' && v !== null && v < 0 && inst.styles[p.key].colorDown) color = inst.styles[p.key].colorDown;
        vals.append(h('span', { style: `color:${color}` }, formatValue(v, inst.def.format)));
      }
      const note = inst.def.live ? 'Live only: Polymarket keeps no order-book history; values start when this chart opened.' : inst.status.message;
      if (note) msg.append(h('span', { class: 'note', title: note }, note));
    }
  }
}

// ---------------- toasts ----------------
export function toast(text, kind = 'hit', ms = 7000) {
  const t = h('div', { class: `toast ${kind}` }, text);
  document.getElementById('toasts').append(t);
  setTimeout(() => t.remove(), ms);
}
