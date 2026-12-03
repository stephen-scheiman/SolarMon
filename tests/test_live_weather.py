"""The Live page's weather strip: station readings now, today's modeled sunlight against clear sky."""

import asyncio
from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from solarmon.hub import Hub
from solarmon.web.app import create_app
from solarmon.web.view import LiveState
from solarmon.web.weather import condition, live_weather, sun_times

LAT, LON = 37.0, -122.0


def test_condition_words():
    assert condition(10, False, True) == "Clear"
    assert condition(10, False, False) == "Clear night"
    assert condition(40, False, True) == "Partly cloudy"
    assert condition(75, False, True) == "Mostly cloudy"
    assert condition(100, False, True) == "Overcast"
    assert condition(5, True, True) == "Rain"
    assert condition(None, False, True) is None


def test_sun_times_bracket_noon():
    midnight = datetime(2026, 6, 21).astimezone()
    rise, set_ = sun_times(LAT, LON, midnight)
    # Midsummer in California: about 14.7 hours of daylight
    assert 14.3 < (set_ - rise).total_seconds() / 3600 < 15.1
    assert rise < midnight + timedelta(hours=13) < set_


@pytest.mark.db
def test_live_weather_combines_station_and_model(instance, settings, conn):
    settings.site_latitude, settings.site_longitude = LAT, LON
    now = datetime(2026, 6, 21, 12, 7).astimezone()
    midnight = now.replace(hour=0, minute=0)
    latest = now - timedelta(minutes=7)  # 12:00, a 5-minute record ending 12:05
    rows = [
        (latest, 20.0, 15.0, 25.0, 50, 3.0, 6.0, 270, 0.0, 1012.0),
        (latest - timedelta(minutes=20), 19.0, 18.0, 19.5, 52, 2.0, 4.0, 260, 0.4, 1011.0),
        (latest - timedelta(hours=3, minutes=5), 14.0, 13.0, 14.5, 70, 1.0, 9.0, 250, 0.2, 1010.0),
        (midnight - timedelta(minutes=30), 30.0, 30.0, 30.0, 40, 1.0, 20.0, 0, 5.0, 1000.0),  # yesterday
    ]
    for ts, t, lo, hi, hum, wind, gust, wdir, rain, bar in rows:
        conn.execute(
            "INSERT INTO weather_station (ts, sensor, interval_s, temp_c, temp_lo_c, temp_hi_c, hum_pct, wind_avg_ms, "
            "wind_hi_ms, wind_dir_deg, rain_mm, bar_hpa, station_id) VALUES (%s, 'iss', 300, %s, %s, %s, %s, %s, %s, %s, %s, %s, 1)",
            (ts, t, lo, hi, hum, wind, gust, wdir, rain, bar))
    conn.execute("INSERT INTO weather_station (ts, sensor, interval_s, pm2p5_ugm3, aqi, station_id) "
                  "VALUES (%s, 'airlink', 900, 8.5, 35, 1)", (latest - timedelta(minutes=15),))
    for i in range(44, 48):  # 11:00-12:00
        conn.execute("INSERT INTO weather_model (ts, ghi_wm2, air_temp_c, cloud_pct) VALUES (%s, %s, 19, 30)",
                     (midnight + timedelta(minutes=15 * i), 400 + i))

    w = asyncio.run(live_weather(instance.conninfo(), settings, now))
    st = w["station"]
    assert w["present"] and st["temp_c"] == 20.0 and st["wind_dir_deg"] == 270
    assert st["bar_change_3h_hpa"] == 2.0  # vs. the record three hours before the latest
    assert st["rain_30min_mm"] == 0.4 and w["condition"] == "Rain"
    assert w["today"] == {"temp_min_c": 13.0, "temp_max_c": 25.0, "rain_mm": 0.6, "gust_ms": 9.0}  # yesterday left out
    assert w["air"]["aqi"] == 35
    sun = w["sun"]
    assert sun["ghi_wm2"] == 447 and sun["cloud_pct"] == 30 and len(sun["series"]) == 4
    assert sun["today_kwh_m2"] == round((444 + 445 + 446 + 447) / 4000, 2)
    assert 800 < sun["clear_wm2"] < 1100 and sun["pct_of_clear"] == round(100 * 447 / sun["clear_wm2"])
    assert sun["clear_so_far_kwh_m2"] < sun["clear_day_kwh_m2"] and len(sun["clear_curve"]) == 96
    assert w["daylight"]


@pytest.mark.db
def test_weather_endpoint_without_data(instance, settings, conn):
    client = TestClient(create_app(LiveState(hub=Hub(), settings=settings), db=instance.conninfo()))
    assert client.get("/api/weather").json()["present"] is False


@pytest.mark.db
def test_live_weather_prefers_fresh_current_conditions(instance, settings, conn):
    from test_weatherlink import current_payload

    from solarmon.weatherlink import parse_current

    settings.site_latitude, settings.site_longitude = LAT, LON
    now = datetime(2026, 6, 21, 12, 7).astimezone()
    conn.execute(
        "INSERT INTO weather_station (ts, sensor, interval_s, temp_c, temp_lo_c, temp_hi_c, wind_hi_ms, rain_mm, bar_hpa, station_id) "
        "VALUES (%s, 'iss', 300, 20, 19, 21, 3.0, 0, 1012, 1)", (now - timedelta(minutes=12),))  # ends 12:00
    cur = parse_current(current_payload(now - timedelta(seconds=30), rain_rate_in=0.04))

    w = asyncio.run(live_weather(instance.conninfo(), settings, now, cur))
    st = w["station"]
    assert st["live"] and st["temp_c"] == 4.8 and st["bar_change_3h_hpa"] == 0.9
    assert w["condition"] == "Rain"  # it's raining now, though no stored record has rain
    assert w["today"] == {"temp_min_c": 4.8, "temp_max_c": 21.0, "rain_mm": 0.5, "gust_ms": 5.4}
    assert w["air"]["aqi"] == 18

    stale = parse_current(current_payload(now - timedelta(minutes=11)))
    w = asyncio.run(live_weather(instance.conninfo(), settings, now, stale))
    assert "live" not in w["station"] and w["station"]["temp_c"] == 20.0  # back to the stored record
