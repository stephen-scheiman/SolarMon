"""Terminal output for M1 (the browser dashboard arrives in M3)."""

from __future__ import annotations

import json
import logging
import sys
from datetime import datetime

from .config import Settings
from .decoder import BatteryMonitorReading, ChargeControllerReading, InverterReading, Packet
from .derived import battery_status, format_hours, visible_shunts
from .hub import Event, Hub


class Style:
    def __init__(self, enabled: bool):
        self.on = enabled

    def _w(self, code, s):
        return f"\x1b[{code}m{s}\x1b[0m" if self.on else str(s)

    def bold(self, s):
        return self._w("1", s)

    def dim(self, s):
        return self._w("2", s)

    def red(self, s):
        return self._w("31", s)

    def green(self, s):
        return self._w("32", s)

    def amber(self, s):
        return self._w("33", s)

    def blue(self, s):
        return self._w("34", s)

    def violet(self, s):
        return self._w("35", s)


MODE_COLORS = {
    "Bulk": "amber",
    "Absorb": "amber",
    "Float": "green",
    "Equalize": "violet",
    "Silent": "dim",
    "Inverter On": "blue",
    "Search": "dim",
    "Inverter Off": "dim",
    "Charge": "amber",
}


def _mode(st: Style, mode: str) -> str:
    if mode.endswith("Error"):
        return st.red(mode)
    return getattr(st, MODE_COLORS.get(mode, "bold"))(mode)


def _local(ts: datetime) -> str:
    return ts.astimezone().strftime("%H:%M:%S")


def _signed(a: float) -> str:
    return f"{a:+.1f} A"


