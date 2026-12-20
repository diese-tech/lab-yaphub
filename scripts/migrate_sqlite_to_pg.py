"""Copy YapHub's data from a verified SQLite backup into PostgreSQL (#44, PR C).

Safe by default:
- **Dry run unless --execute.** Without it, nothing is written anywhere: the
  source is verified, the target is inspected read-only, and the plan is
  printed.
- **A backup file, never the live database.** It refuses the configured live
  path (YAPHUB_DB_PATH / YAPHUB_DATA_DIR) and any file with a non-empty `-wal`
  beside it, opens the source read-only, and requires `pragma integrity_check`
  to return ok. Make the backup first (see #44's cutover steps).
- **An empty target only.** It refuses if any YapHub table in the target
  already has rows, checked again under the write lock just before copying.
- **All or nothing.** Every table is copied in one transaction. Row counts and
  a SHA-256 checksum per table are compared between the source and what the
  target returns, and the transaction commits only if every table matches.
- **No secrets printed.** DATABASE_URL is read from the environment and never
  echoed; driver errors are reduced to their class and SQLSTATE.

Run through a Railway tunnel, as with scripts/pg_check.py:

    railway connect Postgres --tunnel-only            # terminal 1; prints a local port
    railway run --service Postgres python scripts/migrate_sqlite_to_pg.py \\
        --source ./yaphub-backup.sqlite3 --host 127.0.0.1 --port <port>            # dry run
    ... same command with --execute                                               # copy

`--schema NAME` copies into that schema instead of the default `public`, for
the rehearsal step (a scratch schema, not the production target).
"""

from __future__ import annotations

import argparse
import hashlib
import os
import sqlite3
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from migrations import POSTGRES_MIGRATIONS, SQLITE_MIGRATIONS  # noqa: E402

EXIT_OK = 0
EXIT_USAGE = 2
EXIT_SOURCE = 3
EXIT_TARGET = 4
EXIT_VERIFY = 5
EXIT_ERROR = 6

BOOKKEEPING_TABLES = {"schema_migrations"}
BATCH_SIZE = 500


class Refused(Exception):
    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code


def _redacted(error: BaseException) -> str:
    sqlstate = getattr(error, "sqlstate", None)
    return type(error).__name__ + (f" sqlstate={sqlstate}" if sqlstate else "")


# --- canonical rows and checksums ---------------------------------------------


def canonical_value(value):
    """One representation per value, whichever database returned it."""
    if value is None:
        return "N"
    if isinstance(value, bool):
        raise TypeError("unexpected boolean")
    if isinstance(value, int):
        return f"i{value}"
    if isinstance(value, float):
        return f"f{value!r}"
    if isinstance(value, str):
        return "s" + value
    if isinstance(value, bytes | bytearray | memoryview):
        return "b" + bytes(value).hex()
    raise TypeError(f"unexpected value type {type(value).__name__}")


def table_checksum(columns: list[str], rows) -> tuple[int, str]:
    """Row count and an order-independent SHA-256 over the rows' values."""
    lines = sorted(
        "\x1f".join(canonical_value(value) for value in row)
        for row in rows
    )
    digest = hashlib.sha256()
    digest.update("\x1e".join(columns).encode())
    for line in lines:
        digest.update(b"\x1d")
        digest.update(line.encode())
    return len(lines), digest.hexdigest()


# --- source -------------------------------------------------------------------


def _live_database_path() -> Path:
    data_dir = os.getenv("YAPHUB_DATA_DIR", "data")
    return Path(os.getenv("YAPHUB_DB_PATH", os.path.join(data_dir, "yaphub.sqlite3")))


def open_source(path: Path) -> sqlite3.Connection:
    if not path.is_file():
        raise Refused(EXIT_SOURCE, f"source not found: {path}")
    if path.resolve() == _live_database_path().resolve():
        raise Refused(EXIT_SOURCE, "source is the live database; copy from a verified backup instead")
    wal = Path(str(path) + "-wal")
    if wal.exists() and wal.stat().st_size > 0:
        raise Refused(EXIT_SOURCE, "source has a non-empty -wal file, so it looks live; use a backup")

    connection = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
    if connection.execute("pragma integrity_check").fetchone()[0] != "ok":
        connection.close()
        raise Refused(EXIT_SOURCE, "source failed pragma integrity_check")
    try:
        version = connection.execute("select max(version) from schema_migrations").fetchone()[0]
    except sqlite3.OperationalError:
        version = None
    expected = SQLITE_MIGRATIONS[-1].version
    if version != expected:
        connection.close()
        raise Refused(EXIT_SOURCE, f"source schema version is {version}, expected {expected}; "
                                   "start the current bot on it once (or back up a current database)")
    return connection


def source_tables(connection: sqlite3.Connection) -> dict[str, list[str]]:
    names = [row[0] for row in connection.execute(
        "select name from sqlite_master where type = 'table' and name not like 'sqlite\\_%' escape '\\' "
        "order by name")]
    return {
        name: [row[1] for row in connection.execute(f'pragma table_info("{name}")')]
        for name in names if name not in BOOKKEEPING_TABLES
    }


# --- target -------------------------------------------------------------------


def target_tables(connection, schema: str) -> dict[str, list[str]]:
    rows = connection.execute(
        "select table_name, column_name from information_schema.columns "
        "where table_schema = ? order by table_name, ordinal_position", (schema,)).fetchall()
    tables: dict[str, list[str]] = {}
    for table, column in rows:
        if table not in BOOKKEEPING_TABLES:
            tables.setdefault(table, []).append(column)
    return tables


def non_empty_tables(connection, tables) -> dict[str, int]:
    counts = {}
    for table in sorted(tables):
        count = connection.execute(f'select count(*) from "{table}"').fetchone()[0]
        if count:
            counts[table] = count
    return counts


