"""Milestone 7, step 3: sun position, clear-sky sunlight and learned-baseline performance."""

from datetime import date, datetime, timedelta, timezone

import pytest

from solarmon.performance import update_performance
from solarmon.solar import clear_sky_ghi, clear_sky_kwh_m2, cos_zenith

UTC = timezone.utc
LAT, LON = 38.48, -120.43


# ------------------------------------------------------------------ sun math
def test_solar_noon_and_height():
    # Late November at 38.5°N: noon around 11:50 local (19:50 UTC), sun about 60° from overhead
    times = [datetime(2026, 11, 28, 18, tzinfo=UTC) + timedelta(minutes=m) for m in range(240)]
    best = max(times, key=lambda t: cos_zenith(LAT, LON, t))
    assert abs((best - datetime(2026, 11, 28, 19, 50, tzinfo=UTC)).total_seconds()) <= 300
    assert cos_zenith(LAT, LON, best) == pytest.approx(0.50, abs=0.01)
    assert cos_zenith(LAT, LON, datetime(2026, 11, 28, 8, tzinfo=UTC)) < 0  # midnight local


def test_clear_sky_totals_follow_the_seasons():
    nov = clear_sky_kwh_m2(LAT, LON, datetime(2026, 11, 28, 8, tzinfo=UTC), datetime(2026, 11, 29, 8, tzinfo=UTC))
    jun = clear_sky_kwh_m2(LAT, LON, datetime(2026, 6, 21, 7, tzinfo=UTC), datetime(2026, 6, 22, 7, tzinfo=UTC))
    assert 2.6 < nov < 3.3 and 8.0 < jun < 9.5
    assert clear_sky_ghi(0) == 0 and clear_sky_ghi(1) == pytest.approx(1037, abs=5)


# --------------------------------------------------------------- with the DB
def _devices(conn):
    for port in (2, 3):
        conn.execute("INSERT INTO devices (port, device_type, model, name, first_seen, last_seen) "
                     "VALUES (%s, 3, 'FLEXmax', %s, now(), now())", (port, {2: "Shop", 3: "Post"}[port]))


def _day(conn, day: date, clearness: float, cloud: int, kwh: dict, absorb_share: float = 0.0):
    ds = conn.execute("SELECT %s::date::timestamptz", (day,)).fetchone()[0]
    daylight = []
    for i in range(96):
        t = ds + timedelta(minutes=15 * i)
        ghi = round(clearness * clear_sky_ghi(cos_zenith(LAT, LON, t + timedelta(minutes=7.5))))
        conn.execute("INSERT INTO weather_model (ts, ghi_wm2, air_temp_c, cloud_pct) VALUES (%s, %s, 10, %s)", (t, ghi, cloud))
        if ghi >= 100:
            daylight.append(t)
    for port, e in kwh.items():
        conn.execute("INSERT INTO solar_daily (day, port, energy_kwh, peak_pv_w) VALUES (%s, %s, %s, 0)", (day, port, e))
        n_absorb = round(len(daylight) * absorb_share)
        for k, t in enumerate(daylight):
            conn.execute(
                """INSERT INTO charge_controller_1min (minute, port, samples, charger_mode, pv_voltage_v, pv_power_w,
                       pv_power_max_w, charge_current_a, charge_power_w, daily_energy_kwh)
                   VALUES (%s, %s, 60, %s, 0, 0, 0, 0, 0, 0)""", (t, port, "Absorb" if k < n_absorb else "Bulk"))


@pytest.mark.db
def test_baselines_judge_clear_days_and_skip_cloudy_and_full_battery_days(settings, conn):
    settings.site_latitude, settings.site_longitude = LAT, LON
    _devices(conn)
    d0 = date(2026, 11, 10)
    for i in range(3):  # three normal clear days: Shop makes half what Post does
        _day(conn, d0 + timedelta(days=i), 0.9, 5, {2: 4.0, 3: 8.0})
    _day(conn, d0 + timedelta(days=3), 0.9, 5, {2: 4.0, 3: 6.0})  # Post drops 25%
    _day(conn, d0 + timedelta(days=4), 0.3, 90, {2: 1.0, 3: 2.0})  # cloudy
    _day(conn, d0 + timedelta(days=5), 0.9, 5, {2: 3.0, 3: 5.0}, absorb_share=0.5)  # battery full by noon
    assert update_performance(conn, settings, [d0 + timedelta(days=i) for i in range(6)],
                              now=datetime(2026, 11, 20, tzinfo=UTC)) == 6

    def row(i, port):
        return conn.execute(
            "SELECT performance_pct, eligible, baseline_days, peer_ratio, peer_baseline, curtailed_pct "
            "FROM array_performance_daily WHERE day = %s AND port = %s", (d0 + timedelta(days=i), port)).fetchone()

    cond = conn.execute("SELECT is_clear, clearness, complete FROM solar_conditions_daily WHERE day = %s", (d0,)).fetchone()
    assert cond[0] and float(cond[1]) == pytest.approx(0.9, abs=0.02) and cond[2]
    # first three days build the baseline; nothing to judge them by yet
    assert row(0, 3)[0] is None and row(0, 3)[1] and row(2, 3)[2] == 2
    # day 4: Post at 75% of its clear-day norm, Shop normal; the Shop/Post ratio moves from 0.5 to 0.67
    perf, eligible, n, peer, peer_base, cur = row(3, 3)
    assert float(perf) == pytest.approx(75, abs=2.5) and n == 3 and eligible
    assert float(row(3, 2)[0]) == pytest.approx(100, abs=2.5)  # days shorten a little, kWh in the test do not
    assert float(row(3, 2)[3]) == pytest.approx(0.67, abs=0.01) and float(row(3, 2)[4]) == 0.5
    # cloudy day: not eligible (not clear), and doesn't count towards baselines
    assert not row(4, 3)[1]
    assert not conn.execute("SELECT is_clear FROM solar_conditions_daily WHERE day = %s", (d0 + timedelta(days=4),)).fetchone()[0]
    # battery full half the day: throttled, not eligible
    assert float(row(5, 3)[5]) == pytest.approx(50, abs=1) and not row(5, 3)[1]


