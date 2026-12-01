"""Settings: defaults, overridden by $SOLARMON_HOME/config.toml, then environment variables.

Installation facts (device names, shunt roles, battery size) live in config.toml, not in
code. See config.example.toml in the repository.
"""

from __future__ import annotations

import os
import sys
import tomllib
from dataclasses import dataclass, field
from datetime import time
from pathlib import Path

# macOS: ~/Library/Application Support/SolarMon; Linux (Raspberry Pi, cloud server): ~/.local/share/solarmon
DEFAULT_HOME = (
    Path.home() / "Library" / "Application Support" / "SolarMon" if sys.platform == "darwin"
    else Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share") / "solarmon"
)
UNUSED = {"", "unused", "none", "off"}


@dataclass
class Settings:
    home: Path = DEFAULT_HOME  # must NOT be inside iCloud Drive (holds the database)
    udp_bind: str = "0.0.0.0"
    udp_enabled: bool = True  # False on a cloud server fed by a collector
    udp_port: int = 57027
    stale_after_s: float = 30.0  # shorter gaps (the MATE3s's brief network drops) are ignored
    # Installation
    device_names: dict[int, str] = field(default_factory=dict)  # HUB port -> name
    shunt_labels: dict[str, str | None] = field(
        default_factory=lambda: {"A": "Shunt A", "B": "Shunt B", "C": "Shunt C"}
    )  # None = unused (hidden)
    battery_shunt: str | None = None  # which shunt measures net battery current
    battery_capacity_ah: float | None = None
    battery_chemistry: str | None = None
    has_temperature_sensor: bool = True  # False: ignore the FNDC's battery temperature
    has_grid: bool = True  # False: off-grid; the only AC source is a generator
    generator_auto_start_relay: bool = False  # True: the Radian's relay output starts the generator (AGS)
    keep_awake: bool = True  # macOS: stop the Mac idle-sleeping while `solarmon run` is running
    # Storage
    full_detail_days: int = 30
    db_port: int = 5433  # names the Unix socket; TCP is off
    db_name: str = "solarmon"
    pg_bin_dir: Path | None = None  # None = find PostgreSQL on PATH / Homebrew
    db_flush_interval_s: float = 5.0
    # Dashboard
    web_bind: str = "127.0.0.1"  # this Mac only; mobile access is a later iteration
    web_port: int = 8080
    # Modbus/TCP (read-only) for values the UDP stream lacks: generator frequency, inverter temperatures
    backup_time: time = time(3, 30)  # nightly backup at or after this local time
    backup_keep: int = 14  # newest dumps to keep
    modbus_enabled: bool = False
    ingest_tokens: dict[str, str] = field(default_factory=dict)  # server: collector name -> token
    edge_server_url: str | None = None  # collector: where to send, e.g. http://solarmon-cloud:8080
    edge_token: str | None = None
    edge_name: str = "pi"
    edge_batch_interval_s: float = 2.0
    edge_max_batch: int = 1000
    modbus_host: str | None = None  # None: the address the UDP stream comes from
    modbus_port: int = 502
    modbus_unit: int = 1
    modbus_interval_s: float = 5.0
    # Site and weather (milestone 7)
    site_latitude: float | None = None  # degrees north; None = no weather fetching
    site_longitude: float | None = None  # degrees east (west is negative)
    weather_open_meteo: bool = True  # modeled sunlight from Open-Meteo once the site is set
    weatherlink_api_key: str | None = None  # WeatherLink v2 API key and secret (config.toml only, never git)
    weatherlink_api_secret: str | None = None
    weatherlink_station_id: int | None = None  # None: the station nearest [site] (or the only one)
    weatherlink_backfill_days: int = 92  # how far back the first fetch reaches (bounded by SolarMon's history)

    @property
    def raw_dir(self) -> Path:
        return self.home / "raw"

    @property
    def pg_data_dir(self) -> Path:
        return self.home / "pgdata"

    @property
    def pg_socket_dir(self) -> Path:
        return self.home / "run"

    @property
    def log_dir(self) -> Path:
        return self.home / "logs"

    @property
    def spool_file(self) -> Path:
        return self.home / "spool" / "pending.jsonl"

    @property
    def backup_dir(self) -> Path:
        return self.home / "backups"

    @property
    def config_file(self) -> Path:
        return self.home / "config.toml"


