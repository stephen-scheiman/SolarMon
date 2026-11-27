"""Values derived from readings plus installation settings (shared by the terminal and, later, the dashboard)."""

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
    if h < 1:
        return f"{round(h * 60)} min"
    if h < 48:
        return f"{int(h)} h {round((h % 1) * 60):02d} min"
    return f"{h / 24:.1f} days"
