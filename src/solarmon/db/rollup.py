"""Rollups: 1-minute history, generator runs, daily summaries and retention.

The 1-second tables keep `full_detail_days` of data. Before a day is dropped, everything
worth keeping has been distilled from it:

* `*_1min` tables: one row per device per minute (kept indefinitely)
* `solar_daily`: each controller's kWh, Ah and peak for the day
* `generator_runs`: one row per generator run, with the battery at start and stop
* `daily_summary`: energy totals, battery range, generator use and data coverage

`RollupJob` runs inside `solarmon run` once a minute. `rollup_all()` rebuilds everything
from whatever detail exists (used by `solarmon db rollup` and on first start).
"""

from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone

import psycopg

from ..config import Settings

log = logging.getLogger(__name__)

DETAIL_TABLES = ("raw_packets", "inverter_readings", "charge_controller_readings", "battery_monitor_readings",
                 "inverter_modbus_readings")
PAUSE_AFTER = timedelta(seconds=30)  # a gap longer than this counts as a pause (matches the default stale_after_s)
RUN_BREAK = timedelta(seconds=30)  # generator off this long ends a run
MAX_STEP = timedelta(seconds=5)  # don't integrate energy across data gaps longer than this

# ------------------------------------------------------------------ 1 minute
_MINUTE_SQL = [
    """
    INSERT INTO inverter_modbus_1min
    SELECT date_trunc('minute', ts), port, count(*),
           round(avg(ac_input_hz) FILTER (WHERE ac_input_hz > 0), 1),
           round(avg(ac_input_v) FILTER (WHERE ac_input_v > 0)),
           max(l_transformer_c), max(l_capacitor_c), max(l_fet_c),
           max(r_transformer_c), max(r_capacitor_c), max(r_fet_c)
    FROM inverter_modbus_readings WHERE ts >= %(start)s AND ts < %(end)s
    GROUP BY 1, 2
    ON CONFLICT (port, minute) DO UPDATE SET
        samples = EXCLUDED.samples, ac_input_hz = EXCLUDED.ac_input_hz, ac_input_v = EXCLUDED.ac_input_v,
        l_transformer_max_c = EXCLUDED.l_transformer_max_c, l_capacitor_max_c = EXCLUDED.l_capacitor_max_c,
        l_fet_max_c = EXCLUDED.l_fet_max_c, r_transformer_max_c = EXCLUDED.r_transformer_max_c,
        r_capacitor_max_c = EXCLUDED.r_capacitor_max_c, r_fet_max_c = EXCLUDED.r_fet_max_c
    """,
    """
    INSERT INTO inverter_1min
    SELECT date_trunc('minute', ts), port, count(*),
           mode() WITHIN GROUP (ORDER BY operating_mode), mode() WITHIN GROUP (ORDER BY ac_mode),
           round(avg(battery_voltage_v), 1),
           round(avg(total_load_power_w)), max(total_load_power_w),
           round(avg(l1_load_power_w)), round(avg(l2_load_power_w)),
           round(avg(l1_output_v)), round(avg(l2_output_v)),
           round(avg(greatest(coalesce(l1_gen_input_v, l1_grid_input_v, 0), coalesce(l2_gen_input_v, l2_grid_input_v, 0)))),
           round(avg(coalesce(l1_buy_current_a * coalesce(nullif(l1_gen_input_v, 0), nullif(l1_grid_input_v, 0), l1_output_v), 0)
                   + coalesce(l2_buy_current_a * coalesce(nullif(l2_gen_input_v, 0), nullif(l2_grid_input_v, 0), l2_output_v), 0))),
           round(avg(coalesce(l1_charger_current_a, 0) + coalesce(l2_charger_current_a, 0)), 1),
           round(avg(coalesce(l1_inverter_current_a, 0) + coalesce(l2_inverter_current_a, 0)), 1),
           count(*) FILTER (WHERE relay_output_on)
    FROM inverter_readings WHERE ts >= %(start)s AND ts < %(end)s
    GROUP BY 1, 2
    ON CONFLICT (port, minute) DO UPDATE SET
        samples = EXCLUDED.samples, operating_mode = EXCLUDED.operating_mode, ac_mode = EXCLUDED.ac_mode,
        battery_voltage_v = EXCLUDED.battery_voltage_v, load_power_w = EXCLUDED.load_power_w,
        load_power_max_w = EXCLUDED.load_power_max_w, l1_load_power_w = EXCLUDED.l1_load_power_w,
        l2_load_power_w = EXCLUDED.l2_load_power_w, l1_output_v = EXCLUDED.l1_output_v,
        l2_output_v = EXCLUDED.l2_output_v, gen_input_v = EXCLUDED.gen_input_v, gen_power_w = EXCLUDED.gen_power_w,
        charger_current_a = EXCLUDED.charger_current_a, inverter_current_a = EXCLUDED.inverter_current_a,
        relay_on_s = EXCLUDED.relay_on_s
    """,
    """
    INSERT INTO charge_controller_1min
    SELECT date_trunc('minute', ts), port, count(*), mode() WITHIN GROUP (ORDER BY charger_mode),
           round(avg(pv_voltage_v)), round(avg(pv_power_w)), max(pv_power_w),
           round(avg(charge_current_a), 1), round(avg(charge_power_w)), max(daily_energy_kwh)
    FROM charge_controller_readings WHERE ts >= %(start)s AND ts < %(end)s
    GROUP BY 1, 2
    ON CONFLICT (port, minute) DO UPDATE SET
        samples = EXCLUDED.samples, charger_mode = EXCLUDED.charger_mode, pv_voltage_v = EXCLUDED.pv_voltage_v,
        pv_power_w = EXCLUDED.pv_power_w, pv_power_max_w = EXCLUDED.pv_power_max_w,
        charge_current_a = EXCLUDED.charge_current_a, charge_power_w = EXCLUDED.charge_power_w,
        daily_energy_kwh = EXCLUDED.daily_energy_kwh
    """,
    # The battery monitor occasionally sends one garbled voltage (e.g. 76.7 V on a 48 V bank,
    # with the inverter reading 50.8 V in the same packet). Voltages more than 3 V from the
    # minute's median are left out of the voltage columns.
    """
    WITH r AS (
        SELECT *, date_trunc('minute', ts) AS m FROM battery_monitor_readings WHERE ts >= %(start)s AND ts < %(end)s
    ), med AS (
        SELECT m, port, percentile_cont(0.5) WITHIN GROUP (ORDER BY battery_voltage_v) AS mv FROM r GROUP BY 1, 2
    )
    INSERT INTO battery_monitor_1min
    SELECT r.m, r.port, count(*),
           round(avg(battery_voltage_v) FILTER (WHERE abs(battery_voltage_v - mv) <= 3), 1),
           min(battery_voltage_v) FILTER (WHERE abs(battery_voltage_v - mv) <= 3),
           max(battery_voltage_v) FILTER (WHERE abs(battery_voltage_v - mv) <= 3),
           (array_agg(state_of_charge_pct ORDER BY ts DESC))[1],
           round(avg(battery_current_a), 1), round(avg(battery_power_w))
    FROM r JOIN med USING (m, port)
    GROUP BY 1, 2
    ON CONFLICT (port, minute) DO UPDATE SET
        samples = EXCLUDED.samples, battery_voltage_v = EXCLUDED.battery_voltage_v,
        battery_voltage_min_v = EXCLUDED.battery_voltage_min_v, battery_voltage_max_v = EXCLUDED.battery_voltage_max_v,
        state_of_charge_pct = EXCLUDED.state_of_charge_pct, battery_current_a = EXCLUDED.battery_current_a,
        battery_power_w = EXCLUDED.battery_power_w
    """,
]


