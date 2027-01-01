"""scripts/migrate_sqlite_to_pg.py: copy a verified SQLite backup into Postgres."""

import io
import sqlite3
import uuid
from contextlib import closing

import pytest

from migrations import SQLITE_MIGRATIONS
from scripts import migrate_sqlite_to_pg as mig
from services.recovery_store import RecoveryStore
from storage import Storage
from storage_backend import PostgresBackend, PostgresConnection, SqliteBackend
from tests.conftest import postgres_test_url

needs_postgres = pytest.mark.skipif(postgres_test_url() is None, reason="YAPHUB_TEST_POSTGRES_URL is not set")


async def _populated_backup(tmp_path):
    """A realistic source: every table holds at least one row, taken through
    the public API and then backed up with Storage.backup, as at cutover."""
    live = str(tmp_path / "live.sqlite3")
    storage = Storage(live, backend=SqliteBackend(live))
    await storage.initialize()
    await storage.get_or_create_guild_config(1)
    await storage.set_mod_log_channel(1, 900)
    profile = await storage.create_profile(1, "SAL", 100, None, 7)
    await storage.create_active_temp_channel(500, 1, profile["id"], 42, "Sir_Scoobthy")
    await storage.set_panel_message_id(500, 999)
    await storage.record_room_occupancy({500: True}, 1797743012.123456)
    await storage.add_permit(500, 77)
    await storage.add_block(500, 78)
    await storage.record_telemetry_event("room_created")
    await storage.record_known_user("user-key")
    await storage.record_known_guild("guild-key")
    await storage.save_public_stats_snapshot("2026-12-20T00:00:00+00:00", '{"rooms": 1}')
    await storage.set_telemetry_backfill_secret_fingerprint("fp")
    await storage.save_api_cooldown({"scope_key": "s", "deadline_utc": 1797743099.5, "attempt": 2,
                                     "route_key": "r", "reason": "429"})
    store = RecoveryStore(storage)
    await store.enqueue(1, 7, 100, profile["id"])
    await store.cleanup(1, 500, 42)
    row = (await store.rows("pending_joins"))[0]
    await store.intent(row)
    backup = tmp_path / "backup.sqlite3"
    await storage.backup(backup)
    return storage, backup


def _run(argv, backend_factory=None):
    out = io.StringIO()
    kwargs = {"out": out}
    if backend_factory is not None:
        kwargs["backend_factory"] = backend_factory
    return mig.main(argv, **kwargs), out.getvalue()


def _no_backend(args):
    raise AssertionError("the target must not be touched")


# --- checksums ------------------------------------------------------------------


def test_checksum_is_order_independent_and_type_exact():
    rows = [("a", 1, 1.5, None), ("b", 2, 0.1 + 0.2, "")]
    assert mig.table_checksum(["k", "i", "f", "t"], rows) == mig.table_checksum(["k", "i", "f", "t"], rows[::-1])
    assert mig.table_checksum(["k"], [("1",)]) != mig.table_checksum(["k"], [(1,)])        # text vs integer
    assert mig.table_checksum(["k"], [(None,)]) != mig.table_checksum(["k"], [("",)])       # null vs empty
    assert mig.table_checksum(["k"], [(1797743012.123456,)]) != mig.table_checksum(["k"], [(1797743012.123457,)])
    assert mig.table_checksum(["k"], [])[0] == 0


# --- source refusals (no target touched) ------------------------------------------


def test_refuses_a_missing_source(tmp_path):
    code, text = _run(["--source", str(tmp_path / "nope.sqlite3")], _no_backend)
    assert code == mig.EXIT_SOURCE and "not found" in text


async def test_refuses_the_live_database(tmp_path, monkeypatch):
    _, backup = await _populated_backup(tmp_path)
    monkeypatch.setenv("YAPHUB_DB_PATH", str(backup))
    code, text = _run(["--source", str(backup)], _no_backend)
    assert code == mig.EXIT_SOURCE and "live database" in text


async def test_refuses_a_source_with_a_wal_file(tmp_path):
    _, backup = await _populated_backup(tmp_path)
    (tmp_path / "backup.sqlite3-wal").write_bytes(b"x")
    code, text = _run(["--source", str(backup)], _no_backend)
    assert code == mig.EXIT_SOURCE and "-wal" in text


def test_refuses_an_unversioned_source(tmp_path):
    path = tmp_path / "old.sqlite3"
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute("create table guild_configs (guild_id text primary key)")
    code, text = _run(["--source", str(path)], _no_backend)
    assert code == mig.EXIT_SOURCE and "schema version is None" in text


