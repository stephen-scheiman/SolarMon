"""Run SolarMon as macOS launchd agents, so it starts at login and restarts if it stops.

Two agents, in ~/Library/LaunchAgents:

* `local.solarmon.postgres` runs PostgreSQL in the foreground (`postgres -D <data dir>`), so
  launchd owns it and restarts it if it ever exits.
* `local.solarmon` runs `solarmon run --service`: no terminal output, events and status in
  <home>/logs/solarmon.log (rotating), dashboard on the configured port.

Agents start when you log in (not at boot before login). Use automatic login if the Mac
should come back by itself after a power cut.
"""

from __future__ import annotations

import os
import plistlib
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

from .config import Settings
from .db.instance import PgInstance

LABEL = "local.solarmon"
PG_LABEL = "local.solarmon.postgres"
AGENTS_DIR = Path.home() / "Library" / "LaunchAgents"
PATH = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"


class ServiceError(Exception):
    pass


def plist_path(label: str, agents_dir: Path = AGENTS_DIR) -> Path:
    return agents_dir / f"{label}.plist"


def _env(s: Settings) -> dict:
    env = {"LC_ALL": "en_US.UTF-8", "LANG": "en_US.UTF-8", "PATH": PATH}
    if os.environ.get("SOLARMON_HOME"):
        env["SOLARMON_HOME"] = str(s.home)
    return env


def solarmon_plist(s: Settings, python: str | None = None) -> dict:
    return {
        "Label": LABEL,
        "ProgramArguments": [python or sys.executable, "-m", "solarmon", "run", "--service"],
        "RunAtLoad": True,
        "KeepAlive": True,
        "ThrottleInterval": 10,  # at most one restart every 10 s
        "ProcessType": "Interactive",  # don't let macOS throttle it: it must catch a packet every second
        "WorkingDirectory": str(s.home),
        "EnvironmentVariables": _env(s),
        "StandardOutPath": str(s.log_dir / "service.out.log"),
        "StandardErrorPath": str(s.log_dir / "service.err.log"),
    }


def postgres_plist(s: Settings, inst: PgInstance) -> dict:
    return {
        "Label": PG_LABEL,
        "ProgramArguments": [inst._bin("postgres"), "-D", str(inst.data_dir)],
        "RunAtLoad": True,
        "KeepAlive": True,
        "ThrottleInterval": 10,
        "WorkingDirectory": str(s.home),
        "EnvironmentVariables": _env(s),
        "StandardOutPath": str(s.log_dir / "postgres.log"),
        "StandardErrorPath": str(s.log_dir / "postgres.log"),
    }


def _launchctl(*args: str, check: bool = True) -> subprocess.CompletedProcess:
    r = subprocess.run(["/bin/launchctl", *args], capture_output=True, text=True)
    if check and r.returncode != 0:
        raise ServiceError(f"launchctl {' '.join(args)} failed: {(r.stderr or r.stdout).strip()}")
    return r


def _domain() -> str:
    return f"gui/{os.getuid()}"


@dataclass
class AgentStatus:
    label: str
    installed: bool  # plist file present
    loaded: bool  # known to launchd
    pid: int | None = None
    state: str | None = None
    last_exit: str | None = None


def agent_status(label: str) -> AgentStatus:
    installed = plist_path(label).exists()
    r = _launchctl("print", f"{_domain()}/{label}", check=False)
    if r.returncode != 0:
        return AgentStatus(label, installed, False)
    pid = state = last_exit = None
    for line in r.stdout.splitlines():
        line = line.strip()
        if line.startswith("pid = "):
            pid = int(line.split("=", 1)[1])
        elif line.startswith("state = "):
            state = line.split("=", 1)[1].strip()
        elif line.startswith("last exit code = "):
            last_exit = line.split("=", 1)[1].strip()
    return AgentStatus(label, installed, True, pid, state, last_exit)


def under_launchd() -> bool:
    """True when this process is the `local.solarmon` agent."""
    return os.environ.get("XPC_SERVICE_NAME") == LABEL


def _write_plist(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "wb") as fh:
        plistlib.dump(data, fh)


def _wait_for_db(inst: PgInstance, timeout_s: float = 60) -> bool:
    import psycopg

    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            with psycopg.connect(**inst.conninfo(), connect_timeout=2):
                return True
        except psycopg.Error:
            time.sleep(1)
    return False


def install(s: Settings, say=print) -> None:
    inst = PgInstance.from_settings(s)
    if not inst.initialized:
        raise ServiceError("no database yet: run `solarmon db init` first")
    s.log_dir.mkdir(parents=True, exist_ok=True)

    # PostgreSQL: hand it over from pg_ctl to launchd
    pg = agent_status(PG_LABEL)
    if not pg.loaded:
        if inst.is_running():
            say("Stopping the database server so launchd can take it over…")
            inst.stop()
        _write_plist(plist_path(PG_LABEL), postgres_plist(s, inst))
        _launchctl("bootstrap", _domain(), str(plist_path(PG_LABEL)))
    say("Waiting for the database…")
    if not _wait_for_db(inst):
        raise ServiceError(f"the database didn't come up; see {s.log_dir / 'postgres.log'}")

    # SolarMon itself
    if agent_status(LABEL).loaded:
        _launchctl("bootout", f"{_domain()}/{LABEL}", check=False)
        time.sleep(1)
    _write_plist(plist_path(LABEL), solarmon_plist(s))
    _launchctl("bootstrap", _domain(), str(plist_path(LABEL)))
    say(f"Installed: {plist_path(PG_LABEL)}\n           {plist_path(LABEL)}")


def uninstall(say=print) -> None:
    for label in (LABEL, PG_LABEL):  # SolarMon first, so its last batch reaches the database
        if agent_status(label).loaded:
            _launchctl("bootout", f"{_domain()}/{label}", check=False)
            time.sleep(1)
        p = plist_path(label)
        if p.exists():
            p.unlink()
            say(f"Removed {p}")


def restart() -> None:
    if not agent_status(LABEL).loaded:
        raise ServiceError("the service isn't installed (run `solarmon service install`)")
    _launchctl("kickstart", "-k", f"{_domain()}/{LABEL}")
