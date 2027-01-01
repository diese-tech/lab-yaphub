import asyncio
import json
import logging
import sqlite3
import time
import uuid
from collections.abc import Sequence
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

from config import (
    DEFAULT_NOTIFICATION_COOLDOWN_SECONDS,
    DEFAULT_TEMP_CHANNEL_PREFIX,
    TELEMETRY_EVENT_DUPLICATE_BLOCKED,
    TELEMETRY_EVENT_RECONCILE_CLEANUP_FAILED,
    TELEMETRY_EVENT_RECONCILE_CLEANUP_OK,
    TELEMETRY_EVENT_ROLLBACK_FAILED_TRACKING_PRESERVED,
    TELEMETRY_EVENT_ROOM_CREATE_FAILED,
    TELEMETRY_EVENT_ROOM_CREATED,
)

from storage_backend import PostgresBackend, SqliteBackend

logger = logging.getLogger("yaphub")


def utc_now_iso() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat()


def _log_shadow_reap(removed: sqlite3.Row, channel_id: int, via: str) -> None:
    """Compare a committed room removal against the shadow occupancy record.

    Shadow-only (empty_since is never used to delete yet). Logged after the
    delete commits, once per removed row, from whichever path removed it.
    """
    empty_since = removed["empty_since"]
    if empty_since is None:
        # The shadow record never saw this room empty: an event was missed,
        # the room was gone before it was observed, or it was removed while
        # occupied (for example a moderator deleting it; see `via`).
        logger.info(
            "occupancy shadow_disagree guild=%s channel=%s reason=removed_without_empty_since via=%s",
            removed["guild_id"], channel_id, via,
        )
    else:
        logger.info(
            "occupancy shadow_reap guild=%s channel=%s empty_for=%.1f via=%s",
            removed["guild_id"], channel_id, time.time() - empty_since, via,
        )


def storable_name(name: str | None) -> str | None:
    """Replace what a database refuses to store (lone surrogates, NUL), so an
    odd display name can never abort tracking a room that already exists."""
    return None if name is None else name.encode("utf-8", "replace").decode().replace("\0", "?")


def _format_name(name: str | None) -> str:
    # JSON quoting, plus escapes for the line separators and text-direction
    # controls it leaves raw: a display name cannot forge or reorder a log line.
    # Zero-width joiners stay, because emoji are built from them.
    quoted = json.dumps("unknown" if name is None else name, ensure_ascii=False)
    return "".join(c if c.isprintable() or c == "\u200d" else f"\\u{ord(c):04x}" for c in quoted)


