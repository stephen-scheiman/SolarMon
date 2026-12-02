/* SolarMon dashboard: live view over a WebSocket, power-flow wires, sparklines. */
"use strict";

const $ = (id) => document.getElementById(id);
const SVG_NS = "http://www.w3.org/2000/svg";
const CLIENT_STALE_MS = 5000; // no message from the server for this long = disconnected
const REDUCED_MOTION = window.matchMedia("(prefers-reduced-motion: reduce)").matches;

const state = {
  view: null,
  lastMessageAt: 0,
  trends: {},
  windowS: 900,
  ws: null,
  retry: 0,
  wires: new Map(), // flow id -> {base, dash, label, rect, text, speed, offset}
  layoutDirty: true,
  ccKeys: "",
};

// ------------------------------------------------------------------ format
function power(w) {
  if (w === null || w === undefined) return ["–", ""];
  const a = Math.abs(w);
  if (a >= 1000) return [(w / 1000).toFixed(a >= 10000 ? 1 : 2), "kW"];
  return [String(Math.round(w)), "W"];
}
function powerText(w) {
  const [v, u] = power(w);
  return u ? `${v} ${u}` : v;
}
function num(n, digits = 1) {
  return n === null || n === undefined ? "–" : Number(n).toFixed(digits);
}
function signed(n, digits = 1) {
  if (n === null || n === undefined) return "–";
  const s = Number(n).toFixed(digits);
  return n > 0 ? `+${s}` : s;
}
function localTime(iso) {
  return new Date(iso).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" });
}
// Temperatures are stored in °C (as the MATE3s reports them) and shown in °F
function toF(c) {
  return c === null || c === undefined ? null : (c * 9) / 5 + 32;
}
function fahrenheit(c) {
  const f = toF(c);
  return f === null ? "–" : String(Math.round(f));
}
function setText(el, text) {
  if (el && el.textContent !== text) el.textContent = text;
}
function setBig(valueEl, unitEl, w) {
  const [v, u] = power(w);
  setText(valueEl, v);
  setText(unitEl, u);
}

const MODE_CLASS = {
  Bulk: "amber", Absorb: "orange", Float: "green", Equalize: "violet", Silent: "",
  "Inverter On": "blue", "Inverter Off": "", Search: "", Charge: "amber", Silent_inv: "",
  "Charger Off": "", Support: "blue", "Sell Enabled": "blue", "Pass-through": "violet", Offset: "blue",
  "Slave Inverter On": "blue", "Slave Inverter Off": "",
};
const BADGE_VARIANTS = ["amber", "orange", "green", "blue", "violet", "red"];
function setBadge(el, text, cls) {
  // Only swap the colour class: the element keeps its other classes (e.g. "mode")
  setText(el, text || "");
  el.classList.remove(...BADGE_VARIANTS);
  if (cls) el.classList.add(cls);
}
function modeClass(mode) {
  if (!mode) return "";
  if (/Error/.test(mode)) return "red";
  return MODE_CLASS[mode] ?? "";
}
function setAlerts(ul, errors = [], warnings = []) {
  const items = [...errors.map((e) => ["error", e]), ...warnings.map((w) => ["warning", w])];
  const key = JSON.stringify(items);
  if (ul.dataset.key === key) return;
  ul.dataset.key = key;
  ul.replaceChildren(
    ...items.map(([cls, text]) => {
      const li = document.createElement("li");
      li.className = cls;
      li.textContent = text;
      return li;
    }),
  );
  const card = ul.closest(".card");
  card.classList.toggle("has-error", errors.length > 0);
  card.classList.toggle("has-warning", errors.length === 0 && warnings.length > 0);
}

// -------------------------------------------------------------- connection
function connect() {
  const proto = location.protocol === "https:" ? "wss" : "ws";
  const ws = new WebSocket(`${proto}://${location.host}/ws/live`);
  state.ws = ws;
  ws.onopen = () => { state.retry = 0; };
  ws.onmessage = (ev) => {
    const view = JSON.parse(ev.data);
    state.lastMessageAt = Date.now();
    if (view.trends) {
      state.trends = view.trends;
      state.windowS = view.trend_window_s || state.windowS;
    } else if (view.sample) {
      appendSample(view.sample);
    }
    state.view = view;
    render();
  };
  ws.onclose = () => {
    if (state.ws === ws) state.ws = null;
    const delay = Math.min(10000, 500 * 2 ** state.retry++);
    setTimeout(connect, delay);
    updateConnection();
  };
  ws.onerror = () => ws.close();
}