def detail_span(conn: psycopg.Connection) -> tuple[datetime | None, datetime | None]:
    return conn.execute(
        "SELECT min(t), max(t) FROM ("
        " SELECT min(ts) AS t FROM inverter_readings UNION ALL SELECT max(ts) FROM inverter_readings"
        " UNION ALL SELECT min(ts) FROM charge_controller_readings UNION ALL SELECT max(ts) FROM charge_controller_readings"
        " UNION ALL SELECT min(ts) FROM battery_monitor_readings UNION ALL SELECT max(ts) FROM battery_monitor_readings) s"
    ).fetchone()


def rollup_minutes(conn: psycopg.Connection, start: datetime, end: datetime) -> int:
    """(Re)build the 1-minute rows for [start, end), widened to whole minutes."""
    start = start.replace(second=0, microsecond=0)
    n = 0
    with conn.transaction():
        for sql in _MINUTE_SQL:
            n += conn.execute(sql, {"start": start, "end": end}).rowcount
    return n


def last_rolled_minute(conn: psycopg.Connection) -> datetime | None:
    return conn.execute(
        "SELECT max(m) FROM (SELECT max(minute) m FROM inverter_1min UNION ALL SELECT max(minute) FROM charge_controller_1min"
        " UNION ALL SELECT max(minute) FROM battery_monitor_1min) s"
    ).fetchone()[0]


