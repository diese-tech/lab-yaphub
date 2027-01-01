"""Paired room logs: one `opened (1/2)` and one `closed (2/2)` per temp room,
both naming the member who opened it, whatever happens in between."""

import logging
import re
from datetime import UTC, datetime, timedelta

import pytest

import bot as bot_module
from storage import Storage, _format_open_for
from tests.conftest import forbidden
from tests.test_lifecycle_recovery import recovery as recovery

OPENED = 'temp_room opened "Sir_Scoobthy" (1/2) user=7 guild=1 channel=200'
CLOSED = r'temp_room closed "Sir_Scoobthy" \(2/2\) user=7 guild=1 channel=200 open_for=0m\d\ds via='


@pytest.fixture(autouse=True)
def _capture_info(caplog):
    caplog.set_level(logging.INFO, logger="yaphub")


def pair_logs(caplog):
    # caplog.messages covers only the current phase; `opened` logs during setup.
    records = caplog.get_records("setup") + caplog.get_records("call")
    return [m for m in (r.getMessage() for r in records) if re.match("temp_room (opened|closed) ", m)]


@pytest.fixture
async def opened(recovery, caplog):
    """A room created by the production join path, with its opened log checked."""
    recovery.member.display_name = "Sir_Scoobthy"
    await recovery.queue.tick()
    assert pair_logs(caplog) == [OPENED]
    return recovery


@pytest.fixture
async def storage(tmp_path):
    storage = Storage(str(tmp_path / "s.sqlite3"))
    await storage.initialize()
    return storage


def assert_closed_once(caplog, via):
    first, second = pair_logs(caplog)
    assert first == OPENED
    assert re.fullmatch(CLOSED + via, second)


@pytest.mark.parametrize("renamed_to", [None, "New Name"])
async def test_join_and_departure_log_one_matching_pair(opened, caplog, renamed_to):
    r = opened
    if renamed_to:
        r.member.display_name = renamed_to
    r.world.move(r.member, None)
    await r.store.cleanup(1, 200, r.member.id)
    await r.queue.tick(True)
    assert r.world.deleted_ids == [200]
    assert_closed_once(caplog, "departure")


async def test_close_names_the_opener_after_ownership_transfer(opened, caplog):
    await opened.storage.transfer_active_temp_channel_owner(200, 99)
    assert (await opened.storage.get_active_temp_channel(200))["owner_user_id"] == "99"
    await opened.storage.delete_active_temp_channel(200, via="departure")
    assert_closed_once(caplog, "departure")


async def test_close_after_restart_keeps_the_name(opened, caplog):
    restarted = Storage(opened.storage.database_path)
    await restarted.initialize()
    await restarted.delete_active_temp_channel(200, via="reconcile")
    assert_closed_once(caplog, "reconcile")


async def test_moderator_deletion_closes_the_pair(opened, caplog, monkeypatch):
    for name in ("storage", "lifecycle_recovery", "active_temp_channel_ids"):
        monkeypatch.setattr(bot_module.bot, name, getattr(opened.bot, name))
    assert 200 in bot_module.bot.active_temp_channel_ids
    await bot_module.bot.on_guild_channel_delete(opened.world.get_channel(200))
    assert_closed_once(caplog, "channel_delete")


async def test_racing_deletes_log_one_close(opened, caplog):
    await opened.storage.delete_active_temp_channel(200, via="departure")
    await opened.storage.delete_active_temp_channel(200, via="channel_delete")
    assert_closed_once(caplog, "departure")


async def test_reattaching_a_tracked_room_logs_nothing_and_keeps_the_opener(opened, caplog):
    intent, = await opened.store.rows("creation_intents")
    await opened.store.attach(intent, 200, opener_name="Someone Else")
    assert pair_logs(caplog) == [OPENED]
    await opened.storage.delete_active_temp_channel(200, via="departure")
    assert_closed_once(caplog, "departure")


async def test_failed_discord_delete_logs_no_close(opened, caplog):
    r = opened
    r.world.move(r.member, None)
    r.world.delete_error = forbidden()
    await r.store.cleanup(1, 200, r.member.id)
    await r.queue.tick(True)
    r.world.channels[200].delete.assert_awaited()
    assert pair_logs(caplog) == [OPENED]


async def test_room_from_before_the_migration_closes_as_unknown(opened, caplog):
    await opened.store.transaction(lambda c: c.execute(
        "update active_temp_channels set opened_by_user_id=null, opened_by_name=null"))
    await opened.storage.delete_active_temp_channel(200, via="departure")
    assert re.fullmatch(
        r'temp_room closed "unknown" \(2/2\) user=unknown guild=1 channel=200 open_for=0m\d\ds via=departure',
        pair_logs(caplog)[1])


@pytest.mark.parametrize(("name", "logged"), [
    ('A" (1/2)\ntemp_room closed "B" (2/2)', r'"A\" (1/2)\ntemp_room closed \"B\" (2/2)"'),
    ("Zoë 🚀 日本 👩\u200d🚀", '"Zoë 🚀 日本 👩\u200d🚀"'),
    ("a\u2028b\u202ec", r'"a\u2028b\u202ec"'),
    ("a\ud800b\0c", '"a?b?c"'),  # a database refuses both characters
])
async def test_awkward_names_stay_readable_on_one_line(storage, caplog, name, logged):
    await storage.create_active_temp_channel(500, 1, "p", 42, opener_name=name)
    await storage.delete_active_temp_channel(500, via="departure")
    first, second = pair_logs(caplog)
    assert first == f"temp_room opened {logged} (1/2) user=42 guild=1 channel=500"
    assert second.startswith(f"temp_room closed {logged} (2/2) user=42 guild=1 channel=500 ")
    assert len((first + second).splitlines()) == 1


async def test_unstorable_name_does_not_stop_a_room_being_tracked(recovery, caplog):
    recovery.member.display_name = "a\ud800b\0"
    await recovery.queue.tick()
    assert pair_logs(caplog) == ['temp_room opened "a?b?" (1/2) user=7 guild=1 channel=200']
    assert await recovery.storage.get_active_temp_channel(200) is not None


@pytest.mark.parametrize(("age", "expected"), [
    # Two values where a second may tick over between building and formatting.
    (timedelta(minutes=4, seconds=7), {"4m07s", "4m08s"}),
    (timedelta(hours=1), {"1h00m"}),
    (timedelta(hours=3, minutes=5, seconds=20), {"3h05m"}),
    (timedelta(hours=27), {"27h00m"}),
    (timedelta(hours=-1), {"0m00s"}),  # clock skew: never negative
])
def test_open_for_duration(age, expected):
    assert _format_open_for((datetime.now(UTC) - age).isoformat()) in expected


@pytest.mark.parametrize("created_at", ["not a date", "", None])
def test_open_for_unparseable_is_unknown(created_at):
    assert _format_open_for(created_at) == "unknown"
