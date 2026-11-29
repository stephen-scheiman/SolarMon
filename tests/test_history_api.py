"""History, energy and events endpoints against the throwaway database."""

from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from solarmon.db.rollup import rollup_all
from solarmon.hub import Event, Hub
from solarmon.web.app import create_app
from solarmon.web.history import pick_step
from solarmon.web.view import LiveState
from test_rollup import LATER, RUN, T0, packets, write

pytestmark = pytest.mark.db


@pytest.fixture
def client(instance, settings, conn):
    settings.generator_auto_start_relay = True
    write(instance, settings, packets(RUN))
    rollup_all(conn, settings, now=LATER)
    live = LiveState(hub=Hub(), settings=settings)
    return TestClient(create_app(live, db=instance.conninfo()))


def test_pick_step():
    assert pick_step(3600) == 5 and pick_step(86400) == 120 and pick_step(7 * 86400) == 900


def test_history_short_range_uses_1s_detail(client):
    r = client.get("/api/history", params={"from": T0.isoformat(), "to": (T0 + timedelta(minutes=20)).isoformat()})
    d = r.json()
    assert r.status_code == 200 and d["source"] == "1s" and d["step_s"] == 5
    assert len(d["t"]) == 240
    s = d["series"]
    assert s["soc"][0] == 47 and s["gen_w"][0] == 0 and s["gen_w"][30] == 22 * 122 * 2
    assert s["pv_w"]["3"][0] == 1273 and d["controllers"] == [{"port": 3, "name": "Post Panels"}]
    # the 2-minute gap after the run comes back as nulls and a gap band
    assert s["soc"][150] is None and any(a <= (T0 + timedelta(seconds=760)).timestamp() < b for a, b in d["bands"]["gaps"])
    assert d["bands"]["generator"][0][2] == "auto"
    assert d["bands"]["inverter"][0][2] == "Inverter On" and d["bands"]["charger"]["3"][0][2] == "Bulk"


def test_history_long_range_uses_minutes(client):
    r = client.get("/api/history", params={"from": (T0 - timedelta(hours=12)).isoformat(),
                                           "to": (T0 + timedelta(hours=12)).isoformat()})
    d = r.json()
    assert d["source"] == "1min" and d["step_s"] == 120
    assert max(v for v in d["series"]["gen_w"] if v is not None) > 4000


def test_history_rejects_bad_ranges(client):
    assert client.get("/api/history?range=2w").status_code == 400
    assert client.get("/api/history", params={"from": "yesterday"}).status_code == 400


def test_energy(client):
    d = client.get("/api/energy?days=400").json()
    day = next(x for x in d["days"] if x["day"] == "2026-11-20")
    assert day["generator_starts"] == 1 and day["controllers"] == {"3": 1.1}
    assert d["runs"][0]["kind"] == "auto" and d["runs"][0]["start_soc"] == 47


def test_events_filters_and_durations(client, instance, settings, conn):
    import asyncio

    from solarmon.db.writer import DbWriter

    ev = [
        Event(T0, 3, "mode_change", "Post Panels: charger mode Bulk → Absorb", "info"),
        Event(T0 + timedelta(minutes=30), 3, "mode_change", "Post Panels: charger mode Absorb → Float", "info"),
        Event(T0 + timedelta(minutes=5), None, "stream_paused", "Data stream paused for 20 s", "warning"),
    ]

    async def go():
        w = DbWriter(instance.conninfo(), settings)
        w.submit_events(ev)
        await w.close()

    asyncio.run(go())
    d = client.get("/api/events?group=modes").json()
    assert [e["description"] for e in d["events"]] == [ev[1].description, ev[0].description]
    assert d["events"][1]["duration_s"] == 1800  # Absorb lasted 30 minutes
    assert [e["kind"] for e in client.get("/api/events?severity=warning").json()["events"]] == ["stream_paused"]
    assert client.get("/api/events?q=Float").json()["events"][0]["description"].endswith("Float")
    page = client.get("/api/events?limit=1").json()
    assert page["more"] and client.get(f"/api/events?limit=5&before_id={page['events'][0]['id']}").json()["events"]


def test_no_database_gives_503(settings):
    c = TestClient(create_app(LiveState(hub=Hub(), settings=settings)))
    assert c.get("/api/history").status_code == 503
