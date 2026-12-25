// Small hand-rolled SVG charts with hover tooltips. No dependencies.
const Charts = (() => {
  const NS = 'http://www.w3.org/2000/svg';
  const css = (v) => getComputedStyle(document.documentElement).getPropertyValue(v).trim();
  const el = (name, attrs = {}, parent) => {
    const e = document.createElementNS(NS, name);
    for (const [k, v] of Object.entries(attrs)) e.setAttribute(k, v);
    if (parent) parent.appendChild(e);
    return e;
  };
  const fmtDate = (d) => new Date(d + (d.length === 10 ? 'T12:00:00' : '')).toLocaleDateString('en-GB', { day: 'numeric', month: 'short' });
  const niceTicks = (lo, hi, n = 5) => {
    const step0 = (hi - lo) / n;
    const mag = Math.pow(10, Math.floor(Math.log10(step0)));
    const step = [1, 2, 2.5, 5, 10].map((m) => m * mag).find((s) => s >= step0) || step0;
    const out = [];
    for (let v = Math.ceil(lo / step) * step; v <= hi + 1e-9; v += step) out.push(+v.toFixed(6));
    return out;
  };

  function frame(container, pad) {
    container.innerHTML = '';
    const w = container.clientWidth, h = container.clientHeight;
    const svg = el('svg', { width: w, height: h, role: 'img' }, container);
    const tip = document.createElement('div');
    tip.className = 'tip';
    tip.hidden = true;
    container.appendChild(tip);
    return { svg, tip, w, h, iw: w - pad.l - pad.r, ih: h - pad.t - pad.b };
  }

  function yAxis(svg, ticks, y, pad, w, fmt) {
    const g = el('g', { class: 'grid' }, svg);
    const a = el('g', { class: 'axis' }, svg);
    ticks.forEach((t) => {
      el('line', { x1: pad.l, x2: w - pad.r, y1: y(t), y2: y(t) }, g);
      const tx = el('text', { x: pad.l - 8, y: y(t) + 4, 'text-anchor': 'end' }, a);
      tx.textContent = fmt(t);
    });
  }

  function xLabels(svg, items, x, y0, fmt, count = 5) {
    const a = el('g', { class: 'axis' }, svg);
    const n = items.length;
    const idx = n <= count ? items.map((_, i) => i) : Array.from({ length: count }, (_, i) => Math.round((i * (n - 1)) / (count - 1)));
    idx.forEach((i, k) => {
      const tx = el('text', { x: x(i), y: y0 + 18, 'text-anchor': k === 0 ? 'start' : k === idx.length - 1 ? 'end' : 'middle' }, a);
      tx.textContent = fmt(items[i]);
    });
  }

  function hover(container, svg, tip, pad, h, n, x, show) {
    const line = el('line', { y1: pad.t, y2: h - pad.b, stroke: css('--faint'), 'stroke-dasharray': '3 3', visibility: 'hidden' }, svg);
    const hit = el('rect', { x: pad.l, y: pad.t, width: Math.max(0, x(n - 1) - pad.l + 10), height: h - pad.t - pad.b, fill: 'transparent' }, svg);
    const move = (ev) => {
      const r = svg.getBoundingClientRect();
      const px = (ev.touches ? ev.touches[0].clientX : ev.clientX) - r.left;
      let best = 0, bd = Infinity;
      for (let i = 0; i < n; i++) { const d = Math.abs(x(i) - px); if (d < bd) { bd = d; best = i; } }
      const res = show(best);
      if (!res) return;
      line.setAttribute('x1', x(best)); line.setAttribute('x2', x(best)); line.setAttribute('visibility', 'visible');
      tip.innerHTML = res.html; tip.hidden = false;
      tip.style.left = Math.min(Math.max(x(best), 70), container.clientWidth - 70) + 'px';
      tip.style.top = res.y + 'px';
    };
    hit.addEventListener('pointermove', move);
    hit.addEventListener('pointerdown', move);
    hit.addEventListener('pointerleave', () => { tip.hidden = true; line.setAttribute('visibility', 'hidden'); });
  }

  // Forecast line with 80% band against official highs.
  function forecastChart(container) {
    const data = JSON.parse(container.dataset.series || '[]');
    const unit = container.dataset.unit || '';
    const draw = () => {
      if (data.length < 2) { container.innerHTML = '<p class="empty">Not enough history yet.</p>'; return; }
      const pad = { l: 40, r: 10, t: 12, b: 28 };
      const { svg, tip, w, h, iw, ih } = frame(container, pad);
      const vals = data.flatMap((d) => [d.actual, d.lo, d.hi]).filter((v) => v !== null);
      let lo = Math.min(...vals), hi = Math.max(...vals);
      const padv = (hi - lo) * 0.08 || 2; lo -= padv; hi += padv;
      const x = (i) => pad.l + (i / (data.length - 1)) * iw;
      const y = (v) => pad.t + (1 - (v - lo) / (hi - lo)) * ih;
      yAxis(svg, niceTicks(lo, hi, 5), y, pad, w, (t) => `${t}°`);
      xLabels(svg, data.map((d) => d.date), x, h - pad.b, fmtDate);
      // band and line, broken where a forecast is missing
      const segs = []; let cur = [];
      data.forEach((d, i) => { if (d.forecast === null) { if (cur.length) segs.push(cur); cur = []; } else cur.push(i); });
      if (cur.length) segs.push(cur);
      segs.forEach((s) => {
        const top = s.map((i) => `${x(i)},${y(data[i].hi)}`).join(' L');
        const bot = s.slice().reverse().map((i) => `${x(i)},${y(data[i].lo)}`).join(' L');
        el('path', { d: `M${top} L${bot} Z`, fill: css('--model-soft') }, svg);
        el('path', { d: 'M' + s.map((i) => `${x(i)},${y(data[i].forecast)}`).join(' L'), fill: 'none', stroke: css('--model'), 'stroke-width': 2, 'stroke-linejoin': 'round' }, svg);
      });
      data.forEach((d, i) => { if (d.actual !== null) el('circle', { cx: x(i), cy: y(d.actual), r: 3.2, fill: css('--ink'), stroke: css('--card'), 'stroke-width': 1.5 }, svg); });
      hover(container, svg, tip, pad, h, data.length, x, (i) => {
        const d = data[i];
        const parts = [`<b>${fmtDate(d.date)}</b>`];
        if (d.forecast !== null) parts.push(`Forecast ${Math.round(d.forecast)}°${unit} (${Math.round(d.lo)}–${Math.round(d.hi)}°)`);
        if (d.actual !== null) parts.push(`Official ${d.actual}°${unit}`);
        return { html: parts.join('<br>'), y: y(d.actual ?? d.forecast) - 8 };
      });
    };
    draw();
    new ResizeObserver(draw).observe(container);
  }

  // Reliability diagram: predicted probability vs how often it happened.
  function reliability(container) {
    const pts = JSON.parse(container.dataset.points || '[]');
    const draw = () => {
      if (!pts.length) { container.innerHTML = '<p class="empty">Not enough predictions yet.</p>'; return; }
      const pad = { l: 44, r: 12, t: 10, b: 36 };
      const { svg, tip, w, h, iw, ih } = frame(container, pad);
      const maxv = Math.min(1, Math.max(0.5, ...pts.map((p) => Math.max(p.predicted, p.observed))) + 0.05);
      const x = (v) => pad.l + (v / maxv) * iw, y = (v) => pad.t + (1 - v / maxv) * ih;
      const ticks = niceTicks(0, maxv, 4);
      yAxis(svg, ticks, y, pad, w, (t) => `${Math.round(t * 100)}%`);
      const a = el('g', { class: 'axis' }, svg);
      ticks.forEach((t) => { const tx = el('text', { x: x(t), y: h - pad.b + 18, 'text-anchor': 'middle' }, a); tx.textContent = `${Math.round(t * 100)}%`; });
      const lab = el('text', { x: pad.l + iw / 2, y: h - 2, 'text-anchor': 'middle' }, a); lab.textContent = 'What we predicted';
      el('line', { x1: x(0), y1: y(0), x2: x(maxv), y2: y(maxv), stroke: css('--faint'), 'stroke-dasharray': '4 4' }, svg);
      el('path', { d: 'M' + pts.map((p) => `${x(p.predicted)},${y(p.observed)}`).join(' L'), fill: 'none', stroke: css('--model'), 'stroke-width': 2 }, svg);
      pts.forEach((p) => {
        const c = el('circle', { cx: x(p.predicted), cy: y(p.observed), r: 6, fill: css('--model'), stroke: css('--card'), 'stroke-width': 2 }, svg);
        c.addEventListener('pointerenter', () => {
          tip.innerHTML = `Predicted ${Math.round(p.predicted * 100)}%<br>Happened ${Math.round(p.observed * 100)}%<br><small style="color:#cbd5e1">${p.n.toLocaleString()} predictions</small>`;
          tip.hidden = false; tip.style.left = x(p.predicted) + 'px'; tip.style.top = y(p.observed) - 10 + 'px';
        });
        c.addEventListener('pointerleave', () => { tip.hidden = true; });
      });
    };
    draw();
    new ResizeObserver(draw).observe(container);
  }

  function simpleLine(container, pts, { fmtY, fmtX, base, color, label }) {
    const draw = () => {
      if (pts.length < 2) return;
      const pad = { l: 56, r: 10, t: 12, b: 28 };
      const { svg, tip, w, h, iw, ih } = frame(container, pad);
      const vals = pts.map((p) => p.v).concat(base !== undefined ? [base] : []);
      let lo = Math.min(...vals), hi = Math.max(...vals);
      const pv = (hi - lo) * 0.1 || Math.abs(hi) * 0.05 || 1; lo -= pv; hi += pv;
      const x = (i) => pad.l + (i / (pts.length - 1)) * iw, y = (v) => pad.t + (1 - (v - lo) / (hi - lo)) * ih;
      yAxis(svg, niceTicks(lo, hi, 4), y, pad, w, fmtY);
      xLabels(svg, pts.map((p) => p.t), x, h - pad.b, fmtX, 4);
      if (base !== undefined) el('line', { x1: pad.l, x2: w - pad.r, y1: y(base), y2: y(base), stroke: css('--faint'), 'stroke-dasharray': '4 4' }, svg);
      el('path', { d: 'M' + pts.map((p, i) => `${x(i)},${y(p.v)}`).join(' L'), fill: 'none', stroke: color, 'stroke-width': 2, 'stroke-linejoin': 'round' }, svg);
      pts.forEach((p, i) => el('circle', { cx: x(i), cy: y(p.v), r: pts.length < 30 ? 3.5 : 0, fill: color }, svg));
      hover(container, svg, tip, pad, h, pts.length, x, (i) => ({ html: `<b>${fmtX(pts[i].t)}</b><br>${label(pts[i])}`, y: y(pts[i].v) - 8 }));
    };
    draw();
    new ResizeObserver(draw).observe(container);
  }

  function history(container) {
    const pts = JSON.parse(container.dataset.points || '[]').map((p) => ({ t: p.date, v: p.crps, algo: p.algo }));
    simpleLine(container, pts, { fmtY: (v) => v.toFixed(2), fmtX: fmtDate, color: css('--model'),
      label: (p) => `Quality score ${p.v.toFixed(3)}<br>${p.algo.replace('_', ' ')}` });
  }

  function bankroll(container) {
    const pts = JSON.parse(container.dataset.points || '[]');
    const start = Number(container.dataset.start);
    const money = (v) => '$' + v.toLocaleString('en-US', { maximumFractionDigits: 0 });
    simpleLine(container, pts.map((p) => ({ t: p.t, v: p.v })), { fmtY: money, fmtX: (t) => fmtDate(t.slice(0, 10)),
      base: start, color: css('--ink'), label: (p) => money(p.v) });
  }

  return { forecastChart, reliability, history, bankroll };
})();
