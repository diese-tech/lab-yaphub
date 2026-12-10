"""Tests for services/permissions.py.

These cover the hide/unhide (and the identical lock/unlock) overwrite maths
directly, because that is where a hidden room can quietly become a room
YapHub itself can no longer see or clean up.
"""

from __future__ import annotations

import types
from unittest.mock import AsyncMock, Mock

import discord
import pytest

from services.permissions import (
    hide_temp_channel,
    is_hidden,
    is_locked,
    lock_temp_channel,
    missing_room_permissions,
    room_base_overwrites,
    unhide_temp_channel,
    unlock_temp_channel,
)
from tests.conftest import (
    make_category,
    make_member,
    make_permissions,
    make_voice_channel,
)


@pytest.fixture
def guild(guild_factory):
    return guild_factory(guild_id=1)


def _recording_channel(guild, *, members=(), category=None):
    """A voice channel whose set_permissions actually applies to
    channel.overwrites, so a test can assert on the resulting state rather
    than on a bare call list. Returns (channel, applied) where `applied` is
    the ordered list of (target, overwrite) writes."""
    channel = make_voice_channel(500, guild, members=list(members), category=category)
    applied: list[tuple[object, discord.PermissionOverwrite | None]] = []

    async def _set_permissions(target, *, overwrite=None, reason=None):
        applied.append((target, overwrite))
        if overwrite is None:
            channel.overwrites.pop(target, None)
        else:
            channel.overwrites[target] = overwrite

    channel.set_permissions = AsyncMock(side_effect=_set_permissions)
    return channel, applied


def _written_targets(applied):
    return [target for target, _ in applied]


# --- hide/lock must not lock the bot out ---------------------------------


async def test_hide_gives_the_bot_an_explicit_view_allow(guild):
    # Without this, the @everyone deny applies to YapHub too (it is invited
    # without Administrator and is never a voice member of the room), so the
    # bot loses sight of the room it is supposed to unhide and clean up.
    member = make_member(1, guild)
    channel, applied = _recording_channel(guild, members=[member])

    await hide_temp_channel(channel, reason="test")

    assert channel.overwrites[guild.me].view_channel is True


async def test_hide_allows_the_bot_before_denying_everyone(guild):
    # Ordering matters: a failure or timeout partway through must never leave
    # a window where @everyone is denied but the bot has no allow yet.
    member = make_member(1, guild)
    channel, applied = _recording_channel(guild, members=[member])

    await hide_temp_channel(channel, reason="test")

    targets = _written_targets(applied)
    assert targets.index(guild.me) < targets.index(guild.default_role)


def _forbidden_channel(guild, *, members=()):
    """A channel where every set_permissions call 403s -- what YapHub sees
    when it is missing Manage Roles, or when the room's category denies it
    Manage Permissions."""
    channel, applied = _recording_channel(guild, members=members)

    async def _forbidden(target, *, overwrite=None, reason=None):
        applied.append((target, overwrite))
        raise discord.Forbidden(
            types.SimpleNamespace(status=403, reason="Forbidden"), "Missing Permissions"
        )

    channel.set_permissions = AsyncMock(side_effect=_forbidden)
    return channel, applied


async def test_hide_aborts_before_denying_everyone_when_writes_are_forbidden(guild):
    # The failure mode that matters is not "hide didn't work" -- it is "hide
    # half-worked": @everyone denied, the bot's allow never written, and a
    # room nothing can see or clean up. Writing the bot's allow first means a
    # permission failure aborts before anything is denied, so the room is
    # simply left alone and the panel's on_error explains why.
    owner = make_member(1, guild)
    channel, applied = _forbidden_channel(guild, members=[owner])

    with pytest.raises(discord.Forbidden):
        await hide_temp_channel(channel, reason="test", owner=owner)

    assert _written_targets(applied) == [guild.me]  # one attempt, nothing after
    assert channel.overwrites == {}
    assert not is_hidden(channel)


async def test_lock_aborts_before_denying_everyone_when_writes_are_forbidden(guild):
    owner = make_member(1, guild)
    channel, applied = _forbidden_channel(guild, members=[owner])

    with pytest.raises(discord.Forbidden):
        await lock_temp_channel(channel, reason="test", owner=owner)

    assert _written_targets(applied) == [guild.me]
    assert not is_locked(channel)


