/* SolarMon Live page: the weather strip. Station readings and modeled sunlight from /api/weather. */
"use strict";

const WX_REFRESH_MS = 60 * 1000; // the station's current conditions update about once a minute

const CARDINAL = ["N", "NNE", "NE", "ENE", "E", "ESE", "SE", "SSE", "S", "SSW", "SW", "WSW", "W", "WNW", "NW", "NNW"];
function cardinal(deg) {
  return deg === null || deg === undefined ? "" : CARDINAL[Math.round(deg / 22.5) % 16];
}
const mph = (ms) => (ms === null || ms === undefined ? null : ms * 2.23694);
const inches = (mm) => (mm === null || mm === undefined ? null : mm / 25.4);
const inHg = (hpa) => (hpa === null || hpa === undefined ? null : hpa / 33.8639);
const clock = (iso) => new Date(iso).toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });

function aqiLabel(aqi) {
  if (aqi === null || aqi === undefined) return "";
  if (aqi <= 50) return "good";
  if (aqi <= 100) return "moderate";
  if (aqi <= 150) return "unhealthy for sensitive groups";
  if (aqi <= 200) return "unhealthy";
  return "very unhealthy";
}

// Small line icons, drawn in currentColor on a 64×64 grid
const WX_SUN = '<circle class="sun" cx="32" cy="32" r="11"/><g class="rays"><path d="M32 8v7M32 49v7M8 32h7M49 32h7M15 15l5 5M44 44l5 5M15 49l5-5M44 20l5-5"/></g>';
const WX_CLOUD = (dx = 0, dy = 0) =>
  `<path class="cloud" transform="translate(${dx} ${dy})" d="M20 48h26a10 10 0 0 0 0-20 14 14 0 0 0-27-2 11 11 0 0 0 1 22z"/>`;
const WX_ICONS = {
  "Clear": WX_SUN,
  "Clear night": '<path class="moon" d="M40 12a20 20 0 1 0 12 30 16 16 0 0 1-12-30z"/>',
  "Partly cloudy": `<g transform="translate(-8 -8) scale(.8)">${WX_SUN}</g>${WX_CLOUD(4, 6)}`,
  "Mostly cloudy": `<g transform="translate(-10 -10) scale(.6)">${WX_SUN}</g>${WX_CLOUD(2, 4)}`,
  "Overcast": `${WX_CLOUD(-6, -4)}${WX_CLOUD(4, 6)}`,
  "Rain": `${WX_CLOUD(0, -6)}<g class="drops"><path d="M22 50l-3 7M32 50l-3 7M42 50l-3 7"/></g>`,
};

function renderWeather(w) {
  const card = $("weather");
  card.hidden = !w.present;
  if (!w.present) return;
  const st = w.station;
  const sun = w.sun || {};
  const cond = w.condition || "";

  card.classList.toggle("night", !w.daylight);
  card.classList.toggle("grey", w.daylight && (cond === "Overcast" || cond === "Rain" || cond === "Mostly cloudy"));
  const icon = WX_ICONS[cond] || WX_ICONS[w.daylight ? "Partly cloudy" : "Clear night"];
  if ($("wx-icon").dataset.cond !== cond) {
    $("wx-icon").innerHTML = icon;
    $("wx-icon").dataset.cond = cond;
  }
  setText($("wx-cond"), cond);

  // Now: the station's reading, or the model's air temperature without one
  const temp = st ? st.temp_c : sun.model_temp_c;
  setText($("wx-temp"), fahrenheit(temp));
  const parts = [];
  if (st) {
    if (st.hum_pct !== null) parts.push(`Humidity ${st.hum_pct}%`);
    const wind = mph(st.wind_ms);
    if (wind !== null && wind < 0.5 && !(mph(st.gust_ms) >= 1)) parts.push("Wind calm");
    else if (wind !== null) {
      const gust = mph(st.gust_ms);
      parts.push(`Wind ${Math.round(wind)} mph ${cardinal(st.wind_dir_deg)}${gust !== null && gust >= 1 ? `, gusts ${Math.round(gust)}` : ""}`);
    }
    if (st.bar_hpa !== null) {
      const ch = st.bar_change_3h_hpa;
      const trend = ch === null ? "" : ch >= 1 ? " rising" : ch <= -1 ? " falling" : " steady";
      parts.push(`${num(inHg(st.bar_hpa), 2)} inHg${trend}`);
    }
  } else {
    parts.push("Modeled (no station reading in the last 2 h)");
  }
  setText($("wx-detail"), parts.join(" · "));
  setText($("wx-at"), st ? (st.live ? `Station, live at ${clock(st.at)}` : `Station record to ${clock(st.at)}`) : "");

  // Sunlight
  const now = [];
  if (sun.ghi_wm2 !== undefined) {
    now.push(`${sun.ghi_wm2} W/m²`);
    if (sun.pct_of_clear !== null && sun.pct_of_clear !== undefined) now.push(`${sun.pct_of_clear}% of clear sky`);
    if (sun.cloud_pct !== null) now.push(`cloud ${sun.cloud_pct}%`);
    now.push(`at ${clock(sun.to)}`);
  }
  setText($("wx-sun-now"), now.join(" · "));
  const times = [];
  if (sun.sunrise) times.push(`Sunrise ${clock(sun.sunrise)}`);
  if (sun.sunset) times.push(`Sunset ${clock(sun.sunset)}`);
  setText($("wx-sun-times"), times.join(" · "));
  sunChart($("wx-sun-chart"), sun);

  // Today
  const rows = [];
  const t = w.today;
  if (t && t.temp_min_c !== null) rows.push(["Temperature", `${fahrenheit(t.temp_min_c)}–${fahrenheit(t.temp_max_c)} °F`]);
  if (sun.today_kwh_m2 !== undefined) {
    const of = sun.clear_so_far_kwh_m2 ? ` (clear sky ${num(sun.clear_so_far_kwh_m2, 1)})` : "";
    rows.push(["Sunlight so far", `${num(sun.today_kwh_m2, 1)} kWh/m²${of}`]);
  }
  if (sun.clear_day_kwh_m2) rows.push(["Clear-sky day", `${num(sun.clear_day_kwh_m2, 1)} kWh/m²`]);
  if (t && t.rain_mm !== null) rows.push(["Rain", `${num(inches(t.rain_mm), 2)} in`]);
  if (t && t.gust_ms !== null) rows.push(["Top gust", `${Math.round(mph(t.gust_ms))} mph`]);
  if (w.air && w.air.aqi !== null) rows.push(["Air quality", `AQI ${w.air.aqi}, ${aqiLabel(w.air.aqi)}`]);
  const dl = $("wx-today");
  const key = JSON.stringify(rows);
  if (dl.dataset.key !== key) {
    dl.dataset.key = key;
    dl.replaceChildren(...rows.flatMap(([k, v]) => {
      const dt = document.createElement("dt");
      const dd = document.createElement("dd");
      dt.textContent = k;
      dd.textContent = v;
      return [dt, dd];
    }));
  }
}

