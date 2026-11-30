"""Milestone 7, step 1: Open-Meteo modeled sunlight — parsing, fetch job, and the dashboard APIs."""

from datetime import datetime, timedelta, timezone

import httpx
import pytest
from fastapi.testclient import TestClient

from solarmon.config import Settings, apply_config
from solarmon.hub import Hub
from solarmon.weather import (MAX_PAST_DAYS, WeatherJob, open_meteo_params, parse_open_meteo,
                              past_days_needed)
from solarmon.web.app import create_app
from solarmon.web.history import _spread
from solarmon.web.view import LiveState

UTC = timezone.utc


def payload(day="2026-11-20"):
    """One morning hour, in Open-Meteo's shape: each 15-minute label is the END of its interval."""
    labels = [f"{day}T16:00", f"{day}T16:15", f"{day}T16:30", f"{day}T16:45", f"{day}T17:00"]
    return {
        "minutely_15": {
            "time": labels,
            "shortwave_radiation": [85.0, 95.0, 196.0, 232.0, 279.0],
            "direct_normal_irradiance": [0.0, 0.0, 590.2, 499.7, 448.2],
            "diffuse_radiation": [89.0, 95.0, 64.0, 102.0, 147.0],  # 89 > 85: the model's top-of-hour quirk
            "temperature_2m": [4.0, 4.5, 5.0, 5.5, None],
        },
        "hourly": {"time": [f"{day}T16:00", f"{day}T17:00"], "cloud_cover": [80, 20]},
    }


# ------------------------------------------------------------------ parsing
def test_parse_stores_interval_starts_and_skips_unfinished():
    now = datetime(2026, 11, 20, 16, 50, tzinfo=UTC)
    rows = parse_open_meteo(payload(), now)
    # 16:00..16:45 labels are finished (end <= now); 17:00 isn't
    assert [r[0] for r in rows] == [datetime(2026, 11, 20, 15, 45, tzinfo=UTC) + timedelta(minutes=15 * i) for i in range(4)]
    first = rows[0]
    assert first[1] == 85 and first[3] == 85  # diffuse clamped to the total
    assert first[2] == 0 and first[4] == 4.0
    # cloud cover comes from the nearest hour to the interval's middle
    assert [r[5] for r in rows] == [80, 80, 80, 20]  # midpoints 15:52, 16:07, 16:22 -> 16:00; 16:37 -> 17:00


def test_params_round_location():
    p = open_meteo_params(38.4812, -120.4334, 5)
    assert (p["latitude"], p["longitude"], p["past_days"], p["timezone"]) == ("38.48", "-120.43", 5, "GMT")


def test_past_days_needed():
    now = datetime(2026, 11, 30, 12, tzinfo=UTC)
    assert past_days_needed(None, now - timedelta(days=3, hours=2), now) == 4  # back to the start of history
    assert past_days_needed(None, now - timedelta(days=400), now) == MAX_PAST_DAYS
    assert past_days_needed(None, None, now) == 1
    assert past_days_needed(now - timedelta(minutes=30), None, now) == 2  # refresh the last two days
    assert past_days_needed(now - timedelta(days=6), None, now) == 7


def test_spread_fills_short_buckets_and_averages_long_ones():
    t0 = datetime(2026, 11, 20, 16, tzinfo=UTC)
    rows = [(t0, 900, 100, 5.0), (t0 + timedelta(minutes=15), 900, 300, 7.0)]
    times = [(t0 + timedelta(minutes=5 * i)).timestamp() for i in range(7)]
    sun, temp = _spread(rows, times, 300, 2)
    assert sun == [100, 100, 100, 300, 300, 300, None] and temp[3] == 7.0
    sun, _ = _spread(rows, [t0.timestamp()], 1800, 2)
    assert sun == [200]
    # 5-minute records, one missing a value: the bucket averages what it has
    rows = [(t0, 300, 10, None), (t0 + timedelta(minutes=5), 300, 20, 2.0)]
    a, b = _spread(rows, [t0.timestamp()], 600, 2)
    assert a == [15] and b == [2.0]


def test_site_config():
    s = apply_config(Settings(), {"site": {"latitude": 38.48, "longitude": -120.43}, "weather": {"open_meteo": False}})
    assert (s.site_latitude, s.site_longitude, s.weather_open_meteo) == (38.48, -120.43, False)
    assert Settings().site_latitude is None
    with pytest.raises(ValueError):
        apply_config(Settings(), {"site": {"latitude": 138.0, "longitude": 0}})


# --------------------------------------------------------------- with the DB
def _job(instance, settings, calls, status=200):
    settings.site_latitude, settings.site_longitude = 38.48, -120.43

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(dict(request.url.params))
        return httpx.Response(status, json=payload() if status == 200 else {"reason": "nope"})

    return WeatherJob(instance.conninfo(), settings, transport=httpx.MockTransport(handler))


@pytest.mark.db
def test_job_stores_and_refreshes(instance, settings, conn):
    calls = []
    job = _job(instance, settings, calls)
    now = datetime(2026, 11, 20, 17, 5, tzinfo=UTC)
    assert job.tick(now) and job.stats.rows_stored == 5
    assert calls[0]["latitude"] == "38.48" and calls[0]["past_days"] == "1"
    conn.execute("UPDATE weather_model SET ghi_wm2 = 1")
    assert job.tick(now)  # the second fetch overwrites (the model revises recent values)
    assert conn.execute("SELECT count(*), min(ghi_wm2) FROM weather_model").fetchone() == (5, 85)
    assert calls[1]["past_days"] == "2"
    day = conn.execute("SELECT sun_kwh_m2, intervals FROM weather_daily").fetchone()
    assert float(day[0]) == pytest.approx((85 + 95 + 196 + 232 + 279) / 4000) and day[1] == 5
    assert job.describe().startswith("last fetch") and job.info()["ok"]


@pytest.mark.db
def test_job_reports_failures(instance, settings, conn):
    job = _job(instance, settings, [], status=500)
    assert not job.tick(datetime(2026, 11, 20, 17, 5, tzinfo=UTC))
    assert job.describe().startswith("failing") and not job.info()["ok"]


@pytest.mark.db
def test_history_and_energy_include_sunlight(instance, settings, conn):
    from test_rollup import LATER, RUN, T0, packets, write
    from solarmon.db.rollup import rollup_all

    write(instance, settings, packets(RUN))
    rollup_all(conn, settings, now=LATER)
    assert _job(instance, settings, []).tick(datetime(2026, 11, 20, 17, 5, tzinfo=UTC))
    live = LiveState(hub=Hub(), settings=settings, pipeline=None)
    client = TestClient(create_app(live, db=instance.conninfo()))
    d = client.get("/api/history", params={"from": T0.isoformat(), "to": (T0 + timedelta(minutes=20)).isoformat()}).json()
    s = d["series"]
    assert s["sun_wm2"][0] == 95 and s["sun_wm2"][-1] == 196 and s["air_temp_c"][0] == 4.5  # 16:00-16:15 and 16:15-16:30
    e = client.get("/api/energy?days=400").json()
    day = next(x for x in e["days"] if x["day"] == "2026-11-20")
    assert day["sun_kwh_m2"] == round((85 + 95 + 196 + 232 + 279) / 4000, 2) and day["sun_intervals"] == 5