@pytest.mark.db
def test_no_site_means_no_performance(settings, conn):
    settings.site_latitude = None
    assert update_performance(conn, settings, [date(2026, 11, 10)]) == 0


@pytest.mark.db
def test_energy_api_reports_learning(instance, settings, conn):
    from fastapi.testclient import TestClient

    from solarmon.hub import Hub
    from solarmon.web.app import create_app
    from solarmon.web.view import LiveState

    settings.site_latitude, settings.site_longitude = LAT, LON
    _devices(conn)
    today = conn.execute("SELECT current_date").fetchone()[0]
    day = today - timedelta(days=2)
    _day(conn, day, 0.9, 5, {2: 4.0, 3: 8.0})
    conn.execute("INSERT INTO daily_summary (day, solar_kwh, coverage_pct, complete) VALUES (%s, 12, 100, true)", (day,))
    update_performance(conn, settings, [day])
    d = TestClient(create_app(LiveState(hub=Hub(), settings=settings), db=instance.conninfo())).get("/api/energy?days=7").json()
    x = next(r for r in d["days"] if r["day"] == day.isoformat())
    assert x["conditions"]["clear"] and x["performance"]["3"]["eligible"] and x["performance"]["2"]["peer_ratio"] == 0.5
    assert d["learning"]["needed_days"] == 3 and d["learning"]["arrays"]["3"]["clear_days"] == 1


@pytest.mark.db
def test_events_for_a_lagging_array_and_its_recovery(settings, conn):
    settings.site_latitude, settings.site_longitude = LAT, LON
    _devices(conn)
    d0 = date(2026, 11, 10)
    plan = [
        (0.9, 5, {2: 4.0, 3: 8.0}, 0.0),   # 0-2: normal clear days (baselines)
        (0.9, 5, {2: 4.0, 3: 8.0}, 0.0),
        (0.9, 5, {2: 4.0, 3: 8.0}, 0.0),
        (0.9, 5, {2: 4.0, 3: 6.0}, 0.0),   # 3: Post low -> underperforming
        (0.3, 90, {2: 1.0, 3: 1.0}, 0.0),  # 4: cloudy, Post looks bad but isn't judged
        (0.9, 5, {2: 3.0, 3: 3.0}, 0.5),   # 5: battery full, not judged
        (0.9, 5, {2: 4.0, 3: 6.0}, 0.0),   # 6: Post low again -> underperforming + ratio shift
        (0.9, 5, {2: 4.0, 3: 8.0}, 0.0),   # 7: Post back -> normal
    ]
    for i, (clearness, cloud, kwh, absorb) in enumerate(plan):
        _day(conn, d0 + timedelta(days=i), clearness, cloud, kwh, absorb)
    days = [d0 + timedelta(days=i) for i in range(len(plan))]
    now = datetime(2026, 11, 18, 12, tzinfo=UTC)
    events = []
    update_performance(conn, settings, days, now, events)
    got = [(e.port, e.kind, e.ts.astimezone(UTC).date() - timedelta(days=1)) for e in events]
    assert got == [
        (3, "array_underperforming", d0 + timedelta(days=3)),
        (3, "array_underperforming", d0 + timedelta(days=6)),
        (3, "array_ratio_shift", d0 + timedelta(days=6)),
        (3, "array_normal", d0 + timedelta(days=7)),
    ]
    assert all(e.port != 2 for e in events)  # Shop's share went *up*; that's not Shop's fault
    text = {e.kind: e.description for e in events}
    assert text["array_underperforming"].startswith("Post Panels made 6.0 kWh on a clear")
    assert "lagging Shop Panels" in text["array_ratio_shift"] and "dirt, shade or a fault on Post Panels" in text["array_ratio_shift"]
    # recomputing (the hourly pass) doesn't repeat them
    again = []
    update_performance(conn, settings, days, now, again)
    assert again == [] and conn.execute("SELECT count(*) FROM events").fetchone()[0] == 4


@pytest.mark.db
def test_old_days_stay_quiet(settings, conn):
    settings.site_latitude, settings.site_longitude = LAT, LON
    _devices(conn)
    d0 = date(2026, 11, 10)
    for i in range(3):
        _day(conn, d0 + timedelta(days=i), 0.9, 5, {2: 4.0, 3: 8.0})
    _day(conn, d0 + timedelta(days=3), 0.9, 5, {2: 4.0, 3: 6.0})
    events = []
    update_performance(conn, settings, [d0 + timedelta(days=i) for i in range(4)], datetime(2026, 12, 20, tzinfo=UTC), events)
    assert events == []
