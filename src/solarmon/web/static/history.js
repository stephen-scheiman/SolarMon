/* SolarMon history screens: History (time-aligned charts), Energy (daily), Events (log).
   Hand-drawn SVG, no libraries. Uses helpers from app.js ($, SVG_NS, power, powerText, num, setText). */
"use strict";

const H = {
  view: "live",
  range: "24h",
  custom: null, // {from: Date, to: Date} when zoomed or moved
  data: null,
  charts: [],
  hoverI: null,
  energyDays: 30,
  energy: null,
  ev: { rows: [], loading: false, more: false, filters: {} },
  loaded: {},
};

const COLORS = {
  solar: "var(--solar)", solar2: "var(--orange)", battery: "var(--battery)", ac: "var(--ac)",
  gen: "var(--gen)", danger: "var(--danger)", warn: "var(--warn)", muted: "var(--muted)", sun: "var(--sun)",
};
const CC_COLORS = [COLORS.solar, COLORS.solar2, "#eab308", "#fb923c"];
const MODE_COLORS = {
  Bulk: COLORS.solar, Absorb: COLORS.solar2, Float: COLORS.battery, Equalize: COLORS.gen, Silent: null,
  "Inverter On": COLORS.ac, Charge: COLORS.solar, "Pass-through": COLORS.gen, Support: COLORS.ac,
  Search: null, "Inverter Off": null, "Charger Off": null,
};

function el(tag, attrs = {}, ...kids) {
  const ns = ["svg", "path", "line", "rect", "text", "g", "circle", "polyline", "pattern", "defs", "title"].includes(tag);
  const e = ns ? document.createElementNS(SVG_NS, tag) : document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (v === null || v === undefined || v === false) continue;
    if (k === "class") e.setAttribute("class", v);
    else if (k === "text") e.textContent = v;
    else if (k.startsWith("on")) e.addEventListener(k.slice(2), v);
    else e.setAttribute(k, v);
  }
  for (const k of kids) if (k !== null && k !== undefined) e.append(k);
  return e;
}

async function getJSON(url) {
  const r = await fetch(url);
  if (!r.ok) {
    let msg = r.statusText;
    try { msg = (await r.json()).detail || msg; } catch (_) { /* not json */ }
    throw new Error(msg);
  }
  return r.json();
}

// ------------------------------------------------------------- formatting
const DAY_MS = 86400000;
function fmtTime(ms, spanMs) {
  const d = new Date(ms);
  if (spanMs <= 2 * DAY_MS) return d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
  if (spanMs <= 14 * DAY_MS) return d.toLocaleDateString([], { weekday: "short", day: "numeric" }) + " " + d.toLocaleTimeString([], { hour: "2-digit" });
  return d.toLocaleDateString([], { month: "short", day: "numeric" });
}
function fmtFull(ms) {
  return new Date(ms).toLocaleString([], { weekday: "short", month: "short", day: "numeric", hour: "2-digit", minute: "2-digit", second: "2-digit" });
}
function fmtDuration(s) {
  if (s === null || s === undefined) return "";
  s = Math.round(s);
  if (s < 60) return `${s} s`;
  if (s < 3600) return `${Math.floor(s / 60)} min ${s % 60 ? (s % 60) + " s" : ""}`.trim();
  const h = Math.floor(s / 3600), m = Math.round((s % 3600) / 60);
  if (h < 48) return m ? `${h} h ${m} min` : `${h} h`;
  return `${Math.round(h / 24)} days`;
}
function fmtDay(iso, opts = { weekday: "short", month: "short", day: "numeric" }) {
  const [y, m, d] = iso.split("-").map(Number);
  return new Date(y, m - 1, d).toLocaleDateString([], opts);
}
function kwh(v, d = 1) { return v === null || v === undefined ? "–" : `${Number(v).toFixed(d)} kWh`; }

function niceTicks(lo, hi, count = 4) {
  if (!(hi > lo)) { hi = lo + 1; }
  const raw = (hi - lo) / count;
  const mag = Math.pow(10, Math.floor(Math.log10(raw)));
  const step = [1, 2, 2.5, 5, 10].map((m) => m * mag).find((s) => s >= raw) || raw;
  const start = Math.ceil(lo / step) * step;
  const out = [];
  for (let v = start; v <= hi + step * 1e-9; v += step) out.push(+v.toFixed(10));
  return out;
}
const TIME_STEPS = [60, 300, 900, 1800, 3600, 3 * 3600, 6 * 3600, 12 * 3600, 86400, 2 * 86400, 7 * 86400, 14 * 86400].map((s) => s * 1000);
function timeTicks(t0, t1, width) {
  const want = Math.max(2, Math.floor(width / 110));
  const step = TIME_STEPS.find((s) => (t1 - t0) / s <= want) || TIME_STEPS[TIME_STEPS.length - 1];
  // align to local midnight for day steps, to the hour otherwise
  const first = new Date(t0);
  if (step >= DAY_MS) first.setHours(0, 0, 0, 0);
  else first.setMinutes(0, 0, 0);
  const out = [];
  for (let t = first.getTime(); t <= t1; t += step) if (t >= t0) out.push(t);
  // DST-safe-ish: day steps by date
  if (step >= DAY_MS) {
    out.length = 0;
    const d = new Date(first);
    while (d.getTime() <= t1) {
      if (d.getTime() >= t0) out.push(d.getTime());
      d.setDate(d.getDate() + step / DAY_MS);
    }
  }
  return out;
}

// ------------------------------------------------------------ line chart
const PAD = { l: 92, r: 14, t: 8, b: 22 }; // same left margin everywhere so the charts line up

function lineChart(box, cfg) {
  // cfg: {title, unit, fmt, series:[{name, values, color, width, area}], min, max, zero, height}
  const chart = { cfg, box, svg: null, x: null, legendEls: [] };
  const head = el("div", { class: "chart-head" }, el("span", { class: "kicker", text: cfg.title }));
  const legend = el("div", { class: "legend" });
  for (const s of cfg.series) {
    const val = el("strong", { text: "–" });
    legend.append(el("span", { class: "lg" }, el("i", { style: `background:${s.color}` }), `${s.name} `, val));
    chart.legendEls.push(val);
  }
  head.append(legend);
  const plot = el("div", { class: "plot" });
  box.append(el("section", { class: "chart card" }, head, plot));
  chart.plot = plot;
  chart.draw = () => drawLine(chart);
  chart.hover = (i) => hoverLine(chart, i);
  return chart;
}

function xScale(chart, w) {
  const t = H.data.t, step = H.data.step_s * 1000;
  const t0 = t[0] * 1000, t1 = t[t.length - 1] * 1000 + step;
  return { t0, t1, f: (ms) => PAD.l + ((ms - t0) / (t1 - t0)) * (w - PAD.l - PAD.r) };
}

