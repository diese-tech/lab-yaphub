import logging
import time

import discord

from services.ownership import log_admin_action
from services.permissions import (
    deny_member_access,
    grant_member_access,
    hide_temp_channel,
    is_hidden,
    is_locked,
    lock_temp_channel,
    revoke_member_overwrites,
    room_base_overwrites,
    unhide_temp_channel,
    unlock_temp_channel,
)

logger = logging.getLogger("yaphub")

# Discord hard-limits channel renames to 2 per 10 minutes per channel; edits
# beyond that are silently queued by discord.py until the bucket resets, which
# outlives the 3-second interaction window and surfaces as a confusing failure.
# Track renames per channel and refuse early with an honest message instead.
RENAME_LIMIT = 2
RENAME_WINDOW_SECONDS = 600.0
_rename_history: dict[int, list[float]] = {}


def _rename_retry_after(channel_id: int) -> float | None:
    now = time.monotonic()
    times = [t for t in _rename_history.get(channel_id, []) if now - t < RENAME_WINDOW_SECONDS]
    if times:
        _rename_history[channel_id] = times
    else:
        _rename_history.pop(channel_id, None)

    if len(times) >= RENAME_LIMIT:
        return times[0] + RENAME_WINDOW_SECONDS - now
    return None


def clear_rename_history(channel_id: int) -> None:
    _rename_history.pop(channel_id, None)


async def apply_rename(
    bot, interaction: discord.Interaction, channel: discord.VoiceChannel, name: str
) -> None:
    retry_after = _rename_retry_after(channel.id)
    if retry_after is not None:
        await interaction.response.send_message(
            "Discord only allows 2 channel renames per 10 minutes. "
            f"Try again in {int(retry_after) + 1} seconds.",
            ephemeral=True,
        )
        return

    await channel.edit(name=name, reason=f"YapHub rename by user {interaction.user.id}")
    _rename_history.setdefault(channel.id, []).append(time.monotonic())
    await interaction.response.send_message(
        f"Renamed your Yap room to `{name}`.",
        ephemeral=True,
    )

    await log_admin_action(bot, interaction, channel)


async def apply_limit(
    bot, interaction: discord.Interaction, channel: discord.VoiceChannel, count: int
) -> None:
    await channel.edit(user_limit=count, reason=f"YapHub limit by user {interaction.user.id}")
    label = "unlimited" if count == 0 else str(count)
    await interaction.response.send_message(
        f"Set your Yap room limit to `{label}`.",
        ephemeral=True,
    )

    await log_admin_action(bot, interaction, channel)


async def apply_transfer(
    bot,
    interaction: discord.Interaction,
    channel: discord.VoiceChannel,
    user: discord.Member,
) -> None:
    if user.bot:
        await interaction.response.send_message(
            "Yap rooms can only be transferred to server members.",
            ephemeral=True,
        )
        return

    if user not in channel.members:
        await interaction.response.send_message(
            "Transfer target must be in your Yap room.",
            ephemeral=True,
        )
        return

    existing_owned = await bot.storage.get_active_temp_channel_by_owner(channel.guild.id, user.id)
    if existing_owned is not None and int(existing_owned["channel_id"]) != channel.id:
        await interaction.response.send_message(
            f"{user.mention} already owns another active Yap room. "
            "They need to close or transfer that one before receiving this one.",
            ephemeral=True,
        )
        return

    # Captured before the mutation: log_admin_action needs the *pre-transfer*
    # owner to tell an admin override from an ordinary owner-initiated
    # transfer -- after the write below, the DB owner is always the
    # recipient, which would misfire on every normal transfer.
    pre_transfer_record = await bot.storage.get_active_temp_channel(channel.id)

    await bot.storage.transfer_active_temp_channel_owner(channel.id, user.id)
    await interaction.response.send_message(
        f"Transferred ownership of {channel.mention} to {user.mention}.",
        ephemeral=True,
    )

    from services.panel import refresh_panel_message

    await refresh_panel_message(bot, channel)
    await log_admin_action(bot, interaction, channel, record=pre_transfer_record)


async def permitted_members(bot, guild: discord.Guild, channel_id: int) -> tuple[discord.Member, ...]:
    rows = await bot.storage.list_permits(channel_id)
    members = []
    for row in rows:
        member = guild.get_member(int(row["user_id"]))
        if member is not None:
            members.append(member)
    return tuple(members)


