"""Milestone 5: launchd plists, service-mode logging, nightly backups and the System screen."""

import logging
import os
import plistlib
from datetime import datetime, time, timedelta, timezone
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from solarmon import service as S
from solarmon.config import Settings, apply_config
from solarmon.db.backup import BackupJob, due, list_backups, prune
from solarmon.db.instance import PgInstance
from solarmon.decoder import decode_packet
from solarmon.display import Renderer
from solarmon.hub import Event, Hub
from solarmon.web.app import create_app
from solarmon.web.view import LiveState

LIVE = (
    "[0090EA-E0FC3F]<01,6,01,00,00,00,000,000,122,01,00,00,00,000,000,123,02,000,00,528,076,000>"
    "<03,3,00,24,19,067,011,05,03,000,02,533,0022,00><04,4,0221,0002,0002,08,00039,534,047,000,00,08>"
)


# ------------------------------------------------------------------ launchd
def test_solarmon_plist(tmp_path):
    s = Settings(home=tmp_path)
    p = S.solarmon_plist(s, python="/venv/bin/python")
    assert p["Label"] == "local.solarmon"
    assert p["ProgramArguments"] == ["/venv/bin/python", "-m", "solarmon", "run", "--service"]
    assert p["RunAtLoad"] and p["KeepAlive"] and p["ProcessType"] == "Interactive"
    assert p["EnvironmentVariables"]["LC_ALL"] == "en_US.UTF-8"  # postgres tools need a locale
    assert p["StandardErrorPath"].startswith(str(tmp_path / "logs"))
    plistlib.loads(plistlib.dumps(p))  # valid plist


def test_postgres_plist(tmp_path):
    try:
        inst = PgInstance.from_settings(Settings(home=tmp_path))
    except Exception as e:  # no PostgreSQL tools
        pytest.skip(str(e))
    p = S.postgres_plist(Settings(home=tmp_path), inst)
    assert p["Label"] == "local.solarmon.postgres"
    assert p["ProgramArguments"][0].endswith("/postgres") and p["ProgramArguments"][1:] == ["-D", str(inst.data_dir)]
    assert p["KeepAlive"] and p["StandardErrorPath"] == str(tmp_path / "logs" / "postgres.log")


def test_under_launchd(monkeypatch):
    monkeypatch.setenv("XPC_SERVICE_NAME", "local.solarmon")
    assert S.under_launchd()
    monkeypatch.setenv("XPC_SERVICE_NAME", "com.apple.Terminal")
    assert not S.under_launchd()


# -------------------------------------------------------------- log output
def test_log_format_writes_events_only(caplog):
    r = Renderer("log", settings=Settings())
    hub = Hub()
    with caplog.at_level(logging.INFO, logger="solarmon.events"):
        r.on_packet(decode_packet(LIVE, datetime.now(timezone.utc)), [])
        r.on_events([Event(datetime.now(timezone.utc), None, "stream_paused", "Data stream paused for 20 s", "warning")])
    assert [(rec.levelname, rec.message) for rec in caplog.records] == [("WARNING", "Data stream paused for 20 s")]
    r.refresh(hub, datetime.now(timezone.utc))  # no terminal output in log mode


# ----------------------------------------------------------------- backups
def test_backup_due():
    at = time(3, 30)
    day = datetime(2026, 11, 30, tzinfo=timezone.utc).astimezone().replace(hour=3, minute=0)
    assert not due(day, at, None)  # before 03:30
    assert due(day.replace(hour=4), at, None)  # first ever
    assert not due(day.replace(hour=4), at, day.replace(hour=3, minute=45))  # already done today
    assert due(day.replace(hour=4), at, day - timedelta(days=1))  # yesterday's was the last


def test_prune_keeps_newest(tmp_path):
    for i in range(5):
        p = tmp_path / f"solarmon-2026112{i}-033000.dump"
        p.write_text("x")
        os.utime(p, (1_000_000 + i, 1_000_000 + i))
    (tmp_path / "other.dump").write_text("not ours")
    gone = prune(tmp_path, keep=2)
    assert sorted(p.name for p in gone) == [f"solarmon-2026112{i}-033000.dump" for i in range(3)]
    assert [b.path.name for b in list_backups(tmp_path)] == ["solarmon-20261123-033000.dump", "solarmon-20261124-033000.dump"]
    assert (tmp_path / "other.dump").exists()


@pytest.mark.db
def test_backup_job_writes_and_prunes(instance, settings, conn):
    settings.backup_keep = 1
    job = BackupJob(settings, instance)
    first = job.run_once()
    assert first.path.exists() and first.size > 0
    os.utime(first.path, (first.path.stat().st_atime - 86400,) * 2)
    second = job.run_once()
    assert second.path != first.path and not first.path.exists() and job.stats.count == 1
    assert job.describe().startswith("Last backup")