# ----------------------------------------------------------- generator runs
@dataclass
class _Sample:
    ts: datetime
    relay: bool
    power_w: float
    battery_v: float


def _battery_at(conn: psycopg.Connection, at: datetime, fallback_v: float) -> tuple[float, int | None]:
    row = conn.execute(
        "SELECT battery_voltage_v, state_of_charge_pct FROM battery_monitor_readings"
        " WHERE ts <= %s AND ts > %s ORDER BY ts DESC LIMIT 1",
        (at + timedelta(seconds=1), at - timedelta(minutes=2)),
    ).fetchone()
    return (float(row[0]), row[1]) if row else (fallback_v, None)


def update_generator_runs(conn: psycopg.Connection, settings: Settings, now: datetime | None = None) -> int:
    """Find generator runs in the 1-second inverter data since the last finished run.

    A run is a stretch where the GEN input has AC (AC mode Drop or Use) or, when the
    Radian relay is the AGS start, the relay is on. A break of more than RUN_BREAK of
    "off" readings ends a run; a gap with no data at all (Mac asleep, stream paused)
    does not. The run still in progress, if any, is rewritten on every call.
    """
    now = now or datetime.now(timezone.utc)
    use_relay = settings.generator_auto_start_relay
    with conn.transaction():
        # Re-examine the latest run (it may be ongoing, or may continue after a data gap),
        # as long as its 1-second detail still exists; otherwise start after it.
        detail_from = conn.execute("SELECT min(ts) FROM inverter_readings").fetchone()[0]
        if detail_from is None:
            return 0
        latest_run = conn.execute(
            "SELECT started_at, stopped_at FROM generator_runs ORDER BY started_at DESC LIMIT 1").fetchone()
        if latest_run is None:
            start = detail_from
        elif latest_run[0] >= detail_from:
            start = latest_run[0]
        else:
            start = max(detail_from, (latest_run[1] or latest_run[0]) + timedelta(microseconds=1))
        latest = conn.execute("SELECT max(ts) FROM inverter_readings WHERE ts >= %s", (start,)).fetchone()[0]
        active_cond = "(ac_mode_code <> 0" + (" OR coalesce(relay_output_on, false))" if use_relay else ")")
        rows = conn.execute(
            f"""
            SELECT ts, coalesce(relay_output_on, false),
                   coalesce(l1_buy_current_a * coalesce(nullif(l1_gen_input_v, 0), nullif(l1_grid_input_v, 0), l1_output_v), 0)
                 + coalesce(l2_buy_current_a * coalesce(nullif(l2_gen_input_v, 0), nullif(l2_grid_input_v, 0), l2_output_v), 0),
                   battery_voltage_v
            FROM inverter_readings
            WHERE ts >= %s AND port = (SELECT min(port) FROM inverter_readings WHERE ts >= %s) AND {active_cond}
            ORDER BY ts
            """,
            (start, start),
        ).fetchall()
        samples = [_Sample(ts, relay, float(p), float(v)) for ts, relay, p, v in rows]

        runs: list[list[_Sample]] = []
        for s in samples:
            if runs:
                prev = runs[-1][-1]
                if s.ts - prev.ts <= RUN_BREAK or not _off_between(conn, prev.ts, s.ts, active_cond):
                    runs[-1].append(s)
                    continue
            runs.append([s])

        conn.execute("DELETE FROM generator_runs WHERE started_at >= %s OR ongoing", (start,))
        for run in runs:
            first, last = run[0], run[-1]
            ongoing = latest is not None and latest - last.ts <= RUN_BREAK and now - last.ts <= RUN_BREAK * 4
            wh = 0.0
            for a, b in zip(run, run[1:]):
                wh += a.power_w * min(b.ts - a.ts, MAX_STEP).total_seconds() / 3600
            wh += last.power_w / 3600
            start_v, start_soc = _battery_at(conn, first.ts, first.battery_v)
            stop_v, stop_soc = (None, None) if ongoing else _battery_at(conn, last.ts, last.battery_v)
            end = now if ongoing else last.ts + timedelta(seconds=1)
            conn.execute(
                """
                INSERT INTO generator_runs (started_at, stopped_at, start_kind, run_s, energy_kwh,
                    start_battery_v, start_soc_pct, stop_battery_v, stop_soc_pct, ongoing)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (started_at) DO UPDATE SET stopped_at = EXCLUDED.stopped_at, start_kind = EXCLUDED.start_kind,
                    run_s = EXCLUDED.run_s, energy_kwh = EXCLUDED.energy_kwh, start_battery_v = EXCLUDED.start_battery_v,
                    start_soc_pct = EXCLUDED.start_soc_pct, stop_battery_v = EXCLUDED.stop_battery_v,
                    stop_soc_pct = EXCLUDED.stop_soc_pct, ongoing = EXCLUDED.ongoing
                """,
                (first.ts, None if ongoing else end, "auto" if use_relay and first.relay else "manual",
                 round((end - first.ts).total_seconds()), round(wh / 1000, 2),
                 start_v, start_soc, stop_v, stop_soc, ongoing),
            )
    return len(runs)


