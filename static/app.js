// MAMS Prediction Market — front-end helpers (no dependencies).

const SVG_NS = 'http://www.w3.org/2000/svg';
const reducedMotion = () => window.matchMedia('(prefers-reduced-motion: reduce)').matches;
// Timestamps from the server are school-time wall-clock strings ("2025-03-04 15:30:00"). Parsing them as UTC and
// formatting with timeZone "UTC" keeps that wall clock exactly, whatever the viewer's own time zone is.
const parseTime = s => Date.parse(s.replace(' ', 'T') + 'Z');
function wallNow(tz) {
  const p = Object.fromEntries(new Intl.DateTimeFormat('en-US', {
    timeZone: tz, hourCycle: 'h23', year: 'numeric', month: 'numeric', day: 'numeric',
    hour: 'numeric', minute: 'numeric', second: 'numeric' }).formatToParts(new Date()).map(x => [x.type, x.value]));
  return Date.UTC(+p.year, +p.month - 1, +p.day, +p.hour, +p.minute, +p.second);
}
const fmt = n => n.toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 });
const escapeHtml = s => String(s).replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));

function svg(tag, attrs, parent) {
  const el = document.createElementNS(SVG_NS, tag);
  for (const [k, v] of Object.entries(attrs)) el.setAttribute(k, v);
  if (parent) parent.appendChild(el);
  return el;
}

// Animate a number shown in `el` from `from` to `to`, formatting each frame with `format`.
function tween(el, from, to, ms, format) {
  if (el._tween) cancelAnimationFrame(el._tween);
  if (reducedMotion() || from === to || !isFinite(from)) { el.textContent = format(to); return; }
  const start = performance.now();
  const step = now => {
    const k = Math.min(1, Math.max(0, (now - start) / ms));  // a frame can be stamped just before `start`
    const e = 1 - Math.pow(1 - k, 3);
    el.textContent = format(from + (to - from) * e);
    if (k < 1) el._tween = requestAnimationFrame(step);
  };
  el._tween = requestAnimationFrame(step);
}

// Price-over-time chart: smoothed diagonal lines per outcome with dynamic Y-axis scaling and 1D / 1W / All range buttons.
// `lines` limits how many outcomes are drawn (a live Yes/No market only needs its Yes line).
// `colors` overrides the outcome palette (Yes/No markets use the Yes and No colours).
// `lineMode` ({unit}) renders raw line values (1 decimal) instead of 0-100% probabilities.
function drawChart(el, history, allLabels, endTime, lines, tz, colors, lineMode) {
  if (!el || !history.length) return;
  if (el._chartUpdate) { el._chartUpdate(history); return; }  // already drawn: just redraw with the new history
  const labels = allLabels.slice(0, lines || allLabels.length);
  const color = i => (colors && colors[i]) || `var(--c${i})`;
  const fmtLineVal = v => {
    const pre = (lineMode && lineMode.prefix) || '';
    if (lineMode && lineMode.money) {
      const n = Math.abs(v) >= 1000 ? `${(v / 1000).toFixed(1).replace(/\.0$/, '')}k` : Math.round(v).toLocaleString();
      return pre + n;
    }
    const num = (Math.round(v * 10) / 10).toFixed(1).replace(/\.0$/, '');
    const u = (lineMode && lineMode.unit) || '';
    return pre + (u ? (num + (/^[A-Za-z0-9]/.test(u) ? ' ' + u : u)) : num);
  };
  const L = lineMode ? (lineMode.money ? 58 : 50) : 38, R = 10, T = 12, B = 26;
  let W = 640, H = 230;  // set from the element's width on each render so text stays 11px on phones
  let all, end;
  const load = h => {
    all = h.map(x => ({ t: parseTime(x.t), p: x.p }));
    end = endTime ? parseTime(endTime) : wallNow(tz || 'America/New_York');
    all.push({ t: Math.max(end, all[all.length - 1].t), p: all[all.length - 1].p });
  };
  load(history);
  const stepPriceAt = (pts, t) => {
    let cur = pts[0];
    for (const pt of pts) { if (pt.t <= t) cur = pt; else break; }
    return cur.p;
  };
  // Time-weighted average over [a, b] on a step-function price series, smoothing rapid bursts into gradual diagonals.
  const bucketSeries = (pts, t0, t1, bins) => {
    if (pts.length <= 2 || t1 <= t0) return pts;
    const dt = (t1 - t0) / bins;
    const out = [{ t: t0, p: pts[0].p.slice() }];
    let idx = 0;
    for (let k = 1; k < bins; k++) {
      const a = t0 + (k - 1) * dt;
      const b = t0 + k * dt;
      while (idx + 1 < pts.length && pts[idx + 1].t <= a) idx++;
      const acc = new Array(labels.length).fill(0);
      let curT = a;
      let j = idx;
      while (j + 1 < pts.length && pts[j + 1].t < b) {
        const seg = pts[j + 1].t - curT;
        for (let i = 0; i < labels.length; i++) acc[i] += pts[j].p[i] * seg;
        curT = pts[j + 1].t;
        j++;
      }
      const rem = b - curT;
      for (let i = 0; i < labels.length; i++) acc[i] = (acc[i] + pts[j].p[i] * rem) / dt;
      out.push({ t: b, p: acc });
    }
    out.push({ t: t1, p: pts[pts.length - 1].p.slice() });
    return out;
  };
  // Linear interpolation along the rendered diagonal series so hover dots track the drawn line exactly.
  const interpPriceAt = (series, t) => {
    if (t <= series[0].t) return series[0].p;
    const last = series[series.length - 1];
    if (t >= last.t) return last.p;
    let lo = 0, hi = series.length - 1;
    while (lo + 1 < hi) {
      const mid = (lo + hi) >> 1;
      if (series[mid].t <= t) lo = mid; else hi = mid;
    }
    const a = series[lo], b = series[hi];
    const f = b.t > a.t ? (t - a.t) / (b.t - a.t) : 0;
    return a.p.map((v, i) => v + (b.p[i] - v) * f);
  };
  const computeYAxis = series => {
    if (lineMode) {
      let lo = Infinity, hi = -Infinity;
      for (const pt of series) {
        const v = pt.p[0];
        if (v < lo) lo = v;
        if (v > hi) hi = v;
      }
      const spanV = hi - lo;
      const pad = spanV < 0.4 ? 1.0 : spanV * 0.2;
      const yMin = Math.floor((lo - pad) * 10) / 10;
      const yMax = Math.ceil((hi + pad) * 10) / 10;
      const ticks = [];
      for (let k = 0; k <= 4; k++) {
        ticks.push(Math.round((yMin + (yMax - yMin) * k / 4) * 10) / 10);
      }
      return { yMin, yMax, ticks };
    }
    let maxP = 0;
    for (const pt of series) {
      for (let i = 0; i < labels.length; i++) {
        if (pt.p[i] > maxP) maxP = pt.p[i];
      }
    }
    const rawMax = Math.min(1, Math.max(0.1, maxP * 1.2));
    if (rawMax >= 0.85) return { yMin: 0, yMax: 1, ticks: [0, 0.25, 0.5, 0.75, 1] };
    const step = rawMax <= 0.20 ? 0.05 : rawMax <= 0.50 ? 0.10 : 0.20;
    const yMax = Math.min(1, Math.ceil(rawMax / step - 1e-9) * step);
    const ticks = [];
    for (let v = 0; v <= yMax + 1e-9; v += step) ticks.push(Math.min(1, Math.round(v * 100) / 100));
    return { yMin: 0, yMax, ticks };
  };
  const span = all[all.length - 1].t - all[0].t;
  const buttons = [...(el.parentElement.querySelectorAll('[data-range]') || [])];
  // a range at least as long as the whole history would look just like "All"
  buttons.forEach(b => { const r = +b.dataset.range; if (r && r >= span) b.hidden = true; });
  if (buttons.filter(b => !b.hidden).length < 2 && buttons[0]) buttons[0].parentElement.hidden = true;
  let firstDraw = true;

  let current = 0;
  function render(range) {
    current = range;
    W = Math.max(300, Math.round(el.clientWidth || 640));
    H = W < 500 ? 200 : 240;
    el.replaceChildren();
    let pts = all;
    if (range && end - range > all[0].t) {
      const start = end - range;
      pts = [{ t: start, p: stepPriceAt(all, start) }, ...all.filter(x => x.t > start)];
    }
    const t0 = pts[0].t, t1 = Math.max(pts[pts.length - 1].t, t0 + 1);
    const bins = Math.min(48, Math.max(16, Math.round((W - L - R) / 14)));
    const series = bucketSeries(pts, t0, t1, bins);
    const { yMin, yMax, ticks } = computeYAxis(series);
    const x = t => L + (t - t0) / (t1 - t0) * (W - L - R);
    const ySpan = Math.max(1e-9, yMax - yMin);
    const y = p => T + (1 - (Math.min(yMax, Math.max(yMin, p)) - yMin) / ySpan) * (H - T - B);

    const root = svg('svg', { viewBox: `0 0 ${W} ${H}`, role: 'img', 'aria-label': lineMode ? 'Line history chart' : 'Price history chart' });
    for (const g of ticks) {
      svg('line', { x1: L, x2: W - R, y1: y(g), y2: y(g), class: 'gridline' }, root);
      svg('text', { x: L - 8, y: y(g) + 4, class: 'axis', 'text-anchor': 'end' }, root).textContent = lineMode ? fmtLineVal(g) : `${Math.round(g * 100)}%`;
    }
    // Time axis: clock times when the chart spans under a day, dates otherwise; the last tick says "now" while live.
    const shortSpan = t1 - t0 < 86400000;
    const tickFmt = new Intl.DateTimeFormat('en-US', shortSpan
      ? { hour: 'numeric', minute: '2-digit', timeZone: 'UTC' } : { month: 'short', day: 'numeric', timeZone: 'UTC' });
    const TICKS = 4;
    let prevLabel = null;
    for (let i = 0; i < TICKS; i++) {
      const t = t0 + (t1 - t0) * i / (TICKS - 1);
      const last = i === TICKS - 1;
      const label = last && !endTime ? 'now' : tickFmt.format(t);
      if (!last && label === prevLabel) continue;  // a short span would repeat the same label
      if (last && label === prevLabel) { root.lastChild.remove(); }  // keep the end label, drop the duplicate before it
      prevLabel = label;
      svg('text', { x: x(t), y: H - 6, class: 'axis', 'text-anchor': i === 0 ? 'start' : last ? 'end' : 'middle' }, root).textContent = label;
    }

    const animate = firstDraw && !reducedMotion();
    const last = series[series.length - 1];
    labels.forEach((_, i) => {
      let d = '';
      series.forEach((pt, k) => {
        const px = x(pt.t).toFixed(1), py = y(pt.p[i]).toFixed(1);
        d += k === 0 ? `M${px},${py}` : `L${px},${py}`;
      });
      if (labels.length === 1) {  // a single line gets a soft gradient under it
        const id = `cg${Math.random().toString(36).slice(2, 8)}`;
        const defs = svg('defs', {}, root);
        const grad = svg('linearGradient', { id, x1: 0, x2: 0, y1: 0, y2: 1 }, defs);
        svg('stop', { offset: '0%', style: `stop-color: ${color(i)}; stop-opacity: .22` }, grad);
        svg('stop', { offset: '100%', style: `stop-color: ${color(i)}; stop-opacity: 0` }, grad);
        svg('path', { d: `${d}L${x(last.t).toFixed(1)},${y(yMin).toFixed(1)}L${x(series[0].t).toFixed(1)},${y(yMin).toFixed(1)}Z`, fill: `url(#${id})`, class: animate ? 'area' : '' }, root);
      }
      svg('path', { d, class: `line${animate ? ' draw' : ''}`, pathLength: 1, style: `stroke: ${color(i)}` }, root);
      if (!endTime) svg('circle', { cx: x(last.t), cy: y(last.p[i]), r: 4, class: 'end-pulse', style: `fill: ${color(i)}` }, root);
      svg('circle', { cx: x(last.t), cy: y(last.p[i]), r: 4, class: 'end-dot', style: `fill: ${color(i)}` }, root);
    });
    firstDraw = false;
    el.appendChild(root);

    // Hover/touch readout: a guide line, a dot on each line, and each outcome's price at that moment.
    const guide = svg('line', { y1: T, y2: H - B, class: 'guide', visibility: 'hidden' }, root);
    const dots = labels.map((_, i) => svg('circle', { r: 4.5, class: 'hover-dot', visibility: 'hidden', style: `fill: ${color(i)}` }, root));
    const tip = document.createElement('div');
    tip.className = 'chart-tip';
    tip.hidden = true;
    el.appendChild(tip);
    const hide = () => { guide.setAttribute('visibility', 'hidden'); dots.forEach(d => d.setAttribute('visibility', 'hidden')); tip.hidden = true; };
    root.addEventListener('pointermove', e => {
      const box = root.getBoundingClientRect();
      const vx = (e.clientX - box.left) / box.width * W;
      if (vx < L || vx > W - R) return hide();
      const t = t0 + (vx - L) / (W - L - R) * (t1 - t0);
      const p = interpPriceAt(series, t);
      guide.setAttribute('x1', vx); guide.setAttribute('x2', vx); guide.setAttribute('visibility', 'visible');
      dots.forEach((d, i) => { d.setAttribute('cx', vx); d.setAttribute('cy', y(p[i])); d.setAttribute('visibility', 'visible'); });
      tip.hidden = false;
      tip.innerHTML = `<div class="muted small">${new Date(t).toLocaleString('en-US', { month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit', timeZone: 'UTC' })}</div>` +
        labels.map((name, i) => `<div><i style="background: ${color(i)}"></i>${escapeHtml(name)} <b>${lineMode ? escapeHtml(fmtLineVal(p[i])) : `${(p[i] * 100).toFixed(1)}%`}</b></div>`).join('');
      const left = vx / W * box.width;
      const flip = left + 16 + tip.offsetWidth > box.width;
      tip.style.left = `${Math.max(0, flip ? left - 16 - tip.offsetWidth : left + 16)}px`;
    });
    root.addEventListener('pointerleave', hide);
  }

  buttons.forEach(b => b.addEventListener('click', () => {
    buttons.forEach(o => o.classList.toggle('active', o === b));
    render(+b.dataset.range);
  }));
  render(0);
  el._chartUpdate = h => { load(h); render(current); };
  let lastW = el.clientWidth, resizeTimer;
  window.addEventListener('resize', () => {
    clearTimeout(resizeTimer);
    resizeTimer = setTimeout(() => { if (Math.abs(el.clientWidth - lastW) > 8) { lastW = el.clientWidth; render(current); } }, 150);
  });
}

