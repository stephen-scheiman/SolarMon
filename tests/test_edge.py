"""Milestone 6: collector (edge) → server ingest, end to end against the throwaway database."""

import asyncio
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from solarmon.__main__ import _make_pipeline
from solarmon.capture import RawDatagram
from solarmon.db.writer import DbWriter
from solarmon.edge import EdgeQueue, Forwarder, modbus_item, raw_item
from solarmon.ingest import Ingestor
from solarmon.modbus import parse_radian_realtime
from solarmon.web.app import create_app
from solarmon.web.view import LiveState
from test_modbus import RUNNING

pytestmark = pytest.mark.db

T0 = datetime(2026, 11, 20, 16, 0, tzinfo=timezone.utc)
LIVE = (
    "[0090EA-E0FC3F]<01,6,01,00,00,00,000,000,122,01,00,00,00,000,000,123,02,000,00,528,076,000>"
    "<03,3,00,24,19,067,011,05,03,000,02,533,0022,00><04,4,0221,0002,0002,08,00039,534,047,000,00,08>"
)
TOKEN = "test-token-123"


def raws(seconds):
    return [RawDatagram(T0 + timedelta(seconds=s), "192.168.68.101", LIVE) for s in seconds]


@pytest.fixture
def server(instance, settings, conn):
    """A collector-fed server: pipeline + database writer + ingestor + web app."""
    settings.udp_enabled = False
    pipe = _make_pipeline(settings, "log", record=False)
    pipe.writer = DbWriter(instance.conninfo(), settings)
    pipe.ingestor = Ingestor({"pi": TOKEN}, pipe)
    pipe.hub.wall_clock_events = False
    pipe.modbus = pipe.ingestor.modbus
    live = LiveState(hub=pipe.hub, settings=settings, writer=pipe.writer, modbus=pipe.modbus, pipeline=pipe)
    pipe.live = live
    app = create_app(live, db=instance.conninfo())
    return pipe, app


def client_for(app):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://server")


def test_queue_survives_reopen(tmp_path):
    q = EdgeQueue(tmp_path / "q.db")
    for r in raws(range(3)):
        q.put(raw_item(r))
    first = q.peek(2)
    q.ack(first[-1][0])
    q.close()
    q2 = EdgeQueue(tmp_path / "q.db")  # e.g. after a power cut
    assert q2.depth() == 1 and q2.peek(5)[0][1]["t"] == (T0 + timedelta(seconds=2)).timestamp()


def test_forward_to_database(server, tmp_path, conn):
    pipe, app = server
    q = EdgeQueue(tmp_path / "q.db")
    for r in raws(range(10)):
        q.put(raw_item(r))
    q.put(modbus_item(parse_radian_realtime(RUNNING, T0 + timedelta(seconds=5))))

    async def go():
        async with client_for(app) as c:
            f = Forwarder(q, "http://server", TOKEN, "pi", max_batch=4, client=c)
            while await f.send_once():
                pass
        await pipe.writer.close()
        return f

    f = asyncio.run(go())
    assert q.depth() == 0 and f.stats.sent == 11 and f.stats.batches == 3
    assert conn.execute("SELECT count(*), min(received_at), max(received_at) FROM raw_packets").fetchone() == (
        10, T0, T0 + timedelta(seconds=9))  # stamped with the collector's receive time
    assert conn.execute("SELECT count(*) FROM charge_controller_readings").fetchone()[0] == 10
    assert conn.execute("SELECT ac_input_hz FROM inverter_modbus_readings").fetchone()[0] == 60
    assert pipe.hub.source_ip == "192.168.68.101" and pipe.ingestor.collectors["pi"].items == 11


def test_resent_batch_is_skipped(server, tmp_path, conn):
    pipe, app = server
    batch = {"collector": "pi", "items": [raw_item(r) for r in raws(range(5))]}

    async def go():
        async with client_for(app) as c:
            h = {"Authorization": f"Bearer {TOKEN}"}
            a = (await c.post("/api/ingest", json=batch, headers=h)).json()
            b = (await c.post("/api/ingest", json=batch, headers=h)).json()  # reply was lost; sent again
        await pipe.writer.close()
        return a, b

    a, b = asyncio.run(go())
    assert (a["accepted"], a["skipped"]) == (5, 0) and (b["accepted"], b["skipped"]) == (0, 5)
    assert conn.execute("SELECT count(*) FROM raw_packets").fetchone()[0] == 5


