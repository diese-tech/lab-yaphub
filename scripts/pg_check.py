"""Read-only report on a PostgreSQL database: server version, database
size, every non-system table and its exact row count.

It never writes: the session is opened read-only, so any write would be
rejected by the server. It never prints the connection URL, host, user or
password, and connection errors are reduced to their class and SQLSTATE
because driver messages can include the host and user.

The YapHub Postgres has no public access and `postgres.railway.internal`
only resolves inside Railway, so run it through a Railway tunnel:

    # terminal 1: open an encrypted tunnel; it prints a local port
    railway connect Postgres --tunnel-only

    # terminal 2: inject the Postgres service's DATABASE_URL, point it at the tunnel
    railway run --service Postgres python scripts/pg_check.py --host 127.0.0.1 --port <tunnel port>

Needs psycopg 3, which the bot does not depend on yet:
    pip install "psycopg[binary]"
"""

from __future__ import annotations

import argparse
import os
import sys

EXIT_OK = 0
EXIT_USAGE = 2
EXIT_CONNECT = 3
EXIT_QUERY = 4

SYSTEM_SCHEMAS = ("information_schema",)  # plus every pg_* schema, excluded by pattern


def _redacted_error(error: BaseException) -> str:
    sqlstate = getattr(error, "sqlstate", None)
    return f"{type(error).__name__}" + (f" sqlstate={sqlstate}" if sqlstate else "")


def connect(url: str, host: str | None, port: int | None):
    """Open a read-only psycopg connection; host/port override the URL's."""
    import psycopg
    from psycopg.conninfo import make_conninfo

    overrides = {key: value for key, value in (("host", host), ("port", port)) if value is not None}
    conninfo = make_conninfo(url, **overrides)
    connection = psycopg.connect(
        conninfo,
        options="-c default_transaction_read_only=on",
        connect_timeout=10,
        application_name="yaphub-pg_check",
    )
    connection.read_only = True
    return connection


def collect(connection) -> dict:
    """Run the read-only report queries. Accepts any DB-API connection whose
    cursor uses %s placeholders (psycopg), so it can be tested with a fake."""
    with connection.cursor() as cursor:
        cursor.execute("select current_setting('server_version'), current_database(), "
                       "pg_size_pretty(pg_database_size(current_database())), "
                       "current_setting('transaction_read_only')")
        version, database, size, read_only = cursor.fetchone()
        if read_only != "on":
            raise RuntimeError("session is not read-only; refusing to continue")

        cursor.execute(
            "select table_schema, table_name from information_schema.tables "
            "where table_type = 'BASE TABLE' and table_schema <> all(%s) "
            "and table_schema not like 'pg\\_%%' "
            "order by table_schema, table_name",
            (list(SYSTEM_SCHEMAS),),
        )
        tables = cursor.fetchall()

        counts = []
        for schema, table in tables:
            # Identifiers come from the catalog, quoted with quote_ident on the
            # server, so a strange table name cannot change the statement.
            cursor.execute("select quote_ident(%s) || '.' || quote_ident(%s)", (schema, table))
            qualified = cursor.fetchone()[0]
            cursor.execute(f"select count(*), pg_size_pretty(pg_total_relation_size(%s::regclass)) from {qualified}",
                           (qualified,))
            rows, table_size = cursor.fetchone()
            counts.append((schema, table, rows, table_size))

        migration_version = None
        if any(schema == "public" and table == "schema_migrations" for schema, table, *_ in counts):
            cursor.execute("select max(version) from public.schema_migrations")
            migration_version = cursor.fetchone()[0]

    return {
        "server_version": version,
        "database": database,
        "database_size": size,
        "tables": counts,
        "schema_migrations_version": migration_version,
    }


def render(report: dict) -> str:
    lines = [
        f"server_version: {report['server_version']}",
        f"database: {report['database']}",
        f"database_size: {report['database_size']}",
        "session: read-only",
        f"tables: {len(report['tables'])}",
    ]
    for schema, table, rows, size in report["tables"]:
        lines.append(f"  {schema}.{table}: rows={rows} size={size}")
    if not report["tables"]:
        lines.append("  (none: the database is empty)")
    version = report["schema_migrations_version"]
    lines.append(f"schema_migrations_version: {version if version is not None else 'none'}")
    return "\n".join(lines)


def main(argv: list[str] | None = None, environ=os.environ, connector=connect, out=sys.stdout) -> int:
    parser = argparse.ArgumentParser(description="Read-only PostgreSQL report (never prints credentials).")
    parser.add_argument("--host", help="override the URL's host (e.g. 127.0.0.1 for a Railway tunnel)")
    parser.add_argument("--port", type=int, help="override the URL's port (the tunnel's local port)")
    args = parser.parse_args(argv)

    url = environ.get("DATABASE_URL")
    if not url:
        print("DATABASE_URL is not set. Run through `railway run --service Postgres ...`; see the docstring.",
              file=out)
        return EXIT_USAGE

    try:
        connection = connector(url, args.host, args.port)
    except ImportError:
        print('psycopg 3 is not installed: pip install "psycopg[binary]"', file=out)
        return EXIT_USAGE
    except Exception as error:  # never echo the driver message: it can include host and user
        print(f"connection failed: {_redacted_error(error)}", file=out)
        return EXIT_CONNECT

    try:
        report = collect(connection)
    except Exception as error:
        print(f"query failed: {_redacted_error(error)}", file=out)
        return EXIT_QUERY
    finally:
        connection.close()

    print(render(report), file=out)
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
