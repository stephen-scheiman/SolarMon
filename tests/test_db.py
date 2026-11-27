"""Database tests against a throwaway PostgreSQL cluster in a temp folder.

Skipped automatically if the PostgreSQL server tools aren't installed.
"""

import asyncio
import shutil
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import psycopg
import pytest

from solarmon.capture import RawDatagram, read_legacy_log
from solarmon.config import Settings
from solarmon.db.instance import InstanceError, PgInstance
from solarmon.db.migrate import current_version, migrate, sync_device_names
from solarmon.db.writer import DbWriter
from solarmon.decoder import decode_packet
from solarmon.hub import Event, Hub

pytestmark = pytest.mark.db

FIXTURES = Path(__file__).parent / "fixtures"
LIVE = (
    "[0090EA-E0FC3F]<01,6,01,00,00,00,000,000,122,01,00,00,00,000,000,123,02,000,00,528,076,000>"
    "<02,3,00,05,03,100,002,06,03,000,02,534,0005,00><03,3,00,24,19,067,011,05,03,000,02,533,0022,00>"
    "<04,4,0221,0002,0002,77,01494,534,047,000,00,08>"
)
TABLES = "raw_packets, inverter_readings, charge_controller_readings, battery_monitor_readings, battery_monitor_daily, events, devices"


@pytest.fixture(scope="session")
def instance():
    try:
        PgInstance.from_settings(Settings())
    except InstanceError as e:
        pytest.skip(str(e))
    home = Path(tempfile.mkdtemp(prefix="smdb-"))  # short path: Unix socket paths are limited to ~100 chars
    s = Settings(home=home)
    inst = PgInstance.from_settings(s)
    inst.init()
    with psycopg.connect(**inst.conninfo()) as conn:
        migrate(conn)
    yield inst
    inst.stop()
    shutil.rmtree(home, ignore_errors=True)


@pytest.fixture
def settings(instance) -> Settings:
    s = Settings(home=instance.data_dir.parent)
    s.device_names = {2: "Shop Panels", 3: "Post Panels"}
    s.shunt_labels = {"A": "Battery", "B": None, "C": None}
    s.battery_shunt = "A"
    s.battery_capacity_ah = 440
    s.has_temperature_sensor = False
    s.has_grid = False
    return s


@pytest.fixture
def conn(instance, settings):
    with psycopg.connect(**instance.conninfo(), autocommit=True) as c:
        c.execute(f"TRUNCATE {TABLES} CASCADE")
        settings.spool_file.unlink(missing_ok=True)
        settings.spool_file.with_name("rejected.jsonl").unlink(missing_ok=True)
        yield c


def now():
    return datetime.now(timezone.utc)


def write(writer: DbWriter, raws: list[RawDatagram], events=()) -> None:
    async def go():
        for raw in raws:
            writer.submit(raw, decode_packet(raw.payload, raw.received_at, raw.source_ip))
        writer.submit_events(list(events))
        await writer.close()

    asyncio.run(go())


# --------------------------------------------------------------------- schema
def test_migrate_is_idempotent(instance, conn):
    assert migrate(conn) == []
    assert current_version(conn) == 1


def test_reference_labels(conn):
    rows = dict(conn.execute("SELECT code, label FROM code_labels WHERE category = 'cc_charger_mode'").fetchall())
    assert rows[2] == "Bulk" and rows[3] == "Absorb"


def test_partitions_exist_around_today(conn):
    names = {r[0] for r in conn.execute("SELECT relname FROM pg_class WHERE relname LIKE 'inverter_readings_p%'")}
    today = datetime.now().strftime("%Y%m%d")
    assert f"inverter_readings_p{today}" in names


def test_socket_only_and_peer_auth(instance, conn):
    assert conn.execute("SHOW listen_addresses").fetchone()[0] == ""
    hba = conn.execute("SELECT type, auth_method FROM pg_hba_file_rules").fetchall()
    assert ("local", "peer") in hba
    assert all(m == "reject" for t, m in hba if t.startswith("host"))