// Buy/sell panel with a live quote from /api/quote.
function setupTradeForm(form) {
  if (!form) return;
  const actionInput = form.querySelector('input[name=action]');
  const sideInput = form.querySelector('input[name=side]');
  const orderTypeInput = form.querySelector('input[name=order_type]');
  const limitField = form.querySelector('#limit-pct-field');
  const limitInput = form.querySelector('#limit-pct');
  const targetLineInput = form.querySelector('#target-line');
  const worstLine = form.querySelector('#worst-line');
  const mlSellPanel = form.querySelector('#ml-sell-panel');
  const mlSellBet = form.querySelector('#ml-sell-bet');
  const orderTypeRow = form.querySelector('.order-type-row');
  const outcomePick = form.querySelector('.outcome-pick');
  const valueField = form.querySelector('#value-field');
  const isMovingLine = form.dataset.movingLine === '1';
  const curLine = () => parseFloat(form.dataset.currentLine);  // exact line; live updates change it
  const lineUnit = form.dataset.lineUnit || '';
  const fmtLine = v => {
    const n = (Math.round(v * 10) / 10).toFixed(1).replace(/\.0$/, '');
    return lineUnit ? (n + (/^[A-Za-z0-9]/.test(lineUnit) ? ' ' + lineUnit : lineUnit)) : n;
  };
  const limitHint = form.querySelector('#limit-hint');
  const valueInput = form.querySelector('#value');
  const valueLabel = form.querySelector('#value-label');
  const prefix = form.querySelector('#value-prefix');
  const preview = form.querySelector('#preview');
  const submit = form.querySelector('#submit-btn');
  const maxBtn = form.querySelector('#max-btn');
  const quick = form.querySelector('#quick');
  const balance = parseFloat(maxBtn.dataset.balance);
  const entryFee = parseFloat(form.dataset.entryFee) || 0;  // charged on your first bet in this market
  const lateT = parseFloat(form.dataset.lateT) || 0;        // late-trading multiplier T (0 = no fee)
  const snipeRate = parseFloat(form.dataset.snipeRate) || 0; // buys pay at least this x T x shares x P^2
  // always shown in the summary: Ⓜ0.00 until the last 2 hours before betting closes
  const lateRow = (r, late, sign = '') => late
    ? row(`Late fee (×${r.late_multiplier}${r.late_fee_to ? `, to ${escapeHtml(r.late_fee_to)}` : ''})`, `${sign}${money(late)}`, 'down')
    : row('Late fee', money(0));
  const minOut = form.querySelector('#min-out');
  let timer = null, ctrl = null, quoted = null;  // quoted = { key } of the quote the preview shows
  const shown = {};  // headline numbers currently on screen, so the next quote can count from them

  const selected = () => form.querySelector('input[name=outcome_id]:checked');
  const outcomeName = () => selected().dataset.label;
  const side = () => (sideInput && sideInput.value) || 'for';
  const isAgainst = () => side() === 'against';
  const displayName = () => isAgainst() ? `Against ${outcomeName()}` : outcomeName();
  const oppDisplayName = () => isAgainst() ? outcomeName() : `Against ${outcomeName()}`;
  const rawPrice = () => parseFloat(selected().dataset.price) || 0;
  const currentPrice = () => isAgainst() ? Math.max(0, 1 - rawPrice()) : rawPrice();
  const held = () => parseFloat(isAgainst() ? selected().dataset.heldAgainst : selected().dataset.held) || 0;
  const paid = () => parseFloat(isAgainst() ? selected().dataset.paidAgainst : selected().dataset.paid) || 0;
  const oppHeld = () => parseFloat(isAgainst() ? selected().dataset.held : selected().dataset.heldAgainst) || 0;
  const row = (label, value, cls = '') => `<div class="${cls}"><span>${label}</span><b>${value}</b></div>`;
  // a headline figure that counts up from the previous quote's value
  const big = (key, n, sub = '') => `<span class="win-val"><b data-tween="${key}" data-v="${n}">${money(n)}</b>${sub}</span>`;
  const money = n => `Ⓜ${fmt(n)}`;
  const signed = n => `${n >= 0 ? '+' : '−'}${money(Math.abs(n))}`;
  const isBuy = () => actionInput.value === 'buy';
  const isLimit = () => orderTypeInput && orderTypeInput.value === 'limit';
  const defaultButton = () => isLimit()
    ? `Place limit ${isBuy() ? 'buy' : 'sell'} for “${displayName()}”`
    : `${isBuy() ? (isAgainst() ? 'Bet against' : 'Buy') : 'Sell'} “${isBuy() && isAgainst() ? outcomeName() : displayName()}”`;

  function updateOptionPrices() {
    if (form.querySelector('.outcome-pick.binary')) return;
    form.querySelectorAll('input[name=outcome_id]').forEach(r => {
      const p = parseFloat(r.dataset.price) || 0;
      const shownP = isAgainst() ? Math.max(0, 1 - p) : p;
      const b = r.parentElement.querySelector('[data-opt-price]');
      if (b) b.textContent = `Ⓜ${shownP.toFixed(2)}`;
    });
  }

  // Moving lines: bets lock the current line, so the Over/Under buttons show it (and follow live updates).
  function updateLockLabels() {
    if (!isMovingLine) return;
    const text = fmtLine(curLine());
    form.querySelectorAll('input[name=outcome_id]').forEach(radio => {
      const opt = radio.parentElement.querySelector('[data-opt-price]');
      if (opt) opt.textContent = text;
    });
    document.querySelectorAll('[data-ml-lock]').forEach(el => { el.textContent = text; });
  }

  function updateLimitHint() {
    if (!limitHint || !isLimit()) return;
    if (isMovingLine && targetLineInput) {
      const isOver = selected() === form.querySelectorAll('input[name=outcome_id]')[0];
      const tl = parseFloat(targetLineInput.value);
      const tTxt = Number.isFinite(tl) ? fmtLine(tl) : 'your target line';
      limitHint.textContent = isOver
        ? `Activates when the line is at or below ${tTxt} (now ${fmtLine(curLine())}).`
        : `Activates when the line is at or above ${tTxt} (now ${fmtLine(curLine())}).`;
      return;
    }
    const curPct = Math.round(currentPrice() * 100);
    const pct = parseFloat(limitInput.value);
    const targetTxt = (pct >= 1 && pct <= 99) ? `${pct}%` : 'your target %';
    limitHint.textContent = isBuy()
      ? `Activates when “${displayName()}” is at or below ${targetTxt} (now ${curPct}%).`
      : `Activates when “${displayName()}” is at or above ${targetTxt} (now ${curPct}%).`;
  }

  function renderLimitPreview() {
    clearTimeout(timer);
    if (ctrl) ctrl.abort();
    minOut.value = '';
    if (worstLine) worstLine.value = '';
    preview.classList.remove('stale');
    quoted = null; clearShown();
    updateLimitHint();
    const v = parseFloat(valueInput.value);
    if (isMovingLine && targetLineInput) {
      const tl = parseFloat(targetLineInput.value);
      if (!Number.isFinite(tl)) {
        setPreview('<span class="muted">Enter a target line (1 decimal max).</span>', false);
        return;
      }
      if (!(v > 0)) {
        setPreview('<span class="muted">Enter an amount to spend.</span>', false);
        return;
      }
      if (v < 1) {
        setPreview('<span class="down">Minimum bet is Ⓜ1.</span>', false);
        return;
      }
      const isOver = selected() === form.querySelectorAll('input[name=outcome_id]')[0];
      const tlRounded = Math.round(tl * 10) / 10;
      const immediate = isOver ? curLine() <= tlRounded + 1e-9 : curLine() >= tlRounded - 1e-9;
      const sideTitle = isOver ? 'Over' : 'Under';
      const cond = isOver ? '≤' : '≥';
      const warn = v + entryFee > balance
        ? `<div class="down"><span>Balance note</span><b>Current balance (${money(balance)}) is lower; will only fill what you can afford.</b></div>`
        : '';
      setPreview(
        row('Order type', immediate ? 'Limit bet (fills now up to target line)' : 'Limit bet (open until triggered)') +
        row('Trigger line', `${cond} ${escapeHtml(fmtLine(tlRounded))} (now ${escapeHtml(fmtLine(curLine()))})`) +
        row('Stake (50/50)', money(v)) +
        row('Pays if right', money(v * 2), 'up') +
        (entryFee ? row('Entry fee (on first fill)', money(entryFee)) : '') +
        row('Spendable balance', 'Unchanged until triggered') +
        warn,
        true, `Limit ${sideTitle} ${cond} ${fmtLine(tlRounded)}`
      );
      return;
    }
    const pct = parseFloat(limitInput.value);
    if (!(pct >= 1 && pct <= 99)) {
      setPreview('<span class="muted">Enter a target probability between 1% and 99%.</span>', false);
      return;
    }
    if (!(v > 0)) {
      setPreview(`<span class="muted">${isBuy() ? 'Enter an amount to spend.' : 'Enter shares to sell.'}</span>`, false);
      return;
    }
    if (isBuy() && v < 1) {
      setPreview('<span class="down">Minimum bet is Ⓜ1.</span>', false);
      return;
    }
    const pTarget = pct / 100;
    const curP = currentPrice();
    const immediate = isBuy() ? curP <= pTarget + 1e-9 : curP >= pTarget - 1e-9;
    const name = displayName();
    const pctStr = `${Math.round(pct * 10) / 10}%`;
    if (isBuy()) {
      const minShares = v / pTarget;
      const unwindNote = oppHeld() > 0
        ? row('Unwinds first', `Sells your “${escapeHtml(oppDisplayName())}” shares before buying “${escapeHtml(name)}”`)
        : '';
      const warn = v + entryFee > balance && oppHeld() <= 0
        ? `<div class="down"><span>Balance note</span><b>Current balance (${money(balance)}) is lower; will only fill what you can afford.</b></div>`
        : '';
      setPreview(
        row('Order type', immediate ? 'Limit buy (fills now up to limit)' : 'Limit buy (open until triggered)') +
        row('Trigger price', `≤ ${pctStr} (now ${Math.round(curP * 100)}%)`) +
        row('Max spend', money(v)) +
        unwindNote +
        (entryFee ? row('Entry fee (on first fill)', money(entryFee)) : '') +
        row('Min shares at limit', `${fmt(minShares)} shares`) +
        row('Spendable balance', 'Unchanged until triggered') +
        warn,
        true, `Limit buy “${name}” ≤ ${pctStr}`
      );
    } else {
      const minProceeds = v * pTarget;
      const warn = v > held()
        ? `<div class="down"><span>Holdings note</span><b>You own ${fmt(held())} shares; will only sell shares you hold when triggered.</b></div>`
        : '';
      setPreview(
        row('Order type', immediate ? 'Limit sell (fills now up to limit)' : 'Limit sell (open until triggered)') +
        row('Trigger price', `≥ ${pctStr} (now ${Math.round(curP * 100)}%)`) +
        row('Shares to sell', `${fmt(v)} shares`) +
        row('Min proceeds at limit', money(minProceeds)) +
        warn,
        true, `Limit sell “${name}” ≥ ${pctStr}`
      );
    }
  }

  function renderMovingLineSellPreview() {
    clearTimeout(timer);
    if (ctrl) ctrl.abort();
    minOut.value = '';
    if (worstLine) worstLine.value = '';
    preview.classList.remove('stale');
    quoted = null; clearShown();
    if (!mlSellBet || !mlSellBet.options.length) {
      setPreview('<span class="muted">You don\'t have any open bets in this market to sell.</span>', false, 'No open bets');
      return;
    }
    const opt = mlSellBet.options[mlSellBet.selectedIndex];
    const minNet = form.querySelector('#ml-min-net');
    if (minNet) minNet.value = opt.dataset.net || '';  // the server refuses if the bet would now pay less
    const sideTitle = opt.dataset.side || '';
    const lineText = opt.dataset.lineText || '';
    const stake = parseFloat(opt.dataset.stake) || 0;
    const gross = parseFloat(opt.dataset.gross) || 0;
    const late = parseFloat(opt.dataset.late) || 0;
    const net = parseFloat(opt.dataset.net) || 0;
    const newLine = opt.dataset.newLine || '';
    const pnl = net - stake;
    setPreview(
      `<div class="win"><span>You receive</span>${big('got', net, `<small class="${pnl >= 0 ? 'up' : 'down'}">${signed(pnl)} vs. stake</small>`)}</div>` +
      row('Bet', `${escapeHtml(sideTitle)} ${escapeHtml(lineText)}`) +
      row('Original stake', money(stake)) +
      row('Cash-out value', money(gross)) +
      (late ? row('Late fee', `−${money(late)}`, 'down') : row('Late fee', money(0))) +
      row('Profit / loss', signed(pnl), pnl >= 0 ? 'up' : 'down') +
      row('Line after cash-out', escapeHtml(newLine)) +
      row('Balance after', money(balance + net)),
      true, `Cash out for ${money(net)}`
    );
  }

  function refresh() {
    updateOptionPrices();
    const mlSelling = isMovingLine && !isBuy();
    if (mlSellPanel) mlSellPanel.hidden = !mlSelling;
    if (orderTypeRow) orderTypeRow.hidden = mlSelling;
    if (outcomePick) outcomePick.hidden = mlSelling;
    if (valueField) valueField.hidden = mlSelling;
    valueInput.required = !mlSelling;
    valueLabel.textContent = isBuy() ? 'Amount to spend' : `Shares to sell (you own ${fmt(held())})`;
    prefix.hidden = !isBuy();
    valueInput.placeholder = isBuy() ? '0' : '0 shares';
    quick.hidden = !isBuy();
    if (limitField) {
      limitField.hidden = mlSelling || !isLimit();
      if (limitInput) {
        limitInput.required = !mlSelling && isLimit();
        if (!mlSelling && isLimit() && !limitInput.value) {
          limitInput.value = Math.min(99, Math.max(1, Math.round(currentPrice() * 100)));
        }
      }
      if (targetLineInput) {
        targetLineInput.required = !mlSelling && isLimit();
        if (!mlSelling && isLimit() && !targetLineInput.value && Number.isFinite(curLine())) {
          targetLineInput.value = curLine();
        }
      }
    }
    submit.textContent = defaultButton();
    // the button takes the colour of what you're doing: buying For/Yes is green; buying No/Against or selling is crimson
    const buyingNo = isBuy() && (isAgainst() || (form.querySelector('.outcome-pick.binary') && selected() === form.querySelectorAll('input[name=outcome_id]')[1]));
    submit.classList.toggle('btn-buy', isBuy() && !buyingNo);
    submit.classList.toggle('btn-sell', !isBuy() || !!buyingNo);
    if (mlSelling) renderMovingLineSellPreview();
    else if (isLimit()) renderLimitPreview();
    else requestQuote();
  }

  function setPreview(html, canSubmit, buttonText) {
    preview.innerHTML = html;
    submit.disabled = !canSubmit;
    submit.textContent = buttonText || defaultButton();
    preview.querySelectorAll('[data-tween]').forEach(el => {
      const key = el.dataset.tween, to = parseFloat(el.dataset.v);
      if (key in shown && shown[key] !== to) {
        tween(el, shown[key], to, 320, money);
        el.classList.remove('flash-num'); void el.offsetWidth; el.classList.add('flash-num');
      }
      shown[key] = to;
    });
  }
  const clearShown = () => { for (const k in shown) delete shown[k]; };

  // A quote is only valid for the exact outcome|action|side|amount it was fetched for.
  const keyFor = v => `${selected().value}|${actionInput.value}|${side()}|${v}`;
  const floor6 = n => Math.floor(n * 1e6) / 1e6;
  const floor2 = n => Math.floor(n * 100) / 100;
  const round2 = n => Math.round(n * 100) / 100;
  // Biggest bet you can afford. The late fee per coin bet is the larger of 0.07 x T x (1 - P) and snipeRate x T x P.
  // Buying pushes P up from the current price, so the first part is largest at the current price and the second
  // is at most snipeRate x T (P < 1). Using both bounds leaves enough room for the fee.
  const maxBuy = () => {
    const p = currentPrice();
    const rate = Math.max(0.07 * lateT * (1 - p), snipeRate * lateT);
    return Math.max(0, floor2((balance - entryFee) / (1 + rate)));
  };

  function requestQuote() {
    updateLockLabels();
    if (isLimit()) { renderLimitPreview(); return; }
    clearTimeout(timer);
    if (ctrl) ctrl.abort();  // drop any quote still in flight
    minOut.value = '';
    preview.classList.remove('stale');
    const v = parseFloat(valueInput.value);
    if (!isBuy() && held() <= 0) {
      quoted = null; clearShown();
      setPreview(`<span class="muted">You don't own any “${escapeHtml(displayName())}” shares to sell.</span>`, false);
      return;
    }
    if (!(v > 0)) {
      quoted = null; clearShown();
      setPreview(`<span class="muted">${isBuy() ? 'Enter an amount to see your payout.' : 'Enter shares to see what you get back.'}</span>`, false);
      return;
    }
    const key = keyFor(v);
    // Same outcome, action and side, new amount: keep the old numbers on screen but dim them until the new quote lands.
    const sameKind = quoted && quoted.key.split('|').slice(0, 3).join('|') === key.split('|').slice(0, 3).join('|');
    if (!sameKind) { preview.innerHTML = '<span class="muted">Getting a quote…</span>'; quoted = null; clearShown(); }
    preview.classList.toggle('stale', !!sameKind);
    submit.disabled = true;
    timer = setTimeout(async () => {
      ctrl = new AbortController();
      const params = new URLSearchParams({ market: form.dataset.market, outcome: selected().value, action: actionInput.value, side: side(), value: v });
      try {
        const res = await (await fetch(`${form.dataset.quote}?${params}`, { signal: ctrl.signal })).json();
        if (isLimit() || keyFor(parseFloat(valueInput.value)) !== key) return;  // the input moved on while we waited
        preview.classList.remove('stale');
        if (!res.ok) { quoted = null; clearShown(); setPreview(`<span class="down">${escapeHtml(res.error || 'Can\'t quote that trade.')}</span>`, false); return; }
        quoted = { key };
        if (res.moving_line) {
          if (worstLine) worstLine.value = res.locked_line;
          const fee = res.entry_fee || 0, late = res.late_fee || 0;
          const total = res.coins + fee + late;
          const sideTitle = res.side === 'over' ? 'Over' : 'Under';
          setPreview(
            `<div class="win"><span>To win (50/50)</span>${big('win', res.shares, `<small class="up">${signed(res.shares - total)} profit</small>`)}</div>` +
            `<div class="total"><span>You pay</span>${big('total', total)}</div>` +
            row('Your locked line', `<b>${sideTitle} ${escapeHtml(res.locked_text)}</b>`) +
            row('Line after bet', escapeHtml(res.new_text)) +
            row('Bet stake', money(res.coins)) +
            (fee ? row(`Entry fee (first bet${res.creator ? `, to ${escapeHtml(res.creator)}` : ''})`, money(fee)) : '') +
            lateRow(res, late) +
            row('Exact tie (push)', `refunds ${money(res.coins)}`) +
            row('Balance after', money(balance - total)),
            true, `Bet ${money(total)} on ${sideTitle} ${res.locked_text}`
          );
          return;
        }
        const metricOut = isBuy() ? (res.buy ? res.buy.shares : (res.unwind ? res.unwind.coins : res.shares)) : res.coins;
        minOut.value = floor6(metricOut * 0.98);  // refuse if the price moves >2% against you
        const newPct = `${(res.new_price * 100).toFixed(1)}%`;
        const name = displayName();
        const oppName = oppDisplayName();
        if (isBuy()) {
          const fee = res.entry_fee || 0, late = res.late_fee || 0;
          if (res.unwind && !res.buy) {
            const got = res.unwind.coins - late;
            setPreview(
              `<div class="win"><span>Sells opposite first</span>${big('got', got)}</div>` +
              row('You sell', `${fmt(res.unwind.shares)} shares of “${escapeHtml(oppName)}”`) +
              row('Sale proceeds', money(res.unwind.coins)) +
              lateRow(res, late, '−') +
              row('Balance after', money(balance + got)) +
              row(isAgainst() ? 'New against price' : 'New price', newPct),
              true, `Sell “${oppName}” for ${money(got)}`);
          } else if (res.unwind && res.buy) {
            const netCash = res.unwind.coins - res.buy.coins - fee - late;
            const winLbl = isAgainst() ? `If “${escapeHtml(outcomeName())}” loses` : 'If it wins';
            setPreview(
              `<div class="win"><span>To win</span>${big('win', res.buy.shares)}</div>` +
              row('Sells opposite first', `${fmt(res.unwind.shares)} “${escapeHtml(oppName)}” (+${money(res.unwind.coins)})`) +
              row('Then buys', `${fmt(res.buy.shares)} “${escapeHtml(name)}” (−${money(res.buy.coins)})`) +
              (fee ? row(`Entry fee (first bet${res.creator ? `, to ${escapeHtml(res.creator)}` : ''})`, money(fee)) : '') +
              lateRow(res, late) +
              row(winLbl, `you get ${money(res.buy.shares)}`, 'up') +
              row('Balance after', money(balance + netCash)) +
              row(isAgainst() ? 'New against price' : 'New price', newPct),
              true, `Flip to “${name}”`);
          } else {
            const total = res.coins + fee + late;
            const winLbl = isAgainst() ? `If “${escapeHtml(outcomeName())}” doesn't win` : 'If it wins';
            const loseLbl = isAgainst() ? `If “${escapeHtml(outcomeName())}” wins` : 'If it loses';
            setPreview(
              `<div class="win"><span>To win</span>${big('win', res.shares, `<small class="${res.shares >= total ? 'up' : 'down'}">${signed(res.shares - total)} profit</small>`)}</div>` +
              `<div class="total"><span>You pay</span>${big('total', total)}</div>` +
              row('Bet', money(res.coins)) +
              (fee ? row(`Entry fee (first bet${res.creator ? `, to ${escapeHtml(res.creator)}` : ''})`, money(fee)) : '') +
              lateRow(res, late) +
              row('You get', `${fmt(res.shares)} shares`) +
              row('Avg price per share', money(res.avg_price)) +
              row(winLbl, `you get ${money(res.shares)} (${signed(res.shares - total)})`, 'up') +
              (res.est_bonus ? row('<span title="Your share of the money that would be left in the pot if this outcome won right now. It changes as people trade.">+ est. pot bonus</span>',
                                   `~${money(res.est_bonus)}`, 'up') : '') +
              row(loseLbl, `you lose ${money(total)}`, 'down') +
              row('Balance after', money(balance - total)) +
              row(isAgainst() ? 'New against price' : 'New price', newPct),
              true, `Pay ${money(total)} for “${name}”`);
          }
        } else {
          const costOfThese = held() > 0 ? paid() * Math.min(res.shares / held(), 1) : 0;
          const late = res.late_fee || 0, got = res.coins - late;
          setPreview(
            `<div class="win"><span>You receive</span>${big('got', got, `<small class="${got >= costOfThese ? 'up' : 'down'}">${signed(got - costOfThese)} vs. what you paid</small>`)}</div>` +
            row('Sale value', money(res.coins)) +
            lateRow(res, late, '−') +
            row('You sell', `${fmt(res.shares)} of your ${fmt(held())} shares`) +
            row('Avg price per share', money(res.avg_price)) +
            row('You paid for these', money(costOfThese)) +
            row('Profit / loss', signed(got - costOfThese), got >= costOfThese ? 'up' : 'down') +
            row('Balance after', money(balance + got)) +
            row(isAgainst() ? 'New against price' : 'New price', newPct),
            true, `Sell for ${money(got)}`);
        }
      } catch (err) {
        if (err.name === 'AbortError') return;
        quoted = null; clearShown();
        preview.classList.remove('stale');
        setPreview('<span class="muted">Quote unavailable. Try again.</span>', false);
      }
    }, 150);
  }

  form.querySelectorAll('[data-seg="action"] button').forEach(btn => btn.addEventListener('click', () => {
    if (btn.dataset.action === actionInput.value) return;
    form.querySelectorAll('[data-seg="action"] button').forEach(b => {
      b.classList.toggle('active', b === btn);
      b.setAttribute('aria-pressed', b === btn ? 'true' : 'false');
    });
    actionInput.value = btn.dataset.action;
    valueInput.value = '';
    valueInput.step = isBuy() ? '0.01' : 'any';
    refresh();
  }));
  form.querySelectorAll('[data-seg="side"] button').forEach(btn => btn.addEventListener('click', () => {
    if (!sideInput || btn.dataset.side === sideInput.value) return;
    form.querySelectorAll('[data-seg="side"] button').forEach(b => {
      b.classList.toggle('active', b === btn);
      b.setAttribute('aria-pressed', b === btn ? 'true' : 'false');
    });
    sideInput.value = btn.dataset.side;
    if (limitInput && isLimit()) {
      limitInput.value = Math.min(99, Math.max(1, Math.round(currentPrice() * 100)));
    }
    refresh();
  }));
  form.querySelectorAll('[data-seg="order-type"] button').forEach(btn => btn.addEventListener('click', () => {
    if (!orderTypeInput || btn.dataset.orderType === orderTypeInput.value) return;
    form.querySelectorAll('[data-seg="order-type"] button').forEach(b => {
      b.classList.toggle('active', b === btn);
      b.setAttribute('aria-pressed', b === btn ? 'true' : 'false');
    });
    orderTypeInput.value = btn.dataset.orderType;
    refresh();
  }));
  form.querySelectorAll('input[name=outcome_id]').forEach(r => r.addEventListener('change', () => {
    if (limitInput && isLimit()) {
      limitInput.value = Math.min(99, Math.max(1, Math.round(currentPrice() * 100)));
    }
    refresh();
  }));
  if (limitInput) limitInput.addEventListener('input', renderLimitPreview);
  if (targetLineInput) targetLineInput.addEventListener('input', renderLimitPreview);
  if (mlSellBet) mlSellBet.addEventListener('change', renderMovingLineSellPreview);
  valueInput.addEventListener('input', requestQuote);
  // the page refreshed its numbers (setupLiveMarket): redo the labels and the quote with the new line or prices
  form.addEventListener('live-update', () => {
    updateOptionPrices();
    updateLockLabels();
    if (isMovingLine && !isBuy()) renderMovingLineSellPreview();
    else if (isLimit()) renderLimitPreview();
    else if (parseFloat(valueInput.value) > 0) requestQuote();
  });
  maxBtn.addEventListener('click', () => {
    valueInput.value = isBuy() ? maxBuy() : floor6(held());
    requestQuote();
  });
  quick.querySelectorAll('button').forEach(b => b.addEventListener('click', () => {
    const cap = isLimit() ? Infinity : maxBuy();
    valueInput.value = round2(Math.min((parseFloat(valueInput.value) || 0) + parseFloat(b.dataset.amt), cap));
    requestQuote();
  }));
  refresh();
  updateLockLabels();
}