def test_target_errors_never_echo_the_driver_message(tmp_path, monkeypatch):
    path = tmp_path / "s.sqlite3"
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute("create table schema_migrations (version integer primary key, name text, applied_at text)")
        connection.execute("insert into schema_migrations values (?, 'latest', 't')", (SQLITE_MIGRATIONS[-1].version,))

    class OperationalError(Exception):
        sqlstate = "28P01"

    def failing(args):
        raise OperationalError("connection to postgresql://postgres:hunter2@db.internal failed")

    code, text = _run(["--source", str(path)], failing)
    assert code == mig.EXIT_ERROR
    assert "OperationalError sqlstate=28P01" in text and "hunter2" not in text and "db.internal" not in text


def test_missing_database_url_is_a_usage_error(tmp_path, monkeypatch):
    path = tmp_path / "s.sqlite3"
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute("create table schema_migrations (version integer primary key, name text, applied_at text)")
        connection.execute("insert into schema_migrations values (?, 'latest', 't')", (SQLITE_MIGRATIONS[-1].version,))
    monkeypatch.delenv("DATABASE_URL", raising=False)
    pytest.importorskip("psycopg")
    code, text = _run(["--source", str(path)])
    assert code == mig.EXIT_USAGE and "DATABASE_URL is not set" in text


# --- against a server ------------------------------------------------------------


@pytest.fixture
def target():
    import psycopg

    url = postgres_test_url()
    schema = "t_" + uuid.uuid4().hex[:20]
    backends = []

    def factory(args=None):
        backend = PostgresBackend(url, schema=schema)
        backends.append(backend)
        return backend

    yield factory, schema
    for backend in backends:
        backend.close()
    with psycopg.connect(url, autocommit=True) as admin:
        admin.execute(f'drop schema if exists "{schema}" cascade')


def _target_counts(factory, schema):
    backend = factory()
    connection = backend.connect()
    try:
        tables = mig.target_tables(connection, schema)
        return {t: connection.execute(f'select count(*) from "{t}"').fetchone()[0] for t in tables}
    finally:
        connection.close()


@needs_postgres
async def test_dry_run_writes_nothing(tmp_path, target):
    factory, schema = target
    _, backup = await _populated_backup(tmp_path)
    code, text = _run(["--source", str(backup), "--schema", schema], factory)
    assert code == mig.EXIT_OK, text
    assert "dry run: nothing was written" in text
    assert _target_counts(factory, schema) == {}  # not even the schema's tables


@needs_postgres
async def test_execute_copies_every_table_and_reads_back_identically(tmp_path, target):
    factory, schema = target
    source_storage, backup = await _populated_backup(tmp_path)
    code, text = _run(["--source", str(backup), "--schema", schema, "--execute"], factory)
    assert code == mig.EXIT_OK, text
    assert "copied and verified; committed" in text

    counts = _target_counts(factory, schema)
    assert len(counts) == 14 and all(counts.values())  # every YapHub table, none empty

    # The bot's own reads agree on both backends.
    pg = Storage("unused", backend=factory())
    profile = (await source_storage.list_all_profiles())[0]
    assert dict(await pg.get_profile(profile["id"])) == dict(profile)
    assert dict(await pg.get_active_temp_channel(500)) == dict(await source_storage.get_active_temp_channel(500))
    assert (await pg.get_active_temp_channel(500))["empty_since"] == 1797743012.123456
    assert await pg.get_telemetry_summary() == await source_storage.get_telemetry_summary()
    for table in ("pending_joins", "pending_cleanup", "creation_intents"):
        assert await RecoveryStore(pg).rows(table) == await RecoveryStore(source_storage).rows(table)


@needs_postgres
async def test_refuses_a_target_that_already_has_rows(tmp_path, target):
    factory, schema = target
    _, backup = await _populated_backup(tmp_path)
    assert _run(["--source", str(backup), "--schema", schema, "--execute"], factory)[0] == mig.EXIT_OK
    before = _target_counts(factory, schema)

    for argv in (["--source", str(backup), "--schema", schema],
                 ["--source", str(backup), "--schema", schema, "--execute"]):
        code, text = _run(argv, factory)
        assert code == mig.EXIT_TARGET and "already contain rows" in text
    assert _target_counts(factory, schema) == before


@needs_postgres
async def test_a_verification_mismatch_rolls_everything_back(tmp_path, target, monkeypatch):
    factory, schema = target
    _, backup = await _populated_backup(tmp_path)
    original = PostgresConnection.executemany

    def drop_a_permit(self, sql, rows):
        rows = list(rows)
        if "temp_channel_permits" in sql:
            rows = rows[:-1]
        return original(self, sql, rows)

    monkeypatch.setattr(PostgresConnection, "executemany", drop_a_permit)
    code, text = _run(["--source", str(backup), "--schema", schema, "--execute"], factory)
    assert code == mig.EXIT_VERIFY and "verification failed for temp_channel_permits" in text
    counts = _target_counts(factory, schema)
    assert counts and not any(counts.values())  # schema created, but no table kept a row
