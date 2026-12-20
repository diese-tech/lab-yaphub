"""Versioned schema migrations for the SQLite backend.

`schema_migrations` records which versions a database has applied, so each
migration runs exactly once per database. It replaces the
`pragma table_info` checks that used to run on every startup.

Adding a schema change:
  1. Append a `Migration` with the next version number to `SQLITE_MIGRATIONS`.
  2. Do NOT edit schema.sql. It is frozen as the version-1 baseline; a new
     column added there would collide with the migration that adds it.

Version 1 is special: it adopts databases created before versioning existed
(every production database today). It runs schema.sql (all `if not exists`)
and adds the columns older databases are missing, checking each first. That
check is the one place `pragma table_info` remains, and it runs once per
database. Every later migration is plain DDL inside a transaction.
"""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

logger = logging.getLogger("yaphub")

SCHEMA_PATH = Path(__file__).with_name("schema.sql")

CREATE_SCHEMA_MIGRATIONS = (
    "create table if not exists schema_migrations ("
    " version integer primary key,"
    " name text not null,"
    " applied_at text not null)"
)


@dataclass(frozen=True)
class Migration:
    version: int
    name: str
    apply: Callable[[sqlite3.Connection], None]
    # False only for a migration that cannot run inside one transaction
    # (executescript commits on its own). Such a migration must be idempotent:
    # a crash before its version is recorded means it runs again.
    transactional: bool = True


# Columns added to each table after it was first created, in the order they
# were introduced. Databases from before versioning may lack any of them.
_LEGACY_COLUMNS = (
    ("temp_vc_profiles", "default_user_limit", "integer"),
    ("temp_vc_profiles", "temp_name_template", "text"),
    ("active_temp_channels", "panel_message_id", "text"),
    ("active_temp_channels", "empty_since", "real"),
    ("guild_configs", "mod_log_channel_id", "text"),
)


def _baseline(connection: sqlite3.Connection) -> None:
    connection.executescript(SCHEMA_PATH.read_text(encoding="utf-8"))
    for table, column, column_type in _LEGACY_COLUMNS:
        existing = {row[1] for row in connection.execute(f"pragma table_info({table})")}
        if column not in existing:
            connection.execute(f"alter table {table} add column {column} {column_type}")


SQLITE_MIGRATIONS: tuple[Migration, ...] = (
    Migration(1, "baseline", _baseline, transactional=False),
)


def _is_applied(connection: sqlite3.Connection, version: int) -> bool:
    return connection.execute(
        "select 1 from schema_migrations where version = ?", (version,)
    ).fetchone() is not None


def _record(connection: sqlite3.Connection, migration: Migration) -> None:
    connection.execute(
        "insert into schema_migrations (version, name, applied_at) values (?, ?, ?)",
        (migration.version, migration.name, datetime.now(UTC).replace(microsecond=0).isoformat()),
    )


def apply_migrations(
    connection: sqlite3.Connection,
    migrations: Sequence[Migration] = SQLITE_MIGRATIONS,
) -> list[int]:
    """Apply every migration this database has not recorded. Returns the
    versions applied by this call.

    Each transactional migration and its version record commit together, and
    `begin immediate` makes a concurrent starter wait and then see the version
    as applied. A database that records a version newer than this code knows
    (a rollback to older code) is logged and left alone: migrations are
    additive, so older code keeps working against the newer schema.
    """
    _check_order(migrations)
    connection.execute(CREATE_SCHEMA_MIGRATIONS)
    connection.commit()

    applied = []
    for migration in migrations:
        if _is_applied(connection, migration.version):
            continue
        if migration.transactional:
            connection.execute("begin immediate")
            try:
                if _is_applied(connection, migration.version):
                    connection.rollback()
                    continue
                migration.apply(connection)
                _record(connection, migration)
                connection.commit()
            except BaseException:
                connection.rollback()
                raise
        else:
            migration.apply(connection)
            connection.execute("begin immediate")
            if not _is_applied(connection, migration.version):
                _record(connection, migration)
            connection.commit()
        applied.append(migration.version)
        logger.info("storage migration_applied version=%s name=%s", migration.version, migration.name)

    newest_known = migrations[-1].version if migrations else 0
    newest_recorded = connection.execute("select max(version) from schema_migrations").fetchone()[0] or 0
    if newest_recorded > newest_known:
        logger.warning(
            "storage schema_newer_than_code recorded_version=%s code_version=%s",
            newest_recorded, newest_known,
        )
    return applied


def _check_order(migrations: Sequence[Migration]) -> None:
    versions = [migration.version for migration in migrations]
    if versions != list(range(1, len(versions) + 1)):
        raise ValueError(f"migration versions must be 1..N with no gaps, got {versions}")