// Keep an open market page up to date without reloading it: every few seconds fetch the page again and copy over
// what changed — prices or the line, the stats, your bets, positions and recent trades — then let the order ticket
// re-quote. Anything you're typing stays put. Pauses while the tab is hidden or a dialog is open; reloads the page
// once betting closes or the market resolves.
function setupLiveMarket(intervalMs = 5000) {
  const head = document.querySelector('[data-live-state]');
  if (!head || head.dataset.liveState !== 'open') return;
  let busy = false, version = head.dataset.liveVersion || '', skipped = 0;
  const typing = el => el && el.contains(document.activeElement) && document.activeElement !== document.body;
  async function tick() {
    if (busy || document.hidden || document.querySelector('dialog[open]')) return;
    busy = true;
    try {
      // The server answers 204 (no body, almost no work) while nothing changed. Once a minute it gets a full
      // refresh anyway, for things that change with time alone, like the late fee on cash-outs.
      const headers = { 'X-Live': '1' };
      if (version && skipped < 11) headers['X-Live-Version'] = version;
      const r = await fetch(location.pathname + location.search, { headers, credentials: 'same-origin' });
      if (r.status === 204) { skipped++; return; }
      if (!r.ok) return;
      version = r.headers.get('X-Live-Version') || '';
      skipped = 0;
      const doc = new DOMParser().parseFromString(await r.text(), 'text/html');
      const freshHead = doc.querySelector('[data-live-state]');
      if (!freshHead) return;
      if (freshHead.dataset.liveState !== 'open') {  // betting closed or the market resolved
        if (!typing(document.getElementById('trade-form'))) location.reload();
        return;
      }
      doc.querySelectorAll('[data-live-text]').forEach(el => {
        const mine = document.querySelector(`[data-live-text="${el.dataset.liveText}"]`);
        if (mine && mine.innerHTML !== el.innerHTML) mine.innerHTML = el.innerHTML;
      });
      doc.querySelectorAll('[data-live-block][id]').forEach(el => {
        const mine = document.getElementById(el.id);
        if (mine && !typing(mine) && mine.innerHTML !== el.innerHTML) mine.innerHTML = el.innerHTML;
      });
      const chart = document.getElementById('chart'), freshHist = doc.getElementById('chart-history');
      const myHist = document.getElementById('chart-history');
      if (freshHist && myHist && freshHist.textContent !== myHist.textContent) {
        myHist.textContent = freshHist.textContent;
        if (chart) drawChart(chart, JSON.parse(freshHist.textContent));
        else if (!typing(document.getElementById('trade-form'))) { location.reload(); return; }  // first trade: chart appears
      }
      const form = document.getElementById('trade-form'), fresh = doc.getElementById('trade-form');
      if (form && fresh) {
        if (fresh.dataset.currentLine) form.dataset.currentLine = fresh.dataset.currentLine;
        fresh.querySelectorAll('input[name=outcome_id]').forEach(fr => {
          const mine = form.querySelector(`input[name=outcome_id][value="${fr.value}"]`);
          if (mine) mine.dataset.price = fr.dataset.price;
        });
        const sel = form.querySelector('#ml-sell-bet'), freshSel = fresh.querySelector('#ml-sell-bet');
        if (sel && freshSel && !typing(sel)) {
          const keep = sel.value;
          sel.innerHTML = freshSel.innerHTML;
          if ([...sel.options].some(o => o.value === keep)) sel.value = keep;
        }
        form.dispatchEvent(new CustomEvent('live-update'));
      }
    } catch (e) { /* offline or the server hiccuped: try again next time */ }
    finally { busy = false; }
  }
  setInterval(tick, intervalMs);
  document.addEventListener('visibilitychange', () => { if (!document.hidden) tick(); });
}

