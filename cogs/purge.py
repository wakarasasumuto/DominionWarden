"""/purge"""
from __future__ import annotations

from datetime import timedelta
from typing import TYPE_CHECKING, Optional

import discord
from discord import app_commands
from discord.ext import commands

from core.actions import api_action, audit_reason, finish_action, persist
from core.cases import Action
from core.checks import ensure_channel_permissions, require_permission
from core.errors import ModerationError
from utils.embeds import DEFAULT_REASON
from utils.pagination import chunk

if TYPE_CHECKING:
    from bot import ModBot

PURGEABLE = (discord.TextChannel, discord.VoiceChannel, discord.StageChannel, discord.Thread)
SCAN_LIMIT = 3000  # how far back we look for matching messages
BULK_LIMIT = 100  # Discord: 2-100 messages per bulk delete


class PurgeCog(commands.Cog):
    def __init__(self, bot: "ModBot") -> None:
        self.bot = bot

    @app_commands.command(name="purge", description="Bulk-delete recent messages in this channel")
    @app_commands.describe(
        amount="How many messages to delete (1-500)",
        user="Only delete messages from this user",
        reason="Why the messages are being removed",
    )
    @app_commands.guild_only()
    @require_permission("purge")
    async def purge(
        self,
        interaction: discord.Interaction,
        amount: app_commands.Range[int, 1, 500],
        user: Optional[discord.User] = None,
        reason: app_commands.Range[str, 1, 512] = DEFAULT_REASON,
    ) -> None:
        guild = interaction.guild
        channel = interaction.channel
        moderator = interaction.user
        assert guild is not None and isinstance(moderator, discord.Member)
        if not isinstance(channel, PURGEABLE):
            raise ModerationError("I can't purge messages in this kind of channel.")
        ensure_channel_permissions(channel, guild, "view_channel", "manage_messages", "read_message_history")

        # Discord refuses to bulk-delete messages older than 14 days; keep a safety margin.
        cutoff = discord.utils.utcnow() - timedelta(days=14) + timedelta(minutes=5)
        collected: list[discord.Message] = []
        async with api_action(self.bot, interaction, "purge", user.id if user else None):
            async for message in channel.history(limit=SCAN_LIMIT, before=interaction.created_at):
                if message.created_at < cutoff:
                    break
                if message.pinned:
                    continue
                if user is not None and message.author.id != user.id:
                    continue
                collected.append(message)
                if len(collected) >= amount:
                    break

        if not collected:
            raise ModerationError(
                "I found no messages to delete. Messages older than 14 days and pinned messages can't be bulk-deleted."
            )

        deleted = 0
        failure: ModerationError | None = None
        for batch in chunk(collected, BULK_LIMIT):
            try:
                async with api_action(self.bot, interaction, "purge", user.id if user else None):
                    await channel.delete_messages(list(batch), reason=audit_reason(moderator, reason))
            except ModerationError as exc:
                failure = exc
                break
            deleted += len(batch)
        if deleted == 0 and failure is not None:
            raise failure

        case = await persist(
            self.bot.cases.create(
                guild_id=guild.id, action=Action.PURGE, moderator_id=moderator.id,
                target_id=user.id if user else None, reason=reason,
                metadata={"channel_id": channel.id, "deleted": deleted, "requested": amount},
            )
        )
        extra = []
        if failure is not None:
            extra.append(("Partially completed", failure.message, False))
        elif deleted < amount:
            extra.append(("Note", f"Only {deleted} eligible message(s) were found (requested {amount}).", False))
        await finish_action(self.bot, interaction, case, target=user, moderator=moderator, extra_fields=extra)


async def setup(bot: "ModBot") -> None:
    await bot.add_cog(PurgeCog(bot))
