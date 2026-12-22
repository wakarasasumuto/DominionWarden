"""Event logging: messages, member joins / leaves, server events and bot events.

Channels are chosen per server with ``/logs messages``, ``members``, ``server`` and ``bot``
(run the command without a channel to switch that log off).
``/logs ignore`` and ``unignore`` keep chosen channels out of the message log.
"""
from __future__ import annotations

import asyncio
import io
import logging
import time
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Optional

import discord
from discord import app_commands
from discord.ext import commands

from core.checks import require_permission
from core.errors import ModerationError
from core.modlog import SETTING_KEYS
from utils import embeds
from utils.responses import respond

if TYPE_CHECKING:
    from bot import ModBot

log = logging.getLogger(__name__)

COLOR_EDIT = 0x5865F2
COLOR_DELETE = 0xE74C3C
COLOR_JOIN = 0x1D9E75
COLOR_LEAVE = 0x95A5A6
NEW_ACCOUNT_DAYS = 7
COLOR_SERVER = 0xF1C40F
# Already covered by the message logs.
SKIPPED_AUDIT_PREFIXES = ("message_",)
# guild_settings key prefix: one row per channel left out of the message log.
IGNORE_PREFIX = "log.ignore."


def _value(value: object) -> str:
    if value is None or value == "":
        return "none"
    if isinstance(value, list):
        return ", ".join(_value(v) for v in value) or "none"
    if isinstance(value, discord.Role):
        return value.mention
    return str(getattr(value, "name", value))


def _changes(entry: discord.AuditLogEntry) -> str:
    before, after = dict(entry.changes.before), dict(entry.changes.after)
    lines = []
    for key in dict.fromkeys([*before, *after]):
        old, new = before.get(key), after.get(key)
        label = key.replace("_", " ").capitalize()
        if key == "roles":
            if new:
                lines.append(f"**Roles added:** {_value(new)}")
            if old:
                lines.append(f"**Roles removed:** {_value(old)}")
        elif isinstance(old, discord.Permissions) or isinstance(new, discord.Permissions):
            was = {n for n, on in (old or discord.Permissions.none()) if on}
            now = {n for n, on in (new or discord.Permissions.none()) if on}
            if now - was:
                lines.append(f"**{label} added:** {', '.join(sorted(now - was))}")
            if was - now:
                lines.append(f"**{label} removed:** {', '.join(sorted(was - now))}")
        else:
            lines.append(f"**{label}:** {_value(old)} → {_value(new)}")
    return "\n".join(lines)


def _target(entry: discord.AuditLogEntry) -> str:
    try:
        target = entry.target
    except TypeError:  # discord.py fails like this when an entry has no target ID
        target = None
    if target is None:
        return "—"
    if entry.action.name.startswith("invite_"):
        return f"`{getattr(target, 'code', None) or getattr(entry.changes.after, 'code', None) or getattr(entry.changes.before, 'code', '?')}`"
    if isinstance(target, (discord.Member, discord.User)):
        return f"{target.mention} (`{target.name}`)"
    name = getattr(target, "name", None) or getattr(entry.changes.after, "name", None) or getattr(entry.changes.before, "name", None)
    ident = getattr(target, "id", "?")
    return f"{name} (`{ident}`)" if name else f"`{ident}`"


async def _deleted_images(message: discord.Message, limit: int) -> list[discord.File]:
    """Copy a deleted message's images into memory for re-upload; nothing is saved to disk or the database."""
    files: list[discord.File] = []
    total = 0
    for a in message.attachments:
        if not (a.content_type or "").startswith("image/") or total + a.size > limit:
            continue
        try:
            data = await a.read(use_cached=True)  # the proxy copy can outlive the original
        except discord.HTTPException:
            log.warning("Could not download a deleted image from message %s", message.id)
            continue
        total += a.size
        files.append(discord.File(io.BytesIO(data), filename=a.filename, spoiler=True))
    return files


def _text(value: str | None, limit: int = 1024) -> str:
    return embeds.truncate(value, limit) if value else "*(no text)*"