// Outcome buttons on the market page (Yes/No, "Buy 42¢", the phone bet bar): pick that outcome in the order
// ticket, switch it to Buy and bring the ticket into view.
function setupPickers() {
  const form = document.getElementById('trade-form'), ticket = document.getElementById('trade');
  document.querySelectorAll('[data-pick]').forEach(btn => btn.addEventListener('click', e => {
    e.preventDefault();
    if (form) {
      const buy = form.querySelector('.seg [data-action=buy]');
      if (buy && form.querySelector('input[name=action]').value !== 'buy') buy.click();
      if (btn.dataset.pickSide) {
        const sideBtn = form.querySelector(`[data-seg="side"] button[data-side="${btn.dataset.pickSide}"]`);
        if (sideBtn && form.querySelector('input[name=side]').value !== btn.dataset.pickSide) sideBtn.click();
      }
      const radio = form.querySelector(`input[name=outcome_id][value="${btn.dataset.pick}"]`);
      if (radio && !radio.checked) { radio.checked = true; radio.dispatchEvent(new Event('change', { bubbles: true })); }
    }
    if (!ticket) return;
    const r = ticket.getBoundingClientRect();
    if (r.top < 60 || r.top > window.innerHeight * 0.6) {
      ticket.scrollIntoView({ behavior: reducedMotion() ? 'auto' : 'smooth', block: 'start' });
    }
    ticket.classList.remove('flash-target'); void ticket.offsetWidth; ticket.classList.add('flash-target');
    const value = document.getElementById('value');
    if (value && window.matchMedia('(hover: hover)').matches) setTimeout(() => value.focus({ preventScroll: true }), 300);
  }));
}

// Market form (propose / review / admin create): Yes/No vs multiple-choice toggle and a live preview card.
function setupMarketForm(form) {
  const kindInputs = form.querySelectorAll('input[name=kind]');
  const multiOnly = form.querySelector('[data-multi-only]');
  const ouOnly = form.querySelectorAll('[data-ou-only]');
  const fixedOuOnly = form.querySelectorAll('[data-fixed-ou-only]');
  const mlOnly = form.querySelectorAll('[data-ml-only]');
  const ouInputs = form.querySelectorAll('input[name=ou_line], input[name=ou_unit]');
  const mlInputs = form.querySelectorAll('input[name=line_step], input[name=line_min], input[name=line_max]');
  const lineLabel = form.querySelector('[data-line-label]');
  const stockOnly = form.querySelector('[data-stock-only]');
  const stockInputs = form.querySelectorAll('input[name=stock_ticker], input[name=stock_date]');
  const outcomes = form.querySelector('textarea[name=outcomes]');
  const rulesLabel = form.querySelector('[data-rules-label]');
  const stakePick = form.querySelector('[data-stake-pick]');
  const rules = form.querySelector('textarea[name=description]');
  const preview = document.querySelector('#market-preview .preview-body');
  const field = name => (form.querySelector(`[name=${name}]`) || {}).value || '';
  const kind = () => (form.querySelector('input[name=kind]:checked') || {}).value || 'multi';

  function el(tag, cls, text) {
    const e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text !== undefined) e.textContent = text;
    return e;
  }

  function ouText() {
    const line = field('ou_line').trim() || '?';
    const unit = field('ou_unit').trim();
    return line + (unit && /^[A-Za-z0-9]/.test(unit) ? ' ' + unit : unit);
  }

  function render() {
    const k = kind();
    const yesno = k === 'yesno', ou = k === 'overunder', ml = k === 'movingline', multi = k === 'multi';
    const hasLine = ou || ml;
    if (multiOnly) multiOnly.hidden = !multi;
    ouOnly.forEach(e => { e.hidden = !hasLine; });
    fixedOuOnly.forEach(e => { e.hidden = !ou; });
    mlOnly.forEach(e => { e.hidden = !ml; });
    ouInputs.forEach(i => { i.disabled = !hasLine; });
    mlInputs.forEach(i => { i.disabled = !ml; });
    if (lineLabel) lineLabel.textContent = ml ? 'Starting line (1 decimal max)' : 'Line';
    // Stocks over/unders take a ticker and resolve themselves from the closing price
    const stock = ou && field('category') === 'Stocks';
    if (stockOnly) stockOnly.hidden = !stock;
    stockInputs.forEach(i => { i.disabled = !stock; });
    const tickerInput = form.querySelector('input[name=stock_ticker]');
    if (tickerInput) tickerInput.required = stock;
    const lineInput = form.querySelector('input[name=ou_line]');
    if (lineInput) lineInput.required = hasLine;
    if (outcomes) {
      outcomes.disabled = !multi;
      outcomes.required = multi;
      if (multi && /^\s*yes\s*\n\s*no\s*$/i.test(outcomes.value)) outcomes.value = 'Option A\nOption B';
    }
    if (stakePick) {
      // the creator's opening bet can be on any of the market's outcomes
      const names = yesno ? ['Yes', 'No']
        : ml ? ['Over', 'Under']
        : ou ? [`Over ${ouText()}`, `Under ${ouText()}`]
        : (outcomes ? outcomes.value.split('\n').map(x => x.trim()).filter(Boolean).slice(0, 8) : []);
      const keep = stakePick.options.length ? stakePick.value : stakePick.dataset.selected;
      const current = Array.from(stakePick.options).map(o => o.textContent);
      if (current.join('\n') !== names.join('\n')) {
        stakePick.replaceChildren(...names.map((n, i) => { const o = el('option', '', n); o.value = i; return o; }));
        stakePick.value = Number(keep) < names.length ? keep : 0;
      }
    }
    const heading = { yesno: 'Resolves YES if…', overunder: 'What number is measured, and how', movingline: 'What number is measured, and how', multi: 'How the winner is decided' }[k];
    if (rulesLabel) rulesLabel.textContent = heading;
    if (rules) rules.placeholder = rules.dataset[k + 'Placeholder'] || '';
    if (!preview) return;

    preview.replaceChildren();
    const card = el('div', 'preview-market');
    const meta = el('div', 'card-meta');
    meta.append(el('span', 'tag', field('category') || 'Category'), el('span', 'closes', 'Preview'));
    card.append(meta, el('h3', '', field('question').trim() || 'Your question will show up here'));
    if (ml) {
      const step = (field('line_step') || '1').replace(/\.0$/, '');
      card.append(el('div', 'ou-line', `Moving Line · even money · moves about ±${step} per Ⓜ100 at the start`));
      const row = el('div', 'chance-row');
      const chance = el('div', 'chance');
      chance.append(el('span', 'chance-pct', ouText()), document.createTextNode(' '), el('span', 'muted', 'starting line'));
      const yn = el('div', 'yn');
      yn.append(el('span', 'yn-yes', 'Over 50¢'), el('span', 'yn-no', 'Under 50¢'));
      row.append(chance, yn);
      card.append(row);
    } else if (yesno || ou) {
      const row = el('div', 'chance-row');
      const chance = el('div', 'chance');
      chance.append(el('span', 'chance-pct', '50%'), document.createTextNode(' '), el('span', 'muted', 'chance'));
      const yn = el('div', 'yn');
      yn.append(el('span', 'yn-yes', `${ou ? 'Over' : 'Yes'} 50¢`), el('span', 'yn-no', `${ou ? 'Under' : 'No'} 50¢`));
      row.append(chance, yn);
      if (ou) card.append(el('div', 'ou-line', `Over / Under ${ouText()}`));
      card.append(row);
    } else {
      const labels = field('outcomes').split('\n').map(x => x.trim()).filter(Boolean).slice(0, 8);
      const list = el('ul', 'odds');
      labels.forEach((name, i) => {
        const li = el('li');
        const bar = el('span', 'bar'), fill = el('span');
        fill.style.width = `${100 / Math.max(labels.length, 1)}%`;
        fill.style.background = `var(--c${i})`;
        fill.style.animation = 'none';
        bar.append(fill);
        li.append(el('span', 'odds-label', name), bar, el('span', 'odds-pct', `${Math.round(100 / labels.length)}%`));
        list.append(li);
      });
      card.append(list);
    }
    const box = el('div', 'rules');
    box.append(el('h4', '', heading.replace('…', '')),
               el('p', '', field('description').trim() || '…'));
    if (field('rules_source').trim()) box.append(el('h4', '', 'Source'), el('p', '', field('rules_source').trim()));
    if (field('rules_otherwise').trim()) box.append(el('h4', '', 'Otherwise'), el('p', '', field('rules_otherwise').trim()));
    const closes = field('closes_at');
    if (closes && !isNaN(new Date(closes))) {
      box.append(el('h4', '', 'Betting closes'), el('p', '', new Date(closes).toLocaleString(undefined,
        { month: 'short', day: 'numeric', year: 'numeric', hour: 'numeric', minute: '2-digit' })));
    }
    card.append(box);
    preview.append(card);
  }

  form.addEventListener('input', render);
  form.addEventListener('change', render);
  render();
}

document.querySelectorAll('form[data-market-form]').forEach(setupMarketForm);


// Loan offer form: show what the borrower would pay back.
document.querySelectorAll('[data-loan-form]').forEach(form => {
  const out = form.querySelector('[data-loan-summary]');
  const base = out.textContent;
  const update = () => {
    const amt = parseFloat(form.amount.value), rate = parseFloat(form.rate.value), days = parseInt(form.days.value, 10);
    if (!(amt > 0) || !(rate >= 0) || !(days > 0)) { out.textContent = base; return; }
    const back = Math.round(amt * (1 + rate / 100) * 100) / 100;
    const who = form.borrower.value.trim() || 'The borrower';
    out.textContent = `${who} would pay back Ⓜ${back.toFixed(2)} (Ⓜ${(back - amt).toFixed(2)} interest) within ${days} day${days === 1 ? '' : 's'}. ` + base;
  };
  form.addEventListener('input', update);
  update();
});

// Confirmation dialogs: any form with data-confirm="message" (and optionally data-confirm-title /
// data-confirm-label), or a submit button with its own data-confirm, asks first.
(function setupConfirm() {
  const dlg = document.getElementById('confirm-dialog');
  let pending = null;
  document.addEventListener('submit', e => {
    const form = e.target;
    const src = e.submitter && e.submitter.dataset.confirm ? e.submitter : form;
    const message = src.dataset.confirm;
    if (!message || form.dataset.confirmed) return;
    e.preventDefault();
    if (!dlg || !dlg.showModal) {
      if (window.confirm(message)) { form.dataset.confirmed = '1'; form.requestSubmit(e.submitter); }
      return;
    }
    pending = { form, submitter: e.submitter };
    dlg.querySelector('[data-title]').textContent = src.dataset.confirmTitle || 'Are you sure?';
    dlg.querySelector('[data-message]').textContent = message;
    const ok = dlg.querySelector('[data-ok]');
    ok.textContent = src.dataset.confirmLabel || 'Confirm';
    // destructive actions get a crimson confirm button
    ok.classList.toggle('btn-brand', /delete|cancel|block|ban|reject|reset/i.test(ok.textContent));
    dlg.showModal();
  });
  if (dlg) dlg.addEventListener('close', () => {
    const p = pending;
    pending = null;
    if (p && dlg.returnValue === 'ok') { p.form.dataset.confirmed = '1'; p.form.requestSubmit(p.submitter); }
    dlg.returnValue = '';
  });
})();


// Bottom "Bet" bar on phones: shows the current chance and jumps to the ticket; hidden while the ticket is on screen.
function setupBetBar() {
  const bar = document.getElementById('bet-bar'), panel = document.getElementById('trade');
  if (!bar || !panel || !('IntersectionObserver' in window)) return;
  new IntersectionObserver(([entry]) => { bar.hidden = entry.isIntersecting; }, { threshold: 0.15 }).observe(panel);
}

// Phone "More" sheet.
(function setupMenu() {
  const btn = document.getElementById('menu-btn'), sheet = document.getElementById('menu-sheet');
  if (!btn || !sheet || !sheet.showModal) return;
  btn.addEventListener('click', () => sheet.showModal());
  sheet.addEventListener('click', e => {
    if (e.target === sheet || e.target.closest('[data-close-sheet]') || e.target.closest('a')) sheet.close();
  });
})();

// Desktop account menu: close on outside click or Escape.
(function setupUserMenu() {
  const menu = document.querySelector('.user-menu');
  if (!menu) return;
  document.addEventListener('click', e => { if (menu.open && !menu.contains(e.target)) menu.open = false; });
  document.addEventListener('keydown', e => { if (e.key === 'Escape' && menu.open) { menu.open = false; menu.querySelector('summary').focus(); } });
})();


