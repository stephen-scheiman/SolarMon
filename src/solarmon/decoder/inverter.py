"""FX/FXR-class (device types 2, 5) and Radian-class (device type 6) inverters."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

from . import tables as t
from .common import Reading, take_fields, tenths, to_ints


@dataclass
class InverterLeg:
    name: str  # "L1" / "L2"
    inverter_current_a: float
    charger_current_a: float
    buy_current_a: float
    sell_current_a: float
    output_v: int
    grid_input_v: int | None  # FX has a single AC input, reported here
    gen_input_v: int | None  # Radian GEN input; None for FX
    # Derived estimates (1 A resolution, no power factor)
    output_power_w: int
    load_current_a: float
    load_power_w: int


@dataclass(kw_only=True)
class InverterReading(Reading):
    kind = "inverter"

    legs: list[InverterLeg]
    operating_mode: str
    operating_mode_code: int
    ac_mode: str
    ac_mode_code: int
    active_ac_input: str | None  # Radian only: "Grid (AC1)" / "Generator (AC2)"
    battery_voltage_v: float
    errors: list[str]
    error_code: int
    warnings: list[str]
    warning_code: int
    aux_output_on: bool
    relay_output_on: bool | None  # Radian only
    nominal_vac: int  # 120 or 230
    misc_code: int
    total_output_power_w: int = field(default=0)
    total_load_power_w: int = field(default=0)

    def __post_init__(self) -> None:
        self.total_output_power_w = sum(l.output_power_w for l in self.legs)
        self.total_load_power_w = sum(l.load_power_w for l in self.legs)


def _leg(name, inv, chg, buy, sell, out_v, grid_v, gen_v) -> InverterLeg:
    load_a = max(inv + buy - chg, 0)
    return InverterLeg(
        name=name,
        inverter_current_a=inv,
        charger_current_a=chg,
        buy_current_a=buy,
        sell_current_a=sell,
        output_v=out_v,
        grid_input_v=grid_v,
        gen_input_v=gen_v,
        output_power_w=round(out_v * inv),
        load_current_a=load_a,
        load_power_w=round(out_v * load_a),
    )


def decode_radian(raw: list[str], received_at: datetime) -> InverterReading:
    """22 fields: port, type, L1 x7, L2 x7, mode, error, AC mode, batt V, misc, warning."""
    v = to_ints(take_fields(raw, 22, "Radian"), "Radian")
    port, dtype = v[0], v[1]
    misc = v[20]
    is_230 = bool(misc & t.RADIAN_MISC_230V)
    mult = 2 if is_230 else 1  # Table 11: grid and gen input readings are doubled
    legs = []
    for name, b in (("L1", 2), ("L2", 9)):
        inv, chg, buy, sell, grid, gen, out = v[b : b + 7]
        legs.append(_leg(name, inv, chg, buy, sell, out, grid * mult, gen * mult))
    return InverterReading(
        received_at=received_at,
        port=port,
        device_type=dtype,
        model=t.DEVICE_MODELS[6],
        legs=legs,
        operating_mode=t.label(t.RADIAN_OPERATING_MODES, v[16]),
        operating_mode_code=v[16],
        error_code=v[17],
        errors=t.bit_labels(v[17], t.RADIAN_ERRORS),
        ac_mode=t.label(t.AC_MODES, v[18]),
        ac_mode_code=v[18],
        battery_voltage_v=tenths(v[19]),
        misc_code=misc,
        active_ac_input="Generator (AC2)" if misc & t.RADIAN_MISC_AC2_SELECTED else "Grid (AC1)",
        aux_output_on=bool(misc & t.RADIAN_MISC_AUX_ON),
        relay_output_on=bool(misc & t.RADIAN_MISC_RELAY_ON),
        nominal_vac=230 if is_230 else 120,
        warning_code=v[21],
        warnings=t.bit_labels(v[21], t.RADIAN_WARNINGS),
    )


def decode_fx(raw: list[str], received_at: datetime) -> InverterReading:
    """14 fields: port, type, inv A, chg A, buy A, AC in V, AC out V, sell A, mode,
    error, AC mode, batt V, misc, warning."""
    v = to_ints(take_fields(raw, 14, "FX"), "FX")
    port, dtype = v[0], v[1]
    misc = v[12]
    is_230 = bool(misc & t.FX_MISC_230V)
    # Table 5: 230 V units report voltages halved and currents doubled
    vmul, idiv = (2, 2) if is_230 else (1, 1)
    leg = _leg(
        "L1",
        inv=v[2] / idiv,
        chg=v[3] / idiv,
        buy=v[4] / idiv,
        sell=v[7] / idiv,
        out_v=v[6] * vmul,
        grid_v=v[5] * vmul,
        gen_v=None,
    )
    return InverterReading(
        received_at=received_at,
        port=port,
        device_type=dtype,
        model=t.DEVICE_MODELS.get(dtype, "FX inverter"),
        legs=[leg],
        operating_mode=t.label(t.FX_OPERATING_MODES, v[8]),
        operating_mode_code=v[8],
        error_code=v[9],
        errors=t.bit_labels(v[9], t.FX_ERRORS),
        ac_mode=t.label(t.AC_MODES, v[10]),
        ac_mode_code=v[10],
        battery_voltage_v=tenths(v[11]),
        misc_code=misc,
        active_ac_input=None,
        aux_output_on=bool(misc & t.FX_MISC_AUX_ON),
        relay_output_on=None,
        nominal_vac=230 if is_230 else 120,
        warning_code=v[13],
        warnings=t.bit_labels(v[13], t.FX_WARNINGS),
    )