function drawLine(chart) {
  const { cfg, plot } = chart;
  const w = Math.max(320, plot.clientWidth), h = cfg.height || 150;
  const d = H.data, step = d.step_s * 1000, n = d.t.length;
  const x = xScale(chart, w);
  chart.x = x; chart.w = w; chart.h = h;
  let lo = cfg.min ?? Infinity, hi = cfg.max ?? -Infinity;
  for (const s of cfg.series) for (const v of s.values) if (v !== null) { if (cfg.min === undefined) lo = Math.min(lo, v); if (cfg.max === undefined) hi = Math.max(hi, v); }
  if (!isFinite(lo) || !isFinite(hi)) { lo = cfg.min ?? 0; hi = cfg.max ?? 1; }
  if (cfg.zero) { lo = Math.min(lo, 0); hi = Math.max(hi, 0); }
  if (hi - lo < (cfg.minSpan || 1e-9)) { const mid = (hi + lo) / 2; lo = mid - (cfg.minSpan || 1) / 2; hi = mid + (cfg.minSpan || 1) / 2; }
  const ticks = niceTicks(lo, hi);
  lo = Math.min(lo, ticks[0]); hi = Math.max(hi, ticks[ticks.length - 1]);
  const y = (v) => PAD.t + (1 - (v - lo) / (hi - lo)) * (h - PAD.t - PAD.b);
  chart.y = y;
  const svg = el("svg", { viewBox: `0 0 ${w} ${h}`, width: w, height: h, class: "lc" });
  // grid + y labels
  for (const tv of ticks) {
    svg.append(el("line", { x1: PAD.l, x2: w - PAD.r, y1: y(tv), y2: y(tv), class: tv === 0 && cfg.zero ? "zero" : "grid" }));
    svg.append(el("text", { x: PAD.l - 6, y: y(tv), class: "yl", text: (cfg.tick || cfg.fmt)(tv) }));
  }
  for (const tm of timeTicks(x.t0, x.t1, w)) {
    svg.append(el("line", { x1: x.f(tm), x2: x.f(tm), y1: PAD.t, y2: h - PAD.b, class: "grid v" }));
    svg.append(el("text", { x: x.f(tm), y: h - 6, class: "xl", text: fmtTime(tm, x.t1 - x.t0) }));
  }
  // gaps (no data)
  for (const [a, b] of d.bands.gaps) {
    svg.append(el("rect", { x: x.f(a * 1000), y: PAD.t, width: Math.max(1, x.f(b * 1000) - x.f(a * 1000)), height: h - PAD.t - PAD.b, class: "gap" }));
  }
  // series
  for (const s of cfg.series) {
    if (s.legendOnly) continue;
    let path = "", area = "", open = false, startX = 0, lastX = 0;
    const base = y(Math.max(lo, Math.min(hi, 0)));
    for (let i = 0; i < n; i++) {
      const v = s.values[i];
      const px = x.f(d.t[i] * 1000 + step / 2);
      if (v === null) {
        if (open && s.area) area += `L${lastX.toFixed(1)},${base.toFixed(1)}L${startX.toFixed(1)},${base.toFixed(1)}Z`;
        open = false;
        continue;
      }
      const py = y(v);
      if (!open) { path += `M${px.toFixed(1)},${py.toFixed(1)}`; area += `M${px.toFixed(1)},${py.toFixed(1)}`; startX = px; open = true; }
      else { path += `L${px.toFixed(1)},${py.toFixed(1)}`; area += `L${px.toFixed(1)},${py.toFixed(1)}`; }
      lastX = px;
    }
    if (open && s.area) area += `L${lastX.toFixed(1)},${base.toFixed(1)}L${startX.toFixed(1)},${base.toFixed(1)}Z`;
    if (s.area && area) svg.append(el("path", { d: area, class: "area", style: `fill:${s.color}` }));
    svg.append(el("path", { d: path, class: "ln", style: `stroke:${s.color};stroke-width:${s.width || 1.6}` }));
  }
  chart.cross = el("line", { y1: PAD.t, y2: h - PAD.b, class: "cross", visibility: "hidden" });
  chart.dots = cfg.series.map((s) => el("circle", { r: 3.2, class: "dot", style: `fill:${s.color}`, visibility: "hidden" }));
  chart.sel = el("rect", { y: PAD.t, height: h - PAD.t - PAD.b, class: "sel", visibility: "hidden" });
  svg.append(chart.cross, ...chart.dots, chart.sel);
  attachPointer(chart, svg);
  plot.replaceChildren(svg);
  chart.svg = svg;
  hoverLine(chart, H.hoverI);
}

function hoverLine(chart, i) {
  const { cfg } = chart;
  const n = H.data ? H.data.t.length : 0;
  const idx = i === null || i === undefined ? lastIndex(cfg.series, n) : i;
  cfg.series.forEach((s, k) => {
    if (s.legendOnly) { setText(chart.legendEls[k], (idx === null ? null : s.legendOnly[idx]) ?? "–"); return; }
    const v = idx === null ? null : s.values[idx];
    setText(chart.legendEls[k], v === null || v === undefined ? "–" : cfg.fmt(v));
    const dot = chart.dots && chart.dots[k];
    if (dot) {
      if (i === null || i === undefined || v === null || v === undefined) dot.setAttribute("visibility", "hidden");
      else {
        dot.setAttribute("cx", chart.x.f(H.data.t[i] * 1000 + H.data.step_s * 500));
        dot.setAttribute("cy", chart.y(v));
        dot.setAttribute("visibility", "visible");
      }
    }
  });
  if (chart.cross) {
    if (i === null || i === undefined) chart.cross.setAttribute("visibility", "hidden");
    else {
      const px = chart.x.f(H.data.t[i] * 1000 + H.data.step_s * 500);
      chart.cross.setAttribute("x1", px); chart.cross.setAttribute("x2", px);
      chart.cross.setAttribute("visibility", "visible");
    }
  }
}
function lastIndex(series, n) {
  for (let i = n - 1; i >= 0; i--) if (series.some((s) => !s.legendOnly && s.values[i] !== null && s.values[i] !== undefined)) return i;
  return null;
}

