"""The collector: `solarmon edge`, run at home (e.g. on a Raspberry Pi).

It receives the MATE3s UDP stream and polls Modbus like `solarmon run` does, but instead of
decoding and storing, it puts every datagram and reading in a durable on-disk queue
(SQLite) and forwards them to the server's `/api/ingest` in batches. An item leaves the
queue only after the server has confirmed it, so an internet outage, a server restart or
a power cut at home loses nothing: the backlog is sent, oldest first, once the server is
reachable again. About 30 MB a day, so a week offline is no problem.
"""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

import httpx

from .capture import RawDatagram, start_receiver
from .config import Settings

log = logging.getLogger(__name__)


class EdgeQueue:
    """FIFO of JSON items in SQLite (WAL); survives restarts and power cuts."""

    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self.db = sqlite3.connect(path, isolation_level=None)  # autocommit; each put is durable
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=NORMAL")
        self.db.execute("CREATE TABLE IF NOT EXISTS items (id INTEGER PRIMARY KEY AUTOINCREMENT, body TEXT NOT NULL)")

    def put(self, item: dict) -> None:
        self.db.execute("INSERT INTO items (body) VALUES (?)", (json.dumps(item, separators=(",", ":")),))

    def peek(self, n: int) -> list[tuple[int, dict]]:
        return [(i, json.loads(b)) for i, b in self.db.execute("SELECT id, body FROM items ORDER BY id LIMIT ?", (n,))]

    def ack(self, up_to_id: int) -> None:
        self.db.execute("DELETE FROM items WHERE id <= ?", (up_to_id,))

    def depth(self) -> int:
        return self.db.execute("SELECT count(*) FROM items").fetchone()[0]

    def close(self) -> None:
        self.db.close()


def raw_item(raw: RawDatagram) -> dict:
    return {"k": "raw", "t": raw.received_at.timestamp(), "ip": raw.source_ip, "p": raw.payload}


def modbus_item(reading) -> dict:
    return {"k": "modbus", **reading.to_dict()}


@dataclass
class ForwarderStats:
    sent: int = 0
    batches: int = 0
    last_ok_at: datetime | None = None
    last_error: str | None = None
    failing_since: datetime | None = None


class Forwarder:
    def __init__(self, queue: EdgeQueue, url: str, token: str, name: str = "pi",
                 interval_s: float = 2.0, max_batch: int = 1000, client: httpx.AsyncClient | None = None):
        self.queue, self.url, self.token, self.name = queue, url.rstrip("/") + "/api/ingest", token, name
        self.interval_s, self.max_batch = interval_s, max_batch
        self.client = client
        self.stats = ForwarderStats()

    async def send_once(self) -> int:
        """Send up to one batch. Returns how many items were confirmed (0 if the queue was empty).
        Raises httpx.HTTPError (or a status error) if the server didn't accept it."""
        batch = self.queue.peek(self.max_batch)
        if not batch:
            return 0
        body = {"collector": self.name, "items": [item for _, item in batch]}
        r = await self.client.post(self.url, json=body, headers={"Authorization": f"Bearer {self.token}"})
        r.raise_for_status()
        self.queue.ack(batch[-1][0])
        now = datetime.now(timezone.utc)
        self.stats.sent += len(batch)
        self.stats.batches += 1
        if self.stats.failing_since:
            log.info("server reachable again; sending the backlog")
        self.stats.last_ok_at, self.stats.last_error, self.stats.failing_since = now, None, None
        return len(batch)

    async def run(self) -> None:
        own = self.client is None
        if own:
            self.client = httpx.AsyncClient(timeout=30)
        backoff = self.interval_s
        try:
            while True:
                try:
                    n = await self.send_once()
                    backoff = self.interval_s
                    if n < self.max_batch:  # caught up: wait for more; otherwise keep draining
                        await asyncio.sleep(self.interval_s)
                except (httpx.HTTPError, OSError) as e:
                    msg = _describe_error(e)
                    if msg != self.stats.last_error:
                        log.warning("can't send to the server: %s (%d items waiting)", msg, self.queue.depth())
                    self.stats.last_error = msg
                    self.stats.failing_since = self.stats.failing_since or datetime.now(timezone.utc)
                    await asyncio.sleep(backoff)
                    backoff = min(backoff * 2, 60.0)
        finally:
            if own:
                await self.client.aclose()

    def describe(self) -> str:
        depth = self.queue.depth()
        if self.stats.last_error:
            return f"server unreachable ({self.stats.last_error}); {depth:,} items buffered"
        if self.stats.last_ok_at is None:
            return f"connecting; {depth:,} items buffered"
        return f"sending ok ({self.stats.sent:,} sent, {depth:,} waiting)"


def _describe_error(e: Exception) -> str:
    if isinstance(e, httpx.HTTPStatusError):
        detail = ""
        try:
            detail = e.response.json().get("detail", "")
        except ValueError:
            pass
        return f"HTTP {e.response.status_code}{': ' + detail if detail else ''}"
    return f"{type(e).__name__}: {e}" if str(e) else type(e).__name__


async def run_edge(s: Settings, port: int | None = None, say=print) -> int:
    """Receive, queue and forward until cancelled."""
    if not s.edge_server_url or not s.edge_token:
        say("[edge] server_url and token must be set in config.toml (see config.example.toml)")
        return 2
    queue = EdgeQueue(s.home / "edge" / "queue.db")
    inbox: asyncio.Queue[RawDatagram] = asyncio.Queue()
    try:
        transport = await start_receiver(s.udp_bind, port or s.udp_port, inbox)
    except OSError as e:
        say(f"Can't listen on UDP port {port or s.udp_port}: {e}")
        return 1
    fwd = Forwarder(queue, s.edge_server_url, s.edge_token, s.edge_name, s.edge_batch_interval_s, s.edge_max_batch)
    tasks = [asyncio.create_task(fwd.run())]
    poller = None
    if s.modbus_enabled:
        from .modbus import ModbusPoller

        source = {"ip": None}
        poller = ModbusPoller(lambda: s.modbus_host or source["ip"], lambda r: queue.put(modbus_item(r)),
                              s.modbus_port, s.modbus_unit, s.modbus_interval_s, quiet_s=s.stale_after_s)
        tasks.append(asyncio.create_task(poller.run()))
    say(f"Collector '{s.edge_name}': listening on UDP {s.udp_bind}:{port or s.udp_port}, sending to {s.edge_server_url}"
        f" ({queue.depth():,} items already buffered)")

    async def heartbeat():
        while True:
            await asyncio.sleep(900)
            now = datetime.now(timezone.utc)
            log.info("status: %s%s", fwd.describe(), f" · {poller.describe(now)}" if poller else "")

    tasks.append(asyncio.create_task(heartbeat()))
    try:
        while True:
            raw = await inbox.get()
            if poller is not None and raw.source_ip:
                source["ip"] = raw.source_ip
            queue.put(raw_item(raw))
    finally:
        for t in tasks:
            t.cancel()
        transport.close()
        queue.close()
