"""/channel - where the bot posts its staff-facing messages (appeals now; tickets can join later)."""
from __future__ import annotations

from typing import TYPE_CHECKING, Optional

import discord
from discord import app_commands
from discord.ext import commands

from core.appeals import APPEAL_CHANNEL_KEY
from core.checks import require_permission
from core.errors import ModerationError
from utils import embeds
from utils.responses import respond

if TYPE_CHECKING:
    from bot import ModBot


class ChannelCog(commands.GroupCog, name="channel", description="Choose where the bot posts staff messages"):
    def __init__(self, bot: "ModBot") -> None:
        self.bot = bot
        super().__init__()

    @app_commands.command(name="appeals", description="Set the channel that receives ban / mute appeals (omit to turn appeals off)")
    @app_commands.describe(channel="Staff channel where appeals are posted")
    @app_commands.guild_only()
    @require_permission("config")
    async def appeals(self, interaction: discord.Interaction, channel: Optional[discord.TextChannel] = None) -> None:
        guild = interaction.guild
        assert guild is not None
        if channel is not None:
            perms = channel.permissions_for(guild.me)
            if not (perms.view_channel and perms.send_messages and perms.embed_links):
                raise ModerationError(f"I need **View Channel**, **Send Messages** and **Embed Links** in {channel.mention}.")
        await self.bot.db.set_setting(guild.id, APPEAL_CHANNEL_KEY, channel.id if channel else None)
        await self.bot.modlog.log_event(
            guild,
            actor=interaction.user,
            title="Appeals channel set" if channel else "Appeals turned off",
            fields=[("Channel", channel.mention if channel else "Disabled", True)],
        )
        if channel:
            text = (
                f"Appeals will be posted in {channel.mention}.\n"
                "From now on, ban and mute DMs include an **Appeal** button. "
                "Staff need the `appeals` permission to answer them (accepting a ban appeal also needs `unban`)."
            )
        else:
            text = "Appeals are off. New ban and mute DMs won't have an Appeal button."
        await respond(interaction, embed=embeds.success_embed(text))


async def setup(bot: "ModBot") -> None:
    await bot.add_cog(ChannelCog(bot))
