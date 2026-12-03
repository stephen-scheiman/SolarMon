"""Measured weather from the Davis station and outdoor AirLink, via the WeatherLink v2 API
(milestone 7, step 2).

Every 15 minutes SolarMon asks WeatherLink for the station's archive records since the
last one it has (`/historic`, which needs a Pro subscription; at most 24 hours a request),
so an internet outage or a restart leaves no gap. The first run reaches back to the start
of SolarMon's history. Records are stored in `weather_station`, one row per record:
'iss' every 5 minutes (temperature, humidity, wind, rain, sunlight once the Davis solar
sensor is fitted, with the barometer folded in) and 'airlink' every 15 minutes (PM2.5).

Each record's `ts` is the END of its interval; it is stored under the interval's START,
like SolarMon's other tables. Values arrive in US units and are stored in metric.

Every minute it also asks for the station's current conditions (`/current`), which the
gateway uploads about once a minute. Those are kept in memory only, for the Live page's
weather strip; the archive records stay the stored history.

The station is `[weatherlink] station_id`, or else the one nearest `[site]`. The key and
secret live only in config.toml and are sent only to api.weatherlink.com.
"""

from __future__ import annotations

import asyncio
import logging
import math
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import httpx
import psycopg

from .config import Settings

log = logging.getLogger(__name__)

API = "https://api.weatherlink.com/v2"
MAX_WINDOW = timedelta(hours=24)  # the API's limit per /historic request
OVERLAP = timedelta(hours=1)  # refetch the last hour: records can arrive late
AIRLINK_OUTDOOR = {323}  # sensor types of an outdoor AirLink (326 is the indoor model)
COLUMNS = ("temp_c", "temp_lo_c", "temp_hi_c", "hum_pct", "dew_point_c", "wind_avg_ms", "wind_hi_ms",
           "wind_dir_deg", "rain_mm", "bar_hpa", "solar_wm2", "uv_index", "pm2p5_ugm3", "pm10_ugm3", "aqi")


def f_to_c(f):
    return None if f is None else round((float(f) - 32) * 5 / 9, 1)


def mph_to_ms(v):
    return None if v is None else round(float(v) * 0.44704, 1)


def inhg_to_hpa(v):
    return None if v is None else round(float(v) * 33.8639, 1)


def _r(v, nd=1):
    return None if v is None else round(float(v), nd)


def _first(d: dict, *keys):
    for k in keys:
        if d.get(k) is not None:
            return d[k]
    return None


def distance_km(lat1, lon1, lat2, lon2) -> float:
    p = math.pi / 180
    a = math.sin((lat2 - lat1) * p / 2) ** 2 + math.cos(lat1 * p) * math.cos(lat2 * p) * math.sin((lon2 - lon1) * p / 2) ** 2
    return 6371 * 2 * math.asin(math.sqrt(a))


def pick_station(stations: list[dict], settings: Settings) -> dict | None:
    """The configured station, else the active one nearest [site], else the first active one."""
    active = [s for s in stations if s.get("active", True)]
    if settings.weatherlink_station_id is not None:
        return next((s for s in stations if s.get("station_id") == settings.weatherlink_station_id), None)
    if not active:
        return None
    if settings.site_latitude is not None:
        located = [s for s in active if s.get("latitude") is not None and s.get("longitude") is not None]
        if located:
            return min(located, key=lambda s: distance_km(settings.site_latitude, settings.site_longitude,
                                                          s["latitude"], s["longitude"]))
    return active[0]


def _iss(d: dict) -> dict:
    return {
        "temp_c": f_to_c(_first(d, "temp_avg", "temp_last", "temp_out")),
        "temp_lo_c": f_to_c(_first(d, "temp_lo", "temp_out_lo")),
        "temp_hi_c": f_to_c(_first(d, "temp_hi", "temp_out_hi")),
        "hum_pct": _r(_first(d, "hum_last", "hum_out")),
        "dew_point_c": f_to_c(_first(d, "dew_point_last", "dew_point_out")),
        "wind_avg_ms": mph_to_ms(_first(d, "wind_speed_avg")),
        "wind_hi_ms": mph_to_ms(_first(d, "wind_speed_hi")),
        "wind_dir_deg": _first(d, "wind_dir_of_prevail", "wind_dir_of_hi"),
        "rain_mm": _r(_first(d, "rainfall_mm")),
        "solar_wm2": None if _first(d, "solar_rad_avg") is None else int(round(d["solar_rad_avg"])),
        "uv_index": _r(_first(d, "uv_index_avg")),
        "bar_hpa": inhg_to_hpa(_first(d, "bar_sea_level", "bar")),
    }


