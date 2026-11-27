"""Raw datagram capture: UDP receiver, JSONL recorder, and readers for replay.

Recorded format, one JSON object per line:  {"t": <unix epoch>, "ip": "<source>", "p": "<payload>"}
"""

from __future__ import annotations

import ast
import asyncio
import json
import socket
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator


@dataclass
class RawDatagram:
    received_at: datetime  # timezone-aware (UTC)
    source_ip: str | None
    payload: str

    def to_json(self) -> str:
        return json.dumps({"t": self.received_at.timestamp(), "ip": self.source_ip, "p": self.payload})

    @classmethod
    def from_json(cls, line: str) -> "RawDatagram":
        d = json.loads(line)
        return cls(datetime.fromtimestamp(d["t"], timezone.utc), d.get("ip"), d["p"])


# ------------------------------------------------------------------- receiver
class _UdpProtocol(asyncio.DatagramProtocol):
    def __init__(self, queue: asyncio.Queue[RawDatagram]):
        self.queue = queue

    def datagram_received(self, data: bytes, addr) -> None:
        self.queue.put_nowait(
            RawDatagram(datetime.now(timezone.utc), addr[0], data.decode("utf-8", errors="replace"))
        )


async def start_receiver(bind: str, port: int, queue: asyncio.Queue[RawDatagram]):
    """Listen for MATE3s datagrams. Raises OSError if the port is already in use."""
    loop = asyncio.get_running_loop()
    transport, _ = await loop.create_datagram_endpoint(
        lambda: _UdpProtocol(queue), local_addr=(bind, port), family=socket.AF_INET
    )
    return transport


# ------------------------------------------------------------------- recorder
class RawRecorder:
    """Appends every datagram to a daily file: <dir>/raw-YYYY-MM-DD.jsonl (local date)."""

    def __init__(self, directory: Path):
        self.directory = directory
        self.directory.mkdir(parents=True, exist_ok=True)
        self._day = None
        self._fh = None

    @property
    def current_file(self) -> Path | None:
        return Path(self._fh.name) if self._fh else None

    def write(self, raw: RawDatagram) -> None:
        day = raw.received_at.astimezone().date()
        if day != self._day:
            self.close()
            self._day = day
            self._fh = open(self.directory / f"raw-{day.isoformat()}.jsonl", "a", buffering=1)
        self._fh.write(raw.to_json() + "\n")

    def close(self) -> None:
        if self._fh:
            self._fh.close()
            self._fh = None


# -------------------------------------------------------------------- readers
def read_jsonl(path: Path) -> Iterator[RawDatagram]:
    with open(path) as fh:
        for line in fh:
            if line.strip():
                yield RawDatagram.from_json(line)


def read_legacy_log(path: Path, mac: str = "LEGACY-000000") -> Iterator[RawDatagram]:
    """Rebuild datagrams from the prototype's solar_log.txt.

    That file holds Python-repr tuples: one list per device record (prefixed with
    local date and time) followed by a dict summary line, which is skipped.
    Records sharing a timestamp are regrouped into one datagram.
    """
    current_key, groups = None, []

    def flush():
        if groups:
            ts = datetime.strptime(" ".join(current_key), "%Y-%m-%d %H:%M:%S").astimezone()
            payload = f"[{mac}]" + "".join(f"<{','.join(g)}>" for g in groups)
            return RawDatagram(ts.astimezone(timezone.utc), None, payload)
        return None

    with open(path) as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                obj = ast.literal_eval(line)
            except (ValueError, SyntaxError):
                continue
            if not (isinstance(obj, tuple) and obj and isinstance(obj[0], list)):
                continue
            rec = obj[0]
            key = (rec[0], rec[1])
            if key != current_key or any(g[0] == rec[2] for g in groups):
                out = flush()
                if out:
                    yield out
                current_key, groups = key, []
            groups.append(rec[2:])
    out = flush()
    if out:
        yield out


def read_any(path: Path) -> Iterator[RawDatagram]:
    if path.suffix == ".jsonl":
        return read_jsonl(path)
    return read_legacy_log(path)
