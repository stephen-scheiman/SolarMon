"""Modeled sunlight and weather for the site, from Open-Meteo (milestone 7, step 1).

Open-Meteo (https://open-meteo.com) is free and needs no account. Every 15 minutes
SolarMon asks it for the site's 15-minute sunlight (global, direct and diffuse), air
temperature and hourly cloud cover, and stores them in `weather_model`. The first fetch
reaches back to the start of SolarMon's history (up to 92 days, the API's limit); later
fetches refresh the last two days, because the model revises recent values.

Open-Meteo labels each 15-minute value with the END of the interval it averages (the
value at 16:00 covers 15:45–16:00). SolarMon stores it under the interval's START, like
its own 1-minute tables. Only finished intervals are stored; forecasts are not.

The only thing sent is the site's latitude and longitude from `[site]` in config.toml.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import httpx
import psycopg

from .config import Settings

log = logging.getLogger(__name__)

OPEN_METEO_URL = "https://api.open-meteo.com/v1/forecast"
INTERVAL = timedelta(minutes=15)
MAX_PAST_DAYS = 92  # Open-Meteo's forecast API limit
REFRESH_DAYS = 2  # recent values are revised by the model; refetch this many days


def open_meteo_params(lat: float, lon: float, past_days: int) -> dict:
    return {
        "latitude": f"{lat:.2f}", "longitude": f"{lon:.2f}",  # ~1 km; plenty for weather
        "minutely_15": "shortwave_radiation,direct_normal_irradiance,diffuse_radiation,temperature_2m",
        "hourly": "cloud_cover",
        "past_days": past_days, "forecast_days": 1, "timezone": "GMT",
    }


def _utc(label: str) -> datetime:
    return datetime.fromisoformat(label).replace(tzinfo=timezone.utc)


def _int(v) -> int | None:
    return None if v is None else int(round(v))


def parse_open_meteo(payload: dict, now: datetime) -> list[tuple]:
    """Rows (ts, ghi, dni, dhi, air_temp_c, cloud_pct) for each finished 15-minute interval."""
    m = payload["minutely_15"]
    hourly = payload.get("hourly") or {}
    clouds = {_utc(t): c for t, c in zip(hourly.get("time", []), hourly.get("cloud_cover", []))}
    rows = []
    for i, label in enumerate(m["time"]):
        end = _utc(label)
        if end > now:
            continue  # not finished yet (a forecast)
        ghi = m["shortwave_radiation"][i]
        if ghi is None:
            continue
        ghi = max(0, _int(ghi))
        dhi = _int(m["diffuse_radiation"][i])
        if dhi is not None:
            dhi = max(0, min(dhi, ghi))  # the model occasionally reports diffuse above the total
        dni = _int(m["direct_normal_irradiance"][i])
        temp = m["temperature_2m"][i]
        start = end - INTERVAL
        mid = start + INTERVAL / 2
        hour = (mid + timedelta(minutes=30)).replace(minute=0, second=0, microsecond=0)
        rows.append((start, ghi, None if dni is None else max(0, dni), dhi,
                     None if temp is None else round(float(temp), 1), _int(clouds.get(hour))))
    return rows


def store(conn: psycopg.Connection, rows: list[tuple]) -> int:
    if not rows:
        return 0
    with conn.cursor() as cur:
        cur.executemany(
            """
            INSERT INTO weather_model (ts, ghi_wm2, dni_wm2, dhi_wm2, air_temp_c, cloud_pct)
            VALUES (%s, %s, %s, %s, %s, %s)
            ON CONFLICT (ts) DO UPDATE SET ghi_wm2 = EXCLUDED.ghi_wm2, dni_wm2 = EXCLUDED.dni_wm2,
                dhi_wm2 = EXCLUDED.dhi_wm2, air_temp_c = EXCLUDED.air_temp_c, cloud_pct = EXCLUDED.cloud_pct,
                fetched_at = now()
            """,
            rows,
        )
    conn.commit()
    return len(rows)


def past_days_needed(latest: datetime | None, history_from: datetime | None, now: datetime) -> int:
    """How many past days to ask for: back to the start of history at first, then a short refresh."""
    if latest is None:
        start = history_from or now
        days = (now - start).days + 1
    else:
        days = max(REFRESH_DAYS, (now - latest).days + 1)
    return max(1, min(MAX_PAST_DAYS, days))


@dataclass
class WeatherStats:
    last_fetch_at: datetime | None = None
    last_error: str | None = None
    fetches: int = 0
    rows_stored: int = 0
    latest: datetime | None = None  # start of the newest stored interval


class WeatherJob:
    """Fetches Open-Meteo every 15 minutes inside `solarmon run` (in a worker thread)."""

    def __init__(self, conninfo: dict, settings: Settings, interval_s: float = 900, retry_s: float = 300,
                 transport: httpx.BaseTransport | None = None):
        self.conninfo = conninfo
        self.settings = settings
        self.interval_s = interval_s
        self.retry_s = retry_s
        self.transport = transport  # tests swap in a mock
        self.stats = WeatherStats()

    async def run(self) -> None:
        while True:
            ok = await asyncio.to_thread(self.tick)
            await asyncio.sleep(self.interval_s if ok else self.retry_s)

    def fetch(self, past_days: int) -> dict:
        s = self.settings
        with httpx.Client(timeout=30, transport=self.transport, headers={"User-Agent": "solarmon"}) as client:
            r = client.get(OPEN_METEO_URL, params=open_meteo_params(s.site_latitude, s.site_longitude, past_days))
            r.raise_for_status()
            return r.json()

    def tick(self, now: datetime | None = None) -> bool:
        now = now or datetime.now(timezone.utc)
        try:
            with psycopg.connect(**self.conninfo, connect_timeout=5) as conn:
                latest, history_from = conn.execute(
                    "SELECT (SELECT max(ts) FROM weather_model), (SELECT min(minute) FROM charge_controller_1min)"
                ).fetchone()
                past = past_days_needed(latest, history_from, now)
                rows = parse_open_meteo(self.fetch(past), now)
                n = store(conn, rows)
                self.stats.latest = conn.execute("SELECT max(ts) FROM weather_model").fetchone()[0]
            if self.stats.last_error or self.stats.fetches == 0:
                log.info("Open-Meteo: stored %d intervals (%d days back)", n, past)
            self.stats.fetches += 1
            self.stats.rows_stored += n
            self.stats.last_fetch_at, self.stats.last_error = now, None
            return True
        except (httpx.HTTPError, psycopg.Error, KeyError, ValueError, TypeError) as e:
            msg = str(e).strip().splitlines()[0] if str(e).strip() else type(e).__name__
            if msg != self.stats.last_error:
                log.warning("Open-Meteo fetch failed: %s", msg)
            self.stats.last_error = msg
            return False

    def describe(self) -> str:
        if self.stats.last_error:
            return f"failing: {self.stats.last_error}"
        if self.stats.last_fetch_at is None:
            return "not fetched yet"
        latest = f", data to {(self.stats.latest + INTERVAL).astimezone():%H:%M}" if self.stats.latest else ""
        return f"last fetch {self.stats.last_fetch_at.astimezone():%H:%M}{latest}"

    def info(self) -> dict:
        s = self.settings
        return {
            "source": "Open-Meteo (modeled)", "text": self.describe(), "ok": not self.stats.last_error,
            "latitude": s.site_latitude, "longitude": s.site_longitude,
            "last_fetch_at": self.stats.last_fetch_at.isoformat() if self.stats.last_fetch_at else None,
            "latest_to": (self.stats.latest + INTERVAL).isoformat() if self.stats.latest else None,
            "interval_s": self.interval_s,
        }