// ------------------------------------------------------- timeline bands
function bandChart(box, rows) {
  const chart = { box, rows };
  const head = el("div", { class: "chart-head" }, el("span", { class: "kicker", text: "Timeline" }));
  chart.info = el("div", { class: "legend" });
  head.append(chart.info);
  const plot = el("div", { class: "plot" });
  box.append(el("section", { class: "chart card" }, head, plot));
  chart.plot = plot;
  chart.draw = () => drawBands(chart);
  chart.hover = (i) => hoverBands(chart, i);
  return chart;
}
const ROW_H = 18;
function drawBands(chart) {
  const { plot, rows } = chart;
  const w = Math.max(320, plot.clientWidth), h = PAD.t + rows.length * (ROW_H + 6) + PAD.b;
  const x = xScale(chart, w);
  chart.x = x;
  const svg = el("svg", { viewBox: `0 0 ${w} ${h}`, width: w, height: h, class: "lc bands" });
  svg.append(el("defs", {}, el("pattern", { id: "hatch", width: 6, height: 6, patternUnits: "userSpaceOnUse", patternTransform: "rotate(45)" },
    el("line", { x1: 0, y1: 0, x2: 0, y2: 6, class: "hatch" }))));
  rows.forEach((row, r) => {
    const top = PAD.t + r * (ROW_H + 6);
    svg.append(el("text", { x: PAD.l - 6, y: top + ROW_H / 2, class: "yl", text: row.name }));
    svg.append(el("rect", { x: PAD.l, y: top, width: w - PAD.l - PAD.r, height: ROW_H, rx: 4, class: "track" }));
    for (const [a, b, label] of row.bands) {
      const color = row.color ? row.color(label) : MODE_COLORS[label];
      const x0 = x.f(a * 1000), x1 = x.f(b * 1000);
      if (x1 < PAD.l || x0 > w - PAD.r) continue;
      const rect = el("rect", { x: Math.max(PAD.l, x0), y: top, width: Math.max(1.5, Math.min(w - PAD.r, x1) - Math.max(PAD.l, x0)), height: ROW_H, rx: 3,
        class: color ? "band" : "band none", style: color ? `fill:${color}` : null });
      rect.append(el("title", { text: `${row.name}: ${label}\n${fmtFull(a * 1000)} – ${fmtFull(b * 1000)}` }));
      svg.append(rect);
    }
  });
  for (const tm of timeTicks(x.t0, x.t1, w)) svg.append(el("text", { x: x.f(tm), y: h - 6, class: "xl", text: fmtTime(tm, x.t1 - x.t0) }));
  chart.cross = el("line", { y1: PAD.t, y2: h - PAD.b, class: "cross", visibility: "hidden" });
  chart.sel = el("rect", { y: PAD.t, height: h - PAD.t - PAD.b, class: "sel", visibility: "hidden" });
  svg.append(chart.cross, chart.sel);
  attachPointer(chart, svg);
  plot.replaceChildren(svg);
  hoverBands(chart, H.hoverI);
}
function bandAt(bands, t) {
  for (const [a, b, label] of bands) if (t >= a && t < b) return label;
  return null;
}
function hoverBands(chart, i) {
  if (!H.data) return;
  const n = H.data.t.length;
  const t = i === null || i === undefined ? H.data.t[n - 1] + H.data.step_s / 2 : H.data.t[i] + H.data.step_s / 2;
  const idle = i === null || i === undefined;
  const parts = chart.rows.filter((r) => !r.hideInLegend).map((r) => {
    // not hovering: show the current state (the last band, if it reaches the end of the range)
    const last = r.bands[r.bands.length - 1];
    const label = idle ? (last && last[1] >= t - 2 * H.data.step_s ? last[2] : null) : bandAt(r.bands, t);
    return `${r.name}: ${label || "Off"}`;
  });
  setText(chart.info, parts.join(" · "));
  if (chart.cross) {
    if (i === null || i === undefined) chart.cross.setAttribute("visibility", "hidden");
    else {
      const px = chart.x.f(t * 1000);
      chart.cross.setAttribute("x1", px); chart.cross.setAttribute("x2", px);
      chart.cross.setAttribute("visibility", "visible");
    }
  }
}

// ------------------------------------------------- hover sync + drag zoom
function attachPointer(chart, svg) {
  const toIndex = (clientX) => {
    const r = svg.getBoundingClientRect();
    const px = ((clientX - r.left) / r.width) * svg.viewBox.baseVal.width;
    const ms = chart.x.t0 + ((px - PAD.l) / (svg.viewBox.baseVal.width - PAD.l - PAD.r)) * (chart.x.t1 - chart.x.t0);
    const i = Math.floor((ms / 1000 - H.data.t[0]) / H.data.step_s);
    return { i: Math.max(0, Math.min(H.data.t.length - 1, i)), px, ms };
  };
  let drag = null;
  svg.addEventListener("pointermove", (e) => {
    const { i, px, ms } = toIndex(e.clientX);
    setHover(i);
    if (drag) {
      const a = Math.min(drag.px, px), b = Math.max(drag.px, px);
      for (const c of H.charts) {
        if (!c.sel) continue;
        c.sel.setAttribute("x", a); c.sel.setAttribute("width", Math.max(0, b - a));
        c.sel.setAttribute("visibility", b - a > 3 ? "visible" : "hidden");
      }
      drag.ms2 = ms;
    }
  });
  svg.addEventListener("pointerleave", () => { if (!drag) setHover(null); });
  svg.addEventListener("pointerdown", (e) => {
    const { px, ms } = toIndex(e.clientX);
    drag = { px, ms, ms2: ms };
    svg.setPointerCapture(e.pointerId);
  });
  svg.addEventListener("pointerup", () => {
    if (!drag) return;
    const a = Math.min(drag.ms, drag.ms2), b = Math.max(drag.ms, drag.ms2);
    drag = null;
    for (const c of H.charts) c.sel && c.sel.setAttribute("visibility", "hidden");
    if (b - a >= Math.max(60000, H.data.step_s * 4000)) {
      H.custom = { from: new Date(a), to: new Date(b) };
      loadHistory();
    }
  });
}
function setHover(i) {
  H.hoverI = i;
  for (const c of H.charts) c.hover(i);
}

// ---------------------------------------------------------------- history
function historyURL() {
  if (H.custom) return `/api/history?from=${encodeURIComponent(H.custom.from.toISOString())}&to=${encodeURIComponent(H.custom.to.toISOString())}`;
  return `/api/history?range=${H.range}`;
}

async function loadHistory() {
  document.querySelectorAll("#h-range button").forEach((b) => b.classList.toggle("on", !H.custom && b.dataset.range === H.range));
  setText($("h-meta"), "Loading…");
  try {
    H.data = await getJSON(historyURL());
  } catch (e) {
    setText($("h-meta"), `Couldn't load history: ${e.message}`);
    return;
  }
  const d = H.data;
  const span = d.t.length ? (d.t[d.t.length - 1] - d.t[0] + d.step_s) * 1000 : 0;
  const res = d.step_s < 60 ? `${d.step_s} s` : d.step_s < 3600 ? `${d.step_s / 60} min` : `${d.step_s / 3600} h`;
  const from = new Date(d.from), to = new Date(d.to);
  setText($("h-meta"), `${fmtFull(from)} → ${fmtFull(to)} · one point per ${res}${d.source === "1min" ? " (from 1-minute history)" : ""}`);
  buildHistoryCharts(span);
}

function has(arr) { return !!arr && arr.some((v) => v !== null && v !== undefined); }

