"""Settings: defaults, overridden by $SOLARMON_HOME/config.toml, then environment variables."""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass
from pathlib import Path

DEFAULT_HOME = Path.home() / "Library" / "Application Support" / "SolarMon"


@dataclass
class Settings:
    home: Path = DEFAULT_HOME  # must NOT be inside iCloud Drive (holds the DB from M2)
    udp_bind: str = "0.0.0.0"
    udp_port: int = 57027
    stale_after_s: float = 10.0

    @property
    def raw_dir(self) -> Path:
        return self.home / "raw"

    @property
    def config_file(self) -> Path:
        return self.home / "config.toml"


def load_settings() -> Settings:
    s = Settings(home=Path(os.environ.get("SOLARMON_HOME", DEFAULT_HOME)).expanduser())
    if s.config_file.exists():
        data = tomllib.loads(s.config_file.read_text())
        udp = data.get("udp", {})
        s.udp_bind = udp.get("bind", s.udp_bind)
        s.udp_port = int(udp.get("port", s.udp_port))
        s.stale_after_s = float(data.get("stale_after_s", s.stale_after_s))
    if "SOLARMON_UDP_PORT" in os.environ:
        s.udp_port = int(os.environ["SOLARMON_UDP_PORT"])
    return s
