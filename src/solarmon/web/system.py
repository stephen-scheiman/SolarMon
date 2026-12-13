"""The System screen: how SolarMon itself is doing (stream, devices, database, service, backups)."""

from __future__ import annotations

import platform
import shutil
import socket
from datetime import datetime, timezone
from pathlib import Path

import psycopg

from ..hub import KIND_NAMES
from .view import LiveState


def _iso(t: datetime | None) -> str | None:
    return t.isoformat() if t else None


def _machine() -> dict:
    """Which computer this server runs on, so the System page can say where its folders are."""
    name = socket.gethostname().split(".")[0]
    try:
        system = platform.freedesktop_os_release().get("PRETTY_NAME")
    except OSError:
        mac = platform.mac_ver()[0]
        system = f"macOS {mac}" if mac else f"{platform.system()} {platform.release()}"
    return {"name": name, "system": system}


def _short(path) -> str:
    """A path with the home folder written as ~, as people type it."""
    home, p = str(Path.home()), str(path)
    return "~" + p[len(home):] if p == home or p.startswith(home + "/") else p


async def system_info(live: LiveState, db: dict | None) -> dict:
    now = datetime.now(timezone.utc)
    s, hub, pipe = live.settings, live.hub, live.pipeline

    devices = []
    for d in sorted(hub.devices.values(), key=lambda d: d.port):
        devices.append({
            "port": d.port, "model": d.model, "kind": KIND_NAMES.get(d.latest.kind, d.model),
            "name": s.device_names.get(d.port), "online": d.online,
            "last_seen": _iso(d.last_seen), "age_s": round((now - d.last_seen).total_seconds(), 1),
        })

    ingestor = getattr(pipe, "ingestor", None)
    # Fed only by a collector: the stream and Modbus arrive through it, so the page shows them on its card
    via_collector = ingestor is not None and not s.udp_enabled
    info = {
        "now": _iso(now),
        "via_collector": via_collector,
        "stream": {
            "source_ip": hub.source_ip, "mac": hub.mac, "udp_port": s.udp_port,
            "packet_rate": round(hub.packet_rate(), 2), "data_packets": hub.data_packets,
            "ignored_packets": hub.ignored_packets, "decode_errors": hub.error_count,
            "last_packet_at": _iso(hub.last_packet_at),
            "age_s": round((now - hub.last_packet_at).total_seconds(), 1) if hub.last_packet_at else None,
        },
        "devices": devices,
        "modbus": None if live.modbus is None else {
            "enabled": True, "text": live.modbus.describe(now), "ok": live.modbus.fresh(now) is not None,
            "readings": live.modbus.stats.readings,
            "last_at": _iso(live.modbus.latest.ts) if getattr(live.modbus, "latest", None) else None,
            # the collector's own settings decide these; this server's don't apply
            "host": None if via_collector else s.modbus_host or hub.source_ip,
            "interval_s": None if via_collector else s.modbus_interval_s,
        },
        "collectors": ingestor.describe(now) if ingestor else None,
        "weather": pipe.weather.info() if getattr(pipe, "weather", None) else None,
        "weatherlink": pipe.weatherlink.info() if getattr(pipe, "weatherlink", None) else None,
        "site": None if s.site_latitude is None else {"latitude": s.site_latitude, "longitude": s.site_longitude},
        "backups": None,
        "database": None,
        "machine": _machine(),
        "storage": {"home": _short(s.home), "config": _short(s.config_file), "logs": _short(s.log_dir)},
    }
    try:
        du = shutil.disk_usage(s.home)
        info["storage"].update(disk_free_bytes=du.free, disk_total_bytes=du.total)
    except OSError:
        pass

    backup = getattr(pipe, "backup", None)
    if backup is not None:
        last = backup.stats.last
        info["backups"] = {
            "text": backup.describe(), "ok": not backup.stats.last_error, "folder": _short(s.backup_dir),
            "last_at": _iso(last.at) if last else None, "last_size": last.size if last else None,
            "count": backup.stats.count, "keep": s.backup_keep, "time": s.backup_time.strftime("%H:%M"),
        }

    if db is not None:
        writer, rollup = live.writer, getattr(pipe, "rollup", None)
        dbinfo = {
            "writer": writer.describe(now) if writer else None,
            "writer_ok": bool(writer and writer.stats.connected and not writer.stats.last_error),
            "spooled": writer.stats.spooled_lines if writer else 0,
            "rejected": writer.stats.rejected_batches if writer else 0,
            "rollups": rollup.describe() if rollup else None,
            "rollups_ok": bool(rollup and not rollup.stats.last_error),
            "full_detail_days": s.full_detail_days,
        }
        try:
            async with await psycopg.AsyncConnection.connect(**db, connect_timeout=5, autocommit=True) as conn:
                row = await (await conn.execute(
                    """
                    SELECT pg_database_size(current_database()),
                           (SELECT max(version) FROM schema_migrations),
                           (SELECT min(ts) FROM inverter_readings),
                           (SELECT min(minute) FROM inverter_1min),
                           (SELECT count(*) FROM pg_inherits i JOIN pg_class p ON p.oid = i.inhparent
                            JOIN pg_class c ON c.oid = i.inhrelid
                            WHERE p.relname = 'raw_packets'  -- days so far, not the ones created ahead
                              AND right(c.relname, 8) <= to_char(current_date, 'YYYYMMDD')),
                           (SELECT count(*) FROM generator_runs),
                           (SELECT count(*) FROM events),
                           current_setting('server_version')
                    """)).fetchone()
            size, version, detail_from, history_from, days, runs, events, server = row
            dbinfo.update(size_bytes=size, schema_version=version, detail_from=_iso(detail_from),
                          history_from=_iso(history_from), detail_days=days, generator_runs=runs,
                          events=events, server_version=server, reachable=True)
        except psycopg.Error as e:
            dbinfo.update(reachable=False, error=str(e).strip().splitlines()[0] if str(e).strip() else "unreachable")
        info["database"] = dbinfo
    return info