def render_panel(hub: Hub, now: datetime, st: Style, settings: Settings | None = None, db_line: str | None = None) -> str:
    settings = settings or Settings()
    L: list[str] = []
    age = (now - hub.last_packet_at).total_seconds() if hub.last_packet_at else None
    head = st.bold("SolarMon")
    src = f"MATE3s {hub.mac or '?'} @ {hub.source_ip or '?'}"
    if age is None:
        status = st.amber("waiting for data…")
    elif age > hub.stale_after.total_seconds():
        status = st.red(f"STALE — last packet {age:.0f} s ago")
    else:
        status = f"last packet {age:.1f} s ago · {hub.packet_rate():.1f} pkt/s"
    L.append(f"{head}  ·  {src}  ·  {status}")
    L.append(
        st.dim(
            f"{hub.data_packets} data packets · {hub.ignored_packets} MATE log lines · "
            f"{hub.error_count} decode errors · {_local(now)}"
        )
    )
    if db_line:
        L.append(st.red(db_line) if "unavailable" in db_line else st.dim(db_line))
    L.append("")

    for inv in hub.readings_of(InverterReading):
        L.append(
            f"{st.blue(st.bold('INVERTER'))}  port {inv.port:02d}  {inv.model}   {_mode(st, inv.operating_mode)}"
            + (
                f"   AC: {inv.ac_mode}" + (f" · {inv.active_ac_input} selected" if inv.active_ac_input else "")
                if settings.has_grid
                else f"   Generator: {inv.ac_mode}"
            )
            + f"   Battery {inv.battery_voltage_v:.1f} V"
        )
        for leg in inv.legs:
            if settings.has_grid:
                gen = f"  gen in {leg.gen_input_v} V" if leg.gen_input_v is not None else ""
                ac = f"  buy {leg.buy_current_a} A  sell {leg.sell_current_a} A   grid in {leg.grid_input_v} V{gen}"
            else:
                gen_v = leg.gen_input_v if leg.gen_input_v is not None else leg.grid_input_v
                ac = f"  from generator {leg.buy_current_a} A   gen in {gen_v} V"
            L.append(
                f"   {leg.name}  out {leg.output_v} V   inverting {leg.inverter_current_a} A  charging {leg.charger_current_a} A"
                f"{ac}   load ≈ {leg.load_power_w} W"
            )
        flags = [f"AUX {'on' if inv.aux_output_on else 'off'}"]
        if inv.relay_output_on is not None:
            flags.append(f"relay {'on' if inv.relay_output_on else 'off'}")
        flags.append(f"{inv.nominal_vac} Vac")
        L.append(f"   Total load ≈ {inv.total_load_power_w} W   " + st.dim(" · ".join(flags)))
        if inv.errors:
            L.append("   " + st.red("Errors: " + ", ".join(inv.errors)))
        if inv.warnings:
            L.append("   " + st.amber("Warnings: " + ", ".join(inv.warnings)))
        L.append("")

    ccs = hub.readings_of(ChargeControllerReading)
    for cc in ccs:
        aux = f"AUX {cc.aux_mode} ({'on' if cc.aux_active else 'off'})"
        ah = f"{cc.daily_amp_hours} Ah" if cc.daily_amp_hours is not None else "— Ah"
        name = settings.device_names.get(cc.port)
        title = st.amber(st.bold(name.upper() if name else "CHARGE CONTROLLER"))
        L.append(
            f"{title}  port {cc.port:02d}   {_mode(st, cc.charger_mode)}"
            f"   PV {cc.pv_voltage_v} V × {cc.pv_current_a} A = {cc.pv_power_w} W"
            f"   →  {cc.charge_current_a:.1f} A @ {cc.battery_voltage_v:.1f} V = {cc.charge_power_w} W"
        )
        L.append(f"   Today {cc.daily_energy_kwh:.1f} kWh / {ah}   " + st.dim(aux))
        if cc.errors:
            L.append("   " + st.red("Faults: " + ", ".join(cc.errors)))
    if len(ccs) > 1:
        L.append(
            st.amber(st.bold("SOLAR TOTAL"))
            + f"   PV {sum(c.pv_power_w for c in ccs)} W   charging {sum(c.charge_power_w for c in ccs)} W"
            f" ({sum(c.charge_current_a for c in ccs):.1f} A)   today {sum(c.daily_energy_kwh for c in ccs):.1f} kWh"
        )
    if ccs:
        L.append("")

    for bm in hub.readings_of(BatteryMonitorReading):
        soc = f"{bm.state_of_charge_pct}%" if bm.state_of_charge_pct is not None else "—"
        temp = ""
        if settings.has_temperature_sensor:
            temp = "   temp " + (f"{bm.battery_temp_c} °C" if bm.battery_temp_c is not None else "no sensor")
        chem = f" {settings.battery_chemistry}" if settings.battery_chemistry else ""
        bs = battery_status(bm, settings)
        L.append(
            f"{st.green(st.bold('BATTERY' + chem))}  port {bm.port:02d}   SOC {st.bold(soc)}"
            f"   {bm.battery_voltage_v:.1f} V{temp}"
        )
        line = []
        if bs.current_a is not None:
            state = "charging" if bs.current_a > 0 else "discharging" if bs.current_a < 0 else "idle"
            line.append(f"{_signed(bs.current_a)} ({bs.power_w:+d} W, {state})")
        if bs.remaining_ah is not None:
            line.append(f"{bs.remaining_ah:.0f} of {bs.capacity_ah:.0f} Ah")
        if bs.hours_to_full is not None:
            line.append(f"≈ {format_hours(bs.hours_to_full)} to full")
        if bs.hours_to_empty is not None:
            line.append(f"≈ {format_hours(bs.hours_to_empty)} to empty")
        others = [(lbl, s) for lbl, s in visible_shunts(bm, settings) if s.name != settings.battery_shunt]
        line += [f"{lbl} {_signed(s.current_a)}" for lbl, s in others]
        if line:
            L.append("   " + "   ".join(line))
        flags = []
        if bm.charge_params_met:
            flags.append("charge parameters met")
        flags.append(f"relay {'closed' if bm.relay_closed else 'open'} ({'auto' if bm.relay_auto else 'manual'})")
        L.append("   " + st.dim(" · ".join(flags)))
        vals = hub.fndc_values.get(bm.port, {})

        def v(key, fmt="{:g}"):
            x = vals.get(key)
            return (fmt.format(x.value) + f" {x.unit}") if x else "…"

        L.append(
            f"   Today: in {v('todays_net_input_ah')} / {v('todays_net_input_kwh', '{:.2f}')}"
            f"   out {v('todays_net_output_ah')} / {v('todays_net_output_kwh', '{:.2f}')}"
            f"   min SOC {v('todays_min_soc')}   days since full {v('days_since_full', '{:.1f}')}"
        )
        acc = [
            f"{lbl} {v(f'shunt_{s.name.lower()}_accumulated_ah')} / {v(f'shunt_{s.name.lower()}_accumulated_kwh', '{:.2f}')}"
            for lbl, s in visible_shunts(bm, settings)
        ]
        acc.append(
            f"CF-corrected net {v('cf_corrected_net_battery_ah')} / {v('cf_corrected_net_battery_kwh', '{:.2f}')}"
        )
        L.append(st.dim("   Accumulated: " + " · ".join(acc)))
        L.append("")

    if hub.events:
        L.append(st.bold("Recent events"))
        for e in list(hub.events)[-8:]:
            L.append(f"   {_local(e.ts)}  {_event_text(st, e)}")
    return "\n".join(L)


