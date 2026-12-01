"""Latest system state, FLEXnet DC extra-data accumulation, and event detection."""

from __future__ import annotations

from collections import deque
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta

from .decoder import (
    BatteryMonitorReading,
    ChargeControllerReading,
    InverterReading,
    Packet,
    Reading,
)


@dataclass
class Event:
    ts: datetime
    port: int | None
    kind: str
    description: str
    severity: str  # 'info' | 'warning' | 'error'

    def to_dict(self) -> dict:
        d = asdict(self)
        d["ts"] = self.ts.isoformat()
        return d


@dataclass
class DeviceState:
    port: int
    device_type: int
    model: str
    latest: Reading
    first_seen: datetime
    last_seen: datetime
    online: bool = True


@dataclass
class AccumulatedValue:
    label: str
    value: float
    unit: str
    updated_at: datetime


KIND_NAMES = {
    "inverter": "Inverter",
    "charge_controller": "Charge controller",
    "battery_monitor": "Battery monitor",
}


def device_label(r: Reading, names: dict[int, str] | None = None) -> str:
    """'Shop Panels (charge controller, port 02)' or 'Charge controller (port 02)'."""
    kind = KIND_NAMES.get(r.kind, r.model)
    name = (names or {}).get(r.port)
    if name:
        return f"{name} ({kind.lower()}, port {r.port:02d})"
    return f"{kind} (port {r.port:02d})"


