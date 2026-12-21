"""/help - what the person's roles allow, and how each command works (see core/help.py)."""
from __future__ import annotations

from typing import TYPE_CHECKING, Optional

import discord
from discord import app_commands
from discord.ext import commands

from core import help as helpdoc
from utils.pagination import Paginator
from utils.responses import respond

if TYPE_CHECKING:
    from bot import ModBot


class HelpCog(commands.Cog):
    def __init__(self, bot: "ModBot") -> None:
        self.bot = bot

    async def _topic_autocomplete(self, interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
        held = await helpdoc.held_keys(self.bot, interaction.user)
        return [app_commands.Choice(name=label, value=value) for label, value in helpdoc.autocomplete_names(current, held)]

    @app_commands.command(name="help", description="See what your roles let you do and how each command works")
    @app_commands.describe(command="A command or guide to explain, like ban, config grant or appeals (leave empty for the overview)")
    @app_commands.autocomplete(command=_topic_autocomplete)
    @app_commands.guild_only()
    @app_commands.checks.cooldown(1, 5.0)  # per member
    async def help(self, interaction: discord.Interaction, command: Optional[str] = None) -> None:
        guild = interaction.guild
        member = interaction.user
        assert guild is not None
        tree = helpdoc.tree_commands(self.bot)
        held = await helpdoc.held_keys(self.bot, member)
        if command:
            topic = helpdoc.find_topic(command)
            embed = await helpdoc.detail_embed(self.bot, guild, member, topic, tree.get(topic.name), held)
            await respond(interaction, embed=embed)
            return
        pages = await helpdoc.overview_pages(self.bot, guild, member, tree, held)
        await Paginator(pages, member.id).start(interaction)


async def setup(bot: "ModBot") -> None:
    await bot.add_cog(HelpCog(bot))