function appendSample(sample) {
  for (const [key, value] of Object.entries(sample.values)) {
    const series = (state.trends[key] ||= []);
    if (!series.length || series[series.length - 1][0] < sample.t) series.push([sample.t, value]);
    const cutoff = sample.t - state.windowS;
    while (series.length && series[0][0] < cutoff) series.shift();
  }
}

function connectionState() {
  const v = state.view;
  if (!state.ws || !v || Date.now() - state.lastMessageAt > CLIENT_STALE_MS) return "disconnected";
  if (v.status.waiting) return "waiting";
  if (v.status.stale) return "stale";
  return "live";
}

function updateConnection() {
  const cs = connectionState();
  const v = state.view;
  const pill = $("conn");
  const banner = $("banner");
  let text, cls, bannerText = null, bannerWarn = false;
  if (cs === "disconnected") {
    text = "Disconnected"; cls = "pill-bad";
    bannerText = "Lost connection to SolarMon. Is `solarmon run` still running? Reconnecting…";
  } else if (cs === "waiting") {
    text = "Waiting for data"; cls = "pill-wait";
    bannerText = "SolarMon is running but hasn't received anything from the MATE3s yet.";
    bannerWarn = true;
  } else if (cs === "stale") {
    text = `No data for ${Math.round(v.status.age_s)} s`; cls = "pill-bad";
    bannerText = `No data from the MATE3s for ${Math.round(v.status.age_s)} seconds. Values shown are the last received.`;
  } else {
    text = `Live · ${num(v.status.age_s, 1)} s ago`; cls = "pill-live";
  }
  pill.className = `pill ${cls}`;
  setText($("conn-text"), text);
  banner.hidden = !bannerText;
  if (bannerText) {
    setText(banner, bannerText);
    banner.classList.toggle("warn", bannerWarn);
  }
  document.body.classList.toggle("stale", cs !== "live");
  setText($("clock"), new Date().toLocaleString([], { weekday: "short", hour: "2-digit", minute: "2-digit" }));
  return cs;
}

// ------------------------------------------------------------------ render
function render() {
  const v = state.view;
  if (!v) return;
  // Each part renders independently, so a problem in one card can't freeze the others.
  const parts = [
    () => renderSolar(v.solar),
    () => renderBattery(v.battery),
    () => renderInverter(v.inverter),
    () => renderGenerator(v.generator),
    () => renderLoads(v.loads),
    () => renderEvents(v.events),
    () => renderToday(v.battery),
    () => renderFooter(v.status),
  ];
  for (const part of parts) {
    try { part(); } catch (err) { console.error("render failed:", err); }
  }
  const cs = updateConnection();
  if (state.layoutDirty) layoutWires();
  updateWires(v.flows, cs === "live");
}

function renderSolar(solar) {
  setBig($("solar-w"), $("solar-w-unit"), solar.total_pv_w);
  setText($("solar-kwh"), `${num(solar.kwh_today, 1)} kWh today`);

  const list = $("cc-list");
  const keys = solar.controllers.map((c) => c.port).join(",");
  if (keys !== state.ccKeys) {
    state.ccKeys = keys;
    const tpl = $("cc-template");
    list.replaceChildren(
      ...solar.controllers.map((c) => {
        const node = tpl.content.firstElementChild.cloneNode(true);
        node.id = `node-cc${c.port}`;
        return node;
      }),
    );
    state.layoutDirty = true;
  }
  for (const c of solar.controllers) {
    const card = $(`node-cc${c.port}`);
    const q = (sel) => card.querySelector(sel);
    setText(q(".name"), c.name);
    setBadge(q(".mode"), c.online ? c.mode : "Offline", c.online ? modeClass(c.mode) : "red");
    setBig(q(".pv-w"), q(".pv-unit"), c.pv_power_w);
    setText(q(".pv-detail"), `${c.pv_voltage_v} V × ${c.pv_current_a} A`);
    q(".charge-detail").replaceChildren(
      "→ ", strong(`${num(c.charge_current_a, 1)} A`), ` · ${powerText(c.charge_power_w)} to inverter`,
    );
    const ah = c.ah_today === null ? "" : ` · ${c.ah_today} Ah`;
    setText(q(".today"), `Today ${num(c.kwh_today, 1)} kWh${ah}${c.aux_active ? ` · AUX ${c.aux_mode} on` : ""}`);
    q(".peak").replaceChildren(...peakText(c.peak_today_w, c.peak_today_at));
    setAlerts(q(".alerts"), c.errors, []);
    card.classList.toggle("offline", !c.online);
    sparkline(q(".spark"), state.trends[`pv_w:${c.port}`], { min: 0 });
  }
}

