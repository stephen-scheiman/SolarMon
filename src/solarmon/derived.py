"""Values derived from readings plus installation settings (shared by the terminal and the dashboard)."""

from __future__ import annotations

from dataclasses import dataclass

from .config import Settings
from .decoder import BatteryMonitorReading, Shunt

MIN_CURRENT_FOR_ESTIMATE_A = 0.5


@dataclass
class BatteryStatus:
    current_a: float | None  # + charging, - discharging (from the battery shunt)
    power_w: int | None
    capacity_ah: float | None
    remaining_ah: float | None  # SOC x capacity
    hours_to_full: float | None  # only while charging
    hours_to_empty: float | None  # only while discharging


def visible_shunts(bm: BatteryMonitorReading, settings: Settings) -> list[tuple[str, Shunt]]:
    """(label, shunt) for shunts that are enabled and not configured as unused."""
    out = []
    for s in bm.shunts:
        label = settings.shunt_labels.get(s.name, f"Shunt {s.name}")
        if s.enabled and label is not None:
            out.append((label, s))
    return out


def battery_status(bm: BatteryMonitorReading, settings: Settings) -> BatteryStatus:
    current = None
    if settings.battery_shunt:
        shunt = next((s for s in bm.shunts if s.name == settings.battery_shunt), None)
        if shunt is not None and shunt.enabled:
            current = shunt.current_a
    power = round(current * bm.battery_voltage_v) if current is not None else None

    cap = settings.battery_capacity_ah
    remaining = None
    to_full = to_empty = None
    if cap and bm.state_of_charge_pct is not None:
        remaining = round(cap * bm.state_of_charge_pct / 100, 1)
        if current is not None and abs(current) >= MIN_CURRENT_FOR_ESTIMATE_A:
            if current > 0:
                to_full = round((cap - remaining) / current, 1)
            else:
                to_empty = round(remaining / -current, 1)
    return BatteryStatus(current, power, cap, remaining, to_full, to_empty)


def format_hours(h: float) -> str:
    minutes = round(h * 60)
    if minutes < 60:
        return f"{minutes} min"
    if h < 48:
        hours, mins = divmod(minutes, 60)
        return f"{hours} h {mins:02d} min"
    return f"{h / 24:.1f} days"


# Pack voltage bands for a 16S (48 V nominal) LiFePO4 bank: (upper bound, key, label).
# See docs/DESIGN.md §3.5. Voltage is secondary to SOC for LiFePO4 (flat curve).
LIFEPO4_48V_BANDS = [
    (48.0, "critical", "Critical low"),
    (51.2, "low", "Low"),
    (55.2, "normal", "Normal"),
    (56.8, "charging", "Charging"),
    (float("inf"), "over", "Over-voltage"),
]


def voltage_band(voltage_v: float | None, chemistry: str | None) -> tuple[str, str] | None:
    """(key, label) for the battery voltage, or None if the chemistry has no bands defined."""
    if voltage_v is None or not chemistry or chemistry.replace(" ", "").lower() not in {"lifepo4", "lfp"}:
        return None
    for upper, key, label in LIFEPO4_48V_BANDS:
        if voltage_v < upper:
            return key, label
    return None
