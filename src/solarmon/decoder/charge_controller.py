"""OutBack charge controllers (FLEXmax / MX60), device type 3."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from . import tables as t
from .common import Reading, take_fields, tenths, to_ints

DAILY_AH_NOT_SUPPORTED = 9999


@dataclass(kw_only=True)
class ChargeControllerReading(Reading):
    kind = "charge_controller"

    pv_voltage_v: int
    pv_current_a: int
    pv_power_w: int  # derived: PV V x PV A
    charge_current_a: float  # whole amps + tenths field
    charge_power_w: int  # derived: battery V x charge A
    battery_voltage_v: float
    charger_mode: str
    charger_mode_code: int
    aux_mode: str
    aux_mode_code: int
    aux_active: bool
    errors: list[str]
    error_code: int
    daily_energy_kwh: float
    daily_amp_hours: int | None  # None when the controller reports 9999 (MX60)


def decode_charge_controller(raw: list[str], received_at: datetime) -> ChargeControllerReading:
    """14 fields: port, type, unused, charge A, PV A, PV V, daily kWh, charge A tenths,
    AUX mode, error, charger mode, batt V, daily Ah, unused."""
    v = to_ints(take_fields(raw, 14, "Charge controller"), "Charge controller")
    warnings = []
    charge_a = round(v[3] + v[7] / 10, 1)
    batt_v = tenths(v[11])
    aux_raw = v[8]
    aux_active = aux_raw >= t.CC_AUX_ACTIVE_OFFSET
    aux_code = aux_raw - t.CC_AUX_ACTIVE_OFFSET if aux_active else aux_raw
    daily_ah = None if v[12] == DAILY_AH_NOT_SUPPORTED else v[12]
    if v[7] > 9:
        warnings.append(f"charge current tenths out of range: {v[7]}")
    return ChargeControllerReading(
        received_at=received_at,
        port=v[0],
        device_type=v[1],
        model=t.DEVICE_MODELS[3],
        charge_current_a=charge_a,
        pv_current_a=v[4],
        pv_voltage_v=v[5],
        pv_power_w=v[4] * v[5],
        daily_energy_kwh=tenths(v[6]),
        aux_mode=t.label(t.CC_AUX_MODES, aux_code),
        aux_mode_code=aux_code,
        aux_active=aux_active,
        error_code=v[9],
        errors=t.bit_labels(v[9], t.CC_ERRORS),
        charger_mode=t.label(t.CC_CHARGER_MODES, v[10]),
        charger_mode_code=v[10],
        battery_voltage_v=batt_v,
        charge_power_w=round(batt_v * charge_a),
        daily_amp_hours=daily_ah,
        decode_warnings=warnings,
    )
