"""Daily solar performance from learned baselines (milestone 7, step 3).

Works without knowing the arrays' tilt, direction or size. For each day:

1. How sunny was it? Sunlight (measured by the station when its sensor covered the day,
   otherwise Open-Meteo's model) against a cloudless sky at the site gives `clearness`.
   A day is clear when clearness >= 0.75 and modeled cloud cover <= 30%.
2. Was the battery full? Off-grid charge controllers throttle the panels on purpose once
   the battery is charged. A day with more than 10% of daylight in Absorb, Float or
   Equalize says nothing about the panels, so it never sets a baseline or gets judged.
3. Each array's yield (kWh per kWh/m² of sunlight) on recent clear, unthrottled, complete
   days sets its baseline (median of the last 45 days, at least 3 days). Expected kWh =
   baseline × the day's sunlight; performance = actual ÷ expected.
4. Each array's share against the other(s) (`peer_ratio`) is compared with its usual
   value on those same days: both arrays see the same weather, so a lasting shift points
   at one array (dirt, shade, a fault) even when the weather data is rough.

Only clear days are reliable judgements; on cloudy days the modeled sunlight is too rough.

Events (step 4), only for finished days in the last week, once per array, day and kind:
* `array_underperforming` (warning): a judged day below 85% of the array's normal.
* `array_ratio_shift` (warning): on the array's last 2 judged days its share against the
  other array(s) was more than 15% below usual: one array lagging the other, whatever
  the weather data says.
* `array_normal` (info): a judged day at 95% or better after one of those warnings.
Each is timestamped at the end of the day it describes.
"""

from __future__ import annotations

import logging
import statistics
from datetime import date, datetime, timedelta, timezone

import psycopg

from .config import Settings
from .hub import Event
from .solar import clear_sky_kwh_m2

log = logging.getLogger(__name__)

CLEAR_MIN = 0.75
CLOUD_MAX = 30
CURTAILED_MAX = 10.0  # percent of daylight minutes
DAYLIGHT_WM2 = 100
CURTAILING = ("Absorb", "Float", "Equalize")
BASELINE_WINDOW_DAYS = 45
BASELINE_MIN_DAYS = 3
MIN_SUN = 0.2  # kWh/m²; below this a day's yield is meaningless
STATION_MIN_COVERAGE = 90.0
LOW_PCT = 85.0
NORMAL_PCT = 95.0
RATIO_SHIFT = 0.15
RATIO_DAYS = 2
EVENT_DAYS = 7  # only raise events about the last week (recomputing old days stays quiet)
EVENT_KINDS = ("array_underperforming", "array_ratio_shift", "array_normal")


def _f(x):
    return None if x is None else float(x)


def update_conditions(conn: psycopg.Connection, settings: Settings, day: date, now: datetime) -> dict | None:
    ds, de = conn.execute("SELECT %s::date::timestamptz, (%s::date + 1)::timestamptz", (day, day)).fetchone()
    model = conn.execute(
        "SELECT sun_kwh_m2, intervals, daylight_cloud_pct, (SELECT max(ts) FROM weather_model WHERE ts >= %s AND ts < %s) "
        "FROM weather_daily WHERE day = %s", (ds, de, day)).fetchone()
    station = conn.execute(
        "SELECT sun_kwh_m2, sun_coverage_pct FROM weather_station_daily WHERE day = %s", (day,)).fetchone()
    if station and station[0] is not None and _f(station[1]) is not None and _f(station[1]) >= STATION_MIN_COVERAGE:
        sun, source, upto, whole = _f(station[0]), "station", min(now, de), True
    elif model and model[0] is not None:
        sun, source = _f(model[0]), "model"
        upto = min(de, model[3] + timedelta(minutes=15)) if model[3] else de
        whole = model[1] >= 96
    else:
        conn.execute("DELETE FROM solar_conditions_daily WHERE day = %s", (day,))
        return None
    cloud = model[2] if model else None
    clear_sky = clear_sky_kwh_m2(settings.site_latitude, settings.site_longitude, ds, upto)
    clearness = sun / clear_sky if clear_sky > 0.05 else None
    is_clear = clearness is not None and clearness >= CLEAR_MIN and (cloud is None or cloud <= CLOUD_MAX)
    complete = now >= de and whole
    row = {"day": day, "sun": round(sun, 2), "source": source, "cs": round(clear_sky, 2),
           "clearness": None if clearness is None else round(min(clearness, 9.99), 2),
           "cloud": cloud, "clear": is_clear, "complete": complete}
    conn.execute(
        """
        INSERT INTO solar_conditions_daily (day, sun_kwh_m2, sun_source, clear_sky_kwh_m2, clearness, cloud_pct, is_clear, complete)
        VALUES (%(day)s, %(sun)s, %(source)s, %(cs)s, %(clearness)s, %(cloud)s, %(clear)s, %(complete)s)
        ON CONFLICT (day) DO UPDATE SET sun_kwh_m2 = EXCLUDED.sun_kwh_m2, sun_source = EXCLUDED.sun_source,
            clear_sky_kwh_m2 = EXCLUDED.clear_sky_kwh_m2, clearness = EXCLUDED.clearness, cloud_pct = EXCLUDED.cloud_pct,
            is_clear = EXCLUDED.is_clear, complete = EXCLUDED.complete, updated_at = now()
        """, row)
    return {"ds": ds, "de": de, **row}


