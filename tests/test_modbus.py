"""Modbus (SunSpec) polling: parsing, a fake MATE3s, storage, rollup and the live view."""

import asyncio
import socket
import struct
from datetime import datetime, timedelta, timezone

import pytest

from solarmon.decoder import decode_packet
from solarmon.hub import Hub
from solarmon.modbus import ModbusClient, ModbusPoller, RadianModbusReading, parse_radian_realtime
from solarmon.web.trends import Trends
from solarmon.web.view import LiveState, build_view

# Model 64115 data registers read from the MATE3s on 2026-11-29 (generator off), with
# AC input frequency/voltage patched to a running generator: 600 → 60.0 Hz, 122 V.
REAL = [1, -1, 0, 0, -1, 1, 0, 0, 0, 0, 0, 122, 1, 0, 0, 0, 0, 0, 122, 2, 0, 0, 548, 548, 0, 0,
        53, 29, 34, 43, 27, 29, -32768, 1, 0, 0, 0, 0, 273, 42]
RUNNING = REAL[:34] + [600, 122] + REAL[36:]
T0 = datetime(2026, 11, 29, 19, 0, tzinfo=timezone.utc)


def test_parse_radian_block():
    r = parse_radian_realtime(RUNNING, T0)
    assert (r.port, r.ac_input_hz, r.ac_input_v, r.temp_comp_target_v) == (1, 60.0, 122, 54.8)
    assert (r.l_transformer_c, r.l_capacitor_c, r.l_fet_c) == (53, 29, 34)
    assert (r.r_transformer_c, r.r_capacitor_c, r.r_fet_c) == (43, 27, 29)
    assert r.hottest_c == 53 and r.max_ac_input_v == 273
    assert parse_radian_realtime(REAL, T0).ac_input_hz == 0.0
    assert RadianModbusReading.from_dict(r.to_dict()) == r


# ----------------------------------------------------------- fake MATE3s
def sunspec_map(radian_regs):
    """SunS marker at 40000, a common block, the Radian block, end marker."""
    regs = {}
    data = [0x5375, 0x6E53, 1, 4, 1, 2, 3, 4, 64115, len(radian_regs)] + radian_regs + [0xFFFF, 0]
    for i, v in enumerate(data):
        regs[40000 + i] = v & 0xFFFF
    return regs


class FakeMate:
    def __init__(self, regs):
        self.regs, self.functions = regs, []

    async def handle(self, reader, writer):
        try:
            while True:
                head = await reader.readexactly(7)
                tid, _, length, unit = struct.unpack(">HHHB", head)
                pdu = await reader.readexactly(length - 1)
                fn = pdu[0]
                self.functions.append(fn)
                if fn != 3:
                    resp = bytes([fn | 0x80, 1])
                else:
                    addr, count = struct.unpack(">HH", pdu[1:5])
                    vals = [self.regs.get(a, 0) for a in range(addr, addr + count)]
                    resp = bytes([3, 2 * count]) + struct.pack(f">{count}H", *vals)
                writer.write(struct.pack(">HHHB", tid, 0, len(resp) + 1, unit) + resp)
                await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError):
            writer.close()


