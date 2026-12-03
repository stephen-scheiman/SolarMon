"""Weather for the Live page: the station's latest readings and today's modeled sunlight.

Measured values come from the Davis station and AirLink: the current conditions WeatherLink
reports every minute (held in memory by the WeatherLink job) while they are fresh, otherwise
the newest stored archive record (`weather_station`, every 5 and 15 minutes). Sunlight and cloud cover come from Open-Meteo's model (`weather_model`, every
15 minutes), set against the clear-sky sunlight for the site so the page can say how much
of a clear day's light is getting through. Values stay metric; the page converts.
"""

from __future__ import annotations

from datetime import datetime, timedelta

from ..config import Settings
from ..solar import clear_sky_ghi, clear_sky_kwh_m2, cos_zenith
from .history import _connect, _num
from .trends import local_midnight

STEP = timedelta(minutes=15)
FRESH = timedelta(hours=2)  # older station records are not "now"
LIVE_FRESH = timedelta(minutes=10)  # current conditions older than this give way to the archive
SUN_UP = -0.0145  # cos(zenith) at sunrise and sunset: upper limb with refraction (-0.833°)


def sun_times(lat: float, lon: float, midnight: datetime) -> tuple[datetime | None, datetime | None]:
    """Sunrise and sunset for the local day starting at midnight, to the minute."""
    rise = set_ = None
    up = cos_zenith(lat, lon, midnight) > SUN_UP
    for m in range(1, 24 * 60 + 1):
        t = midnight + timedelta(minutes=m)
        now_up = cos_zenith(lat, lon, t) > SUN_UP
        if now_up and not up and rise is None:
            rise = t
        elif up and not now_up:
            set_ = t
        up = now_up
    return rise, set_


def clear_sky_curve(lat: float, lon: float, midnight: datetime) -> list[list]:
    """Clear-sky sunlight for each 15-minute interval of the day, at its middle: [[start, W/m²], ...]."""
    out = []
    for i in range(96):
        t = midnight + STEP * i
        out.append([t.isoformat(), round(clear_sky_ghi(cos_zenith(lat, lon, t + STEP / 2)))])
    return out


def condition(cloud_pct: int | None, raining: bool, daylight: bool) -> str | None:
    if raining:
        return "Rain"
    if cloud_pct is None:
        return None
    if cloud_pct < 20:
        return "Clear" if daylight else "Clear night"
    if cloud_pct < 60:
        return "Partly cloudy"
    if cloud_pct < 90:
        return "Mostly cloudy"
    return "Overcast"


def _max(*vals):
    vals = [v for v in vals if v is not None]
    return max(vals) if vals else None


def _min(*vals):
    vals = [v for v in vals if v is not None]
    return min(vals) if vals else None