// Home page filters: the server renders every market; tabs and topic chips just hide cards and update the URL
// (still shareable as ?status=&cat=) without a request. Without JS the links reload the page as before.
(function setupMarketFilters() {
  const bar = document.getElementById('market-filters'), grid = document.getElementById('market-grid');
  if (!bar || !grid) return;
  const cards = [...grid.querySelectorAll('.market-card')];
  const empty = document.getElementById('empty-state');
  const extras = document.querySelectorAll('[data-default-only]');  // spotlight and movers: default view only
  const tabs = [...bar.querySelectorAll('[data-status]')], chips = [...bar.querySelectorAll('[data-cat]')];
  const searchInput = document.getElementById('market-search');
  const starChip = bar.querySelector('[data-starred-only]');
  const params = new URLSearchParams(location.search);
  let status = tabs.some(t => t.dataset.status === params.get('status')) ? params.get('status') : 'open';
  let cat = chips.some(c => c.dataset.cat === params.get('cat')) ? params.get('cat') : '';
  let query = '';
  let starredOnly = false;
  const matches = (state, s) => s === 'all' || state === s || (s === 'closed' && ['closed', 'proposed', 'disputed'].includes(state));
  const cardText = new Map(cards.map(c => [c, ((c.querySelector('h3')?.textContent || '') + ' ' + (c.dataset.cat || '')).toLowerCase()]));

  function apply(animate) {
    let shown = 0;
    for (const card of cards) {
      const ok = matches(card.dataset.state, status)
        && (!cat || card.dataset.cat === cat)
        && (!starredOnly || card.classList.contains('is-starred'))
        && (!query || cardText.get(card).includes(query));
      card.hidden = !ok;
      if (ok) {
        if (animate && shown < 12) { card.style.setProperty('--i', shown); card.classList.remove('rise'); void card.offsetWidth; card.classList.add('rise'); }
        shown++;
      }
    }
    tabs.forEach(t => { const on = t.dataset.status === status; t.classList.toggle('active', on); t.setAttribute('aria-pressed', on); });
    chips.forEach(c => { const on = !starredOnly && c.dataset.cat === cat; c.classList.toggle('active', on); c.setAttribute('aria-pressed', on); });
    if (starChip) { starChip.classList.toggle('active', starredOnly); starChip.setAttribute('aria-pressed', starredOnly); }
    const filtered = status !== 'open' || !!cat || !!query || starredOnly;
    extras.forEach(x => { x.hidden = filtered; });
    empty.hidden = shown > 0;
    document.getElementById('empty-title').innerHTML = `<strong>${filtered ? 'No markets match these filters.' : 'No open markets right now.'}</strong>`;
    document.getElementById('empty-hint').textContent = filtered ? 'Try another search, topic, or status.' : 'Check back soon, or propose one yourself.';
    document.getElementById('clear-filters').hidden = !filtered;
    const q = new URLSearchParams();
    if (status !== 'open') q.set('status', status);
    if (cat) q.set('cat', cat);
    history.replaceState(null, '', location.pathname + (q.toString() ? `?${q}` : ''));
    // keep each link pointing at the right page for "open in new tab" and no-JS fallbacks
    tabs.forEach(t => { const p = new URLSearchParams(); p.set('status', t.dataset.status); if (cat) p.set('cat', cat); t.href = `/?${p}`; });
    chips.forEach(c => { const p = new URLSearchParams(); p.set('status', status); if (c.dataset.cat) p.set('cat', c.dataset.cat); c.href = `/?${p}`; });
  }
  bar.addEventListener('click', e => {
    if (starChip && e.target.closest('[data-starred-only]')) {
      starredOnly = !starredOnly;
      apply(true);
      return;
    }
    const tab = e.target.closest('[data-status]'), chip = e.target.closest('[data-cat]');
    if (!tab && !chip || e.metaKey || e.ctrlKey || e.shiftKey) return;
    e.preventDefault();
    if (tab) status = tab.dataset.status; else { cat = chip.dataset.cat; starredOnly = false; }
    if (chip) chip.scrollIntoView({ behavior: reducedMotion() ? 'auto' : 'smooth', block: 'nearest', inline: 'center' });
    apply(true);
  });
  if (searchInput) {
    searchInput.addEventListener('input', () => {
      query = searchInput.value.trim().toLowerCase();
      apply(false);
    });
  }
  document.getElementById('clear-filters').addEventListener('click', e => {
    e.preventDefault();
    status = 'open'; cat = ''; query = ''; starredOnly = false;
    if (searchInput) searchInput.value = '';
    apply(true);
  });
})();


// Featured markets carousel: dots follow the scroll position, and it advances on its own until touched.
(function setupSpotlight() {
  const track = document.getElementById('spot-track'), dots = document.getElementById('spot-dots');
  if (!track || !dots) return;
  const buttons = [...dots.querySelectorAll('button')];
  const index = () => Math.round(track.scrollLeft / track.clientWidth);
  const go = i => track.scrollTo({ left: i * track.clientWidth, behavior: reducedMotion() ? 'auto' : 'smooth' });
  track.addEventListener('scroll', () => buttons.forEach((b, i) => b.classList.toggle('active', i === index())), { passive: true });
  buttons.forEach((b, i) => b.addEventListener('click', () => { stop(); go(i); }));
  let timer = reducedMotion() ? null : setInterval(() => {
    if (document.hidden || track.matches(':hover')) return;
    go((index() + 1) % buttons.length);
  }, 7000);
  const stop = () => { clearInterval(timer); timer = null; };
  track.addEventListener('pointerdown', stop, { once: true });
})();


// Sliding thumb for segmented controls (Buy/Sell, market type) and the sliding underline in the top nav.
(function setupSliders() {
  document.querySelectorAll('.seg').forEach(seg => {
    const thumb = document.createElement('span');
    thumb.className = 'seg-thumb';
    thumb.setAttribute('aria-hidden', 'true');
    seg.prepend(thumb);
    seg.classList.add('has-thumb');
    const active = () => seg.querySelector(':scope > button.active') ||
      (seg.querySelector('input:checked') || { closest: () => null }).closest('label');
    let first = true;
    const place = () => {
      const a = active();
      if (!a || !a.offsetWidth) return;
      if (first) thumb.style.transition = 'none';
      seg.style.setProperty('--seg-x', `${a.offsetLeft}px`);
      seg.style.setProperty('--seg-w', `${a.offsetWidth}px`);
      if (first) { void thumb.offsetWidth; thumb.style.transition = ''; first = false; }
    };
    seg.addEventListener('click', () => requestAnimationFrame(place));
    seg.addEventListener('change', () => requestAnimationFrame(place));
    if ('ResizeObserver' in window) new ResizeObserver(place).observe(seg);
    place();
  });

  const nav = document.querySelector('.nav');
  const ink = nav && nav.querySelector('.nav-ink');
  if (!ink) return;
  const links = [...nav.querySelectorAll('a')];
  const current = links.find(a => a.classList.contains('active'));
  const moveTo = a => {
    if (!a) { nav.style.setProperty('--ink-o', 0); return; }
    nav.style.setProperty('--ink-x', `${a.offsetLeft + 8}px`);
    nav.style.setProperty('--ink-w', `${a.offsetWidth - 16}px`);
    nav.style.setProperty('--ink-o', 1);
  };
  ink.style.transition = 'none';
  moveTo(current);
  void ink.offsetWidth;
  ink.style.transition = '';
  links.forEach(a => a.addEventListener('mouseenter', () => moveTo(a)));
  nav.addEventListener('mouseleave', () => moveTo(current));
  window.addEventListener('resize', () => moveTo(current));
})();


// Big percentages count up from zero when the page loads.
(function setupCountUps() {
  if (reducedMotion()) return;
  document.querySelectorAll('[data-count]').forEach((el, k) => {
    const m = /^(\d+)%$/.exec(el.textContent.trim());
    if (!m) return;
    const to = +m[1];
    el.textContent = '0%';
    setTimeout(() => tween(el, 0, to, 900, n => `${Math.round(n)}%`), 120 + Math.min(k, 10) * 40);
  });
})();


// Toasts: short plain confirmations go away on their own; errors, receipts and anything with numbers stay until closed.
(function setupToasts() {
  const box = document.getElementById('toasts');
  if (!box) return;
  const dismiss = t => {
    if (t.classList.contains('leaving')) return;
    t.classList.add('leaving');
    const done = () => { t.remove(); if (!box.querySelector('.toast')) box.remove(); };
    t.addEventListener('animationend', done, { once: true });
    setTimeout(done, 600);
  };
  box.querySelectorAll('.toast').forEach((t, i) => {
    const x = t.querySelector('.toast-x');
    x.hidden = false;
    x.addEventListener('click', () => dismiss(t));
    t.style.animationDelay = `${i * 90}ms`;
    const text = t.querySelector('p').textContent.trim();
    if (t.dataset.cat === 'success' && text.length < 80 && !/[0-9Ⓜ]/.test(text)) {
      const bar = document.createElement('span');
      bar.className = 'toast-timer';
      t.append(bar);
      bar.addEventListener('animationend', () => dismiss(t));
    }
  });
  document.addEventListener('keydown', e => {
    if (e.key === 'Escape') { const t = box.querySelector('.toast:not(.leaving)'); if (t && !document.querySelector('dialog[open]')) dismiss(t); }
  });
})();


// After a trade or the daily bonus the server leaves a note on <body>: tick the balance over from the old amount
// and play a short burst — confetti for a buy, coins flying into the balance for a sale or the bonus.
const SLOT_REVEAL_MS = 5100;  // when the last slot reel stops (see .slot-result.reveal in style.css)

// A short burst of confetti from `origin` ({x, y} in the viewport).
function confetti(origin, colors) {
  const canvas = document.createElement('canvas');
  canvas.className = 'fx-canvas';
  const dpr = Math.min(window.devicePixelRatio || 1, 2);
  canvas.width = innerWidth * dpr; canvas.height = innerHeight * dpr;
  document.body.append(canvas);
  const ctx = canvas.getContext('2d');
  ctx.scale(dpr, dpr);
  const parts = Array.from({ length: 110 }, () => {
    const a = -Math.PI / 2 + (Math.random() - 0.5) * 1.9, s = 7 + Math.random() * 9;
    return { x: origin.x, y: origin.y, vx: Math.cos(a) * s, vy: Math.sin(a) * s, r: Math.random() * Math.PI,
             vr: (Math.random() - 0.5) * 0.35, w: 5 + Math.random() * 6, h: 3 + Math.random() * 5,
             c: colors[Math.floor(Math.random() * colors.length)] || '#ac2b37', round: Math.random() < 0.25 };
  });
  const start = performance.now();
  (function frame(now) {
    const t = now - start;
    ctx.clearRect(0, 0, innerWidth, innerHeight);
    for (const p of parts) {
      p.vy += 0.32; p.vx *= 0.985; p.vy *= 0.985; p.x += p.vx; p.y += p.vy; p.r += p.vr;
      ctx.save();
      ctx.globalAlpha = Math.max(0, 1 - Math.max(0, t - 1100) / 700);
      ctx.translate(p.x, p.y); ctx.rotate(p.r); ctx.fillStyle = p.c;
      if (p.round) { ctx.beginPath(); ctx.arc(0, 0, p.h / 1.4, 0, Math.PI * 2); ctx.fill(); }
      else ctx.fillRect(-p.w / 2, -p.h / 2, p.w, p.h * Math.abs(Math.cos(p.r * 2)) + 1);
      ctx.restore();
    }
    if (t < 1800) requestAnimationFrame(frame); else canvas.remove();
  })(start);
}

// Slots: spin in place without reloading the page. The result comes back as JSON, then each reel scrolls down its
// strip and stops one at a time (3s, 4s, 5s), animating only transform so it stays smooth. Without JavaScript the
// form posts normally and the page reloads with a CSS version of the same spin.
document.querySelectorAll('form[data-slot-form]').forEach(form => {
  const win = document.querySelector('.slot-window');
  const resultEl = document.querySelector('[data-slot-result]');
  const btn = form.querySelector('button');
  const label = btn ? btn.textContent : '';
  if (!win || !resultEl || !btn) return;
  let spinning = false;

  const setBalance = (from, to) => {
    const bal = document.querySelector('.balance');
    const valueEl = bal && bal.querySelector('[data-balance-value]');
    if (!valueEl) return;
    bal.dataset.balance = to;
    tween(valueEl, from, to, 900, fmt);
    bal.classList.remove('pulse-up', 'pulse-down'); void bal.offsetWidth;
    if (from !== to) bal.classList.add(to > from ? 'pulse-up' : 'pulse-down');
    const own = document.querySelector('[data-own-cash]');
    if (own) own.textContent = fmt(to);
  };

  form.addEventListener('submit', async e => {
    e.preventDefault();
    if (spinning) return;
    spinning = true;
    btn.disabled = true; btn.textContent = 'Spinning…';
    let res;
    try {
      const r = await fetch(form.action, { method: 'POST', body: new FormData(form),
                                           headers: { 'X-Requested-With': 'fetch', Accept: 'application/json' } });
      res = await r.json();
    } catch (err) {
      res = { ok: false, error: 'Something went wrong. Reload the page and try again.' };
    }
    if (!res.ok) {
      resultEl.className = 'slot-result down'; resultEl.textContent = res.error;
      spinning = false; btn.disabled = false; btn.textContent = label;
      return;
    }
    resultEl.className = 'slot-result'; resultEl.textContent = '';
    win.classList.remove('slot-win', 'slot-win-now');

    const reels = [...win.querySelectorAll('.slot-reel')];
    const runs = reels.map((reel, i) => {
      const strip = document.createElement('span');
      strip.className = 'slot-strip'; strip.setAttribute('aria-hidden', 'true');
      const symbols = res.strips[i].slice();
      symbols[0] = reel.getAttribute('aria-label') || symbols[0];  // start from what's showing now: no jump
      for (const sym of symbols) { const s = document.createElement('span'); s.textContent = sym; strip.append(s); }
      reel.replaceChildren(strip);
      reel.setAttribute('aria-label', symbols[symbols.length - 2]);
      const h = strip.firstElementChild.getBoundingClientRect().height, stop = symbols.length - 2;  // one symbol
      const end = `translateY(${-stop * h}px)`;
      if (reducedMotion()) { strip.style.transform = end; return Promise.resolve(); }
      strip.style.transform = 'translateY(0)';
      return strip.animate([{ transform: 'translateY(0)' }, { transform: end }],
                           { duration: 3000 + i * 1000, easing: 'cubic-bezier(.32, .04, .28, 1.03)', fill: 'forwards' })
        .finished.then(() => { strip.style.transform = end; });
    });
    await Promise.all(runs);

    resultEl.className = `slot-result ${res.tone}`; resultEl.textContent = res.message;
    if (res.payout) win.classList.add('slot-win-now');
    if (res.win && !reducedMotion()) {
      const r = win.getBoundingClientRect(), css = getComputedStyle(document.documentElement);
      confetti({ x: r.left + r.width / 2, y: r.top + r.height / 2 },
               ['--gold', '--yes', '--brand', '--ink'].map(n => css.getPropertyValue(n).trim()));
    }
    setBalance(res.balance_from, res.balance);
    if (typeof res.slots_cash === 'number') {
      const sc = document.querySelector('[data-slots-cash]');
      if (sc) sc.textContent = fmt(res.slots_cash);
    }
    spinning = false; btn.disabled = false; btn.textContent = label;
  });
});

// Per-user market star toggle (pins starred markets to the top of the Markets page).
document.querySelectorAll('[data-star-form]').forEach(form => {
  form.addEventListener('submit', async e => {
    e.preventDefault();
    const btn = form.querySelector('.star-btn');
    if (!btn || btn.disabled) return;
    btn.disabled = true;
    try {
      const resp = await fetch(form.action, {
        method: 'POST',
        body: new FormData(form),
        headers: { 'X-Requested-With': 'fetch' },
      });
      if (!resp.ok) { form.submit(); return; }
      const data = await resp.json();
      if (!data.ok) return;
      const on = !!data.starred;
      btn.setAttribute('aria-pressed', on ? 'true' : 'false');
      btn.title = on ? 'Unstar market' : 'Star market (pins to top)';
      const icon = btn.querySelector('[aria-hidden="true"]');
      if (icon) icon.textContent = on ? '★' : '☆';
      const card = form.closest('.market-card');
      if (card) card.classList.toggle('is-starred', on);
    } catch (_) {
      form.submit();
    } finally {
      btn.disabled = false;
    }
  });
});