function peakText(w, at) {
  if (!w) return ["Peak today –"];
  const when = new Date(at).toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
  return ["Peak today ", strong(powerText(w)), ` at ${when}`];
}

function strong(text) {
  const s = document.createElement("strong");
  s.textContent = text;
  return s;
}

function renderBattery(b) {
  const card = $("node-battery");
  card.hidden = !b.present;
  if (!b.present) return;
  setText($("bat-chem"), b.chemistry ? ` · ${b.chemistry}` : "");
  const st = b.state;
  setBadge($("bat-state"), st ? st[0].toUpperCase() + st.slice(1) : "", st === "charging" ? "green" : st === "discharging" ? "amber" : "");
  const soc = b.soc_pct;
  setText($("soc"), soc === null ? "–" : String(soc));
  // Waterline: the cell's inside runs from y=22 (full) to y=168 (empty); the wave crest sits ~3 units above the line
  const water = $("soc-water");
  const level = Math.max(0, Math.min(100, soc ?? 0));
  water.style.transform = soc === null ? "translateY(170px)" : `translateY(${168 - 146 * level / 100}px)`;
  water.classList.toggle("low", soc !== null && soc < 15); // red
  water.classList.toggle("mid", soc !== null && soc >= 15 && soc < 30); // amber
  water.classList.toggle("flowing", st === "charging" || st === "discharging");

  setText($("bat-v"), `${num(b.voltage_v, 1)} V`);
  const band = $("bat-band");
  setText(band, b.band ? b.band.label : "");
  band.className = `band ${b.band ? b.band.key : ""}`;
  setText($("bat-a"), b.current_a === null ? "–" : `${signed(b.current_a)} A`);
  setText($("bat-w"), b.power_w === null ? "–" : `${b.power_w > 0 ? "+" : ""}${powerText(b.power_w)}`);
  setText($("bat-ah"), b.remaining_ah === null ? "–" : `${Math.round(b.remaining_ah)} / ${Math.round(b.capacity_ah)} Ah`);
  setText($("bat-eta"), b.eta || "");
  // Today's energy in and out, as counted by the battery monitor (its day resets at its own midnight)
  const kwhIn = b.today?.todays_net_input_kwh?.value, kwhOut = b.today?.todays_net_output_kwh?.value;
  const when = (at) => new Date(at).toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
  const peaks = [];
  if (b.peak_in_today_w) peaks.push("in ", strong(powerText(b.peak_in_today_w)), ` at ${when(b.peak_in_today_at)}`);
  if (b.peak_out_today_w) peaks.push(peaks.length ? " · out " : "out ", strong(powerText(b.peak_out_today_w)), ` at ${when(b.peak_out_today_at)}`);
  $("bat-peak").replaceChildren(...(peaks.length ? ["Peak today ", ...peaks] : ["Peak today –"]));
  setText($("bat-today"), kwhIn == null && kwhOut == null ? "" : `Today in ${num(kwhIn, 1)} kWh · out ${num(kwhOut, 1)} kWh`);
  card.classList.toggle("offline", !b.online);
  card.classList.toggle("has-error", !!(b.band && (b.band.key === "critical" || b.band.key === "over")));
  sparkline($("spark-battery"), state.trends.battery_w, { zero: true });
}

