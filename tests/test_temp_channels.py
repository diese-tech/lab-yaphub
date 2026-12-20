"""Tests for services/temp_channels.py."""

from __future__ import annotations

import asyncio
import types
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, Mock, patch

import discord
import pytest

from config import RECONCILE_MIN_ROOM_AGE_SECONDS
from services.temp_channels import create_temp_room, reconcile_active_temp_channels
from storage import Storage
from tests.conftest import (
    make_category,
    make_guild,
    make_member,
    make_message,
    make_voice_channel,
)


def _iso_seconds_ago(seconds: float) -> str:
    return (datetime.now(UTC) - timedelta(seconds=seconds)).replace(microsecond=0).isoformat()


def _row(**overrides) -> dict:
    row = {
        "channel_id": "500",
        "guild_id": "1",
        "profile_id": "profile-1",
        "owner_user_id": "42",
        "panel_message_id": None,
        # Old enough that reconcile treats an empty room as a real orphan;
        # the young-room grace window has its own tests.
        "created_at": _iso_seconds_ago(RECONCILE_MIN_ROOM_AGE_SECONDS * 10),
    }
    row.update(overrides)
    return row


def _make_bot(*, guild=None, get_guild=None, fetch_channel=None):
    storage = types.SimpleNamespace(
        list_active_temp_channels=AsyncMock(return_value=[]),
        delete_active_temp_channel=AsyncMock(),
        touch_active_temp_channel=AsyncMock(),
        set_panel_message_id=AsyncMock(),
        list_permits=AsyncMock(return_value=[]),
    )
    bot = types.SimpleNamespace(
        storage=storage,
        get_guild=get_guild or Mock(return_value=guild),
        fetch_channel=fetch_channel or AsyncMock(return_value=None),
        active_temp_channel_ids=set(),
    )
    return bot


# --- reconcile_active_temp_channels: stale records ----------------------


async def test_reconcile_keeps_record_when_guild_is_not_cached():
    # A guild missing from the cache is not proof YapHub left it -- an outage
    # or an incomplete startup looks identical. Deleting the record here
    # would turn every live room in that guild into an untracked orphan the
    # moment the guild came back, which is the incident's failure mode.
    row = _row()
    bot = _make_bot(get_guild=Mock(return_value=None))
    bot.storage.list_active_temp_channels = AsyncMock(return_value=[row])

    await reconcile_active_temp_channels(bot)

    bot.storage.delete_active_temp_channel.assert_not_called()
    assert bot.active_temp_channel_ids == {500}


async def test_reconcile_deletes_record_for_missing_channel():
    row = _row()
    guild = make_guild(1)
    guild.get_channel = Mock(return_value=None)
    bot = _make_bot(guild=guild, fetch_channel=AsyncMock(side_effect=discord.NotFound(
        types.SimpleNamespace(status=404, reason="Not Found"), "Unknown Channel"
    )))
    bot.storage.list_active_temp_channels = AsyncMock(return_value=[row])

    await reconcile_active_temp_channels(bot)

    bot.storage.delete_active_temp_channel.assert_awaited_once_with(500, via="not_found")
    assert bot.active_temp_channel_ids == set()


async def test_reconcile_deletes_empty_room():
    row = _row()
    guild = make_guild(1)
    channel = make_voice_channel(500, guild, members=[])
    guild.get_channel = Mock(return_value=channel)
    bot = _make_bot(guild=guild)
    bot.storage.list_active_temp_channels = AsyncMock(return_value=[row])

    await reconcile_active_temp_channels(bot)

    channel.delete.assert_awaited_once()
    bot.storage.delete_active_temp_channel.assert_awaited_once_with(500, via="reconcile")
    assert bot.active_temp_channel_ids == set()


async def test_reconcile_keeps_and_touches_non_empty_room():
    row = _row(panel_message_id="777")  # already has a panel -- no backfill
    guild = make_guild(1)
    member = make_member(9, guild)
    channel = make_voice_channel(500, guild, members=[member])
    guild.get_channel = Mock(return_value=channel)
    bot = _make_bot(guild=guild)
    bot.storage.list_active_temp_channels = AsyncMock(return_value=[row])

    with patch("services.temp_channels.send_room_panel", new=AsyncMock()) as send_panel:
        await reconcile_active_temp_channels(bot)

    bot.storage.touch_active_temp_channel.assert_awaited_once_with(500)
    bot.storage.delete_active_temp_channel.assert_not_called()
    send_panel.assert_not_called()
    assert bot.active_temp_channel_ids == {500}


