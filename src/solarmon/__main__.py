"""solarmon command line.

  solarmon run [--no-db] [--no-web] [--format panel|lines|json] [--no-record]
  solarmon db init|start|stop|status|migrate|psql|backup
  solarmon replay FILE [--speed N] [--udp HOST:PORT]
  solarmon decode FILE
  solarmon import-log LEGACY_LOG.txt OUT.jsonl
  solarmon info
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import errno
import json
import os
import socket
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import __version__
from .capture import RawDatagram, RawRecorder, read_any, start_receiver
from .config import Settings, load_settings
from .decoder import decode_packet
from .display import Renderer
from .db.instance import PgInstance
from .hub import Hub


class Pipeline:
    def __init__(self, hub: Hub, renderer: Renderer, recorder: RawRecorder | None, writer=None):
        self.hub, self.renderer, self.recorder, self.writer = hub, renderer, recorder, writer
        self.live = None  # web.view.LiveState when the dashboard is on
        self.rollup = None  # db.rollup.RollupJob when the database is on
        self.modbus = None  # modbus.ModbusPoller when Modbus polling is on
        self.backup = None  # db.backup.BackupJob when the database is on
        self.awake = None  # power.KeepAwake
        self.ingestor = None  # ingest.Ingestor on a server fed by a collector
        self.weather = None  # weather.WeatherJob when [site] is set and the database is on
        self.weatherlink = None  # weatherlink.WeatherLinkJob when [weatherlink] keys are set
        self.status_prefix: str | None = None
        self.started_at = datetime.now(timezone.utc)

    def add_events(self, events) -> None:
        """Events that don't come from a packet (e.g. a collector going quiet)."""
        if not events:
            return
        self.hub.events.extend(events)
        if self.writer:
            self.writer.submit_events(events)
        self.renderer.on_events(events)

    def show_events(self, events) -> None:
        """Events already in the database (e.g. from the rollup job): show them, don't write them again."""
        self.hub.events.extend(events)
        self.renderer.on_events(events)

    def handle_modbus(self, reading) -> None:
        if self.writer:
            self.writer.submit_modbus(reading)

    def handle(self, raw: RawDatagram) -> None:
        if self.recorder:
            self.recorder.write(raw)
        packet = decode_packet(raw.payload, raw.received_at, raw.source_ip)
        events = self.hub.ingest(packet)
        if self.writer:
            self.writer.submit(raw, packet)
            self.writer.submit_events(events)
        if self.live is not None and packet.readings:
            self.live.last_sample = self.live.trends.sample(packet, self.live.settings)
            self.live.last_sample_at = packet.received_at
            from .web.view import INPUT, total_input_w
            self.live.trends.note_peak(INPUT, packet.received_at, total_input_w(self.live, packet.received_at))
        self.renderer.on_packet(packet, events)
        self._refresh(datetime.now(timezone.utc))

    def _refresh(self, now: datetime) -> None:
        parts = [p for p in (self.status_prefix, self.writer.describe(now) if self.writer else None) if p]
        self.renderer.refresh(self.hub, now, "  ·  ".join(parts) or None)

    async def ticker(self) -> None:
        while True:
            await asyncio.sleep(1)
            now = datetime.now(timezone.utc)
            events = self.hub.check_stale(now)
            if self.ingestor is not None:
                self.add_events(self.ingestor.check(now))
            if self.writer:
                self.writer.submit_events(events)
            self.renderer.on_events(events)
            self._refresh(now)


def _make_pipeline(s: Settings, fmt: str, record: bool) -> Pipeline:
    hub = Hub(stale_after=timedelta(seconds=s.stale_after_s), names=s.device_names,
              generator_relay=s.generator_auto_start_relay)
    return Pipeline(hub, Renderer(fmt, settings=s), RawRecorder(s.raw_dir) if record else None)


# ---------------------------------------------------------------------- run
_log = logging.getLogger("solarmon")
_SERVICE = False  # set by `run --service`: messages go to the log file


