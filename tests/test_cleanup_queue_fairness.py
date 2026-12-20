"""Reproduce an empty room waiting behind occupied rooms in cleanup."""

import time

import pytest

from tests.test_lifecycle_recovery import recovery as recovery


@pytest.mark.parametrize('backlog', [31, 75])
async def test_empty_room_reached_despite_periodic_sweeps(recovery, monkeypatch, backlog):
    r = recovery
    # Older occupied rooms continually need reconciliation, as in production.
    for index in range(backlog):
        room = r.world.add_channel(1000 + index, members=[r.member])
        await r.storage.create_active_temp_channel(room.id, 1, str(r.profile['id']), 100 + index)
        await r.storage.set_panel_message_id(room.id, 501)
        r.bot.active_temp_channel_ids.add(room.id)
    await r.queue.schedule_reconcile()
    await r.queue.tick()
    target = r.member.voice.channel
    # FakeDiscord.move removes the fixture member from all channels. Restore
    # occupancy of the older rooms with an independent member.
    occupant = r.world.make_member(999)
    for channel in r.world.channels.values():
        if channel.id >= 1000:
            channel.members[:] = [occupant]
    r.world.move(r.member, None)
    await r.store.cleanup(1, target.id, r.member.id)

    now = [time.time()]
    monkeypatch.setattr('services.lifecycle_recovery.time.time', lambda: now[0])
    # Drive the actual worker cadence without sleeping two real minutes.
    for second in range(120):
        if second % 30 == 0:
            await r.queue.scan(enqueue_lobbies=False)
        await r.queue.tick(True)
        now[0] += 1
        if target.id in r.world.deleted_ids:
            break

    assert target.id in r.world.deleted_ids, 'Queued empty room never received cleanup'


async def test_periodic_sweep_preserves_cleanup_retry_deadline(recovery):
    r = recovery
    await r.queue.tick()
    room = r.member.voice.channel
    await r.queue.schedule_reconcile()
    row, = await r.store.rows('pending_cleanup')
    await r.store.cleanup_result(row, 600)
    delayed, = await r.store.rows('pending_cleanup')

    await r.queue.schedule_reconcile()
    after_sweep, = await r.store.rows('pending_cleanup')
    assert after_sweep['due'] == delayed['due']

    # A new gateway departure still wakes the existing work immediately.
    await r.store.cleanup(1, room.id)
    awakened, = await r.store.rows('pending_cleanup')
    assert awakened['due'] == 0
