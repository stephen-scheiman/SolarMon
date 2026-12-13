"""Run SolarMon in the background: launchd agents on macOS, systemd user units on Linux.

Roles:

* **server** (default): the database plus `solarmon run --service` (receives the UDP stream
  and/or collector batches, stores, serves the dashboard).
  - macOS: `local.solarmon.postgres` + `local.solarmon` in ~/Library/LaunchAgents
  - Linux: `solarmon-postgres.service` + `solarmon.service` in ~/.config/systemd/user
* **edge**: the collector only, `solarmon edge --service` (Raspberry Pi at home).
  - macOS: `local.solarmon.edge` · Linux: `solarmon-edge.service`

The database runs in the foreground under the service manager, which restarts it if it
exits. On macOS agents start at login; on Linux user units start at boot once lingering
is enabled (`sudo loginctl enable-linger $USER`).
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
EDGE_LABEL = "local.solarmon.edge"
AGENTS_DIR = Path.home() / "Library" / "LaunchAgents"
UNITS_DIR = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "systemd" / "user"
UNIT = {LABEL: "solarmon.service", PG_LABEL: "solarmon-postgres.service", EDGE_LABEL: "solarmon-edge.service"}
PATH = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
LINUX = sys.platform.startswith("linux")


class ServiceError(Exception):
    pass


def labels_for(role: str) -> list[str]:
    if role == "edge":
        return [EDGE_LABEL]
    if role == "server":
        return [PG_LABEL, LABEL]
    raise ServiceError(f"unknown role {role!r} (server or edge)")


def _env(s: Settings, linux: bool = LINUX) -> dict:
    # macOS: postgres refuses to start ("postmaster became multithreaded") without a valid LC_ALL
    loc = "C.UTF-8" if linux else "en_US.UTF-8"
    env = {"LC_ALL": loc, "LANG": loc, "PATH": PATH}
    if os.environ.get("SOLARMON_HOME"):
        env["SOLARMON_HOME"] = str(s.home)
    return env


def _args(role: str, python: str | None) -> list[str]:
    cmd = ["edge", "--service"] if role == "edge" else ["run", "--service"]
    return [python or sys.executable, "-m", "solarmon", *cmd]


# ------------------------------------------------------------------ launchd
def plist_path(label: str, agents_dir: Path = AGENTS_DIR) -> Path:
    return agents_dir / f"{label}.plist"


def solarmon_plist(s: Settings, python: str | None = None, role: str = "server") -> dict:
    return {
        "Label": EDGE_LABEL if role == "edge" else LABEL,
        "ProgramArguments": _args(role, python),
        "RunAtLoad": True,
        "KeepAlive": True,
        "ThrottleInterval": 10,  # at most one restart every 10 s
        "ProcessType": "Interactive",  # don't let macOS throttle it: it must catch a packet every second
        "WorkingDirectory": str(s.home),
        "EnvironmentVariables": _env(s, linux=False),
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
        "EnvironmentVariables": _env(s, linux=False),
        "StandardOutPath": str(s.log_dir / "postgres.log"),
        "StandardErrorPath": str(s.log_dir / "postgres.log"),
    }


# ------------------------------------------------------------------ systemd
def unit_path(label: str, units_dir: Path = UNITS_DIR) -> Path:
    return units_dir / UNIT[label]


def _quote(v: str) -> str:
    return f'"{v}"' if " " in v else v


def _env_lines(s: Settings) -> str:
    return "".join(f"Environment={k}={v}\n" for k, v in _env(s, linux=True).items())


def solarmon_unit(s: Settings, python: str | None = None, role: str = "server") -> str:
    if role == "edge":
        desc, deps = "SolarMon collector (edge)", ""
    else:
        desc, deps = "SolarMon server", f"Wants={UNIT[PG_LABEL]}\nAfter={UNIT[PG_LABEL]}\n"
    exec_start = " ".join(_quote(a) for a in _args(role, python))
    return (
        f"[Unit]\nDescription={desc}\nWants=network-online.target\nAfter=network-online.target\n{deps}\n"
        f"[Service]\nExecStart={exec_start}\nWorkingDirectory={_quote(str(s.home))}\n{_env_lines(s)}"
        "Restart=always\nRestartSec=10\n\n[Install]\nWantedBy=default.target\n"
    )


def postgres_unit(s: Settings, inst: PgInstance) -> str:
    return (
        "[Unit]\nDescription=SolarMon database (PostgreSQL)\n\n"
        f"[Service]\nExecStartPre=/bin/mkdir -p {_quote(str(inst.socket_dir))}\n"
        f"ExecStart={_quote(inst._bin('postgres'))} -D {_quote(str(inst.data_dir))}\n"
        f"WorkingDirectory={_quote(str(s.home))}\n{_env_lines(s)}"
        "KillSignal=SIGINT\nTimeoutStopSec=60\n"  # SIGINT = PostgreSQL's fast shutdown
        "Restart=always\nRestartSec=10\n\n[Install]\nWantedBy=default.target\n"
    )


# ---------------------------------------------------------------- commands
def _run(*args: str, check: bool = True) -> subprocess.CompletedProcess:
    r = subprocess.run(list(args), capture_output=True, text=True)
    if check and r.returncode != 0:
        raise ServiceError(f"{' '.join(args)} failed: {(r.stderr or r.stdout).strip()}")
    return r


def _domain() -> str:
    return f"gui/{os.getuid()}"


@dataclass
class AgentStatus:
    label: str
    installed: bool  # plist / unit file present
    loaded: bool  # known to launchd / active in systemd
    pid: int | None = None
    state: str | None = None
    last_exit: str | None = None

    @property
    def name(self) -> str:
        return UNIT[self.label] if LINUX else self.label


def agent_status(label: str) -> AgentStatus:
    if LINUX:
        installed = unit_path(label).exists()
        r = _run("systemctl", "--user", "show", UNIT[label], "-p", "ActiveState,SubState,MainPID,ExecMainStatus",
                 check=False)
        props = dict(line.split("=", 1) for line in r.stdout.splitlines() if "=" in line)
        active = props.get("ActiveState") in ("active", "activating", "reloading")
        pid = int(props.get("MainPID", "0") or 0) or None
        return AgentStatus(label, installed, active, pid, f"{props.get('ActiveState')} ({props.get('SubState')})",
                           props.get("ExecMainStatus"))
    installed = plist_path(label).exists()
    r = _run("/bin/launchctl", "print", f"{_domain()}/{label}", check=False)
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


def manages_database(inst: PgInstance) -> bool:
    """Is the installed database service running *this* cluster (same data folder)?"""
    if not agent_status(PG_LABEL).loaded:
        return False
    path = unit_path(PG_LABEL) if LINUX else plist_path(PG_LABEL)
    try:
        text = path.read_text() if LINUX else " ".join(plistlib.loads(path.read_bytes())["ProgramArguments"])
    except (OSError, KeyError, ValueError, plistlib.InvalidFileException):
        return True  # can't tell: assume it does, which is the safe answer
    return str(inst.data_dir) in text


def under_service_manager() -> bool:
    """True when this process was started by launchd (one of our agents) or by systemd."""
    return os.environ.get("XPC_SERVICE_NAME") in (LABEL, EDGE_LABEL) or bool(os.environ.get("INVOCATION_ID"))


under_launchd = under_service_manager  # older name, still used by tests


def _write(path: Path, data) -> None:
    """Write a unit or plist so that a power cut leaves the old file or the new one, never an
    empty one (systemd treats an empty unit as masked, so the service wouldn't start at boot)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp")
    with open(tmp, "wb") as fh:
        if isinstance(data, dict):
            plistlib.dump(data, fh)
        else:
            fh.write(data.encode())
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)
    dir_fd = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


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