def _say(msg: str, level: int = logging.INFO) -> None:
    if _SERVICE:
        _log.log(level, msg)
    else:
        print(msg, file=sys.stderr)


def setup_logging(s: Settings) -> Path:
    """Rotating log file for the background service: <home>/logs/solarmon.log (5 × 5 MB)."""
    from logging.handlers import RotatingFileHandler

    s.log_dir.mkdir(parents=True, exist_ok=True)
    path = s.log_dir / "solarmon.log"
    handler = RotatingFileHandler(path, maxBytes=5_000_000, backupCount=5)
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s"))
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    root.addHandler(handler)
    for noisy in ("uvicorn", "uvicorn.error", "uvicorn.access", "psycopg", "httpx", "httpcore"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    return path


async def _heartbeat(pipe: "Pipeline", every_s: float = 900) -> None:
    """Service mode: a status line in the log every 15 minutes."""
    while True:
        await asyncio.sleep(every_s)
        now = datetime.now(timezone.utc)
        h = pipe.hub
        parts = [f"{h.packet_rate():.1f} packets/s", f"{h.data_packets:,} data packets", f"{h.error_count} decode errors"]
        for x in (pipe.writer, pipe.modbus):
            if x is not None:
                parts.append(x.describe(now))
        if pipe.rollup is not None:
            parts.append(pipe.rollup.describe())
        _log.info("status: %s", " · ".join(parts))


async def _run(s: Settings, args) -> int:
    queue: asyncio.Queue[RawDatagram] = asyncio.Queue()
    transport = None
    if s.udp_enabled:
        try:
            transport = await start_receiver(s.udp_bind, args.port or s.udp_port, queue)
        except OSError as e:
            if e.errno == errno.EADDRINUSE:
                _say(f"UDP port {args.port or s.udp_port} is already in use (is another solarmon already running?)")
                return 1
            raise
    pipe = _make_pipeline(s, args.format, record=not args.no_record)
    if s.ingest_tokens:
        from .ingest import Ingestor

        pipe.ingestor = Ingestor(s.ingest_tokens, pipe)
        if not s.udp_enabled:
            # Fed only by a collector: a wall-clock silence is its link, not the MATE3s
            pipe.hub.wall_clock_events = False
            pipe.modbus = pipe.ingestor.modbus
    writer_task = rollup_task = backup_task = weather_task = weatherlink_task = None
    if not args.no_db:
        from .db.writer import DbWriter

        inst = PgInstance.from_settings(s)
        pipe.writer = DbWriter(inst.conninfo(), s)
        from .db.seed import try_seed_hub

        try_seed_hub(pipe.hub, inst.conninfo())
        writer_task = asyncio.create_task(pipe.writer.run())
        from .db.rollup import RollupJob

        pipe.rollup = RollupJob(inst.conninfo(), s)
        pipe.rollup.on_events = pipe.show_events
        rollup_task = asyncio.create_task(pipe.rollup.run())
        from .db.backup import BackupJob

        pipe.backup = BackupJob(s, inst)
        backup_task = asyncio.create_task(pipe.backup.run())
        if s.site_latitude is not None and s.weather_open_meteo:
            from .weather import WeatherJob

            pipe.weather = WeatherJob(inst.conninfo(), s)
            weather_task = asyncio.create_task(pipe.weather.run())
        if s.weatherlink_api_key and s.weatherlink_api_secret:
            from .weatherlink import WeatherLinkJob

            pipe.weatherlink = WeatherLinkJob(inst.conninfo(), s)
            weatherlink_task = asyncio.create_task(pipe.weatherlink.run())
    modbus_task = None
    if s.modbus_enabled:
        from .modbus import ModbusPoller

        pipe.modbus = ModbusPoller(lambda: s.modbus_host or pipe.hub.source_ip, pipe.handle_modbus,
                                   s.modbus_port, s.modbus_unit, s.modbus_interval_s, quiet_s=s.stale_after_s)
        modbus_task = asyncio.create_task(pipe.modbus.run())
    web_server = web_task = None
    if not args.no_web:
        try:
            web_server, web_task, url = _start_web(pipe, s, args.web_port or s.web_port)
        except OSError as e:
            _say(f"Dashboard not started: port {args.web_port or s.web_port} is unavailable ({e.strerror}).")
            url = None
        if url:
            pipe.status_prefix = f"Dashboard {url}"
    if pipe.renderer.fmt != "panel":
        where = f", recording to {s.raw_dir}" if pipe.recorder else ""
        db = f", writing to database {s.db_name}" if pipe.writer else ""
        src = f"Listening on UDP {s.udp_bind}:{args.port or s.udp_port}" if transport else "UDP off"
        if pipe.ingestor:
            src += f"; accepting collectors ({', '.join(s.ingest_tokens)}) at /api/ingest"
        _say(f"{src}{where}{db}")
        if pipe.status_prefix:
            _say(pipe.status_prefix)
    awake = None
    if s.keep_awake and sys.platform == "darwin":
        from .power import KeepAwake

        awake = pipe.awake = KeepAwake()
        if not awake.start():
            _say(f"Can't keep the Mac awake: {awake.error}")
        elif pipe.renderer.fmt != "panel":
            _say("Keeping the Mac awake while running (display can still sleep)")
    tick = asyncio.create_task(pipe.ticker())
    heartbeat = asyncio.create_task(_heartbeat(pipe)) if _SERVICE else None
    # SIGTERM (launchd, `kill`, `timeout`) should shut down as cleanly as Ctrl-C, so the
    # last batch is written rather than lost.
    import signal

    main_task = asyncio.current_task()
    asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, main_task.cancel)
    try:
        while True:
            pipe.handle(await queue.get())
    except asyncio.CancelledError:
        pass
    finally:
        tick.cancel()
        if heartbeat:
            heartbeat.cancel()
        if transport is not None:
            transport.close()
        if modbus_task:
            modbus_task.cancel()
        if web_server is not None:
            web_server.should_exit = True
            try:
                await asyncio.wait_for(web_task, timeout=5)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                web_task.cancel()
        if rollup_task:
            rollup_task.cancel()
        if backup_task:
            backup_task.cancel()
        if weather_task:
            weather_task.cancel()
        if weatherlink_task:
            weatherlink_task.cancel()
        if writer_task:
            writer_task.cancel()
            await pipe.writer.close()  # final flush (spools if the database is down)
        if pipe.recorder:
            pipe.recorder.close()
        if awake is not None:
            awake.stop()


