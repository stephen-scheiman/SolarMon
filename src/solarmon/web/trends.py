"""Rolling 15-minute series for the dashboard's sparklines.

Sampled once per data packet (about 1 Hz). Seeded from the database at start-up, so the
sparklines aren't empty after a restart.

Also tracks, for the local day: the highest PV output per charge controller, the inverter's
highest total input, the generator's highest output, the highest load and the battery's
highest charge and discharge, each with when it happened, plus the loads' energy and average. All are seeded from today's stored readings, so
a restart doesn't lose them.
"""

from __future__ import annotations

from collections import deque
from datetime import date, datetime, timedelta, timezone

from ..config import Settings
from ..decoder import BatteryMonitorReading, ChargeControllerReading, InverterReading, Packet
from ..derived import battery_status

WINDOW = timedelta(minutes=15)
INPUT = "input"  # peak key for the inverter's total input (solar + generator + battery discharge)
GENERATOR = "generator"  # peak key for the generator's output (only while the Radian is using it)
LOADS = "loads"  # peak key for the AC loads (the inverter's total load power)
BATTERY_IN = "battery_in"  # peak key for the battery's charging power (shunt, positive)
BATTERY_OUT = "battery_out"  # peak key for its discharging power (stored as a positive number)


def local_day(t: datetime) -> date:
    return t.astimezone().date()


def local_midnight(now: datetime) -> datetime:
    return now.astimezone().replace(hour=0, minute=0, second=0, microsecond=0)


class Trends:
    def __init__(self, window: timedelta = WINDOW):
        self.window = window
        self.series: dict[str, deque[tuple[float, float]]] = {}
        self.peaks: dict[int | str, tuple[int, datetime]] = {}  # port or INPUT -> (watts, when), today only
        self.peak_day: date | None = None
        # Today's loads: sum of the 1-second load readings and how many (energy = sum / 3600 Wh,
        # as the 1-minute rollup counts it; gaps in the stream add nothing)
        self.load_sum_w = 0.0
        self.load_samples = 0
        self.load_day: date | None = None

    def note_load(self, t: datetime, watts: float | None, samples: int = 1) -> None:
        if watts is None:
            return
        day = local_day(t)
        if self.load_day is None or day > self.load_day:
            self.load_day, self.load_sum_w, self.load_samples = day, 0.0, 0
        elif day < self.load_day:
            return
        self.load_sum_w += watts
        self.load_samples += samples

    def load_today(self, now: datetime) -> tuple[float, int] | None:
        """(kWh, average W) for the loads today, or None before any reading today."""
        if self.load_day != local_day(now) or not self.load_samples:
            return None
        return round(self.load_sum_w / 3.6e6, 2), round(self.load_sum_w / self.load_samples)

    def note_peak(self, port: int | str, t: datetime, watts: int | None) -> None:
        if watts is None:
            return
        day = local_day(t)
        if self.peak_day is None or day > self.peak_day:
            self.peak_day, self.peaks = day, {}
        elif day < self.peak_day:
            return  # a late packet from yesterday
        best = self.peaks.get(port)
        if best is None or watts > best[0]:
            self.peaks[port] = (watts, t)

    def peak_today(self, port: int | str, now: datetime) -> tuple[int, datetime] | None:
        """Today's highest PV output for `port` and when it happened (None before any data today)."""
        if self.peak_day != local_day(now):
            return None
        return self.peaks.get(port)

    def add(self, key: str, t: datetime, value: float | None) -> None:
        if value is None:
            return
        q = self.series.setdefault(key, deque())
        ts = t.timestamp()
        if q and ts <= q[-1][0]:
            return  # keep series time-ordered
        q.append((ts, float(value)))
        cutoff = ts - self.window.total_seconds()
        while q and q[0][0] < cutoff:
            q.popleft()

    def sample(self, packet: Packet, settings: Settings) -> dict[str, float]:
        """Record one packet's values; returns {key: value} for this instant."""
        out: dict[str, float] = {}
        charge_total = None
        for r in packet.readings:
            if isinstance(r, ChargeControllerReading):
                out[f"pv_w:{r.port}"] = r.pv_power_w
                self.note_peak(r.port, packet.received_at, r.pv_power_w)
                charge_total = (charge_total or 0) + r.charge_power_w
            elif isinstance(r, BatteryMonitorReading):
                if r.state_of_charge_pct is not None:
                    out["soc"] = r.state_of_charge_pct
                bs = battery_status(r, settings)
                if bs.power_w is not None:
                    out["battery_w"] = bs.power_w
                    if bs.power_w > 0:
                        self.note_peak(BATTERY_IN, packet.received_at, round(bs.power_w))
                    elif bs.power_w < 0:
                        self.note_peak(BATTERY_OUT, packet.received_at, round(-bs.power_w))
            elif isinstance(r, InverterReading):
                out["load_w"] = r.total_load_power_w
                self.note_peak(LOADS, packet.received_at, r.total_load_power_w)
                self.note_load(packet.received_at, r.total_load_power_w)
        if charge_total is not None:
            out["charge_w"] = charge_total
        for k, v in out.items():
            self.add(k, packet.received_at, v)
        return out

    def export(self, step_s: float = 5.0) -> dict[str, list[list[float]]]:
        """Series thinned to one point per step (the last value in each step)."""
        out = {}
        for key, q in self.series.items():
            pts: list[list[float]] = []
            for ts, v in q:
                bucket = ts // step_s
                if pts and pts[-1][0] // step_s == bucket:
                    pts[-1] = [ts, v]
                else:
                    pts.append([ts, v])
            out[key] = [[round(t, 1), v] for t, v in pts]
        return out


