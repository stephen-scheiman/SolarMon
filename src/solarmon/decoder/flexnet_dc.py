"""FLEXnet DC battery monitor, device type 4."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from . import tables as t
from .common import Reading, take_fields, tenths, to_ints


@dataclass
class Shunt:
    name: str  # "A" / "B" / "C"
    current_a: float  # signed: positive = into the battery side of the shunt
    enabled: bool


@dataclass
class ExtraDatum:
    """One slowly-changing value; the monitor sends one type per packet in rotation."""

    type_id: int
    metric: str
    label: str
    value: float
    unit: str


@dataclass(kw_only=True)
class BatteryMonitorReading(Reading):
    kind = "battery_monitor"

    battery_voltage_v: float
    state_of_charge_pct: int | None
    shunts: list[Shunt]
    extra: ExtraDatum | None  # None for reserved types (14-35)
    extra_identifier_code: int
    extra_raw_value: int
    battery_temp_c: int | None  # None when no remote temperature sensor (99)
    charge_params_met: bool
    relay_auto: bool
    relay_closed: bool
    status_code: int


def decode_extra(identifier: int, raw_value: int) -> ExtraDatum | None:
    negative = identifier >= t.FNDC_EXTRA_NEGATIVE_FLAG
    type_id = identifier - t.FNDC_EXTRA_NEGATIVE_FLAG if negative else identifier
    spec = t.FNDC_EXTRA_DATA.get(type_id)
    if spec is None:
        return None
    metric, label, unit, divisor = spec
    value = raw_value / divisor
    if divisor == 1:
        value = int(value)
    return ExtraDatum(type_id=type_id, metric=metric, label=label, value=-value if negative else value, unit=unit)


def decode_flexnet_dc(raw: list[str], received_at: datetime) -> BatteryMonitorReading:
    """12 fields: port, type, shunt A, shunt B, shunt C, extra id, extra data, batt V,
    SOC, shunt enable flags (3 chars), status flags, battery temperature."""
    fields = take_fields(raw, 12, "FLEXnet DC")
    v = to_ints(fields, "FLEXnet DC")
    warnings = []
    status = v[10]

    enable = fields[9].strip().zfill(3)[-3:]  # one char per shunt, '0' = enabled
    shunts = []
    for i, name in enumerate("ABC"):
        amps = tenths(v[2 + i])
        if status & t.FNDC_STATUS_SHUNT_NEGATIVE[name]:
            amps = -amps
        shunts.append(Shunt(name=name, current_a=amps, enabled=enable[i] == "0"))

    soc = v[8]
    if soc > 100:
        warnings.append(f"state of charge out of range: {soc}")
        soc = None

    temp_raw = v[11]
    temp = None if temp_raw == t.FNDC_TEMP_NO_SENSOR else temp_raw - t.FNDC_TEMP_OFFSET
    if temp is not None and not -10 <= temp <= 60:
        warnings.append(f"battery temperature out of range: raw {temp_raw}")
        temp = None

    return BatteryMonitorReading(
        received_at=received_at,
        port=v[0],
        device_type=v[1],
        model=t.DEVICE_MODELS[4],
        shunts=shunts,
        extra_identifier_code=v[5],
        extra_raw_value=v[6],
        extra=decode_extra(v[5], v[6]),
        battery_voltage_v=tenths(v[7]),
        state_of_charge_pct=soc,
        status_code=status,
        charge_params_met=bool(status & t.FNDC_STATUS_CHARGE_PARAMS_MET),
        relay_auto=bool(status & t.FNDC_STATUS_RELAY_AUTO),
        relay_closed=bool(status & t.FNDC_STATUS_RELAY_CLOSED),
        battery_temp_c=temp,
        decode_warnings=warnings,
    )