def _start_web(pipe: Pipeline, s: Settings, port: int):
    """Start the dashboard in this event loop. Raises OSError if the port can't be bound."""
    from .web.app import create_app, make_server
    from .web.trends import Trends, seed_from_db
    from .web.view import LiveState

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        sock.bind((s.web_bind, port))
    except OSError:
        sock.close()
        raise
    sock.listen(16)
    sock.setblocking(False)

    trends = Trends()
    if pipe.writer is not None:
        try:
            seed_from_db(trends, pipe.writer.conninfo)
        except Exception:
            pass  # sparklines just start empty
    pipe.live = LiveState(hub=pipe.hub, settings=s, trends=trends, writer=pipe.writer, modbus=pipe.modbus,
                          pipeline=pipe)
    db = pipe.writer.conninfo if pipe.writer else None
    server = make_server(create_app(pipe.live, db=db), s.web_bind, port)
    task = asyncio.create_task(server.serve(sockets=[sock]))
    host = "localhost" if s.web_bind in ("127.0.0.1", "0.0.0.0") else s.web_bind
    return server, task, f"http://{host}:{port}"


def _prepare_database(s: Settings) -> str | None:
    """Start the cluster and apply migrations. Returns an error message, or None."""
    try:
        inst = PgInstance.from_settings(s)
        if not inst.initialized:
            return f"no database yet. Create it with `solarmon db init`, or run with --no-db."
        from .service import manages_database

        if manages_database(inst):
            # the service manager runs the database (`solarmon service install`): wait for it, never start our own
            from .service import _wait_for_db

            if not _wait_for_db(inst, timeout_s=60):
                return "the database service isn't answering yet"
        elif inst.start():
            _say(f"Started database server ({inst.data_dir})")
        import psycopg

        from .db.migrate import migrate, sync_device_names

        with psycopg.connect(**inst.conninfo(), connect_timeout=10) as conn:
            for m in migrate(conn):
                _say(f"Applied migration {m.version:03d} {m.name}")
            sync_device_names(conn, s.device_names)
    except Exception as e:  # report, but keep collecting: the writer spools until the DB is back
        return f"database not ready: {e}"
    return None