async def live_weather(conninfo: dict, settings: Settings, now: datetime, current: dict | None = None) -> dict:
    """`current` is the WeatherLink job's newest current-conditions reading (weatherlink.parse_current)."""
    midnight = local_midnight(now)
    lat, lon = settings.site_latitude, settings.site_longitude
    async with await _connect(conninfo) as conn:
        iss = await (await conn.execute(
            "SELECT ts, interval_s, temp_c, hum_pct, dew_point_c, wind_avg_ms, wind_hi_ms, wind_dir_deg, bar_hpa "
            "FROM weather_station WHERE sensor = 'iss' AND ts > %s ORDER BY ts DESC LIMIT 1", (now - FRESH,))).fetchone()
        bar_before = None
        rain_recent = None
        if iss:
            row = await (await conn.execute(
                "SELECT bar_hpa FROM weather_station WHERE sensor = 'iss' AND ts <= %s AND bar_hpa IS NOT NULL "
                "ORDER BY ts DESC LIMIT 1", (iss[0] - timedelta(hours=3),))).fetchone()
            bar_before = row[0] if row else None
            rain_recent = (await (await conn.execute(
                "SELECT sum(rain_mm) FROM weather_station WHERE sensor = 'iss' AND ts > %s",
                (iss[0] - timedelta(minutes=30),))).fetchone())[0]
        day = await (await conn.execute(
            "SELECT min(temp_lo_c), max(temp_hi_c), sum(rain_mm), max(wind_hi_ms), count(*) "
            "FROM weather_station WHERE sensor = 'iss' AND ts >= %s", (midnight,))).fetchone()
        air = await (await conn.execute(
            "SELECT ts, interval_s, pm2p5_ugm3, aqi FROM weather_station WHERE sensor = 'airlink' AND ts > %s "
            "ORDER BY ts DESC LIMIT 1", (now - FRESH,))).fetchone()
        model = await (await conn.execute(
            "SELECT ts, ghi_wm2, cloud_pct, air_temp_c FROM weather_model WHERE ts >= %s AND ts < %s ORDER BY ts",
            (midnight, midnight + timedelta(days=1)))).fetchall()

    has_site = lat is not None and lon is not None
    if current is not None and current["at"] < now - LIVE_FRESH:
        current = None
    present = bool(iss or air or model or current)
    out: dict = {"present": present, "station": None, "air": None, "today": None, "sun": None, "condition": None}
    if not present:
        return out

    if iss:
        ts, iv, temp, hum, dew, wind, gust, wdir, bar = iss
        out["station"] = {
            "at": (ts + timedelta(seconds=iv)).isoformat(),
            "temp_c": _num(temp, 1), "hum_pct": _num(hum), "dew_point_c": _num(dew, 1),
            "wind_ms": _num(wind, 1), "gust_ms": _num(gust, 1), "wind_dir_deg": wdir,
            "bar_hpa": _num(bar, 1),
            "bar_change_3h_hpa": _num(bar - bar_before, 1) if bar is not None and bar_before is not None else None,
            "rain_30min_mm": _num(rain_recent, 1),
        }
    if day and day[4]:
        tmin, tmax, rain, gust, _ = day
        out["today"] = {"temp_min_c": _num(tmin, 1), "temp_max_c": _num(tmax, 1),
                        "rain_mm": _num(rain, 1), "gust_ms": _num(gust, 1)}
    if air:
        ts, iv, pm, aqi = air
        out["air"] = {"at": (ts + timedelta(seconds=iv)).isoformat(), "pm2p5_ugm3": _num(pm, 1), "aqi": aqi}

    raining = bool(out["station"] and (out["station"]["rain_30min_mm"] or 0) > 0)
    if current is not None and (iss is None or current["at"] >= iss[0] + timedelta(seconds=iss[1])):
        c = current
        trend = c["bar_change_3h_hpa"]
        if trend is None and out["station"]:
            trend = out["station"]["bar_change_3h_hpa"]
        out["station"] = {
            "at": c["at"].isoformat(), "live": True,
            "temp_c": c["temp_c"], "hum_pct": c["hum_pct"], "dew_point_c": c["dew_point_c"],
            "wind_ms": c["wind_ms"], "gust_ms": c["gust_ms"], "wind_dir_deg": c["wind_dir_deg"],
            "bar_hpa": c["bar_hpa"], "bar_change_3h_hpa": trend,
            "rain_rate_mm_h": c["rain_rate_mm_h"], "rain_15min_mm": c["rain_15min_mm"],
        }
        raining = bool((c["rain_rate_mm_h"] or 0) > 0 or (c["rain_15min_mm"] or 0) > 0)
        t = out["today"] or {"temp_min_c": None, "temp_max_c": None, "rain_mm": None, "gust_ms": None}
        out["today"] = {"temp_min_c": _min(t["temp_min_c"], c["temp_c"]), "temp_max_c": _max(t["temp_max_c"], c["temp_c"]),
                        # the station's own daily total, which includes rain not yet in a stored record
                        "rain_mm": c["rain_day_mm"] if c["rain_day_mm"] is not None else t["rain_mm"],
                        "gust_ms": _max(t["gust_ms"], c["gust_ms"])}
        ca = c.get("air")
        if ca and (out["air"] is None or ca["at"].isoformat() >= out["air"]["at"]) and ca["at"] >= now - LIVE_FRESH:
            out["air"] = {"at": ca["at"].isoformat(), "pm2p5_ugm3": ca["pm2p5_ugm3"], "aqi": ca["aqi"]}

    latest = model[-1] if model else None
    sun: dict = {"series": [[ts.isoformat(), ghi] for ts, ghi, _, _ in model]}
    if latest:
        ts, ghi, cloud, temp = latest
        end = ts + STEP
        sun.update(at=ts.isoformat(), to=end.isoformat(), ghi_wm2=ghi, cloud_pct=cloud,
                   model_temp_c=_num(temp, 1), today_kwh_m2=round(sum(r[1] for r in model) / 4000, 2))
        if has_site:
            clear_now = clear_sky_ghi(cos_zenith(lat, lon, ts + STEP / 2))
            clear_so_far = clear_sky_kwh_m2(lat, lon, midnight, end)
            sun.update(clear_wm2=round(clear_now),
                       pct_of_clear=round(100 * ghi / clear_now) if clear_now >= 25 else None,
                       clear_so_far_kwh_m2=round(clear_so_far, 2))
    if has_site:
        rise, set_ = sun_times(lat, lon, midnight)
        sun.update(clear_curve=clear_sky_curve(lat, lon, midnight),
                   clear_day_kwh_m2=round(clear_sky_kwh_m2(lat, lon, midnight, midnight + timedelta(days=1)), 2),
                   sunrise=rise.isoformat() if rise else None, sunset=set_.isoformat() if set_ else None)
    sun["day_start"] = midnight.isoformat()
    out["sun"] = sun

    daylight = has_site and cos_zenith(lat, lon, now) > SUN_UP
    out["condition"] = condition(latest[2] if latest else None, raining, daylight)
    out["daylight"] = daylight
    return out