function renderInverter(inv) {
  const card = $("node-inverter");
  card.hidden = !inv.present;
  if (!inv.present) return;
  setText($("inv-name"), inv.name === "Radian" ? "Radian inverter" : inv.name);
  setBadge($("inv-mode"), inv.online ? inv.mode : "Offline", inv.online ? modeClass(inv.mode) : "red");
  const input = inv.input || { total_w: 0, solar_w: 0, generator_w: 0, battery_w: 0 };
  setBig($("inv-in"), $("inv-in-unit"), input.total_w);
  $("inv-peak").replaceChildren(...peakText(input.peak_today_w, input.peak_today_at));
  const src = [["solar", "Solar", input.solar_w], ["gen", "Generator", input.generator_w], ["battery", "Battery", input.battery_w]];
  const srcKey = JSON.stringify(src);
  const sources = $("inv-sources");
  if (sources.dataset.key !== srcKey) {
    sources.dataset.key = srcKey;
    sources.replaceChildren(
      ...src.map(([cls, name, w]) => {
        const s = document.createElement("span");
        s.className = `src s-${cls}${w ? "" : " zero"}`;
        const b = document.createElement("strong");
        b.textContent = powerText(w);
        s.append(`${name} `, b);
        return s;
      }),
    );
  }
  // Input side per leg: AC input voltage, current taken from it, charger current, and inverting (DC → AC) current
  setText($("inv-in-col"), state.view && state.view.system && !state.view.system.off_grid ? "AC in" : "Gen in");
  const amps = (a) => `${num(a, 0)} A`;
  const rows = inv.legs.map((l) => [
    l.name, l.input_v ? `${l.input_v} V` : "–", amps(l.buy_current_a), amps(l.charger_current_a), amps(l.inverter_current_a),
  ]);
  const key = JSON.stringify(rows);
  const tbody = $("inv-legs");
  if (tbody.dataset.key !== key) {
    tbody.dataset.key = key;
    tbody.replaceChildren(
      ...rows.map((r) => {
        const tr = document.createElement("tr");
        for (const cell of r) {
          const td = document.createElement("td");
          td.textContent = cell;
          tr.append(td);
        }
        return tr;
      }),
    );
  }
  // The AUX output is unused and the nominal 120 Vac never changes, so neither is shown.
  // The relay output drives the generator's automatic start (AGS).
  const flags = [`Battery ${num(inv.battery_voltage_v, 1)} V`];
  if (inv.relay_on !== null) flags.push(`AGS ${inv.relay_on ? "on" : "off"}`);
  // Power-module temperatures (from Modbus): transformer is the one that matters most
  if (inv.temps) flags.push(`Modules ${fahrenheit(inv.temps.left.transformer_c)} / ${fahrenheit(inv.temps.right.transformer_c)} °F`);
  setText($("inv-flags"), flags.join(" · "));
  setAlerts($("inv-alerts"), inv.errors, inv.warnings);
  card.classList.toggle("offline", !inv.online);
}

function renderGenerator(g) {
  setText($("gen-label"), g.label || "Generator");
  const card = $("node-generator");
  card.hidden = !g.present;
  if (!g.present) return;
  setBadge($("gen-status"), g.status, g.running ? "violet" : (g.available || g.start_requested) ? "amber" : "");
  setBig($("gen-w"), $("gen-w-unit"), g.running ? g.power_w : 0);
  const how = g.start === "auto" ? "Auto start" : g.start === "manual" ? "Manual start" : null;
  let sub;
  const hz = g.frequency_hz ? ` · ${num(g.frequency_hz, 1)} Hz` : "";
  if (g.running) sub = `Output ${g.input_v} V${hz} · charging ${num(g.charging_a, 0)} A`;
  else if (g.available) sub = `Output ${g.input_v} V${hz}, not accepted yet (${g.ac_mode})`;
  else if (g.start_requested) sub = "Auto start requested, waiting for AC";
  else sub = "No generator output";
  if (how && (g.running || g.available)) sub = `${how} · ${sub}`;
  setText($("gen-sub"), sub);
  // Only on days it has run
  const peak = $("gen-peak");
  peak.hidden = !g.peak_today_w;
  if (g.peak_today_w) peak.replaceChildren(...peakText(g.peak_today_w, g.peak_today_at));
}