def cmd_run(s: Settings, args) -> int:
    global _SERVICE
    if args.service:
        _SERVICE = True
        args.format = "log"
        path = setup_logging(s)
        _log.info("SolarMon %s starting as a service (log: %s)", __version__, path)
    if not args.no_db:
        problem = _prepare_database(s)
        if problem and "solarmon db init" in problem:
            _say(problem)
            return 1
        if problem:
            _say(f"Warning: {problem}\nData will be spooled to {s.spool_file} until it is available.")
    try:
        return asyncio.run(_run(s, args))
    except KeyboardInterrupt:
        return 0


# ----------------------------------------------------------------------- db
def cmd_db(s: Settings, args) -> int:
    import psycopg

    from .db.instance import InstanceError
    from .db.migrate import current_version, migrate, sync_device_names

    try:
        inst = PgInstance.from_settings(s)
        action = args.action
        if action == "init":
            print(f"Creating database cluster in {inst.data_dir} …")
            inst.init()
            with psycopg.connect(**inst.conninfo()) as conn:
                applied = migrate(conn)
                sync_device_names(conn, s.device_names)
            print(f"Ready: database '{inst.dbname}', schema version {applied[-1].version if applied else '?'}")
            print(f"Connect with: solarmon db psql")
        elif action in ("start", "stop"):
            from .service import manages_database

            if manages_database(inst):
                print("The database is run by the SolarMon service; "
                      "use `solarmon service uninstall` to take it back.", file=sys.stderr)
                return 1
            if action == "start":
                print("started" if inst.start() else "already running")
            else:
                print("stopped" if inst.stop() else "not running")
        elif action == "migrate":
            inst.start()
            with psycopg.connect(**inst.conninfo()) as conn:
                applied = migrate(conn)
                sync_device_names(conn, s.device_names)
            print("\n".join(f"applied {m.version:03d} {m.name}" for m in applied) or "schema up to date")
        elif action == "psql":
            inst.start()
            args_ = inst.psql_args()
            os.execv(args_[0], args_)
        elif action == "backup":
            inst.start()
            out = inst.backup(Path(args.out) if args.out else s.backup_dir)
            print(f"backup written to {out} ({out.stat().st_size / 1e6:.1f} MB)")
        elif action == "status":
            return _db_status(inst)
        elif action == "rollup":
            from .db.rollup import apply_retention, rollup_all

            inst.start()
            with psycopg.connect(**inst.conninfo()) as conn:
                r = rollup_all(conn, s)
                print(f"1-minute rows written: {r['minute_rows']:,} · generator runs: {r['generator_runs']} · "
                      f"days summarised: {r['days']}")
                today = conn.execute("SELECT current_date").fetchone()[0]
                expired = apply_retention(conn, s, today, dry_run=not args.apply_retention)
                if expired and args.apply_retention:
                    print(f"dropped {len(expired)} expired partitions (older than {s.full_detail_days} days)")
                elif expired:
                    print(f"{len(expired)} partitions are older than {s.full_detail_days} days; "
                          "`solarmon run` drops them hourly (or pass --apply-retention)")
    except InstanceError as e:
        print(e, file=sys.stderr)
        return 1
    return 0


