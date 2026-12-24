"""Ticket buttons, forms and the open / close logic.

* The **panel** (``/ticket panel``) carries one button per ticket type.
* A button opens a short form; submitting it creates a private channel
  (``discord-support-0042``) visible to the member, the staff role of that type and anyone with the
  ``ticket`` permission.
* Inside the channel: **Claim** (staff) and **Close** (staff or the ticket owner).
* Closing saves a text transcript to the ticket log channel, DMs it to the member and deletes
  the channel.

All buttons are *dynamic items*, so they keep working after a bot restart.
"""
from __future__ import annotations

import io
import logging
import re
from datetime import datetime, timezone
from typing import TYPE_CHECKING, cast

import discord

from config import TICKET_MAX_OPEN
from core.actions import resolve_user
from core.checks import ensure_bot_permissions
from core.errors import ModerationError
from core.tickets import (
    SETTING_CATEGORY, SETTING_LOG, TICKET_TYPES, Ticket, type_setting,
)
from utils import embeds
from utils.responses import respond

if TYPE_CHECKING:
    from bot import ModBot

log = logging.getLogger(__name__)

TRANSCRIPT_MESSAGE_LIMIT = 5000
TRANSCRIPT_MAX_BYTES = 7_000_000
CHANNEL_PERMISSIONS = ("manage_channels", "view_channel", "send_messages", "read_message_history", "embed_links", "attach_files")


def _bot(interaction: discord.Interaction) -> "ModBot":
    return cast("ModBot", interaction.client)


async def component_error(interaction: discord.Interaction, error: Exception) -> None:
    if isinstance(error, ModerationError):
        await respond(interaction, embed=embeds.error_embed(error.message))
        return
    log.error("Unhandled error in a ticket component", exc_info=error)
    await respond(interaction, embed=embeds.error_embed("Something went wrong. Please try again in a moment."))


# ── settings / permissions ───────────────────────────────────────────
async def _log_to_ticket_channel(bot: "ModBot", guild: discord.Guild, embed: discord.Embed, files: list[discord.File] | None = None) -> bool:
    channel_id = await bot.db.get_setting(guild.id, SETTING_LOG)
    if channel_id is None:
        return False
    return await bot.modlog.send(guild, embed, channel_id=channel_id, files=files)


async def staff_role_ids(bot: "ModBot", guild: discord.Guild, kind: str) -> set[int]:
    """Roles that can see and answer tickets of this type: its own role + anyone with ``ticket``."""
    ids = set(bot.permissions.tier_role_ids("ticket"))
    ids |= await bot.permissions.granted_role_ids(guild.id, "ticket")
    type_role = await bot.db.get_setting(guild.id, type_setting(kind, "role"))
    if type_role:
        ids.add(type_role)
    return ids


async def is_staff(bot: "ModBot", member: discord.abc.User, ticket: Ticket) -> bool:
    if await bot.permissions.has_permission(member, "ticket"):
        return True
    role_id = await bot.db.get_setting(ticket.guild_id, type_setting(ticket.type, "role"))
    return bool(role_id and isinstance(member, discord.Member) and any(r.id == role_id for r in member.roles))


async def _category_for(bot: "ModBot", guild: discord.Guild, kind: str) -> discord.CategoryChannel | None:
    for key in (type_setting(kind, "category"), SETTING_CATEGORY):
        category_id = await bot.db.get_setting(guild.id, key)
        channel = guild.get_channel(category_id) if category_id else None
        if isinstance(channel, discord.CategoryChannel):
            return channel
    return None


def channel_prefix(kind: str) -> str:
    known = TICKET_TYPES.get(kind)
    return (known.channel if known and known.channel else kind)


