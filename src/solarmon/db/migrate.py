"""Schema migrations (numbered SQL files in db/migrations/) and reference-data sync."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

import psycopg

from ..decoder import tables as t

MIGRATIONS_DIR = Path(__file__).parent / "migrations"
_NAME_RE = re.compile(r"^(\d{3})_([\w-]+)\.sql$")


@dataclass
class Migration:
    version: int
    name: str
    path: Path


def available_migrations() -> list[Migration]:
    out = []
    for p in sorted(MIGRATIONS_DIR.glob("*.sql")):
        m = _NAME_RE.match(p.name)
        if not m:
            raise RuntimeError(f"bad migration file name: {p.name}")
        out.append(Migration(int(m.group(1)), m.group(2), p))
    versions = [m.version for m in out]
    if len(set(versions)) != len(versions):
        raise RuntimeError("duplicate migration version numbers")
    return out


def _ensure_table(conn: psycopg.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS schema_migrations (
            version     integer      PRIMARY KEY,
            name        text         NOT NULL,
            applied_at  timestamptz  NOT NULL DEFAULT now()
        )
        """
    )


def current_version(conn: psycopg.Connection) -> int:
    if conn.execute("SELECT to_regclass('schema_migrations')").fetchone()[0] is None:
        return 0
    return conn.execute("SELECT coalesce(max(version), 0) FROM schema_migrations").fetchone()[0]


def migrate(conn: psycopg.Connection) -> list[Migration]:
    """Apply pending migrations, each in its own transaction, then refresh reference data."""
    with conn.transaction():
        _ensure_table(conn)
    applied = []
    done = {r[0] for r in conn.execute("SELECT version FROM schema_migrations")}
    for m in available_migrations():
        if m.version in done:
            continue
        with conn.transaction():
            conn.execute(m.path.read_text())
            conn.execute("INSERT INTO schema_migrations (version, name) VALUES (%s, %s)", (m.version, m.name))
        applied.append(m)
    sync_reference_data(conn)
    return applied


REFERENCE_TABLES: dict[str, dict[int, str]] = {
    "device_type": t.DEVICE_MODELS,
    "fx_operating_mode": t.FX_OPERATING_MODES,
    "radian_operating_mode": t.RADIAN_OPERATING_MODES,
    "ac_mode": t.AC_MODES,
    "fx_error": t.FX_ERRORS,
    "radian_error": t.RADIAN_ERRORS,
    "fx_warning": t.FX_WARNINGS,
    "radian_warning": t.RADIAN_WARNINGS,
    "cc_aux_mode": t.CC_AUX_MODES,
    "cc_error": t.CC_ERRORS,
    "cc_charger_mode": t.CC_CHARGER_MODES,
    "fndc_extra_data": {k: v[1] for k, v in t.FNDC_EXTRA_DATA.items()},
}


def sync_reference_data(conn: psycopg.Connection) -> None:
    rows = [(cat, code, label) for cat, table in REFERENCE_TABLES.items() for code, label in table.items()]
    with conn.transaction():
        conn.execute("DELETE FROM code_labels")
        with conn.cursor() as cur:
            cur.executemany("INSERT INTO code_labels (category, code, label) VALUES (%s, %s, %s)", rows)


def sync_device_names(conn: psycopg.Connection, names: dict[int, str]) -> None:
    """Make devices.name match config.toml [devices]."""
    with conn.transaction():
        conn.execute("UPDATE devices SET name = NULL WHERE name IS NOT NULL AND NOT (port = ANY(%s))", (list(names),))
        with conn.cursor() as cur:
            cur.executemany("UPDATE devices SET name = %s WHERE port = %s", [(n, p) for p, n in names.items()])