def test_backup_config():
    s = apply_config(Settings(), {"backup": {"time": "02:15", "keep": 7}})
    assert (s.backup_time, s.backup_keep) == (time(2, 15), 7)


# ------------------------------------------------------------ system screen
@pytest.mark.db
def test_system_api(instance, settings, conn):
    hub = Hub(names={3: "Post Panels"})
    hub.ingest(decode_packet(LIVE, datetime.now(timezone.utc), "192.168.68.101"))
    job = BackupJob(settings, instance)
    pipe = SimpleNamespace(rollup=None, backup=job, awake=None, started_at=datetime.now(timezone.utc) - timedelta(hours=2))
    live = LiveState(hub=hub, settings=settings, pipeline=pipe)
    d = TestClient(create_app(live, db=instance.conninfo())).get("/api/system").json()
    assert d["stream"]["source_ip"] == "192.168.68.101" and d["stream"]["data_packets"] == 1
    assert [(x["port"], x["name"], x["online"]) for x in d["devices"]] == [(1, None, True), (3, "Post Panels", True), (4, None, True)]
    assert "service" not in d  # the Background service card was dropped (2026-12-12)
    assert d["machine"]["name"] and d["machine"]["system"]  # the server's name, for Storage and Backups
    assert d["database"]["reachable"] and d["database"]["schema_version"] == 6
    assert d["backups"]["keep"] == settings.backup_keep and d["modbus"] is None and d["weather"] is None
    assert d["storage"]["disk_free_bytes"] > 0


def test_pipeline_without_web_or_modbus_handles_packets():
    # regression: status_prefix used to be set in handle_modbus, so a pipeline that never
    # saw a Modbus reading or a dashboard crashed on its first packet
    from solarmon.__main__ import _make_pipeline
    from solarmon.capture import RawDatagram

    pipe = _make_pipeline(Settings(), "log", record=False)
    pipe.handle(RawDatagram(datetime.now(timezone.utc), "192.168.68.101", LIVE))
    assert pipe.hub.data_packets == 1


@pytest.mark.db
def test_system_api_fed_by_a_collector(instance, settings, conn):
    """With the stream and Modbus arriving through a collector, the page shows them on its card."""
    import dataclasses

    from solarmon.ingest import Ingestor
    from solarmon.modbus import RadianModbusReading

    settings.udp_enabled = False
    hub = Hub()
    ing = Ingestor({"pi": "t"}, SimpleNamespace(handle=lambda raw: hub.ingest(decode_packet(raw.payload, raw.received_at, raw.source_ip)),
                                                 handle_modbus=lambda r: None, add_events=lambda ev: None))
    now = datetime.now(timezone.utc)
    fields = {f.name: None for f in dataclasses.fields(RadianModbusReading)}
    reading = {**fields, "ts": now.isoformat(), "port": 1, "ac_input_hz": 60.0}
    ing.accept("pi", [{"k": "raw", "t": now.timestamp(), "ip": "192.168.68.101", "p": LIVE}, {"k": "modbus", **reading}], now)
    pipe = SimpleNamespace(rollup=None, backup=None, awake=None, started_at=now, ingestor=ing)
    live = LiveState(hub=hub, settings=settings, pipeline=pipe, modbus=ing.modbus)
    d = TestClient(create_app(live, db=instance.conninfo())).get("/api/system").json()
    assert d["via_collector"] is True
    assert [(c["name"], c["online"], c["items"]) for c in d["collectors"]] == [("pi", True, 2)]
    assert d["stream"]["data_packets"] == 1
    m = d["modbus"]
    assert m["ok"] and m["readings"] == 1 and m["last_at"] and m["host"] is None and m["interval_s"] is None


def test_unit_files_are_written_whole(tmp_path):
    # Written via a synced temp file and a rename, so a power cut can't leave an empty
    # (systemd: "masked") unit; nothing is left behind and plists still round-trip.
    import plistlib

    from solarmon.service import _write

    unit = tmp_path / "units" / "solarmon.service"
    _write(unit, "[Unit]\nDescription=old\n")
    _write(unit, "[Unit]\nDescription=new\n")
    assert unit.read_text() == "[Unit]\nDescription=new\n"
    plist = tmp_path / "agent.plist"
    _write(plist, {"Label": "x"})
    assert plistlib.loads(plist.read_bytes()) == {"Label": "x"}
    assert sorted(p.name for p in tmp_path.rglob("*") if p.is_file()) == ["agent.plist", "solarmon.service"]


def test_system_paths_use_tilde_for_home():
    from pathlib import Path

    from solarmon.web.system import _short

    assert _short(Path.home() / ".local/share/solarmon") == "~/.local/share/solarmon"
    assert _short(Path.home()) == "~"
    assert _short("/opt/solarmon") == "/opt/solarmon"
    assert _short(str(Path.home()) + "x/data") == str(Path.home()) + "x/data"  # a look-alike, not inside home