def update_arrays(conn: psycopg.Connection, day: date, cond: dict) -> None:
    energy = {p: _f(k) for p, k in conn.execute(
        "SELECT port, energy_kwh FROM solar_daily WHERE day = %s", (day,)).fetchall()}
    curtailed = {p: 100.0 * t / n if n else None for p, t, n in conn.execute(
        """
        SELECT c.port, count(*) FILTER (WHERE c.charger_mode = ANY(%s)), count(*)
        FROM charge_controller_1min c JOIN weather_model w ON w.ts = date_bin('15 minutes', c.minute, '2000-01-01')
        WHERE c.minute >= %s AND c.minute < %s AND w.ghi_wm2 >= %s GROUP BY c.port
        """, (list(CURTAILING), cond["ds"], cond["de"], DAYLIGHT_WM2)).fetchall()}
    sun = cond["sun"]
    for port, kwh in energy.items():
        if kwh is None:
            continue
        cur = curtailed.get(port)
        others = sum(v for p, v in energy.items() if p != port and v is not None)
        peer = kwh / others if others >= 0.1 else None
        yld = kwh / sun if sun is not None and sun >= MIN_SUN else None
        history = conn.execute(
            """
            SELECT a.yield_kwh_per_sun, a.peer_ratio FROM array_performance_daily a
            WHERE a.port = %s AND a.eligible AND a.day >= %s AND a.day < %s
            """, (port, day - timedelta(days=BASELINE_WINDOW_DAYS), day)).fetchall()
        yields = [float(y) for y, _ in history if y is not None]
        peers = [float(r) for _, r in history if r is not None]
        base = statistics.median(yields) if len(yields) >= BASELINE_MIN_DAYS else None
        peer_base = statistics.median(peers) if len(peers) >= BASELINE_MIN_DAYS else None
        expected = base * sun if base is not None and sun is not None and sun >= MIN_SUN else None
        perf = 100.0 * kwh / expected if expected else None
        eligible = bool(cond["clear"] and cond["complete"] and yld is not None
                        and cur is not None and cur <= CURTAILED_MAX)
        conn.execute(
            """
            INSERT INTO array_performance_daily (day, port, energy_kwh, curtailed_pct, yield_kwh_per_sun, baseline_yield,
                baseline_days, expected_kwh, performance_pct, peer_ratio, peer_baseline, eligible)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (day, port) DO UPDATE SET energy_kwh = EXCLUDED.energy_kwh, curtailed_pct = EXCLUDED.curtailed_pct,
                yield_kwh_per_sun = EXCLUDED.yield_kwh_per_sun, baseline_yield = EXCLUDED.baseline_yield,
                baseline_days = EXCLUDED.baseline_days, expected_kwh = EXCLUDED.expected_kwh,
                performance_pct = EXCLUDED.performance_pct, peer_ratio = EXCLUDED.peer_ratio,
                peer_baseline = EXCLUDED.peer_baseline, eligible = EXCLUDED.eligible
            """,
            (day, port, kwh, None if cur is None else round(cur, 1), None if yld is None else round(yld, 2),
             None if base is None else round(base, 2), len(yields), None if expected is None else round(expected, 1),
             None if perf is None else round(min(perf, 999.9), 1), None if peer is None else round(min(peer, 999.99), 2),
             None if peer_base is None else round(peer_base, 2), eligible))