def format_duration(d: timedelta) -> str:
    s = round(d.total_seconds())
    if s < 60:
        return f"{s} s"
    if s < 3600:
        m, s = divmod(s, 60)
        return f"{m} min {s} s" if s else f"{m} min"
    h, m = divmod(s // 60, 60)
    return f"{h} h {m} min" if m else f"{h} h"


@dataclass
class Hub:
    stale_after: timedelta = timedelta(seconds=30)
    max_events: int = 500
    names: dict[int, str] = field(default_factory=dict)  # HUB port -> display name
    generator_relay: bool = False  # the Radian relay output is the generator auto start
    # Devices already recorded (port -> device type), e.g. loaded from the database, so a
    # restart doesn't log them as newly detected.
    known_devices: dict[int, int] = field(default_factory=dict)

    devices: dict[int, DeviceState] = field(default_factory=dict)
    fndc_values: dict[int, dict[str, AccumulatedValue]] = field(default_factory=dict)
    events: deque[Event] = field(init=False)
    packets_total: int = 0
    data_packets: int = 0
    ignored_packets: int = 0
    error_count: int = 0
    last_packet_at: datetime | None = None
    source_ip: str | None = None
    mac: str | None = None
    _recent: deque[datetime] = field(default_factory=lambda: deque(maxlen=30))
    # Whole-stream pauses (every device silent at once) are logged as one event, not one
    # offline + one online event per device. A pause longer than this also gets a
    # "stopped" event while it is still going on.
    long_pause: timedelta = timedelta(seconds=60)
    # False on a cloud server fed by a collector: a wall-clock silence there usually means the
    # collector's internet link is down (its buffered data arrives later), so the stale check
    # still greys out devices but logs nothing; pauses are judged from packet times instead.
    wall_clock_events: bool = True
    _paused_ports: set[int] = field(default_factory=set)  # marked offline by a stream pause
    _stop_reported: bool = False
    _resumed_at: datetime | None = None

    def __post_init__(self) -> None:
        self.events = deque(maxlen=self.max_events)

    # ------------------------------------------------------------------ ingest
    def ingest(self, packet: Packet) -> list[Event]:
        self.packets_total += 1
        self.error_count += len(packet.errors)
        if packet.kind != "data":
            if packet.kind == "mate_log":
                self.ignored_packets += 1
            return []

        self.data_packets += 1
        new: list[Event] = self._stream_resumed(packet.received_at)
        self.last_packet_at = packet.received_at
        self.source_ip = packet.source_ip or self.source_ip
        self.mac = packet.mac or self.mac
        self._recent.append(packet.received_at)

        for r in packet.readings:
            new.extend(self._ingest_reading(r))
        self.events.extend(new)
        return new

    def _ingest_reading(self, r: Reading) -> list[Event]:
        now = r.received_at
        ev: list[Event] = []
        state = self.devices.get(r.port)
        prev = None
        if state is None or state.device_type != r.device_type:
            if self.known_devices.get(r.port) != r.device_type:
                ev.append(Event(now, r.port, "device_detected", f"{self._label(r)} detected: {r.model}", "info"))
                self.known_devices[r.port] = r.device_type
            self.devices[r.port] = DeviceState(r.port, r.device_type, r.model, r, now, now)
        else:
            prev = state.latest
            if r.port in self._paused_ports:
                self._paused_ports.discard(r.port)  # covered by the stream-pause event
            elif not state.online:
                ev.append(Event(now, r.port, "device_online", f"{self._label(r)} reporting again", "info"))
            state.latest, state.last_seen, state.online = r, now, True

        if isinstance(r, InverterReading):
            ev += self._inverter_events(prev, r)
        elif isinstance(r, ChargeControllerReading):
            ev += self._cc_events(prev, r)
        elif isinstance(r, BatteryMonitorReading):
            ev += self._fndc_events(prev, r)
            if r.extra is not None:
                self.fndc_values.setdefault(r.port, {})[r.extra.metric] = AccumulatedValue(
                    r.extra.label, r.extra.value, r.extra.unit, now
                )
        return ev

    # ------------------------------------------------------------ event rules
    def _changed(self, prev, r, attr, kind, what, severity="info") -> list[Event]:
        old = getattr(prev, attr) if prev is not None else None
        new = getattr(r, attr)
        if prev is None or old == new:
            return []
        return [Event(r.received_at, r.port, kind, f"{self._label(r)}: {what} {old} → {new}", severity)]

    def _bits(self, prev, r, attr, what, set_severity) -> list[Event]:
        old = set(getattr(prev, attr)) if prev is not None else set()
        new_list = getattr(r, attr)
        ev = []
        for x in new_list:
            if x not in old:
                ev.append(Event(r.received_at, r.port, f"{what}_set", f"{self._label(r)}: {what} — {x}", set_severity))
        for x in sorted(old - set(new_list)):
            ev.append(Event(r.received_at, r.port, f"{what}_cleared", f"{self._label(r)}: {what} cleared — {x}", "info"))
        return ev

    def _inverter_events(self, prev, r: InverterReading) -> list[Event]:
        mode_sev = "error" if r.operating_mode_code >= 90 else "info"
        return (
            self._changed(prev, r, "operating_mode", "mode_change", "mode", mode_sev)
            + self._changed(prev, r, "ac_mode", "ac_mode_change", "AC input")
            + self._changed(prev, r, "active_ac_input", "ac_input_selected", "selected input")
            + self._changed(prev, r, "aux_output_on", "aux", "AUX output on")
            + self._relay_events(prev, r)
            + self._bits(prev, r, "errors", "error", "error")
            + self._bits(prev, r, "warnings", "warning", "warning")
        )

    def _relay_events(self, prev, r: InverterReading) -> list[Event]:
        if not self.generator_relay:
            return self._changed(prev, r, "relay_output_on", "relay", "relay output on")
        if prev is None or prev.relay_output_on == r.relay_output_on:
            return []
        what = "generator auto start requested" if r.relay_output_on else "generator auto start released (stop)"
        what += f" ({self._battery_context(r)})"
        return [Event(r.received_at, r.port, "generator_start" if r.relay_output_on else "generator_stop",
                      f"{self._label(r)}: {what}", "info")]

    def _battery_context(self, inv: InverterReading) -> str:
        """Battery voltage and SOC at the moment of an event: what usually explains an AGS start/stop.
        Uses the battery monitor when there is one (it has SOC and a more precise voltage)."""
        bm = next((d.latest for d in self.devices.values() if isinstance(d.latest, BatteryMonitorReading)), None)
        if bm is not None:
            soc = f", {bm.state_of_charge_pct}%" if bm.state_of_charge_pct is not None else ""
            return f"battery {bm.battery_voltage_v:.1f} V{soc}"
        return f"battery {inv.battery_voltage_v:.1f} V"

    def _cc_events(self, prev, r: ChargeControllerReading) -> list[Event]:
        return (
            self._changed(prev, r, "charger_mode", "mode_change", "charger mode")
            + self._changed(prev, r, "aux_active", "aux", f"AUX ({r.aux_mode}) active")
            + self._bits(prev, r, "errors", "error", "error")
        )

    def _fndc_events(self, prev, r: BatteryMonitorReading) -> list[Event]:
        return self._changed(prev, r, "charge_params_met", "charge_params", "charge parameters met") + self._changed(
            prev, r, "relay_closed", "relay", "relay closed"
        )

    # ------------------------------------------------------------- staleness
    def check_stale(self, now: datetime) -> list[Event]:
        if not self.wall_clock_events:
            return self._check_stale_packet_clock(now)
        ev = []
        silent = self.last_packet_at is not None and now - self.last_packet_at > self.stale_after
        for s in self.devices.values():
            if s.online and now - s.last_seen > self.stale_after:
                s.online = False
                if silent or not self.wall_clock_events:
                    self._paused_ports.add(s.port)  # reported once, as a stream pause
                else:
                    secs = int((now - s.last_seen).total_seconds())
                    ev.append(Event(now, s.port, "device_offline", f"{self._label(s.latest)}: no data for {secs} s", "warning"))
        if (self.wall_clock_events and silent and not self._stop_reported
                and now - self.last_packet_at >= self.long_pause):
            self._stop_reported = True
            ev.append(Event(now, None, "stream_stopped",
                            f"Data stream stopped: no data from any device for {format_duration(now - self.last_packet_at)}",
                            "warning"))
        # A device that was in a stream pause but didn't come back with the others
        if (self.wall_clock_events and not silent and self._paused_ports and self._resumed_at
                and now - self._resumed_at > self.stale_after):
            for port in sorted(self._paused_ports):
                s = self.devices[port]
                secs = int((now - s.last_seen).total_seconds())
                ev.append(Event(now, port, "device_offline", f"{self._label(s.latest)}: no data for {secs} s", "warning"))
            self._paused_ports.clear()
        self.events.extend(ev)
        return ev

    def _check_stale_packet_clock(self, now: datetime) -> list[Event]:
        """Collector mode: a device missing while other packets keep arriving is really offline
        (logged); the whole feed being behind the wall clock is the collector's link (not logged,
        but devices are greyed out until data arrives)."""
        ev = []
        ref = self.last_packet_at
        for s in self.devices.values():
            if not s.online:
                continue
            if ref is not None and ref - s.last_seen > self.stale_after:
                s.online = False
                secs = int((ref - s.last_seen).total_seconds())
                ev.append(Event(ref, s.port, "device_offline", f"{self._label(s.latest)}: no data for {secs} s", "warning"))
            elif now - s.last_seen > self.stale_after:
                s.online = False
                self._paused_ports.add(s.port)
        self.events.extend(ev)
        return ev

    def _stream_resumed(self, at: datetime) -> list[Event]:
        """One event for a gap in the whole stream, logged when data comes back. Also catches gaps
        the stale check never saw (e.g. the Mac was asleep, so nothing ran during the gap)."""
        if self.last_packet_at is None or at - self.last_packet_at <= self.stale_after:
            return []
        gap = format_duration(at - self.last_packet_at)
        self._resumed_at = at
        if self._stop_reported:
            self._stop_reported = False
            return [Event(at, None, "stream_resumed", f"Data stream resumed after {gap}", "info")]
        return [Event(at, None, "stream_paused", f"Data stream paused for {gap} (no data from any device)", "warning")]

    def _label(self, r: Reading) -> str:
        return device_label(r, self.names)

    # --------------------------------------------------------------- queries
    def packet_rate(self) -> float:
        if len(self._recent) < 2:
            return 0.0
        span = (self._recent[-1] - self._recent[0]).total_seconds()
        return (len(self._recent) - 1) / span if span > 0 else 0.0

    def readings_of(self, cls) -> list:
        return [s.latest for _, s in sorted(self.devices.items()) if isinstance(s.latest, cls)]

    def snapshot(self, now: datetime) -> dict:
        """JSON-serialisable view of the current state (feeds the live API in M3)."""
        return {
            "now": now.isoformat(),
            "source_ip": self.source_ip,
            "mac": self.mac,
            "last_packet_at": self.last_packet_at.isoformat() if self.last_packet_at else None,
            "packet_rate": round(self.packet_rate(), 2),
            "counters": {
                "packets": self.packets_total,
                "data": self.data_packets,
                "ignored": self.ignored_packets,
                "errors": self.error_count,
            },
            "devices": [
                {
                    "port": s.port,
                    "model": s.model,
                    "online": s.online,
                    "last_seen": s.last_seen.isoformat(),
                    "reading": s.latest.to_dict(),
                }
                for _, s in sorted(self.devices.items())
            ],
            "battery_monitor_values": {
                port: {k: {**asdict(v), "updated_at": v.updated_at.isoformat()} for k, v in vals.items()}
                for port, vals in self.fndc_values.items()
            },
            "events": [e.to_dict() for e in list(self.events)[-50:]],
        }
