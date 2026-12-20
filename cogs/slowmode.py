"""/slowmode"""
from __future__ import annotations

from typing import TYPE_CHECKING, Optional, Union

import discord
from discord import app_commands
from discord.ext import commands

from config import MAX_SLOWMODE_SECONDS
from core.actions import api_action, audit_reason, finish_action, persist
from core.cases import Action
from core.checks import ensure_channel_permissions, require_permission
from core.errors import ModerationError
from utils.duration import format_duration, parse_duration
from utils.embeds import DEFAULT_REASON

if TYPE_CHECKING:
    from bot import ModBot

SUGGESTIONS = ("0s", "5s", "10s", "30s", "1m", "5m", "1h", "6h")


class SlowmodeCog(commands.Cog):
    def __init__(self, bot: "ModBot") -> None:
        self.bot = bot

    @app_commands.command(name="slowmode", description="Set the slowmode of a channel")
    @app_commands.describe(
        duration="e.g. 0s (off), 5s, 10s, 30s, 1m, 5m, 6h",
        channel="Channel or thread (defaults to the current one)",
        reason="Why the slowmode is being changed",
    )
    @app_commands.guild_only()
    @require_permission("slowmode")
    async def slowmode(
        self,
        interaction: discord.Interaction,
        duration: app_commands.Range[str, 1, 32],
        channel: Optional[Union[discord.TextChannel, discord.Thread]] = None,
        reason: app_commands.Range[str, 1, 512] = DEFAULT_REASON,
    ) -> None:
        guild = interaction.guild
        moderator = interaction.user
        assert guild is not None and isinstance(moderator, discord.Member)

        target = channel or interaction.channel
        if not isinstance(target, (discord.TextChannel, discord.Thread)):
            raise ModerationError("Slowmode can only be set on text channels and threads.")
        if not target.permissions_for(moderator).view_channel:
            raise ModerationError("You can't see that channel.")
        manage = "manage_threads" if isinstance(target, discord.Thread) else "manage_channels"
        ensure_channel_permissions(target, guild, "view_channel", manage)

        seconds = 0 if duration.strip().lower() in {"off", "none", "disable", "disabled"} else parse_duration(duration, allow_zero=True)
        if seconds > MAX_SLOWMODE_SECONDS:
            raise ModerationError(f"Discord's maximum slowmode is 6 hours (you asked for {format_duration(seconds)}).")
        old = target.slowmode_delay or 0
        if old == seconds:
            raise ModerationError(f"{target.mention} already has that slowmode.")

        async with api_action(self.bot, interaction, "slowmode", None):
            await target.edit(slowmode_delay=seconds, reason=audit_reason(moderator, reason))
        case = await persist(
            self.bot.cases.create(
                guild_id=guild.id, action=Action.SLOWMODE, moderator_id=moderator.id, target_id=None, reason=reason,
                metadata={"channel_id": target.id, "old": old, "new": seconds},
            )
        )
        await finish_action(self.bot, interaction, case, target=None, moderator=moderator)

    @slowmode.autocomplete("duration")
    async def _duration_autocomplete(self, interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
        current = current.lower()
        return [app_commands.Choice(name=s, value=s) for s in SUGGESTIONS if current in s][:25]


async def setup(bot: "ModBot") -> None:
    await bot.add_cog(SlowmodeCog(bot))
