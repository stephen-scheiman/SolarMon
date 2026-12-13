"""SolarMon's own PostgreSQL cluster: create, start, stop, status.

The cluster lives in <home>/pgdata, separate from any other PostgreSQL server on this Mac.
It accepts connections only on a Unix socket in <home>/run (no TCP), with peer
authentication, so only the macOS user who owns it can connect.
"""

from __future__ import annotations

import getpass
import os
import shutil
import sys
import subprocess
from dataclasses import dataclass
from pathlib import Path

from ..config import Settings

HOMEBREW_CANDIDATES = [
    Path("/opt/homebrew/opt/postgresql@18/bin"),
    Path("/opt/homebrew/opt/postgresql/bin"),
    Path("/usr/local/opt/postgresql@18/bin"),
]


class InstanceError(RuntimeError):
    pass


def find_bin_dir(configured: Path | None = None) -> Path:
    if configured:
        if not (configured / "pg_ctl").exists():
            raise InstanceError(f"pg_ctl not found in configured bin_dir {configured}")
        return configured
    # Debian / Raspberry Pi OS keep the server tools out of PATH, one folder per version
    debian = sorted(Path("/usr/lib/postgresql").glob("*/bin"), key=lambda p: _version(p.parent.name), reverse=True)
    for c in HOMEBREW_CANDIDATES + debian:
        if (c / "pg_ctl").exists():
            return c
    found = shutil.which("pg_ctl")
    if found:
        return Path(found).parent
    hint = "brew install postgresql@18" if sys.platform == "darwin" else "sudo apt install postgresql"
    raise InstanceError(f"PostgreSQL server tools not found. Install them with: {hint}")


def _version(name: str) -> tuple:
    return tuple(int(x) for x in name.split(".") if x.isdigit())


@dataclass
class PgInstance:
    data_dir: Path
    socket_dir: Path
    log_file: Path
    port: int
    dbname: str
    bin_dir: Path

    @classmethod
    def from_settings(cls, s: Settings) -> "PgInstance":
        return cls(
            data_dir=s.pg_data_dir,
            socket_dir=s.pg_socket_dir,
            log_file=s.log_dir / "postgres.log",
            port=s.db_port,
            dbname=s.db_name,
            bin_dir=find_bin_dir(s.pg_bin_dir),
        )

    # ------------------------------------------------------------ helpers
    def _bin(self, name: str) -> str:
        return str(self.bin_dir / name)

    def _run(self, *args: str, check: bool = True) -> subprocess.CompletedProcess:
        # On macOS the server refuses to start ("postmaster became multithreaded during
        # startup") unless LC_ALL names a valid locale, e.g. when launched from launchd.
        env = {**os.environ, "LC_ALL": os.environ.get("LC_ALL") or "en_US.UTF-8"}
        p = subprocess.run(args, capture_output=True, text=True, env=env)
        if check and p.returncode != 0:
            raise InstanceError(f"{Path(args[0]).name} failed ({p.returncode}):\n{p.stderr.strip() or p.stdout.strip()}")
        return p

    def conninfo(self, dbname: str | None = None) -> dict:
        """Keyword arguments for psycopg.connect()."""
        return {
            "host": str(self.socket_dir),
            "port": self.port,
            "dbname": dbname or self.dbname,
            "user": getpass.getuser(),
            "application_name": "solarmon",
        }

    # ------------------------------------------------------------- status
    @property
    def initialized(self) -> bool:
        return (self.data_dir / "PG_VERSION").exists()

    def is_running(self) -> bool:
        if not self.initialized:
            return False
        return self._run(self._bin("pg_ctl"), "status", "-D", str(self.data_dir), check=False).returncode == 0

    def server_version(self) -> str:
        return self._run(self._bin("postgres"), "--version").stdout.strip()

    # ---------------------------------------------------------- lifecycle
    def init(self) -> None:
        """Create the cluster (initdb), configure it, start it and create the database."""
        if self.initialized:
            raise InstanceError(f"a database cluster already exists in {self.data_dir}")
        self.data_dir.parent.mkdir(parents=True, exist_ok=True)
        self._run(
            self._bin("initdb"),
            "-D", str(self.data_dir),
            "--encoding=UTF8",
            "--locale=C",
            "--auth-local=peer",
            "--auth-host=reject",
            "--username", getpass.getuser(),
        )
        with open(self.data_dir / "postgresql.conf", "a") as fh:
            fh.write(
                "\n# --- SolarMon ---\n"
                f"port = {self.port}\n"
                "listen_addresses = ''          # Unix socket only\n"
                f"unix_socket_directories = '{self.socket_dir}'\n"
                "unix_socket_permissions = 0700\n"
            )
            fh.flush()
            os.fsync(fh.fileno())  # a power cut right after init mustn't leave a half-written config
        self.start()
        self.create_database()

    def start(self) -> bool:
        """Start the server if it isn't running. Returns True if it was started."""
        if not self.initialized:
            raise InstanceError(f"no database cluster in {self.data_dir}; run `solarmon db init` first")
        if self.is_running():
            return False
        self.socket_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(self.socket_dir, 0o700)
        self.log_file.parent.mkdir(parents=True, exist_ok=True)
        self._run(self._bin("pg_ctl"), "start", "-D", str(self.data_dir), "-l", str(self.log_file), "-w", "-t", "60")
        return True

    def stop(self) -> bool:
        if not self.is_running():
            return False
        self._run(self._bin("pg_ctl"), "stop", "-D", str(self.data_dir), "-m", "fast", "-w", "-t", "60")
        return True

    def create_database(self) -> None:
        import psycopg

        with psycopg.connect(**self.conninfo("postgres"), autocommit=True) as conn:
            exists = conn.execute("SELECT 1 FROM pg_database WHERE datname = %s", (self.dbname,)).fetchone()
            if not exists:
                conn.execute(f'CREATE DATABASE "{self.dbname}"')

    # -------------------------------------------------------------- tools
    def psql_args(self) -> list[str]:
        return [self._bin("psql"), "-h", str(self.socket_dir), "-p", str(self.port), "-d", self.dbname]

    def backup(self, out_dir: Path) -> Path:
        from datetime import datetime

        out_dir.mkdir(parents=True, exist_ok=True)
        stamp = f"{self.dbname}-{datetime.now():%Y%m%d-%H%M%S}"
        out, n = out_dir / f"{stamp}.dump", 2
        while out.exists():  # two backups in the same second
            out, n = out_dir / f"{stamp}-{n}.dump", n + 1
        self._run(
            self._bin("pg_dump"), "-h", str(self.socket_dir), "-p", str(self.port),
            "-Fc", "-f", str(out), self.dbname,
        )
        return out
