"""scripts/pg_check.py: read-only Postgres report that never prints secrets."""

import io

import pytest

from scripts import pg_check

SECRET_URL = "postgresql://postgres:hunter2-secret@postgres.railway.internal:5432/railway"
SECRETS = ("hunter2-secret", "postgres.railway.internal", "postgresql://", "postgres:")


class FakeCursor:
    def __init__(self, tables, read_only="on", fail_on=None):
        self.tables = tables
        self.read_only = read_only
        self.fail_on = fail_on
        self.statements = []
        self._result = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, statement, params=None):
        self.statements.append((statement, params))
        if self.fail_on and self.fail_on in statement:
            raise RuntimeError(f"server said: {SECRET_URL}")
        if "current_setting('server_version')" in statement:
            self._result = [("18.7", "railway", "7678 kB", self.read_only)]
        elif "information_schema.tables" in statement:
            self._result = [(schema, table) for schema, table, _ in self.tables]
        elif "quote_ident" in statement:
            self._result = [(f'{params[0]}."{params[1]}"',)]
        elif statement.startswith("select count(*)"):
            name = statement.rsplit(".", 1)[1].strip('"')
            rows = next(rows for _, table, rows in self.tables if table == name)
            self._result = [(rows, "16 kB")]
        elif "schema_migrations" in statement:
            self._result = [(1,)]
        else:
            raise AssertionError(f"unexpected statement: {statement}")

    def fetchone(self):
        return self._result[0]

    def fetchall(self):
        return self._result


class FakeConnection:
    def __init__(self, cursor):
        self._cursor = cursor
        self.closed = False

    def cursor(self):
        return self._cursor

    def close(self):
        self.closed = True


def _run(connection=None, environ=None, connector=None, argv=()):
    out = io.StringIO()
    if connector is None:
        def connector(url, host, port):
            return connection
    code = pg_check.main(list(argv), environ={"DATABASE_URL": SECRET_URL} if environ is None else environ,
                         connector=connector, out=out)
    return code, out.getvalue()


def _assert_no_secrets(text):
    for secret in SECRETS:
        assert secret not in text


def test_reports_an_empty_database():
    connection = FakeConnection(FakeCursor(tables=[]))
    code, text = _run(connection)
    assert code == pg_check.EXIT_OK
    assert "server_version: 18.7" in text
    assert "database_size: 7678 kB" in text
    assert "tables: 0" in text and "the database is empty" in text
    assert "schema_migrations_version: none" in text
    assert connection.closed
    _assert_no_secrets(text)


def test_reports_tables_row_counts_and_migration_version():
    cursor = FakeCursor(tables=[("public", "active_temp_channels", 6), ("public", "schema_migrations", 1)])
    code, text = _run(FakeConnection(cursor))
    assert code == pg_check.EXIT_OK
    assert "public.active_temp_channels: rows=6 size=16 kB" in text
    assert "schema_migrations_version: 1" in text
    _assert_no_secrets(text)


def test_only_reads():
    cursor = FakeCursor(tables=[("public", "t", 1)])
    _run(FakeConnection(cursor))
    for statement, _ in cursor.statements:
        assert statement.lstrip().lower().startswith("select")


def test_refuses_to_continue_if_the_session_is_not_read_only():
    cursor = FakeCursor(tables=[("public", "t", 1)], read_only="off")
    code, text = _run(FakeConnection(cursor))
    assert code == pg_check.EXIT_QUERY
    assert not any("count(*)" in statement for statement, _ in cursor.statements)


def test_missing_database_url_is_a_usage_error():
    code, text = _run(environ={})
    assert code == pg_check.EXIT_USAGE
    assert "DATABASE_URL is not set" in text


def test_connection_errors_never_echo_the_driver_message():
    class OperationalError(Exception):
        sqlstate = "28P01"

    def connector(url, host, port):
        raise OperationalError(f'connection to "{url}" failed: password authentication failed for user "postgres"')

    code, text = _run(connector=connector)
    assert code == pg_check.EXIT_CONNECT
    assert "connection failed: OperationalError sqlstate=28P01" in text
    _assert_no_secrets(text)


def test_query_errors_never_echo_the_driver_message():
    cursor = FakeCursor(tables=[("public", "t", 1)], fail_on="information_schema")
    code, text = _run(FakeConnection(cursor))
    assert code == pg_check.EXIT_QUERY
    assert "query failed: RuntimeError" in text
    _assert_no_secrets(text)


def test_host_and_port_overrides_reach_the_connector():
    seen = {}

    def connector(url, host, port):
        seen.update(url=url, host=host, port=port)
        return FakeConnection(FakeCursor(tables=[]))

    code, _ = _run(connector=connector, argv=["--host", "127.0.0.1", "--port", "55432"])
    assert code == pg_check.EXIT_OK
    assert seen == {"url": SECRET_URL, "host": "127.0.0.1", "port": 55432}


def test_real_driver_connection_failure_is_redacted():
    # Exercises the real psycopg path (conninfo merge, connect) against a port
    # nothing listens on. Skipped where psycopg isn't installed (it is not a
    # bot dependency).
    pytest.importorskip("psycopg")
    url = "postgresql://postgres:hunter2-secret@127.0.0.1:9/railway"
    code, text = _run(environ={"DATABASE_URL": url}, connector=pg_check.connect, argv=["--port", "1"])
    assert code == pg_check.EXIT_CONNECT
    assert text.startswith("connection failed: OperationalError")
    assert "hunter2-secret" not in text and "127.0.0.1" not in text