# ── opening ──────────────────────────────────────────────────────────
async def open_ticket(bot: "ModBot", guild: discord.Guild, member: discord.Member, kind: str, answers: dict[str, str]) -> discord.TextChannel:
    ensure_bot_permissions(guild, *CHANNEL_PERMISSIONS)
    key = (guild.id, member.id)
    if key in bot.tickets.opening:
        raise ModerationError("Your ticket is already being created.")
    bot.tickets.opening.add(key)
    try:
        for old in await bot.tickets.closed_with_channel(guild.id, user_id=member.id):
            if guild.get_channel(old.channel_id) is None:  # already gone
                await bot.tickets.release_channel(old.id)
                continue
            raise ModerationError(
                f"Your ticket <#{old.channel_id}> is closed but not deleted yet. "
                "Ask the team to reopen or delete it before opening a new one."
            )
        ticket = await bot.tickets.create(
            guild_id=guild.id, user_id=member.id, type=kind, answers=answers, max_open=TICKET_MAX_OPEN
        )
        member_access = discord.PermissionOverwrite(
            view_channel=True, send_messages=True, read_message_history=True, attach_files=True, embed_links=True
        )
        overwrites: dict[discord.Role | discord.Member, discord.PermissionOverwrite] = {
            guild.default_role: discord.PermissionOverwrite(view_channel=False),
            guild.me: discord.PermissionOverwrite(
                view_channel=True, send_messages=True, read_message_history=True, attach_files=True,
                embed_links=True, manage_channels=True,
            ),
            member: member_access,
        }
        for role_id in await staff_role_ids(bot, guild, kind):
            role = guild.get_role(role_id)
            if role is not None:
                overwrites[role] = member_access

        try:
            channel = await guild.create_text_channel(
                name=f"{channel_prefix(kind)}-{ticket.number:04d}",
                category=await _category_for(bot, guild, kind),
                overwrites=overwrites,
                topic=f"{ticket.label} ticket {ticket.code} · opened by {member} ({member.id})",
                reason=f"Ticket {ticket.code} opened by {member} ({member.id})",
            )
        except discord.HTTPException as exc:
            await bot.tickets.discard(ticket.id)
            log.warning("Could not create the channel for ticket %s: %s", ticket.code, exc)
            raise ModerationError(
                "I couldn't create your ticket channel (the category may be full). Please tell a staff member."
            ) from exc
        await bot.tickets.attach_channel(ticket.id, channel.id)
        ticket.channel_id = channel.id

        type_role_id = await bot.db.get_setting(guild.id, type_setting(kind, "role"))
        type_role = guild.get_role(type_role_id) if type_role_id else None
        message = await channel.send(
            content=" ".join(part for part in (member.mention, type_role.mention if type_role else "") if part),
            embed=embeds.ticket_embed(ticket, member),
            view=ticket_view(ticket.id, claimed=False),
            allowed_mentions=discord.AllowedMentions(users=[member], roles=[type_role] if type_role else False),
        )
        try:
            await message.pin()
        except discord.HTTPException:
            pass
        await _log_to_ticket_channel(
            bot, guild,
            embeds.event_embed(
                f"Ticket {ticket.code} opened", color=embeds.COLORS["ticket"], actor=member,
                fields=[("Type", ticket.label, True), ("Opened by", member.mention, True), ("Channel", channel.mention, True)],
            ),
        )
        return channel
    finally:
        bot.tickets.opening.discard(key)


class OpenButton(discord.ui.DynamicItem[discord.ui.Button], template=r"ticket:open:(?P<type>[a-z_]+)"):
    """A button on the ticket panel."""

    def __init__(self, kind: str) -> None:
        known = TICKET_TYPES.get(kind)
        super().__init__(
            discord.ui.Button(
                label=known.button if known else kind.title(), style=discord.ButtonStyle.primary, custom_id=f"ticket:open:{kind}"
            )
        )
        self.kind = kind

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button, match: re.Match[str], /) -> "OpenButton":
        return cls(match["type"])

    async def callback(self, interaction: discord.Interaction) -> None:
        bot = _bot(interaction)
        guild = interaction.guild
        if guild is None or not isinstance(interaction.user, discord.Member):
            raise ModerationError("Tickets can only be opened inside the server.")
        if self.kind not in TICKET_TYPES:
            raise ModerationError("That kind of ticket doesn't exist any more.")
        if await bot.tickets.open_count(guild.id, interaction.user.id) >= TICKET_MAX_OPEN:  # fail before they write anything
            raise ModerationError(
                f"You already have {TICKET_MAX_OPEN} open tickets. Please close one (or wait for staff) before opening another."
            )
        await interaction.response.send_modal(TicketModal(self.kind))

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        await component_error(interaction, error)