def _airlink(d: dict) -> dict:
    aqi = _first(d, "aqi_avg_val")
    return {
        "temp_c": f_to_c(_first(d, "temp_avg", "temp_last")), "hum_pct": _r(_first(d, "hum_last")),
        "pm2p5_ugm3": _r(_first(d, "pm_2p5_avg")), "pm10_ugm3": _r(_first(d, "pm_10_avg")),
        "aqi": None if aqi is None else int(round(aqi)),
    }


def parse_historic(payload: dict, now: datetime | None = None) -> list[dict]:
    """Rows for `weather_station` from a /historic response (both sensors, barometer merged)."""
    station_id = payload.get("station_id")
    iss: dict[datetime, dict] = {}
    bar: dict[datetime, float] = {}
    air: dict[datetime, dict] = {}
    for sensor in payload.get("sensors", []):
        for d in sensor.get("data") or []:
            if "ts" not in d:
                continue
            interval = int(d.get("arch_int") or 300)
            end = datetime.fromtimestamp(d["ts"], timezone.utc)
            start = end - timedelta(seconds=interval)
            if now is not None and end > now:
                continue
            if "wind_speed_avg" in d or "temp_out" in d:  # the station's own record (ISS)
                iss[start] = {**_iss(d), "interval_s": interval}
            elif "pm_2p5_avg" in d:
                if sensor.get("sensor_type") in AIRLINK_OUTDOOR:
                    air[start] = {**_airlink(d), "interval_s": interval}
            elif "bar_sea_level" in d and "temp_avg" not in d:  # the console's barometer
                bar[start] = inhg_to_hpa(d["bar_sea_level"])
    rows = []
    for start, r in iss.items():
        if r["bar_hpa"] is None:
            r["bar_hpa"] = bar.get(start)
        rows.append({"ts": start, "sensor": "iss", "station_id": station_id, **r})
    for start, r in air.items():
        rows.append({"ts": start, "sensor": "airlink", "station_id": station_id, **r})
    for r in rows:
        for c in COLUMNS:
            r.setdefault(c, None)
    return sorted(rows, key=lambda r: (r["ts"], r["sensor"]))


def _mm(inches):
    return None if inches is None else round(float(inches) * 25.4, 1)


def parse_current(payload: dict) -> dict | None:
    """The station's current conditions from a /current response, metric, or None without an ISS."""
    iss = bar = air = None
    for sensor in payload.get("sensors", []):
        for d in sensor.get("data") or []:
            if "wind_speed_last" in d or "rain_rate_last_in" in d:
                iss = d
            elif "bar_sea_level" in d and "temp" not in d:
                bar = d
            elif "pm_2p5" in d and sensor.get("sensor_type") in AIRLINK_OUTDOOR:
                air = d
    if iss is None or "ts" not in iss:
        return None
    wind = _first(iss, "wind_speed_avg_last_2_min", "wind_speed_avg_last_1_min", "wind_speed_last")
    out = {
        "at": datetime.fromtimestamp(iss["ts"], timezone.utc),
        "temp_c": f_to_c(iss.get("temp")), "hum_pct": _r(iss.get("hum"), 0),
        "dew_point_c": f_to_c(iss.get("dew_point")),
        "wind_ms": mph_to_ms(wind), "gust_ms": mph_to_ms(_first(iss, "wind_speed_hi_last_10_min", "wind_speed_hi_last_2_min")),
        "wind_dir_deg": _first(iss, "wind_dir_scalar_avg_last_2_min", "wind_dir_last"),
        "rain_rate_mm_h": _mm(iss.get("rain_rate_last_in")), "rain_15min_mm": _mm(iss.get("rainfall_last_15_min_in")),
        "rain_day_mm": _mm(iss.get("rainfall_daily_in")),
        "solar_wm2": iss.get("solar_rad"), "uv_index": _r(iss.get("uv_index")),
        "bar_hpa": inhg_to_hpa(bar.get("bar_sea_level")) if bar else None,
        "bar_change_3h_hpa": inhg_to_hpa(bar.get("bar_trend")) if bar else None,  # the console's 3-hour trend
        "air": None,
    }
    if air is not None and "ts" in air:
        aqi = _first(air, "aqi_val", "aqi_nowcast_val")
        out["air"] = {"at": datetime.fromtimestamp(_first(air, "last_report_time", "ts"), timezone.utc),
                      "pm2p5_ugm3": _r(air.get("pm_2p5")), "aqi": None if aqi is None else int(round(aqi))}
    return out


