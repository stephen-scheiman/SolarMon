"""Milestone 7, step 2: WeatherLink (Davis station + outdoor AirLink) — parsing, fetch job, APIs."""

from datetime import datetime, timedelta, timezone

import httpx
import pytest
from fastapi.testclient import TestClient

from solarmon.config import Settings, apply_config
from solarmon.hub import Hub
from solarmon.weatherlink import WeatherLinkJob, parse_historic, pick_station, windows
from solarmon.web.app import create_app
from solarmon.web.view import LiveState

UTC = timezone.utc
T = datetime(2026, 11, 20, 18, 0, tzinfo=UTC)  # end of a 5-minute record
KEY, SECRET = "test-key-123", "test-secret-456"


def iss(end, temp_f=50.0, solar=None, rain_mm=0.0):
    return {"ts": int(end.timestamp()), "arch_int": 300, "temp_avg": temp_f, "temp_lo": temp_f - 1, "temp_hi": temp_f + 1,
            "hum_last": 80, "dew_point_last": 44.0, "wind_speed_avg": 5.0, "wind_speed_hi": 10.0,
            "wind_dir_of_prevail": 270, "rainfall_mm": rain_mm, "solar_rad_avg": solar, "uv_index_avg": None}


def payload(ends, solar=None):
    return {
        "station_id": 114122,
        "sensors": [
            {"lsid": 1, "sensor_type": 43, "data": [iss(e, solar=solar) for e in ends]},
            {"lsid": 2, "sensor_type": 242, "data": [{"ts": int(e.timestamp()), "arch_int": 300, "bar_sea_level": 29.96} for e in ends]},
            {"lsid": 3, "sensor_type": 243, "data": [{"ts": int(ends[0].timestamp()), "arch_int": 300, "temp_in": 70}]},
            {"lsid": 4, "sensor_type": 323, "data": [{"ts": int(e.timestamp()), "arch_int": 900, "temp_avg": 46.0,
                                                      "hum_last": 90, "pm_2p5_avg": 12.34, "pm_10_avg": 20.0, "aqi_avg_val": 51.2}
                                                     for e in ends if e.timestamp() % 900 == 0]},
            {"lsid": 5, "sensor_type": 326, "data": [{"ts": int(ends[-1].timestamp()), "arch_int": 900, "pm_2p5_avg": 99.0}]},
        ],
    }


# ------------------------------------------------------------------ parsing
def test_parse_historic_merges_barometer_converts_units_and_skips_indoor():
    rows = parse_historic(payload([T]))
    iss_row, air_row = rows[0] if rows[0]["sensor"] == "airlink" else rows[1], None
    by = {r["sensor"]: r for r in rows}
    assert set(by) == {"iss", "airlink"}  # inside temp and the indoor AirLink are ignored
    s = by["iss"]
    assert s["ts"] == T - timedelta(minutes=5) and s["interval_s"] == 300 and s["station_id"] == 114122
    assert (s["temp_c"], s["temp_lo_c"], s["temp_hi_c"]) == (10.0, 9.4, 10.6)
    assert s["wind_avg_ms"] == 2.2 and s["wind_hi_ms"] == 4.5 and s["bar_hpa"] == 1014.6
    assert s["solar_wm2"] is None and s["pm2p5_ugm3"] is None
    a = by["airlink"]
    assert a["ts"] == T - timedelta(minutes=15) and a["pm2p5_ugm3"] == 12.3 and a["aqi"] == 51


def test_parse_skips_unfinished_records():
    assert parse_historic(payload([T]), now=T - timedelta(seconds=1)) == []


def test_pick_station():
    stations = [{"station_id": 1, "station_name": "Far", "latitude": 37.0, "longitude": -122.0, "active": True},
                {"station_id": 2, "station_name": "Near", "latitude": 38.5, "longitude": -120.4, "active": True}]
    s = Settings()
    assert pick_station(stations, s)["station_id"] == 1  # no site: the first
    s.site_latitude, s.site_longitude = 38.48, -120.43
    assert pick_station(stations, s)["station_id"] == 2
    s.weatherlink_station_id = 1
    assert pick_station(stations, s)["station_id"] == 1
    s.weatherlink_station_id = 9
    assert pick_station(stations, s) is None


def test_windows_respect_the_24_hour_limit():
    w = windows(T - timedelta(hours=50), T)
    assert len(w) == 3 and w[0][1] - w[0][0] == timedelta(hours=24) and w[-1][1] == T


