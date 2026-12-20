"""Storage backends: where Storage's connections and schema come from.

Storage keeps every public method. A backend owns how a connection is
opened and how the schema is brought up to date. SQLite is the only backend
and the default. A PostgreSQL backend is planned behind the same
YAPHUB_DB_BACKEND setting (issue #44, PR B); until it exists, selecting it
fails at startup instead of silently falling back to SQLite.
"""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path

from migrations import apply_migrations

# Storage calls run on asyncio.to_thread, so several can be in flight at once
# and SQLite serialises writers. Without a busy timeout a concurrent writer
# fails immediately with "database is locked" instead of waiting its turn.
SQLITE_BUSY_TIMEOUT_SECONDS = 5.0

SUPPORTED_BACKENDS = ("sqlite",)


class SqliteBackend:
    name = "sqlite"

    def __init__(self, database_path: str) -> None:
        self.database_path = database_path

    def connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.database_path, timeout=SQLITE_BUSY_TIMEOUT_SECONDS)
        connection.row_factory = sqlite3.Row
        # WAL lets the reconcile pass read while a voice event writes, instead
        # of the two blocking each other. `with connection:` commits but does
        # not close, so every caller wraps this in contextlib.closing.
        connection.execute("pragma journal_mode = wal")
        connection.execute("pragma foreign_keys = on")
        return connection

    def initialize(self) -> list[int]:
        """Create the database if needed and apply pending migrations."""
        Path(os.path.dirname(self.database_path) or ".").mkdir(parents=True, exist_ok=True)
        connection = self.connect()
        try:
            return apply_migrations(connection)
        finally:
            connection.close()


def create_backend(name: str, database_path: str) -> SqliteBackend:
    """Build the backend YAPHUB_DB_BACKEND selects. Unknown names fail loudly."""
    normalized = (name or "sqlite").strip().lower()
    if normalized == "sqlite":
        return SqliteBackend(database_path)
    if normalized in ("postgres", "postgresql"):
        raise ValueError(
            "YAPHUB_DB_BACKEND=postgres is not available yet (issue #44, PR B). "
            "Unset it or set it to 'sqlite'."
        )
    raise ValueError(f"Unknown YAPHUB_DB_BACKEND {name!r}; supported: {', '.join(SUPPORTED_BACKENDS)}")