def _off_between(conn: psycopg.Connection, a: datetime, b: datetime, active_cond: str) -> bool:
    """Were there "generator off" readings between two "on" readings (rather than no data)?"""
    return conn.execute(
        f"SELECT count(*) FROM inverter_readings WHERE ts > %s AND ts < %s AND NOT {active_cond}", (a, b)
    ).fetchone()[0] > 0


# ------------------------------------------------------------------- daily
def update_day(conn: psycopg.Connection, day: date, now: datetime | None = None) -> None:
    """(Re)compute solar_daily and daily_summary for one local day."""
    now = now or datetime.now(timezone.utc)
    with conn.transaction():
        ds, de = conn.execute("SELECT %s::date::timestamptz, (%s::date + 1)::timestamptz", (day, day)).fetchone()
        complete = now >= de
        p = {"day": day, "ds": ds, "de": de, "now": min(now, de)}
        conn.execute(
            """
            -- The controllers' kWh counters reset around midnight by their own clocks, which can
            -- be a minute or two off ours: count only from the reset, or yesterday's total leaks in.
            WITH m AS (
                SELECT port, minute, daily_energy_kwh e, pv_power_max_w,
                       lag(daily_energy_kwh) OVER (PARTITION BY port ORDER BY minute) pe
                FROM charge_controller_1min
                WHERE minute >= %(ds)s - interval '10 minutes' AND minute < %(de)s
            ), r AS (
                SELECT port, min(minute) reset_at FROM m
                WHERE minute >= %(ds)s AND minute < %(ds)s + interval '2 hours' AND e < pe GROUP BY port
            )
            INSERT INTO solar_daily (day, port, energy_kwh, amp_hours, peak_pv_w)
            SELECT %(day)s, m.port, max(m.e) FILTER (WHERE m.minute >= coalesce(r.reset_at, %(ds)s)), NULL,
                   max(m.pv_power_max_w)
            FROM m LEFT JOIN r ON r.port = m.port WHERE m.minute >= %(ds)s GROUP BY m.port
            ON CONFLICT (day, port) DO UPDATE SET energy_kwh = EXCLUDED.energy_kwh, peak_pv_w = EXCLUDED.peak_pv_w
            """,
            p,
        )
        # Amp-hours only exist in the 1-second detail; keep the last known value once it's gone
        conn.execute(
            """
            UPDATE solar_daily s SET amp_hours = a.ah
            FROM (SELECT port, max(daily_amp_hours) ah FROM charge_controller_readings
                  WHERE ts >= %(ds)s AND ts < %(de)s GROUP BY port) a
            WHERE s.day = %(day)s AND s.port = a.port AND a.ah IS NOT NULL
            """,
            p,
        )
        solar = conn.execute(
            """
            SELECT (SELECT sum(energy_kwh) FROM solar_daily WHERE day = %(day)s),
                   (SELECT max(w) FROM (SELECT sum(pv_power_w) w FROM charge_controller_1min
                                        WHERE minute >= %(ds)s AND minute < %(de)s GROUP BY minute) m)
            """,
            p,
        ).fetchone()
        bat = conn.execute(
            """
            SELECT sum(greatest(battery_power_w, 0) * samples) / 3.6e6, sum(greatest(-battery_power_w, 0) * samples) / 3.6e6,
                   min(state_of_charge_pct), max(state_of_charge_pct),
                   min(battery_voltage_min_v), max(battery_voltage_max_v)
            FROM battery_monitor_1min WHERE minute >= %(ds)s AND minute < %(de)s
            """,
            p,
        ).fetchone()
        inv = conn.execute(
            """
            SELECT sum(load_power_w * samples) / 3.6e6, max(load_power_max_w), coalesce(sum(gen_power_w * samples) / 3.6e6, 0)
            FROM inverter_1min WHERE minute >= %(ds)s AND minute < %(de)s
            """,
            p,
        ).fetchone()
        gen = conn.execute(
            """
            SELECT coalesce(sum(extract(epoch FROM least(coalesce(stopped_at, %(now)s), %(de)s) - greatest(started_at, %(ds)s))), 0),
                   count(*) FILTER (WHERE started_at >= %(ds)s)
            FROM generator_runs
            WHERE started_at < %(de)s AND coalesce(stopped_at, %(now)s) > %(ds)s
            """,
            p,
        ).fetchone()
        cov = conn.execute(
            """
            WITH d AS (
                SELECT received_at t, lag(received_at) OVER (ORDER BY received_at) prev
                FROM raw_packets WHERE kind = 'data' AND received_at >= %(ds)s AND received_at < %(de)s
            )
            SELECT count(DISTINCT date_trunc('second', t)),
                   count(*) FILTER (WHERE t - prev > %(pause)s),
                   coalesce(sum(extract(epoch FROM t - prev)) FILTER (WHERE t - prev > %(pause)s), 0)
            FROM d
            """,
            {**p, "pause": PAUSE_AFTER},
        ).fetchone()
        day_s = max(1, round((p["now"] - ds).total_seconds()))
        has_raw = cov[0] > 0
        r = lambda x, n=2: round(float(x), n) if x is not None else None  # noqa: E731
        conn.execute(
            """
            INSERT INTO daily_summary (day, complete, solar_kwh, solar_peak_w, battery_in_kwh, battery_out_kwh,
                load_kwh, load_peak_w, soc_min_pct, soc_max_pct, battery_min_v, battery_max_v,
                generator_run_s, generator_kwh, generator_starts, data_seconds, day_seconds, coverage_pct,
                pauses, pause_s, updated_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, now())
            ON CONFLICT (day) DO UPDATE SET complete = EXCLUDED.complete, solar_kwh = EXCLUDED.solar_kwh,
                solar_peak_w = EXCLUDED.solar_peak_w, battery_in_kwh = EXCLUDED.battery_in_kwh,
                battery_out_kwh = EXCLUDED.battery_out_kwh, load_kwh = EXCLUDED.load_kwh,
                load_peak_w = EXCLUDED.load_peak_w, soc_min_pct = EXCLUDED.soc_min_pct,
                soc_max_pct = EXCLUDED.soc_max_pct, battery_min_v = EXCLUDED.battery_min_v,
                battery_max_v = EXCLUDED.battery_max_v, generator_run_s = EXCLUDED.generator_run_s,
                generator_kwh = EXCLUDED.generator_kwh, generator_starts = EXCLUDED.generator_starts,
                data_seconds = CASE WHEN %s THEN EXCLUDED.data_seconds ELSE daily_summary.data_seconds END,
                day_seconds = CASE WHEN %s THEN EXCLUDED.day_seconds ELSE daily_summary.day_seconds END,
                coverage_pct = CASE WHEN %s THEN EXCLUDED.coverage_pct ELSE daily_summary.coverage_pct END,
                pauses = CASE WHEN %s THEN EXCLUDED.pauses ELSE daily_summary.pauses END,
                pause_s = CASE WHEN %s THEN EXCLUDED.pause_s ELSE daily_summary.pause_s END,
                updated_at = now()
            """,
            (day, complete, r(solar[0]), solar[1], r(bat[0]), r(bat[1]), r(inv[0]), inv[1], bat[2], bat[3],
             r(bat[4], 1), r(bat[5], 1), round(float(gen[0])), r(inv[2]), gen[1],
             cov[0], day_s, round(100 * cov[0] / day_s, 2) if has_raw else None, cov[1], round(float(cov[2])),
             has_raw, has_raw, has_raw, has_raw, has_raw),
        )