def test_weatherlink_config():
    s = apply_config(Settings(), {"weatherlink": {"api_key": " k ", "api_secret": "s", "station_id": 114122}})
    assert (s.weatherlink_api_key, s.weatherlink_api_secret, s.weatherlink_station_id) == ("k", "s", 114122)


# --------------------------------------------------------------- with the DB
def _job(instance, settings, calls, historic_status=200, solar=None):
    settings.site_latitude, settings.site_longitude = 38.48, -120.43
    settings.weatherlink_api_key, settings.weatherlink_api_secret = KEY, SECRET

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["X-Api-Secret"] == SECRET and request.url.params["api-key"] == KEY
        calls.append((request.url.path, dict(request.url.params)))
        if request.url.path.endswith("/stations"):
            return httpx.Response(200, json={"stations": [
                {"station_id": 114122, "station_name": "Mountain House", "latitude": 38.5, "longitude": -120.4,
                 "active": True, "gateway_type": "WeatherLink Live", "subscription_type": "Pro"}]})
        if historic_status != 200:
            return httpx.Response(historic_status, json={"code": str(historic_status), "message": "Access is not authorized"})
        a = int(request.url.params["start-timestamp"])
        b = int(request.url.params["end-timestamp"])
        ends = [datetime.fromtimestamp(t, UTC) for t in range(a - a % 300 + 300, b + 1, 300)]
        return httpx.Response(200, json=payload(ends, solar=solar) if ends else {"station_id": 114122, "sensors": []})

    return WeatherLinkJob(instance.conninfo(), settings, transport=httpx.MockTransport(handler))


@pytest.mark.db
def test_job_backfills_then_catches_up(instance, settings, conn):
    calls = []
    job = _job(instance, settings, calls)
    now = T + timedelta(minutes=2)
    settings.weatherlink_backfill_days = 2  # no SolarMon history in this test: reach back 2 days
    assert job.tick(now), job.stats.last_error
    historic = [c for c in calls if "/historic/" in c[0]]
    assert len(historic) == 2  # no SolarMon history yet: one day back, then the last 2 minutes
    n_iss = conn.execute("SELECT count(*) FROM weather_station WHERE sensor = 'iss'").fetchone()[0]
    assert n_iss == 24 * 12 and job.stats.station["station_name"] == "Mountain House"
    calls.clear()
    assert job.tick(now + timedelta(minutes=15))
    (path, params), = [c for c in calls if "/historic/" in c[0]]  # one window, from an hour before the newest record
    assert int(params["start-timestamp"]) == int((T - timedelta(hours=1)).timestamp())
    assert not any(c[0].endswith("/stations") for c in calls)  # the station is remembered
    assert job.info()["latest"]["iss"] and job.describe().startswith("last fetch")


@pytest.mark.db
def test_job_reports_refusals_without_leaking_the_key(instance, settings, conn):
    job = _job(instance, settings, [], historic_status=403)
    assert not job.tick(T)
    assert "403" in job.stats.last_error and KEY not in job.stats.last_error and SECRET not in job.stats.last_error


@pytest.mark.db
def test_apis_show_station_weather(instance, settings, conn):
    from solarmon.db.rollup import rollup_all
    from test_rollup import LATER, RUN, T0, packets, write

    write(instance, settings, packets(RUN))
    rollup_all(conn, settings, now=LATER)
    settings.weatherlink_backfill_days = 2
    job = _job(instance, settings, [], solar=400)
    assert job.tick(T0 + timedelta(hours=30))
    client = TestClient(create_app(LiveState(hub=Hub(), settings=settings), db=instance.conninfo()))
    s = client.get("/api/history", params={"from": T0.isoformat(), "to": (T0 + timedelta(minutes=20)).isoformat()}).json()["series"]
    assert s["outdoor_temp_c"][0] == 10.0 and s["sun_measured_wm2"][0] == 400 and s["wind_ms"][0] == 2.2
    assert s["pm2p5_ugm3"][0] == 12.3
    e = client.get("/api/energy?days=400").json()
    day = next(x for x in e["days"] if x["day"] == "2026-11-20")
    # the station's records start mid-morning, so its sunlight doesn't replace the model for this day
    assert day["sun_source"] is None and day["sun_kwh_m2"] is None
    assert (day["air_min_c"], day["air_max_c"], day["air_source"]) == (9.4, 10.6, "station")
    assert day["pm2p5_max"] == 12.3 and day["wind_hi_ms"] == 4.5