async def with_fake(regs, fn):
    mate = FakeMate(regs)
    server = await asyncio.start_server(mate.handle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    try:
        return await fn(port), mate
    finally:
        server.close()
        await server.wait_closed()


def test_client_finds_radian_block_and_only_reads():
    async def go(port):
        c = ModbusClient("127.0.0.1", port)
        await c.connect()
        models = await c.find_models()
        regs = await c.read(models[64115][0], 40)
        await c.close()
        return models, regs

    (models, regs), mate = asyncio.run(with_fake(sunspec_map(RUNNING), go))
    assert models == {1: [40004], 64115: [40010]}
    assert regs == RUNNING
    assert set(mate.functions) == {3}  # read holding registers, nothing else


def test_poller_delivers_readings():
    got = []

    async def go(port):
        p = ModbusPoller(lambda: "127.0.0.1", got.append, port=port, interval_s=0.01)
        task = asyncio.create_task(p.run())
        for _ in range(200):
            if len(got) >= 3:
                break
            await asyncio.sleep(0.01)
        task.cancel()
        return p

    p, _ = asyncio.run(with_fake(sunspec_map(RUNNING), go))
    assert len(got) >= 3 and got[0].ac_input_hz == 60.0
    assert p.stats.connected and p.fresh(datetime.now(timezone.utc)) is not None
    assert p.describe(datetime.now(timezone.utc)).startswith("Modbus: ok")


def test_poller_reports_unreachable_host():
    async def go():
        p = ModbusPoller(lambda: "127.0.0.1", lambda r: None, port=1, interval_s=0.01)
        task = asyncio.create_task(p.run())
        await asyncio.sleep(0.2)
        task.cancel()
        return p

    p = asyncio.run(go())
    assert not p.stats.connected and p.stats.last_error and "Modbus:" in p.describe(datetime.now(timezone.utc))



class DroppingMate(FakeMate):
    """Serves `serve` requests on the first connection, then hangs up; records each
    connection's port on the client side."""

    def __init__(self, regs, serve=8):
        super().__init__(regs)
        self.serve, self.peer_ports = serve, []

    async def handle(self, reader, writer):
        self.peer_ports.append(writer.get_extra_info("peername")[1])
        if len(self.peer_ports) > 1:
            return await super().handle(reader, writer)
        for _ in range(self.serve):
            head = await reader.readexactly(7)
            tid, _, length, unit = struct.unpack(">HHHB", head)
            addr, count = struct.unpack(">HH", (await reader.readexactly(length - 1))[1:5])
            vals = [self.regs.get(a, 0) for a in range(addr, addr + count)]
            resp = bytes([3, 2 * count]) + struct.pack(f">{count}H", *vals)
            writer.write(struct.pack(">HHHB", tid, 0, len(resp) + 1, unit) + resp)
            await writer.drain()
        writer.close()


async def run_poller(p, until, limit=300):
    task = asyncio.create_task(p.run())
    for _ in range(limit):
        if until():
            break
        await asyncio.sleep(0.01)
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass


def test_poller_reconnects_from_the_same_local_port():
    """After a dropped connection the poller comes back from the port it had, which is what
    makes a MATE3s holding a dead connection let go of it."""
    mate = DroppingMate(sunspec_map(RUNNING))
    got = []

    async def go():
        server = await asyncio.start_server(mate.handle, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        p = ModbusPoller(lambda: "127.0.0.1", got.append, port=port, interval_s=0.01,
                         timeout=1.0, retry_s=0.01)
        try:
            await run_poller(p, lambda: len(mate.peer_ports) >= 2 and len(got) >= 5)
        finally:
            server.close()
            await server.wait_closed()
        return p

    p = asyncio.run(go())
    assert len(mate.peer_ports) >= 2 and len(got) >= 5
    assert mate.peer_ports[1] == mate.peer_ports[0] == p.local_port
    assert set(mate.functions) == {3}


def test_poller_uses_a_new_port_when_its_old_one_is_taken():
    got = []

    async def go(port):
        blocker = socket.socket()
        blocker.bind(("0.0.0.0", 0))
        blocker.listen()
        taken = blocker.getsockname()[1]
        p = ModbusPoller(lambda: "127.0.0.1", got.append, port=port, interval_s=0.01, retry_s=0.01)
        p.local_port = taken
        try:
            await run_poller(p, lambda: len(got) >= 2)
        finally:
            blocker.close()
        return p, taken

    (p, taken), _ = asyncio.run(with_fake(sunspec_map(RUNNING), go))
    assert len(got) >= 2 and p.local_port not in (0, taken)


# -------------------------------------------------------------- live view
GEN = (
    "[0090EA-E0FC3F]<01,6,00,21,22,00,000,122,122,00,21,22,00,000,124,124,03,000,02,548,108,000>"
    "<04,4,0990,0000,0001,02,00005,550,080,000,00,08>"
)


class StubPoller:
    def __init__(self, reading):
        self.reading = reading

    def fresh(self, now):
        return self.reading

    def describe(self, now):
        return "Modbus: ok"


def test_view_shows_frequency_and_temperatures(settings):
    hub = Hub(names=settings.device_names)
    hub.ingest(decode_packet(GEN, T0))
    live = LiveState(hub=hub, settings=settings, trends=Trends(), modbus=StubPoller(parse_radian_realtime(RUNNING, T0)))
    v = build_view(live, T0)
    assert v["generator"]["frequency_hz"] == 60.0
    assert v["inverter"]["temps"]["left"]["transformer_c"] == 53 and v["inverter"]["temps"]["hottest_c"] == 53
    assert v["status"]["modbus"] == {"ok": True, "text": "Modbus: ok"}
    # no frequency shown when the generator is off, even if a stale value were present
    off = LiveState(hub=Hub(), settings=settings, modbus=StubPoller(parse_radian_realtime(REAL, T0)))
    off.hub.ingest(decode_packet(GEN.replace(",02,548,108,", ",00,548,076,").replace(",122,122,", ",000,122,").replace(",124,124,", ",000,124,"), T0))
    assert build_view(off, T0)["generator"]["frequency_hz"] is None


# ------------------------------------------------------- storage + rollup
@pytest.mark.db
def test_modbus_rows_stored_spooled_and_rolled_up(instance, settings, conn):
    from solarmon.db.rollup import rollup_minutes
    from solarmon.db.writer import DbWriter

    readings = [parse_radian_realtime(RUNNING if i >= 6 else REAL, T0 + timedelta(seconds=5 * i)) for i in range(12)]

    async def go(conninfo, rs):
        w = DbWriter(conninfo, settings)
        for r in rs:
            w.submit_modbus(r)
        await w.close()
        return w

    down = asyncio.run(go({**instance.conninfo(), "host": str(settings.home / "nowhere")}, readings[:6]))
    assert down.stats.spooled_lines == 6
    asyncio.run(go(instance.conninfo(), readings[6:]))  # drains the spool first
    assert conn.execute("SELECT count(*) FROM inverter_modbus_readings").fetchone()[0] == 12
    rollup_minutes(conn, T0, T0 + timedelta(minutes=1))
    row = conn.execute("SELECT samples, ac_input_hz, ac_input_v, l_transformer_max_c FROM inverter_modbus_1min").fetchone()
    assert (row[0], float(row[1]), row[2], row[3]) == (12, 60.0, 122, 53)  # Hz/V averaged only while AC present


def test_brief_modbus_outage_stays_out_of_the_log(caplog):
    """A drop that clears within quiet_s logs nothing at INFO or above; a longer one logs one
    warning, plus one when it recovers."""
    import logging
    p = ModbusPoller(lambda: "127.0.0.1", lambda r: None, quiet_s=30)
    caplog.set_level(logging.INFO, logger="solarmon.modbus")
    t0 = datetime.now(timezone.utc)
    p.stats.last_error = "TimeoutError"
    p._failed()
    p._failed()
    p._recovered()
    assert caplog.records == []
    p._failed()
    p._down_since = t0 - timedelta(seconds=40)
    p._failed()
    p._failed()
    p._recovered()
    assert [r.levelname for r in caplog.records] == ["WARNING", "WARNING"]
    assert "no readings for 40 s" in caplog.records[0].getMessage()
    assert "reconnected after 40 s" in caplog.records[1].getMessage()


def test_brief_modbus_outage_keeps_the_last_reading_live():
    p = ModbusPoller(lambda: "127.0.0.1", lambda r: None, interval_s=5, quiet_s=30)
    p.latest = parse_radian_realtime(RUNNING, T0)
    assert p.fresh(T0 + timedelta(seconds=20)) is not None
    assert p.fresh(T0 + timedelta(seconds=31)) is None