async def blocked_members(bot, guild: discord.Guild, channel_id: int) -> tuple[discord.Member, ...]:
    rows = await bot.storage.list_blocks(channel_id)
    members = []
    for row in rows:
        member = guild.get_member(int(row["user_id"]))
        if member is not None:
            members.append(member)
    return tuple(members)


async def _defer(interaction: discord.Interaction) -> None:
    """Acknowledge the interaction before doing any Discord API work.

    Lock/unlock/hide/unhide each issue one `set_permissions` call per target
    -- @everyone, every role the category granted, the bot, the owner, every
    permit, every member in the room -- and Discord only allows 3 seconds to
    acknowledge an interaction. On any room bigger than a couple of people
    that budget is gone long before the last write lands, and the user gets
    "YapHub didn't respond in time" for an action that is actually applying.
    Deferring first buys the full 15-minute followup window.

    `thinking=True` is required, not cosmetic sugar: on a component
    interaction discord.py maps a plain defer to `deferred_message_update`
    and drops the `ephemeral` flag entirely, so the button just goes quiet
    for the seconds the writes take. With it the user gets the normal
    "YapHub is thinking..." state, which the followup then replaces.
    """
    if not interaction.response.is_done():
        await interaction.response.defer(ephemeral=True, thinking=True)


async def _respond(interaction: discord.Interaction, message: str) -> None:
    if interaction.response.is_done():
        await interaction.followup.send(message, ephemeral=True)
        return
    await interaction.response.send_message(message, ephemeral=True)


async def _room_base(bot, channel: discord.VoiceChannel) -> dict:
    """Category + lobby overwrites for this room, so unlock/unhide restore
    lobby-granted role access instead of dropping it (see room_base_overwrites)."""
    lobby = None
    record = await bot.storage.get_active_temp_channel(channel.id)
    if record is not None:
        profile = await bot.storage.get_profile(str(record["profile_id"]))
        if profile is not None and profile["join_channel_id"]:
            lobby = channel.guild.get_channel(int(profile["join_channel_id"]))
            if not isinstance(lobby, discord.VoiceChannel):
                lobby = None
    return room_base_overwrites(channel.category, lobby)


async def apply_lock(bot, interaction: discord.Interaction, channel: discord.VoiceChannel) -> None:
    await _defer(interaction)

    owner = None
    record = await bot.storage.get_active_temp_channel(channel.id)
    if interaction.guild is not None and record is not None:
        owner = interaction.guild.get_member(int(record["owner_user_id"]))

    await lock_temp_channel(
        channel,
        reason=f"YapHub lock by user {interaction.user.id}",
        owner=owner,
        extra_allowed=await permitted_members(bot, channel.guild, channel.id),
        denied=await blocked_members(bot, channel.guild, channel.id),
    )
    await _respond(interaction, "Locked your Yap room.")

    from services.panel import refresh_panel_message

    await refresh_panel_message(bot, channel, locked=True)
    await log_admin_action(bot, interaction, channel)


async def apply_unlock(bot, interaction: discord.Interaction, channel: discord.VoiceChannel) -> None:
    await _defer(interaction)

    await unlock_temp_channel(
        channel,
        base=await _room_base(bot, channel),
        reason=f"YapHub unlock by user {interaction.user.id}",
        preserve=await permitted_members(bot, channel.guild, channel.id),
    )
    await _respond(interaction, "Unlocked your Yap room.")

    from services.panel import refresh_panel_message

    await refresh_panel_message(bot, channel, locked=False)
    await log_admin_action(bot, interaction, channel)


async def apply_hide(bot, interaction: discord.Interaction, channel: discord.VoiceChannel) -> None:
    await _defer(interaction)

    owner = None
    record = await bot.storage.get_active_temp_channel(channel.id)
    if interaction.guild is not None and record is not None:
        owner = interaction.guild.get_member(int(record["owner_user_id"]))

    await hide_temp_channel(
        channel,
        reason=f"YapHub hide by user {interaction.user.id}",
        owner=owner,
        extra_allowed=await permitted_members(bot, channel.guild, channel.id),
        denied=await blocked_members(bot, channel.guild, channel.id),
    )
    await _respond(interaction, "Hid your Yap room. Only current members can see it.")

    from services.panel import refresh_panel_message

    await refresh_panel_message(bot, channel, hidden=True)
    await log_admin_action(bot, interaction, channel)