def days_to_summarize(conn: psycopg.Connection, today: date) -> list[date]:
    """Days that have 1-minute data but no finished summary yet, plus today."""
    rows = conn.execute(
        """
        SELECT DISTINCT d FROM (
            SELECT minute::date d FROM inverter_1min UNION SELECT minute::date FROM charge_controller_1min
            UNION SELECT minute::date FROM battery_monitor_1min) m
        WHERE NOT EXISTS (SELECT 1 FROM daily_summary s WHERE s.day = m.d AND s.complete)
        ORDER BY d
        """
    ).fetchall()
    days = [r[0] for r in rows if r[0] <= today]
    if today not in days:
        days.append(today)
    return days


# --------------------------------------------------------------- retention
_PART_RE = re.compile(r"_p(\d{8})$")


def detail_partitions(conn: psycopg.Connection) -> list[tuple[str, date]]:
    rows = conn.execute(
        """
        SELECT c.relname FROM pg_inherits i
        JOIN pg_class c ON c.oid = i.inhrelid JOIN pg_class p ON p.oid = i.inhparent
        WHERE p.relname = ANY(%s)
        """,
        (list(DETAIL_TABLES),),
    ).fetchall()
    out = []
    for (name,) in rows:
        m = _PART_RE.search(name)
        if m:
            out.append((name, datetime.strptime(m.group(1), "%Y%m%d").date()))
    return sorted(out, key=lambda x: (x[1], x[0]))


