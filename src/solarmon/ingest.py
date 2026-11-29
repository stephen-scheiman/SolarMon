"""Server side of the collector link: authenticated, ordered, idempotent ingest.

A collector (`solarmon edge`, e.g. on a Raspberry Pi at home) POSTs batches to
`/api/ingest`:

    {"collector": "pi", "items": [
        {"k": "raw", "t": 1795980000.123, "ip": "192.168.68.101", "p": "[0090EA-…]<01,6,…>"},
        {"k": "modbus", "ts": "2026-11-29T19:00:00+00:00", "port": 1, "ac_input_hz": 60.0, …}]}

with `Authorization: Bearer <token>`. Raw datagrams go through the same pipeline as packets
from the UDP receiver (decode → hub → database → dashboard), stamped with the time the
*collector* received them, so a backlog sent after an internet outage lands where it
belongs. Items at or before the last time already accepted from that collector are
skipped, so resending a batch whose reply was lost is harmless (the database would
ignore the duplicates anyway; this also keeps the hub's view in order).
"""

from __future__ import annotations

import hmac
import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from .capture import RawDatagram
from .hub import Event
from .modbus import PollerStats, RadianModbusReading

log = logging.getLogger(__name__)
MAX_ITEMS = 5000


class IngestError(ValueError):
    pass


@dataclass
class CollectorState:
    name: str
    online: bool = False
    last_batch_at: datetime | None = None  # wall clock, server side
    last_raw_t: float = 0.0  # collector receive time of the newest raw item accepted
    last_modbus_t: float = 0.0
    batches: int = 0
    items: int = 0
    skipped: int = 0
    offline_since: datetime | None = None


class IngestedModbus:
    """Looks like modbus.ModbusPoller to the dashboard, but is fed by the collector."""

    def __init__(self, interval_s: float = 5.0):
        self.interval_s = interval_s
        self.latest: RadianModbusReading | None = None
        self.stats = PollerStats()

    def update(self, r: RadianModbusReading) -> None:
        self.latest = r
        self.stats.readings += 1
        self.stats.last_ok_at, self.stats.connected = r.ts, True

    def fresh(self, now: datetime) -> RadianModbusReading | None:
        r = self.latest
        if r is None or (now - r.ts).total_seconds() > max(20.0, 4 * self.interval_s):
            return None
        return r

    def describe(self, now: datetime) -> str:
        if self.fresh(now):
            return f"Modbus (via collector): ok ({self.stats.readings:,} readings)"
        return "Modbus (via collector): no recent readings"


@dataclass
class Ingestor:
    tokens: dict[str, str]  # collector name -> token
    pipeline: object  # __main__.Pipeline: handle(raw), handle_modbus(reading), add_events(events)
    offline_after: timedelta = timedelta(seconds=60)
    collectors: dict[str, CollectorState] = field(default_factory=dict)
    modbus: IngestedModbus = field(default_factory=IngestedModbus)

    def authenticate(self, authorization: str | None) -> str | None:
        """Collector name for a valid `Bearer <token>` header, else None."""
        if not authorization or not authorization.startswith("Bearer "):
            return None
        given = authorization[7:].strip().encode()
        for name, token in self.tokens.items():
            if token and hmac.compare_digest(given, token.encode()):
                return name
        return None

    def accept(self, name: str, items: list[dict], now: datetime | None = None) -> dict:
        now = now or datetime.now(timezone.utc)
        if not isinstance(items, list) or len(items) > MAX_ITEMS:
            raise IngestError(f"items must be a list of at most {MAX_ITEMS}")
        st = self.collectors.setdefault(name, CollectorState(name))
        parsed = []
        for it in items:
            kind = it.get("k") if isinstance(it, dict) else None
            try:
                if kind == "raw":
                    t = float(it["t"])
                    parsed.append((t, "raw", RawDatagram(datetime.fromtimestamp(t, timezone.utc), it.get("ip"), str(it["p"]))))
                elif kind == "modbus":
                    r = RadianModbusReading.from_dict({k: v for k, v in it.items() if k != "k"})
                    parsed.append((r.ts.timestamp(), "modbus", r))
                else:
                    raise IngestError(f"unknown item kind {kind!r}")
            except (KeyError, TypeError, ValueError) as e:
                raise IngestError(f"bad item: {e}") from None
        parsed.sort(key=lambda x: x[0])

        accepted = skipped = 0
        first_t = None
        for t, kind, obj in parsed:
            if kind == "raw":
                if t <= st.last_raw_t:
                    skipped += 1
                    continue
                self.pipeline.handle(obj)
                st.last_raw_t = t
            else:
                if t <= st.last_modbus_t:
                    skipped += 1
                    continue
                self.pipeline.handle_modbus(obj)
                self.modbus.update(obj)
                st.last_modbus_t = t
            accepted += 1
            first_t = first_t if first_t is not None else t

        if not st.online:
            if st.offline_since is not None:
                behind = now - datetime.fromtimestamp(first_t, timezone.utc) if first_t else timedelta(0)
                self.pipeline.add_events([Event(
                    now, None, "collector_online",
                    f"Collector '{name}' reconnected after {_dur(now - st.offline_since)}; "
                    f"catching up on buffered data from {_dur(behind)} ago", "info")])
            st.online, st.offline_since = True, None
        st.last_batch_at = now
        st.batches += 1
        st.items += accepted
        st.skipped += skipped
        return {"accepted": accepted, "skipped": skipped, "last_t": st.last_raw_t}

    def check(self, now: datetime) -> list[Event]:
        """Once a second: a collector that has gone quiet is reported once."""
        ev = []
        for st in self.collectors.values():
            if st.online and st.last_batch_at and now - st.last_batch_at > self.offline_after:
                st.online, st.offline_since = False, st.last_batch_at
                ev.append(Event(now, None, "collector_offline",
                                f"Collector '{st.name}' hasn't sent anything for {_dur(now - st.last_batch_at)} "
                                "(its internet link may be down; it keeps buffering and will catch up)", "warning"))
        return ev

    def describe(self, now: datetime) -> list[dict]:
        return [
            {"name": st.name, "online": st.online,
             "last_batch_at": st.last_batch_at.isoformat() if st.last_batch_at else None,
             "behind_s": round(now.timestamp() - st.last_raw_t, 1) if st.last_raw_t else None,
             "batches": st.batches, "items": st.items, "skipped": st.skipped}
            for st in self.collectors.values()
        ]


def _dur(d: timedelta) -> str:
    from .hub import format_duration

    return format_duration(max(d, timedelta(0)))