function buildHistoryCharts() {
  const d = H.data, s = d.series;
  const box = $("h-charts");
  box.replaceChildren();
  const W = (v) => powerText(v);
  const WT = (v) => (Math.abs(v) >= 1000 ? `${+(v / 1000).toFixed(1)} kW` : `${Math.round(v)} W`);
  const ccSeries = d.controllers.map((c, k) => ({ name: c.name, values: s.pv_w[String(c.port)] || [], color: CC_COLORS[k % CC_COLORS.length] }));
  const hasGen = s.gen_w.some((v) => v) || d.bands.generator.length;
  H.charts = [
    lineChart(box, { title: "Solar", fmt: W, tick: WT, min: 0, series: [{ name: "Total", values: s.solar_w, color: COLORS.solar, width: 2.2, area: true }, ...ccSeries] }),
    ...(has(s.sun_wm2) || has(s.sun_measured_wm2) ? [lineChart(box, {
      title: has(s.sun_measured_wm2) ? "Sunlight on a level surface" : "Sunlight on a level surface (modeled by Open-Meteo)",
      fmt: (v) => `${Math.round(v)} W/m²`, tick: (v) => `${v}`, min: 0,
      series: [{ name: has(s.sun_measured_wm2) ? "Modeled" : "Sunlight", values: s.sun_wm2 || [], color: COLORS.sun, width: 2, area: true },
        ...(has(s.sun_measured_wm2) ? [{ name: "Measured", values: s.sun_measured_wm2, color: COLORS.solar2, width: 2 }] : [])],
    })] : []),
    lineChart(box, { title: "Battery state of charge", fmt: (v) => `${Math.round(v)}%`, min: 0, max: 100, series: [{ name: "SOC", values: s.soc, color: COLORS.battery, width: 2.2, area: true }] }),
    lineChart(box, { title: "Battery voltage", fmt: (v) => `${v.toFixed(1)} V`, tick: (v) => `${v.toFixed(1)}`, minSpan: 2, series: [{ name: "Voltage", values: s.battery_v, color: COLORS.battery, width: 2 }] }),
    lineChart(box, { title: "Battery power (+ charging, − discharging)", fmt: (v) => (v > 0 ? "+" : "") + W(v), tick: WT, zero: true, series: [{ name: "Battery", values: s.battery_w, color: COLORS.battery, width: 1.8, area: true }] }),
    lineChart(box, { title: "Loads", fmt: W, tick: WT, min: 0, series: [
      { name: "Total", values: s.load_w, color: COLORS.ac, width: 2.2, area: true },
      { name: "L1", values: s.l1_load_w, color: "#60a5fa", width: 1.2 },
      { name: "L2", values: s.l2_load_w, color: "#93c5fd", width: 1.2 },
    ] }),
  ];
  if (has(s.outdoor_temp_c) || has(s.air_temp_c)) {
    const station = has(s.outdoor_temp_c);
    const F = (arr) => (arr || []).map(toF);
    const legendOnly = (arr, f) => (arr || []).map((v) => (v === null || v === undefined ? null : f(v)));
    H.charts.push(lineChart(box, { title: station ? "Outside (Davis station)" : "Outside (modeled)", fmt: (v) => `${Math.round(v)} °F`, tick: (v) => `${v} °F`, minSpan: 10, series: [
      ...(station ? [{ name: "Temperature", values: F(s.outdoor_temp_c), color: COLORS.danger, width: 2 }] : []),
      { name: station ? "Modeled" : "Temperature", values: F(s.air_temp_c), color: COLORS.muted, width: station ? 1.2 : 2 },
      ...(station ? [
        { name: "Humidity", values: [], color: "#38bdf8", legendOnly: legendOnly(s.outdoor_hum_pct, (v) => `${Math.round(v)}%`) },
        { name: "Wind", values: [], color: COLORS.ac, legendOnly: legendOnly(s.wind_ms, (v) => `${(v * 2.23694).toFixed(1)} mph`) },
      ] : []),
    ] }));
  }
  if (has(s.pm2p5_ugm3)) {
    H.charts.push(lineChart(box, { title: "Smoke and dust: PM2.5 outside (AirLink)", fmt: (v) => `${v.toFixed(1)} µg/m³`, tick: (v) => `${v}`, min: 0, minSpan: 10,
      series: [{ name: "PM2.5", values: s.pm2p5_ugm3, color: COLORS.muted, width: 1.8, area: true }] }));
  }
  if (hasGen) H.charts.push(lineChart(box, { title: "Generator", fmt: W, tick: WT, min: 0, series: [{ name: "Generator", values: s.gen_w, color: COLORS.gen, width: 2, area: true }] }));
  if (s.gen_hz.some((v) => v !== null)) {
    H.charts.push(lineChart(box, { title: "Generator frequency", fmt: (v) => `${v.toFixed(1)} Hz`, tick: (v) => `${v.toFixed(1)} Hz`, minSpan: 1,
      series: [{ name: "Frequency", values: s.gen_hz, color: COLORS.gen, width: 2 }] }));
  }
  if (s.l_transformer_c.some((v) => v !== null)) {
    const F = (arr) => arr.map(toF);
    H.charts.push(lineChart(box, { title: "Inverter temperatures", fmt: (v) => `${Math.round(v)} °F`, tick: (v) => `${v} °F`, minSpan: 10, series: [
      { name: "Left transformer", values: F(s.l_transformer_c), color: COLORS.danger, width: 1.8 },
      { name: "Right transformer", values: F(s.r_transformer_c), color: COLORS.warn, width: 1.8 },
      { name: "Hottest FET", values: F(s.fet_max_c), color: COLORS.muted, width: 1.2 },
    ] }));
  }
  const rows = d.controllers.map((c) => ({ name: c.name, bands: d.bands.charger[String(c.port)] || [] }));
  rows.push({ name: "Inverter", bands: d.bands.inverter });
  rows.push({ name: "Generator", bands: d.bands.generator.map(([a, b, k]) => [a, b, k === "auto" ? "Auto start" : "Manual start"]),
    color: (l) => (l === "Auto start" ? COLORS.gen : "color-mix(in srgb, var(--gen) 55%, transparent)") });
  rows.push({ name: "No data", bands: d.bands.gaps.map(([a, b]) => [a, b, "No data"]), color: () => "url(#hatch)", hideInLegend: true });
  H.charts.push(bandChart(box, rows));
  for (const c of H.charts) c.draw();
}

function shiftHistory(dir) {
  const d = H.data;
  if (!d) return;
  const from = new Date(d.from), to = new Date(d.to), span = to - from;
  let a = new Date(from.getTime() + dir * span), b = new Date(to.getTime() + dir * span);
  if (b > new Date()) { H.custom = null; } else H.custom = { from: a, to: b };
  loadHistory();
}

// ------------------------------------------------------------------ energy
function barChart(box, cfg) {
  // cfg: {days:[iso], stacks:[{name, values, color}], fmt, height, signed, line}
  const w = Math.max(300, box.clientWidth), h = cfg.height || 190;
  const n = cfg.days.length;
  let hi = 0, lo = 0;
  for (let i = 0; i < n; i++) {
    let up = 0, down = 0;
    for (const s of cfg.stacks) { const v = s.values[i] || 0; if (v >= 0) up += v; else down += v; }
    hi = Math.max(hi, up); lo = Math.min(lo, down);
  }
  if (cfg.dots) for (const dsr of cfg.dots) for (const v of dsr.values) if (v !== null && v !== undefined) { hi = Math.max(hi, v); lo = Math.min(lo, v); }
  if (cfg.max !== undefined) hi = cfg.max;
  if (hi === lo) hi = lo + 1;
  const ticks = niceTicks(lo, hi);
  lo = Math.min(lo, ticks[0]); hi = Math.max(hi, ticks[ticks.length - 1]);
  const y = (v) => PAD.t + (1 - (v - lo) / (hi - lo)) * (h - PAD.t - PAD.b);
  const bw = (w - PAD.l - PAD.r) / Math.max(1, n);
  const svg = el("svg", { viewBox: `0 0 ${w} ${h}`, width: w, height: h, class: "lc bars" });
  for (const tv of ticks) {
    svg.append(el("line", { x1: PAD.l, x2: w - PAD.r, y1: y(tv), y2: y(tv), class: tv === 0 ? "zero" : "grid" }));
    svg.append(el("text", { x: PAD.l - 6, y: y(tv), class: "yl", text: cfg.tick ? cfg.tick(tv) : String(tv) }));
  }
  const every = Math.ceil(n / Math.max(1, Math.floor((w - PAD.l) / 56)));
  for (let i = 0; i < n; i++) {
    const ww = Math.max(1, Math.min(bw * 0.72, 44)), x0 = PAD.l + i * bw + (bw - ww) / 2;
    let up = 0, down = 0;
    const tip = [fmtDay(cfg.days[i])];
    for (const s of cfg.stacks) {
      const v = s.values[i];
      if (v === null || v === undefined) continue;
      tip.push(`${s.name}: ${cfg.fmt(v)}`);
      const a = v >= 0 ? up : down, b = a + v;
      if (v >= 0) up = b; else down = b;
      const r = el("rect", { x: x0, y: Math.min(y(a), y(b)), width: ww, height: Math.max(0.5, Math.abs(y(a) - y(b))), class: "bar", style: `fill:${s.color}` });
      svg.append(r);
    }
    if (cfg.dots) for (const dsr of cfg.dots) {
      const v = dsr.values[i];
      if (v === null || v === undefined) continue;
      tip.push(`${dsr.name}: ${cfg.fmt(v)}`);
      svg.append(el("rect", { x: x0 - bw * 0.06, y: y(v) - 1.5, width: ww + bw * 0.12, height: 3, rx: 1.5, class: "mark", style: `fill:${dsr.color}` }));
    }
    const hit = el("rect", { x: PAD.l + i * bw, y: PAD.t, width: bw, height: h - PAD.t - PAD.b, class: "hit" });
    hit.append(el("title", { text: tip.join("\n") }));
    svg.append(hit);
    if (i % every === 0) svg.append(el("text", { x: x0 + ww / 2, y: h - 6, class: "xl", text: fmtDay(cfg.days[i], n > 14 ? { month: "short", day: "numeric" } : { weekday: "short", day: "numeric" }) }));
  }
  const legend = el("div", { class: "legend" });
  for (const s of [...cfg.stacks, ...(cfg.dots || [])]) legend.append(el("span", { class: "lg" }, el("i", { style: `background:${s.color}` }), s.name));
  box.replaceChildren(legend, svg);
}