def apply_retention(conn: psycopg.Connection, settings: Settings, today: date, dry_run: bool = False) -> list[str]:
    """Drop 1-second partitions older than `full_detail_days`, but only for days whose
    rollups and summary are finished (finishing them first if needed)."""
    cutoff = today - timedelta(days=settings.full_detail_days)
    expired = [(n, d) for n, d in detail_partitions(conn) if d < cutoff]
    dropped = []
    for day in sorted({d for _, d in expired}):
        if dry_run:
            dropped += [n for n, d in expired if d == day]
            continue
        ds, de = conn.execute("SELECT %s::date::timestamptz, (%s::date + 1)::timestamptz", (day, day)).fetchone()
        rollup_minutes(conn, ds, de)
        update_day(conn, day)
        done = conn.execute("SELECT complete FROM daily_summary WHERE day = %s", (day,)).fetchone()
        if not (done and done[0]):
            log.warning("not dropping %s: its summary isn't complete", day)
            continue
        with conn.transaction():
            for name, d in expired:
                if d == day:
                    conn.execute(f'DROP TABLE "{name}"')
                    dropped.append(name)
    return dropped


# ---------------------------------------------------------------- all/job
def rollup_all(conn: psycopg.Connection, settings: Settings, now: datetime | None = None) -> dict:
    """Rebuild every rollup from the detail that exists. Safe to run at any time."""
    now = now or datetime.now(timezone.utc)
    first, last = detail_span(conn)
    minutes = rollup_minutes(conn, first, now + timedelta(minutes=1)) if first else 0
    runs = update_generator_runs(conn, settings, now)
    today = conn.execute("SELECT (%s::timestamptz)::date", (now,)).fetchone()[0]
    days = days_to_summarize(conn, today)
    for d in days:
        update_day(conn, d, now)
    from ..performance import all_days, update_performance

    perf = update_performance(conn, settings, all_days(conn), now)
    return {"minute_rows": minutes, "generator_runs": runs, "days": len(days), "performance_days": perf}