# --- panel_message_id backfill -------------------------------------------


async def test_reconcile_backfills_panel_message_when_owner_present():
    row = _row(panel_message_id=None)
    guild = make_guild(1)
    owner = make_member(42, guild)
    guild.get_member = Mock(return_value=owner)
    channel = make_voice_channel(500, guild, members=[owner])
    guild.get_channel = Mock(return_value=channel)
    bot = _make_bot(guild=guild)
    bot.storage.list_active_temp_channels = AsyncMock(return_value=[row])

    panel_message = make_message(message_id=888)
    with patch(
        "services.temp_channels.send_room_panel", new=AsyncMock(return_value=panel_message)
    ) as send_panel:
        await reconcile_active_temp_channels(bot)

    send_panel.assert_awaited_once_with(channel, owner, locked=False, hidden=False, permitted=())
    bot.storage.set_panel_message_id.assert_awaited_once_with(500, 888)


async def test_reconcile_backfills_panel_message_with_actual_locked_hidden_state():
    # The backfilled panel must reflect the room's real current state, not
    # just post with unlocked/visible defaults -- this room predates
    # panel_message_id but was already locked and hidden.
    import discord

    row = _row(panel_message_id=None)
    guild = make_guild(1)
    owner = make_member(42, guild)
    guild.get_member = Mock(return_value=owner)
    channel = make_voice_channel(500, guild, members=[owner])
    channel.overwrites[guild.default_role] = discord.PermissionOverwrite(
        connect=False, view_channel=False
    )
    guild.get_channel = Mock(return_value=channel)
    bot = _make_bot(guild=guild)
    bot.storage.list_active_temp_channels = AsyncMock(return_value=[row])
    bot.storage.list_permits = AsyncMock(return_value=[{"user_id": "42"}])

    panel_message = make_message(message_id=888)
    with patch(
        "services.temp_channels.send_room_panel", new=AsyncMock(return_value=panel_message)
    ) as send_panel:
        await reconcile_active_temp_channels(bot)

    send_panel.assert_awaited_once_with(
        channel, owner, locked=True, hidden=True, permitted=(owner,)
    )


async def test_reconcile_skips_backfill_when_owner_left_guild():
    row = _row(panel_message_id=None)
    guild = make_guild(1)
    guild.get_member = Mock(return_value=None)  # owner no longer in guild
    member = make_member(9, guild)
    channel = make_voice_channel(500, guild, members=[member])
    guild.get_channel = Mock(return_value=channel)
    bot = _make_bot(guild=guild)
    bot.storage.list_active_temp_channels = AsyncMock(return_value=[row])

    with patch("services.temp_channels.send_room_panel", new=AsyncMock()) as send_panel:
        await reconcile_active_temp_channels(bot)

    send_panel.assert_not_called()
    bot.storage.set_panel_message_id.assert_not_called()
    # The room itself is still tracked; only the backfill is deferred.
    assert bot.active_temp_channel_ids == {500}


async def test_reconcile_does_not_backfill_when_panel_already_set():
    row = _row(panel_message_id="777")
    guild = make_guild(1)
    owner = make_member(42, guild)
    guild.get_member = Mock(return_value=owner)
    channel = make_voice_channel(500, guild, members=[owner])
    guild.get_channel = Mock(return_value=channel)
    bot = _make_bot(guild=guild)
    bot.storage.list_active_temp_channels = AsyncMock(return_value=[row])

    with patch("services.temp_channels.send_room_panel", new=AsyncMock()) as send_panel:
        await reconcile_active_temp_channels(bot)

    send_panel.assert_not_called()
    bot.storage.set_panel_message_id.assert_not_called()


# --- refcounted user_creation_locks under concurrency ----------------------