class TicketModal(discord.ui.Modal):
    def __init__(self, kind: str) -> None:
        known = TICKET_TYPES[kind]
        super().__init__(title=f"{known.label} ticket", timeout=900)
        self.kind = kind
        self.inputs: dict[str, discord.ui.TextInput] = {}
        for q in known.questions:
            item = discord.ui.TextInput(
                label=q.label, style=q.style, required=q.required, max_length=q.max_length, placeholder=q.placeholder
            )
            self.inputs[q.key] = item
            self.add_item(item)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        bot = _bot(interaction)
        guild = interaction.guild
        if guild is None or not isinstance(interaction.user, discord.Member):
            raise ModerationError("Tickets can only be opened inside the server.")
        await interaction.response.defer(ephemeral=True)
        answers = {key: item.value.strip() for key, item in self.inputs.items() if item.value.strip()}
        channel = await open_ticket(bot, guild, interaction.user, self.kind, answers)
        await respond(interaction, embed=embeds.success_embed(f"Your ticket is ready: {channel.mention}", title="Ticket created"))

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        await component_error(interaction, error)


def panel_view() -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    for kind in TICKET_TYPES:
        view.add_item(OpenButton(kind))
    return view


# ── inside a ticket: claim / close ───────────────────────────────────
def ticket_view(ticket_id: int, *, claimed: bool) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    view.add_item(ClaimButton(ticket_id, claimed=claimed))
    view.add_item(CloseButton(ticket_id))
    return view


async def _open_ticket_of(bot: "ModBot", interaction: discord.Interaction, ticket_id: int) -> tuple[Ticket, discord.Guild, discord.Member]:
    guild = interaction.guild
    if guild is None or not isinstance(interaction.user, discord.Member):
        raise ModerationError("This only works inside the server.")
    ticket = await bot.tickets.get(ticket_id)
    if ticket is None or ticket.guild_id != guild.id:
        raise ModerationError("That ticket no longer exists.")
    if ticket.status != "open":
        raise ModerationError("This ticket is already closed.")
    return ticket, guild, interaction.user


class ClaimButton(discord.ui.DynamicItem[discord.ui.Button], template=r"ticket:claim:(?P<id>[0-9]+)"):
    def __init__(self, ticket_id: int, *, claimed: bool = False) -> None:
        super().__init__(
            discord.ui.Button(
                label="Claimed" if claimed else "Claim",
                style=discord.ButtonStyle.secondary if claimed else discord.ButtonStyle.success,
                custom_id=f"ticket:claim:{ticket_id}",
                disabled=claimed,
            )
        )
        self.ticket_id = ticket_id

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button, match: re.Match[str], /) -> "ClaimButton":
        return cls(int(match["id"]))

    async def callback(self, interaction: discord.Interaction) -> None:
        bot = _bot(interaction)
        ticket, guild, member = await _open_ticket_of(bot, interaction, self.ticket_id)
        if not await is_staff(bot, member, ticket):
            raise ModerationError("Only the team can claim tickets.")
        if not await bot.tickets.claim(ticket.id, member.id):
            fresh = await bot.tickets.get(ticket.id)
            who = f" by <@{fresh.claimed_by}>" if fresh and fresh.claimed_by else ""
            raise ModerationError(f"This ticket was already claimed{who}.")
        ticket.claimed_by = member.id
        opener = await resolve_user(bot, ticket.user_id)
        await interaction.response.edit_message(
            embed=embeds.ticket_embed(ticket, opener, claimed_by=member.id), view=ticket_view(ticket.id, claimed=True)
        )
        mentions = [u for u in (opener, member) if u is not None]
        await interaction.followup.send(
            f"{opener.mention + ' ' if opener else ''}{member.mention} has taken your ticket and will help you from here.",
            allowed_mentions=discord.AllowedMentions(users=mentions),
        )
        await _log_to_ticket_channel(
            bot, guild,
            embeds.event_embed(
                f"Ticket {ticket.code} claimed", color=embeds.COLORS["success"], actor=member,
                fields=[("Type", ticket.label, True), ("Claimed by", member.mention, True), ("Opened by", embeds.mention(ticket.user_id), True)],
            ),
        )

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        await component_error(interaction, error)


