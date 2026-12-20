"""/unban"""
from __future__ import annotations

from typing import TYPE_CHECKING

import discord
from discord import app_commands
from discord.ext import commands

from core.actions import api_action, audit_reason, finish_action, persist
from core.checks import ensure_bot_permissions, require_permission
from core.errors import ModerationError
from utils.embeds import DEFAULT_REASON

if TYPE_CHECKING:
    from bot import ModBot


class UnbanCog(commands.Cog):
    def __init__(self, bot: "ModBot") -> None:
        self.bot = bot

    @app_commands.command(name="unban", description="Unban a user by their Discord ID")
    @app_commands.describe(user_id="The numeric ID of the banned user", reason="Why they are being unbanned")
    @app_commands.guild_only()
    @require_permission("unban")
    async def unban(
        self,
        interaction: discord.Interaction,
        user_id: app_commands.Range[str, 15, 22],
        reason: app_commands.Range[str, 1, 512] = DEFAULT_REASON,
    ) -> None:
        guild = interaction.guild
        moderator = interaction.user
        assert guild is not None and isinstance(moderator, discord.Member)

        cleaned = user_id.strip()
        if not cleaned.isdigit():
            raise ModerationError("The user ID must be numeric, e.g. `123456789012345678`.")
        target_id = int(cleaned)
        ensure_bot_permissions(guild, "ban_members")

        async with self.bot.guard.acquire(guild.id, target_id):
            async with api_action(self.bot, interaction, "unban", target_id):
                try:
                    entry = await guild.fetch_ban(discord.Object(id=target_id))
                except discord.NotFound:
                    raise ModerationError("That user is not banned.") from None
                await guild.unban(entry.user, reason=audit_reason(moderator, reason))
            case = await persist(
                self.bot.cases.record_unban(
                    guild_id=guild.id, target_id=target_id, moderator_id=moderator.id, reason=reason,
                    metadata={"original_ban_reason": entry.reason},
                )
            )
        await finish_action(self.bot, interaction, case, target=entry.user, moderator=moderator)


async def setup(bot: "ModBot") -> None:
    await bot.add_cog(UnbanCog(bot))
