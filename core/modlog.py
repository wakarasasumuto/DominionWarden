"""Posting events to the configured log channels (never raises).

Five kinds of log channel exist per server:

* ``moderation`` - punishments and case management only (``/config punishmentlog``)
* ``messages``   - message edits / deletions            (``/logs messages``)
* ``members``    - joins / leaves                        (``/logs members``)
* ``server``     - channel, role, member, voice changes  (``/logs server``)
* ``bot``        - startup, commands, errors, setup      (``/logs bot``)
"""
from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Iterable, Literal

import discord

from core.cases import Case
from utils import embeds
from utils.embeds import Field

if TYPE_CHECKING:
    from bot import ModBot

log = logging.getLogger(__name__)

Kind = Literal["moderation", "messages", "members", "server", "bot"]
SETTING_KEYS: dict[str, str] = {"messages": "log.messages", "members": "log.members", "server": "log.server", "bot": "log.bot"}


class ModLogger:
    def __init__(self, bot: "ModBot") -> None:
        self.bot = bot

    async def channel_id_for(self, guild_id: int, kind: Kind = "moderation") -> int | None:
        try:
            if kind != "moderation":
                return await self.bot.db.get_setting(guild_id, SETTING_KEYS[kind])
            stored = await self.bot.db.get_log_channel(guild_id)
        except Exception:  # database problems must never block moderation
            log.exception("Could not read the %s log channel setting", kind)
            stored = None
        return stored or self.bot.settings.log_channel_id

    async def resolve_channel(self, guild: discord.Guild, channel_id: int | None = None) -> discord.abc.Messageable | None:
        if channel_id is None:
            channel_id = await self.channel_id_for(guild.id)
        if channel_id is None:
            return None
        channel = guild.get_channel_or_thread(channel_id)
        if channel is None:
            try:
                channel = await guild.fetch_channel(channel_id)
            except discord.HTTPException:
                log.warning("Log channel %s in guild %s is unavailable", channel_id, guild.id)
                return None
        if not isinstance(channel, discord.abc.Messageable):
            log.warning("Log channel %s in guild %s is not a text channel", channel_id, guild.id)
            return None
        return channel

    async def send(
        self,
        guild: discord.Guild,
        embed: discord.Embed,
        *,
        channel_id: int | None = None,
        files: list[discord.File] | None = None,
    ) -> bool:
        """Post ``embed``; returns False (after logging why) if it could not be delivered."""
        try:
            channel = await self.resolve_channel(guild, channel_id)
            if channel is None:
                return False
            perms = channel.permissions_for(guild.me)  # type: ignore[union-attr]
            if not (perms.view_channel and perms.send_messages and perms.embed_links):
                log.warning("Missing View/Send/Embed permissions in log channel for guild %s", guild.id)
                return False
            if files and not perms.attach_files:
                log.warning("Missing Attach Files permission in a log channel of guild %s - sending without files", guild.id)
                files = None
                embed.remove_image()
            kwargs: dict = {"embed": embed, "allowed_mentions": discord.AllowedMentions.none()}
            if files:
                kwargs["files"] = files
            await channel.send(**kwargs)
            return True
        except discord.HTTPException:
            log.warning("Failed to post to a log channel of guild %s", guild.id, exc_info=True)
            return False
        except Exception:
            log.exception("Unexpected error while posting to a log channel of guild %s", guild.id)
            return False

    async def send_kind(self, guild: discord.Guild, kind: Kind, embed: discord.Embed, *, files: list[discord.File] | None = None) -> bool:
        channel_id = await self.channel_id_for(guild.id, kind)
        if channel_id is None:
            return False
        return await self.send(guild, embed, channel_id=channel_id, files=files)

    async def log_case(
        self,
        guild: discord.Guild,
        case: Case,
        *,
        target: discord.abc.User | None = None,
        moderator: discord.abc.User | None = None,
        extra_fields: Iterable[Field] = (),
        evidence_url: str | None = None,
        evidence_count: int = 0,
        files: list[discord.File] | None = None,
    ) -> bool:
        embed = embeds.case_embed(
            case, target=target, moderator=moderator, include_status=False,
            evidence_url=evidence_url, evidence_count=evidence_count,
        )
        for name, value, inline in extra_fields:
            embed.add_field(name=name, value=embeds.truncate(value, 1024), inline=inline)
        return await self.send(guild, embed, files=files)

    async def log_event(
        self,
        guild: discord.Guild,
        *,
        title: str,
        color: int | None = None,
        description: str | None = None,
        fields: Iterable[Field] = (),
        actor: discord.abc.User | None = None,
    ) -> bool:
        embed = embeds.event_embed(
            title, color=color or embeds.COLORS["config"], description=description, fields=fields, actor=actor
        )
        return await self.send(guild, embed)

    async def log_bot(
        self,
        guild: discord.Guild,
        *,
        title: str,
        color: int | None = None,
        description: str | None = None,
        fields: Iterable[Field] = (),
        actor: discord.abc.User | None = None,
    ) -> bool:
        """Like ``log_event``, but for the bot log. Never falls back to the punishment log."""
        embed = embeds.event_embed(
            title, color=color or embeds.COLORS["config"], description=description, fields=fields, actor=actor
        )
        return await self.send_kind(guild, "bot", embed)

    async def log_failure(
        self,
        guild: discord.Guild,
        *,
        action: str,
        moderator: discord.abc.User,
        target_id: int | None,
        error: str,
    ) -> bool:
        fields: list[Field] = [
            ("Action", embeds.label_action(action), True),
            ("Moderator", embeds.mention(moderator.id), True),
        ]
        if target_id is not None:
            fields.append(("Target", embeds.mention(target_id), True))
        fields.append(("Error", error, False))
        return await self.log_event(
            guild, title="Moderation action failed", color=embeds.COLORS["failure"], fields=fields, actor=moderator
        )
