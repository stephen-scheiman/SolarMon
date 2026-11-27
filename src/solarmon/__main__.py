"""solarmon command line.

  solarmon run [--no-db] [--format panel|lines|json] [--no-record]
  solarmon replay FILE [--speed N] [--udp HOST:PORT]
  solarmon decode FILE
  solarmon import-log solar_log.txt OUT.jsonl
  solarmon info
"""

from __future__ import annotations

import argparse
import asyncio
import errno
import json
import socket
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import __version__
from .capture import RawDatagram, RawRecorder, read_any, start_receiver
from .config import Settings, load_settings
from .decoder import decode_packet
from .display import Renderer
from .hub import Hub


class Pipeline:
    def __init__(self, hub: Hub, renderer: Renderer, recorder: RawRecorder | None):
        self.hub, self.renderer, self.recorder = hub, renderer, recorder

    def handle(self, raw: RawDatagram) -> None:
        if self.recorder:
            self.recorder.write(raw)
        packet = decode_packet(raw.payload, raw.received_at, raw.source_ip)
        events = self.hub.ingest(packet)
        self.renderer.on_packet(packet, events)
        self.renderer.refresh(self.hub, datetime.now(timezone.utc))

    async def ticker(self) -> None:
        while True:
            await asyncio.sleep(1)
            now = datetime.now(timezone.utc)
            self.renderer.on_events(self.hub.check_stale(now))
            self.renderer.refresh(self.hub, now)


def _make_pipeline(s: Settings, fmt: str, record: bool) -> Pipeline:
    hub = Hub(stale_after=timedelta(seconds=s.stale_after_s), names=s.device_names)
    return Pipeline(hub, Renderer(fmt, settings=s), RawRecorder(s.raw_dir) if record else None)


# ---------------------------------------------------------------------- run
async def _run(s: Settings, args) -> int:
    queue: asyncio.Queue[RawDatagram] = asyncio.Queue()
    try:
        transport = await start_receiver(s.udp_bind, args.port or s.udp_port, queue)
    except OSError as e:
        if e.errno == errno.EADDRINUSE:
            print(f"UDP port {args.port or s.udp_port} is already in use (another solarmon or the old datapipe.py?)", file=sys.stderr)
            return 1
        raise
    pipe = _make_pipeline(s, args.format, record=not args.no_record)
    if pipe.renderer.fmt != "panel":
        where = f", recording to {s.raw_dir}" if pipe.recorder else ""
        print(f"Listening on UDP {s.udp_bind}:{args.port or s.udp_port}{where}", file=sys.stderr)
    tick = asyncio.create_task(pipe.ticker())
    try:
        while True:
            pipe.handle(await queue.get())
    finally:
        tick.cancel()
        transport.close()
        if pipe.recorder:
            pipe.recorder.close()


def cmd_run(s: Settings, args) -> int:
    if not args.no_db:
        print("Note: database storage arrives in milestone 2; running without it.", file=sys.stderr)
    try:
        return asyncio.run(_run(s, args))
    except KeyboardInterrupt:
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
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="solarmon", description="OutBack MATE3s solar monitor")
    ap.add_argument("--version", action="version", version=__version__)
    sub = ap.add_subparsers(dest="cmd", required=True)

    fmt = dict(choices=["panel", "lines", "json"], default="panel", help="terminal output format")

    r = sub.add_parser("run", help="listen to the live MATE3s stream")
    r.add_argument("--no-db", action="store_true", help="don't write to the database (only mode before M2)")
    r.add_argument("--no-record", action="store_true", help="don't save raw datagrams")
    r.add_argument("--port", type=int, help="UDP port (default from config, 57027)")
    r.add_argument("--format", **fmt)
    r.set_defaults(fn=cmd_run)

    rp = sub.add_parser("replay", help="replay a capture (.jsonl) or legacy solar_log.txt")
    rp.add_argument("file")
    rp.add_argument("--speed", type=float, default=1.0, help="playback speed multiplier; 0 = as fast as possible")
    rp.add_argument("--udp", metavar="HOST:PORT", help="send datagrams over UDP instead of decoding in-process")
    rp.add_argument("--format", **fmt)
    rp.set_defaults(fn=cmd_replay)

    d = sub.add_parser("decode", help="decode a capture file to JSON lines")
    d.add_argument("file")
    d.add_argument("--strict", action="store_true", help="exit 1 if any packet had decode errors")
    d.set_defaults(fn=cmd_decode)

    il = sub.add_parser("import-log", help="convert the prototype's solar_log.txt to .jsonl capture format")
    il.add_argument("file")
    il.add_argument("out")
    il.set_defaults(fn=cmd_import_log)

    sub.add_parser("info", help="show paths and settings").set_defaults(fn=cmd_info)

    args = ap.parse_args(argv)
    return args.fn(load_settings(), args)


if __name__ == "__main__":
    sys.exit(main())
