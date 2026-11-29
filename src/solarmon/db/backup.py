"""Nightly database backups (pg_dump, custom format) with pruning.

Runs inside `solarmon run`: once a day, at or after `[backup] time` (local, default 03:30),
it writes <home>/backups/solarmon-YYYYMMDD-HHMMSS.dump and keeps the newest `keep` dumps
(default 14). If the Mac was off at that time, the backup happens as soon as SolarMon is
running again that day. Restore with `pg_restore` (see README).
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime, time
from pathlib import Path

from ..config import Settings
from .instance import InstanceError, PgInstance

log = logging.getLogger(__name__)


@dataclass
class BackupInfo:
    path: Path
    at: datetime
    size: int


def list_backups(folder: Path, prefix: str = "solarmon-") -> list[BackupInfo]:
    if not folder.exists():
        return []
    out = []
    for p in folder.glob(f"{prefix}*.dump"):
        st = p.stat()
        out.append(BackupInfo(p, datetime.fromtimestamp(st.st_mtime).astimezone(), st.st_size))
    return sorted(out, key=lambda b: b.at)


def prune(folder: Path, keep: int, prefix: str = "solarmon-") -> list[Path]:
    """Delete all but the newest `keep` dumps. Returns what was deleted."""
    backups = list_backups(folder, prefix)
    gone = [b.path for b in backups[:-keep]] if keep > 0 else []
    for p in gone:
        p.unlink(missing_ok=True)
    return gone


def due(now: datetime, at: time, last: datetime | None) -> bool:
    """A backup is due once a day, at or after `at` local time."""
    now = now.astimezone()
    if now.time() < at:
        return False
    return last is None or last.astimezone().date() < now.date()


@dataclass
class BackupStats:
    last: BackupInfo | None = None
    count: int = 0
    last_error: str | None = None
    running: bool = False


class BackupJob:
    def __init__(self, settings: Settings, instance: PgInstance | None = None, check_every_s: float = 600):
        self.settings = settings
        self.instance = instance or PgInstance.from_settings(settings)
        self.check_every_s = check_every_s
        self.stats = BackupStats()
        self._refresh()

    def _refresh(self) -> None:
        backups = list_backups(self.settings.backup_dir, f"{self.instance.dbname}-")
        self.stats.last = backups[-1] if backups else None
        self.stats.count = len(backups)

    def run_once(self) -> BackupInfo:
        self.stats.running = True
        try:
            path = self.instance.backup(self.settings.backup_dir)
            gone = prune(self.settings.backup_dir, self.settings.backup_keep, f"{self.instance.dbname}-")
            log.info("backup written: %s (%.1f MB)%s", path.name, path.stat().st_size / 1e6,
                     f"; removed {len(gone)} old" if gone else "")
            self.stats.last_error = None
        except (InstanceError, OSError) as e:
            self.stats.last_error = str(e).strip().splitlines()[-1] if str(e).strip() else type(e).__name__
            log.warning("backup failed: %s", self.stats.last_error)
            raise
        finally:
            self.stats.running = False
            self._refresh()
        return self.stats.last

    async def run(self) -> None:
        while True:
            if due(datetime.now(), self.settings.backup_time, self.stats.last.at if self.stats.last else None):
                try:
                    await asyncio.to_thread(self.run_once)
                except (InstanceError, OSError):
                    pass  # reported in stats; tried again at the next check
            await asyncio.sleep(self.check_every_s)

    def describe(self) -> str:
        if self.stats.last_error:
            return f"Backup failing: {self.stats.last_error}"
        if self.stats.last is None:
            return "No backups yet"
        b = self.stats.last
        return f"Last backup {b.at:%a %d %b %H:%M} ({b.size / 1e6:.1f} MB, {self.stats.count} kept)"