def _db_status(inst) -> int:
    import psycopg

    from .db.migrate import current_version

    print(f"server:      {inst.server_version()} ({inst.bin_dir})")
    print(f"data dir:    {inst.data_dir}{'' if inst.initialized else ' (not created; run `solarmon db init`)'}")
    print(f"socket:      {inst.socket_dir} (port {inst.port}, no TCP)")
    print(f"log:         {inst.log_file}")
    running = inst.is_running()
    print(f"running:     {'yes' if running else 'no'}")
    if not running:
        return 0 if not inst.initialized else 3
    with psycopg.connect(**inst.conninfo()) as conn:
        print(f"schema:      version {current_version(conn)}")
        size = conn.execute("SELECT pg_size_pretty(pg_database_size(current_database()))").fetchone()[0]
        print(f"size:        {size}")
        for table, col in (
            ("raw_packets", "received_at"),
            ("inverter_readings", "ts"),
            ("charge_controller_readings", "ts"),
            ("battery_monitor_readings", "ts"),
            ("events", "ts"),
            ("inverter_1min", "minute"),
            ("daily_summary", "day"),
            ("generator_runs", "started_at"),
        ):
            n, first, last = conn.execute(f"SELECT count(*), min({col}), max({col}) FROM {table}").fetchone()
            fmt = (lambda v: f"{v:%Y-%m-%d %H:%M}") if hasattr(first, "hour") else str
            span = f"  {fmt(first)} → {fmt(last)}" if n else ""
            print(f"  {table:<28} {n:>10,} rows{span}")
        parts = conn.execute(
            "SELECT count(*) FROM pg_inherits i JOIN pg_class p ON p.oid = i.inhparent WHERE p.relname = 'raw_packets'"
        ).fetchone()[0]
        print(f"partitions:  {parts} days")
    return 0


# --------------------------------------------------------------------- edge
def cmd_edge(s: Settings, args) -> int:
    """Collector mode: receive the stream (and Modbus) at home, buffer, forward to the server."""
    global _SERVICE
    from .edge import run_edge

    if args.service:
        _SERVICE = True
        path = setup_logging(s)
        _log.info("SolarMon %s collector starting as a service (log: %s)", __version__, path)
    else:
        logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", datefmt="%H:%M:%S")
        for noisy in ("httpx", "httpcore"):  # one line per request otherwise
            logging.getLogger(noisy).setLevel(logging.WARNING)
    try:
        return asyncio.run(run_edge(s, args.port, say=_say))
    except KeyboardInterrupt:
        return 0


def cmd_token(s: Settings, args) -> int:
    import secrets

    print(secrets.token_urlsafe(32))
    return 0


# ------------------------------------------------------------------ service
def cmd_service(s: Settings, args) -> int:
    from . import service as S

    try:
        if args.action == "install":
            S.install(s, args.role)
            when = "at boot" if S.LINUX else "at every login"
            what = "The collector" if args.role == "edge" else "SolarMon"
            print(f"{what} is running in the background and will start {when}.")
            if args.role != "edge":
                print(f"Dashboard: http://localhost:{s.web_port}")
            print(f"Log: {s.log_dir / 'solarmon.log'}")
        elif args.action == "uninstall":
            S.uninstall()
            print("Background service removed. The database is stopped; `solarmon run` starts it again.")
        elif args.action == "restart":
            S.restart()
            print("restarted")
        elif args.action == "status":
            labels = S.installed_labels() or S.labels_for("server")
            for label in labels:
                st = S.agent_status(label)
                if not st.loaded:
                    print(f"{st.name:<26} {'installed but not running' if st.installed else 'not installed'}")
                else:
                    ex = st.last_exit
                    extra = f" (last exit {ex})" if ex and ex not in ("(never exited)", "0") else ""
                    print(f"{st.name:<26} {st.state or '?'}{f', pid {st.pid}' if st.pid else ''}{extra}")
        elif args.action == "logs":
            log = s.log_dir / "solarmon.log"
            if not log.exists():
                print(f"no log yet at {log}", file=sys.stderr)
                return 1
            os.execv("/usr/bin/tail", ["tail", "-n", "40", "-F", str(log)])
    except S.ServiceError as e:
        print(e, file=sys.stderr)
        return 1
    return 0


