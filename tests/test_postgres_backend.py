"""PostgreSQL backend: adapter, schema, migrations and write ordering.

The pure-Python parts (placeholder translation, rows, configuration) run
everywhere. Tests that need a server run when YAPHUB_TEST_POSTGRES_URL is set,
as in CI's Postgres job.
"""

import asyncio
import threading
import time
import uuid

import pytest

from migrations import POSTGRES_MIGRATIONS, POSTGRES_SCHEMA_PATH, SQLITE_MIGRATIONS, _postgres_statements
from services.recovery_store import RecoveryStore
from storage import Storage
from storage_backend import (
    POSTGRES_WRITE_LOCK_KEY,
    CompatRow,
    PostgresBackend,
    create_backend,
    to_pyformat,
)
from tests.conftest import postgres_test_url

needs_postgres = pytest.mark.skipif(postgres_test_url() is None, reason="YAPHUB_TEST_POSTGRES_URL is not set")


# --- no server needed ---------------------------------------------------------


def test_placeholders_translate_outside_string_literals_only():
    assert to_pyformat("select * from t where a = ? and b = ?") == "select * from t where a = %s and b = %s"
    assert to_pyformat("select '?' as q, ? as p") == "select '?' as q, %s as p"
    assert to_pyformat("select 'pg\\_%' like ?") == "select 'pg\\_%%' like %s"
    assert to_pyformat("select 5 % ?") == "select 5 %% %s"


def test_compat_row_reads_like_sqlite_row():
    row = CompatRow(("a", "b"), {"a": 0, "b": 1}, (1, "x"))
    assert row["a"] == 1 and row[1] == "x" and row[-1] == "x"
    assert list(row) == [1, "x"] and len(row) == 2 and tuple(row) == (1, "x")
    assert dict(zip(row.keys(), row, strict=True)) == {"a": 1, "b": "x"}
    assert dict(row) == {"a": 1, "b": "x"}
    with pytest.raises(IndexError):
        row["missing"]


def test_postgres_backend_needs_a_url_and_never_shows_it():
    with pytest.raises(ValueError, match="needs DATABASE_URL"):
        create_backend("postgres", "unused.sqlite3", None)
    backend = create_backend("postgres", "unused.sqlite3", "postgresql://u:secret-pw@host:5432/db")
    assert isinstance(backend, PostgresBackend)
    assert "secret-pw" not in repr(backend) and "host" not in repr(backend)


def test_backend_names_are_case_and_space_insensitive():
    assert create_backend(" PostgreSQL ", "x", "postgresql://h/db").name == "postgres"
    with pytest.raises(ValueError, match="Unknown YAPHUB_DB_BACKEND"):
        create_backend("mysql", "x", None)


def test_both_backends_ship_the_same_migration_versions_and_names():
    assert [(m.version, m.name) for m in POSTGRES_MIGRATIONS] == [(m.version, m.name) for m in SQLITE_MIGRATIONS]


def test_postgres_schema_splits_into_one_statement_per_create():
    script = POSTGRES_SCHEMA_PATH.read_text(encoding="utf-8")
    statements = _postgres_statements(script)
    assert statements and all(s.lower().startswith("create ") for s in statements)
    assert len(statements) == script.lower().count("\ncreate ") + script.lower().startswith("create ")


def test_postgres_schema_has_no_4_byte_floats():
    # Postgres `real` would round Unix-time columns by about two minutes.
    body = "\n".join(line for line in POSTGRES_SCHEMA_PATH.read_text(encoding="utf-8").splitlines()
                     if not line.lstrip().startswith("--"))
    assert " real" not in body.lower()


# --- needs a server -------------------------------------------------------------


@pytest.fixture
def pg_backend():
    import psycopg

    url = postgres_test_url()
    backend = PostgresBackend(url, schema="t_" + uuid.uuid4().hex[:20])
    yield backend
    backend.close()
    with psycopg.connect(url, autocommit=True) as admin:
        admin.execute(f'drop schema if exists "{backend.schema}" cascade')