class CloseButton(discord.ui.DynamicItem[discord.ui.Button], template=r"ticket:close:(?P<id>[0-9]+)"):
    def __init__(self, ticket_id: int) -> None:
        super().__init__(
            discord.ui.Button(label="Close", style=discord.ButtonStyle.danger, custom_id=f"ticket:close:{ticket_id}")
        )
        self.ticket_id = ticket_id

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button, match: re.Match[str], /) -> "CloseButton":
        return cls(int(match["id"]))

    async def callback(self, interaction: discord.Interaction) -> None:
        bot = _bot(interaction)
        ticket, _guild, member = await _open_ticket_of(bot, interaction, self.ticket_id)
        if member.id != ticket.user_id and not await is_staff(bot, member, ticket):
            raise ModerationError("Only the ticket owner or the team can close this ticket.")
        await interaction.response.send_modal(CloseModal(ticket.id))

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        await component_error(interaction, error)


class CloseModal(discord.ui.Modal):
    """Submitting this form is the confirmation."""

    def __init__(self, ticket_id: int) -> None:
        super().__init__(title="Close ticket", timeout=300)
        self.ticket_id = ticket_id
        self.reason = discord.ui.TextInput(
            label="Reason (optional)", style=discord.TextStyle.paragraph, required=False, max_length=500,
            placeholder="Saved in the transcript. Press Submit to close the ticket.",
        )
        self.add_item(self.reason)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        bot = _bot(interaction)
        ticket, guild, member = await _open_ticket_of(bot, interaction, self.ticket_id)
        if member.id != ticket.user_id and not await is_staff(bot, member, ticket):  # permissions may have changed
            raise ModerationError("Only the ticket owner or the team can close this ticket.")
        await interaction.response.defer(ephemeral=True)
        await respond(interaction, embed=embeds.success_embed(f"Closing ticket {ticket.code}. The channel will be locked.", title="Ticket closing"))
        await close_ticket(bot, guild, ticket, member, self.reason.value.strip() or None)

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        await component_error(interaction, error)


# ── closing ──────────────────────────────────────────────────────────
async def build_transcript(channel: discord.TextChannel, ticket: Ticket) -> tuple[bytes, int]:
    """Plain-text transcript of the channel (oldest first) and the number of messages in it."""
    lines = [
        f"Transcript of {ticket.label} ticket {ticket.code}",
        f"Channel: #{channel.name}",
        f"Opened by user {ticket.user_id} on {datetime.fromtimestamp(ticket.created_at, tz=timezone.utc):%Y-%m-%d %H:%M:%S} UTC",
        "-" * 60,
    ]
    count = 0
    async for message in channel.history(limit=TRANSCRIPT_MESSAGE_LIMIT, oldest_first=True):
        count += 1
        text = message.clean_content or message.system_content or ""
        lines.append(f"[{message.created_at:%Y-%m-%d %H:%M:%S} UTC] {message.author} ({message.author.id}): {text}")
        for attachment in message.attachments:
            lines.append(f"    attachment: {attachment.filename} {attachment.url}")
        for embed in message.embeds:
            lines.append(f"    [embed] {(embed.title or embed.description or '')[:300]}")
    return "\n".join(lines).encode("utf-8")[:TRANSCRIPT_MAX_BYTES], count