(function celebrate() {
  const raw = document.body.dataset.celebrate;
  if (!raw) return;
  let c;
  try { c = JSON.parse(raw); } catch (e) { return; }
  const bal = document.querySelector('.balance');
  const valueEl = bal && bal.querySelector('[data-balance-value]');
  const to = bal ? parseFloat(bal.dataset.balance) : NaN;
  const tick = () => {
    if (!valueEl || !isFinite(c.from) || !isFinite(to) || c.from === to) return;
    tween(valueEl, c.from, to, 900, fmt);
    bal.classList.remove('pulse-up', 'pulse-down'); void bal.offsetWidth;
    bal.classList.add(to > c.from ? 'pulse-up' : 'pulse-down');
  };
  if (valueEl && isFinite(c.from)) valueEl.textContent = fmt(c.from);
  if (reducedMotion()) { tick(); return; }

  const css = getComputedStyle(document.documentElement);
  const v = name => css.getPropertyValue(name).trim();
  const balRect = () => (bal && bal.offsetParent ? bal.getBoundingClientRect() : null);

  if (c.kind === 'casino') {
    // slots: hold the old balance until the last reel stops, then confetti for a win
    setTimeout(() => {
      const fx = document.querySelector('[data-casino-fx]');
      const r = fx && fx.getBoundingClientRect();
      if (c.win && r) confetti({ x: r.left + r.width / 2, y: r.top + r.height / 2 }, [v('--gold'), v('--yes'), v('--brand'), v('--ink')]);
      tick();
    }, c.delay === 'slots' ? SLOT_REVEAL_MS : 250);
    return;
  }
  if (c.kind === 'buy') {
    const btn = document.getElementById('submit-btn');
    const r = btn && btn.getBoundingClientRect();
    const origin = r && r.top > 0 && r.bottom < window.innerHeight
      ? { x: r.left + r.width / 2, y: r.top } : { x: window.innerWidth / 2, y: window.innerHeight * 0.35 };
    confetti(origin, [v(c.color || '--yes') || v('--yes'), v('--brand'), v('--wpi-gray'), v('--gold'), v('--ink')]);
    setTimeout(tick, 300);
  } else {
    const target = balRect();
    if (!target) { tick(); return; }
    let from;
    const toast = document.querySelector('.toast');
    if (c.kind === 'bonus') from = { x: target.left + target.width / 2 - 40, y: target.bottom + 150, spread: 140 };
    else if (toast) { const t = toast.getBoundingClientRect(); from = { x: t.left + 30, y: t.top + t.height / 2, spread: 60 }; }
    else from = { x: window.innerWidth / 2, y: window.innerHeight / 2, spread: 80 };
    coins(from, target, c.kind === 'bonus' ? 12 : 8, tick);
  }

  function coins(from, target, n, done) {
    const tx = target.left + target.width / 2 - 11, ty = target.top + target.height / 2 - 11;
    let left = n;
    for (let i = 0; i < n; i++) {
      const coin = document.createElement('span');
      coin.className = 'fx-coin';
      coin.textContent = 'Ⓜ';
      document.body.append(coin);
      const sx = from.x + (Math.random() - 0.5) * from.spread - 11, sy = from.y + (Math.random() - 0.5) * 30 - 11;
      // arc above the straight path, but never off the top of the screen
      const mx = (sx + tx) / 2 + (Math.random() - 0.5) * 120, my = Math.max(14, (sy + ty) / 2 - 50 - Math.random() * 50);
      coin.animate([
        { transform: `translate(${sx}px, ${sy}px) scale(.6)`, opacity: 0 },
        { transform: `translate(${mx}px, ${my}px) scale(1.1)`, opacity: 1, offset: 0.45 },
        { transform: `translate(${tx}px, ${ty}px) scale(.5)`, opacity: 0.9 },
      ], { duration: 750 + Math.random() * 250, delay: i * 60, easing: 'cubic-bezier(.5, 0, .4, 1)', fill: 'both' })
        .finished.then(() => { coin.remove(); if (--left === 0) done(); });
    }
    setTimeout(() => { if (bal) { bal.style.transform = 'scale(1.06)'; setTimeout(() => { bal.style.transform = ''; }, 200); } }, 600);
  }
})();


// Installable app: register the service worker (offline page + cached static files, see templates/sw.js) and offer
// "Install app" where the browser supports it. Chrome/Edge/Android fire beforeinstallprompt; iPhone Safari never
// does, so there the button explains Share → Add to Home Screen instead. Hidden once installed.
(function setupInstall() {
  if ('serviceWorker' in navigator) {
    window.addEventListener('load', () => {
      navigator.serviceWorker.register('/sw.js', { scope: '/' }).catch(() => {});
    });
  }
  const standalone = window.matchMedia('(display-mode: standalone)').matches || navigator.standalone === true;
  if (standalone) { document.documentElement.classList.add('standalone'); return; }
  const buttons = [...document.querySelectorAll('[data-install]')];
  if (!buttons.length) return;
  const show = on => buttons.forEach(b => { b.hidden = !on; });
  const ua = navigator.userAgent;
  const iosSafari = /iPhone|iPad|iPod/.test(ua) && /Safari/.test(ua) && !/CriOS|FxiOS|EdgiOS/.test(ua);
  let deferred = null;
  window.addEventListener('beforeinstallprompt', e => {
    e.preventDefault();  // keep Chrome's mini-infobar away; our own buttons show the prompt instead
    deferred = e;
    show(true);
  });
  window.addEventListener('appinstalled', () => { deferred = null; show(false); });
  if (iosSafari) show(true);
  buttons.forEach(b => b.addEventListener('click', async e => {
    e.preventDefault();
    const sheet = document.getElementById('menu-sheet');
    if (sheet && sheet.open) sheet.close();
    if (deferred) {
      deferred.prompt();
      const choice = await deferred.userChoice;
      deferred = null;
      if (choice.outcome === 'accepted') show(false);
    } else if (iosSafari) {
      const help = document.getElementById('install-help');
      if (help && help.showModal) help.showModal();
    }
  }));
})();


// Admin bulk actions: "tick all" and the ticked counter (works on any form with data-bulk-row checkboxes).
(function setupBulk() {
  document.querySelectorAll('form').forEach(form => {
    const all = form.querySelector('[data-bulk-all]');
    const rows = () => Array.from(form.querySelectorAll('[data-bulk-row]'));
    const count = form.querySelector('[data-bulk-count]');
    if (!all && !count) return;
    const update = () => {
      const ticked = rows().filter(r => r.checked).length;
      if (count) count.textContent = ticked;
      if (all) { all.checked = ticked > 0 && ticked === rows().length; all.indeterminate = ticked > 0 && ticked < rows().length; }
    };
    if (all) all.addEventListener('change', () => { rows().forEach(r => { r.checked = all.checked; }); update(); });
    form.addEventListener('change', e => { if (e.target.matches('[data-bulk-row]')) update(); });
    update();
  });
})();

// Weekly lottery buy form: +1/+5/+10 buttons increment quantity without submitting; Buy button submits.
document.querySelectorAll('form[data-lottery-form]').forEach(form => {
  const input = form.querySelector('#ticket-count');
  const btn = form.querySelector('#lottery-buy-btn');
  let prices = [];
  try { prices = JSON.parse(form.dataset.prices || '[]'); } catch (e) { prices = []; }
  const max = parseInt(form.dataset.max, 10) || 0;
  const costOf = n => prices.slice(0, n).reduce((a, p) => a + p, 0);
  if (!input || !btn) return;
  const sync = () => {
    let n = parseInt(input.value, 10);
    if (!isFinite(n) || n < 1) n = 0;
    if (max > 0 && n > max) n = max;
    btn.disabled = max <= 0 || n < 1;
    btn.textContent = n >= 1
      ? `Buy ${n} random ticket${n === 1 ? '' : 's'} · Ⓜ${costOf(n).toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`
      : 'Buy random ticket(s)';
  };
  form.querySelectorAll('[data-lottery-add]').forEach(b => b.addEventListener('click', () => {
    if (max <= 0) return;
    const add = parseInt(b.dataset.lotteryAdd, 10) || 0;
    const cur = parseInt(input.value, 10) || 0;
    input.value = Math.min(max, Math.max(1, cur + add));
    sync();
  }));
  const maxBtn = form.querySelector('[data-lottery-max]');
  if (maxBtn) maxBtn.addEventListener('click', () => {
    if (max <= 0) return;
    input.value = max;
    sync();
  });
  input.addEventListener('input', sync);
  sync();
});

// Weekly lottery bulk sell: track selected checkboxes and update "Sell selected" button.
document.querySelectorAll('form[data-bulk-sell-form]').forEach(form => {
  const boxes = [...document.querySelectorAll('input[name="ticket_ids"][form="bulk-sell-form"]')];
  const allBox = form.querySelector('[data-bulk-select-all]');
  const btn = form.querySelector('[data-bulk-sell-btn]');
  if (!btn || !boxes.length) return;
  const sync = () => {
    const picked = boxes.filter(b => b.checked);
    const n = picked.length;
    const total = picked.reduce((a, b) => a + (parseFloat(b.dataset.sell) || 0), 0);
    btn.disabled = n === 0;
    btn.textContent = n > 0 ? `Sell ${n} selected (Ⓜ${total.toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 })})` : 'Sell selected';
    if (allBox) allBox.checked = n > 0 && n === boxes.length;
  };
  boxes.forEach(b => b.addEventListener('change', sync));
  if (allBox) allBox.addEventListener('change', () => {
    boxes.forEach(b => { b.checked = allBox.checked; });
    sync();
  });
  sync();
});


// Shared live balance updater for all in-place casino games (Plinko, Mines, Hi-Lo, Tower).
function updateCasinoBalance(from, to, slotsCash) {
  const bal = document.querySelector('.balance');
  const valueEl = bal && bal.querySelector('[data-balance-value]');
  if (bal && valueEl && typeof to === 'number') {
    bal.dataset.balance = to;
    if (typeof from === 'number' && from !== to) {
      tween(valueEl, from, to, 650, fmt);
      bal.classList.remove('pulse-up', 'pulse-down'); void bal.offsetWidth;
      bal.classList.add(to > from ? 'pulse-up' : 'pulse-down');
    } else {
      valueEl.textContent = fmt(to);
    }
  }
  if (typeof to === 'number') {
    document.querySelectorAll('[data-own-cash]').forEach(el => { el.textContent = fmt(to); });
  }
  if (typeof slotsCash === 'number') {
    document.querySelectorAll('[data-slots-cash]').forEach(el => { el.textContent = fmt(slotsCash); });
  }
}

// Casino: Plinko animated drop & Mines interactive 5x5 grid.
(function setupPlinkoAndMines() {
  const syncCash = updateCasinoBalance;

  // --- Plinko ---
  const pCard = document.getElementById('plinko');
  if (pCard) {
    const canvas = pCard.querySelector('[data-plinko-canvas]');
    const bucketsEl = pCard.querySelector('[data-plinko-buckets]');
    const riskSel = pCard.querySelector('[data-plinko-risk]');
    const resultEl = pCard.querySelector('[data-plinko-result]');
    const form = pCard.querySelector('[data-plinko-form]');
    let tables = {};
    try { tables = JSON.parse(pCard.dataset.plinkoTables || '{}'); } catch (_) {}
    const ROWS = 8;

    const drawBoard = (ball) => {
      if (!canvas) return;
      const ctx = canvas.getContext('2d');
      const W = canvas.width, H = canvas.height;
      ctx.clearRect(0, 0, W, H);
      const css = getComputedStyle(document.documentElement);
      const pegColor = css.getPropertyValue('--muted').trim() || '#666';
      const ballColor = css.getPropertyValue('--gold').trim() || '#c99a1c';
      const topY = 22, botY = H - 16, rowH = (botY - topY) / ROWS;
      const gapX = (W - 36) / (ROWS + 1);
      ctx.fillStyle = pegColor;
      for (let r = 0; r < ROWS; r++) {
        const count = r + 3;
        const rowW = (count - 1) * gapX;
        const startX = (W - rowW) / 2;
        const y = topY + r * rowH;
        for (let c = 0; c < count; c++) {
          ctx.beginPath();
          ctx.arc(startX + c * gapX, y, 3, 0, Math.PI * 2);
          ctx.fill();
        }
      }
      if (ball) {
        ctx.fillStyle = ballColor;
        ctx.beginPath();
        ctx.arc(ball.x, ball.y, 6, 0, Math.PI * 2);
        ctx.fill();
      }
    };
    drawBoard(null);

    if (riskSel && bucketsEl) {
      riskSel.addEventListener('change', () => {
        const mults = tables[riskSel.value] || [];
        bucketsEl.innerHTML = mults.map((m, i) => {
          const cls = m >= 5 ? 'hi' : (m >= 1 ? 'mid' : 'lo');
          return `<span class="plinko-bucket ${cls}" data-bucket="${i}">${m}×</span>`;
        }).join('');
      });
    }

    if (form) {
      let dropping = false;
      form.addEventListener('submit', async e => {
        e.preventDefault();
        if (dropping) return;
        const btn = form.querySelector('button');
        const label = btn.textContent;
        dropping = true; btn.disabled = true; btn.textContent = 'Dropping…';
        bucketsEl.querySelectorAll('.hit').forEach(b => b.classList.remove('hit'));
        let res;
        try {
          res = await (await fetch(form.action, {
            method: 'POST', body: new FormData(form), headers: { 'X-Requested-With': 'fetch' },
          })).json();
        } catch (_) {
          form.submit(); return;
        }
        if (!res || !res.ok) {
          resultEl.className = 'slot-result down';
          resultEl.textContent = (res && res.error) || 'Could not drop ball.';
          dropping = false; btn.disabled = false; btn.textContent = label;
          return;
        }
        // Build waypoints from server L/R path
        const W = canvas.width, H = canvas.height;
        const topY = 22, botY = H - 16, rowH = (botY - topY) / ROWS;
        const gapX = (W - 36) / (ROWS + 1);
        const pts = [{ x: W / 2, y: 8 }];
        let pos = 0;
        for (let r = 0; r < res.path.length; r++) {
          pos += res.path[r] ? 0.5 : -0.5;
          pts.push({ x: W / 2 + pos * gapX, y: topY + (r + 1) * rowH });
        }
        if (!reducedMotion()) {
          const totalMs = 900;
          const t0 = performance.now();
          await new Promise(resolve => {
            const tick = now => {
              const u = Math.min(1, (now - t0) / totalMs);
              const seg = u * (pts.length - 1);
              const i = Math.min(pts.length - 2, Math.floor(seg));
              const f = seg - i;
              const a = pts[i], b = pts[i + 1];
              const x = a.x + (b.x - a.x) * f;
              const arc = Math.sin(f * Math.PI) * 5;
              const y = a.y + (b.y - a.y) * f - arc;
              drawBoard({ x, y });
              if (u < 1) requestAnimationFrame(tick);
              else resolve();
            };
            requestAnimationFrame(tick);
          });
        }
        drawBoard(pts[pts.length - 1]);
        const bEl = bucketsEl.querySelector(`[data-bucket="${res.bucket}"]`);
        if (bEl) bEl.classList.add('hit');
        resultEl.className = `slot-result ${res.tone}`;
        resultEl.textContent = res.message;
        syncCash(res.balance_from, res.balance, res.slots_cash);
        dropping = false; btn.disabled = false; btn.textContent = label;
      });
    }
  }

  // --- Mines ---
  const mCard = document.getElementById('mines');
  if (mCard) {
    const grid = mCard.querySelector('[data-mines-grid]');
    const resultEl = mCard.querySelector('[data-mines-result]');
    const metaEl = mCard.querySelector('[data-mines-meta]');
    const startForm = mCard.querySelector('[data-mines-start-form]');
    const cashWrap = mCard.querySelector('[data-mines-cashout-wrap]');
    const cashForm = mCard.querySelector('[data-mines-cashout-form]');
    const cashBtn = mCard.querySelector('[data-mines-cashout-btn]');
    const csrfToken = mCard.dataset.csrf;
    const revealUrl = mCard.dataset.minesRevealUrl;
    let busy = false;

    const renderMines = data => {
      const rev = new Set(data.revealed || []);
      const mines = new Set(data.mines || []);
      grid.dataset.active = data.done ? '0' : '1';
      grid.querySelectorAll('[data-mine-tile]').forEach(btn => {
        const idx = parseInt(btn.dataset.mineTile, 10);
        btn.className = 'mine-tile';
        if (data.done && data.hit === idx) {
          btn.classList.add('boom'); btn.textContent = '💥'; btn.disabled = true;
        } else if (data.done && mines.has(idx)) {
          btn.classList.add('mine'); btn.textContent = '💣'; btn.disabled = true;
        } else if (rev.has(idx)) {
          btn.classList.add('safe'); btn.textContent = '💎'; btn.disabled = true;
        } else {
          btn.textContent = '·'; btn.disabled = !!data.done;
        }
      });
      if (metaEl) metaEl.textContent = `Bet Ⓜ${fmt(data.bet)} · ${data.mine_count} mines`;
      if (resultEl) { resultEl.className = `slot-result ${data.tone}`; resultEl.textContent = data.message; }
      if (cashWrap) cashWrap.hidden = !!data.done;
      if (startForm) startForm.hidden = !data.done;
      if (cashBtn) {
        cashBtn.disabled = !data.can_cashout;
        cashBtn.textContent = data.can_cashout
          ? `Cash out Ⓜ${fmt(data.cashout_value)} (${data.mult.toFixed(2)}×)`
          : 'Reveal a safe tile to cash out';
      }
      syncCash(data.balance_from, data.balance, data.slots_cash);
    };

    if (startForm) {
      startForm.addEventListener('submit', async e => {
        e.preventDefault();
        if (busy) return;
        busy = true;
        try {
          const res = await (await fetch(startForm.action, {
            method: 'POST', body: new FormData(startForm), headers: { 'X-Requested-With': 'fetch' },
          })).json();
          if (!res || !res.ok) {
            resultEl.className = 'slot-result down';
            resultEl.textContent = (res && res.error) || 'Could not start Mines.';
          } else {
            renderMines(res);
          }
        } catch (_) { startForm.submit(); }
        finally { busy = false; }
      });
    }

    if (grid) {
      grid.addEventListener('click', async e => {
        const btn = e.target.closest('[data-mine-tile]');
        if (!btn || btn.disabled || busy || grid.dataset.active !== '1') return;
        busy = true;
        const fd = new FormData();
        fd.append('csrf_token', csrfToken);
        fd.append('tile', btn.dataset.mineTile);
        try {
          const res = await (await fetch(revealUrl, {
            method: 'POST', body: fd, headers: { 'X-Requested-With': 'fetch' },
          })).json();
          if (!res || !res.ok) {
            resultEl.className = 'slot-result down';
            resultEl.textContent = (res && res.error) || 'Could not reveal tile.';
          } else {
            renderMines(res);
          }
        } catch (_) { window.location.reload(); }
        finally { busy = false; }
      });
    }

    if (cashForm) {
      cashForm.addEventListener('submit', async e => {
        e.preventDefault();
        if (busy) return;
        busy = true;
        try {
          const res = await (await fetch(cashForm.action, {
            method: 'POST', body: new FormData(cashForm), headers: { 'X-Requested-With': 'fetch' },
          })).json();
          if (!res || !res.ok) {
            resultEl.className = 'slot-result down';
            resultEl.textContent = (res && res.error) || 'Could not cash out.';
          } else {
            renderMines(res);
          }
        } catch (_) { cashForm.submit(); }
        finally { busy = false; }
      });
    }
  }
})();