def _format_open_for(created_at: str) -> str:
    try:
        elapsed = datetime.now(UTC) - datetime.fromisoformat(created_at)
    except (TypeError, ValueError):
        return "unknown"
    minutes, seconds = divmod(max(0, int(elapsed.total_seconds())), 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h{minutes:02d}m" if hours else f"{minutes}m{seconds:02d}s"


def log_room_opened(guild_id: int | str, channel_id: int | str, user_id: int | str, name: str | None) -> None:
    """First of a room's two log lines. Call after its record commits."""
    logger.info(
        "temp_room opened %s (1/2) user=%s guild=%s channel=%s",
        _format_name(name), user_id, guild_id, channel_id,
    )


def _log_room_closed(removed: sqlite3.Row, channel_id: int, via: str) -> None:
    """Second line: names the opener, even if ownership was transferred."""
    logger.info(
        "temp_room closed %s (2/2) user=%s guild=%s channel=%s open_for=%s via=%s",
        _format_name(removed["opened_by_name"]), removed["opened_by_user_id"] or "unknown",
        removed["guild_id"], channel_id, _format_open_for(removed["created_at"]), via,
    )


class Storage:
    """YapHub's persistence API.

    Every public method is async and offloads the blocking database call to a
    worker thread via asyncio.to_thread, so DB I/O never stalls the bot's
    event loop for other guilds. Connections and schema migrations come from
    `backend` (see storage_backend.py): SQLite by default, or PostgreSQL.
    """

    def __init__(self, database_path: str, backend: SqliteBackend | PostgresBackend | None = None) -> None:
        self.database_path = database_path
        self.backend = backend if backend is not None else SqliteBackend(database_path)

    def _connect(self) -> sqlite3.Connection:
        return self.backend.connect()

    async def list_api_cooldowns(self):
        def read():
            with closing(self._connect()) as connection:
                return connection.execute("select * from api_cooldowns").fetchall()
        return await asyncio.to_thread(read)

    async def save_api_cooldown(self, state):
        def write():
            with closing(self._connect()) as connection, connection:
                connection.execute(
                    "insert into api_cooldowns values (?, ?, ?, ?, ?) on conflict(scope_key) do update set "
                    "deadline_utc=case when excluded.deadline_utc > api_cooldowns.deadline_utc "
                    "then excluded.deadline_utc else api_cooldowns.deadline_utc end, attempt=excluded.attempt, "
                    "route_key=excluded.route_key, reason=excluded.reason",
                    (state["scope_key"], state["deadline_utc"], state["attempt"], state["route_key"], state["reason"]),
                )
        await asyncio.to_thread(write)

    async def delete_api_cooldown(self, key):
        def delete():
            with closing(self._connect()) as connection, connection:
                connection.execute("delete from api_cooldowns where scope_key = ?", (key,))
        await asyncio.to_thread(delete)

    async def close(self) -> None:
        """Release backend resources (the Postgres connection pool)."""
        await asyncio.to_thread(self.backend.close)

    async def backup(self, destination):
        """SQLite backup API includes committed WAL state; verify before returning."""
        if self.backend.name != "sqlite":
            raise NotImplementedError("Storage.backup is SQLite-only; back up Postgres with pg_dump")

        def copy():
            target = Path(destination)
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.exists():
                raise FileExistsError(target)
            with closing(self._connect()) as source, closing(sqlite3.connect(target)) as backup:
                source.backup(backup)
                if backup.execute("pragma integrity_check").fetchone()[0] != "ok":
                    raise RuntimeError("Backup integrity check failed")
            return str(target)
        return await asyncio.to_thread(copy)

    async def initialize(self) -> None:
        """Create the database if needed and apply pending schema migrations."""
        await asyncio.to_thread(self.backend.initialize)

    async def get_or_create_guild_config(self, guild_id: int) -> sqlite3.Row:
        return await asyncio.to_thread(self._get_or_create_guild_config, guild_id)

    def _get_or_create_guild_config(self, guild_id: int) -> sqlite3.Row:
        existing = self._get_guild_config(guild_id)
        if existing is not None:
            return existing

        now = utc_now_iso()
        with closing(self._connect()) as connection, connection:
            connection.execute(
                """
                insert into guild_configs (
                    guild_id,
                    temp_channel_prefix,
                    notification_cooldown_seconds,
                    created_at,
                    updated_at
                )
                values (?, ?, ?, ?, ?)
                """,
                (
                    str(guild_id),
                    DEFAULT_TEMP_CHANNEL_PREFIX,
                    DEFAULT_NOTIFICATION_COOLDOWN_SECONDS,
                    now,
                    now,
                ),
            )
        return self._get_guild_config(guild_id)

    async def get_guild_config(self, guild_id: int) -> sqlite3.Row | None:
        return await asyncio.to_thread(self._get_guild_config, guild_id)

    def _get_guild_config(self, guild_id: int) -> sqlite3.Row | None:
        with closing(self._connect()) as connection, connection:
            return connection.execute(
                "select * from guild_configs where guild_id = ?",
                (str(guild_id),),
            ).fetchone()

    async def list_guild_ids_with_profiles(self) -> Sequence[int]:
        """Guild ids with at least one configured profile -- i.e. a guild
        that has actually run /yap setup or /yap profile create, not merely
        one that has a guild_configs row. get_or_create_guild_config() also
        creates a guild_configs row for a guild that only ran /yap config or
        /yap modlog with no profile ever configured, so guild_configs alone
        over-counts "guilds using YapHub"."""
        return await asyncio.to_thread(self._list_guild_ids_with_profiles)

    def _list_guild_ids_with_profiles(self) -> Sequence[int]:
        with closing(self._connect()) as connection, connection:
            rows = connection.execute(
                "select distinct guild_id from temp_vc_profiles"
            ).fetchall()
        return [int(row["guild_id"]) for row in rows]

    async def set_mod_log_channel(self, guild_id: int, channel_id: int | None) -> None:
        await asyncio.to_thread(self._set_mod_log_channel, guild_id, channel_id)

    def _set_mod_log_channel(self, guild_id: int, channel_id: int | None) -> None:
        self._get_or_create_guild_config(guild_id)
        with closing(self._connect()) as connection, connection:
            connection.execute(
                """
                update guild_configs
                set mod_log_channel_id = ?, updated_at = ?
                where guild_id = ?
                """,
                (str(channel_id) if channel_id else None, utc_now_iso(), str(guild_id)),
            )

    async def reset_guild_configuration(self, guild_id: int) -> None:
        await asyncio.to_thread(self._reset_guild_configuration, guild_id)

    def _reset_guild_configuration(self, guild_id: int) -> None:
        with closing(self._connect()) as connection, connection:
            connection.execute(
                "delete from temp_vc_profiles where guild_id = ?",
                (str(guild_id),),
            )
            connection.execute(
                "delete from guild_configs where guild_id = ?",
                (str(guild_id),),
            )

    async def create_profile(
        self,
        guild_id: int,
        name: str,
        join_channel_id: int,
        target_category_id: int | None,
        created_by_user_id: int,
        default_user_limit: int | None = None,
        temp_name_template: str | None = None,
    ) -> sqlite3.Row:
        return await asyncio.to_thread(
            self._create_profile,
            guild_id,
            name,
            join_channel_id,
            target_category_id,
            created_by_user_id,
            default_user_limit,
            temp_name_template,
        )

    def _create_profile(
        self,
        guild_id: int,
        name: str,
        join_channel_id: int,
        target_category_id: int | None,
        created_by_user_id: int,
        default_user_limit: int | None = None,
        temp_name_template: str | None = None,
    ) -> sqlite3.Row:
        self._get_or_create_guild_config(guild_id)
        now = utc_now_iso()
        profile_id = str(uuid.uuid4())

        with closing(self._connect()) as connection, connection:
            connection.execute(
                """
                insert into temp_vc_profiles (
                    id,
                    guild_id,
                    name,
                    join_channel_id,
                    target_category_id,
                    created_by_user_id,
                    default_user_limit,
                    temp_name_template,
                    created_at,
                    updated_at
                )
                values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    profile_id,
                    str(guild_id),
                    name,
                    str(join_channel_id),
                    str(target_category_id) if target_category_id else None,
                    str(created_by_user_id),
                    default_user_limit,
                    temp_name_template,
                    now,
                    now,
                ),
            )

        return self._get_profile(profile_id)

    async def get_profile(self, profile_id: str) -> sqlite3.Row | None:
        return await asyncio.to_thread(self._get_profile, profile_id)

    def _get_profile(self, profile_id: str) -> sqlite3.Row | None:
        with closing(self._connect()) as connection, connection:
            return connection.execute(
                "select * from temp_vc_profiles where id = ?",
                (profile_id,),
            ).fetchone()

    async def get_profile_by_name(self, guild_id: int, name: str) -> sqlite3.Row | None:
        return await asyncio.to_thread(self._get_profile_by_name, guild_id, name)

    def _get_profile_by_name(self, guild_id: int, name: str) -> sqlite3.Row | None:
        with closing(self._connect()) as connection, connection:
            return connection.execute(
                """
                select * from temp_vc_profiles
                where guild_id = ? and lower(name) = lower(?)
                """,
                (str(guild_id), name),
            ).fetchone()

    async def get_profile_by_join_channel(
        self, guild_id: int, join_channel_id: int
    ) -> sqlite3.Row | None:
        return await asyncio.to_thread(
            self._get_profile_by_join_channel, guild_id, join_channel_id
        )

    def _get_profile_by_join_channel(
        self, guild_id: int, join_channel_id: int
    ) -> sqlite3.Row | None:
        with closing(self._connect()) as connection, connection:
            return connection.execute(
                """
                select * from temp_vc_profiles
                where guild_id = ? and join_channel_id = ?
                """,
                (str(guild_id), str(join_channel_id)),
            ).fetchone()

    async def list_profiles(self, guild_id: int) -> Sequence[sqlite3.Row]:
        return await asyncio.to_thread(self._list_profiles, guild_id)

    def _list_profiles(self, guild_id: int) -> Sequence[sqlite3.Row]:
        with closing(self._connect()) as connection, connection:
            return connection.execute(
                """
                select * from temp_vc_profiles
                where guild_id = ?
                order by created_at asc
                """,
                (str(guild_id),),
            ).fetchall()

    async def list_all_profiles(self) -> Sequence[sqlite3.Row]:
        return await asyncio.to_thread(self._list_all_profiles)

    def _list_all_profiles(self) -> Sequence[sqlite3.Row]:
        with closing(self._connect()) as connection, connection:
            return connection.execute(
                "select * from temp_vc_profiles order by created_at asc"
            ).fetchall()

    async def delete_profile(self, profile_id: str) -> None:
        await asyncio.to_thread(self._delete_profile, profile_id)

    def _delete_profile(self, profile_id: str) -> None:
        with closing(self._connect()) as connection, connection:
            connection.execute(
                "delete from temp_vc_profiles where id = ?",
                (profile_id,),
            )

    async def create_active_temp_channel(
        self,
        channel_id: int,
        guild_id: int,
        profile_id: str,
        owner_user_id: int,
        opener_name: str | None = None,
    ) -> None:
        opener_name = storable_name(opener_name)
        await asyncio.to_thread(
            self._create_active_temp_channel, channel_id, guild_id, profile_id, owner_user_id, opener_name
        )
        log_room_opened(guild_id, channel_id, owner_user_id, opener_name)

    def _create_active_temp_channel(
        self,
        channel_id: int,
        guild_id: int,
        profile_id: str,
        owner_user_id: int,
        opener_name: str | None,
    ) -> None:
        now = utc_now_iso()
        with closing(self._connect()) as connection, connection:
            # Replacing the record also resolves the unique (guild_id,
            # owner_user_id) index, so writing a second room for an owner who
            # already has one silently DELETES the first room's record and
            # orphans a live Discord channel -- the incident's failure mode.
            # Callers are required to clear the previous record first
            # (resolve_existing_owned_channel does); if one ever doesn't,
            # this makes the moment loud instead of invisible.
            displaced = connection.execute(
                """
                select channel_id from active_temp_channels
                where guild_id = ? and owner_user_id = ? and channel_id != ?
                """,
                (str(guild_id), str(owner_user_id), str(channel_id)),
            ).fetchall()
            for row in displaced:
                logger.critical(
                    "storage displaced_active_room guild=%s owner=%s "
                    "displaced_channel=%s new_channel=%s",
                    guild_id,
                    owner_user_id,
                    row["channel_id"],
                    channel_id,
                )

            # Delete-then-insert is `insert or replace` spelled portably: it
            # removes the row with this channel_id and any row holding the
            # (guild_id, owner_user_id) slot, then writes the new record.
            connection.execute(
                "delete from active_temp_channels "
                "where channel_id = ? or (guild_id = ? and owner_user_id = ?)",
                (str(channel_id), str(guild_id), str(owner_user_id)),
            )
            connection.execute(
                """
                insert into active_temp_channels (
                    channel_id,
                    guild_id,
                    profile_id,
                    owner_user_id,
                    created_at,
                    last_seen_at,
                    opened_by_user_id,
                    opened_by_name
                )
                values (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(channel_id),
                    str(guild_id),
                    profile_id,
                    str(owner_user_id),
                    now,
                    now,
                    str(owner_user_id),
                    opener_name,
                ),
            )

    async def get_active_temp_channel(self, channel_id: int) -> sqlite3.Row | None:
        return await asyncio.to_thread(self._get_active_temp_channel, channel_id)

    def _get_active_temp_channel(self, channel_id: int) -> sqlite3.Row | None:
        with closing(self._connect()) as connection, connection:
            return connection.execute(
                "select * from active_temp_channels where channel_id = ?",
                (str(channel_id),),
            ).fetchone()

    async def get_active_temp_channel_by_owner(
        self, guild_id: int, owner_user_id: int
    ) -> sqlite3.Row | None:
        return await asyncio.to_thread(
            self._get_active_temp_channel_by_owner, guild_id, owner_user_id
        )

    def _get_active_temp_channel_by_owner(
        self, guild_id: int, owner_user_id: int
    ) -> sqlite3.Row | None:
        with closing(self._connect()) as connection, connection:
            return connection.execute(
                """
                select * from active_temp_channels
                where guild_id = ? and owner_user_id = ?
                limit 1
                """,
                (str(guild_id), str(owner_user_id)),
            ).fetchone()

    async def list_active_temp_channels(self, guild_id: int | None = None) -> Sequence[sqlite3.Row]:
        return await asyncio.to_thread(self._list_active_temp_channels, guild_id)

    def _list_active_temp_channels(self, guild_id: int | None = None) -> Sequence[sqlite3.Row]:
        with closing(self._connect()) as connection, connection:
            if guild_id is None:
                return connection.execute(
                    "select * from active_temp_channels order by created_at asc"
                ).fetchall()

            return connection.execute(
                """
                select * from active_temp_channels
                where guild_id = ?
                order by created_at asc
                """,
                (str(guild_id),),
            ).fetchall()

    async def transfer_active_temp_channel_owner(self, channel_id: int, owner_user_id: int) -> None:
        await asyncio.to_thread(
            self._transfer_active_temp_channel_owner, channel_id, owner_user_id
        )

    def _transfer_active_temp_channel_owner(self, channel_id: int, owner_user_id: int) -> None:
        with closing(self._connect()) as connection, connection:
            connection.execute(
                """
                update active_temp_channels
                set owner_user_id = ?, last_seen_at = ?
                where channel_id = ?
                """,
                (str(owner_user_id), utc_now_iso(), str(channel_id)),
            )

    async def delete_active_temp_channel(self, channel_id: int, *, via: str = "unspecified") -> None:
        removed = await asyncio.to_thread(self._delete_active_temp_channel, channel_id)
        if removed is not None:
            _log_shadow_reap(removed, channel_id, via)
            _log_room_closed(removed, channel_id, via)

    def _delete_active_temp_channel(self, channel_id: int) -> sqlite3.Row | None:
        """Delete a room's records; return the removed row's logged fields.

        The read and the delete are one statement, so `empty_since` is the
        value at the actual deletion boundary, and a second delete of a row
        that is already gone returns None (no double-counted shadow log).
        """
        with closing(self._connect()) as connection, connection:
            removed = connection.execute(
                "delete from active_temp_channels where channel_id = ? "
                "returning guild_id, empty_since, created_at, opened_by_user_id, opened_by_name",
                (str(channel_id),),
            ).fetchone()
            connection.execute(
                "delete from temp_channel_permits where channel_id = ?",
                (str(channel_id),),
            )
            connection.execute(
                "delete from temp_channel_blocks where channel_id = ?",
                (str(channel_id),),
            )
        return removed

    async def add_permit(self, channel_id: int, user_id: int) -> None:
        await asyncio.to_thread(self._add_permit, channel_id, user_id)

    def _add_permit(self, channel_id: int, user_id: int) -> None:
        with closing(self._connect()) as connection, connection:
            connection.execute(
                """
                insert into temp_channel_permits (channel_id, user_id, created_at)
                values (?, ?, ?)
                on conflict do nothing
                """,
                (str(channel_id), str(user_id), utc_now_iso()),
            )

    async def remove_permit(self, channel_id: int, user_id: int) -> None:
        await asyncio.to_thread(self._remove_permit, channel_id, user_id)

    def _remove_permit(self, channel_id: int, user_id: int) -> None:
        with closing(self._connect()) as connection, connection:
            connection.execute(
                "delete from temp_channel_permits where channel_id = ? and user_id = ?",
                (str(channel_id), str(user_id)),
            )

    async def list_permits(self, channel_id: int) -> Sequence[sqlite3.Row]:
        return await asyncio.to_thread(self._list_permits, channel_id)

    def _list_permits(self, channel_id: int) -> Sequence[sqlite3.Row]:
        with closing(self._connect()) as connection, connection:
            return connection.execute(
                """
                select * from temp_channel_permits
                where channel_id = ?
                order by created_at asc
                """,
                (str(channel_id),),
            ).fetchall()

    async def add_block(self, channel_id: int, user_id: int) -> None:
        await asyncio.to_thread(self._add_block, channel_id, user_id)

    def _add_block(self, channel_id: int, user_id: int) -> None:
        with closing(self._connect()) as connection, connection:
            connection.execute(
                """
                insert into temp_channel_blocks (channel_id, user_id, created_at)
                values (?, ?, ?)
                on conflict do nothing
                """,
                (str(channel_id), str(user_id), utc_now_iso()),
            )

    async def remove_block(self, channel_id: int, user_id: int) -> None:
        await asyncio.to_thread(self._remove_block, channel_id, user_id)

    def _remove_block(self, channel_id: int, user_id: int) -> None:
        with closing(self._connect()) as connection, connection:
            connection.execute(
                "delete from temp_channel_blocks where channel_id = ? and user_id = ?",
                (str(channel_id), str(user_id)),
            )

    async def list_blocks(self, channel_id: int) -> Sequence[sqlite3.Row]:
        return await asyncio.to_thread(self._list_blocks, channel_id)

    def _list_blocks(self, channel_id: int) -> Sequence[sqlite3.Row]:
        with closing(self._connect()) as connection, connection:
            return connection.execute(
                """
                select * from temp_channel_blocks
                where channel_id = ?
                order by created_at asc
                """,
                (str(channel_id),),
            ).fetchall()

    async def touch_active_temp_channel(self, channel_id: int) -> None:
        await asyncio.to_thread(self._touch_active_temp_channel, channel_id)

    def _touch_active_temp_channel(self, channel_id: int) -> None:
        with closing(self._connect()) as connection, connection:
            connection.execute(
                """
                update active_temp_channels
                set last_seen_at = ?
                where channel_id = ?
                """,
                (utc_now_iso(), str(channel_id)),
            )

    async def record_room_occupancy(self, observations: dict[int, bool], now: float) -> None:
        """Record observed occupancy for tracked rooms in one transaction.

        `observations` maps channel id to True when the room was seen empty.
        An empty room keeps the time it was FIRST seen empty, so repeated
        events and sweeps never reset how long it has been waiting. Any
        occupied observation clears it. Rooms with no observation (unknown,
        e.g. an unavailable guild) are left untouched.
        """
        if observations:
            await asyncio.to_thread(self._record_room_occupancy, observations, now)

    def _record_room_occupancy(self, observations: dict[int, bool], now: float) -> None:
        with closing(self._connect()) as connection, connection:
            for channel_id, empty in observations.items():
                if empty:
                    connection.execute(
                        "update active_temp_channels set empty_since = coalesce(empty_since, ?) "
                        "where channel_id = ?",
                        (now, str(channel_id)),
                    )
                else:
                    connection.execute(
                        "update active_temp_channels set empty_since = null where channel_id = ?",
                        (str(channel_id),),
                    )

    async def set_panel_message_id(self, channel_id: int, message_id: int) -> None:
        await asyncio.to_thread(self._set_panel_message_id, channel_id, message_id)

    def _set_panel_message_id(self, channel_id: int, message_id: int) -> None:
        with closing(self._connect()) as connection, connection:
            connection.execute(
                """
                update active_temp_channels
                set panel_message_id = ?
                where channel_id = ?
                """,
                (str(message_id), str(channel_id)),
            )

    # --- telemetry -----------------------------------------------------
    #
    # Durable and deliberately separate from active_temp_channels: these
    # rows are never touched by room creation/cleanup/reconciliation and
    # survive it. See schema.sql and services/telemetry.py for the full
    # design (why daily buckets instead of a raw event log, and the
    # pseudonymization boundary for user_key/guild_key).

    async def record_telemetry_event(self, event_type: str) -> None:
        await asyncio.to_thread(self._record_telemetry_event, event_type)

    def _record_telemetry_event(self, event_type: str) -> None:
        day = datetime.now(UTC).date().isoformat()
        with closing(self._connect()) as connection, connection:
            connection.execute(
                """
                insert into telemetry_daily_counts (day, event_type, count)
                values (?, ?, 1)
                on conflict (day, event_type) do update set count = telemetry_daily_counts.count + 1
                """,
                (day, event_type),
            )

    async def record_known_user(self, user_key: str) -> None:
        await asyncio.to_thread(self._record_known_user, user_key)

    def _record_known_user(self, user_key: str) -> None:
        with closing(self._connect()) as connection, connection:
            connection.execute(
                """
                insert into telemetry_known_users (user_key, first_seen_at)
                values (?, ?)
                on conflict do nothing
                """,
                (user_key, utc_now_iso()),
            )

    async def record_known_guild(self, guild_key: str) -> None:
        await asyncio.to_thread(self._record_known_guild, guild_key)

    def _record_known_guild(self, guild_key: str) -> None:
        with closing(self._connect()) as connection, connection:
            connection.execute(
                """
                insert into telemetry_known_guilds (guild_key, first_seen_at)
                values (?, ?)
                on conflict do nothing
                """,
                (guild_key, utc_now_iso()),
            )

    async def get_telemetry_summary(self) -> dict[str, int]:
        return await asyncio.to_thread(self._get_telemetry_summary)

    def _get_telemetry_summary(self) -> dict[str, int]:
        """Derive every product/adoption and reliability metric telemetry
        storage can answer, in one call.

        7d/30d are trailing calendar-day windows in UTC, inclusive of
        today: "7d" sums today plus the 6 days before it, "30d" sums today
        plus the 29 days before it. This is the one place that definition
        is implemented; tests assert against it here rather than
        re-deriving it, so it cannot drift between what is stored and what
        is reported.
        """
        today = datetime.now(UTC).date()
        window_7d_start = (today - timedelta(days=6)).isoformat()
        window_30d_start = (today - timedelta(days=29)).isoformat()

        with closing(self._connect()) as connection, connection:
            totals: dict[str, int] = {
                row["event_type"]: row["total"]
                for row in connection.execute(
                    """
                    select event_type, sum(count) as total
                    from telemetry_daily_counts
                    group by event_type
                    """
                )
            }
            rooms_created_7d = connection.execute(
                """
                select coalesce(sum(count), 0) as total from telemetry_daily_counts
                where event_type = ? and day >= ?
                """,
                (TELEMETRY_EVENT_ROOM_CREATED, window_7d_start),
            ).fetchone()["total"]
            rooms_created_30d = connection.execute(
                """
                select coalesce(sum(count), 0) as total from telemetry_daily_counts
                where event_type = ? and day >= ?
                """,
                (TELEMETRY_EVENT_ROOM_CREATED, window_30d_start),
            ).fetchone()["total"]
            unique_users_served_total = connection.execute(
                "select count(*) as total from telemetry_known_users"
            ).fetchone()["total"]
            unique_guilds_served_total = connection.execute(
                "select count(*) as total from telemetry_known_guilds"
            ).fetchone()["total"]
            # Not telemetry storage -- temp_vc_profiles is existing durable
            # config, included here purely as a convenience so one call
            # answers every metric the product-stats surface needs.
            active_profiles = connection.execute(
                "select count(*) as total from temp_vc_profiles"
            ).fetchone()["total"]

        return {
            "rooms_created_total": totals.get(TELEMETRY_EVENT_ROOM_CREATED, 0),
            "rooms_created_7d": rooms_created_7d,
            "rooms_created_30d": rooms_created_30d,
            "unique_users_served_total": unique_users_served_total,
            "unique_guilds_served_total": unique_guilds_served_total,
            "active_profiles": active_profiles,
            "room_create_failed_total": totals.get(TELEMETRY_EVENT_ROOM_CREATE_FAILED, 0),
            "duplicate_blocked_total": totals.get(TELEMETRY_EVENT_DUPLICATE_BLOCKED, 0),
            "rollback_failed_tracking_preserved_total": totals.get(
                TELEMETRY_EVENT_ROLLBACK_FAILED_TRACKING_PRESERVED, 0
            ),
            "reconcile_cleanup_ok_total": totals.get(TELEMETRY_EVENT_RECONCILE_CLEANUP_OK, 0),
            "reconcile_cleanup_failed_total": totals.get(
                TELEMETRY_EVENT_RECONCILE_CLEANUP_FAILED, 0
            ),
        }

    # --- public stats snapshot ------------------------------------------
    #
    # The one cached payload the public stats endpoint serves. `payload` is
    # stored pre-built (already passed through the field allowlist in
    # services/public_stats.py) so this layer never needs to know which
    # fields are safe to expose -- it only ever stores and returns exactly
    # what it was given.

    async def save_public_stats_snapshot(self, as_of: str, payload: str) -> None:
        await asyncio.to_thread(self._save_public_stats_snapshot, as_of, payload)

    def _save_public_stats_snapshot(self, as_of: str, payload: str) -> None:
        with closing(self._connect()) as connection, connection:
            connection.execute(
                """
                insert into public_stats_snapshot (id, as_of, payload)
                values (1, ?, ?)
                on conflict (id) do update set as_of = excluded.as_of, payload = excluded.payload
                """,
                (as_of, payload),
            )

    async def get_public_stats_snapshot(self) -> sqlite3.Row | None:
        return await asyncio.to_thread(self._get_public_stats_snapshot)

    def _get_public_stats_snapshot(self) -> sqlite3.Row | None:
        with closing(self._connect()) as connection, connection:
            return connection.execute(
                "select as_of, payload from public_stats_snapshot where id = 1"
            ).fetchone()

    async def get_telemetry_backfill_secret_fingerprint(self) -> str | None:
        return await asyncio.to_thread(self._get_telemetry_backfill_secret_fingerprint)

    def _get_telemetry_backfill_secret_fingerprint(self) -> str | None:
        with closing(self._connect()) as connection, connection:
            row = connection.execute(
                "select secret_fingerprint from telemetry_backfill_state where id = 1"
            ).fetchone()
        return row["secret_fingerprint"] if row is not None else None

    async def set_telemetry_backfill_secret_fingerprint(self, fingerprint: str) -> None:
        await asyncio.to_thread(self._set_telemetry_backfill_secret_fingerprint, fingerprint)

    def _set_telemetry_backfill_secret_fingerprint(self, fingerprint: str) -> None:
        with closing(self._connect()) as connection, connection:
            connection.execute(
                """
                insert into telemetry_backfill_state (id, secret_fingerprint, updated_at)
                values (1, ?, ?)
                on conflict (id) do update set
                    secret_fingerprint = excluded.secret_fingerprint,
                    updated_at = excluded.updated_at
                """,
                (fingerprint, utc_now_iso()),
            )