async def close_ticket(
    bot: "ModBot", guild: discord.Guild, ticket: Ticket, closer: discord.abc.User, reason: str | None,
) -> None:
    """Mark the ticket closed, log + DM the transcript, then lock the channel (staff delete it later)."""
    if not await bot.tickets.close(ticket.id, closer.id, reason):
        raise ModerationError("This ticket is already being closed.")
    ticket.status, ticket.closed_by, ticket.close_reason = "closed", closer.id, reason

    # Everything after this point is best effort: the ticket is already closed in the database.
    channel = guild.get_channel(ticket.channel_id) if ticket.channel_id else None
    transcript: bytes | None = None
    count: int | None = None
    if isinstance(channel, discord.TextChannel):
        try:
            transcript, count = await build_transcript(channel, ticket)
        except discord.HTTPException:
            log.warning("Could not read the history of ticket %s for the transcript", ticket.code, exc_info=True)

    opener = await resolve_user(bot, ticket.user_id)
    embed = embeds.ticket_closed_embed(ticket, opener, closed_by=closer.id, reason=reason, messages=count)
    filename = f"{ticket.type}-{ticket.number:04d}-transcript.txt"

    def files() -> list[discord.File] | None:
        return [discord.File(io.BytesIO(transcript), filename=filename)] if transcript else None

    await _log_to_ticket_channel(bot, guild, embed, files())

    if opener is not None:
        dm_embed = embed.copy()
        dm_embed.set_author(name=guild.name, icon_url=guild.icon.url if guild.icon else None)
        dm_embed.set_thumbnail(url=None)
        try:
            kwargs = {"embed": dm_embed}
            if transcript:
                kwargs["file"] = discord.File(io.BytesIO(transcript), filename=filename)
            await opener.send(**kwargs)
        except (discord.Forbidden, discord.HTTPException):
            log.info("Could not DM the transcript of ticket %s to %s", ticket.code, ticket.user_id)

    if isinstance(channel, discord.TextChannel):
        note = f"Ticket closed by {closer.mention}."
        try:
            await lock_channel(channel, guild, reason=f"Ticket {ticket.code} closed by {closer} ({closer.id})")
            note += " The channel is locked. Staff can reopen or delete it below; it is deleted automatically after 7 days."
        except discord.HTTPException:
            log.warning("Could not lock the channel of ticket %s", ticket.code, exc_info=True)
            note += " I couldn't lock the channel: please check that I have the Manage Roles permission."
        try:
            await channel.send(embed=embeds.info_embed(note), view=delete_view(ticket.id))
        except discord.HTTPException:
            log.warning("Could not post the delete button of ticket %s", ticket.code, exc_info=True)


async def lock_channel(channel: discord.TextChannel, guild: discord.Guild, *, reason: str) -> None:
    """Stop everyone who has an entry on the channel from writing; they can still read it."""
    overwrites = dict(channel.overwrites)
    for target, overwrite in overwrites.items():
        if target != guild.me:
            overwrite.update(
                send_messages=False, send_messages_in_threads=False, create_public_threads=False,
                create_private_threads=False, add_reactions=False,
            )
    await channel.edit(overwrites=overwrites, reason=reason)


def delete_view(ticket_id: int) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    view.add_item(ReopenButton(ticket_id))
    view.add_item(DeleteButton(ticket_id))
    return view


