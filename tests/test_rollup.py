"""Rollups, generator runs, daily summaries and retention (against the throwaway cluster)."""

import asyncio
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

from solarmon.capture import RawDatagram, read_legacy_log
from solarmon.db.rollup import apply_retention, rollup_all, update_generator_runs
from solarmon.db.writer import DbWriter
from solarmon.decoder import decode_packet

pytestmark = pytest.mark.db
FIXTURES = Path(__file__).parent / "fixtures"

# 2026-11-20 08:00 PST
T0 = datetime(2026, 11, 20, 16, 0, tzinfo=timezone.utc)
CC = "<03,3,00,24,19,067,011,05,03,000,02,533,0022,00>"
BM = "<04,4,0221,0002,0002,08,00039,534,047,000,00,08>"  # 53.4 V, 47 %


def radian(state: str) -> str:
    if state == "off":  # inverting 5 A per leg, no AC on GEN
        legs, op, ac, misc = ("05,00,00,00,000,000,122", "05,00,00,00,000,000,123"), "02", "00", "076"
    elif state == "cranking":  # AGS relay closed, no AC yet
        legs, op, ac, misc = ("05,00,00,00,000,000,122", "05,00,00,00,000,000,123"), "02", "00", "108"
    else:  # running: 22 A from the generator per leg at 122 V, charging 20 A
        legs, op, ac, misc = ("00,20,22,00,000,122,122", "00,20,22,00,000,122,123"), "03", "02", "108"
    return f"<01,6,{legs[0]},{legs[1]},{op},000,{ac},528,{misc},000>"


def packets(timeline: list[tuple[int, int, str]]) -> list[RawDatagram]:
    """timeline: (from_s, to_s, state) with state off/cranking/running; seconds not covered have no data."""
    out = []
    for a, b, state in timeline:
        for s in range(a, b):
            out.append(RawDatagram(T0 + timedelta(seconds=s), "192.168.68.101",
                                   "[0090EA-E0FC3F]" + radian(state) + CC + BM))
    return out


def write(instance, settings, raws):
    async def go():
        w = DbWriter(instance.conninfo(), settings, max_batch=5000)
        for raw in raws:
            w.submit(raw, decode_packet(raw.payload, raw.received_at, raw.source_ip))
        await w.close()

    asyncio.run(go())


@pytest.fixture
def gen_settings(settings):
    settings.generator_auto_start_relay = True
    return settings


RUN = [(0, 60, "off"), (60, 70, "cranking"), (70, 670, "running"), (670, 730, "off"), (850, 900, "off")]
LATER = T0 + timedelta(days=2)


def test_minute_rollups_and_generator_run(instance, gen_settings, conn):
    write(instance, gen_settings, packets(RUN))
    result = rollup_all(conn, gen_settings, now=LATER)
    assert result["generator_runs"] == 1

    m = conn.execute(
        "SELECT samples, operating_mode, ac_mode, gen_power_w, relay_on_s FROM inverter_1min "
        "WHERE minute = %s", (T0 + timedelta(minutes=5),)).fetchone()
    assert m == (60, "Charge", "AC Use", 22 * 122 * 2, 60)
    cc = conn.execute("SELECT count(*), max(charger_mode), max(pv_power_w) FROM charge_controller_1min").fetchone()
    assert cc == (14, "Bulk", 1273)  # minutes 0-12 and 14; the minute inside the gap has no row
    bm = conn.execute("SELECT battery_voltage_v, state_of_charge_pct FROM battery_monitor_1min LIMIT 1").fetchone()
    assert (float(bm[0]), bm[1]) == (53.4, 47)

    run = conn.execute(
        "SELECT started_at, stopped_at, start_kind, run_s, energy_kwh, start_battery_v, start_soc_pct, ongoing "
        "FROM generator_runs").fetchone()
    assert run[0] == T0 + timedelta(seconds=60)  # from the AGS relay closing, not first AC
    assert run[1] == T0 + timedelta(seconds=670)
    assert run[2:4] == ("auto", 610)
    assert float(run[4]) == round(22 * 122 * 2 * 600 / 3.6e6, 2)
    assert (float(run[5]), run[6], run[7]) == (53.4, 47, False)


def test_daily_summary_and_coverage(instance, gen_settings, conn):
    write(instance, gen_settings, packets(RUN))
    rollup_all(conn, gen_settings, now=LATER)
    s = conn.execute(
        "SELECT complete, solar_kwh, generator_run_s, generator_kwh, generator_starts, data_seconds, day_seconds, "
        "coverage_pct, pauses, pause_s, soc_min_pct, load_kwh FROM daily_summary WHERE day = '2026-11-20'").fetchone()
    complete, solar, run_s, gen_kwh, starts, data_s, day_s, cov, pauses, pause_s, soc_min, load = s
    assert complete and float(solar) == 1.1 and (run_s, starts) == (610, 1)
    assert abs(float(gen_kwh) - 22 * 122 * 2 * 600 / 3.6e6) < 0.01
    assert (data_s, day_s) == (780, 86400)  # 0-729 s and 850-899 s
    assert float(cov) == round(100 * 780 / 86400, 2)
    assert (pauses, pause_s) == (1, 121)  # the 2-minute gap after the run
    assert soc_min == 47 and float(load) > 0
    assert conn.execute("SELECT name, energy_kwh FROM v_solar_daily").fetchone()[0] == "Post Panels"


