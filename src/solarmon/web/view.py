"""The dashboard's view model: live state shaped for the page, as plain JSON-able data."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

from ..config import Settings
from ..decoder import BatteryMonitorReading, ChargeControllerReading, InverterReading
from ..derived import battery_status, format_hours, visible_shunts, voltage_band
from ..hub import Hub
from .trends import BATTERY_IN, BATTERY_OUT, GENERATOR, INPUT, LOADS, Trends

FLOW_THRESHOLD_W = 5  # below this a line is drawn idle
RECENT_EVENTS = 50  # newest events sent to the dashboard (the card scrolls past ~16)


@dataclass
class LiveState:
    hub: Hub
    settings: Settings
    trends: Trends = field(default_factory=Trends)
    writer: object | None = None  # db.writer.DbWriter when the database is in use
    modbus: object | None = None  # modbus.ModbusPoller when Modbus polling is on
    pipeline: object | None = None  # the running __main__.Pipeline (for the System screen)
    last_sample: dict = field(default_factory=dict)
    last_sample_at: datetime | None = None


def _iso(t: datetime | None) -> str | None:
    return t.isoformat() if t else None


def _online(hub: Hub, port: int) -> bool:
    s = hub.devices.get(port)
    return bool(s and s.online)


def _status(live: LiveState, now: datetime) -> dict:
    hub = live.hub
    age = (now - hub.last_packet_at).total_seconds() if hub.last_packet_at else None
    stale = age is None or age > hub.stale_after.total_seconds()
    db = None
    if live.writer is not None:
        st = live.writer.stats
        db = {
            "ok": bool(st.connected and not st.last_error),
            "text": live.writer.describe(now),
            "packets_written": st.packets_written,
            "spooled": st.spooled_lines,
        }
    return {
        "now": _iso(now),
        "last_packet_at": _iso(hub.last_packet_at),
        "age_s": round(age, 1) if age is not None else None,
        "stale": stale,
        "waiting": hub.last_packet_at is None,
        "packet_rate": round(hub.packet_rate(), 2),
        "mac": hub.mac,
        "source_ip": hub.source_ip,
        "counters": {
            "data": hub.data_packets,
            "ignored": hub.ignored_packets,
            "errors": hub.error_count,
        },
        "db": db,
        "modbus": {"ok": live.modbus.fresh(now) is not None, "text": live.modbus.describe(now)} if live.modbus else None,
    }


def _solar(live: LiveState, now: datetime) -> dict:
    hub, s = live.hub, live.settings
    ccs = []
    for r in hub.readings_of(ChargeControllerReading):
        peak = live.trends.peak_today(r.port, now)
        ccs.append(
            {
                "port": r.port,
                "name": s.device_names.get(r.port, f"Charge controller {r.port:02d}"),
                "online": _online(hub, r.port),
                "mode": r.charger_mode,
                "pv_voltage_v": r.pv_voltage_v,
                "pv_current_a": r.pv_current_a,
                "pv_power_w": r.pv_power_w,
                "charge_current_a": r.charge_current_a,
                "charge_power_w": r.charge_power_w,
                "battery_voltage_v": r.battery_voltage_v,
                "kwh_today": r.daily_energy_kwh,
                "peak_today_w": peak[0] if peak else None,
                "peak_today_at": _iso(peak[1]) if peak else None,
                "ah_today": r.daily_amp_hours,
                "aux_mode": r.aux_mode,
                "aux_active": r.aux_active,
                "errors": r.errors,
            }
        )
    online = [c for c in ccs if c["online"]]
    return {
        "controllers": ccs,
        "total_pv_w": sum(c["pv_power_w"] for c in online),
        "total_charge_w": sum(c["charge_power_w"] for c in online),
        "total_charge_a": round(sum(c["charge_current_a"] for c in online), 1),
        "kwh_today": round(sum(c["kwh_today"] for c in ccs), 1),
    }


def _battery(live: LiveState) -> dict:
    hub, s = live.hub, live.settings
    bms = hub.readings_of(BatteryMonitorReading)
    if not bms:
        return {"present": False}
    r = bms[0]
    bs = battery_status(r, s)
    state = None
    if bs.current_a is not None:
        state = "charging" if bs.current_a >= 0.5 else "discharging" if bs.current_a <= -0.5 else "idle"
    eta = None
    if bs.hours_to_full is not None:
        eta = f"≈ {format_hours(bs.hours_to_full)} to full"
    elif bs.hours_to_empty is not None:
        eta = f"≈ {format_hours(bs.hours_to_empty)} to empty"
    band = voltage_band(r.battery_voltage_v, s.battery_chemistry)
    vals = hub.fndc_values.get(r.port, {})
    today = {
        k: {"label": v.label, "value": v.value, "unit": v.unit}
        for k, v in vals.items()
        if k.startswith("todays_") or k == "days_since_full"
    }
    return {
        "present": True,
        "port": r.port,
        "online": _online(hub, r.port),
        "soc_pct": r.state_of_charge_pct,
        "voltage_v": r.battery_voltage_v,
        "current_a": bs.current_a,
        "power_w": bs.power_w,
        "state": state,
        "capacity_ah": bs.capacity_ah,
        "remaining_ah": bs.remaining_ah,
        "eta": eta,
        "band": {"key": band[0], "label": band[1]} if band else None,
        "chemistry": s.battery_chemistry,
        "temp_c": r.battery_temp_c if s.has_temperature_sensor else None,
        "charge_params_met": r.charge_params_met,
        "other_shunts": [
            {"label": lbl, "current_a": sh.current_a}
            for lbl, sh in visible_shunts(r, s)
            if sh.name != s.battery_shunt
        ],
        "today": today,
    }


def _inverter(live: LiveState) -> dict:
    hub, s = live.hub, live.settings
    invs = hub.readings_of(InverterReading)
    if not invs:
        return {"present": False}
    r = invs[0]
    return {
        "present": True,
        "port": r.port,
        "name": s.device_names.get(r.port, r.model.replace(" inverter", "")),
        "model": r.model,
        "online": _online(hub, r.port),
        "mode": r.operating_mode,
        "mode_code": r.operating_mode_code,
        "ac_mode": r.ac_mode,
        "battery_voltage_v": r.battery_voltage_v,
        "load_w": r.total_load_power_w,
        "output_w": r.total_output_power_w,
        "legs": [
            {
                "name": leg.name,
                "output_v": leg.output_v,
                # AC input side: the GEN input on a Radian (the only AC source off-grid)
                "input_v": leg.gen_input_v if leg.gen_input_v is not None else leg.grid_input_v,
                "inverter_current_a": leg.inverter_current_a,
                "charger_current_a": leg.charger_current_a,
                "buy_current_a": leg.buy_current_a,
                "load_current_a": leg.load_current_a,
                "load_w": leg.load_power_w,
            }
            for leg in r.legs
        ],
        "aux_on": r.aux_output_on,
        "relay_on": r.relay_output_on,
        "nominal_vac": r.nominal_vac,
        "errors": r.errors,
        "warnings": r.warnings,
    }


def _generator(live: LiveState) -> dict:
    """The AC source. Off-grid systems only have a generator (on the Radian's GEN input)."""
    invs = live.hub.readings_of(InverterReading)
    if not invs:
        return {"present": False, "label": "Generator" if not live.settings.has_grid else "AC input"}
    r = invs[0]
    gen_v = [l.gen_input_v if l.gen_input_v is not None else l.grid_input_v for l in r.legs]
    input_v = max((v for v in gen_v if v is not None), default=0)
    in_use = r.ac_mode_code == 2
    power = sum(l.buy_current_a * (v or l.output_v) for l, v in zip(r.legs, gen_v)) if in_use else 0
    status = {0: "Off", 1: "Connected, not in use", 2: "Running"}.get(r.ac_mode_code, r.ac_mode)
    # With auto start wired to the Radian's relay, the relay output says whether a start is being requested
    start = None
    if live.settings.generator_auto_start_relay and r.relay_output_on is not None:
        if r.relay_output_on:
            start = "auto"
            if r.ac_mode_code == 0:
                status = "Starting"
        elif r.ac_mode_code in (1, 2):
            start = "manual"
    return {
        "present": True,
        "label": "Generator" if not live.settings.has_grid else "AC input",
        "status": status,
        "ac_mode": r.ac_mode,
        "running": in_use,
        "available": r.ac_mode_code in (1, 2),
        "start": start,
        "start_requested": bool(start == "auto"),
        "input_v": input_v,
        "power_w": round(power),
        "charging_a": round(sum(l.charger_current_a for l in r.legs), 1),
    }


def _flow(fid: str, src: str, dst: str, watts: float | None, kind: str, approx: bool = False) -> dict:
    w = round(watts) if watts is not None else None
    return {
        "id": fid,
        "from": src,
        "to": dst,
        "watts": w,
        "active": w is not None and abs(w) >= FLOW_THRESHOLD_W,
        "kind": kind,
        "approx": approx,
    }


def _flows(solar: dict, battery: dict, inverter: dict, generator: dict) -> list[dict]:
    # The charge controllers feed the Radian's DC side; the inverter is the hub between solar,
    # battery, generator and loads.
    flows = [
        _flow(f"cc{c['port']}-inverter", f"cc{c['port']}", "inverter", c["charge_power_w"] if c["online"] else 0, "solar")
        for c in solar["controllers"]
    ]
    if battery.get("present") and battery.get("power_w") is not None:
        # Measured by the battery shunt: positive = into the battery (charging), negative = out of it
        flows.append(_flow("inverter-battery", "inverter", "battery", battery["power_w"], "dc"))
    if inverter.get("present"):
        flows.append(_flow("inverter-loads", "inverter", "loads", inverter["load_w"], "ac"))
        if generator.get("present"):
            flows.append(_flow("generator-inverter", "generator", "inverter", generator["power_w"], "generator"))
    return flows


def _inverter_input(solar: dict, battery: dict, generator: dict) -> dict:
    """Power flowing into the inverter from each source. The battery counts only while it is
    discharging; while charging it is a destination, not a source."""
    solar_w = solar.get("total_charge_w") or 0
    gen_w = generator.get("power_w", 0) if generator.get("running") else 0
    bat_w = battery.get("power_w") if battery.get("present") else None
    from_battery = max(0, -bat_w) if bat_w is not None else 0
    return {
        "total_w": round(solar_w + gen_w + from_battery),
        "solar_w": round(solar_w),
        "generator_w": round(gen_w),
        "battery_w": round(from_battery),
    }


def total_input_w(live: LiveState, at: datetime) -> int | None:
    """The inverter's total input right now (None without an inverter), for today's peak."""
    if not live.hub.readings_of(InverterReading):
        return None
    return _inverter_input(_solar(live, at), _battery(live), _generator(live))["total_w"]


def note_peaks(live: LiveState, at: datetime) -> None:
    """After each packet: update today's peak inverter input and generator output.
    (The controllers' peaks are noted by Trends.sample.)"""
    if not live.hub.readings_of(InverterReading):
        return
    gen = _generator(live)
    live.trends.note_peak(INPUT, at, _inverter_input(_solar(live, at), _battery(live), gen)["total_w"])
    if gen["running"] and gen["power_w"] > 0:
        live.trends.note_peak(GENERATOR, at, gen["power_w"])


def _add_modbus(live: LiveState, now: datetime, inverter: dict, generator: dict) -> None:
    """Values only Modbus has: generator frequency, and the Radian's module temperatures."""
    m = live.modbus.fresh(now) if live.modbus is not None else None
    if inverter.get("present"):
        inverter["temps"] = None if m is None else {
            "left": {"transformer_c": m.l_transformer_c, "capacitor_c": m.l_capacitor_c, "fet_c": m.l_fet_c},
            "right": {"transformer_c": m.r_transformer_c, "capacitor_c": m.r_capacitor_c, "fet_c": m.r_fet_c},
            "hottest_c": m.hottest_c,
        }
    if generator.get("present"):
        on = m is not None and generator.get("available") and (m.ac_input_hz or 0) > 0
        generator["frequency_hz"] = m.ac_input_hz if on else None


def build_view(live: LiveState, now: datetime, include_trends: bool = False) -> dict:
    solar = _solar(live, now)
    battery = _battery(live)
    inverter = _inverter(live)
    generator = _generator(live)
    if inverter.get("present"):
        inverter["input"] = _inverter_input(solar, battery, generator)
        peak = live.trends.peak_today(INPUT, now)
        inverter["input"]["peak_today_w"] = peak[0] if peak else None
        inverter["input"]["peak_today_at"] = _iso(peak[1]) if peak else None
    if battery.get("present"):
        for key, name in ((BATTERY_IN, "peak_in"), (BATTERY_OUT, "peak_out")):
            peak = live.trends.peak_today(key, now)
            battery[f"{name}_today_w"] = peak[0] if peak else None
            battery[f"{name}_today_at"] = _iso(peak[1]) if peak else None
    if generator.get("present"):
        peak = live.trends.peak_today(GENERATOR, now)
        generator["peak_today_w"] = peak[0] if peak else None
        generator["peak_today_at"] = _iso(peak[1]) if peak else None
    _add_modbus(live, now, inverter, generator)
    view = {
        "status": _status(live, now),
        "system": {
            "off_grid": not live.settings.has_grid,
            "battery_capacity_ah": live.settings.battery_capacity_ah,
            "chemistry": live.settings.battery_chemistry,
        },
        "solar": solar,
        "battery": battery,
        "inverter": inverter,
        "generator": generator,
        "loads": {
            "present": inverter.get("present", False),
            "power_w": inverter.get("load_w", 0),
            "legs": [{"name": l["name"], "load_w": l["load_w"], "output_v": l["output_v"]} for l in inverter.get("legs", [])],
        },
        "flows": _flows(solar, battery, inverter, generator),
        "events": [e.to_dict() for e in reversed(list(live.hub.events)[-RECENT_EVENTS:])],
        "sample": {"t": live.last_sample_at.timestamp(), "values": live.last_sample} if live.last_sample_at else None,
    }
    peak = live.trends.peak_today(LOADS, now)
    view["loads"]["peak_today_w"] = peak[0] if peak else None
    view["loads"]["peak_today_at"] = _iso(peak[1]) if peak else None
    today = live.trends.load_today(now)
    view["loads"]["kwh_today"], view["loads"]["avg_today_w"] = today if today else (None, None)
    if include_trends:
        view["trends"] = live.trends.export()
        view["trend_window_s"] = live.trends.window.total_seconds()
    return view