def update_performance(conn: psycopg.Connection, settings: Settings, days: list[date], now: datetime | None = None,
                       events: list[Event] | None = None) -> int:
    """Recompute conditions and array performance for these days, oldest first. Returns days done.

    New events are written to the database and, when `events` is given, appended to it.
    """
    if settings.site_latitude is None:
        return 0
    now = now or datetime.now(timezone.utc)
    done = 0
    for day in sorted(days):
        with conn.transaction():
            cond = update_conditions(conn, settings, day, now)
            if cond is None:
                conn.execute("DELETE FROM array_performance_daily WHERE day = %s", (day,))
                continue
            update_arrays(conn, day, cond)
            if cond["complete"] and cond["de"] >= now - timedelta(days=EVENT_DAYS):
                new = check_events(conn, settings, day, cond)
                if events is not None:
                    events.extend(new)
            done += 1
    return done


def _name(conn: psycopg.Connection, settings: Settings, port: int) -> str:
    if port in settings.device_names:
        return settings.device_names[port]
    row = conn.execute("SELECT coalesce(name, model) FROM devices WHERE port = %s", (port,)).fetchone()
    return row[0] if row else f"Port {port:02d}"


def _raise(conn: psycopg.Connection, ts: datetime, port: int, kind: str, severity: str, text: str) -> Event | None:
    """Insert unless this kind of event already exists for this array and day."""
    if conn.execute("SELECT 1 FROM events WHERE ts = %s AND port = %s AND kind = %s", (ts, port, kind)).fetchone():
        return None
    conn.execute("INSERT INTO events (ts, port, kind, severity, description) VALUES (%s, %s, %s, %s, %s)",
                 (ts, port, kind, severity, text))
    log.info("event: %s", text)
    return Event(ts, port, kind, text, severity)


def check_events(conn: psycopg.Connection, settings: Settings, day: date, cond: dict) -> list[Event]:
    out: list[Event] = []
    ts = cond["de"]  # end of the day described
    when = f"{day:%a %d %b}"
    rows = conn.execute(
        "SELECT port, energy_kwh, expected_kwh, performance_pct, eligible FROM array_performance_daily WHERE day = %s",
        (day,)).fetchall()
    for port, kwh, expected, perf, eligible in rows:
        if not eligible:
            continue
        name = _name(conn, settings, port)
        last_warning, last_normal = conn.execute(
            """
            SELECT max(ts) FILTER (WHERE kind IN ('array_underperforming', 'array_ratio_shift')),
                   max(ts) FILTER (WHERE kind = 'array_normal')
            FROM events WHERE port = %s AND kind = ANY(%s) AND ts < %s
            """, (port, list(EVENT_KINDS), ts)).fetchone()
        warned = last_warning is not None and (last_normal is None or last_normal < last_warning)
        if perf is not None and float(perf) < LOW_PCT:
            out.append(_raise(conn, ts, port, "array_underperforming", "warning",
                              f"{name} made {float(kwh):.1f} kWh on a clear {when}, {float(perf):.0f}% of normal "
                              f"(about {float(expected):.1f} kWh expected from its recent clear days)"))
        elif perf is not None and float(perf) >= NORMAL_PCT and warned:
            out.append(_raise(conn, ts, port, "array_normal", "info",
                              f"{name} is back to normal: {float(perf):.0f}% on a clear {when}"))
        recent = conn.execute(
            """
            SELECT day, peer_ratio, peer_baseline FROM array_performance_daily
            WHERE port = %s AND eligible AND day <= %s ORDER BY day DESC LIMIT %s
            """, (port, day, RATIO_DAYS)).fetchall()
        if (len(recent) == RATIO_DAYS and recent[0][0] == day
                and all(r is not None and b is not None and float(r) < float(b) * (1 - RATIO_SHIFT) for _, r, b in recent)):
            others = ", ".join(_name(conn, settings, p) for p, *_ in rows if p != port)
            r, b = float(recent[0][1]), float(recent[0][2])
            out.append(_raise(conn, ts, port, "array_ratio_shift", "warning",
                              f"{name} is lagging {others}: on its last {RATIO_DAYS} clear days it made "
                              f"{100 * (1 - r / b):.0f}% less relative to {others} than usual "
                              f"({r:.2f} vs {b:.2f}); dirt, shade or a fault on {name}?"))
    return [e for e in out if e is not None]


def all_days(conn: psycopg.Connection) -> list[date]:
    return [d for (d,) in conn.execute("SELECT DISTINCT day FROM solar_daily ORDER BY day").fetchall()]