async def apply_unhide(bot, interaction: discord.Interaction, channel: discord.VoiceChannel) -> None:
    await _defer(interaction)

    await unhide_temp_channel(
        channel,
        base=await _room_base(bot, channel),
        reason=f"YapHub unhide by user {interaction.user.id}",
        preserve=await permitted_members(bot, channel.guild, channel.id),
    )
    await _respond(interaction, "Your Yap room is visible again.")

    from services.panel import refresh_panel_message

    await refresh_panel_message(bot, channel, hidden=False)
    await log_admin_action(bot, interaction, channel)


def build_room_info_embed(
    channel: discord.VoiceChannel,
    record,
    guild: discord.Guild,
    permitted: tuple[discord.Member, ...] = (),
    blocked: tuple[discord.Member, ...] = (),
) -> discord.Embed:
    owner = guild.get_member(int(record["owner_user_id"]))
    states = []
    if is_locked(channel):
        states.append("\U0001f512 Locked")
    if is_hidden(channel):
        states.append("\U0001f648 Hidden")
    if not states:
        states.append("\U0001f513 Open")

    embed = discord.Embed(title=channel.name, color=0x23D8FF)
    embed.add_field(
        name="Owner",
        value=owner.mention if owner else f"Unknown ({record['owner_user_id']})",
        inline=True,
    )
    embed.add_field(name="Members", value=str(len(channel.members)), inline=True)
    embed.add_field(
        name="Limit",
        value="Unlimited" if channel.user_limit == 0 else str(channel.user_limit),
        inline=True,
    )
    embed.add_field(name="State", value=" / ".join(states), inline=True)
    embed.add_field(name="Created", value=str(record["created_at"]), inline=True)
    if permitted:
        shown = ", ".join(member.mention for member in permitted[:15])
        if len(permitted) > 15:
            shown += f" +{len(permitted) - 15} more"
        embed.add_field(name="Permitted", value=shown, inline=False)
    if blocked:
        shown_blocked = ", ".join(member.mention for member in blocked[:15])
        if len(blocked) > 15:
            shown_blocked += f" +{len(blocked) - 15} more"
        embed.add_field(name="Blocked", value=shown_blocked, inline=False)
    embed.set_footer(text="YapHub")
    return embed


async def apply_kick(
    bot,
    interaction: discord.Interaction,
    channel: discord.VoiceChannel,
    member: discord.Member,
) -> None:
    if member.id == interaction.user.id:
        await interaction.response.send_message(
            "You can't remove yourself from your own room.",
            ephemeral=True,
        )
        return

    if member not in channel.members:
        await interaction.response.send_message(
            f"{member.mention} is not in your Yap room.",
            ephemeral=True,
        )
        return

    try:
        await member.move_to(None, reason=f"YapHub kick by user {interaction.user.id}")
    except (discord.Forbidden, discord.HTTPException):
        logger.exception("Failed to kick member %s from channel %s", member.id, channel.id)
        await interaction.response.send_message(
            "I couldn't remove that member. Check my Move Members permission.",
            ephemeral=True,
        )
        return

    # Kicking someone is also revoking their pass: drop any permit and their
    # standing allows so the departure revocation can't be skipped.
    await bot.storage.remove_permit(channel.id, member.id)
    try:
        await revoke_member_overwrites(
            channel, member, reason=f"YapHub kick by user {interaction.user.id}"
        )
    except (discord.Forbidden, discord.HTTPException):
        logger.exception("Failed to revoke overwrites for kicked member %s", member.id)

    await interaction.response.send_message(
        f"Removed {member.mention} from your Yap room.",
        ephemeral=True,
    )

    await log_admin_action(bot, interaction, channel)


async def apply_permit(
    bot,
    interaction: discord.Interaction,
    channel: discord.VoiceChannel,
    member: discord.Member,
) -> None:
    if member.bot:
        await interaction.response.send_message(
            "Permits can only be given to server members.",
            ephemeral=True,
        )
        return

    # Permitting is the opposite of blocking -- clear any existing block so
    # the two lists can't contradict each other for the same member.
    await bot.storage.remove_block(channel.id, member.id)
    await bot.storage.add_permit(channel.id, member.id)
    await grant_member_access(
        channel, member, reason=f"YapHub permit by user {interaction.user.id}"
    )
    await interaction.response.send_message(
        f"Permitted {member.mention}. They can see and join this room even while "
        "it is hidden or locked, and keep access if they leave.",
        ephemeral=True,
    )

    from services.panel import refresh_panel_message

    await refresh_panel_message(bot, channel)
    await log_admin_action(bot, interaction, channel)


