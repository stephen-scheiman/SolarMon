"""Load recent state from the database into the live hub at start-up, so a restart
doesn't begin with an empty event list, empty daily battery values, or "new device" events."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import psycopg

from ..hub import AccumulatedValue, Event, Hub

RECENT_EVENTS = timedelta(hours=24)


def seed_hub(hub: Hub, conninfo: dict, now: datetime | None = None) -> dict[str, int]:
    """Returns counts of what was loaded. Raises psycopg.Error if the database is unreachable."""
    now = now or datetime.now(timezone.utc)
    with psycopg.connect(**conninfo, connect_timeout=5) as conn:
        hub.known_devices = dict(conn.execute("SELECT port, device_type FROM devices").fetchall())

        rows = conn.execute(
            "SELECT ts, port, kind, description, severity FROM events WHERE ts >= %s ORDER BY ts DESC, id DESC LIMIT %s",
            (now - RECENT_EVENTS, hub.max_events),
        ).fetchall()
        hub.events.extend(Event(ts, port, kind, desc, sev) for ts, port, kind, desc, sev in reversed(rows))

        daily = conn.execute(
            "SELECT port, metric, label, value, unit, updated_at FROM battery_monitor_daily WHERE day = current_date"
        ).fetchall()
        for port, metric, label, value, unit, updated_at in daily:
            hub.fndc_values.setdefault(port, {})[metric] = AccumulatedValue(label, float(value), unit, updated_at)

    return {"devices": len(hub.known_devices), "events": len(rows), "battery_values": len(daily)}


def try_seed_hub(hub: Hub, conninfo: dict) -> dict[str, int] | None:
    try:
        return seed_hub(hub, conninfo)
    except psycopg.Error:
        return None