def test_day_weather_prefers_a_fully_measured_day():
    from solarmon.web.history import _day_weather

    model = (2.5, 96, 40, 5.0, 12.0)
    full = (4.0, 15.0, 1.2, 6.0, 3.1, 90, 8.0, 20.0)
    d = _day_weather(model, full)
    assert (d["sun_kwh_m2"], d["sun_source"], d["sun_model_kwh_m2"]) == (3.1, "station", 2.5)
    assert (d["air_min_c"], d["air_source"], d["rain_mm"], d["pm2p5_max"]) == (4.0, "station", 1.2, 20.0)
    partial = full[:5] + (60,) + full[6:]
    d = _day_weather(model, partial)
    assert (d["sun_kwh_m2"], d["sun_source"]) == (2.5, "model")
    d = _day_weather(model, (None, None, None, None, None, None, None, None))
    assert d["air_source"] == "model" and d["air_min_c"] == 5.0


# ------------------------------------------------------- current conditions
def current_payload(ts=T, rain_rate_in=0.0):
    """Trimmed from a real /current response: ISS (type 43), barometer (242), indoor (243), outdoor AirLink (323), indoor AirLink (326)."""
    t = int(ts.timestamp())
    return {"station_id": 114122, "generated_at": t + 30, "sensors": [
        {"lsid": 1, "sensor_type": 43, "data_structure_type": 10, "data": [{
            "ts": t, "temp": 40.6, "hum": 95.3, "dew_point": 39.4, "wind_speed_last": 3, "wind_speed_avg_last_2_min": 4,
            "wind_speed_hi_last_10_min": 12, "wind_dir_scalar_avg_last_2_min": 225, "wind_dir_last": 200,
            "rain_rate_last_in": rain_rate_in, "rainfall_last_15_min_in": 0.0, "rainfall_daily_in": 0.02,
            "solar_rad": None, "uv_index": None}]},
        {"lsid": 2, "sensor_type": 242, "data": [{"ts": t, "bar_sea_level": 30.003, "bar_trend": 0.026, "bar_absolute": 25.778}]},
        {"lsid": 3, "sensor_type": 243, "data": [{"ts": t, "temp_in": 68.9, "hum_in": 44.3}]},
        {"lsid": 4, "sensor_type": 323, "data": [{"ts": t, "last_report_time": t, "pm_2p5": 9.26, "aqi_val": 18.5, "temp": 43.1}]},
        {"lsid": 5, "sensor_type": 326, "data": [{"ts": t, "last_report_time": t, "pm_2p5": 48.5, "aqi_val": 74.5, "temp": 70}]},
    ]}


def test_parse_current_reads_station_barometer_and_outdoor_airlink():
    from solarmon.weatherlink import parse_current

    c = parse_current(current_payload())
    assert c["at"] == T and c["temp_c"] == 4.8 and c["hum_pct"] == 95 and c["dew_point_c"] == 4.1
    assert c["wind_ms"] == 1.8 and c["gust_ms"] == 5.4 and c["wind_dir_deg"] == 225  # the 2-minute average
    assert c["bar_hpa"] == 1016.0 and c["bar_change_3h_hpa"] == 0.9
    assert c["rain_day_mm"] == 0.5 and c["rain_rate_mm_h"] == 0.0
    assert c["air"] == {"at": T, "pm2p5_ugm3": 9.3, "aqi": 18}  # outdoor, not the indoor AirLink
    assert parse_current({"sensors": []}) is None


@pytest.mark.db
def test_current_conditions_poll_keeps_the_latest_in_memory(instance, settings, conn):
    calls = []
    job = _job(instance, settings, calls)
    job.transport = httpx.MockTransport(lambda r: (calls.append(r.url.path), httpx.Response(200, json=current_payload()))[1])
    job.stats.station = {"station_id": 114122}
    assert job.tick_current() and calls == ["/v2/current/114122"]
    assert job.stats.current["temp_c"] == 4.8 and job.info()["current_at"] == T.isoformat()
    job.transport = httpx.MockTransport(lambda r: httpx.Response(500))
    assert not job.tick_current()
    assert job.stats.current["temp_c"] == 4.8  # the last good reading stays
    assert job.stats.current_error == "HTTP 500 from WeatherLink" and job.info()["current_error"] == job.stats.current_error
