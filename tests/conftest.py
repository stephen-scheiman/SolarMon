"""Shared fixtures: a throwaway PostgreSQL cluster in a temp folder (skipped without the server tools)."""

import shutil
import tempfile
from pathlib import Path

import psycopg
import pytest

from solarmon.config import Settings
from solarmon.db.instance import InstanceError, PgInstance
from solarmon.db.migrate import migrate

TABLES = (
    "raw_packets, inverter_readings, charge_controller_readings, battery_monitor_readings, battery_monitor_daily, "
    "events, inverter_1min, charge_controller_1min, battery_monitor_1min, solar_daily, generator_runs, "
    "daily_summary, inverter_modbus_readings, inverter_modbus_1min, weather_model, weather_station, solar_conditions_daily, array_performance_daily, devices"
)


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


