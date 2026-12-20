"""Storage backends: where Storage's connections and schema come from.

Storage keeps every public method and writes one dialect of SQL: `?`
placeholders and statements both SQLite and PostgreSQL accept (`on conflict`,
`returning`, `cast(? as text)`). A backend owns how a connection is opened,
how the schema is brought up to date, and how a write transaction is
serialised.

- SqliteBackend (default): a file connection per call, WAL, `begin immediate`.
- PostgresBackend (YAPHUB_DB_BACKEND=postgres, issue #44): psycopg 3 with a
  small connection pool. Its connection adapter translates `?` to `%s` and
  returns rows that behave like sqlite3.Row (by name, by index, `dict(row)`).

Write ordering. Several invariants (the recovery queue limits, select-then-
insert of creation intents) are only safe because SQLite runs one write
transaction at a time. Postgres defaults to READ COMMITTED, where two
transactions can both pass a check. The Postgres backend keeps SQLite's
behaviour: every write transaction takes one transaction-scoped advisory
lock, either explicitly through `begin_write` (RecoveryStore.transaction,
before its first read) or automatically before its first write statement.
At YapHub's load (about one write a second) a global lock costs nothing; it
can be narrowed to per-guild keys later (#44, "Revisit").
"""

from __future__ import annotations

import functools
import os
import re
import sqlite3
import threading
from pathlib import Path

from migrations import POSTGRES_MIGRATIONS, SQLITE_MIGRATIONS, apply_migrations

# Storage calls run on asyncio.to_thread, so several can be in flight at once
# and SQLite serialises writers. Without a busy timeout a concurrent writer
# fails immediately with "database is locked" instead of waiting its turn.
SQLITE_BUSY_TIMEOUT_SECONDS = 5.0

SUPPORTED_BACKENDS = ("sqlite", "postgres")

# The one advisory-lock key every Postgres write transaction takes ("YapH").
POSTGRES_WRITE_LOCK_KEY = 0x59617048
POSTGRES_POOL_MIN_SIZE = 1
POSTGRES_POOL_MAX_SIZE = 5
POSTGRES_POOL_TIMEOUT_SECONDS = 30.0

_WRITE_STATEMENT = re.compile(r"^\s*(insert|update|delete|create|alter|drop)\b", re.IGNORECASE)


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

    def begin_write(self, connection: sqlite3.Connection) -> None:
        """Start a transaction that holds the write lock from its first read."""
        connection.execute("begin immediate")

    def initialize(self) -> list[int]:
        """Create the database if needed and apply pending migrations."""
        Path(os.path.dirname(self.database_path) or ".").mkdir(parents=True, exist_ok=True)
        connection = self.connect()
        try:
            return apply_migrations(connection, SQLITE_MIGRATIONS, begin=self.begin_write)
        finally:
            connection.close()

    def close(self) -> None:
        """Nothing to release: SQLite connections are opened per call."""


# --- PostgreSQL ---------------------------------------------------------------


@functools.lru_cache(maxsize=1024)
def to_pyformat(sql: str) -> str:
    """Translate `?` placeholders to psycopg's `%s`, escaping literal `%`.

    Characters inside single-quoted SQL strings are left alone apart from `%`,
    which psycopg also parses there.
    """
    out = []
    in_string = False
    for char in sql:
        if char == "'":
            in_string = not in_string
            out.append(char)
        elif char == "%":
            out.append("%%")
        elif char == "?" and not in_string:
            out.append("%s")
        else:
            out.append(char)
    return "".join(out)


class CompatRow:
    """A result row that reads like sqlite3.Row: row["name"], row[0],
    iteration over values, len(), keys() and dict(row)."""

    __slots__ = ("_names", "_index", "_values")

    def __init__(self, names, index, values):
        self._names = names
        self._index = index
        self._values = values

    def __getitem__(self, key):
        if isinstance(key, str):
            try:
                return self._values[self._index[key]]
            except KeyError:
                raise IndexError(f"No item with that key: {key!r}") from None
        return self._values[key]

    def keys(self):
        return list(self._names)

    def __iter__(self):
        return iter(self._values)

    def __len__(self):
        return len(self._values)

    def __eq__(self, other):
        if isinstance(other, CompatRow):
            return self._names == other._names and tuple(self._values) == tuple(other._values)
        return NotImplemented

    def __hash__(self):
        return hash((tuple(self._names), tuple(self._values)))

    def __repr__(self):
        return f"CompatRow({dict(zip(self._names, self._values, strict=True))!r})"