// Today's modeled sunlight (filled) against the clear-sky curve (dashed), sunrise to sunset
function sunChart(svg, sun) {
  const W = 600, H = 120, PAD = 6;
  const curve = (sun.clear_curve || []).map(([t, v]) => [Date.parse(t) + 450000, v]); // interval middles
  const series = (sun.series || []).map(([t, v]) => [Date.parse(t) + 450000, v]);
  const dayStart = Date.parse(sun.day_start);
  let t0 = sun.sunrise ? Date.parse(sun.sunrise) - 3600000 : dayStart + 5 * 3600000;
  let t1 = sun.sunset ? Date.parse(sun.sunset) + 3600000 : dayStart + 19 * 3600000;
  const peak = Math.max(100, ...curve.map((p) => p[1]), ...series.map((p) => p[1]));
  const x = (t) => ((t - t0) / (t1 - t0)) * W;
  const y = (v) => H - PAD - (v / peak) * (H - 2 * PAD);
  const inRange = (p) => p[0] >= t0 - 900000 && p[0] <= t1 + 900000;
  const line = (pts) => pts.filter(inRange).map((p, i) => `${i ? "L" : "M"}${x(p[0]).toFixed(1)},${y(p[1]).toFixed(1)}`).join("");
  const pts = series.filter(inRange);
  let area = "";
  if (pts.length) {
    area = `M${x(pts[0][0]).toFixed(1)},${y(0)}` + pts.map((p) => `L${x(p[0]).toFixed(1)},${y(p[1]).toFixed(1)}`).join("")
      + `L${x(pts[pts.length - 1][0]).toFixed(1)},${y(0)}Z`;
  }
  const nowX = x(Date.now());
  const noon = (t0 + t1) / 2;
  svg.setAttribute("viewBox", `0 0 ${W} ${H}`);
  svg.setAttribute("preserveAspectRatio", "none");
  svg.innerHTML =
    `<line class="base" x1="0" x2="${W}" y1="${y(0)}" y2="${y(0)}"/>` +
    `<line class="tick" x1="${x(noon)}" x2="${x(noon)}" y1="${PAD}" y2="${y(0)}"/>` +
    `<path class="clear" d="${line(curve)}"/>` +
    (area ? `<path class="model-area" d="${area}"/><path class="model" d="${line(series)}"/>` : "") +
    (nowX > 0 && nowX < W ? `<line class="now" x1="${nowX}" x2="${nowX}" y1="0" y2="${H}"/>` : "");
}

async function refreshWeather() {
  try {
    const r = await fetch("/api/weather", { cache: "no-store" });
    if (r.ok) renderWeather(await r.json());
  } catch {
    /* keep the last reading; the next refresh will try again */
  }
}
refreshWeather();
setInterval(refreshWeather, WX_REFRESH_MS);
document.addEventListener("visibilitychange", () => { if (!document.hidden) refreshWeather(); });
