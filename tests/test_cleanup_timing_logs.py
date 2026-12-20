"""Logs distinguish gateway receipt, queueing, worker pickup and deletion."""

import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import bot as bot_module
from services.api_recovery import ApiDeferred
from tests.test_lifecycle_recovery import recovery as recovery
from tests.test_voice_state_events import wired as wired


def messages(caplog):
    return [record.getMessage() for record in caplog.records if record.name == 'yaphub']


async def test_last_departure_logged_before_cancellation_await(wired, caplog, monkeypatch):
    caplog.set_level(logging.INFO, logger='yaphub')

    async def cancel_departure(*args):
        assert 'temp_room last_member_left guild=1 channel=200 remaining_members=0' in messages(caplog)

    monkeypatch.setattr(bot_module.bot.lifecycle_recovery, 'cancel_departure', cancel_departure)
    await bot_module.bot.on_voice_state_update(
        wired.member, SimpleNamespace(channel=wired.room), SimpleNamespace(channel=None)
    )


@pytest.mark.parametrize('same_channel', [False, True])
async def test_nonempty_or_unchanged_room_does_not_log_last_departure(wired, caplog, same_channel):
    caplog.set_level(logging.INFO, logger='yaphub')
    if not same_channel:
        wired.room.members = [wired.member]
    await bot_module.bot.on_voice_state_update(
        wired.member, SimpleNamespace(channel=wired.room),
        SimpleNamespace(channel=wired.room if same_channel else None)
    )
    assert not any('last_member_left' in message for message in messages(caplog))


@pytest.mark.parametrize('fails', [False, True])
async def test_empty_cleanup_queued_logged_only_after_persistence(wired, caplog, monkeypatch, fails):
    caplog.set_level(logging.INFO, logger='yaphub')

    async def persist(*args):
        assert not any('cleanup_enqueued' in message for message in messages(caplog))
        if fails:
            raise OSError('storage unavailable')

    monkeypatch.setattr(bot_module.bot.lifecycle_recovery.store, 'cleanup', AsyncMock(side_effect=persist))
    if fails:
        with pytest.raises(OSError):
            await bot_module.YapHubBot.cleanup_temp_channel(bot_module.bot, wired.room, wired.member)
    else:
        await bot_module.YapHubBot.cleanup_temp_channel(bot_module.bot, wired.room, wired.member)
    assert any('cleanup_enqueued' in message for message in messages(caplog)) is not fails


async def test_worker_pickup_precedes_delete_start_and_completion(recovery, caplog):
    r = recovery
    await r.queue.tick()
    room = r.member.voice.channel
    r.world.move(r.member, None)
    await r.store.cleanup(1, room.id, r.member.id)
    caplog.set_level(logging.INFO, logger='yaphub')
    caplog.clear()

    await r.queue.tick(True)

    events = messages(caplog)
    positions = [next(i for i, message in enumerate(events) if message.startswith(event))
                 for event in ('temp_room cleanup_started', 'temp_room delete_started', 'temp_room cleanup_ok')]
    assert positions == sorted(positions)
    assert all('guild=1 channel=200' in events[position] for position in positions)
    assert r.world.deleted_ids == [room.id]


async def test_deferred_cleanup_logs_retry_delay_and_keeps_tracking(recovery, caplog):
    r = recovery
    await r.queue.tick()
    room = r.member.voice.channel
    r.world.move(r.member, None)
    r.world.delete_error = ApiDeferred(600)
    await r.store.cleanup(1, room.id, r.member.id)
    caplog.set_level(logging.INFO, logger='yaphub')

    await r.queue.tick(True)

    assert any('cleanup_retry_scheduled guild=1 channel=200 delay_seconds=600' in message
               for message in messages(caplog))
    assert await r.storage.get_active_temp_channel(room.id) is not None


async def test_protected_empty_room_logs_why_cleanup_waits(recovery, caplog):
    r = recovery
    r.world.move_error = ApiDeferred(600)
    await r.queue.tick()
    await r.store.cleanup(1, 200)
    caplog.set_level(logging.INFO, logger='yaphub')

    await r.queue.tick(True)

    assert any('cleanup_deferred guild=1 channel=200 reason=creation_in_progress' in message
               for message in messages(caplog))
    assert not r.world.deleted_ids