function renderLoads(l) {
  const card = $("node-loads");
  card.hidden = !l.present;
  if (!l.present) return;
  setBig($("load-w"), $("load-w-unit"), l.power_w);
  setText($("load-legs"), l.legs.map((x) => `${x.name} ${powerText(x.load_w)}`).join(" · "));
  setText($("load-today"), l.kwh_today === null ? "Today –" : `Today ${num(l.kwh_today, 1)} kWh · avg ${powerText(l.avg_today_w)}`);
  $("load-peak").replaceChildren(...peakText(l.peak_today_w, l.peak_today_at));
  sparkline($("spark-load"), state.trends.load_w, { min: 0 });
}

function renderEvents(events) {
  const ol = $("events");
  const key = events.map((e) => e.ts + e.description).join("|");
  if (ol.dataset.key === key) return;
  ol.dataset.key = key;
  if (!events.length) {
    const li = document.createElement("li");
    li.className = "empty";
    li.textContent = "Nothing yet. Mode changes, errors and warnings will appear here.";
    ol.replaceChildren(li);
    return;
  }
  ol.replaceChildren(
    ...events.map((e) => {
      const li = document.createElement("li");
      const t = document.createElement("time");
      t.dateTime = e.ts;
      t.textContent = localTime(e.ts);
      const dot = document.createElement("span");
      dot.className = `sev ${e.severity}`;
      const text = document.createElement("span");
      text.textContent = e.description;
      li.append(t, dot, text);
      return li;
    }),
  );
}

const TODAY_ROWS = [
  ["Net in", ["todays_net_input_ah", "todays_net_input_kwh"]],
  ["Net out", ["todays_net_output_ah", "todays_net_output_kwh"]],
  ["Lowest SOC", ["todays_min_soc"]],
  ["Days since full", ["days_since_full"]],
];
function renderToday(b) {
  const dl = $("today");
  const today = (b && b.today) || {};
  const rows = TODAY_ROWS.map(([label, keys]) => {
    const parts = keys.map((k) => today[k]).filter(Boolean).map((x) => {
      const digits = x.unit === "kWh" ? 2 : x.unit === "days" ? 1 : 0;
      return `${Number(x.value).toFixed(digits)} ${x.unit}`;
    });
    return [label, parts.length ? parts.join(" · ") : "…"];
  });
  const key = JSON.stringify(rows);
  if (dl.dataset.key === key) return;
  dl.dataset.key = key;
  dl.replaceChildren(
    ...rows.flatMap(([label, value]) => {
      const dt = document.createElement("dt");
      dt.textContent = label;
      const dd = document.createElement("dd");
      dd.textContent = value;
      return [dt, dd];
    }),
  );
}

function renderFooter(s) {
  const parts = [
    `MATE3s ${s.mac || "?"} @ ${s.source_ip || "?"}`,
    `${s.packet_rate.toFixed(1)} packets/s`,
    `${s.counters.data.toLocaleString()} data packets`,
    `${s.counters.errors} decode errors`,
  ];
  const footer = $("footer");
  const dbText = s.db ? s.db.text : "Database off (--no-db)";
  const span = document.createElement("span");
  span.textContent = dbText;
  if (s.db && !s.db.ok) span.className = "db-bad";
  const nodes = [parts.join(" · ") + " · ", span];
  if (s.modbus) {
    const m = document.createElement("span");
    m.textContent = s.modbus.text;
    if (!s.modbus.ok) m.className = "db-bad";
    nodes.push(" · ", m);
  }
  footer.replaceChildren(...nodes);
}