@needs_postgres
def test_fresh_postgres_database_is_created_and_stamped(pg_backend):
    assert pg_backend.initialize() == [m.version for m in POSTGRES_MIGRATIONS]
    assert pg_backend.initialize() == []
    connection = pg_backend.connect()
    try:
        tables = {row[0] for row in connection.execute(
            "select table_name from information_schema.tables where table_schema = ?", (pg_backend.schema,))}
        assert {"guild_configs", "active_temp_channels", "pending_joins", "pending_cleanup", "creation_intents",
                "api_cooldowns", "schema_migrations"} <= tables
        assert len(tables) == 15
        types = dict(connection.execute(
            "select column_name, data_type from information_schema.columns "
            "where table_schema = ? and table_name = 'pending_cleanup'", (pg_backend.schema,)).fetchall())
        assert types["due"] == "double precision"
        opener_columns = dict(connection.execute(
            "select column_name, is_nullable from information_schema.columns where table_schema = ? "
            "and table_name = 'active_temp_channels' and column_name like 'opened_by_%'",
            (pg_backend.schema,)).fetchall())
        assert opener_columns == {"opened_by_user_id": "YES", "opened_by_name": "YES"}
        assert [tuple(r) for r in connection.execute(
            "select version, name from schema_migrations order by version")] == [(1, "baseline"), (2, "room_opener")]
    finally:
        connection.close()


@needs_postgres
async def test_unix_timestamps_round_trip_exactly(pg_backend):
    storage = Storage("unused", backend=pg_backend)
    await storage.initialize()
    await storage.create_active_temp_channel(5, 1, "p", 7)
    await storage.record_room_occupancy({5: True}, 1797743012.123456)
    assert (await storage.get_active_temp_channel(5))["empty_since"] == 1797743012.123456


@needs_postgres
def test_uncommitted_work_is_discarded_when_a_connection_is_closed(pg_backend):
    pg_backend.initialize()
    connection = pg_backend.connect()
    connection.execute("insert into telemetry_known_users values (?, ?)", ("k", "t"))
    connection.close()
    connection = pg_backend.connect()
    try:
        assert connection.execute("select count(*) from telemetry_known_users").fetchone()[0] == 0
    finally:
        connection.close()


@needs_postgres
def test_writes_take_the_global_advisory_lock(pg_backend):
    pg_backend.initialize()
    writer, observer = pg_backend.connect(), pg_backend.connect()
    lock_held = (
        "select count(*) from pg_locks where locktype = 'advisory' and granted "
        "and ((classid::bigint << 32) | objid::bigint) = ?"
    )
    try:
        writer.execute("select 1")
        assert observer.execute(lock_held, (POSTGRES_WRITE_LOCK_KEY,)).fetchone()[0] == 0  # reads don't lock
        observer.rollback()
        writer.execute("insert into telemetry_known_users values (?, ?)", ("k", "t"))
        assert observer.execute(lock_held, (POSTGRES_WRITE_LOCK_KEY,)).fetchone()[0] == 1
        observer.rollback()
        writer.commit()
        assert observer.execute(lock_held, (POSTGRES_WRITE_LOCK_KEY,)).fetchone()[0] == 0  # released at commit
    finally:
        writer.close()
        observer.close()


@needs_postgres
def test_a_second_writer_waits_for_the_first(pg_backend):
    pg_backend.initialize()
    first = pg_backend.connect()
    pg_backend.begin_write(first)
    acquired = threading.Event()

    def second_writer():
        connection = pg_backend.connect()
        try:
            pg_backend.begin_write(connection)
            acquired.set()
            connection.rollback()
        finally:
            connection.close()

    thread = threading.Thread(target=second_writer)
    thread.start()
    try:
        assert not acquired.wait(0.5)  # blocked behind the first writer
        first.commit()
        assert acquired.wait(5)
    finally:
        first.close()
        thread.join(5)


@needs_postgres
async def test_queue_limits_hold_under_concurrent_enqueues(pg_backend):
    # RecoveryStore.enqueue checks "at most 50 per guild" and then inserts.
    # On Postgres that is only safe because every write transaction takes the
    # same lock; without it, concurrent callers could all pass the check.
    storage = Storage("unused", backend=pg_backend)
    await storage.initialize()
    store = RecoveryStore(storage)
    started = time.monotonic()
    results = await asyncio.gather(*(store.enqueue(1, user, 100, "p") for user in range(80)))
    assert results.count(True) == 50
    assert len(await store.rows("pending_joins")) == 50
    assert time.monotonic() - started < 30


@needs_postgres
async def test_backup_is_sqlite_only(pg_backend, tmp_path):
    storage = Storage("unused", backend=pg_backend)
    with pytest.raises(NotImplementedError, match="pg_dump"):
        await storage.backup(tmp_path / "b.sqlite3")