@dataclass
class RollupStats:
    last_run_at: datetime | None = None
    last_error: str | None = None
    dropped_partitions: int = 0


class RollupJob:
    """Runs the rollups once a minute inside `solarmon run` (each pass in a worker thread)."""

    def __init__(self, conninfo: dict, settings: Settings, interval_s: float = 60.0):
        self.conninfo = conninfo
        self.settings = settings
        self.interval_s = interval_s
        self.stats = RollupStats()
        self._caught_up = False
        self._last_day: date | None = None
        self._last_retention: datetime | None = None
        self._last_perf: datetime | None = None
        self.on_events = None  # called in the event loop with events the performance pass raised
        self._loop: asyncio.AbstractEventLoop | None = None
        self._last_perf_all: datetime | None = None

    async def run(self) -> None:
        self._loop = asyncio.get_running_loop()
        while True:
            await asyncio.to_thread(self.tick)
            await asyncio.sleep(self.interval_s)

    def tick(self, now: datetime | None = None) -> None:
        now = now or datetime.now(timezone.utc)
        try:
            with psycopg.connect(**self.conninfo, connect_timeout=5) as conn:
                self._tick(conn, now)
            self.stats.last_run_at, self.stats.last_error = now, None
        except psycopg.Error as e:
            self.stats.last_error = str(e).strip().splitlines()[0] if str(e).strip() else type(e).__name__
            log.warning("rollup failed: %s", self.stats.last_error)

    def _tick(self, conn: psycopg.Connection, now: datetime) -> None:
        today = conn.execute("SELECT (%s::timestamptz)::date", (now,)).fetchone()[0]
        if not self._caught_up:
            # Catch up on anything missed while solarmon wasn't running
            last = last_rolled_minute(conn)
            start = (last - timedelta(minutes=2)) if last else detail_span(conn)[0]
            if start:
                rollup_minutes(conn, start, now + timedelta(minutes=1))
            update_generator_runs(conn, self.settings, now)
            for d in days_to_summarize(conn, today):
                update_day(conn, d, now)
            self._caught_up = True
        else:
            rollup_minutes(conn, now - timedelta(minutes=3), now + timedelta(minutes=1))
            update_generator_runs(conn, self.settings, now)
            if self._last_day is not None and today != self._last_day:
                update_day(conn, self._last_day, now)  # finish yesterday
            update_day(conn, today, now)
        self._last_day = today
        self._performance(conn, now, today)
        if self._last_retention is None or now - self._last_retention >= timedelta(hours=1):
            dropped = apply_retention(conn, self.settings, today)
            self.stats.dropped_partitions += len(dropped)
            if dropped:
                log.info("retention: dropped %s", ", ".join(dropped))
            self._last_retention = now

    def _performance(self, conn: psycopg.Connection, now: datetime, today: date) -> None:
        """Daily performance: the last 3 days every 15 minutes, everything hourly (weather arrives late)."""
        if self.settings.site_latitude is None:
            return
        from ..performance import all_days, update_performance

        events: list = []
        if self._last_perf_all is None or now - self._last_perf_all >= timedelta(hours=1):
            update_performance(conn, self.settings, all_days(conn), now, events)
            self._last_perf_all = self._last_perf = now
        elif now - self._last_perf >= timedelta(minutes=15):
            update_performance(conn, self.settings, [today - timedelta(days=i) for i in range(3)], now, events)
            self._last_perf = now
        conn.commit()
        if events and self.on_events is not None and self._loop is not None:
            self._loop.call_soon_threadsafe(self.on_events, events)

    def describe(self) -> str:
        if self.stats.last_error:
            return f"rollups failing: {self.stats.last_error}"
        if self.stats.last_run_at is None:
            return "rollups: not run yet"
        return f"rollups: last {self.stats.last_run_at.astimezone():%H:%M:%S}"