# ------------------------------------------------------------------- replay
async def _replay_direct(s: Settings, path: Path, args) -> None:
    pipe = _make_pipeline(s, args.format, record=False)
    tick = asyncio.create_task(pipe.ticker()) if args.speed > 0 else None
    prev = None
    for raw in read_any(path):
        if args.speed > 0 and prev is not None:
            await asyncio.sleep(max((raw.received_at - prev).total_seconds(), 0) / args.speed)
        prev = raw.received_at
        if args.speed > 0:  # emulate live: stamp with the current time
            raw = RawDatagram(datetime.now(timezone.utc), raw.source_ip, raw.payload)
        pipe.handle(raw)
    if tick:
        tick.cancel()
    pipe.renderer.refresh(pipe.hub, datetime.now(timezone.utc))


async def _replay_udp(path: Path, target: str, speed: float) -> None:
    host, _, port = target.rpartition(":")
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    prev = None
    n = 0
    for raw in read_any(path):
        if speed > 0 and prev is not None:
            await asyncio.sleep(max((raw.received_at - prev).total_seconds(), 0) / speed)
        prev = raw.received_at
        sock.sendto(raw.payload.encode(), (host or "127.0.0.1", int(port)))
        n += 1
    print(f"sent {n} datagrams to {target}", file=sys.stderr)


def cmd_replay(s: Settings, args) -> int:
    path = Path(args.file)
    try:
        if args.udp:
            asyncio.run(_replay_udp(path, args.udp, args.speed))
        else:
            asyncio.run(_replay_direct(s, path, args))
    except KeyboardInterrupt:
        pass
    return 0


# ------------------------------------------------------------ decode / misc
def cmd_decode(s: Settings, args) -> int:
    bad = 0
    for raw in read_any(Path(args.file)):
        p = decode_packet(raw.payload, raw.received_at, raw.source_ip)
        bad += p.status == "error" or p.status == "partial"
        print(json.dumps(p.to_dict()))
    return 1 if bad and args.strict else 0


def cmd_import_log(s: Settings, args) -> int:
    n = 0
    with open(args.out, "w") as fh:
        for raw in read_any(Path(args.file)):
            fh.write(raw.to_json() + "\n")
            n += 1
    print(f"wrote {n} datagrams to {args.out}", file=sys.stderr)
    return 0


