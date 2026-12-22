"""/chat (bot owner only) and an automatic reaction when the owner's name is mentioned."""
from __future__ import annotations

import logging
import re
from typing import TYPE_CHECKING, Optional

import discord
from discord import app_commands
from discord.ext import commands

from utils import embeds
from utils.responses import respond

if TYPE_CHECKING:
    from bot import ModBot

log = logging.getLogger(__name__)

NAME_PATTERN = re.compile(r"\b(newpeople|newppl|newpp)\b", re.IGNORECASE)
REACTION = "<a:newppl:1584552866813710367>"


def _is_owner(interaction: discord.Interaction) -> bool:
    return interaction.user.id == interaction.client.settings.owner_id  # type: ignore[attr-defined]


class ChatCog(commands.Cog):
    def __init__(self, bot: "ModBot") -> None:
        self.bot = bot

    @app_commands.command(name="chat", description="Make the bot say something (bot owner only)")
    @app_commands.describe(message="What the bot should say", channel="Where to say it (default: this channel)")
    @app_commands.guild_only()
    @app_commands.check(_is_owner)
    async def chat(
        self, interaction: discord.Interaction, message: app_commands.Range[str, 1, 2000],
        channel: Optional[discord.TextChannel] = None,
    ) -> None:
        target = channel or interaction.channel
        await target.send(message, allowed_mentions=discord.AllowedMentions.none())  # type: ignore[union-attr]
        await respond(interaction, embed=embeds.success_embed("Sent."))

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        if message.guild is None or message.author.bot or not NAME_PATTERN.search(message.content):
            return
        try:
            await message.add_reaction(REACTION)
        except discord.HTTPException:
            log.warning("Could not react to message %s", message.id)


async def setup(bot: "ModBot") -> None:
    await bot.add_cog(ChatCog(bot))