// --------------------------------------------------------------- sparkline
function sparkline(svg, points, opts = {}) {
  if (!svg) return;
  const w = svg.clientWidth || 200;
  const h = svg.clientHeight || 40;
  svg.setAttribute("viewBox", `0 0 ${w} ${h}`);
  svg.setAttribute("preserveAspectRatio", "none");
  if (!points || points.length < 2) {
    svg.replaceChildren();
    return;
  }
  const tEnd = points[points.length - 1][0];
  const tStart = tEnd - state.windowS;
  const vals = points.map((p) => p[1]);
  let lo = opts.min ?? Math.min(...vals);
  let hi = opts.max ?? Math.max(...vals);
  if (opts.zero) { lo = Math.min(lo, 0); hi = Math.max(hi, 0); }
  if (hi - lo < 1) { hi = lo + 1; }
  const pad = 2;
  const x = (t) => ((t - tStart) / (tEnd - tStart)) * w;
  const y = (v) => pad + (1 - (v - lo) / (hi - lo)) * (h - 2 * pad);
  const pts = points.filter((p) => p[0] >= tStart).map((p) => `${x(p[0]).toFixed(1)},${y(p[1]).toFixed(1)}`);
  const baseY = opts.zero ? y(0) : h;
  const first = pts[0].split(",")[0];
  const last = pts[pts.length - 1].split(",")[0];
  const line = document.createElementNS(SVG_NS, "polyline");
  line.setAttribute("class", "line");
  line.setAttribute("points", pts.join(" "));
  line.setAttribute("vector-effect", "non-scaling-stroke");
  const area = document.createElementNS(SVG_NS, "polygon");
  area.setAttribute("class", "area");
  area.setAttribute("points", `${first},${baseY} ${pts.join(" ")} ${last},${baseY}`);
  const children = [area, line];
  if (opts.zero) {
    const z = document.createElementNS(SVG_NS, "line");
    z.setAttribute("class", "zero");
    z.setAttribute("x1", "0"); z.setAttribute("x2", String(w));
    z.setAttribute("y1", String(baseY)); z.setAttribute("y2", String(baseY));
    children.unshift(z);
  }
  svg.replaceChildren(...children);
}

// ------------------------------------------------------------------- wires
function nodeEl(id) {
  if (id.startsWith("cc")) return $(`node-${id}`);
  return $(`node-${id}`);
}

function anchorV(el, side, box) {
  const r = el.getBoundingClientRect();
  return [r.left + r.width / 2 - box.left, (side === "bottom" ? r.bottom : r.top) - box.top];
}
function anchor(el, side, frac, box) {
  const r = el.getBoundingClientRect();
  const x = side === "right" ? r.right : r.left;
  return [x - box.left, r.top + r.height * frac - box.top];
}

function wireEnds(flow, box, ccIndex, ccCount) {
  // Inputs enter the inverter's left side, spread top to bottom: each controller, then the generator.
  const slots = ccCount + 2;
  const from = nodeEl(flow.from);
  const to = nodeEl(flow.to);
  if (!from || !to || from.hidden || to.hidden || from.closest("[hidden]") || to.closest("[hidden]")) return null;
  switch (flow.id.startsWith("cc") ? "cc" : flow.id) {
    case "cc": return [anchor(from, "right", 0.5, box), anchor(to, "left", (ccIndex + 1) / slots, box)];
    case "inverter-battery": return [anchor(from, "right", 0.35, box), anchor(to, "left", 0.5, box)];
    case "inverter-loads": return [anchor(from, "right", 0.65, box), anchor(to, "left", 0.5, box)];
    case "generator-inverter": return [anchor(from, "right", 0.5, box), anchor(to, "left", (ccCount + 1) / slots, box)];
    default: return null;
  }
}