async def test_create_temp_room_lock_evicted_after_concurrent_calls():
    guild = make_guild(1)
    member = make_member(7, guild)
    lobby = make_voice_channel(100, guild, category=None)

    created_channels = []

    async def _create_voice_channel(**kwargs):
        channel = make_voice_channel(200 + len(created_channels), guild)
        created_channels.append(channel)
        return channel

    guild.create_voice_channel = AsyncMock(side_effect=_create_voice_channel)

    storage = types.SimpleNamespace(
        get_active_temp_channel_by_owner=AsyncMock(return_value=None),
        get_guild_config=AsyncMock(return_value=None),
        create_active_temp_channel=AsyncMock(),
        delete_active_temp_channel=AsyncMock(),
        set_panel_message_id=AsyncMock(),
    )
    bot = types.SimpleNamespace(
        storage=storage,
        active_temp_channel_ids=set(),
        user_creation_locks={},
        get_guild=Mock(return_value=guild),
        fetch_channel=AsyncMock(return_value=None),
    )

    profile = {
        "id": "profile-1",
        "target_category_id": None,
        "default_user_limit": None,
        "temp_name_template": None,
    }

    with patch(
        "services.temp_channels.send_room_panel",
        new=AsyncMock(return_value=make_message(message_id=1)),
    ), patch("services.temp_channels.notify_duplicate_room", new=AsyncMock()):
        await asyncio.gather(
            *(create_temp_room(bot, member, lobby, profile) for _ in range(5))
        )

    assert bot.user_creation_locks == {}


async def test_failed_move_and_cleanup_keeps_room_tracked_and_prevents_duplicate(tmp_path):
    guild = make_guild(1)
    member = make_member(7, guild)
    lobby = make_voice_channel(100, guild, category=None)
    created_channels = {}

    async def _create_voice_channel(**kwargs):
        channel_id = 200 + len(created_channels)
        channel = make_voice_channel(channel_id, guild, members=[])
        channel.delete.side_effect = _forbidden()
        created_channels[channel_id] = channel
        return channel

    guild.create_voice_channel = AsyncMock(side_effect=_create_voice_channel)
    guild.get_channel = Mock(side_effect=lambda channel_id: created_channels.get(channel_id))
    member.move_to.side_effect = _forbidden()

    storage = Storage(str(tmp_path / "yaphub.db"))
    await storage.initialize()
    bot = types.SimpleNamespace(
        storage=storage,
        active_temp_channel_ids=set(),
        user_creation_locks={},
        fetch_channel=AsyncMock(return_value=None),
    )
    profile = {
        "id": "profile-1",
        "target_category_id": None,
        "default_user_limit": None,
        "temp_name_template": None,
    }

    with patch("services.temp_channels.notify_duplicate_room", new=AsyncMock()):
        await create_temp_room(bot, member, lobby, profile)
        await create_temp_room(bot, member, lobby, profile)

    guild.create_voice_channel.assert_awaited_once()
    assert bot.active_temp_channel_ids == {200}
    record = await storage.get_active_temp_channel(200)
    assert record is not None


# --- an unfetchable channel is not proof the room is gone -----------------


def _forbidden() -> discord.Forbidden:
    return discord.Forbidden(
        types.SimpleNamespace(status=403, reason="Forbidden"), "Missing Access"
    )


def _server_error() -> discord.HTTPException:
    return discord.HTTPException(
        types.SimpleNamespace(status=503, reason="Service Unavailable"), "boom"
    )


@pytest.mark.parametrize("error", [_forbidden(), _server_error()])
async def test_reconcile_keeps_record_when_channel_cannot_be_fetched(error):
    # A 403 is what a hidden room looks like to a bot that was denied
    # View Channel; a 5xx is just a bad minute for the API. Deleting the
    # record on either untracks a live room permanently -- cleanup stops
    # firing for it and it outlives everyone in it.
    row = _row()
    guild = make_guild(1)
    guild.get_channel = Mock(return_value=None)
    bot = _make_bot(guild=guild, fetch_channel=AsyncMock(side_effect=error))
    bot.storage.list_active_temp_channels = AsyncMock(return_value=[row])

    await reconcile_active_temp_channels(bot)

    bot.storage.delete_active_temp_channel.assert_not_called()
    assert bot.active_temp_channel_ids == {500}