async def apply_unpermit(
    bot,
    interaction: discord.Interaction,
    channel: discord.VoiceChannel,
    member: discord.Member,
) -> None:
    await bot.storage.remove_permit(channel.id, member.id)
    await revoke_member_overwrites(
        channel, member, reason=f"YapHub unpermit by user {interaction.user.id}"
    )
    await interaction.response.send_message(
        f"Removed {member.mention}'s permit. If they are in the room they can stay, "
        "but they lose re-entry to it while it is hidden or locked.",
        ephemeral=True,
    )

    from services.panel import refresh_panel_message

    await refresh_panel_message(bot, channel)
    await log_admin_action(bot, interaction, channel)


async def apply_block(
    bot,
    interaction: discord.Interaction,
    channel: discord.VoiceChannel,
    member: discord.Member,
) -> None:
    if member.id == interaction.user.id:
        await interaction.response.send_message(
            "You can't block yourself from your own room.",
            ephemeral=True,
        )
        return

    if member.bot:
        await interaction.response.send_message(
            "Bots can't be blocked.",
            ephemeral=True,
        )
        return

    try:
        await deny_member_access(
            channel, member, reason=f"YapHub block by user {interaction.user.id}"
        )
    except (discord.Forbidden, discord.HTTPException):
        logger.exception("Failed to apply block overwrite for %s in channel %s", member.id, channel.id)
        await interaction.response.send_message(
            "I couldn't block that member. Check my Manage Channels permission.",
            ephemeral=True,
        )
        return

    # Blocking is the opposite of permitting -- clear any existing permit.
    await bot.storage.remove_permit(channel.id, member.id)
    await bot.storage.add_block(channel.id, member.id)

    if member in channel.members:
        try:
            await member.move_to(None, reason=f"YapHub block by user {interaction.user.id}")
        except (discord.Forbidden, discord.HTTPException):
            logger.exception(
                "Failed to disconnect blocked member %s from channel %s", member.id, channel.id
            )

    await interaction.response.send_message(
        f"Blocked {member.mention} from this room. They can't see or join it until unblocked.",
        ephemeral=True,
    )

    await log_admin_action(bot, interaction, channel)


async def apply_unblock(
    bot,
    interaction: discord.Interaction,
    channel: discord.VoiceChannel,
    member: discord.Member,
) -> None:
    await bot.storage.remove_block(channel.id, member.id)
    await revoke_member_overwrites(
        channel, member, reason=f"YapHub unblock by user {interaction.user.id}"
    )
    await interaction.response.send_message(
        f"Unblocked {member.mention}. They can see and join this room again, "
        "subject to its current lock/hide state.",
        ephemeral=True,
    )

    await log_admin_action(bot, interaction, channel)


async def apply_claim(bot, interaction: discord.Interaction, channel: discord.VoiceChannel) -> None:
    # Claim is the one room action that does not go through
    # _authorize_channel (an absent owner is the whole point), so the
    # guild-scope check that gate performs has to be repeated here.
    record = await bot.storage.get_active_temp_channel(channel.id)
    if record is None or int(record["guild_id"]) != channel.guild.id:
        await interaction.response.send_message(
            "That voice channel is not a tracked YapHub temp room.",
            ephemeral=True,
        )
        return

    if not isinstance(interaction.user, discord.Member) or interaction.user not in channel.members:
        await interaction.response.send_message(
            "Join the room before claiming it.",
            ephemeral=True,
        )
        return

    owner_id = int(record["owner_user_id"])
    if any(member.id == owner_id for member in channel.members):
        await interaction.response.send_message(
            "The current owner is still in the room.",
            ephemeral=True,
        )
        return

    existing_owned = await bot.storage.get_active_temp_channel_by_owner(
        channel.guild.id, interaction.user.id
    )
    if existing_owned is not None and int(existing_owned["channel_id"]) != channel.id:
        await interaction.response.send_message(
            "You already own another active Yap room. Transfer or close it before claiming a new one.",
            ephemeral=True,
        )
        return

    await bot.storage.transfer_active_temp_channel_owner(channel.id, interaction.user.id)
    await interaction.response.send_message(
        f"You are now the owner of {channel.mention}.",
        ephemeral=True,
    )

    from services.panel import refresh_panel_message

    await refresh_panel_message(bot, channel)
