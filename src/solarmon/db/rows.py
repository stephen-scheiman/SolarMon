"""Turn decoded readings into table rows (dicts keyed by column name)."""

from __future__ import annotations

from ..capture import RawDatagram
from ..config import Settings
from ..decoder import (
    BatteryMonitorReading,
    ChargeControllerReading,
    InverterReading,
    Packet,
    Reading,
)
from ..derived import battery_status
from ..hub import Event

LEG_FIELDS = [
    "output_v",
    "inverter_current_a",
    "charger_current_a",
    "buy_current_a",
    "sell_current_a",
    "grid_input_v",
    "gen_input_v",
    "output_power_w",
    "load_current_a",
    "load_power_w",
]


def raw_row(raw: RawDatagram, packet: Packet) -> dict:
    return {
        "received_at": raw.received_at,
        "source_ip": raw.source_ip,
        "kind": packet.kind,
        "status": packet.status,
        "payload": raw.payload,
        "errors": packet.errors,
    }


def inverter_row(r: InverterReading) -> dict:
    row = {
        "ts": r.received_at,
        "port": r.port,
        "model": r.model,
        "operating_mode": r.operating_mode,
        "operating_mode_code": r.operating_mode_code,
        "ac_mode": r.ac_mode,
        "ac_mode_code": r.ac_mode_code,
        "active_ac_input": r.active_ac_input,
        "battery_voltage_v": r.battery_voltage_v,
        "total_output_power_w": r.total_output_power_w,
        "total_load_power_w": r.total_load_power_w,
    }
    legs = {leg.name: leg for leg in r.legs}
    for name in ("L1", "L2"):
        leg = legs.get(name)
        for f in LEG_FIELDS:
            row[f"{name.lower()}_{f}"] = getattr(leg, f) if leg else None
    row.update(
        errors=r.errors,
        error_code=r.error_code,
        warnings=r.warnings,
        warning_code=r.warning_code,
        aux_output_on=r.aux_output_on,
        relay_output_on=r.relay_output_on,
        nominal_vac=r.nominal_vac,
        misc_code=r.misc_code,
    )
    return row


def charge_controller_row(r: ChargeControllerReading) -> dict:
    return {
        "ts": r.received_at,
        "port": r.port,
        "pv_voltage_v": r.pv_voltage_v,
        "pv_current_a": r.pv_current_a,
        "pv_power_w": r.pv_power_w,
        "charge_current_a": r.charge_current_a,
        "charge_power_w": r.charge_power_w,
        "battery_voltage_v": r.battery_voltage_v,
        "charger_mode": r.charger_mode,
        "charger_mode_code": r.charger_mode_code,
        "aux_mode": r.aux_mode,
        "aux_mode_code": r.aux_mode_code,
        "aux_active": r.aux_active,
        "errors": r.errors,
        "error_code": r.error_code,
        "daily_energy_kwh": r.daily_energy_kwh,
        "daily_amp_hours": r.daily_amp_hours,
    }


def battery_monitor_row(r: BatteryMonitorReading, settings: Settings) -> dict:
    bs = battery_status(r, settings)
    sh = {s.name: s for s in r.shunts}
    return {
        "ts": r.received_at,
        "port": r.port,
        "battery_voltage_v": r.battery_voltage_v,
        "state_of_charge_pct": r.state_of_charge_pct,
        "battery_current_a": bs.current_a,
        "battery_power_w": bs.power_w,
        "shunt_a_current_a": sh["A"].current_a,
        "shunt_b_current_a": sh["B"].current_a,
        "shunt_c_current_a": sh["C"].current_a,
        "shunt_a_enabled": sh["A"].enabled,
        "shunt_b_enabled": sh["B"].enabled,
        "shunt_c_enabled": sh["C"].enabled,
        "battery_temp_c": r.battery_temp_c if settings.has_temperature_sensor else None,
        "charge_params_met": r.charge_params_met,
        "relay_auto": r.relay_auto,
        "relay_closed": r.relay_closed,
        "status_code": r.status_code,
        "extra_metric": r.extra.metric if r.extra else None,
        "extra_value": r.extra.value if r.extra else None,
        "extra_unit": r.extra.unit if r.extra else None,
    }


def battery_daily_row(r: BatteryMonitorReading) -> dict | None:
    if r.extra is None:
        return None
    return {
        "ts": r.received_at,
        "port": r.port,
        "metric": r.extra.metric,
        "label": r.extra.label,
        "value": r.extra.value,
        "unit": r.extra.unit,
    }


def event_row(e: Event) -> dict:
    return {"ts": e.ts, "port": e.port, "kind": e.kind, "severity": e.severity, "description": e.description}


def device_rows(readings: list[Reading], names: dict[int, str]) -> list[dict]:
    """One row per port, spanning the batch's first and last sighting."""
    by_port: dict[int, dict] = {}
    for r in readings:
        d = by_port.get(r.port)
        if d is None or d["device_type"] != r.device_type:
            by_port[r.port] = {
                "port": r.port,
                "device_type": r.device_type,
                "model": r.model,
                "name": names.get(r.port),
                "first_seen": r.received_at,
                "last_seen": r.received_at,
            }
        else:
            d["first_seen"] = min(d["first_seen"], r.received_at)
            d["last_seen"] = max(d["last_seen"], r.received_at)
    return list(by_port.values())


def insert_sql(table: str, columns: list[str], conflict: str = "ON CONFLICT DO NOTHING") -> str:
    cols = ", ".join(columns)
    vals = ", ".join(f"%({c})s" for c in columns)
    return f"INSERT INTO {table} ({cols}) VALUES ({vals}) {conflict}"