def _start(label: str, content) -> None:
    if LINUX:
        _write(unit_path(label), content)
        _run("systemctl", "--user", "daemon-reload")
        _run("systemctl", "--user", "enable", UNIT[label])
        _run("systemctl", "--user", "restart", UNIT[label])
    else:
        if agent_status(label).loaded:
            _run("/bin/launchctl", "bootout", f"{_domain()}/{label}", check=False)
            time.sleep(1)
        _write(plist_path(label), content)
        _run("/bin/launchctl", "bootstrap", _domain(), str(plist_path(label)))


def install(s: Settings, role: str = "server", say=print) -> None:
    s.log_dir.mkdir(parents=True, exist_ok=True)
    if role == "edge":
        if not s.edge_server_url or not s.edge_token:
            raise ServiceError("set [edge] server_url and token in config.toml first (see config.example.toml)")
        _start(EDGE_LABEL, solarmon_unit(s, role="edge") if LINUX else solarmon_plist(s, role="edge"))
    elif role == "server":
        inst = PgInstance.from_settings(s)
        if not inst.initialized:
            raise ServiceError("no database yet: run `solarmon db init` first")
        if not agent_status(PG_LABEL).loaded:
            if inst.is_running():
                say("Stopping the database server so the service manager can take it over…")
                inst.stop()
            _start(PG_LABEL, postgres_unit(s, inst) if LINUX else postgres_plist(s, inst))
        say("Waiting for the database…")
        if not _wait_for_db(inst):
            hint = " or `journalctl --user -u solarmon-postgres`" if LINUX else ""
            raise ServiceError(f"the database didn't come up; see {s.log_dir / 'postgres.log'}{hint}")
        _start(LABEL, solarmon_unit(s) if LINUX else solarmon_plist(s))
    else:
        labels_for(role)  # raises for an unknown role
    for label in labels_for(role):
        say(f"Installed: {unit_path(label) if LINUX else plist_path(label)}")
    if LINUX and not _lingering():
        say("To start at boot without logging in, run once:  sudo loginctl enable-linger $USER")


def _lingering() -> bool:
    r = _run("loginctl", "show-user", os.environ.get("USER", ""), "-p", "Linger", check=False)
    return "Linger=yes" in r.stdout


def installed_labels() -> list[str]:
    return [lab for lab in (PG_LABEL, LABEL, EDGE_LABEL)
            if (unit_path(lab) if LINUX else plist_path(lab)).exists() or agent_status(lab).loaded]


def uninstall(say=print) -> None:
    for label in (EDGE_LABEL, LABEL, PG_LABEL):  # SolarMon before the database, so its last batch lands
        path = unit_path(label) if LINUX else plist_path(label)
        if LINUX:
            if path.exists():
                _run("systemctl", "--user", "disable", "--now", UNIT[label], check=False)
        elif agent_status(label).loaded:
            _run("/bin/launchctl", "bootout", f"{_domain()}/{label}", check=False)
            time.sleep(1)
        if path.exists():
            path.unlink()
            say(f"Removed {path}")
    if LINUX:
        _run("systemctl", "--user", "daemon-reload", check=False)


def restart() -> None:
    labels = [lab for lab in (LABEL, EDGE_LABEL) if agent_status(lab).loaded]
    if not labels:
        raise ServiceError("no SolarMon service is running (run `solarmon service install`)")
    for label in labels:
        if LINUX:
            _run("systemctl", "--user", "restart", UNIT[label])
        else:
            _run("/bin/launchctl", "kickstart", "-k", f"{_domain()}/{label}")