def check_shapes(source: dict[str, list[str]], target: dict[str, list[str]]) -> None:
    if set(source) != set(target):
        missing = sorted(set(source) - set(target))
        extra = sorted(set(target) - set(source))
        raise Refused(EXIT_TARGET, f"table sets differ: missing_in_target={missing} only_in_target={extra}")
    for table in sorted(source):
        if set(source[table]) != set(target[table]):
            raise Refused(EXIT_TARGET, f"columns differ for {table}: source={source[table]} target={target[table]}")


# --- copy -----------------------------------------------------------------------


def copy_and_verify(source_connection, connection, tables: dict[str, list[str]], out) -> dict:
    """Copy every table inside the caller's transaction and verify it.
    Raises Refused (and the caller rolls back) on any mismatch."""
    report = {}
    for table in sorted(tables):
        columns = tables[table]
        column_list = ", ".join(f'"{c}"' for c in columns)
        rows = source_connection.execute(f'select {column_list} from "{table}"').fetchall()
        expected = table_checksum(columns, rows)
        placeholders = ", ".join("?" for _ in columns)
        insert = f'insert into "{table}" ({column_list}) values ({placeholders})'
        for start in range(0, len(rows), BATCH_SIZE):
            connection.executemany(insert, rows[start:start + BATCH_SIZE])
        copied = connection.execute(f'select {column_list} from "{table}"').fetchall()
        actual = table_checksum(columns, [tuple(row) for row in copied])
        if actual != expected:
            raise Refused(EXIT_VERIFY, f"verification failed for {table}: source rows={expected[0]} "
                                       f"sha256={expected[1][:16]} target rows={actual[0]} sha256={actual[1][:16]}")
        report[table] = expected
        print(f"  {table}: rows={expected[0]} sha256={expected[1][:16]} ok", file=out)
    return report


def run(args, out, backend_factory) -> int:
    source_path = Path(args.source)
    source = open_source(source_path)
    try:
        tables = source_tables(source)
        total = sum(source.execute(f'select count(*) from "{t}"').fetchone()[0] for t in tables)
        print(f"source: {source_path.name} integrity=ok schema_version={SQLITE_MIGRATIONS[-1].version} "
              f"tables={len(tables)} rows={total}", file=out)

        backend = backend_factory(args)
        schema = args.schema or "public"
        try:
            if not args.execute:
                return _dry_run(backend, schema, tables, out)
            return _execute(backend, schema, source, tables, out)
        finally:
            backend.close()
    finally:
        source.close()


def _dry_run(backend, schema, tables, out) -> int:
    connection = backend.connect()
    try:
        existing = target_tables(connection, schema)
        if not existing:
            print(f"target: schema {schema!r} has no YapHub tables yet; --execute creates them", file=out)
        else:
            check_shapes(tables, existing)
            busy = non_empty_tables(connection, existing)
            if busy:
                raise Refused(EXIT_TARGET, f"target tables already contain rows: {busy}")
            print(f"target: schema {schema!r} has the YapHub tables and they are empty", file=out)
    finally:
        connection.close()
    print("dry run: nothing was written. Re-run with --execute to copy.", file=out)
    return EXIT_OK


def _execute(backend, schema, source, tables, out) -> int:
    applied = backend.initialize()  # creates the schema (migration 1) if needed; a no-op otherwise
    if applied:
        print(f"target: created schema version {POSTGRES_MIGRATIONS[-1].version} in {schema!r}", file=out)
    connection = backend.connect()
    try:
        backend.begin_write(connection)  # no other writer from here to commit
        existing = target_tables(connection, schema)
        check_shapes(tables, existing)
        busy = non_empty_tables(connection, existing)
        if busy:
            raise Refused(EXIT_TARGET, f"target tables already contain rows: {busy}")
        print("copying (one transaction):", file=out)
        report = copy_and_verify(source, connection, tables, out)
        connection.commit()
    except BaseException:
        connection.rollback()
        raise
    finally:
        connection.close()
    print(f"done: {len(report)} tables, {sum(rows for rows, _ in report.values())} rows copied and verified; "
          "committed.", file=out)
    return EXIT_OK


def _default_backend(args):
    from psycopg.conninfo import make_conninfo

    from storage_backend import PostgresBackend

    url = os.environ.get("DATABASE_URL")
    if not url:
        raise Refused(EXIT_USAGE, "DATABASE_URL is not set; run through `railway run --service Postgres ...`")
    overrides = {k: v for k, v in (("host", args.host), ("port", args.port)) if v is not None}
    return PostgresBackend(make_conninfo(url, **overrides) if overrides else url, schema=args.schema)


def main(argv=None, out=sys.stdout, backend_factory=_default_backend) -> int:
    parser = argparse.ArgumentParser(description="Copy a verified YapHub SQLite backup into PostgreSQL.")
    parser.add_argument("--source", required=True, help="path to a verified SQLite backup (never the live file)")
    parser.add_argument("--execute", action="store_true", help="actually copy; without it this is a dry run")
    parser.add_argument("--schema", help="target schema (default: public); use a scratch schema to rehearse")
    parser.add_argument("--host", help="override the URL's host (e.g. 127.0.0.1 for a Railway tunnel)")
    parser.add_argument("--port", type=int, help="override the URL's port (the tunnel's local port)")
    args = parser.parse_args(argv)
    try:
        return run(args, out, backend_factory)
    except Refused as refusal:
        print(f"refused: {refusal}", file=out)
        return refusal.code
    except Exception as error:  # never echo driver messages: they can include host and user
        print(f"failed: {_redacted(error)}; nothing was committed", file=out)
        return EXIT_ERROR


if __name__ == "__main__":
    sys.exit(main())
