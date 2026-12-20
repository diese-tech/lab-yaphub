"""Versioned schema migrations (migrations.py) and the storage backend seam."""

import logging
import sqlite3
from contextlib import closing

import pytest

import migrations
from migrations import SQLITE_MIGRATIONS, Migration, apply_migrations
from storage import Storage
from storage_backend import SqliteBackend, create_backend

# These tests build and inspect SQLite files directly. The Postgres backend
# has its own tests in test_postgres_backend.py.
pytestmark = pytest.mark.sqlite_only

EXPECTED_TABLES = {
    "guild_configs", "temp_vc_profiles", "active_temp_channels", "temp_channel_permits",
    "temp_channel_blocks", "telemetry_daily_counts", "telemetry_known_users", "telemetry_known_guilds",
    "public_stats_snapshot", "telemetry_backfill_state", "api_cooldowns", "pending_joins",
    "creation_intents", "pending_cleanup", "schema_migrations",
}


def _tables(path):
    with closing(sqlite3.connect(path)) as connection:
        return {row[0] for row in connection.execute("select name from sqlite_master where type='table'")}


def _columns(path, table):
    with closing(sqlite3.connect(path)) as connection:
        return [row[1] for row in connection.execute(f"pragma table_info({table})")]


def _versions(path):
    with closing(sqlite3.connect(path)) as connection:
        return [row[0] for row in connection.execute("select version from schema_migrations order by version")]


def _connect(path):
    connection = sqlite3.connect(path)
    connection.row_factory = sqlite3.Row
    return connection


def _old_database(path):
    """The oldest shape YapHub shipped: before default_user_limit,
    temp_name_template, panel_message_id, empty_since and mod_log_channel_id,
    before the telemetry and recovery tables, and before versioning."""
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.executescript(
            """
            create table guild_configs (
              guild_id text primary key,
              temp_channel_prefix text not null default '',
              notification_cooldown_seconds integer not null default 45,
              created_at text not null, updated_at text not null);
            create table temp_vc_profiles (
              id text primary key, guild_id text not null, name text not null,
              join_channel_id text not null unique, target_category_id text,
              created_by_user_id text not null, created_at text not null, updated_at text not null);
            create table active_temp_channels (
              channel_id text primary key, guild_id text not null, profile_id text not null,
              owner_user_id text not null, created_at text not null, last_seen_at text not null);
            create table temp_channel_permits (
              channel_id text not null, user_id text not null, created_at text not null,
              primary key (channel_id, user_id));
            insert into guild_configs values ('1', 'yap-', 30, 'then', 'then');
            insert into temp_vc_profiles values ('p1', '1', 'Legacy', '10', null, '5', 'then', 'then');
            insert into active_temp_channels values ('500', '1', 'p1', '42', 'then', 'then');
            insert into temp_channel_permits values ('500', '77', 'then');
            """
        )


async def test_fresh_database_gets_every_table_and_is_stamped(tmp_path):
    path = str(tmp_path / "fresh.sqlite3")
    await Storage(path).initialize()
    assert _tables(path) >= EXPECTED_TABLES
    assert _versions(path) == [m.version for m in SQLITE_MIGRATIONS]
    assert "empty_since" in _columns(path, "active_temp_channels")


async def test_old_database_upgrades_cleanly_and_keeps_its_data(tmp_path, caplog):
    path = str(tmp_path / "old.sqlite3")
    _old_database(path)

    storage = Storage(path)
    with caplog.at_level(logging.INFO, logger="yaphub"):
        await storage.initialize()

    assert _tables(path) >= EXPECTED_TABLES
    assert _versions(path) == [1]
    assert "storage migration_applied version=1 name=baseline" in caplog.text
    for table, column in [("temp_vc_profiles", "default_user_limit"), ("temp_vc_profiles", "temp_name_template"),
                          ("active_temp_channels", "panel_message_id"), ("active_temp_channels", "empty_since"),
                          ("guild_configs", "mod_log_channel_id")]:
        assert column in _columns(path, table)

    # Existing rows survive, with the added columns null.
    config = await storage.get_guild_config(1)
    assert config["temp_channel_prefix"] == "yap-" and config["mod_log_channel_id"] is None
    profile = await storage.get_profile("p1")
    assert profile["name"] == "Legacy" and profile["default_user_limit"] is None
    room = await storage.get_active_temp_channel(500)
    assert room["owner_user_id"] == "42" and room["empty_since"] is None
    assert [row["user_id"] for row in await storage.list_permits(500)] == ["77"]

    # Upgraded columns and new tables work going forward.
    await storage.set_panel_message_id(500, 999)
    await storage.record_room_occupancy({500: True}, 123.0)
    room = await storage.get_active_temp_channel(500)
    assert room["panel_message_id"] == "999" and room["empty_since"] == 123.0