// Casino: Hi-Lo card streak interactive controller.
(function setupHiLo() {
  const card = document.getElementById('hilo');
  if (!card) return;
  const cardsEl = card.querySelector('[data-hilo-cards]');
  const resultEl = card.querySelector('[data-hilo-result]');
  const metaEl = card.querySelector('[data-hilo-meta]');
  const playEl = card.querySelector('[data-hilo-play]');
  const optsEl = card.querySelector('[data-hilo-options]');
  const startForm = card.querySelector('[data-hilo-start-form]');
  const cashForm = card.querySelector('[data-hilo-cashout-form]');
  const cashBtn = card.querySelector('[data-hilo-cashout-btn]');
  const csrfToken = card.dataset.csrf;
  const guessUrl = card.dataset.hiloGuessUrl;
  let busy = false;

  const syncBal = updateCasinoBalance;

  const render = data => {
    cardsEl.innerHTML = (data.cards || []).map((c, i, arr) =>
      `<span class="playing-card ${c.red ? 'red' : ''}${i === arr.length - 1 ? ' hilo-cur' : ''}">${escapeHtml(c.rank)}<small>${escapeHtml(c.suit)}</small></span>`
    ).join('');
    if (metaEl) metaEl.textContent = `Bet Ⓜ${fmt(data.bet)} · ${data.mult.toFixed(2)}×`;
    if (resultEl) { resultEl.className = `slot-result ${data.tone}`; resultEl.textContent = data.message; }
    if (playEl) playEl.hidden = !!data.done;
    if (startForm) startForm.hidden = !data.done;
    if (optsEl) {
      optsEl.innerHTML = (data.options || []).map(o => {
        const cls = o.key === 'high' ? 'btn-buy' : (o.key === 'low' ? 'btn-sell' : 'btn-gold');
        return `<button type="button" class="btn ${cls}" data-hilo-choice="${o.key}">${escapeHtml(o.label)} (${o.step_mult.toFixed(2)}×)</button>`;
      }).join('');
    }
    if (cashBtn) {
      cashBtn.disabled = !data.can_cashout;
      cashBtn.textContent = data.can_cashout
        ? `Cash out Ⓜ${fmt(data.cashout_value)} (${data.mult.toFixed(2)}×)`
        : 'Win 1 guess to cash out';
    }
    syncBal(data.balance_from, data.balance, data.slots_cash);
  };

  if (startForm) {
    startForm.addEventListener('submit', async e => {
      e.preventDefault();
      if (busy) return;
      busy = true;
      try {
        const res = await (await fetch(startForm.action, {
          method: 'POST', body: new FormData(startForm), headers: { 'X-Requested-With': 'fetch' },
        })).json();
        if (!res || !res.ok) { resultEl.className = 'slot-result down'; resultEl.textContent = (res && res.error) || 'Could not start Hi-Lo.'; }
        else render(res);
      } catch (_) { startForm.submit(); }
      finally { busy = false; }
    });
  }

  if (optsEl) {
    optsEl.addEventListener('click', async e => {
      const btn = e.target.closest('[data-hilo-choice]');
      if (!btn || busy) return;
      busy = true;
      const fd = new FormData();
      fd.append('csrf_token', csrfToken);
      fd.append('choice', btn.dataset.hiloChoice);
      try {
        const res = await (await fetch(guessUrl, {
          method: 'POST', body: fd, headers: { 'X-Requested-With': 'fetch' },
        })).json();
        if (!res || !res.ok) { resultEl.className = 'slot-result down'; resultEl.textContent = (res && res.error) || 'Could not play guess.'; }
        else render(res);
      } catch (_) { window.location.reload(); }
      finally { busy = false; }
    });
  }

  if (cashForm) {
    cashForm.addEventListener('submit', async e => {
      e.preventDefault();
      if (busy) return;
      busy = true;
      try {
        const res = await (await fetch(cashForm.action, {
          method: 'POST', body: new FormData(cashForm), headers: { 'X-Requested-With': 'fetch' },
        })).json();
        if (!res || !res.ok) { resultEl.className = 'slot-result down'; resultEl.textContent = (res && res.error) || 'Could not cash out.'; }
        else render(res);
      } catch (_) { cashForm.submit(); }
      finally { busy = false; }
    });
  }
})();


// Casino: Tower (Doors) interactive controller.
(function setupTower() {
  const card = document.getElementById('tower');
  if (!card) return;
  const board = card.querySelector('[data-tower-board]');
  const resultEl = card.querySelector('[data-tower-result]');
  const metaEl = card.querySelector('[data-tower-meta]');
  const startForm = card.querySelector('[data-tower-start-form]');
  const cashWrap = card.querySelector('[data-tower-cashout-wrap]');
  const cashForm = card.querySelector('[data-tower-cashout-form]');
  const cashBtn = card.querySelector('[data-tower-cashout-btn]');
  const csrfToken = card.dataset.csrf;
  const pickUrl = card.dataset.towerPickUrl;
  let busy = false;

  const syncBal = updateCasinoBalance;

  const render = data => {
    board.dataset.active = data.done ? '0' : '1';
    board.querySelectorAll('[data-tower-row]').forEach(rowEl => {
      const r = parseInt(rowEl.dataset.towerRow, 10);
      const isCur = !data.done && data.row === r;
      rowEl.classList.toggle('current', isCur);
      rowEl.classList.toggle('cleared', data.row > r);
      const picked = r < (data.picks || []).length ? data.picks[r] : null;
      const bombs = new Set((data.done && data.rows && data.rows[r]) || []);
      rowEl.querySelectorAll('[data-tower-door]').forEach(btn => {
        const d = parseInt(btn.dataset.towerDoor, 10);
        const isHit = data.done && data.hit && data.hit[0] === r && data.hit[1] === d;
        const isBomb = bombs.has(d);
        const isSafe = picked === d && !isHit;
        btn.className = 'tower-door';
        if (isHit) { btn.classList.add('boom'); btn.textContent = '💥'; }
        else if (isBomb) { btn.classList.add('bomb'); btn.textContent = '💣'; }
        else if (isSafe) { btn.classList.add('safe'); btn.textContent = '🚪✓'; }
        else { btn.textContent = '🚪'; }
        btn.disabled = !isCur;
      });
    });
    if (metaEl) metaEl.textContent = `Bet Ⓜ${fmt(data.bet)} · ${data.mode[0].toUpperCase() + data.mode.slice(1)}`;
    if (resultEl) { resultEl.className = `slot-result ${data.tone}`; resultEl.textContent = data.message; }
    if (cashWrap) cashWrap.hidden = !!data.done;
    if (startForm) startForm.hidden = !data.done;
    if (cashBtn) {
      cashBtn.disabled = !data.can_cashout;
      cashBtn.textContent = data.can_cashout
        ? `Cash out Ⓜ${fmt(data.cashout_value)} (${data.mult}×)`
        : 'Clear row 1 to cash out';
    }
    syncBal(data.balance_from, data.balance, data.slots_cash);
  };

  if (startForm) {
    startForm.addEventListener('submit', async e => {
      e.preventDefault();
      if (busy) return;
      busy = true;
      try {
        const res = await (await fetch(startForm.action, {
          method: 'POST', body: new FormData(startForm), headers: { 'X-Requested-With': 'fetch' },
        })).json();
        if (!res || !res.ok) { resultEl.className = 'slot-result down'; resultEl.textContent = (res && res.error) || 'Could not start Tower.'; }
        else render(res);
      } catch (_) { startForm.submit(); }
      finally { busy = false; }
    });
  }

  if (board) {
    board.addEventListener('click', async e => {
      const btn = e.target.closest('[data-tower-door]');
      if (!btn || btn.disabled || busy || board.dataset.active !== '1') return;
      busy = true;
      const fd = new FormData();
      fd.append('csrf_token', csrfToken);
      fd.append('door', btn.dataset.towerDoor);
      try {
        const res = await (await fetch(pickUrl, {
          method: 'POST', body: fd, headers: { 'X-Requested-With': 'fetch' },
        })).json();
        if (!res || !res.ok) { resultEl.className = 'slot-result down'; resultEl.textContent = (res && res.error) || 'Could not pick door.'; }
        else render(res);
      } catch (_) { window.location.reload(); }
      finally { busy = false; }
    });
  }

  if (cashForm) {
    cashForm.addEventListener('submit', async e => {
      e.preventDefault();
      if (busy) return;
      busy = true;
      try {
        const res = await (await fetch(cashForm.action, {
          method: 'POST', body: new FormData(cashForm), headers: { 'X-Requested-With': 'fetch' },
        })).json();
        if (!res || !res.ok) { resultEl.className = 'slot-result down'; resultEl.textContent = (res && res.error) || 'Could not cash out.'; }
        else render(res);
      } catch (_) { cashForm.submit(); }
      finally { busy = false; }
    });
  }
})();

// Bracket picks: choosing a winner sends that team into its next game; changing an earlier pick clears later picks
// that depended on it. The server checks the same rules when the bracket is saved (brackets.clean_picks).
(function setupBracket() {
  const form = document.querySelector('[data-bracket-form]');
  const dataEl = document.getElementById('bracket-data');
  if (!form || !dataEl) return;
  const data = JSON.parse(dataEl.textContent);
  const progress = form.querySelector('[data-bracket-progress]');
  const picked = gid => {
    const g = data.games[gid];
    if (g.bye !== null) return g.bye;
    const r = form.querySelector(`input[name="g${gid}"]:checked`);
    return r && r.value !== '' ? Number(r.value) : null;
  };
  function refresh() {
    let made = 0, total = 0;
    data.games.forEach(g => {
      if (g.bye !== null) return;
      total++;
      const teams = g.feed ? g.feed.map(picked) : g.teams;
      [0, 1].forEach(k => {
        const input = form.querySelector(`input[name="g${g.id}"][data-k="${k}"]`);
        if (!input) return;
        const t = teams[k], label = input.closest('label');
        const want = t === null ? '' : String(t);
        if (input.value !== want) { input.checked = false; input.value = want; }
        input.disabled = t === null;
        label.querySelector('.bk-seed').textContent = t === null ? '' : t + 1;
        label.querySelector('.bk-name').textContent = t === null ? 'TBD' : data.teams[t];
      });
      if (picked(g.id) !== null) made++;
    });
    if (progress) progress.textContent = `${made} of ${total} games picked`;
  }
  form.addEventListener('change', e => { if (e.target.matches('input[type=radio]')) refresh(); });
  refresh();
})();

