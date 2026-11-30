"""History, energy and events queries for the dashboard (read-only, from the database).

Short ranges read the 1-second tables; longer ones (or ranges older than the 1-second
detail) read the 1-minute rollups. Every series comes back on one shared time axis of
fixed-size buckets; a bucket with no data is null, so charts show gaps instead of
drawing lines across them.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

import psycopg

from ..config import Settings
from ..performance import BASELINE_MIN_DAYS

STEPS_S = [5, 10, 15, 30, 60, 120, 300, 600, 900, 1800, 3600, 7200, 10800, 21600, 43200, 86400]
RANGES = {"1h": 3600, "6h": 6 * 3600, "24h": 86400, "7d": 7 * 86400, "30d": 30 * 86400, "90d": 90 * 86400}
TARGET_POINTS = 720
ORIGIN = "2000-01-01 00:00"  # local midnight, so buckets line up with the clock

EVENT_GROUPS = {
    "modes": ["mode_change", "ac_mode_change", "ac_input_selected", "charge_params"],
    "generator": ["generator_start", "generator_stop", "relay"],
    "problems": ["error_set", "error_cleared", "warning_set", "warning_cleared"],
    "stream": ["stream_paused", "stream_stopped", "stream_resumed", "device_offline", "device_online", "device_detected"],
    "aux": ["aux"],
    "solar": ["array_underperforming", "array_ratio_shift", "array_normal"],
}


def pick_step(span_s: float, target: int = TARGET_POINTS) -> int:
    for s in STEPS_S:
        if span_s / s <= target:
            return s
    return STEPS_S[-1]


async def _connect(conninfo: dict) -> psycopg.AsyncConnection:
    return await psycopg.AsyncConnection.connect(**conninfo, connect_timeout=5, autocommit=True)


def _num(x, nd=None):
    if x is None:
        return None
    return round(float(x), nd) if nd is not None else round(float(x))


# ------------------------------------------------------------------ history
_DETAIL = {
    "cc": """
        SELECT date_bin(%(step)s, ts, %(origin)s::timestamptz) b, port,
               avg(pv_power_w), avg(charge_power_w), mode() WITHIN GROUP (ORDER BY charger_mode)
        FROM charge_controller_readings WHERE ts >= %(from)s AND ts < %(to)s GROUP BY 1, 2""",
    "bm": """
        SELECT date_bin(%(step)s, ts, %(origin)s::timestamptz) b,
               avg(state_of_charge_pct), avg(battery_voltage_v), avg(battery_current_a), avg(battery_power_w)
        FROM battery_monitor_readings WHERE ts >= %(from)s AND ts < %(to)s GROUP BY 1""",
    "inv": """
        SELECT date_bin(%(step)s, ts, %(origin)s::timestamptz) b,
               avg(total_load_power_w), avg(l1_load_power_w), avg(l2_load_power_w),
               avg(coalesce(l1_buy_current_a * coalesce(nullif(l1_gen_input_v, 0), nullif(l1_grid_input_v, 0), l1_output_v), 0)
                 + coalesce(l2_buy_current_a * coalesce(nullif(l2_gen_input_v, 0), nullif(l2_grid_input_v, 0), l2_output_v), 0)),
               mode() WITHIN GROUP (ORDER BY operating_mode)
        FROM inverter_readings WHERE ts >= %(from)s AND ts < %(to)s GROUP BY 1""",
    "mb": """
        SELECT date_bin(%(step)s, ts, %(origin)s::timestamptz) b,
               avg(ac_input_hz) FILTER (WHERE ac_input_hz > 0),
               max(l_transformer_c), max(r_transformer_c), max(greatest(l_fet_c, r_fet_c))
        FROM inverter_modbus_readings WHERE ts >= %(from)s AND ts < %(to)s GROUP BY 1""",
}
_MINUTE = {
    "cc": """
        SELECT date_bin(%(step)s, minute, %(origin)s::timestamptz) b, port,
               sum(pv_power_w * samples)::float / sum(samples), sum(charge_power_w * samples)::float / sum(samples),
               mode() WITHIN GROUP (ORDER BY charger_mode)
        FROM charge_controller_1min WHERE minute >= %(from)s AND minute < %(to)s GROUP BY 1, 2""",
    "bm": """
        SELECT date_bin(%(step)s, minute, %(origin)s::timestamptz) b,
               avg(state_of_charge_pct), sum(battery_voltage_v * samples) / sum(samples),
               sum(battery_current_a * samples) / sum(samples), sum(battery_power_w * samples)::float / sum(samples)
        FROM battery_monitor_1min WHERE minute >= %(from)s AND minute < %(to)s GROUP BY 1""",
    "inv": """
        SELECT date_bin(%(step)s, minute, %(origin)s::timestamptz) b,
               sum(load_power_w * samples)::float / sum(samples), sum(l1_load_power_w * samples)::float / sum(samples),
               sum(l2_load_power_w * samples)::float / sum(samples), sum(gen_power_w * samples)::float / sum(samples),
               mode() WITHIN GROUP (ORDER BY operating_mode)
        FROM inverter_1min WHERE minute >= %(from)s AND minute < %(to)s GROUP BY 1""",
    "mb": """
        SELECT date_bin(%(step)s, minute, %(origin)s::timestamptz) b,
               avg(ac_input_hz), max(l_transformer_max_c), max(r_transformer_max_c),
               max(greatest(l_fet_max_c, r_fet_max_c))
        FROM inverter_modbus_1min WHERE minute >= %(from)s AND minute < %(to)s GROUP BY 1""",
}


def _spread(rows: list[tuple], times: list[float], step: int, nvals: int) -> list[list]:
    """Average weather records into the chart's buckets, weighted by overlap.

    rows: (interval start, interval seconds, value, value, ...) sorted by time; returns one
    list per value. A bucket shorter than a record takes that record's value, so lines
    don't break between 5- or 15-minute records.
    """
    n = len(times)
    out = [[None] * n for _ in range(nvals)]
    j = 0
    for i, t0 in enumerate(times):
        t1 = t0 + step
        while j < len(rows) and rows[j][0].timestamp() + rows[j][1] <= t0:
            j += 1
        sums, weights = [0.0] * nvals, [0.0] * nvals
        k = j
        while k < len(rows) and rows[k][0].timestamp() < t1:
            a = rows[k][0].timestamp()
            w = min(t1, a + rows[k][1]) - max(t0, a)
            if w > 0:
                for v in range(nvals):
                    x = rows[k][2 + v]
                    if x is not None:
                        sums[v] += w * float(x)
                        weights[v] += w
            k += 1
        for v in range(nvals):
            if weights[v]:
                out[v][i] = sums[v] / weights[v]
    return out


def _rounded(values: list, nd: int | None) -> list:
    return [None if v is None else (round(v) if nd is None else round(v, nd)) for v in values]


def _bands(times: list[float], labels: list[str | None], step: int) -> list[list]:
    """Collapse per-bucket labels into [start, end, label] intervals (None = no data)."""
    out: list[list] = []
    for t, lab in zip(times, labels):
        if lab is None:
            continue
        if out and out[-1][2] == lab and abs(out[-1][1] - t) < 1e-6:
            out[-1][1] = t + step
        else:
            out.append([t, t + step, lab])
    return out


async def history(conninfo: dict, settings: Settings, start: datetime, end: datetime) -> dict:
    span = (end - start).total_seconds()
    step = pick_step(span)
    async with await _connect(conninfo) as conn:
        detail_from = (await (await conn.execute("SELECT min(ts) FROM inverter_readings")).fetchone())[0]
        use_detail = step < 60 and detail_from is not None and detail_from <= start + timedelta(seconds=step)
        if step < 60 and not use_detail:
            step = 60
        queries = _DETAIL if use_detail else _MINUTE
        p = {"step": timedelta(seconds=step), "origin": ORIGIN, "from": start, "to": end}
        first = (await (await conn.execute(
            "SELECT date_bin(%(step)s, %(from)s::timestamptz, %(origin)s::timestamptz)", p)).fetchone())[0]
        cc = await (await conn.execute(queries["cc"], p)).fetchall()
        bm = await (await conn.execute(queries["bm"], p)).fetchall()
        inv = await (await conn.execute(queries["inv"], p)).fetchall()
        mb = await (await conn.execute(queries["mb"], p)).fetchall()
        names = dict(await (await conn.execute(
            "SELECT port, coalesce(name, model) FROM devices WHERE device_type = 3 ORDER BY port")).fetchall())
        wx = await (await conn.execute(
            "SELECT ts, 900, ghi_wm2, air_temp_c FROM weather_model WHERE ts > %(from)s::timestamptz - interval '15 minutes' "
            "AND ts < %(to)s ORDER BY ts", p)).fetchall()
        st = await (await conn.execute(
            "SELECT ts, interval_s, temp_c, hum_pct, wind_avg_ms, solar_wm2 FROM weather_station WHERE sensor = 'iss' "
            "AND ts > %(from)s::timestamptz - interval '1 hour' AND ts < %(to)s ORDER BY ts", p)).fetchall()
        aq = await (await conn.execute(
            "SELECT ts, interval_s, pm2p5_ugm3 FROM weather_station WHERE sensor = 'airlink' "
            "AND ts > %(from)s::timestamptz - interval '1 hour' AND ts < %(to)s ORDER BY ts", p)).fetchall()
        runs = await (await conn.execute(
            "SELECT started_at, coalesce(stopped_at, now()), start_kind FROM generator_runs "
            "WHERE started_at < %(to)s AND coalesce(stopped_at, now()) > %(from)s ORDER BY started_at", p)).fetchall()

    times: list[float] = []
    t = first
    while t < end:
        times.append(t.timestamp())
        t += timedelta(seconds=step)
    index = {round(x): i for i, x in enumerate(times)}
    n = len(times)

    def blank():
        return [None] * n

    ports = sorted(names)
    pv = {p_: blank() for p_ in ports}
    charge_by_port = {p_: blank() for p_ in ports}
    modes = {p_: blank() for p_ in ports}
    for b, port, pv_w, ch_w, mode in cc:
        i = index.get(round(b.timestamp()))
        if i is None:
            continue
        if port not in pv:
            pv[port], charge_by_port[port], modes[port] = blank(), blank(), blank()
        pv[port][i], charge_by_port[port][i], modes[port][i] = _num(pv_w), _num(ch_w), mode
    solar, charge = blank(), blank()
    for i in range(n):
        vals = [pv[p_][i] for p_ in pv if pv[p_][i] is not None]
        solar[i] = sum(vals) if vals else None
        chs = [charge_by_port[p_][i] for p_ in charge_by_port if charge_by_port[p_][i] is not None]
        charge[i] = sum(chs) if chs else None

    soc, bv, ba, bw = blank(), blank(), blank(), blank()
    for b, s, v, a, w in bm:
        i = index.get(round(b.timestamp()))
        if i is not None:
            soc[i], bv[i], ba[i], bw[i] = _num(s, 1), _num(v, 2), _num(a, 1), _num(w)
    load, l1, l2, gen, inv_mode = blank(), blank(), blank(), blank(), blank()
    for b, lw, a, b2, g, m in inv:
        i = index.get(round(b.timestamp()))
        if i is not None:
            load[i], l1[i], l2[i], gen[i], inv_mode[i] = _num(lw), _num(a), _num(b2), _num(g), m

    hz, lx, rx, fet = blank(), blank(), blank(), blank()
    for b, f, a, b2, c in mb:
        i = index.get(round(b.timestamp()))
        if i is not None:
            hz[i], lx[i], rx[i], fet[i] = _num(f, 2), _num(a), _num(b2), _num(c)

    sun, air_temp = _spread(wx, times, step, 2)
    out_t, out_h, wind, sun_meas = _spread(st, times, step, 4)
    (pm,) = _spread(aq, times, step, 1)

    no_data = [solar[i] is None and soc[i] is None and load[i] is None for i in range(n)]
    gaps = [[a, b] for a, b, _ in _bands(times, ["gap" if g else None for g in no_data], step)]
    now = datetime.now(timezone.utc)
    return {
        "from": start.isoformat(), "to": end.isoformat(), "step_s": step,
        "source": "1s" if use_detail else "1min",
        "t": times,
        "controllers": [{"port": p_, "name": names.get(p_, f"Port {p_:02d}")} for p_ in sorted(pv)],
        "series": {
            "pv_w": {str(p_): v for p_, v in pv.items()}, "solar_w": solar, "charge_w": charge,
            "soc": soc, "battery_v": bv, "battery_a": ba, "battery_w": bw,
            "load_w": load, "l1_load_w": l1, "l2_load_w": l2, "gen_w": gen,
            "gen_hz": hz, "l_transformer_c": lx, "r_transformer_c": rx, "fet_max_c": fet,
            "sun_wm2": _rounded(sun, None), "air_temp_c": _rounded(air_temp, 1),
            "sun_measured_wm2": _rounded(sun_meas, None), "outdoor_temp_c": _rounded(out_t, 1),
            "outdoor_hum_pct": _rounded(out_h, None), "wind_ms": _rounded(wind, 1), "pm2p5_ugm3": _rounded(pm, 1),
        },
        "bands": {
            "charger": {str(p_): _bands(times, m, step) for p_, m in modes.items()},
            "inverter": _bands(times, inv_mode, step),
            "generator": [[a.timestamp(), min(b, now).timestamp(), k] for a, b, k in runs],
            "gaps": gaps,
        },
    }


# ------------------------------------------------------------------- energy
def _day_weather(w, st=None) -> dict:
    """Modeled sunlight and weather for a day, overlaid with the station's measurements.

    Sun hours come from the station's solar sensor when it covered at least 90% of the day,
    otherwise from the model.
    """
    out = {"sun_kwh_m2": None, "sun_source": None, "sun_model_kwh_m2": None, "sun_intervals": 0,
           "cloud_pct": None, "air_min_c": None, "air_max_c": None, "air_source": None,
           "rain_mm": None, "wind_hi_ms": None, "pm2p5_avg": None, "pm2p5_max": None}
    if w is not None:
        sk, iv, cl, tmin, tmax = w
        out.update(sun_kwh_m2=_num(sk, 2), sun_source="model", sun_model_kwh_m2=_num(sk, 2), sun_intervals=iv,
                   cloud_pct=cl, air_min_c=_num(tmin, 1), air_max_c=_num(tmax, 1), air_source="model")
    if st is not None:
        tmin, tmax, rain, gust, sun, cov, pm_avg, pm_max = st
        if tmin is not None:
            out.update(air_min_c=_num(tmin, 1), air_max_c=_num(tmax, 1), air_source="station")
        out.update(rain_mm=_num(rain, 1), wind_hi_ms=_num(gust, 1), pm2p5_avg=_num(pm_avg, 1), pm2p5_max=_num(pm_max, 1))
        if sun is not None and cov is not None and float(cov) >= 90:
            out.update(sun_kwh_m2=_num(sun, 2), sun_source="station")
    return out


async def energy(conninfo: dict, days: int, today: date | None = None) -> dict:
    async with await _connect(conninfo) as conn:
        today = today or (await (await conn.execute("SELECT current_date")).fetchone())[0]
        since = today - timedelta(days=days - 1)
        rows = await (await conn.execute(
            """
            SELECT day, solar_kwh, battery_in_kwh, battery_out_kwh, load_kwh, load_peak_w, soc_min_pct, soc_max_pct,
                   battery_min_v, battery_max_v, generator_run_s, generator_kwh, generator_starts,
                   coverage_pct, pauses, pause_s, complete
            FROM daily_summary WHERE day >= %s ORDER BY day
            """, (since,))).fetchall()
        solar = await (await conn.execute(
            "SELECT day, port, energy_kwh FROM solar_daily WHERE day >= %s", (since,))).fetchall()
        names = dict(await (await conn.execute(
            "SELECT port, coalesce(name, model) FROM devices WHERE device_type = 3 ORDER BY port")).fetchall())
        wx = await (await conn.execute(
            "SELECT day, sun_kwh_m2, intervals, daylight_cloud_pct, air_temp_min_c, air_temp_max_c "
            "FROM weather_daily WHERE day >= %s", (since,))).fetchall()
        conds = await (await conn.execute(
            "SELECT day, clear_sky_kwh_m2, clearness, is_clear, complete FROM solar_conditions_daily WHERE day >= %s",
            (since,))).fetchall()
        perf = await (await conn.execute(
            "SELECT day, port, curtailed_pct, yield_kwh_per_sun, baseline_yield, baseline_days, expected_kwh, "
            "performance_pct, peer_ratio, peer_baseline, eligible FROM array_performance_daily WHERE day >= %s",
            (since,))).fetchall()
        learned = await (await conn.execute(
            "SELECT port, count(*) FILTER (WHERE eligible), max(day) FILTER (WHERE eligible) FROM array_performance_daily "
            "WHERE day > current_date - 45 GROUP BY port")).fetchall()
        sx = await (await conn.execute(
            "SELECT day, temp_min_c, temp_max_c, rain_mm, wind_hi_ms, sun_kwh_m2, sun_coverage_pct, pm2p5_avg_ugm3, "
            "pm2p5_max_ugm3 FROM weather_station_daily WHERE day >= %s", (since,))).fetchall()
        year = await (await conn.execute(
            "SELECT day, solar_kwh FROM daily_summary WHERE day > %s ORDER BY day", (today - timedelta(days=365),))).fetchall()
        runs = await (await conn.execute(
            """
            SELECT started_at, stopped_at, start_kind, run_s, energy_kwh, start_battery_v, start_soc_pct,
                   stop_battery_v, stop_soc_pct, ongoing
            FROM generator_runs WHERE started_at >= %s::date::timestamptz ORDER BY started_at DESC LIMIT 200
            """, (since,))).fetchall()
    by_day: dict = {}
    for d, port, kwh in solar:
        by_day.setdefault(d, {})[str(port)] = _num(kwh, 1)
    weather = {d: (sk, iv, cl, tmin, tmax) for d, sk, iv, cl, tmin, tmax in wx}
    station = {r[0]: r[1:] for r in sx}
    cond_by_day = {d: {"clear_sky_kwh_m2": _num(cs, 2), "clearness": _num(c, 2), "clear": ic, "complete": cp}
                   for d, cs, c, ic, cp in conds}
    perf_by_day: dict = {}
    for d, port, cur, y, by, bd, ek, pp, pr, pb, el in perf:
        perf_by_day.setdefault(d, {})[str(port)] = {
            "curtailed_pct": _num(cur, 1), "yield": _num(y, 2), "baseline_yield": _num(by, 2), "baseline_days": bd,
            "expected_kwh": _num(ek, 1), "performance_pct": _num(pp, 1), "peer_ratio": _num(pr, 2),
            "peer_baseline": _num(pb, 2), "eligible": el}
    out_days = [
        {
            "day": d.isoformat(), "solar_kwh": _num(s, 2), "controllers": by_day.get(d, {}),
            "battery_in_kwh": _num(bi, 2), "battery_out_kwh": _num(bo, 2), "load_kwh": _num(lk, 2),
            "load_peak_w": lp, "soc_min": smin, "soc_max": smax, "battery_min_v": _num(vmin, 1),
            "battery_max_v": _num(vmax, 1), "generator_hours": round(gs / 3600, 2), "generator_kwh": _num(gk, 2),
            "generator_starts": gst, "coverage_pct": _num(cov, 1), "pauses": pz, "pause_s": pzs, "complete": comp,
            **_day_weather(weather.get(d), station.get(d)),
            "conditions": cond_by_day.get(d), "performance": perf_by_day.get(d, {}),
        }
        for d, s, bi, bo, lk, lp, smin, smax, vmin, vmax, gs, gk, gst, cov, pz, pzs, comp in rows
    ]
    return {
        "days": out_days,
        "controllers": [{"port": p_, "name": n} for p_, n in names.items()],
        "year": [{"day": d.isoformat(), "solar_kwh": _num(k, 2)} for d, k in year],
        "learning": {
            "needed_days": BASELINE_MIN_DAYS,
            "arrays": {str(p_): {"clear_days": n, "last_clear_day": last.isoformat() if last else None} for p_, n, last in learned},
        },
        "runs": [
            {
                "started_at": a.isoformat(), "stopped_at": b.isoformat() if b else None, "kind": k, "run_s": rs,
                "energy_kwh": _num(e, 2), "start_battery_v": _num(sv, 1), "start_soc": ss,
                "stop_battery_v": _num(tv, 1), "stop_soc": ts_, "ongoing": og,
            }
            for a, b, k, rs, e, sv, ss, tv, ts_, og in runs
        ],
    }


# ------------------------------------------------------------------- events
async def events(conninfo: dict, limit: int = 100, before_id: int | None = None, group: str | None = None,
                 severity: str | None = None, port: int | None = None, q: str | None = None) -> dict:
    where, params = ["true"], {}
    if before_id:
        where.append("id < %(before)s")
        params["before"] = before_id
    if group:
        kinds = EVENT_GROUPS.get(group)
        if kinds is None:  # "other"
            where.append("NOT (kind = ANY(%(known)s))")
            params["known"] = [k for ks in EVENT_GROUPS.values() for k in ks]
        else:
            where.append("kind = ANY(%(kinds)s)")
            params["kinds"] = kinds
    if severity:
        where.append("severity = %(sev)s")
        params["sev"] = severity
    if port is not None:
        where.append("port = %(port)s")
        params["port"] = port
    if q:
        where.append("description ILIKE %(q)s")
        params["q"] = f"%{q}%"
    params["limit"] = max(1, min(limit, 500))
    sql = f"""
        WITH e AS (
            SELECT id, ts, port, kind, severity, description,
                   CASE WHEN kind IN ('mode_change', 'ac_mode_change')
                        THEN lead(ts) OVER (PARTITION BY port, kind ORDER BY ts, id) END AS next_ts
            FROM events
        )
        SELECT e.id, e.ts, e.port, e.kind, e.severity, e.description,
               extract(epoch FROM coalesce(e.next_ts,
                   CASE WHEN e.kind = 'generator_start' THEN
                        (SELECT min(s.ts) FROM events s WHERE s.kind = 'generator_stop' AND s.ts > e.ts) END) - e.ts)
        FROM e WHERE {' AND '.join(where)}
        ORDER BY e.ts DESC, e.id DESC LIMIT %(limit)s
    """
    async with await _connect(conninfo) as conn:
        rows = await (await conn.execute(sql, params)).fetchall()
        devices = await (await conn.execute("SELECT port, coalesce(name, model) FROM devices ORDER BY port")).fetchall()
    return {
        "events": [
            {"id": i, "ts": ts.isoformat(), "port": p_, "kind": k, "severity": s, "description": d,
             "duration_s": _num(dur) if dur is not None else None}
            for i, ts, p_, k, s, d, dur in rows
        ],
        "groups": list(EVENT_GROUPS) + ["other"],
        "devices": [{"port": p_, "name": n} for p_, n in devices],
        "more": len(rows) == params["limit"],
    }