async def test_unversioned_current_database_is_stamped_without_changes(tmp_path):
    # Production today: the current schema, created by the pre-versioning
    # code, with data and no schema_migrations table.
    path = str(tmp_path / "prod.sqlite3")
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.executescript(migrations.SCHEMA_PATH.read_text(encoding="utf-8"))
        connection.execute("insert into active_temp_channels (channel_id, guild_id, profile_id, owner_user_id,"
                           " created_at, last_seen_at, empty_since) values ('9','1','p','7','t','t', 50.0)")
    before = {table: _columns(path, table) for table in _tables(path)}

    await Storage(path).initialize()

    assert _versions(path) == [1]
    after = {table: _columns(path, table) for table in _tables(path) if table != "schema_migrations"}
    assert after == before
    assert (await Storage(path).get_active_temp_channel(9))["empty_since"] == 50.0


async def test_second_startup_applies_nothing(tmp_path, caplog):
    path = str(tmp_path / "s.sqlite3")
    await Storage(path).initialize()
    with caplog.at_level(logging.INFO, logger="yaphub"):
        await Storage(path).initialize()
    assert "migration_applied" not in caplog.text
    assert _versions(path) == [1]


def test_later_migrations_run_once_in_order(tmp_path):
    path = str(tmp_path / "s.sqlite3")
    calls = []
    extra = (
        *SQLITE_MIGRATIONS,
        Migration(2, "add_note", lambda c: (calls.append(2), c.execute("alter table guild_configs add column note text"))),
        Migration(3, "add_index", lambda c: (calls.append(3), c.execute("create index ix_note on guild_configs(note)"))),
    )
    with closing(_connect(path)) as connection:
        assert apply_migrations(connection, extra) == [1, 2, 3]
        assert apply_migrations(connection, extra) == []
    assert calls == [2, 3]
    assert _versions(path) == [1, 2, 3]
    assert "note" in _columns(path, "guild_configs")


def test_failed_migration_rolls_back_and_is_retried_next_start(tmp_path):
    path = str(tmp_path / "s.sqlite3")

    def half_then_fail(connection):
        connection.execute("alter table guild_configs add column note text")
        raise RuntimeError("boom")

    broken = (*SQLITE_MIGRATIONS, Migration(2, "add_note", half_then_fail))
    with closing(_connect(path)) as connection:
        with pytest.raises(RuntimeError, match="boom"):
            apply_migrations(connection, broken)
    assert _versions(path) == [1]
    assert "note" not in _columns(path, "guild_configs")  # the partial DDL rolled back

    fixed = (*SQLITE_MIGRATIONS, Migration(2, "add_note",
                                           lambda c: c.execute("alter table guild_configs add column note text")))
    with closing(_connect(path)) as connection:
        assert apply_migrations(connection, fixed) == [2]
    assert _versions(path) == [1, 2]


def test_newer_database_than_code_is_logged_not_refused(tmp_path, caplog):
    # Rolling back to older code after a newer migration must still start:
    # migrations are additive, so the older code ignores the extra columns.
    path = str(tmp_path / "s.sqlite3")
    newer = (*SQLITE_MIGRATIONS, Migration(2, "add_note",
                                           lambda c: c.execute("alter table guild_configs add column note text")))
    with closing(_connect(path)) as connection:
        apply_migrations(connection, newer)
        with caplog.at_level(logging.WARNING, logger="yaphub"):
            assert apply_migrations(connection, SQLITE_MIGRATIONS) == []
    assert "storage schema_newer_than_code recorded_version=2 code_version=1" in caplog.text


def test_migration_versions_must_be_contiguous(tmp_path):
    with closing(_connect(str(tmp_path / "s.sqlite3"))) as connection:
        with pytest.raises(ValueError, match="1..N"):
            apply_migrations(connection, (*SQLITE_MIGRATIONS, Migration(3, "skip", lambda c: None)))


def test_shipped_migrations_are_contiguous_with_unique_names():
    assert [m.version for m in SQLITE_MIGRATIONS] == list(range(1, len(SQLITE_MIGRATIONS) + 1))
    assert len({m.name for m in SQLITE_MIGRATIONS}) == len(SQLITE_MIGRATIONS)


# --- backend seam -----------------------------------------------------------


def test_default_backend_is_sqlite(tmp_path):
    path = str(tmp_path / "s.sqlite3")
    assert isinstance(Storage(path).backend, SqliteBackend)
    for name in ("sqlite", "SQLite", " sqlite ", "", None):
        assert isinstance(create_backend(name, path), SqliteBackend)


def test_postgres_backend_requires_database_url(tmp_path):
    with pytest.raises(ValueError, match="needs DATABASE_URL"):
        create_backend("postgres", str(tmp_path / "s.sqlite3"))


def test_unknown_backend_is_refused(tmp_path):
    with pytest.raises(ValueError, match="Unknown YAPHUB_DB_BACKEND"):
        create_backend("mysql", str(tmp_path / "s.sqlite3"))


async def test_storage_uses_the_backend_it_is_given(tmp_path):
    path = str(tmp_path / "s.sqlite3")
    backend = SqliteBackend(path)
    storage = Storage(path, backend=backend)
    await storage.initialize()
    assert storage.backend is backend
    with closing(storage._connect()) as connection:
        assert connection.execute("pragma journal_mode").fetchone()[0].lower() == "wal"