def test_data_gap_inside_a_run_does_not_split_it(instance, gen_settings, conn):
    # Mac asleep for 5 minutes in the middle of a run: no data, but the generator never stopped
    write(instance, gen_settings, packets([(0, 30, "off"), (30, 300, "running"), (600, 900, "running"), (900, 960, "off")]))
    update_generator_runs(conn, gen_settings, LATER)
    runs = conn.execute("SELECT started_at, run_s, start_kind FROM generator_runs").fetchall()
    assert runs == [(T0 + timedelta(seconds=30), 870, "auto")]


def test_off_period_inside_data_splits_runs(instance, gen_settings, conn):
    write(instance, gen_settings, packets([(0, 120, "running"), (120, 200, "off"), (200, 300, "running"), (300, 360, "off")]))
    update_generator_runs(conn, gen_settings, LATER)
    assert [r[0] for r in conn.execute("SELECT run_s FROM generator_runs ORDER BY started_at")] == [120, 100]


def test_ongoing_run_then_finished(instance, gen_settings, conn):
    write(instance, gen_settings, packets([(0, 30, "off"), (30, 200, "running")]))
    update_generator_runs(conn, gen_settings, T0 + timedelta(seconds=205))
    assert conn.execute("SELECT ongoing, stopped_at FROM generator_runs").fetchone() == (True, None)
    write(instance, gen_settings, packets([(200, 260, "running"), (260, 320, "off")]))
    update_generator_runs(conn, gen_settings, T0 + timedelta(seconds=325))
    rows = conn.execute("SELECT ongoing, run_s FROM generator_runs").fetchall()
    assert rows == [(False, 230)]


def test_manual_start_without_relay(instance, settings, conn):
    settings.generator_auto_start_relay = False
    write(instance, settings, packets([(0, 30, "off"), (30, 40, "cranking"), (40, 200, "running"), (200, 260, "off")]))
    update_generator_runs(conn, settings, LATER)
    # the relay isn't the AGS here: the run starts when AC appears, and isn't called an auto start
    assert conn.execute("SELECT started_at, start_kind FROM generator_runs").fetchone() == (T0 + timedelta(seconds=40), "manual")


def test_retention_drops_old_days_after_summarising(instance, settings, conn):
    write(instance, settings, list(read_legacy_log(FIXTURES / "solar_log_2026-08.txt")))
    today = date(2026, 11, 29)
    assert apply_retention(conn, settings, today, dry_run=True)  # Aug 8-9 are past 30 days
    dropped = apply_retention(conn, settings, today)
    assert "raw_packets_p20260808" in dropped and "charge_controller_readings_p20260809" in dropped
    assert conn.execute("SELECT to_regclass('raw_packets_p20260808')").fetchone()[0] is None
    # history survives
    assert conn.execute("SELECT count(*) FROM charge_controller_1min WHERE minute < '2026-08-10'").fetchone()[0] > 0
    days = conn.execute("SELECT day, complete FROM daily_summary WHERE day < '2026-08-10' ORDER BY day").fetchall()
    assert days == [(date(2026, 8, 8), True), (date(2026, 8, 9), True)]
    assert conn.execute("SELECT count(*) FROM solar_daily WHERE day = '2026-08-09'").fetchone()[0] == 1  # one controller then
    # current days are untouched
    assert conn.execute("SELECT to_regclass(%s)", (f"inverter_readings_p{datetime.now():%Y%m%d}",)).fetchone()[0]


def test_one_garbled_battery_voltage_is_ignored(instance, settings, conn):
    raws = packets([(0, 30, "off")])
    bad = raws[10].payload.replace(",534,047,", ",767,047,")  # one packet says 76.7 V
    raws[10] = RawDatagram(raws[10].received_at, raws[10].source_ip, bad)
    write(instance, settings, raws)
    rollup_all(conn, settings, now=LATER)
    lo, hi = conn.execute("SELECT battery_voltage_min_v, battery_voltage_max_v FROM battery_monitor_1min").fetchone()
    assert (float(lo), float(hi)) == (53.4, 53.4)


def test_solar_daily_ignores_counter_before_late_midnight_reset(instance, settings, conn):
    # The controller's kWh counter reset at 00:01 by our clock; the 00:00 minute still held yesterday's 5.0
    write(instance, settings, packets(RUN))  # creates the devices
    from datetime import date

    from solarmon.db.rollup import update_day

    day = date(2026, 11, 22)
    ds = conn.execute("SELECT %s::date::timestamptz", (day,)).fetchone()[0]
    rows = [(-1, 5.0), (0, 5.0), (1, 0.0), (2, 0.0), (600, 1.2), (720, 2.0)]
    for minute, kwh in rows:
        conn.execute(
            """INSERT INTO charge_controller_1min (minute, port, samples, charger_mode, pv_voltage_v, pv_power_w,
                   pv_power_max_w, charge_current_a, charge_power_w, daily_energy_kwh)
               VALUES (%s, 3, 60, 'Silent', 0, 0, 0, 0, 0, %s)""", (ds + timedelta(minutes=minute), kwh))
    update_day(conn, day, ds + timedelta(hours=13))
    assert float(conn.execute("SELECT energy_kwh FROM solar_daily WHERE day = %s AND port = 3", (day,)).fetchone()[0]) == 2.0
