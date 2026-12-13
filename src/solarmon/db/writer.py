"""Batched database writer with spool-on-failure.

Datagrams and events are buffered and written every few seconds, one transaction per
batch. If PostgreSQL can't be reached, the batch is appended to a spool file (raw
datagrams + events as JSON lines). Once the database is back, the spool is re-decoded
and written first. Inserts use ON CONFLICT DO NOTHING, so replaying a batch that was in
fact committed is harmless.

A batch the database *rejects* (a bug, not an outage) goes to a separate rejects file
so it can't block the spool forever.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

import psycopg

from ..capture import RawDatagram
from ..config import Settings
from ..decoder import BatteryMonitorReading, ChargeControllerReading, InverterReading, Packet, decode_packet
from ..hub import Event
from ..modbus import RadianModbusReading
from . import rows as R

log = logging.getLogger(__name__)

SPOOL_CHUNK = 2000
CONNECTION_ERRORS = (psycopg.OperationalError, psycopg.InterfaceError, OSError)


@dataclass
class WriterStats:
    batches: int = 0
    packets_written: int = 0
    events_written: int = 0
    last_write_at: datetime | None = None
    last_error: str | None = None
    connected: bool = False
    spooled_lines: int = 0
    rejected_batches: int = 0


@dataclass
class _Batch:
    datagrams: list[tuple[RawDatagram, Packet]] = field(default_factory=list)
    events: list[Event] = field(default_factory=list)
    modbus: list[RadianModbusReading] = field(default_factory=list)

    def __bool__(self) -> bool:
        return bool(self.datagrams or self.events or self.modbus)


class DbWriter:
    def __init__(self, conninfo: dict, settings: Settings, spool_file: Path | None = None,
                 interval_s: float | None = None, max_batch: int = 500):
        self.conninfo = conninfo
        self.settings = settings
        self.spool_file = spool_file or settings.spool_file
        self.rejects_file = self.spool_file.with_name("rejected.jsonl")
        self.interval_s = settings.db_flush_interval_s if interval_s is None else interval_s
        self.max_batch = max_batch
        self.stats = WriterStats(spooled_lines=self._count_spool())
        self._batch = _Batch()
        self._conn: psycopg.AsyncConnection | None = None
        self._wake = asyncio.Event()
        self._lock = asyncio.Lock()
        self._known_days: set[str] = set()

    # ------------------------------------------------------------- intake
    def submit(self, raw: RawDatagram, packet: Packet) -> None:
        self._batch.datagrams.append((raw, packet))
        if len(self._batch.datagrams) >= self.max_batch:
            self._wake.set()

    def submit_events(self, events: list[Event]) -> None:
        self._batch.events.extend(events)

    def submit_modbus(self, reading: RadianModbusReading) -> None:
        self._batch.modbus.append(reading)

    # --------------------------------------------------------------- loop
    async def run(self) -> None:
        while True:
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=self.interval_s)
            except asyncio.TimeoutError:
                pass
            self._wake.clear()
            await self.flush()

    async def close(self) -> None:
        await self.flush()
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

    async def flush(self) -> None:
        async with self._lock:
            batch, self._batch = self._batch, _Batch()
            if not batch and not self.stats.spooled_lines:
                return
            try:
                conn = await self._connect()
                if self.stats.spooled_lines:
                    await self._drain_spool(conn)
                if batch:
                    await self._write(conn, batch)
                self.stats.last_error = None
            except CONNECTION_ERRORS as e:
                self._disconnect(e)
                self._spool(batch)
            except psycopg.Error as e:
                # The database rejected the data: keep it aside rather than retrying forever.
                log.exception("database rejected a batch")
                self.stats.last_error = f"rejected: {e}"
                self.stats.rejected_batches += 1
                self._append_lines(self.rejects_file, self._batch_lines(batch))
                await self._reset_after_error()

    # ---------------------------------------------------------- internals
    async def _connect(self) -> psycopg.AsyncConnection:
        if self._conn is None or self._conn.closed:
            self._conn = await psycopg.AsyncConnection.connect(**self.conninfo, connect_timeout=5)
            self._known_days.clear()
            self.stats.connected = True
        return self._conn

    def _disconnect(self, e: Exception) -> None:
        self.stats.connected = False
        self.stats.last_error = str(e).strip().splitlines()[0] if str(e).strip() else type(e).__name__
        conn, self._conn = self._conn, None
        if conn is not None:
            try:
                asyncio.get_running_loop().create_task(conn.close())
            except RuntimeError:
                pass

    async def _reset_after_error(self) -> None:
        if self._conn is not None and not self._conn.closed:
            try:
                await self._conn.rollback()
            except psycopg.Error:
                await self._conn.close()
                self._conn = None

    async def _ensure_partitions(self, cur: psycopg.AsyncCursor, times: list[datetime]) -> set[str]:
        """Create any missing daily partitions. Returns the days to remember once committed
        (a rollback would undo the CREATE TABLEs, so they mustn't be cached before then)."""
        days = {t.astimezone().date().isoformat() for t in times}
        missing = days - self._known_days
        if missing:
            lo, hi = min(times), max(times)
            await cur.execute("SELECT solarmon_ensure_partitions(%s::timestamptz::date, %s::timestamptz::date)", (lo, hi))
        return missing

    async def _write(self, conn: psycopg.AsyncConnection, batch: _Batch) -> None:
        raw_rows, inv, cc, bm, daily, readings = [], [], [], [], [], []
        for raw, packet in batch.datagrams:
            raw_rows.append(R.raw_row(raw, packet))
            for r in packet.readings:
                readings.append(r)
                if isinstance(r, InverterReading):
                    inv.append(R.inverter_row(r))
                elif isinstance(r, ChargeControllerReading):
                    cc.append(R.charge_controller_row(r))
                elif isinstance(r, BatteryMonitorReading):
                    bm.append(R.battery_monitor_row(r, self.settings))
                    d = R.battery_daily_row(r)
                    if d:
                        daily.append(d)
        devices = R.device_rows(readings, self.settings.device_names)
        events = [R.event_row(e) for e in batch.events]
        modbus = [m.to_dict() | {"ts": m.ts} for m in batch.modbus]

        new_days: set[str] = set()
        async with conn.transaction():
            async with conn.cursor() as cur:
                times = [r["received_at"] for r in raw_rows] + [m["ts"] for m in modbus]
                if times:
                    new_days = await self._ensure_partitions(cur, times)
                if devices:
                    await cur.executemany(
                        R.insert_sql(
                            "devices",
                            list(devices[0]),
                            "ON CONFLICT (port) DO UPDATE SET device_type = EXCLUDED.device_type, "
                            "model = EXCLUDED.model, name = EXCLUDED.name, "
                            "first_seen = least(devices.first_seen, EXCLUDED.first_seen), "
                            "last_seen = greatest(devices.last_seen, EXCLUDED.last_seen)",
                        ),
                        devices,
                    )
                for table, rows in (
                    ("raw_packets", raw_rows),
                    ("inverter_readings", inv),
                    ("charge_controller_readings", cc),
                    ("battery_monitor_readings", bm),
                    ("inverter_modbus_readings", modbus),
                ):
                    if rows:
                        await cur.executemany(R.insert_sql(table, list(rows[0])), rows)
                if daily:
                    await cur.executemany(
                        "INSERT INTO battery_monitor_daily (day, port, metric, label, value, unit, updated_at) "
                        "VALUES (%(ts)s::timestamptz::date, %(port)s, %(metric)s, %(label)s, %(value)s, %(unit)s, %(ts)s) "
                        "ON CONFLICT (day, port, metric) DO UPDATE SET value = EXCLUDED.value, "
                        "label = EXCLUDED.label, updated_at = EXCLUDED.updated_at "
                        "WHERE battery_monitor_daily.updated_at <= EXCLUDED.updated_at",
                        daily,
                    )
                if events:
                    await cur.executemany(R.insert_sql("events", list(events[0])), events)

        self._known_days |= new_days
        self.stats.batches += 1
        self.stats.packets_written += len(raw_rows)
        self.stats.events_written += len(events)
        self.stats.last_write_at = datetime.now(timezone.utc)

    # -------------------------------------------------------------- spool
    @staticmethod
    def _batch_lines(batch: _Batch) -> list[str]:
        lines = [json.dumps({"type": "raw", **json.loads(raw.to_json())}) for raw, _ in batch.datagrams]
        lines += [json.dumps({"type": "event", **e.to_dict()}) for e in batch.events]
        lines += [json.dumps({"type": "modbus", **m.to_dict()}) for m in batch.modbus]
        return lines

    @staticmethod
    def _append_lines(path: Path, lines: list[str]) -> None:
        if not lines:
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a") as fh:
            fh.write("\n".join(lines) + "\n")
            fh.flush()
            os.fsync(fh.fileno())

    def _spool(self, batch: _Batch) -> None:
        lines = self._batch_lines(batch)
        self._append_lines(self.spool_file, lines)
        self.stats.spooled_lines += len(lines)

    def _count_spool(self) -> int:
        if not self.spool_file.exists():
            return 0
        with open(self.spool_file) as fh:
            return sum(1 for line in fh if line.strip())

    @staticmethod
    def _parse_line(line: str) -> RawDatagram | Event | RadianModbusReading:
        d = json.loads(line)
        kind = d.pop("type")
        if kind == "modbus":
            return RadianModbusReading.from_dict(d)
        if kind == "event":
            return Event(datetime.fromisoformat(d["ts"]), d["port"], d["kind"], d["description"], d["severity"])
        return RawDatagram.from_json(json.dumps(d))

    async def _drain_spool(self, conn: psycopg.AsyncConnection) -> None:
        with open(self.spool_file) as fh:
            lines = [line for line in fh if line.strip()]
        for start in range(0, len(lines), SPOOL_CHUNK):
            chunk = _Batch()
            for line in lines[start : start + SPOOL_CHUNK]:
                try:
                    item = self._parse_line(line)
                except (ValueError, KeyError, TypeError):
                    # e.g. a line cut short by a power cut: set it aside, keep the rest
                    log.warning("set aside an unreadable spooled line")
                    self._append_lines(self.rejects_file, [line.rstrip("\n")])
                    continue
                if isinstance(item, Event):
                    chunk.events.append(item)
                elif isinstance(item, RadianModbusReading):
                    chunk.modbus.append(item)
                else:
                    chunk.datagrams.append((item, decode_packet(item.payload, item.received_at, item.source_ip)))
            try:
                await self._write(conn, chunk)
            except CONNECTION_ERRORS:
                # keep what hasn't been written yet, and try again later
                rest = lines[start:]
                tmp = self.spool_file.with_suffix(".tmp")
                with open(tmp, "w") as fh:
                    fh.write("".join(rest))
                    fh.flush()
                    os.fsync(fh.fileno())
                tmp.replace(self.spool_file)
                self.stats.spooled_lines = len(rest)
                raise
            except psycopg.Error:
                # this chunk is bad data, not an outage: set it aside and carry on
                log.exception("database rejected spooled data")
                self.stats.rejected_batches += 1
                self._append_lines(self.rejects_file, [l.rstrip("\n") for l in lines[start : start + SPOOL_CHUNK]])
                await self._reset_after_error()
                conn = await self._connect()
        self.spool_file.unlink()
        self.stats.spooled_lines = 0

    # ------------------------------------------------------------- status
    def describe(self, now: datetime) -> str:
        s = self.stats
        if s.connected and not s.last_error:
            age = f"{(now - s.last_write_at).total_seconds():.0f} s ago" if s.last_write_at else "pending"
            text = f"DB: writing · {s.packets_written} packets · last write {age}"
        else:
            text = f"DB: unavailable ({s.last_error or 'not connected yet'})"
        if s.spooled_lines:
            text += f" · {s.spooled_lines} lines spooled"
        if s.rejected_batches:
            text += f" · {s.rejected_batches} batches rejected (see {self.rejects_file})"
        return text
