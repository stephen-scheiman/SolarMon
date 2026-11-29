"""Read-only Modbus/TCP polling of the MATE3s (SunSpec), for values the UDP stream lacks.

The UDP data stream has no AC frequency or inverter temperatures; OutBack's SunSpec block
for the Radian ("split-phase Radian real time", model 64115) has both. This module only
ever sends function 3 (read holding registers): it never writes to the MATE3s.

Field layout of model 64115 (after the model ID and length), as confirmed against live
readings on 2026-11-29:
  0 port · 1 DC voltage SF · 2 AC current SF · 3 AC voltage SF · 4 AC frequency SF
  5-11  L1: inverter A, charger A, buy A, sell A, grid V, gen V, output V
  12-18 L2: the same
  19 operating mode · 20 errors · 21 warnings · 22 battery V · 23 temp-compensated target V
  24 AUX · 25 AUX relay · 26-31 L/R module transformer, capacitor, FET °C · 32 battery °C
  33 AC input selection · 34 AC input frequency · 35 AC input V · 36 AC input state
  37 minimum AC input V · 38 maximum AC input V · 39 sell status
"""

from __future__ import annotations

import asyncio
import logging
import struct
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from typing import Callable

log = logging.getLogger(__name__)

SUNSPEC_BASES = (40000, 0, 50000)
SUNS = [0x5375, 0x6E53]  # "SunS"
RADIAN_REALTIME = 64115
UNIMPLEMENTED = -32768  # 0x8000 as a signed register


class ModbusError(Exception):
    pass


@dataclass(kw_only=True)
class RadianModbusReading:
    ts: datetime
    port: int
    ac_input_hz: float | None
    ac_input_v: int | None
    ac_input_state: int | None
    ac_input_selection: int | None
    min_ac_input_v: int | None
    max_ac_input_v: int | None
    temp_comp_target_v: float | None
    l_transformer_c: int | None
    l_capacitor_c: int | None
    l_fet_c: int | None
    r_transformer_c: int | None
    r_capacitor_c: int | None
    r_fet_c: int | None

    def to_dict(self) -> dict:
        d = asdict(self)
        d["ts"] = self.ts.isoformat()
        return d

    @classmethod
    def from_dict(cls, d: dict) -> "RadianModbusReading":
        return cls(**{**d, "ts": datetime.fromisoformat(d["ts"])})

    @property
    def hottest_c(self) -> int | None:
        vals = [v for v in (self.l_transformer_c, self.l_capacitor_c, self.l_fet_c,
                            self.r_transformer_c, self.r_capacitor_c, self.r_fet_c) if v is not None]
        return max(vals) if vals else None


def _val(regs: list[int], i: int) -> int | None:
    v = regs[i] if i < len(regs) else UNIMPLEMENTED
    return None if v == UNIMPLEMENTED else v


def _scaled(regs: list[int], i: int, sf_i: int) -> float | None:
    v, sf = _val(regs, i), _val(regs, sf_i)
    if v is None:
        return None
    return round(v * 10 ** (sf or 0), 2)


def parse_radian_realtime(regs: list[int], ts: datetime) -> RadianModbusReading:
    """`regs`: the signed registers of model 64115 after its ID and length."""
    if len(regs) < 40:
        raise ModbusError(f"Radian block too short ({len(regs)} registers)")
    return RadianModbusReading(
        ts=ts,
        port=regs[0],
        ac_input_hz=_scaled(regs, 34, 4),
        ac_input_v=_val(regs, 35),
        ac_input_state=_val(regs, 36),
        ac_input_selection=_val(regs, 33),
        min_ac_input_v=_val(regs, 37),
        max_ac_input_v=_val(regs, 38),
        temp_comp_target_v=_scaled(regs, 23, 1),
        l_transformer_c=_val(regs, 26),
        l_capacitor_c=_val(regs, 27),
        l_fet_c=_val(regs, 28),
        r_transformer_c=_val(regs, 29),
        r_capacitor_c=_val(regs, 30),
        r_fet_c=_val(regs, 31),
    )