def store(conn: psycopg.Connection, rows: list[dict]) -> int:
    if not rows:
        return 0
    cols = ("ts", "sensor", "interval_s", "station_id") + COLUMNS
    sql = (
        f"INSERT INTO weather_station ({', '.join(cols)}) VALUES ({', '.join('%(' + c + ')s' for c in cols)}) "
        "ON CONFLICT (sensor, ts) DO UPDATE SET "
        + ", ".join(f"{c} = EXCLUDED.{c}" for c in cols[2:]) + ", fetched_at = now()"
    )
    with conn.cursor() as cur:
        cur.executemany(sql, rows)
    conn.commit()
    return len(rows)


def windows(since: datetime, now: datetime) -> list[tuple[datetime, datetime]]:
    """[since, now) split into the API's 24-hour maximum."""
    out, a = [], since
    while a < now:
        b = min(a + MAX_WINDOW, now)
        out.append((a, b))
        a = b
    return out


class WeatherLinkError(Exception):
    pass


@dataclass
class WeatherLinkStats:
    station: dict | None = None
    last_fetch_at: datetime | None = None
    last_error: str | None = None
    fetches: int = 0
    rows_stored: int = 0
    latest: dict | None = None  # sensor -> end of newest stored record
    current: dict | None = None  # the newest /current reading (parse_current), in memory only
    current_error: str | None = None