def apply_config(s: Settings, data: dict) -> Settings:
    """Apply a parsed config.toml to settings."""
    udp = data.get("udp", {})
    s.udp_bind = udp.get("bind", s.udp_bind)
    s.udp_port = int(udp.get("port", s.udp_port))
    s.udp_enabled = bool(udp.get("enabled", s.udp_enabled))
    s.stale_after_s = float(data.get("stale_after_s", s.stale_after_s))

    s.device_names = {int(port): str(name) for port, name in data.get("devices", {}).items()}

    shunts = data.get("shunts", {})
    for key in "ABC":
        if key in shunts:
            label = str(shunts[key]).strip()
            s.shunt_labels[key] = None if label.lower() in UNUSED else label
    battery = data.get("battery", {})
    s.battery_shunt = battery.get("shunt", s.battery_shunt)
    if s.battery_shunt is not None:
        s.battery_shunt = str(s.battery_shunt).upper()
        if s.battery_shunt not in "ABC" or len(s.battery_shunt) != 1:
            raise ValueError(f"[battery] shunt must be A, B or C, not {battery['shunt']!r}")
    if "capacity_ah" in battery:
        s.battery_capacity_ah = float(battery["capacity_ah"])
    s.battery_chemistry = battery.get("chemistry", s.battery_chemistry)
    s.has_temperature_sensor = bool(battery.get("temperature_sensor", s.has_temperature_sensor))

    s.has_grid = bool(data.get("system", {}).get("grid", s.has_grid))
    s.keep_awake = bool(data.get("system", {}).get("keep_awake", s.keep_awake))
    s.generator_auto_start_relay = bool(
        data.get("system", {}).get("generator_auto_start_relay", s.generator_auto_start_relay)
    )

    s.full_detail_days = int(data.get("storage", {}).get("full_detail_days", s.full_detail_days))

    db = data.get("database", {})
    s.db_port = int(db.get("port", s.db_port))
    s.db_name = str(db.get("name", s.db_name))
    if "bin_dir" in db:
        s.pg_bin_dir = Path(db["bin_dir"]).expanduser()
    s.db_flush_interval_s = float(db.get("flush_interval_s", s.db_flush_interval_s))

    web = data.get("web", {})
    s.web_bind = str(web.get("bind", s.web_bind))
    s.web_port = int(web.get("port", s.web_port))

    bk = data.get("backup", {})
    if "time" in bk:
        h, m = str(bk["time"]).split(":")
        s.backup_time = time(int(h), int(m))
    s.backup_keep = int(bk.get("keep", s.backup_keep))

    s.ingest_tokens = {str(k): str(v) for k, v in data.get("ingest", {}).get("tokens", {}).items()}
    edge = data.get("edge", {})
    s.edge_server_url = str(edge["server_url"]).rstrip("/") if edge.get("server_url") else s.edge_server_url
    s.edge_token = str(edge["token"]) if edge.get("token") else s.edge_token
    s.edge_name = str(edge.get("name", s.edge_name))
    s.edge_batch_interval_s = float(edge.get("batch_interval_s", s.edge_batch_interval_s))
    s.edge_max_batch = int(edge.get("max_batch", s.edge_max_batch))

    mb = data.get("modbus", {})
    s.modbus_enabled = bool(mb.get("enabled", s.modbus_enabled))
    s.modbus_host = str(mb["host"]) if mb.get("host") else s.modbus_host
    s.modbus_port = int(mb.get("port", s.modbus_port))
    s.modbus_unit = int(mb.get("unit", s.modbus_unit))
    s.modbus_interval_s = float(mb.get("interval_s", s.modbus_interval_s))

    site = data.get("site", {})
    if "latitude" in site or "longitude" in site:
        lat, lon = float(site["latitude"]), float(site["longitude"])
        if not (-90 <= lat <= 90 and -180 <= lon <= 180):
            raise ValueError(f"[site] latitude/longitude out of range: {lat}, {lon}")
        s.site_latitude, s.site_longitude = lat, lon
    s.weather_open_meteo = bool(data.get("weather", {}).get("open_meteo", s.weather_open_meteo))
    wl = data.get("weatherlink", {})
    s.weatherlink_api_key = str(wl["api_key"]).strip() if wl.get("api_key") else s.weatherlink_api_key
    s.weatherlink_api_secret = str(wl["api_secret"]).strip() if wl.get("api_secret") else s.weatherlink_api_secret
    if wl.get("station_id"):
        s.weatherlink_station_id = int(wl["station_id"])
    s.weatherlink_backfill_days = int(wl.get("backfill_days", s.weatherlink_backfill_days))
    return s


def load_settings() -> Settings:
    s = Settings(home=Path(os.environ.get("SOLARMON_HOME", DEFAULT_HOME)).expanduser())
    if s.config_file.exists():
        apply_config(s, tomllib.loads(s.config_file.read_text()))
    if "SOLARMON_UDP_PORT" in os.environ:
        s.udp_port = int(os.environ["SOLARMON_UDP_PORT"])
    return s
