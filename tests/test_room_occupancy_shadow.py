"""Shadow occupancy tracking (active_temp_channels.empty_since).

Step one of the empty-since cleanup design: the bot records when each room
was first seen empty and logs how that compares with the existing cleanup
path. Nothing here may delete a room.
"""

import logging
import sqlite3
from contextlib import closing
from unittest.mock import AsyncMock

import bot as bot_module
from services import lifecycle_recovery
from storage import Storage
from tests.test_lifecycle_recovery import recovery as recovery
from tests.test_voice_state_events import _dispatch
from tests.test_voice_state_events import wired as wired


async def _since(storage, channel_id):
    return (await storage.get_active_temp_channel(channel_id))["empty_since"]


async def test_migration_adds_empty_since_to_existing_database(tmp_path):
    path = str(tmp_path / "old.sqlite3")
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute(
            "create table active_temp_channels (channel_id text primary key, guild_id text not null,"
            " profile_id text not null, owner_user_id text not null, panel_message_id text,"
            " created_at text not null, last_seen_at text not null)")
        connection.execute("insert into active_temp_channels values('5','1','p','7',null,'t','t')")
    storage = Storage(path)
    await storage.initialize()
    assert await _since(storage, 5) is None


async def test_first_empty_time_is_kept_and_occupancy_clears_it(tmp_path):
    storage = Storage(str(tmp_path / "s.sqlite3"))
    await storage.initialize()
    await storage.create_active_temp_channel(5, 1, "p", 7)
    await storage.create_active_temp_channel(6, 1, "p", 8)

    await storage.record_room_occupancy({5: True}, 100.0)
    await storage.record_room_occupancy({5: True}, 200.0)
    assert await _since(storage, 5) == 100.0  # repeated sightings never reset the wait
    assert await _since(storage, 6) is None  # unobserved rooms are untouched

    await storage.record_room_occupancy({5: False}, 300.0)
    assert await _since(storage, 5) is None


async def test_gateway_events_mark_room_empty_and_occupied(recovery):
    r = recovery
    await r.queue.tick()
    room = r.member.voice.channel
    r.bot.active_temp_channel_ids.add(room.id)

    r.world.move(r.member, None)
    await r.queue.note_occupancy(room)
    assert await _since(r.storage, room.id) is not None

    r.world.move(r.member, room)
    await r.queue.note_occupancy(room)
    assert await _since(r.storage, room.id) is None


async def test_untracked_channel_is_ignored(recovery):
    r = recovery
    r.bot.storage = AsyncMock()
    await r.queue.note_occupancy(r.lobby)
    await r.queue.note_occupancy(None)
    r.bot.storage.record_room_occupancy.assert_not_called()


async def test_shadow_write_failure_never_raises(recovery, caplog):
    r = recovery
    await r.queue.tick()
    room = r.member.voice.channel
    r.bot.active_temp_channel_ids.add(room.id)
    r.bot.storage.record_room_occupancy = AsyncMock(side_effect=sqlite3.OperationalError("locked"))
    with caplog.at_level(logging.ERROR, logger="yaphub"):
        await r.queue.note_occupancy(room)
    assert "occupancy shadow_write_failed" in caplog.text


async def test_sweep_observes_cache_and_reports_stale_empty_rooms_once(recovery, monkeypatch, caplog):
    r = recovery
    await r.queue.tick()
    room = r.member.voice.channel
    # Keep the room out of the cleanup path so it stays tracked while empty.
    r.world.move(r.member, None)
    await r.queue.schedule_reconcile()
    first = await _since(r.storage, room.id)
    assert first is not None
    assert not r.world.deleted_ids  # the shadow sweep itself never deletes

    later = first + lifecycle_recovery.SHADOW_STALE_EMPTY_SECONDS + 1
    monkeypatch.setattr(lifecycle_recovery.time, "time", lambda: later)
    with caplog.at_level(logging.WARNING, logger="yaphub"):
        await r.queue.schedule_reconcile()
        await r.queue.schedule_reconcile()
    assert caplog.text.count("occupancy shadow_stale_empty") == 1
    assert await _since(r.storage, room.id) == first


async def test_sweep_skips_rooms_missing_from_cache(recovery):
    r = recovery
    await r.queue.tick()
    room = r.member.voice.channel
    r.world.channels.pop(room.id)
    await r.queue.schedule_reconcile()
    assert await _since(r.storage, room.id) is None


async def test_cleanup_logs_how_long_the_room_was_empty(recovery, caplog):
    r = recovery
    await r.queue.tick()
    room = r.member.voice.channel
    r.bot.active_temp_channel_ids.add(room.id)
    r.world.move(r.member, None)
    await r.queue.note_occupancy(room)
    await r.store.cleanup(1, room.id, r.member.id)
    with caplog.at_level(logging.INFO, logger="yaphub"):
        await r.queue.tick(True)
    assert room.id in r.world.deleted_ids
    assert "occupancy shadow_reap" in caplog.text


async def test_cleanup_without_shadow_record_logs_disagreement(recovery, caplog):
    r = recovery
    await r.queue.tick()
    room = r.member.voice.channel
    r.world.move(r.member, None)
    await r.store.cleanup(1, room.id, r.member.id)
    with caplog.at_level(logging.INFO, logger="yaphub"):
        await r.queue.tick(True)
    assert room.id in r.world.deleted_ids
    assert "reason=removed_without_empty_since" in caplog.text


async def test_voice_handler_notes_both_channels(wired):
    note = bot_module.bot.lifecycle_recovery.note_occupancy
    await _dispatch(wired.room, wired.lobby, wired.member)
    assert [c.args[0] for c in note.await_args_list] == [wired.room, wired.lobby]


def test_shadow_threshold_is_well_above_cleanup_cadence():
    # Occupied rooms are rechecked every 60s; a lower threshold would report
    # normal cleanup timing as lag.
    assert lifecycle_recovery.SHADOW_STALE_EMPTY_SECONDS > 60