async def test_create_temp_room_aborts_when_existing_room_cannot_be_confirmed_gone():
    # Creating a second room here would fire `insert or replace` over the
    # first room's record and orphan it.
    guild = make_guild(1)
    member = make_member(7, guild)
    lobby = make_voice_channel(100, guild, category=None)

    storage = types.SimpleNamespace(
        get_active_temp_channel_by_owner=AsyncMock(return_value={"channel_id": "500"}),
        get_guild_config=AsyncMock(return_value=None),
        create_active_temp_channel=AsyncMock(),
        delete_active_temp_channel=AsyncMock(),
        set_panel_message_id=AsyncMock(),
    )
    bot = types.SimpleNamespace(
        storage=storage,
        active_temp_channel_ids={500},
        user_creation_locks={},
        get_guild=Mock(return_value=guild),
        fetch_channel=AsyncMock(side_effect=_forbidden()),
    )

    profile = {
        "id": "profile-1",
        "target_category_id": None,
        "default_user_limit": None,
        "temp_name_template": None,
    }

    with patch("services.temp_channels.notify_duplicate_room", new=AsyncMock()):
        await create_temp_room(bot, member, lobby, profile)

    guild.create_voice_channel.assert_not_called()
    storage.delete_active_temp_channel.assert_not_called()
    assert bot.active_temp_channel_ids == {500}


# --- lobby overwrites carry into new rooms --------------------------------


def _creation_bot(guild):
    storage = types.SimpleNamespace(
        get_active_temp_channel_by_owner=AsyncMock(return_value=None),
        get_guild_config=AsyncMock(return_value=None),
        create_active_temp_channel=AsyncMock(),
        delete_active_temp_channel=AsyncMock(),
        set_panel_message_id=AsyncMock(),
    )
    return types.SimpleNamespace(
        storage=storage,
        active_temp_channel_ids=set(),
        user_creation_locks={},
        get_guild=Mock(return_value=guild),
        fetch_channel=AsyncMock(return_value=None),
    )


_PROFILE = {
    "id": "profile-1",
    "target_category_id": None,
    "default_user_limit": None,
    "temp_name_template": None,
}


async def _create_with_lobby(lobby_overwrites, *, create_side_effect=None):
    guild = make_guild(1)
    member = make_member(7, guild)
    category = make_category(50, guild)
    category.overwrites[guild.default_role] = discord.PermissionOverwrite(connect=False)
    lobby = make_voice_channel(100, guild, category=category)
    lobby.overwrites = dict(category.overwrites) | lobby_overwrites
    guild.create_voice_channel = AsyncMock(
        side_effect=create_side_effect, return_value=make_voice_channel(200, guild)
    )
    with patch("services.temp_channels.send_room_panel", new=AsyncMock()):
        await create_temp_room(_creation_bot(guild), member, lobby, _PROFILE)
    return guild


async def test_new_room_inherits_lobby_role_grants():
    advisor_role = Mock(spec=discord.Role)
    guild = await _create_with_lobby({advisor_role: discord.PermissionOverwrite(connect=True)})

    overwrites = guild.create_voice_channel.await_args.kwargs["overwrites"]
    assert overwrites[advisor_role].connect is True
    assert overwrites[guild.default_role].connect is False


async def test_synced_lobby_sends_no_explicit_overwrites():
    guild = await _create_with_lobby({})

    assert "overwrites" not in guild.create_voice_channel.await_args.kwargs


async def test_rejected_lobby_overwrites_fall_back_to_category():
    advisor_role = Mock(spec=discord.Role)
    created = make_voice_channel(200, make_guild(1))
    calls = []

    async def _create(**kwargs):
        calls.append(kwargs)
        if "overwrites" in kwargs:
            raise discord.Forbidden(Mock(status=403, reason="Forbidden"), "Missing Permissions")
        return created

    await _create_with_lobby(
        {advisor_role: discord.PermissionOverwrite(priority_speaker=True)},
        create_side_effect=_create,
    )

    assert len(calls) == 2
    assert "overwrites" not in calls[1]