class EventLogsCog(commands.GroupCog, name="logs", description="Choose where events are logged"):
    def __init__(self, bot: "ModBot") -> None:
        self.bot = bot
        self._announced = False
        super().__init__()

    # ── helpers ──────────────────────────────────────────────────────
    async def _log_channel_ids(self, guild_id: int) -> set[int]:
        ids = set()
        for kind in ("messages", "members", "server", "bot"):
            cid = await self.bot.modlog.channel_id_for(guild_id, kind)  # type: ignore[arg-type]
            if cid:
                ids.add(cid)
        return ids

    async def _wants(self, guild_id: int, kind: str) -> bool:
        return await self.bot.modlog.channel_id_for(guild_id, kind) is not None  # type: ignore[arg-type]

    async def _ignored(self, guild: discord.Guild, channel_id: int) -> bool:
        """True if this channel, or the channel a thread belongs to, is ignored."""
        if await self.bot.db.get_setting(guild.id, f"{IGNORE_PREFIX}{channel_id}"):
            return True
        channel = guild.get_channel_or_thread(channel_id)
        if channel is None:  # archived threads aren't cached
            try:
                channel = await guild.fetch_channel(channel_id)
            except discord.HTTPException:
                return False
        if not isinstance(channel, discord.Thread):
            return False
        return bool(await self.bot.db.get_setting(guild.id, f"{IGNORE_PREFIX}{channel.parent_id}"))

    # ── configuration commands ───────────────────────────────────────
    async def _set(self, interaction: discord.Interaction, kind: str, label: str, channel: Optional[discord.TextChannel]) -> None:
        guild = interaction.guild
        moderator = interaction.user
        assert guild is not None
        if channel is not None:
            perms = channel.permissions_for(guild.me)
            if not (perms.view_channel and perms.send_messages and perms.embed_links):
                raise ModerationError(f"I need **View Channel**, **Send Messages** and **Embed Links** in {channel.mention}.")
        await self.bot.db.set_setting(guild.id, SETTING_KEYS[kind], channel.id if channel else None)
        await self.bot.modlog.log_bot(
            guild, title=f"{label} log {'set' if channel else 'disabled'}", actor=moderator,
            fields=[("Channel", channel.mention if channel else "Disabled", True)],
        )
        if channel:
            text = f"{label} will be logged in {channel.mention}."
            if kind == "messages" and not self.bot.intents.message_content:
                text += "\nThe Message Content intent is off, so message text can't be shown."
            await respond(interaction, embed=embeds.success_embed(text))
        else:
            await respond(interaction, embed=embeds.success_embed(f"{label} logging is now off."))

    @app_commands.command(name="messages", description="Set the channel for message edit / delete logs (omit to turn off)")
    @app_commands.describe(channel="Channel that receives message logs")
    @app_commands.guild_only()
    @require_permission("config")
    async def messages(self, interaction: discord.Interaction, channel: Optional[discord.TextChannel] = None) -> None:
        await self._set(interaction, "messages", "Message", channel)

    @app_commands.command(name="members", description="Set the channel for join / leave logs (omit to turn off)")
    @app_commands.describe(channel="Channel that receives join and leave logs")
    @app_commands.guild_only()
    @require_permission("config")
    async def members(self, interaction: discord.Interaction, channel: Optional[discord.TextChannel] = None) -> None:
        await self._set(interaction, "members", "Member", channel)

    @app_commands.command(name="server", description="Set the channel for server change logs (omit to turn off)")
    @app_commands.describe(channel="Channel that receives channel, role, member, voice and server changes")
    @app_commands.guild_only()
    @require_permission("config")
    async def server(self, interaction: discord.Interaction, channel: Optional[discord.TextChannel] = None) -> None:
        assert interaction.guild is not None
        if channel is not None and not interaction.guild.me.guild_permissions.view_audit_log:
            raise ModerationError("I need the **View Audit Log** server permission to log server events.")
        await self._set(interaction, "server", "Server", channel)

    @app_commands.command(name="bot", description="Set the channel for bot logs: startup, commands, errors (omit to turn off)")
    @app_commands.describe(channel="Channel that receives bot logs")
    @app_commands.guild_only()
    @require_permission("config")
    async def botlog(self, interaction: discord.Interaction, channel: Optional[discord.TextChannel] = None) -> None:
        await self._set(interaction, "bot", "Bot", channel)

    @app_commands.command(name="ignore", description="Stop logging message edits / deletes from a channel")
    @app_commands.describe(channel="Channel to leave out of the message log (its threads too)")
    @app_commands.guild_only()
    @require_permission("config")
    async def ignore(self, interaction: discord.Interaction, channel: discord.TextChannel | discord.VoiceChannel | discord.StageChannel | discord.ForumChannel) -> None:
        await self._set_ignored(interaction, channel, True)

    @app_commands.command(name="unignore", description="Log message edits / deletes from a channel again")
    @app_commands.describe(channel="Channel to put back in the message log")
    @app_commands.guild_only()
    @require_permission("config")
    async def unignore(self, interaction: discord.Interaction, channel: discord.TextChannel | discord.VoiceChannel | discord.StageChannel | discord.ForumChannel) -> None:
        await self._set_ignored(interaction, channel, False)

    async def _set_ignored(self, interaction: discord.Interaction, channel: discord.abc.GuildChannel, ignored: bool) -> None:
        guild = interaction.guild
        assert guild is not None
        await self.bot.db.set_setting(guild.id, f"{IGNORE_PREFIX}{channel.id}", channel.id if ignored else None)
        await self.bot.modlog.log_bot(
            guild, title="Channel ignored in message log" if ignored else "Channel unignored in message log",
            actor=interaction.user, fields=[("Channel", channel.mention, True)],
        )
        text = f"Message edits and deletes in {channel.mention} {'are no longer' if ignored else 'will be'} logged."
        await respond(interaction, embed=embeds.success_embed(text))

    @app_commands.command(name="status", description="Show which log channels are configured")
    @app_commands.guild_only()
    @require_permission("config")
    async def status(self, interaction: discord.Interaction) -> None:
        guild = interaction.guild
        assert guild is not None
        embed = embeds.info_embed(title="Logging channels")
        for label, kind in (("Punishments", "moderation"), ("Messages", "messages"), ("Members", "members"), ("Server", "server"), ("Bot", "bot")):
            cid = await self.bot.modlog.channel_id_for(guild.id, kind)  # type: ignore[arg-type]
            embed.add_field(name=label, value=f"<#{cid}>" if cid else "Not set", inline=True)
        rows = await self.bot.db.fetchall(
            "SELECT value FROM guild_settings WHERE guild_id = ? AND key LIKE ?", (guild.id, f"{IGNORE_PREFIX}%")
        )
        if rows:
            mentions = " ".join(f"<#{row['value']}>" for row in rows)
            embed.add_field(name="Ignored in message log", value=embeds.truncate(mentions, 1024), inline=False)
        await respond(interaction, embed=embed)

    # ── message edits ────────────────────────────────────────────────
    @commands.Cog.listener()
    async def on_raw_message_edit(self, payload: discord.RawMessageUpdateEvent) -> None:
        try:
            if payload.guild_id is None or "content" not in payload.data:
                return
            before = payload.cached_message
            author_data = payload.data.get("author") or {}
            if author_data.get("bot") or (before is not None and before.author.bot):
                return
            after_content = payload.data["content"]
            if before is not None and before.content == after_content:
                return  # embed / pin update, not a text edit
            if before is None and not payload.data.get("edited_timestamp"):
                return
            guild = self.bot.get_guild(payload.guild_id)
            if guild is None or not await self._wants(guild.id, "messages"):
                return
            if payload.channel_id in await self._log_channel_ids(guild.id) or await self._ignored(guild, payload.channel_id):
                return
            author_id = before.author.id if before else int(author_data.get("id", 0) or 0)
            author = before.author if before else (guild.get_member(author_id) if author_id else None)
            url = f"https://discord.com/channels/{guild.id}/{payload.channel_id}/{payload.message_id}"
            embed = embeds.event_embed(
                "Message edited", color=COLOR_EDIT, description=f"[Jump to message]({url})",
                fields=[
                    ("Author", embeds.mention(author_id) if author_id else "Unknown", True),
                    ("Channel", f"<#{payload.channel_id}>", True),
                    ("Before", _text(before.content) if before else "*Unavailable (message was sent before the bot started)*", False),
                    ("After", _text(after_content), False),
                ],
                actor=author, thumbnail=embeds.avatar_of(author),
            )
            embed.set_footer(text=f"User ID {author_id} · Message ID {payload.message_id}")
            await self.bot.modlog.send_kind(guild, "messages", embed)
        except Exception:
            log.exception("Error while logging a message edit")

    # ── message deletes ──────────────────────────────────────────────
    @commands.Cog.listener()
    async def on_raw_message_delete(self, payload: discord.RawMessageDeleteEvent) -> None:
        try:
            if payload.guild_id is None:
                return
            message = payload.cached_message
            if message is not None and message.author.bot:
                return
            guild = self.bot.get_guild(payload.guild_id)
            if guild is None or not await self._wants(guild.id, "messages"):
                return
            if payload.channel_id in await self._log_channel_ids(guild.id) or await self._ignored(guild, payload.channel_id):
                return
            fields: list[embeds.Field] = []
            if message is not None:
                fields.append(("Author", embeds.mention(message.author.id), True))
            else:
                fields.append(("Author", "Unknown", True))
            fields.append(("Channel", f"<#{payload.channel_id}>", True))
            if message is not None:
                fields.append(("Content", _text(message.content), False))
                if message.attachments:
                    fields.append(("Attachments", "\n".join(a.filename for a in message.attachments), False))
            else:
                fields.append(("Content", "*Unavailable (message was sent before the bot started)*", False))
            embed = embeds.event_embed(
                "Message deleted", color=COLOR_DELETE, fields=fields,
                actor=message.author if message else None,
                thumbnail=embeds.avatar_of(message.author) if message else None,
            )
            embed.set_footer(text=(f"User ID {message.author.id} · " if message else "") + f"Message ID {payload.message_id}")
            images = await _deleted_images(message, guild.filesize_limit) if message else []
            sent = await self.bot.modlog.send_kind(guild, "messages", embed, files=images or None)
            if images and not sent:  # still record the deletion if the upload is refused
                await self.bot.modlog.send_kind(guild, "messages", embed)
        except Exception:
            log.exception("Error while logging a message deletion")

    @commands.Cog.listener()
    async def on_raw_bulk_message_delete(self, payload: discord.RawBulkMessageDeleteEvent) -> None:
        try:
            if payload.guild_id is None:
                return
            guild = self.bot.get_guild(payload.guild_id)
            if guild is None or not await self._wants(guild.id, "messages"):
                return
            if payload.channel_id in await self._log_channel_ids(guild.id) or await self._ignored(guild, payload.channel_id):
                return
            cached = [m for m in payload.cached_messages if not m.author.bot]
            embed = embeds.event_embed(
                "Messages bulk deleted", color=COLOR_DELETE,
                fields=[
                    ("Channel", f"<#{payload.channel_id}>", True),
                    ("Messages", str(len(payload.message_ids)), True),
                    ("Recoverable text", f"{len(cached)} message(s) attached as a file" if cached else "None (messages were not cached)", False),
                ],
            )
            files = None
            if cached:
                lines = [
                    f"[{m.created_at:%Y-%m-%d %H:%M:%S} UTC] {m.author} ({m.author.id}): {m.content or '(no text)'}"
                    + (f" [attachments: {', '.join(a.filename for a in m.attachments)}]" if m.attachments else "")
                    for m in sorted(cached, key=lambda m: m.created_at)
                ]
                data = "\n".join(lines).encode("utf-8")[:1_000_000]
                files = [discord.File(io.BytesIO(data), filename=f"deleted-messages-{payload.channel_id}.txt")]
            await self.bot.modlog.send_kind(guild, "messages", embed, files=files)
        except Exception:
            log.exception("Error while logging a bulk deletion")

    # ── joins / leaves ───────────────────────────────────────────────
    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member) -> None:
        try:
            if not await self._wants(member.guild.id, "members"):
                return
            age = datetime.now(timezone.utc) - member.created_at
            fields: list[embeds.Field] = [
                ("Member", f"{member.mention} (`{member.name}`)", True),
                ("Account created", f"{embeds.ts(int(member.created_at.timestamp()), 'D')} ({embeds.ts(int(member.created_at.timestamp()), 'R')})", True),
                ("Member count", str(member.guild.member_count or "?"), True),
            ]
            if age.days < NEW_ACCOUNT_DAYS:
                fields.append(("Note", f"New account ({age.days} day{'s' if age.days != 1 else ''} old)", False))
            embed = embeds.event_embed("Member joined", color=COLOR_JOIN, fields=fields, actor=member, thumbnail=embeds.avatar_of(member))
            embed.set_footer(text=f"User ID {member.id}")
            await self.bot.modlog.send_kind(member.guild, "members", embed)
        except Exception:
            log.exception("Error while logging a member join")

    @commands.Cog.listener()
    async def on_member_remove(self, member: discord.Member) -> None:
        try:
            if not await self._wants(member.guild.id, "members"):
                return
            await asyncio.sleep(3)  # let a kick / ban finish recording its case
            fields: list[embeds.Field] = [("Member", f"{member.mention} (`{member.name}`)", True)]
            if member.joined_at:
                fields.append(("Joined", f"{embeds.ts(int(member.joined_at.timestamp()), 'D')} ({embeds.ts(int(member.joined_at.timestamp()), 'R')})", True))
            roles = [r.mention for r in reversed(member.roles) if not r.is_default()]
            if roles:
                fields.append(("Roles", embeds.truncate(" ".join(roles), 1024), False))
            recent = await self.bot.cases.for_target(member.guild.id, member.id, limit=1)
            if recent and recent[0].action in {"kick", "ban", "softban"} and time.time() - recent[0].created_at < 30:
                fields.append(("Removed by moderation", f"{embeds.label_action(recent[0].action)} · Case #{recent[0].case_id}", False))
            embed = embeds.event_embed("Member left", color=COLOR_LEAVE, fields=fields, actor=member, thumbnail=embeds.avatar_of(member))
            embed.set_footer(text=f"User ID {member.id}")
            await self.bot.modlog.send_kind(member.guild, "members", embed)
        except Exception:
            log.exception("Error while logging a member leave")


    # ── server events ────────────────────────────────────────────────
    @commands.Cog.listener()
    async def on_audit_log_entry_create(self, entry: discord.AuditLogEntry) -> None:
        try:
            action = entry.action.name
            # The bot's own actions are already in the punishment / ticket / bot logs.
            if action.startswith(SKIPPED_AUDIT_PREFIXES) or (self.bot.user and entry.user_id == self.bot.user.id):
                return
            if not await self._wants(entry.guild.id, "server"):
                return
            fields: list[embeds.Field] = [
                ("By", embeds.mention(entry.user_id) if entry.user_id else "Unknown", True),
                ("Target", embeds.truncate(_target(entry), 1024), True),
            ]
            changes = _changes(entry)
            if changes:
                fields.append(("Changes", embeds.truncate(changes, 1024), False))
            if entry.reason:
                fields.append(("Reason", embeds.truncate(entry.reason, 1024), False))
            embed = embeds.event_embed(
                action.replace("_", " ").capitalize(), color=COLOR_SERVER, fields=fields, actor=entry.user
            )
            await self.bot.modlog.send_kind(entry.guild, "server", embed)
        except Exception:
            log.exception("Error while logging a server event")

    @commands.Cog.listener()
    async def on_voice_state_update(self, member: discord.Member, before: discord.VoiceState, after: discord.VoiceState) -> None:
        try:
            if before.channel == after.channel or not await self._wants(member.guild.id, "server"):
                return  # mute / deafen / stream toggles are not logged
            if before.channel is None:
                title, where = "Joined voice", after.channel.mention  # type: ignore[union-attr]
            elif after.channel is None:
                title, where = "Left voice", before.channel.mention
            else:
                title, where = "Moved voice channel", f"{before.channel.mention} → {after.channel.mention}"
            embed = embeds.event_embed(
                title, color=COLOR_SERVER, actor=member,
                fields=[("Member", f"{member.mention} (`{member.name}`)", True), ("Channel", where, True)],
            )
            await self.bot.modlog.send_kind(member.guild, "server", embed)
        except Exception:
            log.exception("Error while logging a voice change")

    # ── bot events ───────────────────────────────────────────────────
    @commands.Cog.listener()
    async def on_ready(self) -> None:
        if self._announced:
            return  # on_ready fires again after reconnects
        self._announced = True
        for guild in self.bot.guilds:
            try:
                await self.bot.modlog.log_bot(guild, title="Bot started", description="The bot is online.")
            except Exception:
                log.exception("Error while logging startup")

    @commands.Cog.listener()
    async def on_app_command_completion(self, interaction: discord.Interaction, command: app_commands.Command) -> None:
        try:
            if interaction.guild is None:
                return
            options = " ".join(f"{name}:{value}" for name, value in interaction.namespace)
            await self.bot.modlog.log_bot(
                interaction.guild,
                title="Command used",
                actor=interaction.user,
                fields=[
                    ("Command", f"`/{command.qualified_name}`", True),
                    ("User", embeds.mention(interaction.user.id), True),
                    ("Channel", f"<#{interaction.channel_id}>", True),
                    *([("Options", embeds.truncate(options, 1024), False)] if options else []),
                ],
            )
        except Exception:
            log.exception("Error while logging a command")


async def setup(bot: "ModBot") -> None:
    await bot.add_cog(EventLogsCog(bot))
