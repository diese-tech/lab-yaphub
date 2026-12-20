"""Reproduce an empty room waiting behind occupied rooms in cleanup."""

import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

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
    # Keep the fake clock local to the two collaborators instead of replacing
    # time.time on the shared standard-library module for the whole process.
    clock = SimpleNamespace(time=lambda: now[0], monotonic=time.monotonic)
    monkeypatch.setattr('services.lifecycle_recovery.time', clock)
    monkeypatch.setattr('services.recovery_store.time', clock)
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


async def test_departure_runs_before_equally_due_reconcile_work(recovery, monkeypatch):
    r = recovery
    await r.queue.tick()
    room = r.member.voice.channel
    # Startup discovery inserts a generic sweep before the actual leave.
    await r.queue.schedule_reconcile()
    r.world.move(r.member, None)
    await r.store.cleanup(1, room.id, r.member.id)
    run_cleanup = AsyncMock(wraps=r.queue.run_cleanup)
    monkeypatch.setattr(r.queue, 'run_cleanup', run_cleanup)

    await r.queue.tick(True)

    assert run_cleanup.await_args.args[0]['leaver_id'] == str(r.member.id)
    assert room.id in r.world.deleted_ids