def cmd_info(s: Settings, args) -> int:
    print(f"solarmon {__version__}")
    print(f"home:        {s.home}")
    print(f"config:      {s.config_file} ({'present' if s.config_file.exists() else 'defaults'})")
    print(f"raw capture: {s.raw_dir}")
    print(f"UDP:         {s.udp_bind}:{s.udp_port}")
    names = ", ".join(f"{p:02d} {n}" for p, n in sorted(s.device_names.items())) or "(none)"
    print(f"devices:     {names}")
    shunts = ", ".join(f"{k} {v or 'unused'}" for k, v in s.shunt_labels.items())
    print(f"shunts:      {shunts}; battery shunt {s.battery_shunt or '(none)'}")
    print(
        f"battery:     {s.battery_capacity_ah or '?'} Ah {s.battery_chemistry or ''}; "
        f"temperature sensor {'yes' if s.has_temperature_sensor else 'no'}"
    )
    print(f"system:      {'grid-connected' if s.has_grid else 'off-grid (generator only)'}")
    print(f"retention:   {s.full_detail_days} days of full detail")
    print(f"database:    {s.db_name} in {s.pg_data_dir} (socket {s.pg_socket_dir}, port {s.db_port})")
    print(f"dashboard:   http://{s.web_bind}:{s.web_port}")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="solarmon", description="OutBack MATE3s solar monitor")
    ap.add_argument("--version", action="version", version=__version__)
    sub = ap.add_subparsers(dest="cmd", required=True)

    fmt = dict(choices=["panel", "lines", "json"], default="panel", help="terminal output format")

    r = sub.add_parser("run", help="listen to the live MATE3s stream")
    r.add_argument("--no-db", action="store_true", help="don't write to the database")
    r.add_argument("--no-web", action="store_true", help="don't serve the browser dashboard")
    r.add_argument("--web-port", type=int, help="dashboard port (default from config, 8080)")
    r.add_argument("--no-record", action="store_true", help="don't save raw datagrams")
    r.add_argument("--port", type=int, help="UDP port (default from config, 57027)")
    r.add_argument("--format", **fmt)
    r.add_argument("--service", action="store_true",
                   help="background mode (used by launchd): no terminal output, log to <home>/logs/solarmon.log")
    r.set_defaults(fn=cmd_run)

    rp = sub.add_parser("replay", help="replay a capture (.jsonl) or a prototype-format log")
    rp.add_argument("file")
    rp.add_argument("--speed", type=float, default=1.0, help="playback speed multiplier; 0 = as fast as possible")
    rp.add_argument("--udp", metavar="HOST:PORT", help="send datagrams over UDP instead of decoding in-process")
    rp.add_argument("--format", **fmt)
    rp.set_defaults(fn=cmd_replay)

    d = sub.add_parser("decode", help="decode a capture file to JSON lines")
    d.add_argument("file")
    d.add_argument("--strict", action="store_true", help="exit 1 if any packet had decode errors")
    d.set_defaults(fn=cmd_decode)

    il = sub.add_parser("import-log", help="convert a prototype-format log to .jsonl capture format")
    il.add_argument("file")
    il.add_argument("out")
    il.set_defaults(fn=cmd_import_log)

    db = sub.add_parser("db", help="manage SolarMon's own PostgreSQL database")
    db.add_argument(
        "action",
        choices=["init", "start", "stop", "status", "migrate", "psql", "backup", "rollup"],
        help="init: create it · start/stop · status · migrate: apply schema updates · "
        "psql: open a SQL prompt · backup: pg_dump to the backups folder · "
        "rollup: rebuild 1-minute history, generator runs and daily summaries",
    )
    db.add_argument("--apply-retention", action="store_true",
                    help="rollup: also drop 1-second data older than full_detail_days now")
    db.add_argument("--out", help="backup: folder to write to (default: <home>/backups)")
    db.set_defaults(fn=cmd_db)

    e = sub.add_parser("edge", help="collector mode: receive at home, buffer, forward to a SolarMon server")
    e.add_argument("--port", type=int, help="UDP port (default from config, 57027)")
    e.add_argument("--service", action="store_true", help="background mode: log to <home>/logs/solarmon.log")
    e.set_defaults(fn=cmd_edge)
    sub.add_parser("token", help="print a new random collector token").set_defaults(fn=cmd_token)

    sv = sub.add_parser("service", help="run SolarMon in the background at login (launchd)")
    sv.add_argument("action", choices=["install", "uninstall", "status", "restart", "logs"],
                    help="install: start now and at every login/boot · uninstall · status · restart · "
                    "logs: show the end of the log")
    sv.add_argument("--role", choices=["server", "edge"], default="server",
                    help="install: server (database + dashboard; default) or edge (the collector at home)")
    sv.set_defaults(fn=cmd_service)
    sub.add_parser("info", help="show paths and settings").set_defaults(fn=cmd_info)

    args = ap.parse_args(argv)
    return args.fn(load_settings(), args)


if __name__ == "__main__":
    sys.exit(main())