def test_outage_keeps_everything_then_catches_up(server, tmp_path, conn):
    pipe, app = server
    q = EdgeQueue(tmp_path / "q.db")
    for r in raws(range(20)):
        q.put(raw_item(r))
    real = httpx.ASGITransport(app=app)
    down = {"on": True}

    class Flaky(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request):
            if down["on"]:
                raise httpx.ConnectError("internet is down")
            return await real.handle_async_request(request)

    async def go():
        async with httpx.AsyncClient(transport=Flaky(), base_url="http://server") as c:
            f = Forwarder(q, "http://server", TOKEN, "pi", max_batch=8, client=c)
            with pytest.raises(httpx.ConnectError):
                await f.send_once()
            assert q.depth() == 20  # nothing lost while the server is unreachable
            down["on"] = False
            while await f.send_once():
                pass
        await pipe.writer.close()
        return f

    f = asyncio.run(go())
    assert q.depth() == 0 and f.stats.sent == 20
    assert conn.execute("SELECT count(*) FROM raw_packets").fetchone()[0] == 20


def test_wrong_token_is_rejected_and_nothing_is_lost(server, tmp_path):
    _, app = server
    q = EdgeQueue(tmp_path / "q.db")
    q.put(raw_item(raws([0])[0]))

    async def go():
        async with client_for(app) as c:
            f = Forwarder(q, "http://server", "wrong", "pi", client=c)
            with pytest.raises(httpx.HTTPStatusError) as e:
                await f.send_once()
            return e.value.response.status_code

    assert asyncio.run(go()) == 401 and q.depth() == 1


def test_collector_offline_and_back(server):
    pipe, _ = server
    ing = pipe.ingestor
    now = datetime.now(timezone.utc)
    ing.accept("pi", [raw_item(raws([0])[0])], now=now)
    assert ing.check(now + timedelta(seconds=30)) == []
    ev = ing.check(now + timedelta(seconds=61))
    assert [e.kind for e in ev] == ["collector_offline"]
    assert ing.check(now + timedelta(seconds=120)) == []  # only once
    ing.accept("pi", [raw_item(r) for r in raws(range(1, 100))], now=now + timedelta(minutes=10))
    back = [e for e in pipe.hub.events if e.kind == "collector_online"]
    assert len(back) == 1 and "reconnected after" in back[0].description


def test_bad_batches_and_no_ingest(server, settings):
    _, app = server

    async def go():
        async with client_for(app) as c:
            h = {"Authorization": f"Bearer {TOKEN}"}
            return (await c.post("/api/ingest", json={"items": [{"k": "nonsense"}]}, headers=h)).status_code

    assert asyncio.run(go()) == 400
    from fastapi.testclient import TestClient

    from solarmon.hub import Hub

    plain = create_app(LiveState(hub=Hub(), settings=settings))
    assert TestClient(plain).post("/api/ingest", json={}).status_code == 404


# ------------------------------------------------------------ packaging
def test_systemd_units(tmp_path):
    from solarmon import service as S
    from solarmon.config import Settings
    from solarmon.db.instance import PgInstance

    s = Settings(home=tmp_path / "solar mon")
    edge = S.solarmon_unit(s, python="/home/pi/.venvs/solarmon/bin/python", role="edge")
    assert "ExecStart=/home/pi/.venvs/solarmon/bin/python -m solarmon edge --service" in edge
    assert "Restart=always" in edge and "WantedBy=default.target" in edge and "solarmon-postgres" not in edge
    server = S.solarmon_unit(s, python="/usr/bin/python3")
    assert "-m solarmon run --service" in server and "After=solarmon-postgres.service" in server
    assert f'WorkingDirectory="{s.home}"' in server  # quoted: the path has a space
    assert "Environment=LC_ALL=C.UTF-8" in server
    try:
        inst = PgInstance.from_settings(s)
    except Exception as e:
        pytest.skip(str(e))
    pg = S.postgres_unit(s, inst)
    assert "KillSignal=SIGINT" in pg and f'-D "{inst.data_dir}"' in pg and "ExecStartPre=/bin/mkdir -p" in pg
    assert S.labels_for("edge") == [S.EDGE_LABEL] and S.labels_for("server") == [S.PG_LABEL, S.LABEL]
    with pytest.raises(S.ServiceError):
        S.labels_for("cloud")


def test_edge_and_ingest_config():
    from solarmon.config import Settings, apply_config

    s = apply_config(Settings(), {
        "udp": {"enabled": False},
        "ingest": {"tokens": {"pi": "abc"}},
        "edge": {"server_url": "http://solarmon-cloud:8080/", "token": "abc", "name": "shop-pi", "batch_interval_s": 1},
    })
    assert s.udp_enabled is False and s.ingest_tokens == {"pi": "abc"}
    assert (s.edge_server_url, s.edge_token, s.edge_name, s.edge_batch_interval_s) == (
        "http://solarmon-cloud:8080", "abc", "shop-pi", 1.0)