async def test_lock_gives_the_bot_an_explicit_connect_allow(guild):
    member = make_member(1, guild)
    channel, applied = _recording_channel(guild, members=[member])

    await lock_temp_channel(channel, reason="test")

    assert channel.overwrites[guild.me].connect is True


# --- hide/lock grants ------------------------------------------------------


async def test_hide_denies_everyone_and_allows_members_owner_and_permits(guild):
    owner = make_member(1, guild)
    present = make_member(2, guild)
    permitted = make_member(3, guild)  # permitted but not currently in the room
    channel, _ = _recording_channel(guild, members=[owner, present])

    await hide_temp_channel(
        channel, reason="test", owner=owner, extra_allowed=(permitted,)
    )

    assert channel.overwrites[guild.default_role].view_channel is False
    assert is_hidden(channel)
    for member in (owner, present, permitted):
        assert channel.overwrites[member].view_channel is True


async def test_hide_does_not_grant_access_to_a_blocked_member(guild):
    # A blocked member is normally disconnected, but if that disconnect failed
    # they are still in channel.members -- hiding must not hand them an allow
    # and quietly undo the block.
    owner = make_member(1, guild)
    blocked = make_member(2, guild)
    channel, _ = _recording_channel(guild, members=[owner, blocked])
    channel.overwrites[blocked] = discord.PermissionOverwrite(
        view_channel=False, connect=False
    )

    await hide_temp_channel(channel, reason="test", owner=owner, denied=(blocked,))

    assert channel.overwrites[blocked].view_channel is False
    assert channel.overwrites[owner].view_channel is True


async def test_lock_does_not_grant_connect_to_a_blocked_member(guild):
    owner = make_member(1, guild)
    blocked = make_member(2, guild)
    channel, _ = _recording_channel(guild, members=[owner, blocked])
    channel.overwrites[blocked] = discord.PermissionOverwrite(
        view_channel=False, connect=False
    )

    await lock_temp_channel(channel, reason="test", owner=owner, denied=(blocked,))

    assert channel.overwrites[blocked].connect is False


async def test_hide_flips_role_level_allows_to_deny(guild):
    role = Mock(spec=discord.Role)
    role.id = 42
    channel, _ = _recording_channel(guild)
    channel.overwrites[role] = discord.PermissionOverwrite(view_channel=True)

    await hide_temp_channel(channel, reason="test")

    assert channel.overwrites[role].view_channel is False


# --- unhide/unlock must not eat permits ------------------------------------


async def test_unhide_preserves_permitted_members_view_allow(guild):
    # A permit is standing access until the member is unpermitted or the room
    # closes; one hide/unhide cycle must not silently empty the permit list.
    permitted = make_member(3, guild)
    ordinary = make_member(4, guild)
    channel, _ = _recording_channel(guild)
    channel.overwrites[permitted] = discord.PermissionOverwrite(
        view_channel=True, connect=True
    )
    channel.overwrites[ordinary] = discord.PermissionOverwrite(view_channel=True)
    channel.overwrites[guild.default_role] = discord.PermissionOverwrite(
        view_channel=False
    )

    await unhide_temp_channel(channel, reason="test", preserve=(permitted,))

    assert channel.overwrites[permitted].view_channel is True
    assert ordinary not in channel.overwrites
    assert not is_hidden(channel)


async def test_unlock_preserves_permitted_members_connect_allow(guild):
    permitted = make_member(3, guild)
    ordinary = make_member(4, guild)
    channel, _ = _recording_channel(guild)
    channel.overwrites[permitted] = discord.PermissionOverwrite(
        view_channel=True, connect=True
    )
    channel.overwrites[ordinary] = discord.PermissionOverwrite(connect=True)
    channel.overwrites[guild.default_role] = discord.PermissionOverwrite(connect=False)

    await unlock_temp_channel(channel, reason="test", preserve=(permitted,))

    assert channel.overwrites[permitted].connect is True
    assert ordinary not in channel.overwrites
    assert not is_locked(channel)