# --------------------------------------------------------------------- writer
def test_writes_readable_rows(instance, settings, conn):
    t0 = now()
    write(DbWriter(instance.conninfo(), settings), [RawDatagram(t0, "192.168.68.101", LIVE)])

    inv = conn.execute(
        "SELECT operating_mode, ac_mode, active_ac_input, battery_voltage_v, l1_output_v, l2_output_v, "
        "total_load_power_w, errors FROM inverter_readings"
    ).fetchone()
    assert inv[:3] == ("Inverter On", "No AC", "Generator (AC2)")
    assert float(inv[3]) == 52.8 and inv[4:7] == (122, 123, 245) and inv[7] == []

    cc = conn.execute(
        "SELECT d.name, r.charger_mode, r.pv_power_w, r.charge_current_a, r.daily_energy_kwh "
        "FROM charge_controller_readings r JOIN devices d USING (port) ORDER BY port"
    ).fetchall()
    assert [(n, m, w, float(a), float(k)) for n, m, w, a, k in cc] == [
        ("Shop Panels", "Bulk", 300, 5.6, 0.2),
        ("Post Panels", "Bulk", 1273, 24.5, 1.1),
    ]

    bm = conn.execute(
        "SELECT state_of_charge_pct, battery_current_a, battery_power_w, battery_temp_c, extra_metric, extra_value "
        "FROM battery_monitor_readings"
    ).fetchone()
    assert bm[0] == 47 and float(bm[1]) == 22.1 and bm[2] == round(22.1 * 53.4)
    assert bm[3] is None  # no real temperature sensor
    assert bm[4] == "cf_corrected_net_battery_kwh" and float(bm[5]) == -14.94

    daily = conn.execute("SELECT label, value, unit FROM v_battery_today").fetchall()
    assert [(l, float(v), u) for l, v, u in daily] == [("Charge-factor-corrected net battery kWh", -14.94, "kWh")]

    raw = conn.execute("SELECT kind, status, host(source_ip) FROM raw_packets").fetchone()
    assert raw == ("data", "decoded", "192.168.68.101")

    devices = conn.execute("SELECT port, name, model FROM v_devices").fetchall()
    assert devices == [
        (1, "Radian inverter", "Radian inverter"),
        (2, "Shop Panels", "Charge controller"),
        (3, "Post Panels", "Charge controller"),
        (4, "FLEXnet DC battery monitor", "FLEXnet DC battery monitor"),
    ]


def test_replaying_the_same_batch_is_harmless(instance, settings, conn):
    raws = [RawDatagram(now(), "192.168.68.101", LIVE)]
    ev = [Event(now(), 3, "mode_change", "Post Panels (charge controller, port 03): charger mode Bulk → Absorb", "info")]
    write(DbWriter(instance.conninfo(), settings), raws, ev)
    write(DbWriter(instance.conninfo(), settings), raws, ev)
    counts = conn.execute(
        "SELECT (SELECT count(*) FROM raw_packets), (SELECT count(*) FROM charge_controller_readings), "
        "(SELECT count(*) FROM events)"
    ).fetchone()
    assert counts == (1, 2, 1)


def test_mate_log_lines_stored_raw_only(instance, settings, conn):
    write(DbWriter(instance.conninfo(), settings),
          [RawDatagram(now(), "192.168.68.101", "Open(config.xml,w) -> 7074a9d0 [925189187]\r\n")])
    assert conn.execute("SELECT kind, status FROM raw_packets").fetchone() == ("mate_log", "ignored")
    assert conn.execute("SELECT count(*) FROM devices").fetchone()[0] == 0


def test_old_data_creates_its_own_partitions(instance, settings, conn):
    raws = list(read_legacy_log(FIXTURES / "solar_log_2026-08.txt"))
    write(DbWriter(instance.conninfo(), settings), raws)
    assert conn.execute("SELECT count(*) FROM raw_packets").fetchone()[0] == 121
    assert conn.execute("SELECT to_regclass('raw_packets_p20260808') IS NOT NULL").fetchone()[0]
    days = conn.execute("SELECT day FROM v_solar_daily WHERE port = 3 ORDER BY day").fetchall()
    assert [d[0].isoformat() for d in days] == ["2026-08-08", "2026-08-09"]