def _event_text(st: Style, e: Event) -> str:
    if e.severity == "error":
        return st.red(e.description)
    if e.severity == "warning":
        return st.amber(e.description)
    return e.description


def summary_line(p: Packet, settings: Settings | None = None) -> str:
    settings = settings or Settings()
    parts = [_local(p.received_at)]
    for r in p.readings:
        if isinstance(r, InverterReading):
            parts.append(f"INV{r.port:02d} {r.operating_mode} {r.battery_voltage_v:.1f}V load≈{r.total_load_power_w}W")
        elif isinstance(r, ChargeControllerReading):
            name = settings.device_names.get(r.port, f"CC{r.port:02d}")
            parts.append(f"{name} {r.charger_mode} PV {r.pv_power_w}W →{r.charge_current_a:.1f}A {r.daily_energy_kwh:.1f}kWh")
        elif isinstance(r, BatteryMonitorReading):
            bs = battery_status(r, settings)
            cur = f" {bs.current_a:+.1f}A" if bs.current_a is not None else ""
            parts.append(f"BAT{r.port:02d} {r.state_of_charge_pct}% {r.battery_voltage_v:.1f}V{cur}")
    if p.kind != "data":
        parts.append(f"[{p.kind}] {p.payload.strip()}")
    if p.errors:
        parts.append("ERRORS: " + "; ".join(p.errors))
    return " | ".join(parts)


_event_log = logging.getLogger("solarmon.events")
_LEVELS = {"info": logging.INFO, "warning": logging.WARNING, "error": logging.ERROR}


class Renderer:
    """Formats: 'panel' (redrawn screen), 'lines' (one line per packet), 'json', and 'log'
    (no per-packet output; events go to the log file; used by the background service)."""

    def __init__(self, fmt: str, stream=sys.stdout, settings: Settings | None = None):
        self.stream = stream
        self.settings = settings or Settings()
        tty = stream.isatty()
        self.fmt = "lines" if fmt == "panel" and not tty else fmt
        self.style = Style(tty)

    def on_packet(self, packet: Packet, events: list[Event]) -> None:
        if self.fmt == "log":
            self.on_events(events)
            return
        if self.fmt == "json":
            self.stream.write(json.dumps(packet.to_dict()) + "\n")
        elif self.fmt == "lines":
            self.stream.write(summary_line(packet, self.settings) + "\n")
            for e in events:
                self.stream.write(f"    ▸ {_event_text(self.style, e)}\n")
        self.stream.flush()

    def on_events(self, events: list[Event]) -> None:
        if self.fmt == "log":
            for e in events:
                _event_log.log(_LEVELS.get(e.severity, logging.INFO), e.description)
        elif self.fmt == "lines":
            for e in events:
                self.stream.write(f"    ▸ {_event_text(self.style, e)}\n")
            self.stream.flush()

    def refresh(self, hub: Hub, now: datetime, db_line: str | None = None) -> None:
        if self.fmt == "panel":
            self.stream.write("\x1b[H\x1b[2J" + render_panel(hub, now, self.style, self.settings, db_line) + "\n")
            self.stream.flush()