async function loadEnergy() {
  document.querySelectorAll("#e-days button").forEach((b) => b.classList.toggle("on", Number(b.dataset.days) === H.energyDays));
  setText($("e-meta"), "Loading…");
  try {
    H.energy = await getJSON(`/api/energy?days=${H.energyDays}`);
  } catch (e) {
    setText($("e-meta"), `Couldn't load energy: ${e.message}`);
    return;
  }
  setText($("e-meta"), H.energy.days.length ? `${H.energy.days.length} days with data` : "No daily data yet");
  drawEnergy();
}

function sum(arr, key) { return arr.reduce((a, r) => a + (r[key] || 0), 0); }

function drawEnergy() {
  const E = H.energy;
  if (!E) return;
  const days = E.days, iso = days.map((d) => d.day);
  const totals = [
    ["Solar", kwh(sum(days, "solar_kwh")), "solar"],
    ["Used by loads", kwh(sum(days, "load_kwh")), "ac"],
    ["Generator", `${kwh(sum(days, "generator_kwh"))} · ${sum(days, "generator_hours").toFixed(1)} h · ${sum(days, "generator_starts")} starts`, "gen"],
    ["Battery in / out", `${kwh(sum(days, "battery_in_kwh"))} / ${kwh(sum(days, "battery_out_kwh"))}`, "battery"],
    ["Sunlight", days.some((d) => d.sun_kwh_m2 !== null) ? `${(sum(days, "sun_kwh_m2") / days.filter((d) => d.sun_kwh_m2 !== null).length).toFixed(1)} peak sun hours a day` : "–", "sun"],
    ["Data captured", days.length ? `${(days.reduce((a, d) => a + (d.coverage_pct || 0), 0) / days.length).toFixed(0)}% on average` : "–", "muted"],
  ];
  $("e-totals").replaceChildren(...totals.map(([k, v, c]) => el("div", { class: `total ${c}` }, el("span", { class: "kicker", text: k }), el("strong", { text: v }))));

  const ccStacks = E.controllers.map((c, k) => ({ name: c.name, color: CC_COLORS[k % CC_COLORS.length], values: days.map((d) => d.controllers[String(c.port)] ?? null) }));
  barChart($("e-flow"), {
    days: iso, fmt: (v) => kwh(v), tick: (v) => `${v}`,
    stacks: [...ccStacks, { name: "Generator", color: COLORS.gen, values: days.map((d) => d.generator_kwh) }],
    dots: [{ name: "Used by loads", color: COLORS.ac, values: days.map((d) => d.load_kwh) }],
  });
  barChart($("e-sun"), {
    days: iso, fmt: (v) => `${v.toFixed(2)} kWh/m²`, tick: (v) => `${v}`, height: 170,
    stacks: [
      { name: "Modeled", color: COLORS.sun, values: days.map((d) => (d.sun_source === "model" ? d.sun_kwh_m2 : null)) },
      { name: "Measured", color: COLORS.solar2, values: days.map((d) => (d.sun_source === "station" ? d.sun_kwh_m2 : null)) },
    ].filter((st) => st.values.some((v) => v !== null)),
  });
  const perSun = (d, kwh_) => (kwh_ === null || kwh_ === undefined || !d.sun_kwh_m2 || d.sun_kwh_m2 < 0.2 ? null : +(kwh_ / d.sun_kwh_m2).toFixed(2));
  barChart($("e-yield"), {
    days: iso, fmt: (v) => `${v.toFixed(2)} kWh per sun hour`, tick: (v) => `${v}`, height: 170,
    stacks: E.controllers.map((c, k) => ({ name: c.name, color: CC_COLORS[k % CC_COLORS.length], values: days.map((d) => perSun(d, d.controllers[String(c.port)])) })),
  });
  drawPerformance(E, iso);
  barChart($("e-battery"), {
    days: iso, fmt: (v) => kwh(Math.abs(v)), tick: (v) => `${v}`, height: 170,
    stacks: [
      { name: "Into battery", color: COLORS.battery, values: days.map((d) => d.battery_in_kwh) },
      { name: "Out of battery", color: "color-mix(in srgb, var(--battery) 45%, var(--danger))", values: days.map((d) => (d.battery_out_kwh === null ? null : -d.battery_out_kwh)) },
    ],
  });
  barChart($("e-gen"), {
    days: iso, fmt: (v) => `${v.toFixed(1)} h`, tick: (v) => `${v} h`, height: 170,
    stacks: [{ name: "Run hours", color: COLORS.gen, values: days.map((d) => d.generator_hours) }],
  });
  barChart($("e-coverage"), {
    days: iso, fmt: (v) => `${v.toFixed(0)}%`, tick: (v) => `${v}%`, height: 170, max: 100,
    stacks: [{ name: "Seconds captured", color: COLORS.muted, values: days.map((d) => d.coverage_pct) }],
  });
  drawHeat(E.year);
  drawRuns(E.runs);
  drawDayTable(days, E.controllers);
}