class WeatherLinkJob:
    def __init__(self, conninfo: dict, settings: Settings, interval_s: float = 900, retry_s: float = 300,
                 transport: httpx.BaseTransport | None = None, current_s: float = 60):
        self.conninfo = conninfo
        self.settings = settings
        self.interval_s = interval_s
        self.retry_s = retry_s
        self.current_s = current_s
        self.transport = transport
        self.stats = WeatherLinkStats()

    async def run(self) -> None:
        await asyncio.gather(self._archive_loop(), self._current_loop())

    async def _archive_loop(self) -> None:
        while True:
            ok = await asyncio.to_thread(self.tick)
            await asyncio.sleep(self.interval_s if ok else self.retry_s)

    async def _current_loop(self) -> None:
        while True:
            if self.stats.station is None:  # picked by the first archive fetch; check back soon
                await asyncio.sleep(min(5, self.current_s))
                continue
            await asyncio.to_thread(self.tick_current)
            await asyncio.sleep(self.current_s)

    def tick_current(self) -> bool:
        """Fetch the station's current conditions into stats.current (kept only in memory)."""
        try:
            with self._client() as client:
                cur = parse_current(self._get(client, f"/current/{self.stats.station['station_id']}"))
            if cur is not None:
                self.stats.current = cur
            if self.stats.current_error:
                log.info("WeatherLink current conditions are back")
            self.stats.current_error = None
            return True
        except (WeatherLinkError, httpx.HTTPError, KeyError, ValueError, TypeError) as e:
            msg = f"HTTP {e.response.status_code} from WeatherLink" if isinstance(e, httpx.HTTPStatusError) else (
                f"{type(e).__name__} reaching WeatherLink" if isinstance(e, httpx.HTTPError) else
                (str(e).strip().splitlines()[0] if str(e).strip() else type(e).__name__))
            if msg != self.stats.current_error:
                log.warning("WeatherLink current conditions failed: %s", msg)
            self.stats.current_error = msg
            return False

    def _client(self) -> httpx.Client:
        s = self.settings
        return httpx.Client(base_url=API, timeout=30, transport=self.transport,
                            headers={"X-Api-Secret": s.weatherlink_api_secret, "User-Agent": "solarmon"},
                            params={"api-key": s.weatherlink_api_key})

    @staticmethod
    def _get(client: httpx.Client, path: str, **params) -> dict:
        r = client.get(path, params=params)
        if r.status_code in (401, 403):
            try:
                msg = r.json().get("message")
            except ValueError:
                msg = None
            raise WeatherLinkError(f"WeatherLink refused {path.split('/')[1]} ({r.status_code}): {msg or 'not authorized'}")
        r.raise_for_status()
        return r.json()

    def tick(self, now: datetime | None = None) -> bool:
        now = now or datetime.now(timezone.utc)
        try:
            with self._client() as client:
                if self.stats.station is None:
                    station = pick_station(self._get(client, "/stations").get("stations", []), self.settings)
                    if station is None:
                        raise WeatherLinkError("no matching station on this WeatherLink account")
                    self.stats.station = station
                    log.info("WeatherLink: using station %s (%s)", station.get("station_name"), station.get("station_id"))
                sid = self.stats.station["station_id"]
                with psycopg.connect(**self.conninfo, connect_timeout=5) as conn:
                    latest, history_from = conn.execute(
                        "SELECT (SELECT max(ts + interval_s * interval '1 second') FROM weather_station WHERE station_id = %s), "
                        "(SELECT min(minute) FROM charge_controller_1min)", (sid,)).fetchone()
                    if latest is not None:
                        since = latest - OVERLAP
                    else:
                        since = max(history_from or now - timedelta(days=1),
                                    now - timedelta(days=self.settings.weatherlink_backfill_days))
                        since = since.replace(minute=0, second=0, microsecond=0)
                    n = 0
                    for a, b in windows(since, now):
                        payload = self._get(client, f"/historic/{sid}", **{
                            "start-timestamp": int(a.timestamp()), "end-timestamp": int(b.timestamp())})
                        n += store(conn, parse_historic(payload, now))
                    self.stats.latest = dict(conn.execute(
                        "SELECT sensor, max(ts + interval_s * interval '1 second') FROM weather_station "
                        "WHERE station_id = %s GROUP BY sensor", (sid,)).fetchall())
            if self.stats.last_error or self.stats.fetches == 0:
                log.info("WeatherLink: stored %d records since %s", n, since.astimezone().strftime("%Y-%m-%d %H:%M"))
            self.stats.fetches += 1
            self.stats.rows_stored += n
            self.stats.last_fetch_at, self.stats.last_error = now, None
            return True
        except (WeatherLinkError, httpx.HTTPError, psycopg.Error, KeyError, ValueError, TypeError) as e:
            msg = str(e).strip().splitlines()[0] if str(e).strip() else type(e).__name__
            # never echo the request URL (it carries the API key)
            if isinstance(e, httpx.HTTPStatusError):
                msg = f"HTTP {e.response.status_code} from WeatherLink"
            elif isinstance(e, httpx.HTTPError):
                msg = f"{type(e).__name__} reaching WeatherLink"
            if msg != self.stats.last_error:
                log.warning("WeatherLink fetch failed: %s", msg)
            self.stats.last_error = msg
            return False

    def describe(self) -> str:
        if self.stats.last_error:
            return f"failing: {self.stats.last_error}"
        if self.stats.last_fetch_at is None:
            return "not fetched yet"
        latest = (self.stats.latest or {}).get("iss")
        upto = f", data to {latest.astimezone():%H:%M}" if latest else ""
        cur = self.stats.current
        if self.stats.current_error:
            live = f"; current conditions failing: {self.stats.current_error}"
        else:
            live = f"; current conditions {cur['at'].astimezone():%H:%M}" if cur else ""
        return f"last fetch {self.stats.last_fetch_at.astimezone():%H:%M}{upto}{live}"

    def info(self) -> dict:
        st = self.stats.station or {}
        latest = self.stats.latest or {}
        return {
            "source": "WeatherLink (Davis station)", "text": self.describe(), "ok": not self.stats.last_error,
            "station": st.get("station_name"), "station_id": st.get("station_id"),
            "gateway": st.get("gateway_type"), "subscription": st.get("subscription_type"),
            "last_fetch_at": self.stats.last_fetch_at.isoformat() if self.stats.last_fetch_at else None,
            "latest": {k: v.isoformat() for k, v in latest.items()}, "interval_s": self.interval_s,
            "current_at": self.stats.current["at"].isoformat() if self.stats.current else None,
            "current_error": self.stats.current_error, "current_interval_s": self.current_s,
        }