// Jobs & Careers live shift arena (Quant 2m sprint, Doctor 1m ER triage, SWE 1h Slack pings).
(function setupJobsArena() {
  const arena = document.getElementById('job-arena');
  if (!arena) return;
  const career = arena.dataset.career;
  const csrf = arena.dataset.csrf;
  const actionUrl = arena.dataset.actionUrl;
  const finishUrl = arena.dataset.finishUrl;
  const blurUrl = arena.dataset.blurUrl;
  const duration = parseFloat(arena.dataset.duration) || 60;
  const startWall = Date.now() - (parseFloat(arena.dataset.elapsed) || 0) * 1000;
  let state = JSON.parse(arena.dataset.state || '{}');
  let finished = false;
  const timerEl = document.getElementById('job-timer');
  const origTitle = document.title;

  // Silent tab-switch / focus-loss tracking for timed shifts (Quant & Doctor); admin-visible only, zero deduction.
  if (blurUrl && (career === 'quant' || career === 'doctor')) {
    let lastBlurMs = 0;
    const reportBlur = () => {
      if (finished) return;
      const now = Date.now();
      if (now - lastBlurMs < 1500) return;
      lastBlurMs = now;
      const fd = new FormData();
      fd.append('csrf_token', csrf);
      try {
        fetch(blurUrl, { method: 'POST', body: fd, keepalive: true, headers: { 'X-Requested-With': 'fetch' } });
      } catch (_) {}
    };
    window.addEventListener('blur', reportBlur);
    document.addEventListener('visibilitychange', () => {
      if (document.visibilityState === 'hidden') reportBlur();
    });
  }

  const elapsedNow = () => Math.max(0, (Date.now() - startWall) / 1000);
  const fmtClock = sec => {
    const s = Math.max(0, Math.ceil(sec));
    const m = Math.floor(s / 60), r = s % 60;
    return `${String(m).padStart(2, '0')}:${String(r).padStart(2, '0')}`;
  };

  async function autoFinish() {
    if (finished) return;
    finished = true;
    document.title = origTitle;
    const fd = new FormData();
    fd.append('csrf_token', csrf);
    try {
      await fetch(finishUrl, { method: 'POST', body: fd, headers: { 'X-Requested-With': 'fetch' } });
    } catch (_) {}
    window.location.reload();
  }

  function pingBeep() {
    try {
      const ctx = new (window.AudioContext || window.webkitAudioContext)();
      const osc = ctx.createOscillator(), g = ctx.createGain();
      osc.type = 'sine'; osc.frequency.value = 740;
      g.gain.setValueAtTime(0.08, ctx.currentTime);
      g.gain.exponentialRampToValueAtTime(0.001, ctx.currentTime + 0.25);
      osc.connect(g); g.connect(ctx.destination);
      osc.start(); osc.stop(ctx.currentTime + 0.26);
    } catch (_) {}
  }

  if (career === 'quant') {
    const qForm = document.getElementById('q-form');
    const qInput = document.getElementById('q-input');
    const qPrompt = document.getElementById('q-prompt');
    const qFeedback = document.getElementById('q-feedback');
    const qScore = document.getElementById('q-score');
    const qWrong = document.getElementById('q-wrong');
    const qStreak = document.getElementById('q-streak');
    const qFast = document.getElementById('q-fast');
    const qSkip = document.getElementById('q-skip');
    let busy = false;
    if (qPrompt) {
      qPrompt.addEventListener('copy', e => {
        e.preventDefault();
        if (qFeedback) {
          qFeedback.className = 'small down';
          qFeedback.textContent = 'Copying questions is disabled during Quant shifts.';
        }
      });
    }
    if (qInput) {
      qInput.addEventListener('paste', e => {
        e.preventDefault();
        if (qFeedback) {
          qFeedback.className = 'small down';
          qFeedback.textContent = 'Paste is disabled during Quant shifts — mental math only!';
        }
      });
    }
    async function submitQuant(skip) {
      if (busy || finished) return;
      const val = qInput.value.trim();
      if (!skip && !val) return;
      busy = true;
      const fd = new FormData();
      fd.append('csrf_token', csrf);
      if (skip) fd.append('skip', '1');
      else fd.append('answer', val);
      try {
        const res = await (await fetch(actionUrl, {
          method: 'POST', body: fd, headers: { 'X-Requested-With': 'fetch' },
        })).json();
        if (res.finished) { window.location.reload(); return; }
        if (res.ok) {
          qScore.textContent = Number.isInteger(res.score) ? res.score : res.score.toFixed(1);
          qWrong.textContent = res.wrong;
          qStreak.textContent = res.streak;
          if (qFast && typeof res.fast_solves === 'number') qFast.textContent = res.fast_solves;
          qPrompt.textContent = res.next_prompt.prompt;
          if (qSkip) qSkip.hidden = (res.attempt !== 2);
          if (res.outcome === 'retry') {
            qFeedback.className = 'small down';
            qFeedback.textContent = '✗ Not quite — 2nd attempt! Get it right for +0.5 accuracy back, or Skip (no extra penalty).';
          } else if (res.outcome === 'recovered') {
            qFeedback.className = 'small up';
            qFeedback.textContent = `✓ Recovered (+0.5 credit)! (${res.next_prompt.hint})`;
          } else if (res.outcome === 'correct') {
            qFeedback.className = 'small up';
            qFeedback.textContent = res.fast
              ? `⚡ Fast solve (+Ⓜ10)! (${res.next_prompt.hint})`
              : `✓ Correct! (${res.next_prompt.hint})`;
          } else {
            qFeedback.className = 'small down';
            qFeedback.textContent = `${res.outcome === 'skipped' ? '⏭ Skipped' : '✗ Wrong'} — answer was ${res.expected}. Next: ${res.next_prompt.hint}`;
          }
          qInput.value = '';
          qInput.focus();
        }
      } catch (_) {}
      finally { busy = false; }
    }
    if (qForm) {
      qForm.addEventListener('submit', e => { e.preventDefault(); submitQuant(false); });
    }
    if (qSkip) {
      qSkip.addEventListener('click', () => submitQuant(true));
    }
  }

  if (career === 'doctor') {
    const grid = document.getElementById('er-grid');
    const savedEl = document.getElementById('er-saved');
    const cbEl = document.getElementById('er-cb');
    const statusEl = document.getElementById('er-status');
    const TREATS = [
      { key: 'oxygen', label: '💨 Oxygen' },
      { key: 'iv',     label: '💧 IV Drip' },
      { key: 'defib',  label: '⚡ Defib' },
      { key: 'meds',   label: '💊 Rx Meds' },
    ];
    const LABELS = { oxygen: '💨 Needs Oxygen', iv: '💧 Needs IV Drip', defib: '⚡ Needs Defib', meds: '💊 Needs Rx Meds' };
    const SEV_LABELS = { critical: '🔴 CRITICAL', urgent: '🟡 URGENT', stable: '🟢 STABLE' };
    const cardMap = new Map();  // pid -> DOM node (never rebuilt on timer ticks so clicks NEVER drop!)
    let noteEl = null;
    let busy = false;

    function buildCard(p) {
      const el = document.createElement('div');
      el.className = 'er-patient';
      el.dataset.pid = String(p.id);
      el.innerHTML = `
        <div style="display:flex;justify-content:space-between;align-items:center;gap:6px;">
          <span class="small" style="font-weight:800;" data-sev></span>
          <span class="muted small" data-step></span>
        </div>
        <div style="font-weight:700;font-size:.9rem;" data-name></div>
        <div><span class="tag" data-need></span> <span class="muted small" data-sec></span></div>
        <div class="er-bar"><div class="er-bar-fill" data-fill></div></div>
        <div class="er-btns">${TREATS.map(t => `<button type="button" class="btn btn-small btn-ghost" data-treat="${t.key}">${t.label}</button>`).join('')}</div>`;
      el.querySelector('[data-name]').textContent = p.name;
      el.querySelector('[data-sev]').textContent = SEV_LABELS[p.severity] || '🟡 URGENT';
      return el;
    }

    function updateCard(el, p, nowSec) {
      const total = Math.max(1, p.deadline - p.arrive);
      const pct = Math.max(0, Math.min(100, ((p.deadline - nowSec) / total) * 100));
      el.classList.toggle('critical', pct < 35 || p.severity === 'critical');
      el.querySelector('[data-need]').textContent = LABELS[p.need] || p.need;
      el.querySelector('[data-sec]').textContent = `${Math.max(0, p.deadline - nowSec).toFixed(1)}s`;
      el.querySelector('[data-fill]').style.width = `${pct.toFixed(1)}%`;
      const steps = p.steps || [p.need];
      el.querySelector('[data-step]').textContent = steps.length > 1 ? `Step ${(p.step_idx || 0) + 1}/${steps.length}` : '';
    }

    function renderER() {
      const nowSec = elapsedNow();
      const patients = state.patients || [];
      let localCb = 0;
      const visibleIds = new Set();
      const visible = [];
      patients.forEach(p => {
        if (p.status === 'code_blue') { localCb++; return; }
        if (p.status === 'saved') return;
        if (nowSec > p.deadline) { localCb++; return; }
        if (nowSec >= p.arrive) { visibleIds.add(p.id); visible.push(p); }
      });
      const totalCb = Math.max(state.code_blues || 0, localCb);
      cbEl.textContent = totalCb;
      savedEl.textContent = state.saved || 0;
      // Auto-end immediately once Malpractice (2+ Code Blues) is reached
      if (totalCb >= 2 && !finished) { autoFinish(); return; }

      // Remove cards that are no longer active
      for (const [pid, node] of cardMap.entries()) {
        if (!visibleIds.has(pid)) {
          node.remove();
          cardMap.delete(pid);
        }
      }

      if (!visible.length) {
        if (!noteEl) {
          noteEl = document.createElement('div');
          noteEl.className = 'note';
          grid.appendChild(noteEl);
        }
        const nextP = patients.find(p => p.status === 'pending' && p.arrive > nowSec);
        noteEl.textContent = nextP
          ? `Next patient arriving in ${Math.max(1, Math.ceil(nextP.arrive - nowSec))}s…`
          : 'All patients handled! Wrapping up shift…';
        return;
      }
      if (noteEl) { noteEl.remove(); noteEl = null; }

      // Add newly arrived cards and update existing cards in-place (zero DOM teardown!)
      visible.forEach(p => {
        let node = cardMap.get(p.id);
        if (!node) {
          node = buildCard(p);
          cardMap.set(p.id, node);
          grid.appendChild(node);
        }
        updateCard(node, p, nowSec);
      });
    }

    if (grid) {
      grid.addEventListener('click', async e => {
        const btn = e.target.closest('[data-treat]');
        if (!btn || busy || finished) return;
        const card = btn.closest('[data-pid]');
        if (!card) return;
        busy = true;
        const fd = new FormData();
        fd.append('csrf_token', csrf);
        fd.append('patient_id', card.dataset.pid);
        fd.append('treatment', btn.dataset.treat);
        try {
          const res = await (await fetch(actionUrl, {
            method: 'POST', body: fd, headers: { 'X-Requested-With': 'fetch' },
          })).json();
          if (res.finished) { window.location.reload(); return; }
          if (res.ok) {
            state.patients = res.patients;
            state.saved = res.saved;
            state.code_blues = res.code_blues;
            statusEl.className = 'small ' + (res.treated ? 'up' : 'down');
            statusEl.textContent = res.message;
            renderER();
          }
        } catch (_) {}
        finally { busy = false; }
      });
      renderER();
      setInterval(() => { if (!finished) renderER(); }, 150);
    }
  }

  if (career === 'swe') {
    const pingsEl = document.getElementById('swe-pings');
    const waitBox = document.getElementById('swe-wait-box');
    const nextInEl = document.getElementById('swe-next-in');
    const pingBox = document.getElementById('swe-ping-box');
    const headerEl = document.getElementById('swe-ping-header');
    const sentEl = document.getElementById('swe-sentence');
    const sweForm = document.getElementById('swe-form');
    const sweInput = document.getElementById('swe-input');
    const fbEl = document.getElementById('swe-feedback');
    let lastBeeped = -1, currentPingIdx = -1, busy = false;

    if (sweInput) {
      sweInput.addEventListener('paste', e => {
        e.preventDefault();
        fbEl.className = 'small down';
        fbEl.textContent = 'Paste disabled — HR says you have to actually type it!';
      });
    }

    function renderSWE() {
      const el = elapsedNow();
      const pings = state.pings || [];
      let livePing = null, nextPing = null;
      pingsEl.innerHTML = pings.map(p => {
        let cls = '', st = `${p.minute}m`;
        if (p.done) { cls = ' done'; st = `✓ ${p.minute}m`; }
        else if (el >= p.open_sec && el <= p.close_sec) { cls = ' live'; st = `🔔 ${p.minute}m`; livePing = p; }
        else if (el > p.close_sec) { cls = ' missed'; st = `✗ ${p.minute}m`; }
        else if (!nextPing) { nextPing = p; }
        return `<div class="swe-ping-dot${cls}">Ping ${p.index + 1}<br>${st}</div>`;
      }).join('');

      if (livePing) {
        waitBox.hidden = true;
        pingBox.hidden = false;
        const left = Math.max(0, Math.ceil(livePing.close_sec - el));
        headerEl.textContent = `🔔 Slack Ping #${livePing.index + 1} — ${fmtClock(left)} left!`;
        if (currentPingIdx !== livePing.index) {
          currentPingIdx = livePing.index;
          sentEl.textContent = livePing.sentence;
          sweInput.value = '';
          if (lastBeeped !== livePing.index) { lastBeeped = livePing.index; pingBeep(); }
        }
        document.title = `🔔 SLACK PING! (${fmtClock(left)}) · Jobs`;
      } else {
        currentPingIdx = -1;
        pingBox.hidden = true;
        waitBox.hidden = false;
        document.title = origTitle;
        nextInEl.textContent = nextPing
          ? `Ping #${nextPing.index + 1} in ${fmtClock(nextPing.open_sec - el)}`
          : 'All pings finished — shift wraps up at 00:00.';
      }
    }

    if (sweForm) {
      sweForm.addEventListener('submit', async e => {
        e.preventDefault();
        if (busy || finished || currentPingIdx < 0) return;
        busy = true;
        const fd = new FormData();
        fd.append('csrf_token', csrf);
        fd.append('ping_index', String(currentPingIdx));
        fd.append('text', sweInput.value);
        try {
          const res = await (await fetch(actionUrl, {
            method: 'POST', body: fd, headers: { 'X-Requested-With': 'fetch' },
          })).json();
          if (res.finished) { window.location.reload(); return; }
          if (res.ok) {
            state.pings = res.pings;
            state.completed = res.completed;
            fbEl.className = 'small ' + (res.answered ? 'up' : 'down');
            fbEl.textContent = res.message;
            if (res.answered) sweInput.value = '';
            renderSWE();
          }
        } catch (_) {}
        finally { busy = false; }
      });
    }
    renderSWE();
    setInterval(() => { if (!finished) renderSWE(); }, 500);
  }

  function tickClock() {
    const rem = duration - elapsedNow();
    if (timerEl) timerEl.textContent = fmtClock(rem);
    if (rem <= 0 && !finished) autoFinish();
  }
  tickClock();
  setInterval(tickClock, 500);
})();