function drawHeat(year) {
  const box = $("e-heat");
  const byDay = new Map(year.map((d) => [d.day, d.solar_kwh]));
  const max = Math.max(1, ...year.map((d) => d.solar_kwh || 0));
  const today = new Date(); today.setHours(0, 0, 0, 0);
  const start = new Date(today); start.setDate(start.getDate() - 364);
  start.setDate(start.getDate() - start.getDay()); // back to Sunday
  const cell = 11, gap = 2;
  const weeks = Math.ceil(((today - start) / DAY_MS + 1) / 7);
  const w = 26 + weeks * (cell + gap), h = 16 + 7 * (cell + gap);
  const svg = el("svg", { viewBox: `0 0 ${w} ${h}`, class: "heatmap", preserveAspectRatio: "xMinYMin meet" });
  const d = new Date(start);
  let lastMonth = -1;
  for (let wk = 0; wk < weeks; wk++) {
    for (let dow = 0; dow < 7; dow++) {
      if (d > today) break;
      const key = `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
      const v = byDay.get(key);
      const x = 26 + wk * (cell + gap), y = 16 + dow * (cell + gap);
      const r = el("rect", { x, y, width: cell, height: cell, rx: 2, class: v === undefined || v === null ? "hc empty" : "hc",
        style: v ? `fill: color-mix(in srgb, var(--solar) ${Math.round(15 + 85 * (v / max))}%, transparent)` : null });
      r.append(el("title", { text: `${fmtDay(key)}: ${v === undefined || v === null ? "no data" : kwh(v)}` }));
      svg.append(r);
      if (dow === 0 && d.getMonth() !== lastMonth) {
        // label a month at its first full week; skip the partial month at the very start
        if (wk > 0 || d.getDate() <= 7) svg.append(el("text", { x, y: 10, class: "xl left", text: d.toLocaleDateString([], { month: "short" }) }));
        lastMonth = d.getMonth();
      }
      d.setDate(d.getDate() + 1);
    }
  }
  ["Mon", "Wed", "Fri"].forEach((name, k) => svg.append(el("text", { x: 0, y: 16 + (1 + 2 * k) * (cell + gap) + cell - 2, class: "xl left", text: name })));
  box.replaceChildren(svg, el("p", { class: "sub", text: `Darker = more solar (up to ${kwh(max)} in a day).` }));
}

function table(headers, rows) {
  const thead = el("thead", {}, el("tr", {}, ...headers.map((h) => el("th", { text: h }))));
  const tbody = el("tbody", {}, ...rows.map((r) => el("tr", {}, ...r.map((c) => (c instanceof Node ? el("td", {}, c) : el("td", { text: c ?? "–" }))))));
  return el("table", { class: "data" }, thead, tbody);
}

function drawRuns(runs) {
  const box = $("e-runs");
  if (!runs.length) { box.replaceChildren(el("p", { class: "sub", text: "No generator runs in this period." })); return; }
  const bat = (v, s) => (v === null ? "–" : `${v.toFixed(1)} V${s === null ? "" : ` · ${s}%`}`);
  box.replaceChildren(table(
    ["Started", "Run time", "Energy", "Start", "Battery at start", "Battery at stop"],
    runs.map((r) => [
      fmtFull(new Date(r.started_at)),
      r.ongoing ? `${fmtDuration(r.run_s)} (running)` : fmtDuration(r.run_s),
      kwh(r.energy_kwh, 2),
      el("span", { class: `badge ${r.kind === "auto" ? "violet" : ""}`, text: r.kind === "auto" ? "Auto" : "Manual" }),
      bat(r.start_battery_v, r.start_soc),
      r.ongoing ? "–" : bat(r.stop_battery_v, r.stop_soc),
    ]),
  ));
}

function drawPerformance(E, iso) {
  const days = E.days, ccs = E.controllers, L = E.learning || { needed_days: 3, arrays: {} };
  const notes = ccs.map((c) => {
    const a = L.arrays[String(c.port)] || { clear_days: 0 };
    return a.clear_days >= L.needed_days ? `${c.name}: baseline from ${a.clear_days} clear days`
      : `${c.name}: learning (${a.clear_days} of ${L.needed_days} clear days with the battery not full)`;
  });
  setText($("e-perf-note"), `${notes.join(" · ")}. Days with clouds or a full battery (controllers throttling) aren't judged.`);
  const judged = (d, c) => { const p = d.performance[String(c.port)]; return p && d.conditions && d.conditions.clear && p.performance_pct !== null ? p.performance_pct : null; };
  if (!days.some((d) => ccs.some((c) => judged(d, c) !== null))) {
    $("e-perf").replaceChildren(el("p", { class: "sub", text: `Nothing to judge yet in this range. Each array needs ${L.needed_days} clear days with the battery not full to learn its normal output; after that, every clear day is scored here (100% = normal).` }));
    return drawPeer(E, iso, L);
  }
  barChart($("e-perf"), {
    days: iso, fmt: (v) => `${v.toFixed(0)}%`, tick: (v) => `${v}%`, height: 170, stacks: [],
    dots: [{ name: "100% = normal", color: COLORS.muted, values: days.map((d) => (ccs.some((c) => judged(d, c) !== null) ? 100 : null)) },
      ...ccs.map((c, k) => ({ name: c.name, color: CC_COLORS[k % CC_COLORS.length], values: days.map((d) => judged(d, c)) }))],
  });
  drawPeer(E, iso, L);
}

function drawPeer(E, iso, L) {
  const days = E.days, ccs = E.controllers;
  if (ccs.length >= 2) {
    const [a, b] = ccs;
    setText($("e-peer-title"), `${a.name} vs. ${b.name}, per day (${a.name} kWh ÷ ${b.name} kWh)`);
    const base = days.map((d) => d.performance[String(a.port)]?.peer_baseline ?? null);
    const known = base.some((v) => v !== null);
    setText($("e-peer-note"), known ? "Bars: each day. Marks: the usual ratio on clear days. A lasting gap points at one array (dirt, shade, a fault)."
      : `Bars: each day. The usual ratio appears after ${L.needed_days} clear days with the battery not full; cloudy days vary more because the arrays face different ways.`);
    barChart($("e-peer"), {
      days: iso, fmt: (v) => v.toFixed(2), tick: (v) => `${v}`, height: 150,
      stacks: [{ name: `${a.name} ÷ ${b.name}`, color: CC_COLORS[0], values: days.map((d) => d.performance[String(a.port)]?.peer_ratio ?? null) }],
      dots: known ? [{ name: "Usual on clear days", color: COLORS.ac, values: base }] : [],
    });
  }
}

function dayPerformance(d, controllers) {
  if (!d.conditions) return "–";
  const c = d.conditions;
  const sky = c.clearness === null ? "" : `${c.clear ? "clear" : "cloudy"} (${Math.round(c.clearness * 100)}% of a clear sky)`;
  const arr = controllers.map((cc) => {
    const p = d.performance[String(cc.port)];
    if (!p) return null;
    if (p.curtailed_pct !== null && p.curtailed_pct > 10) return `${cc.name}: battery full ${p.curtailed_pct.toFixed(0)}% of daylight`;
    if (p.performance_pct !== null && c.clear) return `${cc.name} ${p.performance_pct.toFixed(0)}%`;
    return null;
  }).filter(Boolean);
  return [sky, ...arr].filter(Boolean).join(" · ") || "–";
}

function dayWeather(d) {
  const parts = [];
  if (d.air_min_c !== null) parts.push(`${Math.round(toF(d.air_min_c))}–${Math.round(toF(d.air_max_c))} °F${d.air_source === "model" ? " (modeled)" : ""}`);
  if (d.rain_mm) parts.push(`${(d.rain_mm / 25.4).toFixed(2)} in rain`);
  if (d.wind_hi_ms !== null) parts.push(`gusts ${Math.round(d.wind_hi_ms * 2.23694)} mph`);
  if (d.pm2p5_max !== null) parts.push(`PM2.5 ${d.pm2p5_avg.toFixed(0)} avg / ${d.pm2p5_max.toFixed(0)} max`);
  return parts.length ? parts.join(" · ") : "–";
}

function drawDayTable(days, controllers) {
  const rows = [...days].reverse().map((d) => [
    fmtDay(d.day) + (d.complete ? "" : " (so far)"),
    kwh(d.solar_kwh),
    d.sun_kwh_m2 === null ? "–" : `${d.sun_kwh_m2.toFixed(1)} h${d.sun_source === "station" ? " measured" : ""}${d.cloud_pct === null ? "" : ` · ${d.cloud_pct}% cloud`}`,
    dayWeather(d),
    dayPerformance(d, controllers),
    kwh(d.load_kwh), `${kwh(d.battery_in_kwh)} / ${kwh(d.battery_out_kwh)}`,
    d.soc_min === null ? "–" : `${d.soc_min}–${d.soc_max}%`,
    d.battery_min_v === null ? "–" : `${d.battery_min_v.toFixed(1)}–${d.battery_max_v.toFixed(1)} V`,
    d.generator_starts ? `${d.generator_hours.toFixed(1)} h · ${kwh(d.generator_kwh)} · ${d.generator_starts}×` : "–",
    d.coverage_pct === null ? "–" : `${d.coverage_pct.toFixed(0)}%${d.pauses ? ` · ${d.pauses} pauses` : ""}`,
  ]);
  $("e-table").replaceChildren(table(["Day", "Solar", "Sun", "Weather", "Performance", "Loads", "Battery in / out", "SOC", "Voltage", "Generator", "Captured"], rows));
}

// ------------------------------------------------------------------ events
async function loadEvents(append = false) {
  if (H.ev.loading) return;
  H.ev.loading = true;
  const f = {
    group: $("ev-group").value, port: $("ev-port").value, severity: $("ev-sev").value, q: $("ev-q").value.trim(),
  };
  const qs = new URLSearchParams({ limit: "100" });
  for (const [k, v] of Object.entries(f)) if (v) qs.set(k, v);
  if (append && H.ev.rows.length) qs.set("before_id", String(H.ev.rows[H.ev.rows.length - 1].id));
  try {
    const r = await getJSON(`/api/events?${qs}`);
    H.ev.rows = append ? H.ev.rows.concat(r.events) : r.events;
    H.ev.more = r.more;
    fillEventFilters(r);
    drawEvents();
  } catch (e) {
    $("ev-list").replaceChildren(el("p", { class: "sub", text: `Couldn't load events: ${e.message}` }));
  } finally {
    H.ev.loading = false;
  }
}
const GROUP_NAMES = { modes: "Mode changes", generator: "Generator", problems: "Errors and warnings", stream: "Data stream and devices", aux: "AUX outputs", solar: "Solar performance", other: "Other" };
function fillEventFilters(r) {
  const g = $("ev-group");
  if (g.options.length === 1) for (const k of r.groups) g.append(el("option", { value: k, text: GROUP_NAMES[k] || k }));
  const p = $("ev-port");
  if (p.options.length === 1) for (const d of r.devices) p.append(el("option", { value: String(d.port), text: `${d.name} (port ${String(d.port).padStart(2, "0")})` }));
}
function drawEvents() {
  const rows = H.ev.rows;
  $("ev-more").hidden = !H.ev.more;
  if (!rows.length) { $("ev-list").replaceChildren(el("p", { class: "sub", text: "No events match." })); return; }
  let lastDay = "";
  const body = [];
  for (const e of rows) {
    const t = new Date(e.ts);
    const day = t.toLocaleDateString([], { weekday: "long", month: "long", day: "numeric" });
    if (day !== lastDay) { body.push(el("tr", { class: "day" }, el("td", { colspan: 4, text: day }))); lastDay = day; }
    body.push(el("tr", {},
      el("td", { class: "t", text: t.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" }) }),
      el("td", {}, el("span", { class: `sev ${e.severity}`, title: e.severity })),
      el("td", { text: e.description }),
      el("td", { class: "dur", text: e.duration_s !== null ? `for ${fmtDuration(e.duration_s)}` : "" }),
    ));
  }
  $("ev-list").replaceChildren(el("table", { class: "data events-table" }, el("tbody", {}, ...body)));
}

// ------------------------------------------------------------------ system
function bytes(n) {
  if (n === null || n === undefined) return "–";
  const u = ["B", "KB", "MB", "GB", "TB"];
  let i = 0;
  while (n >= 1000 && i < u.length - 1) { n /= 1000; i++; }
  return `${n.toFixed(n >= 100 || i === 0 ? 0 : 1)} ${u[i]}`;
}
function ago(iso) {
  if (!iso) return "–";
  const s = (Date.now() - new Date(iso)) / 1000;
  return s < 90 ? `${Math.round(s)} s ago` : `${fmtDuration(s)} ago`;
}
function kv(title, rows, status) {
  const dl = el("dl", { class: "kv" });
  for (const [k, v] of rows) {
    if (v === undefined) continue;
    dl.append(el("dt", { text: k }), v instanceof Node ? el("dd", {}, v) : el("dd", { text: v ?? "–" }));
  }
  const head = el("header", {}, el("span", { class: "kicker", text: title }));
  if (status) head.append(el("span", { class: `badge ${status[1]}`, text: status[0] }));
  return el("article", { class: "card" }, head, dl);
}
async function loadSystem() {
  let d;
  try {
    d = await getJSON("/api/system");
  } catch (e) {
    setText($("sys-meta"), `Couldn't load: ${e.message}`);
    return;
  }
  setText($("sys-meta"), `Updated ${new Date(d.now).toLocaleTimeString()}`);
  const st = d.stream, sv = d.service, db = d.database, bk = d.backups, mb = d.modbus, sto = d.storage;
  const live = st.age_s !== null && st.age_s < 10;
  // What the MATE3s sends: its own card, or part of the collector's when a collector forwards it
  const streamRows = [
    ["MATE3s", `${st.mac || "?"} @ ${st.source_ip || "?"}`],
    ["Packet rate", `${st.packet_rate.toFixed(1)} per second`], ["Last packet", ago(st.last_packet_at)],
    ["Data packets", st.data_packets.toLocaleString()], ["MATE3s log lines", st.ignored_packets.toLocaleString()],
    ["Decode errors", String(st.decode_errors)],
  ];
  const modbusRows = mb ? [["Modbus", mb.ok ? `ok, ${mb.readings.toLocaleString()} ${mb.readings === 1 ? "reading" : "readings"} since the server started` : "no recent readings"],
    ["Last Modbus reading", mb.last_at ? ago(mb.last_at) : "–"]] : [["Modbus", "–"]];
  const cards = [
    ...(d.via_collector ? [] : [kv("Data stream (UDP)", [...streamRows.slice(0, 1), ["UDP port", String(st.udp_port)], ...streamRows.slice(1)],
      live ? ["Receiving", "green"] : ["No data", "red"])]),
    kv("Background service", [
      ["Running as", sv.launchd ? (sv.manager === "systemd" ? "systemd service (starts at boot)" : "launchd agent (starts at login)")
        : "a terminal or session (stops when it closes)"],
      ["Process", `pid ${sv.pid}`], ["Up for", sv.uptime_s === null ? "–" : fmtDuration(sv.uptime_s)],
      ["Keeping the Mac awake", sv.keep_awake ? "Yes" : "No"], ["Log file", sv.log_file],
    ], sv.launchd ? ["Service", "green"] : ["Manual", "amber"]),
  ];
  if (db) cards.push(kv("Database", [
    ["Server", db.server_version], ["Schema", db.schema_version ? `version ${db.schema_version}` : "–"],
    ["Size", bytes(db.size_bytes)], ["Writer", db.writer], ["Rollups", db.rollups],
    ["1-second detail", db.detail_from ? `since ${fmtFull(new Date(db.detail_from))} (${db.detail_days} days kept, limit ${db.full_detail_days})` : "–"],
    ["1-minute history", db.history_from ? `since ${fmtFull(new Date(db.history_from))}` : "–"],
    ["Generator runs / events", `${db.generator_runs ?? "–"} / ${db.events?.toLocaleString() ?? "–"}`],
    ["Spooled / rejected", `${db.spooled} / ${db.rejected}`], db.error ? ["Error", db.error] : ["", undefined],
  ], db.reachable && db.writer_ok && db.rollups_ok ? ["OK", "green"] : ["Problem", "red"]));
  if (bk) cards.push(kv("Backups", [
    ["Last", bk.last_at ? `${fmtFull(new Date(bk.last_at))} (${bytes(bk.last_size)})` : "none yet"],
    ["Schedule", `nightly at ${bk.time}, newest ${bk.keep} kept`], ["Kept now", String(bk.count)], ["Folder", bk.folder],
  ], bk.ok ? (bk.last_at ? ["OK", "green"] : ["Pending", "amber"]) : ["Failing", "red"]));
  if (!d.via_collector) cards.push(mb ? kv("Modbus (SunSpec)", [
    ["MATE3s", mb.host || "?"], ["Status", mb.text], ["Polling", `every ${mb.interval_s} s, read-only`],
  ], mb.ok ? ["OK", "green"] : ["Problem", "red"]) : kv("Modbus (SunSpec)", [["Status", "off ([modbus] enabled = false)"]]));
  const wx = d.weather;
  cards.push(wx ? kv("Weather", [
    ["Source", wx.source], ["Site", `${wx.latitude.toFixed(2)}, ${wx.longitude.toFixed(2)}`], ["Status", wx.text],
    ["Data up to", wx.latest_to ? fmtFull(new Date(wx.latest_to)) : "–"], ["Fetching", `every ${Math.round(wx.interval_s / 60)} min`],
  ], wx.ok ? (wx.last_fetch_at ? ["OK", "green"] : ["Pending", "amber"]) : ["Failing", "red"])
    : kv("Weather", [["Status", d.site ? "off ([weather] open_meteo = false)" : "off (set [site] latitude and longitude)"]]));
  const wl = d.weatherlink;
  cards.push(wl ? kv("WeatherLink", [
    ["Station", wl.station ? `${wl.station} (${wl.station_id})` : "–"], ["Gateway", wl.gateway || "–"], ["Plan", wl.subscription || "–"],
    ["Status", wl.text], ["Station data to", wl.latest.iss ? fmtFull(new Date(wl.latest.iss)) : "–"],
    ["AirLink data to", wl.latest.airlink ? fmtFull(new Date(wl.latest.airlink)) : "–"],
    ["Fetching", `every ${Math.round(wl.interval_s / 60)} min, catching up after outages`],
  ], wl.ok ? (wl.last_fetch_at ? ["OK", "green"] : ["Pending", "amber"]) : ["Failing", "red"])
    : kv("WeatherLink", [["Status", "off (add [weatherlink] api_key and api_secret)"]]));
  const collectors = d.collectors || [];
  const colCards = [];
  for (const c of collectors) {
    const rows = [
      ["Last batch", ago(c.last_batch_at)],
      ["Data is behind by", c.behind_s === null ? "–" : c.behind_s < 10 ? "under 10 s (live)" : fmtDuration(c.behind_s)],
      ["Received", `${c.items.toLocaleString()} items in ${c.batches.toLocaleString()} batches`],
      ["Duplicates skipped", c.skipped.toLocaleString()],
    ];
    // one collector feeds the stream and Modbus; with several, their own cards would need per-collector figures
    if (d.via_collector && collectors.length === 1) rows.push(...streamRows, ...modbusRows);
    const status = !c.online ? ["Offline", "red"] : d.via_collector && !live ? ["No stream", "amber"]
      : d.via_collector && mb && !mb.ok ? ["No Modbus", "amber"] : ["Connected", "green"];
    colCards.push(kv(`Collector "${c.name}"`, rows, status));
  }
  if (d.via_collector && !collectors.length) {
    colCards.push(kv("Collector", [["Status", "waiting for a collector to connect (none since this server started)"]],
      ["Waiting", "amber"]));
  }
  // fed by a collector, its card is where the data comes in, so it leads
  if (d.via_collector) cards.unshift(...colCards); else cards.push(...colCards);
  cards.push(kv("Storage", [
    ["Disk free", sto.disk_free_bytes ? `${bytes(sto.disk_free_bytes)} of ${bytes(sto.disk_total_bytes)}` : "–"],
    ["SolarMon folder", sto.home], ["Settings", sto.config], ["Logs", sto.logs],
  ]));
  const devs = el("article", { class: "card wide" }, el("header", {}, el("span", { class: "kicker", text: "Devices on the HUB" })),
    el("div", { class: "table-wrap" }, table(["Port", "Name", "Device", "Status", "Last seen"],
      d.devices.map((x) => [String(x.port).padStart(2, "0"), x.name || "–", x.model,
        el("span", { class: `badge ${x.online ? "green" : "red"}`, text: x.online ? "Online" : "Offline" }), ago(x.last_seen)]))),
    el("p", { class: "sub", text: "Names come from [devices] in the settings file." }));
  $("sys-grid").replaceChildren(devs, ...cards);
}

// ------------------------------------------------------------------ router
const VIEWS = ["live", "history", "energy", "events", "system"];
function showView(name) {
  if (!VIEWS.includes(name)) name = "live";
  H.view = name;
  for (const v of VIEWS) $(`view-${v}`).hidden = v !== name;
  document.querySelectorAll("#tabs a").forEach((a) => a.classList.toggle("on", a.dataset.view === name));
  if (name === "history") loadHistory();
  if (name === "energy") loadEnergy();
  if (name === "events") loadEvents();
  if (name === "system") loadSystem();
  if (name === "live" && typeof state !== "undefined") state.layoutDirty = true;
}
window.addEventListener("hashchange", () => showView(location.hash.slice(1)));

document.querySelectorAll("#h-range button").forEach((b) => b.addEventListener("click", () => { H.range = b.dataset.range; H.custom = null; loadHistory(); }));
$("h-back").addEventListener("click", () => shiftHistory(-1));
$("h-fwd").addEventListener("click", () => shiftHistory(1));
$("h-now").addEventListener("click", () => { H.custom = null; loadHistory(); });
document.querySelectorAll("#e-days button").forEach((b) => b.addEventListener("click", () => { H.energyDays = Number(b.dataset.days); loadEnergy(); }));
for (const id of ["ev-group", "ev-port", "ev-sev"]) $(id).addEventListener("change", () => loadEvents());
let evTimer = null;
$("ev-q").addEventListener("input", () => { clearTimeout(evTimer); evTimer = setTimeout(() => loadEvents(), 300); });
$("ev-more").addEventListener("click", () => loadEvents(true));

let resizeTimer = null;
window.addEventListener("resize", () => {
  clearTimeout(resizeTimer);
  resizeTimer = setTimeout(() => {
    if (H.view === "history" && H.data) for (const c of H.charts) c.draw();
    if (H.view === "energy" && H.energy) drawEnergy();
  }, 150);
});

// Keep screens current while they're open
setInterval(() => {
  if (document.hidden) return;
  if (H.view === "history" && !H.custom) loadHistory();
  if (H.view === "energy") loadEnergy();
  if (H.view === "events" && !H.ev.rows.length) loadEvents();
}, 60000);
setInterval(() => {
  if (!document.hidden && H.view === "system") loadSystem();
}, 5000);
setInterval(() => {
  if (!document.hidden && H.view === "events" && !$("ev-q").value && H.ev.rows.length <= 100) loadEvents();
}, 15000);

showView(location.hash.slice(1) || "live");