async def test_unhide_preserves_the_bots_own_allow(guild):
    # The room may still be locked, and the bot's overwrite is what keeps it
    # able to manage the room at all.
    channel, _ = _recording_channel(guild)
    channel.overwrites[guild.me] = discord.PermissionOverwrite(view_channel=True)
    channel.overwrites[guild.default_role] = discord.PermissionOverwrite(
        view_channel=False
    )

    await unhide_temp_channel(channel, reason="test")

    assert channel.overwrites[guild.me].view_channel is True


async def test_unhide_restores_role_denies_from_the_category(guild):
    role = Mock(spec=discord.Role)
    role.id = 42
    category = make_category(9, guild)
    category.overwrites[role] = discord.PermissionOverwrite(view_channel=True)
    channel, _ = _recording_channel(guild, category=category)
    channel.overwrites[role] = discord.PermissionOverwrite(view_channel=False)
    channel.overwrites[guild.default_role] = discord.PermissionOverwrite(
        view_channel=False
    )

    await unhide_temp_channel(channel, reason="test")

    assert channel.overwrites[role].view_channel is True


async def test_room_base_layers_lobby_over_category(guild):
    member_role = Mock(spec=discord.Role)
    advisor_role = Mock(spec=discord.Role)
    category = make_category(9, guild)
    category.overwrites[guild.default_role] = discord.PermissionOverwrite(connect=False)
    category.overwrites[member_role] = discord.PermissionOverwrite(connect=True)
    lobby = make_voice_channel(100, guild, category=category)
    lobby.overwrites[advisor_role] = discord.PermissionOverwrite(connect=True)

    base = room_base_overwrites(category, lobby)

    assert base[guild.default_role].connect is False
    assert base[member_role].connect is True
    assert base[advisor_role].connect is True


async def test_lock_then_unlock_restores_lobby_granted_role(guild):
    # An Org Advisor role granted only on the lobby must get its connect allow
    # back after a lock/unlock cycle, not be cleared to the category's None.
    advisor_role = Mock(spec=discord.Role)
    category = make_category(9, guild)
    channel, _ = _recording_channel(guild, category=category)
    channel.overwrites[advisor_role] = discord.PermissionOverwrite(connect=True)
    base = {advisor_role: discord.PermissionOverwrite(connect=True)}

    await lock_temp_channel(channel, reason="test")
    assert channel.overwrites[advisor_role].connect is False

    await unlock_temp_channel(channel, reason="test", base=base)
    assert channel.overwrites[advisor_role].connect is True


async def test_lock_clears_lobby_member_grant_and_unlock_restores_it(guild):
    # A member granted connect by name on the lobby must not walk into a
    # locked room they aren't in, and must get the grant back on unlock.
    owner = make_member(1, guild)
    granted = make_member(5, guild)
    channel, _ = _recording_channel(guild, members=[owner])
    channel.overwrites[granted] = discord.PermissionOverwrite(connect=True)
    base = {granted: discord.PermissionOverwrite(connect=True)}

    await lock_temp_channel(channel, reason="test", owner=owner)
    assert granted not in channel.overwrites
    assert channel.overwrites[owner].connect is True

    await unlock_temp_channel(channel, reason="test", base=base)
    assert channel.overwrites[granted].connect is True
    assert owner not in channel.overwrites


async def test_unlock_does_not_restore_lobby_grant_over_a_block(guild):
    blocked = make_member(5, guild)
    channel, _ = _recording_channel(guild)
    channel.overwrites[blocked] = discord.PermissionOverwrite(connect=True)
    base = {blocked: discord.PermissionOverwrite(connect=True)}

    await lock_temp_channel(channel, reason="test", denied=(blocked,))
    channel.overwrites[blocked] = discord.PermissionOverwrite(view_channel=False, connect=False)

    await unlock_temp_channel(channel, reason="test", base=base)
    assert channel.overwrites[blocked].connect is False


async def test_hide_then_unhide_round_trips_to_an_unrestricted_channel(guild):
    owner = make_member(1, guild)
    channel, _ = _recording_channel(guild, members=[owner])

    await hide_temp_channel(channel, reason="test", owner=owner)
    assert is_hidden(channel)

    await unhide_temp_channel(channel, reason="test")

    assert not is_hidden(channel)
    assert owner not in channel.overwrites
    # Only the bot's own allow is left behind, and it is a no-op once
    # @everyone can see the room again.
    assert channel.overwrites[guild.me].view_channel is True