# The inverter's total input per packet, as view._inverter_input works it out: the controllers'
# charge power, plus generator power while the Radian is using it (buy current × input volts,
# or output volts without a reading), plus the battery's discharge.
GEN_W_SQL = """
    SELECT ts, CASE WHEN ac_mode_code = 2 THEN
            coalesce(l1_buy_current_a * coalesce(nullif(coalesce(l1_gen_input_v, l1_grid_input_v), 0), l1_output_v), 0)
          + coalesce(l2_buy_current_a * coalesce(nullif(coalesce(l2_gen_input_v, l2_grid_input_v), 0), l2_output_v), 0)
        ELSE 0 END w
    FROM inverter_readings WHERE ts >= %(since)s
"""
INPUT_PEAK_SQL = """
WITH cc AS (
    SELECT ts, sum(charge_power_w) w FROM charge_controller_readings WHERE ts >= %(since)s GROUP BY ts
), inv AS (""" + GEN_W_SQL + """), bm AS (
    SELECT ts, greatest(0, -battery_power_w) w FROM battery_monitor_readings WHERE ts >= %(since)s
)
SELECT 'input', inv.ts, round(coalesce(cc.w, 0) + inv.w + coalesce(bm.w, 0))::int AS total
FROM inv LEFT JOIN cc USING (ts) LEFT JOIN bm USING (ts)
ORDER BY total DESC, inv.ts LIMIT 1
"""


GENERATOR_PEAK_SQL = """
SELECT 'generator', ts, round(w)::int FROM (""" + GEN_W_SQL + """) g WHERE w > 0 ORDER BY w DESC, ts LIMIT 1
"""


def seed_from_db(trends: Trends, conninfo: dict, now: datetime | None = None) -> int:
    """Fill the trends from the last 15 minutes in the database. Returns points loaded."""
    import psycopg

    since = (now or datetime.now(timezone.utc)) - trends.window
    queries = [
        ("SELECT ts, 'pv_w:' || port, pv_power_w FROM charge_controller_readings WHERE ts >= %s", None),
        ("SELECT ts, 'charge_w', sum(charge_power_w) FROM charge_controller_readings WHERE ts >= %s GROUP BY ts", None),
        ("SELECT ts, 'soc', state_of_charge_pct FROM battery_monitor_readings WHERE ts >= %s", None),
        ("SELECT ts, 'battery_w', battery_power_w FROM battery_monitor_readings WHERE ts >= %s", None),
        ("SELECT ts, 'load_w', total_load_power_w FROM inverter_readings WHERE ts >= %s", None),
    ]
    n = 0
    midnight = local_midnight(now or datetime.now(timezone.utc))
    with psycopg.connect(**conninfo, connect_timeout=5) as conn:
        rows = []
        for sql, _ in queries:
            rows += conn.execute(sql, (since,)).fetchall()
        peaks = conn.execute(
            """
            SELECT DISTINCT ON (port) port, ts, pv_power_w FROM charge_controller_readings
            WHERE ts >= %s ORDER BY port, pv_power_w DESC, ts
            """,
            (midnight,),
        ).fetchall()
        peaks += conn.execute(INPUT_PEAK_SQL, {"since": midnight}).fetchall()
        peaks += conn.execute(GENERATOR_PEAK_SQL, {"since": midnight}).fetchall()
        peaks += conn.execute(
            "SELECT 'loads', ts, total_load_power_w FROM inverter_readings WHERE ts >= %s "
            "ORDER BY total_load_power_w DESC, ts LIMIT 1",
            (midnight,),
        ).fetchall()
        for key, sql in ((BATTERY_IN, "battery_power_w > 0 ORDER BY battery_power_w DESC"),
                         (BATTERY_OUT, "battery_power_w < 0 ORDER BY battery_power_w")):
            peaks += conn.execute(
                f"SELECT %s, ts, abs(battery_power_w) FROM battery_monitor_readings "
                f"WHERE ts >= %s AND {sql}, ts LIMIT 1",
                (key, midnight),
            ).fetchall()
        load_sum, load_n = conn.execute(
            "SELECT coalesce(sum(total_load_power_w), 0), count(*) FROM inverter_readings WHERE ts >= %s",
            (midnight,),
        ).fetchone()
    for port, ts, watts in peaks:
        trends.note_peak(port, ts, watts)
    if load_n:
        trends.note_load(now or datetime.now(timezone.utc), float(load_sum), int(load_n))
    for ts, key, value in sorted(rows, key=lambda r: r[0]):
        if value is not None:
            trends.add(key, ts, value)
            n += 1
    return n