class DeleteButton(discord.ui.DynamicItem[discord.ui.Button], template=r"ticket:delete:(?P<id>[0-9]+)"):
    def __init__(self, ticket_id: int) -> None:
        super().__init__(
            discord.ui.Button(label="Delete", style=discord.ButtonStyle.danger, custom_id=f"ticket:delete:{ticket_id}")
        )
        self.ticket_id = ticket_id

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button, match: re.Match[str], /) -> "DeleteButton":
        return cls(int(match["id"]))

    async def callback(self, interaction: discord.Interaction) -> None:
        bot = _bot(interaction)
        guild, member = interaction.guild, interaction.user
        if guild is None or not isinstance(member, discord.Member):
            raise ModerationError("This only works inside the server.")
        ticket = await bot.tickets.get(self.ticket_id)
        if ticket is None or ticket.guild_id != guild.id or ticket.channel_id != interaction.channel_id:
            raise ModerationError("That ticket no longer exists.")
        if ticket.status != "closed":
            raise ModerationError("Close the ticket before deleting it.")
        if not await is_staff(bot, member, ticket):
            raise ModerationError("Only the team can delete tickets.")
        await respond(interaction, embed=embeds.success_embed(f"Deleting ticket {ticket.code}."))
        channel = guild.get_channel(ticket.channel_id)
        if channel is None:
            return
        try:
            await channel.delete(reason=f"Ticket {ticket.code} deleted by {member} ({member.id})")
        except discord.HTTPException:
            raise ModerationError("I couldn't delete the channel. Please check my Manage Channels permission.")
        await bot.tickets.release_channel(ticket.id)
        await _log_to_ticket_channel(
            bot, guild,
            embeds.event_embed(
                f"Ticket {ticket.code} deleted", color=embeds.COLORS["config"], actor=member,
                fields=[("Type", ticket.label, True), ("Opened by", embeds.mention(ticket.user_id), True)],
            ),
        )

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        await component_error(interaction, error)


async def unlock_channel(channel: discord.TextChannel, guild: discord.Guild, *, reason: str) -> None:
    """Undo ``lock_channel``."""
    overwrites = dict(channel.overwrites)
    for target, overwrite in overwrites.items():
        if target == guild.me:
            continue
        overwrite.update(
            send_messages=None if target == guild.default_role else True, send_messages_in_threads=None,
            create_public_threads=None, create_private_threads=None, add_reactions=None,
        )
    await channel.edit(overwrites=overwrites, reason=reason)


class ReopenButton(discord.ui.DynamicItem[discord.ui.Button], template=r"ticket:reopen:(?P<id>[0-9]+)"):
    def __init__(self, ticket_id: int) -> None:
        super().__init__(
            discord.ui.Button(label="Reopen", style=discord.ButtonStyle.success, custom_id=f"ticket:reopen:{ticket_id}")
        )
        self.ticket_id = ticket_id

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button, match: re.Match[str], /) -> "ReopenButton":
        return cls(int(match["id"]))

    async def callback(self, interaction: discord.Interaction) -> None:
        bot = _bot(interaction)
        guild, member = interaction.guild, interaction.user
        if guild is None or not isinstance(member, discord.Member):
            raise ModerationError("This only works inside the server.")
        ticket = await bot.tickets.get(self.ticket_id)
        if ticket is None or ticket.guild_id != guild.id or ticket.channel_id != interaction.channel_id:
            raise ModerationError("That ticket no longer exists.")
        if not await is_staff(bot, member, ticket):
            raise ModerationError("Only the team can reopen tickets.")
        channel = guild.get_channel(ticket.channel_id)
        if channel is None:
            raise ModerationError("The ticket channel no longer exists.")
        await interaction.response.defer(ephemeral=True)
        try:
            await unlock_channel(channel, guild, reason=f"Ticket {ticket.code} reopened by {member} ({member.id})")
        except discord.HTTPException:
            raise ModerationError("I couldn't unlock the channel. Please check my Manage Roles permission.")
        if not await bot.tickets.reopen(ticket.id):
            raise ModerationError("This ticket is already open.")
        try:
            await interaction.message.edit(view=None)
        except discord.HTTPException:
            pass
        await channel.send(
            content=f"<@{ticket.user_id}>",
            embed=embeds.info_embed(f"Ticket reopened by {member.mention}."),
            view=ticket_view(ticket.id, claimed=ticket.claimed_by is not None),
            allowed_mentions=discord.AllowedMentions(users=[discord.Object(id=ticket.user_id)]),
        )
        await respond(interaction, embed=embeds.success_embed(f"Ticket {ticket.code} reopened."))
        await _log_to_ticket_channel(
            bot, guild,
            embeds.event_embed(
                f"Ticket {ticket.code} reopened", color=embeds.COLORS["success"], actor=member,
                fields=[("Type", ticket.label, True), ("Opened by", embeds.mention(ticket.user_id), True)],
            ),
        )

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        await component_error(interaction, error)