def compat_row_factory(cursor):
    description = cursor.description
    if description is None:
        return tuple
    names = tuple(column.name for column in description)
    index = {}
    for position, name in enumerate(names):
        index.setdefault(name, position)

    def make(values):
        return CompatRow(names, index, values)

    return make


class PostgresConnection:
    """A pooled psycopg connection with sqlite3.Connection's surface.

    `with connection:` commits on success and rolls back on error without
    closing (like sqlite3); `close()` returns the connection to the pool,
    discarding any uncommitted work.
    """

    def __init__(self, backend: PostgresBackend, raw) -> None:
        self._backend = backend
        self._raw = raw
        self._holds_write_lock = False

    def _take_write_lock(self) -> None:
        if not self._holds_write_lock:
            self._raw.execute("select pg_advisory_xact_lock(%s)", (POSTGRES_WRITE_LOCK_KEY,))
            self._holds_write_lock = True

    def execute(self, sql: str, parameters=()):
        if _WRITE_STATEMENT.match(sql):
            self._take_write_lock()
        if parameters:
            return self._raw.execute(to_pyformat(sql), tuple(parameters))
        return self._raw.execute(sql)

    def executemany(self, sql: str, seq_of_parameters):
        if _WRITE_STATEMENT.match(sql):
            self._take_write_lock()
        with self._raw.cursor() as cursor:
            cursor.executemany(to_pyformat(sql), [tuple(p) for p in seq_of_parameters])
            return cursor.rowcount

    def commit(self) -> None:
        self._raw.commit()
        self._holds_write_lock = False

    def rollback(self) -> None:
        self._raw.rollback()
        self._holds_write_lock = False

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback):
        if exc_type is None:
            self.commit()
        else:
            self.rollback()
        return False

    def close(self) -> None:
        if self._raw is None:
            return
        raw, self._raw = self._raw, None
        try:
            if not raw.closed:
                raw.rollback()
        finally:
            self._backend._release(raw)


class PostgresBackend:
    name = "postgres"

    def __init__(
        self,
        database_url: str,
        *,
        schema: str | None = None,
        min_size: int = POSTGRES_POOL_MIN_SIZE,
        max_size: int = POSTGRES_POOL_MAX_SIZE,
    ) -> None:
        if not database_url:
            raise ValueError("YAPHUB_DB_BACKEND=postgres needs DATABASE_URL")
        self._database_url = database_url
        self.schema = schema
        self._min_size = min_size
        self._max_size = max_size
        self._pool = None
        self._pool_lock = threading.Lock()

    def __repr__(self) -> str:  # never show the URL: it carries credentials
        return f"PostgresBackend(schema={self.schema!r})"

    def _ensure_pool(self):
        with self._pool_lock:
            if self._pool is None:
                from psycopg_pool import ConnectionPool

                kwargs = {"row_factory": compat_row_factory, "autocommit": False}
                if self.schema:
                    kwargs["options"] = f"-c search_path={self.schema}"
                pool = ConnectionPool(
                    self._database_url,
                    min_size=self._min_size,
                    max_size=self._max_size,
                    kwargs=kwargs,
                    timeout=POSTGRES_POOL_TIMEOUT_SECONDS,
                    name="yaphub",
                    open=False,
                )
                pool.open(wait=True, timeout=POSTGRES_POOL_TIMEOUT_SECONDS)
                self._pool = pool
            return self._pool

    def connect(self) -> PostgresConnection:
        return PostgresConnection(self, self._ensure_pool().getconn())

    def _release(self, raw) -> None:
        if self._pool is not None:
            self._pool.putconn(raw)

    def begin_write(self, connection: PostgresConnection) -> None:
        """Take the global write lock before the transaction's first read."""
        connection._take_write_lock()

    def initialize(self) -> list[int]:
        if self.schema:
            import psycopg

            with psycopg.connect(self._database_url, autocommit=True) as admin:
                admin.execute(f'create schema if not exists "{self.schema}"')
        connection = self.connect()
        try:
            return apply_migrations(connection, POSTGRES_MIGRATIONS, begin=self.begin_write)
        finally:
            connection.close()

    def close(self) -> None:
        with self._pool_lock:
            pool, self._pool = self._pool, None
        if pool is not None:
            pool.close()


def create_backend(name: str, database_path: str, database_url: str | None = None):
    """Build the backend YAPHUB_DB_BACKEND selects. Unknown names fail loudly."""
    normalized = (name or "sqlite").strip().lower()
    if normalized == "sqlite":
        return SqliteBackend(database_path)
    if normalized in ("postgres", "postgresql"):
        return PostgresBackend(database_url or "")
    raise ValueError(f"Unknown YAPHUB_DB_BACKEND {name!r}; supported: {', '.join(SUPPORTED_BACKENDS)}")