# --- temp-room permission preflight ---------------------------------------
#
# The production incident was a room YapHub could create but could not move
# anyone into. missing_room_permissions answers that question before the
# create, so there is no Discord resource to roll back at all. It is
# deliberately fail-open: refusing to create rooms in a working server
# because a permission could not be read would be a worse outcome than the
# failure it prevents.


def test_preflight_reports_nothing_missing_when_everything_is_granted(guild):
    lobby = make_voice_channel(100, guild)

    assert missing_room_permissions(guild, lobby, None) == []


def test_preflight_reports_missing_move_members_on_the_source_lobby(guild):
    lobby = make_voice_channel(100, guild, permissions=make_permissions(move_members=False))

    assert missing_room_permissions(guild, lobby, None) == ["Move Members"]


def test_preflight_reports_missing_manage_channels(guild):
    guild.me.guild_permissions = make_permissions(manage_channels=False)
    lobby = make_voice_channel(100, guild)

    assert missing_room_permissions(guild, lobby, None) == ["Manage Channels"]


def test_preflight_reports_every_missing_permission(guild):
    guild.me.guild_permissions = make_permissions(
        manage_channels=False, move_members=False, connect=False
    )
    lobby = make_voice_channel(100, guild)

    assert missing_room_permissions(guild, lobby, None) == [
        "Manage Channels",
        "Move Members",
        "Connect",
    ]


def test_preflight_checks_the_destination_category_not_just_the_lobby(guild):
    # Move Members is resolved on the destination too, and the destination
    # inherits the category the room is created in.
    lobby = make_voice_channel(100, guild)
    category = make_category(300, guild, permissions=make_permissions(move_members=False))

    assert missing_room_permissions(guild, lobby, category) == ["Move Members"]


def test_preflight_uses_the_category_for_manage_channels_when_one_is_set(guild):
    lobby = make_voice_channel(
        100, guild, permissions=make_permissions(manage_channels=False)
    )
    category = make_category(300, guild)

    # The room lands in the category, so the category's grant is what counts.
    assert missing_room_permissions(guild, lobby, category) == []


def test_preflight_requires_connect_on_the_destination_category(guild):
    """Move Members alone does not let the bot place someone in a channel.

    Discord also requires Connect on the destination, so a category that
    denies the bot Connect produces exactly the 403-on-move the preflight
    exists to get ahead of.
    """
    lobby = make_voice_channel(100, guild)
    category = make_category(300, guild, permissions=make_permissions(connect=False))

    assert missing_room_permissions(guild, lobby, category) == ["Connect"]


def test_preflight_requires_connect_for_a_top_level_room(guild):
    guild.me.guild_permissions = make_permissions(connect=False)
    lobby = make_voice_channel(100, guild)

    assert missing_room_permissions(guild, lobby, None) == ["Connect"]


def test_a_lobby_overwrite_does_not_block_creating_a_top_level_room(guild):
    """A top-level room inherits nothing from the lobby.

    The lobby is just another channel that happens to sit next to it, so a
    channel overwrite there says nothing about whether Discord will accept
    the create. Scoping the check to the lobby made this a false positive
    that would silently stop every room in an otherwise working server.
    """
    lobby = make_voice_channel(
        100, guild, permissions=make_permissions(manage_channels=False, connect=False)
    )

    # Move Members is still read on the lobby -- that one really is resolved
    # on the source channel -- but creation and destination access are not.
    assert missing_room_permissions(guild, lobby, None) == []


def test_preflight_falls_open_when_guild_permissions_are_unreadable(guild):
    del guild.me.guild_permissions
    lobby = make_voice_channel(100, guild)

    assert missing_room_permissions(guild, lobby, None) == []


def test_preflight_fails_open_without_a_cached_bot_member(guild):
    guild.me = None
    lobby = make_voice_channel(100, guild, permissions=make_permissions(move_members=False))

    assert missing_room_permissions(guild, lobby, None) == []


def test_preflight_fails_open_when_permissions_cannot_be_resolved(guild):
    lobby = make_voice_channel(100, guild)
    lobby.permissions_for = Mock(side_effect=AttributeError("no cached state"))

    assert missing_room_permissions(guild, lobby, None) == []
