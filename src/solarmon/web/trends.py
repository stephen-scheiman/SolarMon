"""Rolling 15-minute series for the dashboard's sparklines.

Sampled once per data packet (about 1 Hz). Seeded from the database at start-up, so the
sparklines aren't empty after a restart.

Also tracks each charge controller's highest PV output so far today (local time), with
when it happened; seeded from today's stored readings, so a restart doesn't lose it.
"""

from __future__ import annotations

from collections import deque
from datetime import date, datetime, timedelta, timezone

from ..config import Settings
from ..decoder import BatteryMonitorReading, ChargeControllerReading, InverterReading, Packet
from ..derived import battery_status

WINDOW = timedelta(minutes=15)


def local_day(t: datetime) -> date:
    return t.astimezone().date()


def local_midnight(now: datetime) -> datetime:
    return now.astimezone().replace(hour=0, minute=0, second=0, microsecond=0)


class Trends:
    def __init__(self, window: timedelta = WINDOW):
        self.window = window
        self.series: dict[str, deque[tuple[float, float]]] = {}
        self.peaks: dict[int, tuple[int, datetime]] = {}  # port -> (PV watts, when), today only
        self.peak_day: date | None = None

    def note_peak(self, port: int, t: datetime, watts: int | None) -> None:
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

    def peak_today(self, port: int, now: datetime) -> tuple[int, datetime] | None:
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
            elif isinstance(r, InverterReading):
                out["load_w"] = r.total_load_power_w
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
    with psycopg.connect(**conninfo, connect_timeout=5) as conn:
        rows = []
        for sql, _ in queries:
            rows += conn.execute(sql, (since,)).fetchall()
        peaks = conn.execute(
            """
            SELECT DISTINCT ON (port) port, ts, pv_power_w FROM charge_controller_readings
            WHERE ts >= %s ORDER BY port, pv_power_w DESC, ts
            """,
            (local_midnight(now or datetime.now(timezone.utc)),),
        ).fetchall()
    for port, ts, watts in peaks:
        trends.note_peak(port, ts, watts)
    for ts, key, value in sorted(rows, key=lambda r: r[0]):
        if value is not None:
            trends.add(key, ts, value)
            n += 1
    return n