# ----------------------------------------------------------------------- spool
def test_spools_when_database_unreachable_then_drains(instance, settings, conn):
    bad = {**instance.conninfo(), "host": str(settings.home / "no-such-socket-dir")}
    t0 = now()
    raws = [RawDatagram(t0 + timedelta(seconds=i), "192.168.68.101", LIVE) for i in range(3)]
    ev = [Event(t0, None, "device_offline", "test event", "warning")]

    down = DbWriter(bad, settings)
    write(down, raws, ev)
    assert down.stats.spooled_lines == 4
    assert not down.stats.connected and down.stats.last_error
    assert "unavailable" in down.describe(now())
    assert settings.spool_file.exists()
    assert conn.execute("SELECT count(*) FROM raw_packets").fetchone()[0] == 0

    # Back up: a new writer finds the spool and writes it before anything else
    up = DbWriter(instance.conninfo(), settings)
    assert up.stats.spooled_lines == 4
    write(up, [RawDatagram(t0 + timedelta(seconds=10), "192.168.68.101", LIVE)])
    assert up.stats.spooled_lines == 0 and not settings.spool_file.exists()
    assert conn.execute("SELECT count(*) FROM raw_packets").fetchone()[0] == 4
    assert conn.execute("SELECT description FROM events").fetchone()[0] == "test event"


def test_rejected_batch_is_set_aside(instance, settings, conn):
    # A port number too big for smallint makes PostgreSQL reject the batch (not an outage)
    bad_payload = "[0090EA-E0FC3F]<99999,3,00,05,03,100,002,06,03,000,02,534,0005,00>"
    w = DbWriter(instance.conninfo(), settings)
    write(w, [RawDatagram(now(), "192.168.68.101", bad_payload)])
    assert w.stats.rejected_batches == 1
    assert settings.spool_file.with_name("rejected.jsonl").exists()
    assert not settings.spool_file.exists()
    # and the writer still works afterwards
    write(w, [RawDatagram(now(), "192.168.68.101", LIVE)])
    assert conn.execute("SELECT count(*) FROM raw_packets").fetchone()[0] == 1


# ----------------------------------------------------------------------- names
def test_device_names_follow_config(instance, settings, conn):
    write(DbWriter(instance.conninfo(), settings), [RawDatagram(now(), None, LIVE)])
    sync_device_names(conn, {3: "Post Panels", 4: "Battery bank"})
    rows = dict(conn.execute("SELECT port, name FROM devices").fetchall())
    assert rows == {1: None, 2: None, 3: "Post Panels", 4: "Battery bank"}


def test_hub_skips_detected_events_for_known_devices():
    hub = Hub(known_devices={1: 6, 2: 3, 3: 3})
    ev = hub.ingest(decode_packet(LIVE, now()))
    assert [(e.kind, e.port) for e in ev] == [("device_detected", 4)]


def test_seed_hub_restores_events_daily_values_and_devices(instance, settings, conn):
    from solarmon.db.seed import seed_hub

    t0 = now()
    ev = [Event(t0, 3, "mode_change", "Post Panels (charge controller, port 03): charger mode Bulk → Absorb", "info")]
    write(DbWriter(instance.conninfo(), settings), [RawDatagram(t0, None, LIVE)], ev)

    hub = Hub(names=settings.device_names)
    counts = seed_hub(hub, instance.conninfo())
    assert counts == {"devices": 4, "events": 1, "battery_values": 1}
    assert [e.description for e in hub.events] == [ev[0].description]
    assert hub.fndc_values[4]["cf_corrected_net_battery_kwh"].value == -14.94
    # devices already in the database aren't reported as newly detected
    assert [e.kind for e in hub.ingest(decode_packet(LIVE, now()))] == []