function layoutWires() {
  state.layoutDirty = false;
  const svg = $("wires");
  if (getComputedStyle(svg).display === "none" || !state.view) return;
  const box = svg.getBoundingClientRect();
  svg.setAttribute("viewBox", `0 0 ${box.width} ${box.height}`);
  const flows = state.view.flows;
  const ccFlows = flows.filter((f) => f.id.startsWith("cc"));
  const children = [];
  const next = new Map();
  for (const flow of flows) {
    const ends = wireEnds(flow, box, ccFlows.indexOf(flow), ccFlows.length);
    if (!ends) continue;
    const [[x1, y1], [x2, y2], dir] = ends;
    let d;
    if (dir === "v") {
      d = `M ${x1} ${y1} L ${x2} ${y2}`;
    } else {
      const dx = Math.max(30, Math.abs(x2 - x1) / 2);
      d = `M ${x1} ${y1} C ${x1 + (x2 > x1 ? dx : -dx)} ${y1}, ${x2 + (x2 > x1 ? -dx : dx)} ${y2}, ${x2} ${y2}`;
    }
    const base = document.createElementNS(SVG_NS, "path");
    base.setAttribute("d", d);
    const dash = document.createElementNS(SVG_NS, "path");
    dash.setAttribute("d", d);
    const label = document.createElementNS(SVG_NS, "g");
    label.setAttribute("class", "flow-label idle");
    const rect = document.createElementNS(SVG_NS, "rect");
    rect.setAttribute("rx", "9");
    const text = document.createElementNS(SVG_NS, "text");
    text.setAttribute("text-anchor", "middle");
    text.setAttribute("dominant-baseline", "central");
    label.append(rect, text);
    children.push(base, dash, label);
    const prev = state.wires.get(flow.id);
    next.set(flow.id, { base, dash, label, rect, text, d, speed: 0, offset: prev ? prev.offset : 0, labelText: "" });
  }
  svg.replaceChildren(...children);
  state.wires = next;
  for (const w of next.values()) {
    const len = w.base.getTotalLength();
    const mid = w.base.getPointAtLength(len / 2);
    w.mid = mid;
  }
}

function updateWires(flows, live) {
  for (const flow of flows) {
    const w = state.wires.get(flow.id);
    if (!w) { state.layoutDirty = true; continue; }
    const active = live && flow.active;
    const cls = `wire ${flow.kind} ${active ? "active" : ""}`;
    w.base.setAttribute("class", `${cls} base`);
    w.dash.setAttribute("class", `${cls} dash`);
    const watts = flow.watts ?? 0;
    // px/s grows with the square root of power; negative watts run the other way
    const speed = active ? Math.sign(watts) * Math.min(170, Math.max(22, 6 * Math.sqrt(Math.abs(watts)))) : 0;
    w.speed = REDUCED_MOTION ? 0 : speed;
    const text = active ? `${flow.approx ? "≈ " : ""}${powerText(Math.abs(watts))}` : "";
    if (text !== w.labelText) {
      w.labelText = text;
      w.text.textContent = text;
      w.label.setAttribute("class", `flow-label ${text ? "" : "idle"}`);
      if (text) {
        w.text.setAttribute("x", w.mid.x);
        w.text.setAttribute("y", w.mid.y);
        const bb = w.text.getBBox();
        w.rect.setAttribute("x", bb.x - 8);
        w.rect.setAttribute("y", bb.y - 3);
        w.rect.setAttribute("width", bb.width + 16);
        w.rect.setAttribute("height", bb.height + 6);
      }
    }
  }
}

let lastFrame = performance.now();
function animate(now) {
  const dt = Math.min(0.1, (now - lastFrame) / 1000);
  lastFrame = now;
  for (const w of state.wires.values()) {
    if (!w.speed) continue;
    w.offset = (w.offset - w.speed * dt) % 1000;
    w.dash.style.strokeDashoffset = w.offset;
  }
  requestAnimationFrame(animate);
}

// -------------------------------------------------------------------- boot
const ro = new ResizeObserver(() => {
  state.layoutDirty = true;
  requestAnimationFrame(() => {
    if (state.layoutDirty && state.view) {
      layoutWires();
      updateWires(state.view.flows, connectionState() === "live");
      for (const w of state.wires.values()) w.labelText = null; // force label re-measure
      updateWires(state.view.flows, connectionState() === "live");
    }
  });
});
ro.observe($("flow"));
document.querySelectorAll("#flow .card, #flow .col").forEach((el) => ro.observe(el));
new MutationObserver(() => {
  document.querySelectorAll("#cc-list .card").forEach((el) => ro.observe(el));
}).observe($("cc-list"), { childList: true });

setInterval(() => {
  if (!state.view) return;
  const cs = updateConnection();
  updateWires(state.view.flows, cs === "live"); // freeze the flows when data stops
}, 1000);
connect();
requestAnimationFrame(animate);