class ModbusClient:
    """Minimal Modbus/TCP client: function 3 (read holding registers) only."""

    def __init__(self, host: str, port: int = 502, unit: int = 1, timeout: float = 5.0):
        self.host, self.port, self.unit, self.timeout = host, port, unit, timeout
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._tid = 0

    async def connect(self) -> None:
        self._reader, self._writer = await asyncio.wait_for(
            asyncio.open_connection(self.host, self.port), self.timeout)

    async def close(self) -> None:
        if self._writer is not None:
            self._writer.close()
            try:
                await self._writer.wait_closed()
            except (OSError, ConnectionError):
                pass
        self._reader = self._writer = None

    async def read(self, address: int, count: int) -> list[int]:
        """Signed 16-bit holding registers; reads in chunks of up to 100."""
        out: list[int] = []
        while count > 0:
            n = min(count, 100)
            out += await self._read_once(address, n)
            address += n
            count -= n
        return out

    async def _read_once(self, address: int, count: int) -> list[int]:
        if self._writer is None:
            raise ModbusError("not connected")
        self._tid = (self._tid + 1) & 0xFFFF
        pdu = struct.pack(">BHH", 3, address, count)
        self._writer.write(struct.pack(">HHHB", self._tid, 0, len(pdu) + 1, self.unit) + pdu)
        await self._writer.drain()
        head = await asyncio.wait_for(self._reader.readexactly(7), self.timeout)
        tid, _, length, _ = struct.unpack(">HHHB", head)
        body = await asyncio.wait_for(self._reader.readexactly(length - 1), self.timeout)
        if tid != self._tid:
            raise ModbusError("response out of order")
        if body[0] & 0x80:
            raise ModbusError(f"Modbus exception {body[1]} reading {address}")
        n = body[1] // 2
        return list(struct.unpack(f">{n}h", body[2: 2 + 2 * n]))

    async def find_models(self) -> dict[int, list[int]]:
        """SunSpec model ID → addresses of its data (just after ID and length)."""
        for base in SUNSPEC_BASES:
            try:
                marker = await self.read(base, 2)
            except ModbusError:
                continue
            if [m & 0xFFFF for m in marker] == SUNS:
                break
        else:
            raise ModbusError("no SunSpec map found")
        models: dict[int, list[int]] = {}
        addr = base + 2
        for _ in range(200):
            mid, length = (v & 0xFFFF for v in await self.read(addr, 2))
            if mid == 0xFFFF:
                break
            models.setdefault(mid, []).append(addr + 2)
            addr += 2 + length
        return models


@dataclass
class PollerStats:
    readings: int = 0
    last_ok_at: datetime | None = None
    last_error: str | None = None
    connected: bool = False


class ModbusPoller:
    """Polls the Radian's real-time SunSpec block every `interval_s` and hands each reading
    to `on_reading`. Reconnects with backoff; never raises out of `run()`."""

    def __init__(self, host: Callable[[], str | None], on_reading: Callable[[RadianModbusReading], None],
                 port: int = 502, unit: int = 1, interval_s: float = 5.0):
        self.host, self.on_reading = host, on_reading
        self.port, self.unit, self.interval_s = port, unit, interval_s
        self.stats = PollerStats()
        self.latest: RadianModbusReading | None = None

    async def run(self) -> None:
        backoff = 5.0
        while True:
            host = self.host()
            if not host:
                await asyncio.sleep(2)  # wait for the UDP stream to tell us the MATE3s's address
                continue
            client = ModbusClient(host, self.port, self.unit)
            try:
                await client.connect()
                addrs = (await client.find_models()).get(RADIAN_REALTIME)
                if not addrs:
                    raise ModbusError("the MATE3s has no Radian real-time block (model 64115)")
                self.stats.connected, backoff = True, 5.0
                while True:
                    regs = await client.read(addrs[0], 40)
                    reading = parse_radian_realtime(regs, datetime.now(timezone.utc))
                    self.latest = reading
                    self.stats.readings += 1
                    self.stats.last_ok_at, self.stats.last_error = reading.ts, None
                    self.on_reading(reading)
                    await asyncio.sleep(self.interval_s)
            except asyncio.CancelledError:
                await client.close()
                raise
            except (OSError, asyncio.TimeoutError, asyncio.IncompleteReadError, ModbusError) as e:
                self.stats.connected = False
                self.stats.last_error = f"{type(e).__name__}: {e}" if str(e) else type(e).__name__
                log.warning("modbus: %s", self.stats.last_error)
                await client.close()
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 60.0)

    def fresh(self, now: datetime) -> RadianModbusReading | None:
        """The latest reading if it is recent enough to show as live."""
        r = self.latest
        if r is None or (now - r.ts).total_seconds() > max(15.0, 3 * self.interval_s):
            return None
        return r

    def describe(self, now: datetime) -> str:
        if self.stats.last_ok_at and self.fresh(now):
            return f"Modbus: ok ({self.stats.readings:,} readings)"
        if self.stats.last_error:
            return f"Modbus: {self.stats.last_error}"
        return "Modbus: connecting"
