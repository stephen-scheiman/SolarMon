"""Sun position and clear-sky sunlight for the site (milestone 7).

Small, dependency-free versions of standard formulas:
* sun position: NOAA's general solar position equations (accurate to a few hundredths
  of a degree near noon, enough to tell when the sun is up and how high);
* clear-sky sunlight on a level surface: the Haurwitz model, which needs only the sun's
  height. It ignores altitude and haze, so it's used for ratios ("how clear was today?"),
  never as an absolute expectation.
"""

from __future__ import annotations

import math
from datetime import datetime, timedelta, timezone


def cos_zenith(lat: float, lon: float, t: datetime) -> float:
    """Cosine of the sun's zenith angle at time t (1 = overhead, <= 0 = below the horizon)."""
    t = t.astimezone(timezone.utc)
    doy = t.timetuple().tm_yday
    hour = t.hour + t.minute / 60 + t.second / 3600
    g = 2 * math.pi / 365 * (doy - 1 + (hour - 12) / 24)
    eqtime = 229.18 * (0.000075 + 0.001868 * math.cos(g) - 0.032077 * math.sin(g)
                       - 0.014615 * math.cos(2 * g) - 0.040849 * math.sin(2 * g))
    decl = (0.006918 - 0.399912 * math.cos(g) + 0.070257 * math.sin(g) - 0.006758 * math.cos(2 * g)
            + 0.000907 * math.sin(2 * g) - 0.002697 * math.cos(3 * g) + 0.00148 * math.sin(3 * g))
    true_solar_min = hour * 60 + eqtime + 4 * lon
    ha = math.radians(true_solar_min / 4 - 180)
    phi = math.radians(lat)
    return math.sin(phi) * math.sin(decl) + math.cos(phi) * math.cos(decl) * math.cos(ha)


def clear_sky_ghi(cosz: float) -> float:
    """Haurwitz clear-sky sunlight on a level surface, W/m²."""
    if cosz <= 0.01:
        return 0.0
    return 1098.0 * cosz * math.exp(-0.057 / cosz)


def clear_sky_kwh_m2(lat: float, lon: float, start: datetime, end: datetime, step_s: int = 300) -> float:
    """Clear-sky sunlight on a level surface between start and end, kWh/m²."""
    total, t, step = 0.0, start, timedelta(seconds=step_s)
    while t < end:
        dt = min(step, end - t)
        total += clear_sky_ghi(cos_zenith(lat, lon, t + dt / 2)) * dt.total_seconds()
        t += dt
    return total / 3.6e6
